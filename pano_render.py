"""Full-resolution panorama pixels: decode, correct, warp once and blend, in bounded memory.

pano_hugin aligns the frames and picks the seams on small previews. This module makes the pixels
that are kept, so a merge can stand in for its RAWs:

  - Exposure comes from Sony's own shutter and ISO values. The EXIF ones are rounded to a third of
    a stop and were up to 20 % off between neighbouring frames.
  - Vignetting, distortion and lateral colour use the lens profile in the RAW. Lateral colour can
    only be corrected before the warp: afterwards it is no longer centred on anything.
  - Clipped channels are estimated from the unclipped ones, and nothing above the clip is cut off.
  - Distortion, lateral colour and projection are one Lanczos resample, not two in a row.
  - Frames are blended tile by tile with Laplacian pyramids, so 200+ megapixels need no more memory
    than 20.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

CLIP = 0.985          # fraction of the white level from which a photosite counts as clipped
GRID = 16             # the warp is smooth, so it is evaluated every GRID pixels and interpolated
LEVELS = 8            # pyramid levels: the widest band blends over about 2^LEVELS pixels
PAD = 2 << LEVELS     # tile margin that keeps every level of neighbouring tiles identical
TILE = 3072


# ---------------------------------------------------------------- metadata

@dataclass
class Lens:
    dist: np.ndarray | None = None
    vignette: np.ndarray | None = None
    ca_red: np.ndarray | None = None
    ca_blue: np.ndarray | None = None
    model: str = ""
    focal_35mm: float = 35.0


@dataclass
class Frame:
    path: Path
    exposure: float
    lens: Lens = field(default_factory=Lens)
    make: str = ""
    model: str = ""
    iso: float = 100.0
    flip: int = 0       # LibRaw's code


def _knots(value, count):
    """Sony writes the number of values first: "16 11 1 -12 ..."."""
    try:
        v = [float(x) for x in str(value).split()]
    except ValueError:
        return None
    return np.array(v[1:], np.float32) if len(v) == count + 1 and v[0] == count else None


def read_frames(paths) -> list[Frame]:
    tags = ["ExposureTime", "FNumber", "ISO", "FocalLength", "FocalLengthIn35mmFormat", "FocalLength35efl", "LensModel",
            "Make", "Model", "Sony:SonyExposureTime2", "Sony:SonyISO", "DistortionCorrParams", "VignettingCorrParams",
            "ChromaticAberrationCorrParams", "Orientation"]
    out = subprocess.run(["exiftool", "-j", "-n", *(f"-{t}" for t in tags), *map(str, paths)],
                         capture_output=True, text=True, check=True).stdout
    frames = []
    for path, m in zip(paths, json.loads(out), strict=True):
        ca = _knots(m.get("ChromaticAberrationCorrParams"), 32)
        # Canon records no 35mm equivalent. exiftool works one out from the size of the sensor.
        focal = float(m.get("FocalLengthIn35mmFormat") or m.get("FocalLength35efl") or m.get("FocalLength") or 35)
        lens = Lens(_knots(m.get("DistortionCorrParams"), 16), _knots(m.get("VignettingCorrParams"), 16),
                    None if ca is None else ca[:16], None if ca is None else ca[16:],
                    str(m.get("LensModel") or ""), focal)
        frames.append(Frame(Path(path), exposure(m), lens,
                            str(m.get("Make") or "").strip(), str(m.get("Model") or "").strip(),
                            float(m.get("ISO") or 100), {3: 3, 6: 6, 8: 5}.get(m.get("Orientation"), 0)))
    return frames


def common_flip(frames) -> int:
    """The camera guesses its orientation, and pointed up or down it changes its mind mid-sequence."""
    flips = [f.flip for f in frames]
    return max(flips, key=flips.count)


def exposure(m: dict) -> float:
    """Relative exposure from the camera's unrounded shutter and ISO, where they agree with EXIF."""
    def pick(fine, coarse, default):
        coarse = float(m.get(coarse) or default)
        fine = float(m.get(fine) or 0)
        return fine if 0.75 < fine / coarse < 1.34 else coarse
    t = pick("SonyExposureTime2", "ExposureTime", 1.0)
    iso = pick("SonyISO", "ISO", 100.0)
    return t * iso / float(m.get("FNumber") or 1.0) ** 2


# ---------------------------------------------------------------- decode

def interp(r, knots):
    return np.interp(r, np.linspace(0, 1, len(knots)), knots).astype(np.float32)


def vignette_gain(r, knots):
    """Measured on overlapping frames: this reading of the profile fits at a strength of 1.00."""
    pos = (np.arange(len(knots)) + 0.5) / (len(knots) - 1)
    return 2.0 ** (-2 * (0.5 - 2.0 ** (np.interp(r, pos, knots) / 8192 - 1)))


def _radius_sq(w, h, x, y):
    cx, cy = (w - 1) / 2, (h - 1) / 2
    return ((x - cx) ** 2 + (y - cy) ** 2) / (cx * cx + cy * cy)


def decode(path, lens: Lens, neutral, flip: int | None = None) -> tuple[np.ndarray, float]:
    """Camera RGB (float32, 1.0 = sensor clip at the image centre) with clipped channels estimated,
    and the fraction of pixels that needed it."""
    import rawpy

    from linear_dng import camera_rgb
    with rawpy.imread(str(path)) as raw:
        rgb = camera_rgb(raw, neutral, flip=flip)
    recovered = recover_highlights(rgb, neutral)
    if lens.vignette is not None:
        h, w = rgb.shape[:2]
        # Tabulated over r^2, which is linear in both coordinates.
        table = vignette_gain(np.sqrt(np.linspace(0, 1, 4096)), lens.vignette).astype(np.float32)
        x2 = _radius_sq(w, h, np.arange(w), (h - 1) / 2)
        for y in range(h):
            r2 = x2 + _radius_sq(w, h, (w - 1) / 2, y)
            rgb[y] *= table[np.minimum((r2 * 4095 + 0.5).astype(np.int32), 4095)][:, None]
    return rgb, recovered


def recover_highlights(rgb, neutral) -> float:
    """Estimate clipped channels in place and return the fraction of pixels touched.

    After white balance the channels clip one after another, so the one that clips first (usually
    green) is estimated from the other two, and once two are gone the last one sets a neutral white.
    Estimates only ever raise a value."""
    import cv2
    g = 1 / np.maximum(np.asarray(neutral, np.float32), 0.05)
    hi, mid, lo = np.argsort(-g)
    clipped_any = (rgb[..., lo] >= CLIP) | (rgb[..., mid] >= CLIP) | (rgb[..., hi] >= CLIP)
    if not clipped_any.any():
        return 0.0
    cbrt_mean = lambda a, b: ((np.cbrt(np.maximum(a, 0)) + np.cbrt(np.maximum(b, 0))) / 2) ** 3
    # The colour just outside the clipped area corrects the estimate inside it.
    small = cv2.resize(rgb, None, fx=1 / 8, fy=1 / 8, interpolation=cv2.INTER_AREA) * g
    top = cv2.resize(rgb.max(axis=-1), small.shape[1::-1], interpolation=cv2.INTER_AREA)
    use = ((small[..., lo] > 0.4 * g[lo]) & (top < 0.9)).astype(np.float32)
    ratio = small[..., lo] / np.maximum(cbrt_mean(small[..., hi], small[..., mid]), 1e-4)
    ratio = np.clip(ratio, 0.6, 1.6)
    num, den = cv2.GaussianBlur(ratio * use, (0, 0), 24), cv2.GaussianBlur(use, (0, 0), 24)
    overall = float((ratio * use).sum() / use.sum()) if use.sum() > 20 else 1.0
    ratio = (num + 0.01 * overall) / (den + 0.01)
    ys, xs = np.nonzero(clipped_any)
    k = ratio[np.minimum(ys // 8, ratio.shape[0] - 1), np.minimum(xs // 8, ratio.shape[1] - 1)]
    v = rgb[ys, xs]
    c = v >= CLIP
    v = v * g
    v[:, mid] = np.where(c[:, mid], np.maximum(v[:, mid], v[:, hi]), v[:, mid])
    # The correction fades out as the second channel nears its own clip: beyond it white is neutral.
    k = 1 + (k - 1) * np.clip((1 - rgb[ys, xs, mid]) / 0.3, 0, 1)
    v[:, lo] = np.where(c[:, lo], np.maximum(v[:, lo], cbrt_mean(v[:, hi], v[:, mid]) * k), v[:, lo])
    rgb[ys, xs] = v / g
    return float(len(ys) / clipped_any.size)


# ---------------------------------------------------------------- geometry (Hugin's conventions)

@dataclass
class Canvas:
    proj: int       # 0 rectilinear, 1 cylindrical, 2 equirectangular
    width: int      # of the uncropped canvas
    height: int
    hfov: float     # degrees
    left: int = 0   # the cropped area that is rendered
    top: int = 0
    right: int = 0
    bottom: int = 0

    @property
    def focal(self):
        v = math.radians(self.hfov)
        return self.width / 2 / math.tan(v / 2) if self.proj == 0 else self.width / v

    def scaled(self, k: int) -> "Canvas":
        return Canvas(self.proj, self.width * k, self.height * k, self.hfov,
                      self.left * k, self.top * k, self.right * k, self.bottom * k)

    def rays(self, x, y):
        a = (x + self.left - self.width / 2 + 0.5) / self.focal
        b = (y + self.top - self.height / 2 + 0.5) / self.focal
        if self.proj == 0:
            return a, b, np.ones_like(a)
        if self.proj == 1:
            return np.sin(a), b, np.cos(a)
        return np.sin(a) * np.cos(b), np.sin(b), np.cos(a) * np.cos(b)

    def points(self, d):
        x, y, z = d
        if self.proj == 0:
            z = np.where(z > 1e-6, z, np.nan)
            a, b = x / z, y / z
        elif self.proj == 1:
            a, b = np.arctan2(x, z), y / np.hypot(x, z)
        else:
            a, b = np.arctan2(x, z), np.arcsin(y / np.sqrt(x * x + y * y + z * z))
        return (a * self.focal + self.width / 2 - 0.5 - self.left,
                b * self.focal + self.height / 2 - 0.5 - self.top)


def rotation(yaw, pitch, roll):
    """Camera to panorama axes (x right, y down, z ahead) for Hugin's yaw, pitch and roll in degrees."""
    y, p, r = np.radians([yaw, pitch, roll])
    rz = np.array([[np.cos(r), -np.sin(r), 0], [np.sin(r), np.cos(r), 0], [0, 0, 1]])
    rx = np.array([[1, 0, 0], [0, np.cos(p), -np.sin(p)], [0, np.sin(p), np.cos(p)]])
    ry = np.array([[np.cos(y), 0, np.sin(y)], [0, 1, 0], [-np.sin(y), 0, np.cos(y)]])
    return ry @ rx @ rz


def read_canvas(pto: str) -> Canvas:
    p = next(line for line in pto.splitlines() if line.startswith("p "))
    get = lambda k: float(re.search(rf" {k}([-\d.]+)", p).group(1))
    w, h = int(get("w")), int(get("h"))
    s = re.search(r" S(-?\d+),(-?\d+),(-?\d+),(-?\d+)", p)
    l, r, t, b = map(int, s.groups()) if s else (0, w, 0, h)
    return Canvas(int(get("f")), w, h, get("v"), l, t, r, b)


# ---------------------------------------------------------------- warp

def frame_box(canvas: Canvas, rot, hfov, w, h):
    """The part of the rendered area a frame can touch: x0, y0, x1, y1."""
    f = w / 2 / math.tan(math.radians(hfov) / 2)
    gx, gy = np.meshgrid(np.linspace(-0.02 * w, 1.02 * w, 65), np.linspace(-0.02 * h, 1.02 * h, 65))
    d = rot @ np.stack([(gx - (w - 1) / 2) / f, (gy - (h - 1) / 2) / f, np.ones_like(gx)]).reshape(3, -1)
    x, y = canvas.points(d)
    ok = np.isfinite(x) & np.isfinite(y)
    W, H = canvas.right - canvas.left, canvas.bottom - canvas.top
    if np.ptp(x[ok]) > canvas.width * 0.9 and canvas.proj:
        raise RuntimeError("a frame crosses the back of the panorama")
    return (max(0, int(np.floor(x[ok].min())) - 2), max(0, int(np.floor(y[ok].min())) - 2),
            min(W, int(np.ceil(x[ok].max())) + 3), min(H, int(np.ceil(y[ok].max())) + 3))


def warp(rgb, lens: Lens, canvas: Canvas, rot, hfov, box, shift=None, rows: int = 1024):
    """Resample one frame onto its box of the canvas: float32 RGB and a uint8 valid mask.

    shift(x, y) returns local offsets in canvas pixels. It must vary slowly: it is sampled every
    8 * GRID pixels."""
    import cv2
    h, w = rgb.shape[:2]
    f = w / 2 / math.tan(math.radians(hfov) / 2)
    cx, cy = (w - 1) / 2, (h - 1) / 2
    x0, y0, x1, y1 = box
    out = np.zeros((y1 - y0, x1 - x0, 3), np.float32)
    valid = np.zeros((y1 - y0, x1 - x0), np.uint8)
    planes = [np.ascontiguousarray(rgb[..., c]) for c in range(3)]
    n = (x1 - x0 + GRID - 1) // GRID
    # Nodes sit at the centres of GRID x GRID blocks, plus one block all round, so that a plain
    # bilinear resize gives the values in between.
    nx = x0 + (np.arange(-1, n + 1) + 0.5) * GRID - 0.5
    if shift is not None:
        coarse = 8 * GRID
        sx = np.arange(x0 - 2 * coarse, x1 + 3 * coarse, coarse, dtype=np.float64)
        sy = np.arange(y0 - 2 * coarse, y1 + 3 * coarse, coarse, dtype=np.float64)
        shifts = [np.asarray(v, np.float32) for v in shift(*np.meshgrid(sx, sy))]
    for a in range(0, y1 - y0, rows):
        b = min(a + rows, y1 - y0)
        m = (b - a + GRID - 1) // GRID
        ny = y0 + a + (np.arange(-1, m + 1) + 0.5) * GRID - 0.5
        gx, gy = np.meshgrid(nx, ny)
        if shift is not None:
            u, v = ((gx - sx[0]) / coarse).astype(np.float32), ((gy - sy[0]) / coarse).astype(np.float32)
            gx, gy = (g + cv2.remap(q, u, v, cv2.INTER_CUBIC) for g, q in zip((gx, gy), shifts))
        d = rot.T @ np.stack(canvas.rays(gx, gy)).reshape(3, -1)
        z = np.where(d[2] > 1e-3, d[2], 1e-3)
        dx, dy = (f * d[0] / z).reshape(gx.shape), (f * d[1] / z).reshape(gx.shape)
        r = np.hypot(dx, dy) / math.hypot(cx, cy)
        base = 1 + (interp(np.minimum(r, 1), lens.dist) / 16384 if lens.dist is not None else 0)
        ahead = (d[2] > 1e-3).reshape(gx.shape) & (r < 1.3)
        keep = None
        for c, ca in enumerate((lens.ca_red, None, lens.ca_blue)):
            s = base * (1 + interp(np.minimum(r, 1), ca) / 2097152) if ca is not None else base
            mx, my = (cv2.resize(np.where(ahead, q, -1e4).astype(np.float32), None, fx=GRID, fy=GRID,
                                 interpolation=cv2.INTER_LINEAR)[GRID:GRID + b - a, GRID:GRID + x1 - x0]
                      for q in (cx + dx * s, cy + dy * s))
            ok = (mx >= 1) & (mx <= w - 2) & (my >= 1) & (my <= h - 2)
            keep = ok if keep is None else keep & ok
            out[a:b, :, c] = cv2.remap(planes[c], mx, my, cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)
        out[a:b][~keep] = 0
        valid[a:b] = keep
    return out, valid


# ---------------------------------------------------------------- blend

def fill_outside(img, valid):
    """Continue an image smoothly past its valid area (pull-push), so pyramids see no edge there."""
    import cv2
    if valid.all():
        return img
    levels = []
    a, m = img * valid[..., None], valid.astype(np.float32)
    while min(m.shape) > 2 and len(levels) < 12:
        levels.append((a, m))
        a, m = cv2.pyrDown(a), cv2.pyrDown(m)
        k = 1 / np.maximum(m, 1e-6)
        a, m = a * k[..., None], (m > 1e-3).astype(np.float32)
        a *= m[..., None]
    if not m.all():
        mean = (a * m[..., None]).sum((0, 1)) / max(m.sum(), 1)
        a = np.where(m[..., None] > 0, a, mean)
    a = a.astype(np.float32)
    for b, m in reversed(levels):
        up = cv2.pyrUp(a, dstsize=m.shape[::-1])
        a = np.where(m[..., None] > 0, b, up)
    return a


def blend_tile(parts):
    """parts: (image, owner mask) pairs of one size, whose masks add up to 1 everywhere. Any iterable:
    each pair is let go before the next is asked for."""
    import cv2
    acc = None
    for img, mask in parts:
        pyr = []
        for _ in range(LEVELS):
            small = cv2.pyrDown(img)
            band = img - cv2.pyrUp(small, dstsize=img.shape[1::-1])
            band *= mask[..., None]
            pyr.append(band)
            img, mask = small, cv2.pyrDown(mask)
        pyr.append(img * mask[..., None])
        if acc is None:
            acc = pyr
        else:
            for a, b in zip(acc, pyr):
                a += b
        del img, mask, small, band, pyr
    out = acc.pop()
    while acc:
        band = acc.pop()
        out = cv2.pyrUp(out, dstsize=band.shape[1::-1])
        out += band
    return out


def seam_points(owners, k: int, spacing: int):
    """(x, y, frame a, frame b) every so often along the borders of the owner map, in canvas pixels."""
    out, taken = [], set()
    for axis in (0, 1):
        a = owners[:, :-1] if axis else owners[:-1]
        b = owners[:, 1:] if axis else owners[1:]
        ys, xs = np.nonzero(a != b)
        for y, x, i, j in zip(ys * k, xs * k, a[ys, xs], b[ys, xs]):
            cell = (y // spacing, x // spacing, min(i, j), max(i, j))
            if cell not in taken:
                taken.add(cell)
                out.append((int(x), int(y), int(i), int(j)))
    return out


def seam_errors(frames, points, size: int = 128, linear: bool = True):
    """How far the two frames of each seam point are out of register there: x, y, i, j, dx, dy, trust.

    What frame i shows at p, frame j shows at p + (dx, dy). Only places with enough texture to tell
    are returned. trust is the correlation peak. frames: (box, green plane or RGB, valid)."""
    import cv2
    window = cv2.createHanningWindow((size, size), cv2.CV_32F)
    half, out = size // 2, []
    for x, y, i, j in points:
        pair = []
        for f in (i, j):
            (x0, y0, x1, y1), image, valid = frames[f]
            l, t = x - half - x0, y - half - y0
            if l < 0 or t < 0 or l + size > x1 - x0 or t + size > y1 - y0 or not valid[t:t + size, l:l + size].all():
                break
            g = image[t:t + size, l:l + size]
            g = np.asarray(g[..., 1] if g.ndim == 3 else g, np.float32)
            if linear:
                g = np.sqrt(np.maximum(g, 0))
            pair.append(g - cv2.GaussianBlur(g, (0, 0), 12))
        if len(pair) < 2 or min(float(p.std()) for p in pair) < 0.004:
            continue
        (dx, dy), trust = cv2.phaseCorrelate(pair[0], pair[1], window)
        if trust > 0.12 and max(abs(dx), abs(dy)) < size / 3:
            out.append((x, y, i, j, dx, dy, trust))
    return np.array(out, np.float64).reshape(-1, 7)


def seam_mismatch(frames, owners, step: int = 8, sigma: float = 7.5, contrast: float = 0.04) -> float:
    """The share of all seams along which the two frames show different things.

    Waves, leaves and a few pixels of parallax don't count: only large shapes are compared, those a
    few hundred pixels wide. It is what tells a face that turned between two shots from a sweep.
    frames: (box, green plane, valid) at the size of the owner map. step: pixels averaged into one."""
    import cv2
    blur = lambda v, s: cv2.GaussianBlur(v, (0, 0), s)
    H, W = owners.shape[0] // step, owners.shape[1] // step
    own = owners[step // 2::step, step // 2::step][:H, :W]
    borders = {}
    for a, b, dy, dx in ((own[:, :-1], own[:, 1:], 0, 1), (own[:-1], own[1:], 1, 0)):
        ys, xs = np.nonzero(a != b)
        for y, x, i, j in zip(ys, xs, a[ys, xs], b[ys, xs]):
            borders.setdefault((min(i, j), max(i, j)), []).append((y, x))
    small = {}

    def plane(i):
        if i not in small:
            (x0, y0, x1, y1), image, valid = frames[i]
            full = np.zeros((2, H * step, W * step), np.float32)
            l, t, r, b = max(0, x0), max(0, y0), min(W * step, x1), min(H * step, y1)
            ok = valid[t - y0:b - y0, l - x0:r - x0]
            full[0, t:b, l:r], full[1, t:b, l:r] = np.where(ok, image[t - y0:b - y0, l - x0:r - x0], 0), ok
            small[i] = [cv2.resize(v, (W, H), interpolation=cv2.INTER_AREA) for v in full]
        return small[i]

    bad = total = 0
    for (i, j), at in borders.items():
        (a, ma), (b, mb) = plane(i), plane(j)
        both = ((ma > .99) & (mb > .99)).astype(np.float32)
        near = blur(both, sigma / 2)
        at = np.array([(y, x) for y, x in at if near[y, x] > .1])
        total += len(at)
        if not len(at):
            continue
        mean = lambda v, s: blur(v * both, s) / np.maximum(blur(both, s), 1e-3)
        a, b = (mean(v, sigma / 2) - mean(v, 3 * sigma) for v in (a, b))
        aa, bb, ab = (mean(v, 2 * sigma)[at[:, 0], at[:, 1]] for v in (a * a, b * b, a * b))
        bad += int(((np.maximum(aa, bb) > contrast ** 2) & (ab < .5 * np.sqrt(aa * bb))).sum())
    return bad / max(total, 1)


def followed(frames, tile: int = 40, near: int = 8, contrast: float = 0.02, match: float = 0.6,
             better: float = 0.3, drift: int = 4, reach: int = 45) -> float:
    """How much of the picture the camera followed instead of sweeping past: 0 for scenery alone.

    Someone kept in view while the camera turns stays put in the frame, so they look right where the
    camera went and wrong where the scene is. A panorama would often show them more than once.
    Counted are touching tiles that moved alike and keep their part of the frame from one pair of
    frames to the next, as tiles per pair. frames: (box, green plane, valid) in the order taken."""
    import cv2
    # Every camera's frames are brought to about 1000 pixels across, the size the limits were set at.
    s = max(1, round(math.sqrt(np.median([valid.sum() for _, _, valid in frames])) / 800))
    small = []
    for (x0, y0, _, _), image, valid in frames:
        x, y = -(-x0 // s), -(-y0 // s)  # whole small pixels on one shared grid
        image, valid = image[y * s - y0:, x * s - x0:], valid[y * s - y0:, x * s - x0:]
        h, w = image.shape[0] // s, image.shape[1] // s
        valid = valid[:h * s, :w * s].reshape(h, s, w, s).all((1, 3))
        image = cv2.resize(image[:h * s, :w * s].astype(np.float32), (w, h), interpolation=cv2.INTER_AREA)
        small.append((x, y, np.where(valid, image, 0), valid))

    def find(patch, x, y, r, frame):
        """The best match of a patch within r pixels of a place on the canvas: how good, and how far off."""
        fx, fy, image, _ = frame
        l, t = max(0, x - fx - r), max(0, y - fy - r)
        area = image[t:max(0, y - fy + tile + r), l:max(0, x - fx + tile + r)]
        if min(area.shape) < tile:
            return 0.0, 0, 0
        _, best, _, (mx, my) = cv2.minMaxLoc(cv2.matchTemplate(area, patch, cv2.TM_CCOEFF_NORMED))
        return best, l + mx - (x - fx), t + my - (y - fy)

    def travelled(one, two):
        """{corner of a tile: how far it moved beyond the camera} for the tiles that went with the camera."""
        (ax, ay, a, va), (bx, by, b, vb) = one, two
        turn = round(bx - ax + (b.shape[1] - a.shape[1]) / 2), round(by - ay + (b.shape[0] - a.shape[0]) / 2)
        far, out = int(max(12, .4 * math.hypot(*turn))), {}
        for y in range(0, a.shape[0] - tile + 1, tile // 2):
            for x in range(0, a.shape[1] - tile + 1, tile // 2):
                i, j = y + ay - by, x + ax - bx
                if min(i, j) < near or i + tile + near > b.shape[0] or j + tile + near > b.shape[1]:
                    continue
                patch = a[y:y + tile, x:x + tile]
                if (not va[y:y + tile, x:x + tile].all() or not vb[i:i + tile, j:j + tile].all()
                        or patch.std() < contrast):
                    continue
                moved, dx, dy = find(patch, x + ax + turn[0], y + ay + turn[1], far, two)
                if moved > match and moved - find(patch, x + ax, y + ay, near, two)[0] > better:
                    out[x, y] = dx, dy
        return out

    most, before, half = 0, [], tile // 2
    for one, two in zip(small, small[1:]):
        left, now = travelled(one, two), []
        while left:
            edge, group = [left.popitem()], []
            while edge:
                (x, y), (dx, dy) = edge.pop()
                group.append((x, y, dx, dy))
                for at in [(x + i, y + j) for i in (-half, 0, half) for j in (-half, 0, half)]:
                    if at in left and max(abs(left[at][0] - dx), abs(left[at][1] - dy)) <= drift:
                        edge.append((at, left.pop(at)))
            x, y, dx, dy = np.mean(group, axis=0)
            x, y = x - one[2].shape[1] / 2, y - one[2].shape[0] / 2
            size = len(group) + max((n for n, u, v in before if math.hypot(x - u, y - v) <= reach), default=0)
            now.append((size, x + dx, y + dy))
            most = max(most, size)
        before = now
    return most / max(3, len(small) - 1)  # two frames alone can match by chance


class LocalShifts:
    """Smooth per-frame corrections that bring neighbouring frames into register along their seams.

    Frames shot by hand are never turned about the lens exactly, so near and far parts cannot all
    line up in one global fit. Each frame gives way by half of what is measured at a seam, fading
    out over reach pixels, so the detail inside a frame is only ever moved, never blended."""

    def __init__(self, joins, reach: float, rounds: int = 30):
        self.reach, self.frames = reach, {}
        joins = self._agreeing(joins)
        self.joins = joins
        if not len(joins):
            return
        xy, d = joins[:, :2], joins[:, 4:6]
        ends = joins[:, 2:4].astype(int)
        weight = np.sqrt(joins[:, 6])
        index = {}
        for f in np.unique(ends):
            k = np.nonzero((ends == f).any(axis=1))[0]
            self.frames[f] = [xy[k], weight[k], np.zeros((len(k), 2))]
            index[f] = k, self._kernel(xy[k], xy[k], weight[k])
        left = d.copy()
        for _ in range(rounds):
            moved = np.zeros_like(d)
            for f, (k, kernel) in index.items():
                sign = np.where(ends[k, 1] == f, 1.0, -1.0)[:, None]
                step = 0.5 * sign * left[k]
                self.frames[f][2] += step
                moved[k] += sign * (kernel @ step)
            left -= moved
        self.left = left

    def _kernel(self, at, xy, weight):
        q = ((at[:, None] - xy[None]) ** 2).sum(-1) / (2 * self.reach ** 2)
        g = np.exp(-q) * weight
        return g / (g.sum(axis=1, keepdims=True) + 0.15)

    @staticmethod
    def _agreeing(joins, near: float = 6, tolerance: float = 3.0):
        """Drop measurements that their neighbours on the same seam contradict: waves, leaves, people."""
        keep = np.zeros(len(joins), bool)
        for pair in {(i, j) for i, j in joins[:, 2:4]}:
            k = np.nonzero((joins[:, 2:4] == pair).all(axis=1))[0]
            for n in k:
                order = k[np.argsort(((joins[k, :2] - joins[n, :2]) ** 2).sum(1))][:int(near) + 1]
                if len(order) < 4:
                    continue
                middle = np.median(joins[order, 4:6], axis=0)
                spread = np.median(np.abs(joins[order, 4:6] - middle))
                keep[n] = np.abs(joins[n, 4:6] - middle).max() <= tolerance and spread <= tolerance
        return joins[keep]

    def at(self, frame, x, y):
        """Offsets (dx, dy) to add to canvas coordinates before looking them up in a frame."""
        if frame not in self.frames:
            return np.zeros_like(x), np.zeros_like(y)
        xy, weight, value = self.frames[frame]
        points = np.c_[np.ravel(x), np.ravel(y)]
        out = np.concatenate([self._kernel(points[n:n + 4096], xy, weight) @ value
                              for n in range(0, len(points), 4096)])
        return out[:, 0].reshape(np.shape(x)), out[:, 1].reshape(np.shape(y))


def compose(frames, owner, width, height, emit):
    """Blend warped frames tile by tile.

    frames: list of (box, image, valid) with array-likes (memory maps are fine).
    owner(x0, y0, x1, y1): index map saying which frame each pixel comes from.
    emit(x0, y0, block): receives finished float32 blocks."""
    step = 1 << LEVELS
    up = lambda v: (v + step - 1) // step * step
    for ty in range(0, height, TILE):
        for tx in range(0, width, TILE):
            ex, ey = min(tx + TILE, width), min(ty + TILE, height)
            # Margins start on multiples of 2^LEVELS so every tile samples the pyramids alike.
            ax, ay = max(0, tx - PAD), max(0, ty - PAD)
            bx, by = ax + up(min(width, ex + PAD) - ax), ay + up(min(height, ey + PAD) - ay)
            own = owner(ax, ay, bx, by)

            def part(i):
                (x0, y0, x1, y1), image, valid = frames[i]
                img = np.zeros((by - ay, bx - ax, 3), np.float32)
                ok = np.zeros((by - ay, bx - ax), np.uint8)
                l, t, r, b = max(ax, x0), max(ay, y0), min(bx, x1), min(by, y1)
                if l < r and t < b:
                    img[t - ay:b - ay, l - ax:r - ax] = image[t - y0:b - y0, l - x0:r - x0]
                    ok[t - ay:b - ay, l - ax:r - ax] = valid[t - y0:b - y0, l - x0:r - x0]
                return fill_outside(img, ok), (own == i).astype(np.float32)

            # One frame at a time: a slow sweep has ten and more in one tile, a quarter of a GB each.
            emit(tx, ty, blend_tile(map(part, np.unique(own)))[ty - ay:ey - ay, tx - ax:ex - ax])
