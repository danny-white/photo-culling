"""An HDR merge and one of its RAWs, developed alike, for the phone to compare (DAN-554).

Every other picture of a photo is toned for itself: the RAW by LibRaw or the camera, the merge by its own
preview. Side by side, that shows two developments rather than two files. Here both go through the merge's
colours and white balance, the RAW is brought to the merge's exposure by what the two measured, and neither
is toned. They keep all their range, on a log scale, and the phone tones both the same way as you move
its sliders (`CompareTone` in CullingBayCore).

A pair is made once, in some seconds, and kept as files, so the server holds no full-size pictures
for it. Everything under the cache folder can be deleted at any time.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

VERSION = 1             # part of the cache's names: raise it when the pictures change
FIT_EDGE = 1616
TILE = 1024
MAX_CROP = 1600
KEEP = 40               # pairs on disk, about 65 MB each
PEAK = 28               # bytes a pixel while a pair is made
# JPEG XL distances. Stronger compression takes the grain out of dark areas, which is half of what there is to
# compare: at 0.3 a RAW lost 8% of it, at 0.6 15%; with these two in a row it keeps over 98%.
TILE_DISTANCE, CROP_DISTANCE = .05, .05

# The scale the pictures are stored in: code = log2(1 + (x + FLOOR) * SLOPE) / RANGE, for x with white at 1.
# Even steps of brightness above about 0.001, and noise a little below black survives.
FLOOR = 0.004
SLOPE = 1000.0
RANGE = math.log2(1 + (64 + FLOOR) * SLOPE)
# The base map: stops from middle grey, over this span.
MAP_LOW, MAP_HIGH = -10.0, 6.0
GREY = 0.18


def encode(x: np.ndarray) -> np.ndarray:
    code = np.log2(1 + np.maximum(x + np.float32(FLOOR), 0) * np.float32(SLOPE)) / np.float32(RANGE)
    return (np.minimum(code, 1) * 65535 + .5).astype(np.uint16)


def decode(code: np.ndarray) -> np.ndarray:
    return (np.exp2(code.astype(np.float32) * np.float32(RANGE / 65535)) - 1) / np.float32(SLOPE) - np.float32(FLOOR)


def luma(rgb: np.ndarray) -> np.ndarray:
    return rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)


def _jxl(picture: np.ndarray, distance: float) -> bytes:
    import imagecodecs
    return imagecodecs.jpegxl_encode(np.ascontiguousarray(picture), distance=distance, effort=3, numthreads=1)


def _fit(code: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """The linear picture at `size` (width, height), averaged as light and not as log values."""
    import cv2
    h, w = code.shape[:2]
    step = max(1, min(h // size[1], w // size[0]))
    small = np.empty((h // step, w // step, 3), np.float32)
    for y in range(0, h // step, 128):
        strip = decode(code[y * step:min(y + 128, h // step) * step, :w // step * step])
        small[y:y + 128] = cv2.resize(strip, (w // step, strip.shape[0] // step), interpolation=cv2.INTER_AREA)
    return cv2.resize(small, size, interpolation=cv2.INTER_AREA)


def read_merge(path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(codes, neutral, colour matrix) of a merge, at the brightness its own preview has."""
    import linear_dng
    with linear_dng._Merge(path) as merge:
        step, (h, w) = merge.step_for(50e6)
        sample = np.concatenate([t.reshape(-1, 3) for _, _, t in merge.tiles(16, every=3)])
        gain = np.float32(linear_dng.auto_gain(sample))
        out = np.zeros((h, w, 3), np.uint16)
        for y, x, tile in merge.tiles(step):
            tile = tile[:h - y, :w - x]
            out[y:y + tile.shape[0], x:x + tile.shape[1]] = encode(tile * gain)
        return out, merge.neutral, merge.cm


def read_raw(path, neutral, cm) -> np.ndarray:
    """A RAW's linear picture in the merge's colours, 1 = the sensor's clip point, as uint16 with
    linear_dng.PEDESTAL as black. Clipped highlights are neutral, not pink."""
    import rawpy

    import linear_dng
    from review import hdr_render
    colour = linear_dng.colour_matrix(neutral, cm)
    balance = np.asarray(neutral, np.float32)
    with rawpy.imread(str(path)) as raw:
        cam, scale = linear_dng.camera_rgb16(raw, neutral)
    for y in range(0, cam.shape[0], 256):
        strip = np.minimum((cam[y:y + 256].astype(np.float32) - linear_dng.PEDESTAL) * scale, 1)
        strip = hdr_render._neutralize_clipped(strip, balance) @ colour
        cam[y:y + 256] = np.clip(strip * 16384 + linear_dng.PEDESTAL + .5, 0, 65535)
    return cam


def base_map(light: np.ndarray) -> np.ndarray:
    """How bright each area is, in stops from middle grey: smooth within an area, sharp at its edges.
    The phone picks from it how much to lift or drop a pixel, so that detail keeps its contrast."""
    import cv2
    stops = np.log2(np.maximum(light, GREY * 2 ** MAP_LOW) / GREY).astype(np.float32)
    size = (max(light.shape) // 20,) * 2
    mean = cv2.blur(stops, size)
    spread = cv2.blur(stops * stops, size) - mean * mean
    slope = spread / (spread + 1.5)         # stops squared: smaller differences count as detail
    level = mean - slope * mean
    return np.clip(cv2.blur(slope, size) * stops + cv2.blur(level, size), MAP_LOW, MAP_HIGH)


def align(merge: np.ndarray, raw: np.ndarray) -> np.ndarray:
    """2 x 3: where a spot of the merge is on the RAW, both at fit size. Lightroom trims its merges and moves
    the frames of a handheld bracket. Without a good answer, the two are taken to share their middle."""
    import cv2
    still = np.eye(2, 3, dtype=np.float32)
    grey = [cv2.GaussianBlur(np.log2(np.clip(luma(p), .002, .5)).astype(np.float32), (0, 0), 1.5) for p in (merge, raw)]
    small = [cv2.resize(g, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA) for g in grey]
    found = still.copy()
    try:
        for pair, up in ((small, 2), (grey, 1)):
            _, found = cv2.findTransformECC(pair[0], pair[1], found, cv2.MOTION_AFFINE,
                                            (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5))
            found[:, 2] *= up
    except cv2.error:
        return still
    far = np.abs(found[:, :2] - still[:, :2]).max() > .05 or np.abs(found[:, 2]).max() > .1 * max(merge.shape)
    return still if far else found


def spots(merge: np.ndarray, raw: np.ndarray, clip: float) -> dict:
    """Where to look first, as fractions of the merge: `highlights` is detail the merge holds where the RAW
    is clipped, `shadows` is the darkest area that has detail. None where the photo has no such place."""
    import cv2
    h, w = merge.shape[:2]
    cell = max(8, w // 40)
    rows, cols = h // cell, w // cell
    cells = lambda v: cv2.resize(v[:rows * cell, :cols * cell].astype(np.float32), (cols, rows), interpolation=cv2.INTER_AREA)
    light = np.maximum(luma(merge), 1e-4)
    stops = np.log2(light / GREY).astype(np.float32)
    fine = stops - cv2.GaussianBlur(stops, (0, 0), 6)
    detail = np.sqrt(cells(fine * fine))
    lost = cells((raw.max(-1) >= .97 * clip) & (merge.max(-1) > .6 * clip))
    level = cells(stops)

    def best(score, least):
        score = cv2.GaussianBlur(score, (3, 3), 0)
        score[[0, -1]] = score[:, [0, -1]] = 0          # a crop at the very edge shows half of it
        y, x = np.unravel_index(int(score.argmax()), score.shape)
        return [round((x + .5) * cell / w, 4), round((y + .5) * cell / h, 4)] if score[y, x] > least else None
    dark = np.clip((-3 - level) / 3, 0, 1)
    return {"highlights": best(lost * np.minimum(detail, .5), .01), "shadows": best(dark * np.minimum(detail, .6), .03),
            "clipped_pct": round(100 * float((raw.max(-1) >= .97 * clip).mean()), 2)}


def _write_side(folder: Path, side: str, shape, strip, fit: np.ndarray, light: np.ndarray) -> None:
    """One side's files. strip(y0, y1) gives its codes for those rows."""
    (folder / side).mkdir()
    (folder / side / "fit.jxl").write_bytes(_jxl(encode(fit), .2))
    scaled = (base_map(light) - MAP_LOW) / (MAP_HIGH - MAP_LOW) * 65535
    (folder / side / "map.jxl").write_bytes(_jxl(scaled[..., None].astype(np.uint16), .5))
    with ThreadPoolExecutor(4) as pool:
        for y in range(0, shape[0], TILE):
            rows = strip(y, min(y + TILE, shape[0]))
            jobs = [(x, pool.submit(_jxl, rows[:, x:x + TILE], TILE_DISTANCE)) for x in range(0, shape[1], TILE)]
            for x, job in jobs:
                (folder / side / f"{y // TILE}-{x // TILE}.jxl").write_bytes(job.result())


def make(merge_path, raw_path, folder: Path) -> dict:
    """Write a pair's files into `folder`, which must not exist, and return its description."""
    import cv2

    import linear_dng
    work = folder.with_name(f"{folder.name}.{uuid.uuid4().hex[:8]}.tmp")
    work.mkdir(parents=True)
    try:
        codes, neutral, cm = read_merge(merge_path)
        h, w = shape = codes.shape[:2]
        k = min(1.0, FIT_EDGE / max(h, w))
        size = round(w * k), round(h * k)
        merge = _fit(codes, size)
        _write_side(work, "merge", shape, lambda a, b: codes[a:b], merge, luma(merge))
        del codes

        cam = read_raw(raw_path, neutral, cm)
        if cam.shape[0] > 1.5 * h:                      # a merge too large to read whole came at half size
            cam = cv2.resize(cam, None, fx=h / cam.shape[0], fy=h / cam.shape[0], interpolation=cv2.INTER_AREA)
        # Both in the merge's pixels. LibRaw shows a few more at each edge than Lightroom keeps.
        H, W = cam.shape[:2]
        if abs(H - h) > .05 * h or abs(W - w) > .05 * w:
            raise ValueError("The merge and the RAW don't show the same frame")
        raw = (cv2.resize(cam, size, interpolation=cv2.INTER_AREA).astype(np.float32) - linear_dng.PEDESTAL) / 16384

        move = align(merge, raw)
        warp = lambda p: cv2.warpAffine(p, move, size, flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                        borderMode=cv2.BORDER_REPLICATE)
        aligned = warp(raw)
        ours, theirs = luma(merge), luma(aligned)
        both = (aligned.max(-1) < .7) & (theirs > .002) & (ours > 0)
        if both.mean() < .02:
            raise ValueError("The merge and the RAW have too little in common to compare")
        gain = float(np.median(ours[both] / theirs[both]))
        aligned *= gain
        # Its own map, so that something that moved between the frames has no ghost. A clipped area doesn't
        # say how bright it was; the merge does.
        light = np.where(aligned.max(-1) >= .97 * gain, np.maximum(ours, luma(aligned)), luma(aligned))

        def strip(a, b):
            return encode((cam[a:b].astype(np.float32) - linear_dng.PEDESTAL) * np.float32(gain / 16384))
        _write_side(work, "raw", (H, W), strip, aligned, light)
        about = {"width": w, "height": h, "raw_width": W, "raw_height": H, "fit": size, "move": move.tolist(),
                 "gain": gain, **spots(merge, aligned, gain),
                 "floor": FLOOR, "slope": SLOPE, "range": RANGE, "map_low": MAP_LOW, "map_high": MAP_HIGH}
        (work / "about.json").write_text(json.dumps(about))
        os.replace(work, folder)
        return about
    finally:
        shutil.rmtree(work, ignore_errors=True)


def crop(folder: Path, side: str, about: dict, x: float, y: float, w: int, h: int) -> tuple[bytes, tuple[int, int]]:
    """(JPEG XL, (left, top)) at full resolution around x, y (fractions of the merge). The box is in the
    merge's pixels and the same for both sides: the RAW's is moved to show the same spot."""
    import imagecodecs
    W, H = about["width"], about["height"]
    w, h = min(w, W), min(h, H)
    left, top = min(max(round(x * W - w / 2), 0), W - w), min(max(round(y * H - h / 2), 0), H - h)
    x0, y0, across, down = left, top, W, H
    if side == "raw":
        across, down = about["raw_width"], about["raw_height"]
        fit_w, fit_h = about["fit"]
        spot = np.array(about["move"]) @ [(left + w / 2) * fit_w / W, (top + h / 2) * fit_h / H, 1]
        x0, y0 = round(spot[0] * across / fit_w - w / 2), round(spot[1] * down / fit_h - h / 2)
    ys, xs = np.clip(np.arange(y0, y0 + h), 0, down - 1), np.clip(np.arange(x0, x0 + w), 0, across - 1)
    out = np.empty((h, w, 3), np.uint16)
    for row in range(ys[0] // TILE, ys[-1] // TILE + 1):
        for col in range(xs[0] // TILE, xs[-1] // TILE + 1):
            tile = imagecodecs.jpegxl_decode((folder / side / f"{row}-{col}.jxl").read_bytes())
            a, b = ys // TILE == row, xs // TILE == col
            out[np.ix_(a, b)] = tile[np.ix_(ys[a] - row * TILE, xs[b] - col * TILE)]
    return _jxl(out, CROP_DISTANCE), (left, top)


class Pairs:
    """The pairs on disk, each made once, one at a time."""

    def __init__(self, root: Path, reserve, maker=make):
        self.root, self._reserve, self._maker = root, reserve, maker
        self._making = threading.Lock()
        self._state = threading.Lock()
        self._queued: list[tuple[str, str]] = []

    def folder(self, merge_path, raw_path) -> Path:
        stamps = [(str(p), os.stat(p).st_mtime_ns, os.stat(p).st_size) for p in (merge_path, raw_path)]
        return self.root / hashlib.sha256(repr((VERSION, stamps)).encode()).hexdigest()[:24]

    def named(self, key: str) -> Path | None:
        """A finished pair by its key, which only ever is a name folder() gave."""
        if len(key) != 24 or set(key) - set("0123456789abcdef"):
            return None
        return self.root / key if (self.root / key / "about.json").is_file() else None

    @staticmethod
    def about(folder: Path) -> dict:
        return json.loads((folder / "about.json").read_text())

    def get(self, merge_path, raw_path) -> tuple[str, dict]:
        """(key, description), made now if it isn't there yet."""
        import rawpy
        folder = self.folder(merge_path, raw_path)
        with contextlib.nullcontext() if self.named(folder.name) else self._making:
            if not self.named(folder.name):
                with rawpy.imread(str(raw_path)) as raw:
                    pixels = raw.sizes.raw_width * raw.sizes.raw_height
                with self._reserve(pixels * PEAK):
                    self._maker(merge_path, raw_path, folder)
                self._prune(folder)
        with contextlib.suppress(OSError):
            os.utime(folder / "about.json")             # used now, for _prune
        return folder.name, self.about(folder)

    def warm(self, merge_path, raw_path) -> None:
        """Make a pair in the background. Of several asked for, the latest goes first."""
        pair = str(merge_path), str(raw_path)
        with self._state:
            running = bool(self._queued)
            self._queued = [p for p in self._queued if p != pair][-3:] + [pair]
        if not running:
            threading.Thread(target=self._work, daemon=True, name="compare-warm").start()

    def _work(self) -> None:
        while True:
            with self._state:
                if not self._queued:
                    return
                pair = self._queued[-1]
            try:
                self.get(*pair)
            except Exception as error:  # noqa: BLE001 - the card asks again, and is told why
                log.info("could not prepare a comparison: %s", str(error)[:200])
            with self._state:
                self._queued = [p for p in self._queued if p != pair]

    def _prune(self, latest: Path) -> None:
        with contextlib.suppress(OSError):
            old = sorted((f for f in self.root.iterdir() if f != latest and (f / "about.json").is_file()),
                         key=lambda f: (f / "about.json").stat().st_mtime, reverse=True)
            for folder in old[KEEP - 1:]:
                shutil.rmtree(folder, ignore_errors=True)
            for left in self.root.glob("*.tmp"):        # from a server stopped halfway; none is being made now
                shutil.rmtree(left, ignore_errors=True)
