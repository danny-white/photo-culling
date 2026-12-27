"""Camera-linear pixels in and out: demosaic RAWs, and write merges as Lightroom-ready linear DNGs.

The merge may outlive its RAWs, so its pixels are stored bit-exact. JPEG XL (DNG 1.7, what
Lightroom uses for its own merges) takes about 40 % of the uncompressed size. LibRaw can't read it,
only the embedded JPEG preview, so read_picture and read_headroom do that for the review app, for
our merges and Lightroom's.
"""
from __future__ import annotations

import math
import re
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from review.local_dng import built_locally

TILE = 512
JXL_DNG = 52546
LINEAR_RAW = 34892
PREVIEW_EDGE = 3072
FLOAT_WHITE = 32768     # what Lightroom uses in its HDR merges
PEDESTAL = 1024         # where black sits in 16-bit integers, so that noise can go below it

# Adobe's matrices for known bodies, so Lightroom treats a merge like a RAW from the same camera.
# exposure, noise, sharpness: the baselines Lightroom gives this camera's files. Other bodies use LibRaw's matrix.
CAMERA_PROFILES: dict[str, dict] = {
    "SONY ILCE-7RM3": {
        "unique_model": "Sony ILCE-7RM3",
        "cm1": [0.7683, -0.3276, 0.0299, -0.3630, 1.0892, 0.3161, -0.0162, 0.0671, 0.7133],
        "cm2": [0.6640, -0.1847, -0.0503, -0.5238, 1.3010, 0.2474, -0.0993, 0.1673, 0.6527],
        "cal": [0.9778, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0326],
        "exposure": 0.15, "noise": 0.6, "sharpness": 1.33,
    },
}
XYZ_FROM_SRGB = np.array([[0.4124564, 0.3575761, 0.1804375], [0.2126729, 0.7151522, 0.0721750],
                          [0.0193339, 0.1191920, 0.9503041]])


def noise_model(iso) -> tuple[float, float]:
    """(electrons at the clip point, variance at black) for a linear signal where 1 is the clip point.

    Measured on an A7R III, whose bracketed frames hold 12 bits. Other full-frame bodies are close
    enough: the thresholds below leave a margin of four."""
    electrons = 72000 * 100 / max(iso, 50)
    read = 8.0 if iso < 640 else 1.7
    return electrons, (read / electrons) ** 2 + 1.8e-4 ** 2


def camera_rgb16(raw, neutral, half_size: bool = False, flip: int | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Demosaic an open rawpy RAW to uint16 camera RGB. Less PEDESTAL and times the scale it comes with, 0 is the
    black level and 1.0 the sensor's clip point in every channel. Values past 1 have to be cut off.

    Demosaicing compares the colours with each other, so it needs white-balanced data. On unbalanced
    data it left teal and pink speckles in foliage that nothing can remove later. The balance is
    taken out again afterwards. DHT kept the most detail and the least false colour of LibRaw's
    methods.

    Noise around black goes below zero and stays there. LibRaw cuts it off, which lifts red and blue
    in deep shadows: they turned purple when brightened, and averaging frames could not undo it.

    flip: LibRaw's code for how to turn the picture, instead of what the file says."""
    import rawpy
    gain = 1 / np.maximum(np.asarray(neutral, np.float64), 0.05)
    share = gain / gain.max()       # the largest is 1, so balancing pushes nothing past the top
    mosaic, colours = raw.raw_image_visible, raw.color_desc.decode()
    black, white = raw.black_level_per_channel, raw.white_level
    if mosaic is None or mosaic.ndim != 2 or raw.raw_pattern.shape != (2, 2) or not set(colours) <= set("RGB"):
        raise ValueError("Only RAWs with a Bayer sensor can be merged")
    for y in range(2):
        for x in range(2):
            k = int(raw.raw_pattern[y, x])
            site = mosaic[y::2, x::2]
            step = share["RGB".index(colours[k])] * (65535 - PEDESTAL) / (white - black[k])
            site[:] = np.clip((site.astype(np.float32) - black[k]) * np.float32(step) + (PEDESTAL + .5), 0, 65535)
    # adjust_maximum_thr: LibRaw otherwise rescales a frame to its own brightest pixel.
    rgb = raw.postprocess(use_camera_wb=False, user_wb=[1, 1, 1, 1], user_black=0, user_sat=65535,
                          half_size=half_size, no_auto_bright=True, output_bps=16, gamma=(1, 1),
                          output_color=rawpy.ColorSpace.raw, adjust_maximum_thr=0.0,
                          highlight_mode=rawpy.HighlightMode.Ignore, user_flip=flip,
                          demosaic_algorithm=rawpy.DemosaicAlgorithm.DHT)
    return rgb, (1 / share / (65535 - PEDESTAL)).astype(np.float32)


def camera_rgb(raw, neutral, half_size: bool = False, flip: int | None = None) -> np.ndarray:
    """camera_rgb16 as float32: 0 = black level, 1.0 = sensor clip in every channel."""
    rgb, scale = camera_rgb16(raw, neutral, half_size, flip)
    rgb = rgb.astype(np.float32)
    rgb -= PEDESTAL
    rgb *= scale
    return np.minimum(rgb, 1.0, out=rgb)


def green_sites(raw, flip: int | None = None) -> np.ndarray:
    """2 x 2 of the decoded picture: True where the sensor measured green. Follows LibRaw's flip_index."""
    h, w = raw.raw_image_visible.shape
    flip = raw.sizes.flip if flip is None else flip
    colours, green = raw.color_desc.decode(), np.zeros((2, 2), bool)
    for row in range(2):
        for col in range(2):
            y, x = (col, row) if flip & 4 else (row, col)
            y = h - 1 - y if flip & 2 else y
            x = w - 1 - x if flip & 1 else x
            green[row, col] = colours[int(raw.raw_pattern[y % 2, x % 2])] == "G"
    return green


def calm(rgb: np.ndarray, green: np.ndarray, neutral, iso) -> np.ndarray:
    """Take grain out of a demosaiced frame where the scene is flat, in place.

    A missing green comes from the pair of neighbours along the direction the demosaicer picked, and in a flat
    area it picks that direction from noise. The average of all four is the better guess there: a sixth less
    error on simulated frames. Flat means that the two guesses differ by no more than noise makes them, over
    some 30 pixels. Texture as faint as the noise itself keeps more than 99% of its contrast that way; a
    looser test (9 pixels, up to 2.5 times the noise) took 13%. Red and blue move along, so colours stay as they were.

    green: from green_sites."""
    import cv2
    electrons, black = noise_model(iso)
    H, W = rgb.shape[:2]
    g = np.ascontiguousarray(rgb[..., 1])
    cross = np.float32([[0, .25, 0], [.25, 0, .25], [0, .25, 0]])
    change = cv2.filter2D(g, -1, cross, borderType=cv2.BORDER_REFLECT_101) - g
    for y in range(2):
        for x in range(2):
            if green[y, x]:
                change[y::2, x::2] = 0
    size = max(1, W // 16), max(1, H // 16)
    cells = lambda v: cv2.GaussianBlur(cv2.resize(v, size, interpolation=cv2.INTER_AREA), (3, 3), 0)
    level = np.maximum(cells(g), 0)
    red, blue = ((level * n / electrons + black) / n ** 2 for n in (neutral[0] / neutral[1], neutral[2] / neutral[1]))
    # Measured on flat simulated frames, for four white balances, three ISOs and six brightnesses: the
    # demosaicer looks at balanced data, so the noise of red and blue gets into green. The flattest parts of
    # 269 real frames show 1.3 times as much at nearly every ISO: noise_model promises more light than there is.
    expected = 1.3 * (.141 * (level / electrons + black) + .061 * (red + blue))
    flat = np.clip((1.1 - cells(change * change) / expected) / .15, 0, 1).astype(np.float32)
    change *= cv2.resize(flat, (W, H), interpolation=cv2.INTER_LINEAR)
    share = np.asarray(neutral, np.float32) / np.float32(neutral[1])
    for y in range(0, H, 512):
        rgb[y:y + 512] += change[y:y + 512, :, None] * share
    return rgb


def camera_profile(make: str, model: str, xyz_to_cam=None) -> dict:
    known = CAMERA_PROFILES.get(f"{make} {model}".strip().upper())
    if known:
        return known
    cm = None if xyz_to_cam is None else np.asarray(xyz_to_cam, float).reshape(-1)[:9]
    if cm is None or not np.isfinite(cm).all() or not cm.any():
        cm = np.array([0.7, -0.2, 0.0, -0.4, 1.2, 0.2, -0.05, 0.15, 0.7])
    return {"unique_model": f"{make} {model}".strip(), "cm1": cm.tolist(), "cm2": cm.tolist(),
            "cal": np.eye(3).reshape(-1).tolist(), "exposure": 0.0}


def colour_matrix(neutral, cm) -> np.ndarray:
    """From camera RGB to linear sRGB, as rows for pixels @ matrix. Neutral grey stays grey."""
    to_cam = np.asarray(cm, float).reshape(3, 3) @ XYZ_FROM_SRGB
    balance = np.diag(1 / np.asarray(neutral, float))
    return (balance @ np.linalg.inv(to_cam / to_cam.sum(1, keepdims=True)).T).astype(np.float32)


def auto_gain(rgb) -> float:
    """Place the median at a mid grey, but don't lift night scenes to daylight or blow a bright one."""
    y = rgb.reshape(-1, 3) @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    lit = y[y > 0]
    if not lit.size:
        return 1.0
    return min(0.16 / max(float(np.median(lit)), 1e-6), 1.6 / max(float(np.percentile(lit, 98)), 1e-6))


def shoulder(x, start: float = 0.6):
    """Highlights above start approach 1 instead of clipping."""
    return np.where(x < start, x, 1 - (1 - start) * np.exp(-(x - start) / (1 - start)))


def to_srgb8(rgb) -> np.ndarray:
    x = np.maximum(shoulder(rgb), 0)
    x = np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.maximum(x, 1e-6) ** (1 / 2.4) - 0.055)
    return (np.clip(x, 0, 1) * 255 + 0.5).astype(np.uint8)


def render_preview(linear, neutral, cm, edge: int = PREVIEW_EDGE, black: float = 0) -> np.ndarray:
    """An sRGB picture of camera-linear data: white balance, automatic brightness, soft highlights."""
    import cv2
    step = max(1, max(linear.shape[:2]) // (2 * edge))
    small = np.asarray(linear[::step, ::step]).astype(np.float32)
    k = min(1.0, edge / max(small.shape[:2]))
    if k < 1:
        small = cv2.resize(small, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    rgb = (small - black) @ colour_matrix(neutral, cm)
    return to_srgb8(rgb * auto_gain(rgb))


def levels(dtype) -> tuple[int, int]:
    """(black, white) as write_dng stores them."""
    return (PEDESTAL, 65535) if np.dtype(dtype).kind == "u" else (0, FLOAT_WHITE)


def _tiles(pixels, workers):
    import imagecodecs
    h, w = pixels.shape[:2]
    spots = [(y, x) for y in range(0, h, TILE) for x in range(0, w, TILE)]

    def encode(spot):
        y, x = spot
        tile = np.ascontiguousarray(pixels[y:y + TILE, x:x + TILE])
        if tile.shape[:2] != (TILE, TILE):
            tile = np.pad(tile, ((0, TILE - tile.shape[0]), (0, TILE - tile.shape[1]), (0, 0)), mode="edge")
        return imagecodecs.jpegxl_encode(tile, lossless=True, effort=3, numthreads=1)

    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(spots), 64):      # a few at a time: the result can pass 1 GB
            yield from pool.map(encode, spots[start:start + 64])


def write_dng(out_path: Path, pixels, *, neutral, profile: dict, exposure: float, source: Path,
              software: str, noise=None, preview=None, crop=None, workers: int = 4) -> None:
    """pixels: camera-linear RGB (a memory map is fine), either uint16 with PEDESTAL = black and 65535 =
    white level, or float16 with 0 and FLOAT_WHITE. Both may go below black.
    exposure: stops to add so that it renders as bright as the source frame.
    noise: (a, b) with a variance of a * x + b at the level x, where 1 is white. Lightroom's noise
    reduction starts from it.
    crop: normalized x, y, width, height that Lightroom opens with. The rest stays available."""
    import tifffile
    h, w = pixels.shape[:2]
    black, white = levels(pixels.dtype)

    def ratio(values, scale=1000000):
        return tuple(n for v in values for n in (int(round(v * scale)), scale))

    B, ASCII, SHORT, LONG, RATIONAL, SRATIONAL, FLOAT, DOUBLE = 1, 2, 3, 4, 5, 10, 11, 12
    brighter = profile["exposure"] + exposure
    main = [
        (50706, B, 4, (1, 7, 0, 0), True),                          # DNGVersion
        (50707, B, 4, (1, 7, 0, 0), True),                          # DNGBackwardVersion
        (50708, ASCII, 0, profile["unique_model"], True),
        (50721, SRATIONAL, 9, ratio(profile["cm1"], 10000), True),  # standard light A
        (50722, SRATIONAL, 9, ratio(profile["cm2"], 10000), True),  # D65
        (50723, SRATIONAL, 9, ratio(profile["cal"], 10000), True),
        (50724, SRATIONAL, 9, ratio(profile["cal"], 10000), True),
        (50728, RATIONAL, 3, ratio(neutral), True),                 # AsShotNeutral
        (50730, SRATIONAL, 1, ratio([brighter]), True),   # BaselineExposure
        (50731, RATIONAL, 1, ratio([profile.get("noise", 1.0)]), True),         # BaselineNoise
        (50732, RATIONAL, 1, ratio([profile.get("sharpness", 1.0)]), True),     # BaselineSharpness
        (50734, RATIONAL, 1, ratio([1.0]), True),                   # LinearResponseLimit
        # Adobe subtracts a fixed amount from the shadows. Without this it would grow with exposure
        # and turn the shadows of a merge black.
        (50739, RATIONAL, 1, ratio([min(1.0, 2 ** -(brighter - profile["exposure"]))]), True),  # ShadowScale
        (50778, SHORT, 1, 17, True),
        (50779, SHORT, 1, 21, True),
    ]
    raw = [
        (50714, RATIONAL, 3, ratio([black] * 3, 1), True),        # BlackLevel
        (50717, LONG, 3, (white,) * 3, True),                       # WhiteLevel
        (50719, RATIONAL, 2, ratio([0, 0], 1), True),               # DefaultCropOrigin
        (50720, RATIONAL, 2, ratio([w, h], 1), True),               # DefaultCropSize
        (52553, FLOAT, 1, 0.0, True),                               # JXLDistance: lossless
        (52554, LONG, 1, 3, True),                                  # JXLEffort
        (52555, LONG, 1, 4, True),                                  # JXLDecodeSpeed
    ]
    if noise:
        raw.append((51041, DOUBLE, 6, tuple(noise) * 3, True))      # NoiseProfile
    if crop:
        x, y, cw, ch = crop
        raw.append((51125, RATIONAL, 4, ratio([y, x, y + ch, x + cw]), True))   # DefaultUserCrop
    if preview is None:
        preview = render_preview(pixels, neutral, profile["cm2"], black=black)
    import cv2
    k = 256 / max(preview.shape[:2])
    thumb = cv2.resize(preview, None, fx=k, fy=k, interpolation=cv2.INTER_AREA) if k < 1 else preview

    def jpeg(tif, image, quality, **kw):
        ok, data = cv2.imencode(".jpg", image[..., ::-1], [cv2.IMWRITE_JPEG_QUALITY, quality,
                                                           cv2.IMWRITE_JPEG_SAMPLING_FACTOR,
                                                           cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444])
        if not ok:
            raise RuntimeError("preview encoding failed")
        tif.write(iter([data.tobytes()]), shape=image.shape, dtype=np.uint8, photometric="ycbcr",
                  compression="jpeg", subsampling=(1, 1), rowsperstrip=image.shape[0], subfiletype=1,
                  metadata=None, **kw)

    with built_locally(out_path) as local:
        # Readers of small TIFFs stop at 4 GB. The largest sweep so far compresses to a fifth of that.
        with tifffile.TiffWriter(local, bigtiff=False) as tif:
            jpeg(tif, thumb, 85, subifds=2, extratags=main, software=software)
            tif.write(_tiles(pixels, workers), shape=(h, w, 3), dtype=pixels.dtype, photometric="rgb",
                      planarconfig="contig", tile=(TILE, TILE), compression=JXL_DNG, subfiletype=0,
                      metadata=None, software=False, extratags=raw)
            jpeg(tif, preview, 90, software=False)
        # Written as RGB, because for LinearRaw tifffile declares two of the colours "extra samples".
        with tifffile.TiffFile(local, mode="r+b") as tif:
            tif.pages[0].pages[0].tags["PhotometricInterpretation"].overwrite(LINEAR_RAW)
        subprocess.run(["exiftool", "-overwrite_original", "-q", "-q", "-TagsFromFile", str(source),
                        "-Make", "-Model", "-ModifyDate", "-Artist", "-Copyright", "-ExifIFD:all", "-GPS:all",
                        "--ExifImageWidth", "--ExifImageHeight", "-IFD0:Orientation#=1", str(local)], check=True)


def baseline_exposure(scale: float) -> float:
    return math.log2(1 / scale)


# ---------------------------------------------------------------- reading merges back

TILES_IN_PROGRESS = 400 * 1024 ** 2
MAP_POLYNOMIAL = 8      # the DNG opcode


def tone_curves(data: bytes, shape) -> list[np.ndarray]:
    """The polynomial each colour goes through, lowest power first. Lightroom stores its panoramas
    with their shadows spread out and says here how to undo that. ValueError for any other opcode."""
    curves: list = [None] * 3
    count, at = struct.unpack_from(">I", data)[0], 4
    for _ in range(count):
        kind, _, _, size = struct.unpack_from(">4I", data, at)
        at += 16
        if kind != MAP_POLYNOMIAL:
            raise ValueError(f"DNG opcode {kind} is not supported")
        top, left, bottom, right, plane, planes, down, across, degree = struct.unpack_from(">9I", data, at)
        if (top, left, bottom, right) != (0, 0, *shape[:2]) or (down, across) != (1, 1) or plane + planes > 3:
            raise ValueError("A DNG curve for part of the picture is not supported")
        for k in range(plane, plane + planes):
            if curves[k] is not None:
                raise ValueError("Two DNG curves for one colour are not supported")
            curves[k] = np.array(struct.unpack_from(f">{degree + 1}d", data, at + 36), np.float32)
        at += size
    return [np.array([0, 1], np.float32) if c is None else c for c in curves]


def lightroom_crop(top) -> tuple[float, float, float, float] | None:
    """(left, top, right, bottom) as fractions, when Lightroom cropped the picture without turning it
    and its small preview shows that crop. Our own merges keep their whole frame."""
    if "Lightroom" not in str(top.software) or "XMP" not in top.tags:
        return None
    xmp = top.tags["XMP"].value
    xmp = xmp.decode("utf-8", "replace") if isinstance(xmp, bytes) else str(xmp)

    def value(name):
        found = re.search(rf"""crs:{name}(?:=["']|>)([^"'<]+)""", xmp)
        return found[1] if found else None
    try:
        if value("HasCrop") != "True" or float(value("CropAngle") or 0):
            return None
        box = tuple(float(value("Crop" + side)) for side in ("Left", "Top", "Right", "Bottom"))
    except (TypeError, ValueError):
        return None
    left, up, right, down = box
    return box if 0 <= left < right <= 1 and 0 <= up < down <= 1 else None


def larger_preview(path) -> np.ndarray | None:
    """The JPEG XL preview (RGB, uint8) in a merge Lightroom made. Its only JPEG, which is all LibRaw
    finds, is 256 pixels wide. None when the file has no such preview."""
    import tifffile
    with tifffile.TiffFile(path) as tif:
        found = [q for q in tif.pages[0].pages or [] if q.photometric == tifffile.PHOTOMETRIC.RGB
                 and q.compression in (JXL_DNG, 50002) and q.dtype == np.uint8 and q.samplesperpixel == 3]
        return max(found, key=lambda q: q.imagewidth * q.imagelength).asarray() if found else None


class _Merge:
    """A JPEG XL LinearRaw DNG, tile by tile. Raises ValueError for anything else."""

    def __init__(self, path):
        import tifffile
        self.file = tifffile.TiffFile(path)
        try:
            top = self.file.pages[0]
            self.page = next((q for q in [top, *(top.pages or [])] if q.photometric == LINEAR_RAW
                              and q.compression in (JXL_DNG, 50002) and int(q.tags["NewSubfileType"].value) == 0), None)
            if self.page is None or self.page.samplesperpixel != 3 :
                raise ValueError("Not a JPEG XL linear DNG")
            self.curves = (tone_curves(bytes(self.page.tags["OpcodeList2"].value), self.page.shape)
                           if "OpcodeList2" in self.page.tags else None)
            numbers = lambda tags, name: np.array(tags[name].value, float).reshape(-1, 2) @ [1, 0] / np.array(
                tags[name].value, float).reshape(-1, 2)[:, 1]
            self.cm = numbers(top.tags, "ColorMatrix2" if "ColorMatrix2" in top.tags else "ColorMatrix1")
            if "AsShotNeutral" in top.tags:
                self.neutral = numbers(top.tags, "AsShotNeutral")
            else:                                       # the light's colour instead, as CIE x and y
                x, y = numbers(top.tags, "AsShotWhiteXY")
                self.neutral = self.cm.reshape(3, 3) @ [x / y, 1, (1 - x - y) / y]
            self.black = np.zeros(3, np.float32)
            if "BlackLevel" in self.page.tags:
                self.black[:] = numbers(self.page.tags, "BlackLevel")       # one for all colours, or one each
            self.white = float(np.ravel(self.page.tags["WhiteLevel"].value)[0])
            self.exposure = 2 ** float(numbers(top.tags, "BaselineExposure")[0])
            self.box = self._shown(top)
        except BaseException:
            self.file.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.file.close()

    def _shown(self, top) -> tuple[int, int, int, int]:
        """(y, x, height, width) of the part to read: Lightroom's crop if its preview has the crop's
        shape, so that a spot on the preview is the same spot here. Else everything."""
        h, w = self.page.shape[:2]
        crop = lightroom_crop(top)
        if crop is None:
            return 0, 0, h, w
        left, up, right, down = crop
        cropped, shown = (right - left) * w / ((down - up) * h), top.shape[1] / top.shape[0]
        if abs(math.log(shown / cropped)) >= abs(math.log(shown / (w / h))):
            return 0, 0, h, w
        # In sixteens, like the tiles, so that averaging pixels stays in step from tile to tile.
        y0, x0 = round(up * h / 16) * 16, round(left * w / 16) * 16
        return y0, x0, min(round(down * h), h) - y0, min(round(right * w), w) - x0

    def tiles(self, step: int = 1, every: int = 1, workers: int = 4):
        """Yield (y, x, linear sRGB float32) with every step x step pixels averaged into one.
        every: take only one tile in so many."""
        import cv2
        import imagecodecs
        page, handle = self.page, self.file.filehandle
        th, tw, (h, w) = page.tilelength, page.tilewidth, page.shape[:2]
        across = (w + tw - 1) // tw
        y0, x0, high, wide = self.box
        colour = colour_matrix(self.neutral, self.cm) * np.float32(self.exposure)

        def decode(job):
            k, data = job
            y, x = k // across * th - y0, k % across * tw - x0          # where the tile goes in the box
            tile = imagecodecs.jpegxl_decode(data)[max(0, -y):high - y, max(0, -x):wide - x].astype(np.float32)
            y, x = max(0, y), max(0, x)
            tile = (tile - self.black) / (np.float32(self.white) - self.black)
            if self.curves:
                for c, curve in enumerate(self.curves):
                    tile[..., c] = np.clip(np.polynomial.polynomial.polyval(tile[..., c], curve), 0, 1)
            if step > 1:
                tile = tile[:tile.shape[0] // step * step, :tile.shape[1] // step * step]
                if not tile.size:
                    return None
                tile = cv2.resize(tile, (tile.shape[1] // step, tile.shape[0] // step), interpolation=cv2.INTER_AREA)
            return y // step, x // step, tile @ colour

        spots = [(k, offset, size) for k, (offset, size) in enumerate(zip(page.dataoffsets, page.databytecounts))
                 if y0 - th < k // across * th < y0 + high and x0 - tw < k % across * tw < x0 + wide]
        with ThreadPoolExecutor(workers) as pool:
            for start in range(0, len(spots), 32 * every):
                jobs = []
                for k, offset, size in spots[start:start + 32 * every:every]:
                    handle.seek(offset)
                    jobs.append((k, handle.read(size)))
                yield from filter(None, pool.map(decode, jobs))

    def step_for(self, max_pixels):
        h, w = self.box[2:]
        step = 1
        while (h // step) * (w // step) > max_pixels and step < 8:
            step *= 2
        return step, (h // step, w // step)


def read_cost(path, max_pixels: float = 50e6) -> int:
    """What read_picture takes at its peak, in bytes: the picture and the tiles in progress."""
    with _Merge(path) as merge:
        _, (h, w) = merge.step_for(max_pixels)
    return h * w * 3 + TILES_IN_PROGRESS


def read_picture(path, ev: float = 0.0, max_pixels: float = 50e6) -> np.ndarray:
    """A merge as an sRGB picture (uint8), toned like its embedded preview and ev stops brighter. Merges
    beyond max_pixels come back at a half or a quarter of the size."""
    with _Merge(path) as merge:
        step, (h, w) = merge.step_for(max_pixels)
        sample = np.concatenate([t.reshape(-1, 3) for _, _, t in merge.tiles(16, every=3)])
        gain = np.float32(auto_gain(sample) * 2 ** ev)
        out = np.zeros((h, w, 3), np.uint8)
        for y, x, tile in merge.tiles(step):
            tile = tile[:h - y, :w - x]
            out[y:y + tile.shape[0], x:x + tile.shape[1]] = to_srgb8(tile * gain)
    return out


def read_headroom(path, max_pixels: float = 50e6) -> np.ndarray:
    """A merge as linear sRGB (uint16) at its own exposure, with highlights beyond white compressed."""
    with _Merge(path) as merge:
        step, (h, w) = merge.step_for(max_pixels)
        out = np.zeros((h, w, 3), np.uint16)
        for y, x, tile in merge.tiles(step):
            tile = tile[:h - y, :w - x]
            out[y:y + tile.shape[0], x:x + tile.shape[1]] = np.clip(shoulder(tile, .8), 0, 1) * 65535 + .5
    return out
