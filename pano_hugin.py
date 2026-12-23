"""Panorama stitching: Hugin aligns the frames and picks the seams, pano_render makes the pixels.

  1. Decode the RAWs camera-native linear, with the exposure and lens corrections the camera recorded.
  2. Hugin aligns half-size previews: cpfind -> cpclean -> yaw/pitch/roll plus one shared field of
     view (weakly connected frames placed from their neighbours) -> level -> pick the projection.
  3. enblend picks the seams on the previews. What still doesn't meet along them is measured and
     taken out with small local shifts.
  4. Every full-size frame is resampled once and blended along those seams. Nothing is clipped.
  5. Lossless 16-bit linear DNG (linear_dng). A panorama that doesn't line up, or whose frames follow
     something that moves, is an error: its frames are kept as they are.

Needs Hugin's command-line tools and enblend on PATH (Debian: hugin-tools, enblend). Set HUGIN_ENV
to a shell file to source first, e.g. a user-local Hugin build's env.sh.
"""
from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

TOOLS = ("pto_gen", "cpfind", "cpclean", "pto_var", "autooptimiser", "pano_modify", "nona", "enblend")
DIST_DIV = 16384.0  # Sony DistortionCorrParams are in units of 2^-14
WEAK_CPS = 8        # a frame with fewer control points than this only gets its yaw fitted
LOCAL_REACH = 160   # local alignment fades out over about this many preview pixels from a seam
FOV_TOL = 0.06      # the fitted field of view may differ this much from the lens value
FOV_LIMIT = 0.3     # further off than this, the matches follow something that moved: 0.16 in real sweeps
MAX_ROLL = 12       # degrees between the most and least rolled frame: 5 in real sweeps
MIN_VIEW = 1.4      # a sweep shows at least this many frames' worth: bursts reach 1.33, real sweeps start at 1.46
MAX_ERROR = 0.012   # median control-point error, as a fraction of the frame width
MAX_MISMATCH = 0.12 # share of the seams along which two frames may show different things: 0.04 in real sweeps
MAX_FOLLOWED = 1.5  # picture that went along with the camera, see pano_render.followed: 1.15 at most in real sweeps, 2.4
                    # and up in every set that would have shown someone twice
MAX_JOIN = 6        # median register error along the seams after local alignment, in output pixels
TOOL_TIMEOUT = 1200
ENCODE_WORKERS = 4


def _env_prefix() -> str:
    env = os.environ.get("HUGIN_ENV")
    return f". {shlex.quote(env)} && " if env else ""


def available() -> str | None:
    """None when every tool runs, else what is missing."""
    r = subprocess.run(["/bin/bash", "-c", _env_prefix() + "for t in " + " ".join(TOOLS)
                        + "; do command -v $t >/dev/null || echo $t; done"], capture_output=True, text=True)
    missing = r.stdout.split()
    return f"missing Hugin tools: {', '.join(missing)}" if missing or r.returncode else None


def undistort_maps(w: int, h: int, knots):
    """remap() maps applying the Sony distortion profile, or identity maps without one."""
    cx, cy = (w - 1) / 2, (h - 1) / 2
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    if knots is None:
        return xx, yy
    dx, dy = xx - cx, yy - cy
    r = np.clip(np.hypot(dx, dy) / math.hypot(cx, cy), 0, 1)
    s = 1 + np.interp(r, np.linspace(0, 1, len(knots)), knots).astype(np.float32) / DIST_DIV
    return (cx + dx * s).astype(np.float32), (cy + dy * s).astype(np.float32)


def pto_images(text: str) -> list[dict]:
    """Yaw, pitch, roll and field of view of each image line in a Hugin project."""
    out = []
    for line in text.splitlines():
        if line.startswith("i "):
            d = {}
            for k in ("y", "p", "r", "v"):
                m = re.search(rf" {k}([-0-9.e]+)", line)
                d[k] = float(m.group(1)) if m else None
            out.append(d)
    return out


def cps_per_image(text: str) -> list[int]:
    cnt = [0] * len(pto_images(text))
    for line in text.splitlines():
        if line.startswith("c "):
            cnt[int(re.search(r" n(\d+)", line).group(1))] += 1
            cnt[int(re.search(r" N(\d+)", line).group(1))] += 1
    return cnt


def control_points(text: str) -> np.ndarray:
    """Rows of image n, image N, x, y, X, Y for the normal control points of a Hugin project."""
    rows = []
    for line in text.splitlines():
        if line.startswith("c ") and re.search(r" t0\b", line):
            rows.append([float(re.search(rf" {k}([-\d.e+]+)", line).group(1)) for k in "nNxyXY"])
    return np.array(rows).reshape(-1, 6)


def alignment_error(text: str) -> tuple[float, float]:
    """Median and 90th percentile distance between matched points, as fractions of the frame width."""
    from pano_render import rotation
    im, cp = pto_images(text), control_points(text)
    line = next(line for line in text.splitlines() if line.startswith("i "))
    w, h = (int(re.search(rf" {k}(\d+)", line).group(1)) for k in "wh")
    f = w / 2 / math.tan(math.radians(im[0]["v"]) / 2)
    turn = np.array([rotation(d["y"], d["p"], d["r"]) for d in im])

    def rays(k, xy):
        v = np.c_[(xy - [(w - 1) / 2, (h - 1) / 2]) / f, np.ones(len(xy))]
        return np.einsum("nij,nj->ni", turn[k.astype(int)], v / np.linalg.norm(v, axis=1, keepdims=True))

    if not len(cp):
        return math.inf, math.inf
    d = np.linalg.norm(rays(cp[:, 0], cp[:, 2:4]) - rays(cp[:, 1], cp[:, 4:6]), axis=1) * f / w
    return float(np.median(d)), float(np.percentile(d, 90))


def level(turns: np.ndarray) -> np.ndarray:
    """The rotation that makes a sweep level and centred, from its camera-to-panorama rotations (n, 3, 3).

    A level sweep keeps every camera's sideways axis in the horizontal plane. That says it all for a
    wide sweep, however far up it looks. The sideways axes of a narrow or vertical one all point the
    same way, and Hugin's own levelling then turned the view to the zenith. So this also expects the
    cameras to look roughly ahead, which counts for more the less the sideways axes agree."""
    side, up, ahead = turns[:, :, 0], -turns[:, :, 1], turns[:, :, 2]
    mean = best = up.mean(0)
    for _ in range(20):
        wobble = max(float(((side @ best) ** 2).mean()), math.radians(.5) ** 2)
        _, axes = np.linalg.eigh(side.T @ side / wobble + ahead.T @ ahead / len(turns) / .25 ** 2)
        best = axes[:, 0] * (1 if axes[:, 0] @ mean > 0 else -1)
    front = ahead.mean(0) - best * (ahead.mean(0) @ best)
    if np.linalg.norm(front) < .2:      # all the way round
        front = ahead[len(turns) // 2] - best * (ahead[len(turns) // 2] @ best)
    front /= np.linalg.norm(front)
    return np.array([np.cross(-best, front), -best, front])


def levelled(im: list[dict]) -> list[tuple[float, float, float]]:
    """Each frame's (yaw, pitch, roll) in degrees after levelling, with the sweep's middle at yaw 0."""
    from pano_render import rotation
    turns = np.array([rotation(d["y"], d["p"], d["r"]) for d in im])
    return [tuple(math.degrees(v) for v in (math.atan2(t[0, 2], t[2, 2]), -math.asin(min(max(t[1, 2], -1), 1)),
                                            math.atan2(t[1, 0], t[1, 1]))) for t in level(turns) @ turns]


def view_growth(turned, hfov: float, w: int, h: int) -> float:
    """How much a panorama shows, in frames: 1 for the same view over and over."""
    from pano_render import rotation
    f = .5 / math.tan(math.radians(hfov) / 2)
    reach = math.degrees(math.atan(math.hypot(.5, h / w / 2) / f))
    yaws, pitches, _ = zip(*turned)
    y, p = np.meshgrid(np.radians(np.linspace(min(yaws) - 1.5 * reach, max(yaws) + 1.5 * reach, 500)),
                       np.radians(np.linspace(max(min(pitches) - reach, -90), min(max(pitches) + reach, 90), 300)))
    rays = np.stack([np.sin(y) * np.cos(p), -np.sin(p), np.cos(y) * np.cos(p)]).reshape(3, -1)
    area = np.cos(p).ravel()
    seen, single = np.zeros(area.shape, bool), []
    for angles in turned:
        x, down, z = rotation(*angles).T @ rays
        inside = (z > 0) & (np.abs(x * f) <= .5 * z) & (np.abs(down * f) <= h / w / 2 * z)
        seen |= inside
        single.append(area[inside].sum())
    return float(area[seen].sum() / np.mean(single))


def choose_projection(text: str) -> int:
    """0 = rectilinear (narrow panoramas, or tilted-up architecture up to 110 deg), else 2 = spherical,
    which stretches the top and bottom of tall sweeps less than a cylinder does."""
    im = pto_images(text)
    yaw, pitch = [d["y"] for d in im], [d["p"] for d in im]
    hfov = (max(yaw) - min(yaw)) + im[0]["v"]
    return 0 if hfov <= 75 or (hfov <= 110 and abs(float(np.mean(pitch))) >= 10) else 2


def weak_frame_positions(im: list[dict], weak: list[int]) -> dict[int, tuple[float, float, float]]:
    """(yaw, pitch, roll) for weakly connected frames from their strongly connected neighbours:
    pitch and roll averaged, yaw interpolated by index, or extrapolated one step at the ends."""
    strong = [k for k in range(len(im)) if k not in weak]
    out = {}
    for k in weak:
        lo = max([j for j in strong if j < k], default=None)
        hi = min([j for j in strong if j > k], default=None)
        nb = [j for j in (lo, hi) if j is not None]
        p = float(np.mean([im[j]["p"] for j in nb]))
        r = float(np.mean([im[j]["r"] for j in nb]))
        if lo is not None and hi is not None:
            y = im[lo]["y"] + (im[hi]["y"] - im[lo]["y"]) * (k - lo) / (hi - lo)
        else:
            a = lo if lo is not None else hi
            inner = ([j for j in strong if j < a] or [a])[-1] if lo is not None else ([j for j in strong if j > a] or [a])[0]
            step = (im[a]["y"] - im[inner]["y"]) / (a - inner) if a != inner else 0.0
            y = im[a]["y"] + step * (k - a)
        out[k] = (y, p, r)
    return out


class _Run:
    def __init__(self, work: Path):
        self.work, self.log = work, work / "log.txt"

    def __call__(self, cmd: str) -> str:
        try:
            r = subprocess.run(["/bin/bash", "-c", _env_prefix() + cmd], cwd=self.work, capture_output=True,
                               text=True, timeout=TOOL_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{cmd.split()[0]} timed out after {TOOL_TIMEOUT} s") from None
        with open(self.log, "a") as f:
            f.write(f"$ {cmd}\n{r.stdout[-4000:]}\n{r.stderr[-4000:]}\n")
        if r.returncode != 0:
            raise RuntimeError(f"{cmd.split()[0]} failed: {r.stderr.strip()[-600:]}")
        return r.stdout

    def text(self, name: str) -> str:
        return (self.work / name).read_text()


def robust_align(run: _Run, hfov0: float) -> dict:
    """c.pto (cleaned control points) -> c5.pto.

    Sea and sky frames can end up with a handful of control points, all on moving water. Fitting
    yaw, pitch and roll to those rolled a Molokai frame 10 degrees and dragged the shared field of
    view 17 % off. So weakly connected frames are left out of the main fit, then placed from their
    neighbours with only their yaw fitted, and the field of view falls back to the lens value if
    the fit strays more than FOV_TOL from it."""
    cps = cps_per_image(run.text("c.pto"))
    n = len(cps)
    weak = [k for k in range(1, n) if cps[k] < WEAK_CPS]  # image 0 is the anchor
    lost = [k + 1 for k in range(n) if not cps[k]]
    if lost:
        # Its place would be a guess, and a guess is no reason to give up the original.
        raise RuntimeError(f"nothing links frame {', '.join(map(str, lost))} of {n} to the others")
    excl = "".join(f",!y{k},!p{k},!r{k}" for k in weak)

    def fit(src: str, opt: str):
        # Seed positions pairwise outward from the anchor (autooptimiser -p). Starting every frame
        # at zero and fitting all at once fell into a rolled-up local minimum on Molokai B.
        run(f"pto_var --opt y,p,r{excl} -o c5_s.pto {src}")
        run("autooptimiser -p -o c5_p.pto c5_s.pto")
        run(f"pto_var --opt {opt}{excl} -o c5_v.pto c5_p.pto")
        run("autooptimiser -n -o c5_1.pto c5_v.pto")
        run("cpclean -o c5_2.pto c5_1.pto")
        run("autooptimiser -n -o c5.pto c5_2.pto")

    fit("c.pto", "y,p,r,v")
    v_fit = pto_images(run.text("c5.pto"))[0]["v"]
    if abs(v_fit / hfov0 - 1) > FOV_LIMIT:
        raise RuntimeError(f"not one scene: the matches would need a lens {hfov0 / v_fit:.2f} times as long")
    fov_reset = abs(v_fit / hfov0 - 1) > FOV_TOL
    if fov_reset:
        run(f"pto_var --set v={hfov0:.4f} -o c_fov.pto c.pto")
        fit("c_fov.pto", "y,p,r")
    if weak:
        pos = weak_frame_positions(pto_images(run.text("c5.pto")), weak)
        sets = ",".join(f"y{k}={y:.4f},p{k}={p:.4f},r{k}={r:.4f}" for k, (y, p, r) in pos.items())
        run(f"pto_var --set {sets} -o c6.pto c5.pto")
        run(f"pto_var --opt {','.join(f'y{k}' for k in weak)} -o c7.pto c6.pto")
        run("autooptimiser -n -o c5.pto c7.pto")
    # Roll says nothing before levelling: it is relative to the first frame, so a sound two-row sweep
    # that starts pitched up "rolls" 35 degrees. What the control points disagree by does.
    error = alignment_error(run.text("c5.pto"))
    if error[0] > MAX_ERROR:
        raise RuntimeError(f"alignment failed: control points are {error[0]:.4f} of the frame width apart")
    return {"cps_per_frame": cps, "weak_frames": weak, "fov_fit_ratio": round(v_fit / hfov0, 4),
            "fov_reset_to_lens": fov_reset, "align_error": [round(e, 6) for e in error]}


def stitch_panorama_dng(arw_paths: list[Path], out_dng: Path, half_size: bool = False) -> dict:
    """Stitch frames in shot order into a 16-bit linear DNG and return JSON-serializable stats."""
    if len(arw_paths) < 2:
        raise ValueError("Need at least two frames for a panorama")
    missing = available()
    if missing:
        raise RuntimeError(missing)
    with tempfile.TemporaryDirectory(prefix="pano-hugin-") as tmp:
        work = Path(tmp)
        try:
            return _stitch([Path(p) for p in arw_paths], Path(out_dng), work, half_size)
        except Exception as exc:
            log = work / "log.txt"
            tail = log.read_text()[-1500:] if log.exists() else ""
            raise RuntimeError(f"{exc}\n--- hugin log tail ---\n{tail}" if tail else str(exc)) from exc


def _stitch(arw_paths: list[Path], out_dng: Path, work: Path, half_size: bool) -> dict:
    import cv2
    import rawpy

    import linear_dng
    import pano_render as pr
    from review.panorama import safe_crop

    t0 = time.perf_counter()
    run = _Run(work)
    frames = pr.read_frames(arw_paths)
    make, model = frames[0].make, frames[0].model
    base = len(frames) // 2
    with rawpy.imread(str(arw_paths[base])) as raw:
        wb = raw.camera_whitebalance
        xyz_to_cam = np.array(raw.rgb_xyz_matrix[:3, :3], float)
    neutral = np.array([wb[1] / wb[0], 1.0, wb[1] / wb[2]])
    reference = float(np.median([f.exposure for f in frames]))

    # Decode once. The full frames wait on disk; alignment and seams use half-size copies.
    flip = pr.common_flip(frames)
    greens, recovered = [], []
    size = None
    for i, frame in enumerate(frames):
        rgb, touched = pr.decode(frame.path, frame.lens, neutral, flip)
        recovered.append(touched)
        rgb *= reference / frame.exposure
        h, w = rgb.shape[0] // 2 * 2, rgb.shape[1] // 2 * 2
        half = cv2.resize(rgb[:h, :w], (w // 2, h // 2), interpolation=cv2.INTER_AREA)
        size = size or half.shape[1::-1]
        if half.shape[1::-1] != size:
            raise RuntimeError("the frames differ in size")
        np.save(work / f"cam_{i:03d}.npy", (half if half_size else rgb[:h, :w]).astype(np.float16))
        np.save(work / f"half_{i:03d}.npy", half)
        greens.append(float(np.percentile(half[::8, ::8, 1], 90)))
        del rgb, half
    w, h = size
    # One tone curve for every preview, without a hard clip: exposure is already level between
    # frames, so whatever differs at a seam is really different.
    knee = max(float(np.median(greens)), 1e-4)
    names = []
    for i, frame in enumerate(frames):
        mx, my = undistort_maps(w, h, frame.lens.dist)
        valid = ((mx >= 0) & (mx <= w - 1) & (my >= 0) & (my <= h - 1)).astype(np.float32)
        half = np.load(work / f"half_{i:03d}.npy")
        (work / f"half_{i:03d}.npy").unlink()
        half = np.maximum(cv2.remap(half, mx, my, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE), 0)
        half = (half / (half + knee)) ** (1 / 2.2)
        names.append(f"prev_{i:03d}.tif")
        # OpenCV compresses 16-bit TIFFs by default, which took four times as long to write.
        cv2.imwrite(str(work / names[-1]), (np.dstack([half[..., ::-1], valid]) * 65535).astype(np.uint16),
                    [cv2.IMWRITE_TIFF_COMPRESSION, 1])
    decode_s = time.perf_counter() - t0

    f_px = frames[0].lens.focal_35mm / 36.0 * max(w, h)
    hfov = math.degrees(2 * math.atan(w / 2 / f_px))
    run(f"pto_gen -p 0 -f {hfov:.4f} -o a.pto {' '.join(names)}")
    run("cpfind --multirow --sieve2size=10 -o b.pto a.pto")
    run("cpclean -o c.pto b.pto")
    align_info = robust_align(run, hfov)
    # No photometric fit (-m): exposure, vignetting and white balance are known. Fitting them gave
    # single frames a colour cast.
    turned = levelled(pto_images(run.text("c5.pto")))
    rolls = [r for _, _, r in turned]
    if max(rolls) - min(rolls) > MAX_ROLL:
        raise RuntimeError(f"not one scene: the frames would be rolled {max(rolls) - min(rolls):.0f} degrees apart")
    view = view_growth(turned, pto_images(run.text("c5.pto"))[0]["v"], w, h)
    if view < MIN_VIEW:
        # Someone moving through a burst turned up twice, and the other moments would be lost.
        raise RuntimeError(f"not a sweep: together the frames show only {view:.2f} times what one does")
    # Wide sweeps come out as level as Lightroom's, within 0.05 degrees. An extra correction for
    # sweeps whose pitch drifts tilted level scenes.
    run("pto_var --set " + ",".join(f"y{i}={y:.6f},p{i}={p:.6f},r{i}={r:.6f}" for i, (y, p, r) in enumerate(turned))
        + " -o l.pto c5.pto")
    run("autooptimiser -s -o d.pto l.pto")
    run(f"pano_modify --projection={choose_projection(run.text('d.pto'))} --fov=AUTO --canvas=AUTO "
        "--crop=AUTOOUTSIDE -o e.pto d.pto")
    align_s = time.perf_counter() - t0 - decode_s

    project = run.text("e.pto")
    (work / "prev.pto").write_text(re.sub(r'(?m)^(p .*?) n"[^"]*"', r'\1 n"TIFF_m c:NONE r:CROP"', project))
    run("nona -m TIFF_m -o P_ prev.pto")
    run("enblend --save-masks=mask-%n.tif P_*.tif")  # no --output: masks only
    for name in names:
        (work / name).unlink()
    seam_canvas = pr.read_canvas(project)
    k = 1 if half_size else 2
    canvas = seam_canvas.scaled(k)
    W, H = canvas.right - canvas.left, canvas.bottom - canvas.top
    owners, layers = owner_map(work, seam_canvas, len(frames))
    mismatch = pr.seam_mismatch(layers, owners)
    if mismatch > MAX_MISMATCH:
        raise RuntimeError(f"not one scene: the frames show different things along {mismatch:.0%} of the seams")
    followed = pr.followed(layers)
    if followed > MAX_FOLLOWED:
        # It would often be in the panorama more than once, and the other moments would be lost.
        raise RuntimeError("not a sweep: the camera followed something that moved")
    # Small local shifts take out what one global fit cannot: parallax and lens residue.
    shifts = pr.LocalShifts(pr.seam_errors(layers, pr.seam_points(owners, 1, 40), linear=False), reach=LOCAL_REACH)
    del layers
    seam_s = time.perf_counter() - t0 - decode_s - align_s

    images = pto_images(project)
    warped, top, coverage = [], 0.0, np.zeros((H, W), np.uint8)
    for i, (frame, im) in enumerate(zip(frames, images, strict=True)):
        cam = np.load(work / f"cam_{i:03d}.npy").astype(np.float32)
        (work / f"cam_{i:03d}.npy").unlink()
        rot = pr.rotation(im["y"], im["p"], im["r"])
        box = pr.frame_box(canvas, rot, images[0]["v"], cam.shape[1], cam.shape[0])
        rgb, valid = pr.warp(cam, frame.lens, canvas, rot, images[0]["v"], box,
                             lambda x, y, i=i: [k * v for v in shifts.at(i, (x + 0.5) / k - 0.5, (y + 0.5) / k - 0.5)])
        top = max(top, float(rgb.max()))
        coverage[box[1]:box[3], box[0]:box[2]] |= valid
        np.save(work / f"warp_{i:03d}.npy", rgb.astype(np.float16))
        warped.append((box, np.load(work / f"warp_{i:03d}.npy", mmap_mode="r"), valid))
        del cam, rgb

    # Everything the frames hold fits under the white level. BaselineExposure puts the brightness back.
    scale = 1 / max(1.0, top)
    pano = np.lib.format.open_memmap(work / "pano.npy", "w+", np.uint16, (H, W, 3))

    def owner(x0, y0, x1, y1):
        ys = np.minimum(np.arange(y0, y1) // k, owners.shape[0] - 1)
        xs = np.minimum(np.arange(x0, x1) // k, owners.shape[1] - 1)
        return owners[np.ix_(ys, xs)]

    def emit(x, y, block):
        bh, bw = block.shape[:2]
        top, black = 65535 - linear_dng.PEDESTAL, linear_dng.PEDESTAL
        block = np.clip(block * (scale * top) + (black + 0.5), 0, 65535).astype(np.uint16)
        block[coverage[y:y + bh, x:x + bw] == 0] = black
        pano[y:y + bh, x:x + bw] = block

    joins = join_stats(pr.seam_errors(warped, pr.seam_points(owners, k, 160 * k)))
    if joins["measured"] >= 5 and joins["median"] > MAX_JOIN:
        raise RuntimeError(f"the frames don't line up: {joins['median']} pixels apart along the seams")
    pr.compose(warped, owner, W, H, emit)
    for i in range(len(frames)):
        (work / f"warp_{i:03d}.npy").unlink()
    blend_s = time.perf_counter() - t0 - decode_s - align_s - seam_s

    crop = safe_crop(coverage)
    profile = linear_dng.camera_profile(make, model, xyz_to_cam)
    electrons, dark = linear_dng.noise_model(frames[base].iso)
    linear_dng.write_dng(out_dng, pano, noise=(scale / electrons, scale ** 2 * dark), neutral=neutral, profile=profile, source=arw_paths[base],
                         exposure=linear_dng.baseline_exposure(scale), crop=crop,
                         software="Culling Bay panorama v5", workers=ENCODE_WORKERS)
    try:
        seams = seam_lines(work, W // k, H // k, coverage[::k, ::k][:H // k, :W // k])
    except (OSError, ValueError, cv2.error) as exc:
        # A diagnostic failure must never discard the finished DNG.
        import logging
        logging.getLogger(__name__).warning("Seam display unavailable: %s", exc)
        seams = []
    return {"crop": crop, "seams": seams, "full": not half_size,
            "ok": True, "pipeline": "hugin", "dng_path": str(out_dng),
            "proj": {0: "rectilinear", 1: "cylindrical", 2: "spherical"}[canvas.proj],
            "fov_deg": round(canvas.hfov, 2), "frames_used": len(frames), "frames_total": len(frames),
            "width": W, "height": H, "decode_s": round(decode_s, 1), "align_s": round(align_s, 1),
            "render_s": round(seam_s + blend_s, 1), "total_s": round(time.perf_counter() - t0, 1),
            "lens_model": frames[0].lens.model, "scale": round(scale, 5),
            "recovered": [round(r, 5) for r in recovered], "mismatch": round(mismatch, 3),
            "followed": round(followed, 2),
            "joins": joins, "joins_before": join_stats(shifts.joins, k), **align_info}


def join_stats(joins, k: int = 1) -> dict:
    """Register error along the seams in output pixels, where there is texture to measure it."""
    if not len(joins):
        return {"measured": 0}
    d = np.hypot(joins[:, 4], joins[:, 5]) * k
    return {"measured": len(d), "median": round(float(np.median(d)), 2), "p90": round(float(np.percentile(d, 90)), 2),
            "over_4px": round(float((d > 4).mean()), 3)}


def owner_map(work: Path, canvas, count: int):
    """Which frame each preview pixel comes from, from enblend's masks, and the green plane of every
    warped preview as (box, plane, valid). Pixels no frame covers take the nearest owner, so the map
    has no holes."""
    import cv2
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    w, h = canvas.right - canvas.left, canvas.bottom - canvas.top

    def placed(path):
        with Image.open(path) as im:
            tags = im.tag_v2
            x, y = (round(float(tags.get(t, 0)) * float(tags.get(t - 4, 1))) for t in (286, 287))
            return x, y, np.asarray(im)

    owners = np.full((h, w), -1, np.int16)
    layers = sorted(work.glob("P_*.tif"))
    masks = {int(p.stem.split("-")[1]): p for p in work.glob("mask-*.tif")}
    if len(layers) != count or len(masks) != count - 1:
        raise RuntimeError(f"enblend made {len(masks)} masks from {len(layers)} of {count} frames")
    first = min(masks) if masks else 0
    planes = []
    for i, layer in enumerate(layers):
        x, y, px = placed(layer)
        # nona counts from the corner of the whole canvas, enblend from that of the rendered part.
        x, y = x - canvas.left, y - canvas.top
        alpha = px[..., 3] > 0
        view = owners[y:y + alpha.shape[0], x:x + alpha.shape[1]]
        alpha = alpha[:view.shape[0], :view.shape[1]]
        if i:
            mx, my, mask = placed(masks[first + i - 1])
            chosen = np.zeros((h, w), bool)
            part = chosen[my:my + mask.shape[0], mx:mx + mask.shape[1]]
            part[:] = mask[:part.shape[0], :part.shape[1]] > 127
            take = alpha & (chosen[y:y + view.shape[0], x:x + view.shape[1]] | (view < 0))
        else:
            take = alpha
        view[take] = i
        planes.append(((x, y, x + px.shape[1], y + px.shape[0]), (px[..., 1] / np.float32(np.iinfo(px.dtype).max)).astype(np.float16),
                       px[..., 3] > 0))
        layer.unlink()
    if (owners < 0).any():
        _, labels = cv2.distanceTransformWithLabels((owners < 0).astype(np.uint8), cv2.DIST_L2, 5,
                                                    labelType=cv2.DIST_LABEL_PIXEL)
        table = np.zeros(labels.max() + 1, np.int16)
        table[labels[owners >= 0]] = owners[owners >= 0]
        owners = np.where(owners < 0, table[labels], owners)
    return owners, planes


def seam_lines(work, width, height, alpha=None):
    """Trace visible joins in enblend's successive masks, including TIFF frame offsets.

    Apply later masks over earlier ones, so a covered seam never shows through.
    Coordinates are fractions of the uncropped DNG, independent of preview size.
    """
    import cv2
    from PIL import Image

    scale = min(1, 1600 / max(width, height))
    w, h = round(width * scale), round(height * scale)
    owners = np.zeros((h, w), np.uint16)
    valid = np.ones((h, w), np.uint8)
    if alpha is not None:
        valid = cv2.resize(alpha.view(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST)
        valid = cv2.erode(valid, np.ones((5, 5), np.uint8))
    boxes = []
    masks = sorted(work.glob("mask-*.tif"), key=lambda p: int(p.stem.split("-")[1]))
    for i, path in enumerate(masks, 1):
        with Image.open(path) as mask:
            tags = mask.tag_v2
            x, y = (round(float(tags.get(k, 0)) * float(tags.get(k-4, 1)) * scale) for k in (286, 287))
            box = owners[y:y+round(mask.height*scale), x:x+round(mask.width*scale)]
            boxes.append((x, y, box.shape[1], box.shape[0]))
            if not box.size:
                continue
            pixels = mask.resize(box.shape[::-1], Image.Resampling.NEAREST)
            box[np.asarray(pixels) > 127] = i
    lines = []
    for i in range(1, len(masks)+1):
        # Edges between this input and earlier inputs, omitting mask bounding boxes.
        earlier = cv2.dilate((owners < i).astype("uint8"), np.ones((3, 3), np.uint8))
        x, y, bw, bh = boxes[i - 1]
        edges = earlier * (owners == i) * valid
        edges[:y+1] = edges[y+bh-1:] = 0
        edges[:, :x+1] = edges[:, x+bw-1:] = 0
        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            # findContours walks both sides of a thin seam. Keep a single pass
            # between its extreme points so zooming in still shows one guide.
            xy = contour[:, 0, :]
            axis = np.ptp(xy, axis=0).argmax()
            lo, hi = sorted((xy[:, axis].argmin(), xy[:, axis].argmax()))
            arc = min((contour[lo:hi+1], np.concatenate((contour[hi:], contour[:lo+1]))),
                      key=lambda part: cv2.arcLength(part, False))
            if cv2.arcLength(arc, False) < 20:
                continue
            pts = cv2.approxPolyDP(arc, 1.4, False).reshape(-1, 2)
            if len(pts) > 1:
                lines.append(np.round(pts / [w, h], 5).tolist())
    return sorted(lines, key=lambda line: min(x for x, y in line))
