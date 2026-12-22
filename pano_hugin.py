"""Panorama stitching with Hugin: control points, alignment and enblend seams -> 16-bit linear DNG.

Replaces pano_merge's OpenCV stitcher (DAN-474), which hitched at seams, left horizons tilted and
dropped heavily overlapping frames. pano_merge still provides the RAW decoder, the EXIF readers and
the DNG writer, and is the fallback in merge_pipeline if this fails.

  1. Decode the ARWs camera-native linear (locked white balance, EXIF exposure), then apply Sony's
     distortion profile at the strength the camera records (knots / 2^14 over the half-diagonal).
  2. Hugin aligns on 16-bit gamma previews: cpfind -> cpclean -> yaw/pitch/roll plus one shared
     field of view (weakly connected frames placed from their neighbours) -> photometric fit ->
     level the sweep -> pick the projection.
  3. The same project renders the linear frames with a linear response. Every frame is kept.
     enblend picks the seams on the previews and reuses them for the linear blend.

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
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

TOOLS = ("pto_gen", "cpfind", "cpclean", "pto_var", "autooptimiser", "pano_modify", "nona", "enblend")
DIST_DIV = 16384.0  # Sony DistortionCorrParams are in units of 2^-14
WEAK_CPS = 8        # a frame with fewer control points than this only gets its yaw fitted
FOV_TOL = 0.06      # the fitted field of view may differ this much from the lens value
MAX_ROLL = 25.0     # handheld single-row sweeps stay within a few degrees of roll
TOOL_TIMEOUT = 1200
DECODE_WORKERS = 3  # each decode holds a half-size float frame and its remap maps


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


def choose_projection(text: str) -> int:
    """0 = rectilinear (narrow panoramas, or tilted-up architecture up to 110 deg), else 1 = cylindrical."""
    im = pto_images(text)
    yaw, pitch = [d["y"] for d in im], [d["p"] for d in im]
    hfov = (max(yaw) - min(yaw)) + im[0]["v"]
    return 0 if hfov <= 75 or (hfov <= 110 and abs(float(np.mean(pitch))) >= 10) else 1


def sweep_tilt_deg(text: str) -> float | None:
    """Roll (deg) that makes pitch constant along the sweep, or None for multi-row or short sets.
    Hugin's straighten levels by the cameras' mean up vector, so handheld roll leaves the sweep
    plane tilted and the horizon slopes. People pan about a vertical axis, so a single-row sweep
    should have constant pitch (the same idea as OpenCV's wave correction)."""
    im = pto_images(text)
    if len(im) < 3:
        return None
    y = np.radians([d["y"] for d in im])
    p = np.radians([d["p"] for d in im])
    k, c = np.polyfit(y, p, 1)
    if np.degrees(np.std(p - (k * y + c))) > 2.0:  # multi-row: leave it to Hugin
        return None
    return float(np.degrees(k))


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
    fov_reset = abs(v_fit / hfov0 - 1) > FOV_TOL
    if fov_reset:
        run(f"pto_var --set v={hfov0:.4f} -o c_fov.pto c.pto")
        fit("c_fov.pto", "y,p,r")
    if weak:
        pos = weak_frame_positions(pto_images(run.text("c5.pto")), weak)
        sets = ",".join(f"y{k}={y:.4f},p{k}={p:.4f},r{k}={r:.4f}" for k, (y, p, r) in pos.items())
        run(f"pto_var --set {sets} -o c6.pto c5.pto")
        yaw_only = ",".join(f"y{k}" for k in weak if cps[k] > 0)
        if yaw_only:
            run(f"pto_var --opt {yaw_only} -o c7.pto c6.pto")
            run("autooptimiser -n -o c5.pto c7.pto")
        else:
            shutil.copy(run.work / "c6.pto", run.work / "c5.pto")
    max_roll = max(abs(d["r"]) for d in pto_images(run.text("c5.pto")))
    if max_roll > MAX_ROLL:
        raise RuntimeError(f"alignment diverged: frame roll up to {max_roll:.0f} deg")
    return {"cps_per_frame": cps, "weak_frames": weak, "fov_fit_ratio": round(v_fit / hfov0, 4),
            "fov_reset_to_lens": fov_reset}


def level_sweep(run: _Run, src: str, dst: str) -> float:
    """Apply sweep_tilt_deg as a global roll (two passes, since the roll also nudges the yaws)."""
    shutil.copy(run.work / src, run.work / dst)
    total = 0.0
    for _ in range(2):
        r = sweep_tilt_deg(run.text(dst))
        if r is None or abs(r) < 0.02:
            break
        run(f"pano_modify --rotate=0,0,{r:.4f} -o {dst} {dst}")
        total += r
    return total


def stitch_panorama_dng(arw_paths: list[Path], out_dng: Path, half_size: bool = True) -> dict:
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

    import pano_merge as pm

    t0 = time.perf_counter()
    run = _Run(work)
    lens = pm.read_sony_lens_and_exif(arw_paths[0])
    ev = pm.read_exif_exposure_multipliers(arw_paths)
    with rawpy.imread(str(arw_paths[len(arw_paths) // 2])) as r0:
        wb = list(r0.camera_whitebalance)

    maps: dict = {}
    maps_lock = threading.Lock()

    def decode(i: int):
        """Write lin_<i>.tif (linear RGB + valid-pixel alpha); return its 99.9th percentile and colour info."""
        lin, _, info = pm.decode_arw_camera_native(arw_paths[i], None, None, locked_wb=wb, ev_mult=ev[i],
                                                   half_size=half_size, preview=False)
        h, w = lin.shape[:2]
        with maps_lock:
            if (w, h) not in maps:
                mx, my = undistort_maps(w, h, lens["dist_knots"])
                # The correction pulls the corners in from past the sensor edge: mask those pixels.
                valid = ((mx >= 0) & (mx <= w - 1) & (my >= 0) & (my <= h - 1)).astype(np.float32)
                maps[(w, h)] = (mx, my, valid)
            mx, my, valid = maps[(w, h)]
        lin = cv2.remap(lin, mx, my, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        cv2.imwrite(str(work / f"lin_{i:03d}.tif"), np.dstack([lin[..., ::-1], valid]).astype(np.float32))
        return float(np.percentile(lin.max(axis=-1), 99.9)), info, (w, h)

    with ThreadPoolExecutor(min(DECODE_WORKERS, len(arw_paths)) if half_size else 1) as ex:
        decoded = list(ex.map(decode, range(len(arw_paths))))
    maps.clear()
    w, h = decoded[0][2]
    color_info = decoded[len(decoded) // 2][1]
    # Alignment previews share one gain, set by the brightest frame so none clips: clipping skews
    # the photometric fit, which is then applied to the linear render.
    gain = 0.97 / max(max(d[0] for d in decoded), 1e-4)
    names = []
    for i in range(len(arw_paths)):
        bgra = cv2.imread(str(work / f"lin_{i:03d}.tif"), cv2.IMREAD_UNCHANGED)
        bgra[..., :3] = np.clip(bgra[..., :3] * gain, 0, 1) ** (1 / 2.2)
        # OpenCV compresses 16-bit TIFFs by default, which took four times as long to write.
        cv2.imwrite(str(work / f"prev_{i:03d}.tif"), (bgra * 65535).astype(np.uint16),
                    [cv2.IMWRITE_TIFF_COMPRESSION, 1])
        names.append(f"prev_{i:03d}.tif")
        del bgra
    decode_s = time.perf_counter() - t0

    f_px = lens["focal_35mm"] / 36.0 * max(w, h)
    hfov = math.degrees(2 * math.atan(w / 2 / f_px))
    run(f"pto_gen -p 0 -f {hfov:.4f} -o a.pto {' '.join(names)}")
    run("cpfind --multirow --sieve2size=10 -o b.pto a.pto")
    run("cpclean -o c.pto b.pto")
    align_info = robust_align(run, hfov)
    run("autooptimiser -m -l -s -o d.pto c5.pto")
    level_roll = level_sweep(run, "d.pto", "d1.pto")
    run(f"pano_modify --projection={choose_projection(run.text('d1.pto'))} --fov=AUTO --canvas=AUTO "
        "--crop=AUTOOUTSIDE -o e.pto d1.pto")
    align_s = time.perf_counter() - t0 - decode_s

    # Same geometry and photometrics for the linear frames. Rt1 = linear response, and the EMoR
    # coefficients the photometric fit set are zeroed, or nona applies that curve to the output.
    out_line = lambda t: re.sub(r'(?m)^(p .*?) n"[^"]*"', r'\1 n"TIFF_m c:NONE r:CROP"', t)
    e = run.text("e.pto")
    lin, n = re.subn(r'n"[^"]*prev_(\d+)\.tif"', lambda m: f'Rt1 n"{work}/lin_{m.group(1)}.tif"', e)
    if n != len(names):
        raise RuntimeError("frame name swap failed")
    lin = re.sub(r" Ra[-0-9.e]+ Rb[-0-9.e]+ Rc[-0-9.e]+ Rd[-0-9.e]+ Re[-0-9.e]+", " Ra0 Rb0 Rc0 Rd0 Re0", lin)
    (work / "lin.pto").write_text(out_line(lin))
    (work / "prev.pto").write_text(out_line(e))
    # Seams are chosen on the gamma previews (same geometry, so identical layer crops) and reused
    # for the linear blend. Chosen on linear data, enblend's seam cost ignores the shadows and
    # over-weights highlights, which ghosted a skier and stepped a surf line in testing.
    run("nona -m TIFF_m -o P_ prev.pto")
    run("enblend --save-masks=mask-%n.tif P_*.tif")  # no --output: masks only
    for f in work.glob("P_*.tif"):
        f.unlink()
    for f in work.glob("prev_*.tif"):
        f.unlink()
    run("nona -m TIFF_m -o L_ lin.pto")
    for f in work.glob("lin_*.tif"):
        f.unlink()
    run("enblend --load-masks=mask-%n.tif -o pano_lin.tif L_*.tif")
    for f in work.glob("L_*.tif"):
        f.unlink()
    blend_s = time.perf_counter() - t0 - decode_s - align_s

    pano = cv2.imread(str(work / "pano_lin.tif"), cv2.IMREAD_UNCHANGED)
    alpha = pano[..., 3] > 0 if pano.shape[-1] == 4 else None
    pano = pano[..., 2::-1]  # BGR(A) view. The DNG writer clips one strip at a time.
    if alpha is not None:
        pano[~alpha] = 0
    pm.write_linear_dng_16bit(out_dng, pano, arw_paths[len(arw_paths) // 2], color_info)
    m = re.search(r"(?m)^p f(\d+) w(\d+) h(\d+) v([\d.]+)", lin)
    proj = {"0": "rectilinear", "1": "cylindrical", "2": "equirectangular"}.get(m.group(1), m.group(1))
    from PIL import Image
    from review.panorama import safe_crop
    h, w = pano.shape[:2]
    crop = safe_crop(alpha) if alpha is not None else None
    try:
        seams = seam_lines(work, w, h, alpha)
    except (OSError, ValueError, Image.DecompressionBombError, cv2.error) as exc:
        # A diagnostic failure must never discard the finished Hugin DNG.
        import logging
        logging.getLogger(__name__).warning("Seam display unavailable: %s", exc)
        seams = []
    return {"crop": crop, "seams": seams, "full": not half_size,
            "ok": True, "pipeline": "hugin", "dng_path": str(out_dng), "proj": proj,
            "fov_deg": float(m.group(4)), "frames_used": len(arw_paths), "frames_total": len(arw_paths),
            "width": int(pano.shape[1]), "height": int(pano.shape[0]), "decode_s": round(decode_s, 1),
            "align_s": round(align_s, 1), "render_s": round(blend_s, 1),
            "total_s": round(time.perf_counter() - t0, 1), "lens_model": lens["lens_model"],
            "level_roll_deg": round(level_roll, 3), **align_info}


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
