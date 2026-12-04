"""Scene-based tone and color for linear, camera-white-balanced RAW RGB."""

from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from PIL import Image, ImageFilter


@dataclass(frozen=True)
class AutoSettings:
    exposure_floor: float = 0.353
    low_key_floor: float = 0.480
    shadow_lift: float = 0.481
    contrast: float = 0.111
    color_boost: float = 0.354


ColorCoefficients = tuple[tuple[float, float], ...]

# Red and blue corrections per unit of chroma; green balances their luminance.
# Red, yellow, green, cyan, blue, magenta in darker tones, then in brighter tones.
AUTO_V3_COLOR: ColorCoefficients = (
    (0.0440, 0.0198), (0.0311, 0.0662), (0.0406, 0.0565),
    (-0.0953, 0.1723), (-0.3265, 0.0588), (-0.0403, -0.0586),
    (-0.0082, -0.0218), (0.0272, 0.1010), (0.0129, 0.0081),
    (0.0228, -0.0068), (0.0599, -0.2457), (-0.0170, -0.0068),
)
_COLOR_GRID_SIZE = 33


def _srgb(linear: np.ndarray) -> np.ndarray:
    return np.where(linear <= 0.0031308, 12.92 * linear, 1.055 * linear ** (1 / 2.4) - 0.055)


_SRGB = _srgb(np.arange(65536, dtype=np.float32) / 65535)
_TONE_INPUT = np.linspace(0, 1, 65536, dtype=np.float32)


def _luma(rgb: np.ndarray) -> np.ndarray:
    r, g, b = rgb
    return g + 0.2126 * (r - g) + 0.0722 * (b - g)


def _tone_curve(sample: np.ndarray, settings: AutoSettings) -> np.ndarray:
    low, shadow, middle, upper, high = np.percentile(sample, [0.5, 20, 50, 75, 98])
    high = max(float(high), 1e-4)
    # Use the spread and the amount of bright content to separate flat, dark and backlit scenes.
    flat = np.clip((shadow / high - 0.28) / 0.38, 0, 1)
    low_key = np.clip((0.24 - upper) / 0.16, 0, 1) * np.clip((0.58 - high) / 0.24, 0, 1)
    backlit = (1 - flat) * np.clip((high - upper - 0.08) / 0.27, 0, 1)
    backlit *= np.clip((0.42 - middle / high) / 0.33, 0, 1)
    daylight = (1 - flat) * np.clip((upper - 0.25) / 0.18, 0, 1)
    lift = max(backlit, 0.72 * daylight) * (1 - low_key)

    # Give bright scenes a gentle white point and cap the gain in darker scenes.
    white_target = max(high, 1.04 - 0.16 * flat - 0.20 * low_key)
    exposure_floor = settings.exposure_floor + low_key * (settings.low_key_floor - settings.exposure_floor)
    white = max(high / white_target, exposure_floor)
    black = min(float(low) * 0.82, 0.075) * (1 - 0.55 * flat)
    x = np.maximum(_TONE_INPUT - black, 0) / (white - black)
    x **= 1 - settings.shadow_lift * lift

    # A smooth shoulder keeps detail above the chosen white point.
    knee = 0.76 + 0.10 * flat - 0.20 * low_key
    above_knee = np.maximum(x - knee, 0)
    tone = np.minimum(x, knee) - (1 - knee) * np.expm1(-above_knee / (1 - knee))
    tone += settings.contrast * (1 - flat) * tone * (1 - tone) * (2 * tone - 1)
    preserve_brights = flat * np.clip((high - 0.74) / 0.10, 0, 1)
    tone += preserve_brights * (_TONE_INPUT - tone)
    return np.clip(tone, 0, 1)


def auto_look(rgb: np.ndarray, settings: AutoSettings = AutoSettings()) -> np.ndarray:
    """Render a non-empty uint16 linear sRGB frame to uint8 sRGB."""
    if rgb.dtype != np.uint16 or rgb.ndim != 3 or rgb.shape[2] != 3 or not rgb.size:
        raise ValueError("Auto look needs a non-empty uint16 linear RGB image")

    step = max(1, int((rgb.shape[0] * rgb.shape[1] / 65_536) ** 0.5))
    sample = _luma(_SRGB[rgb[::step, ::step].transpose(2, 0, 1)])
    curve = _tone_curve(sample, settings)
    out = np.empty(rgb.shape, dtype=np.uint8)
    # Keep the working planes in CPU cache even for wide RAWs.
    tile_rows = 16
    for start in range(0, rgb.shape[0], tile_rows):
        rows = slice(start, start + tile_rows)
        tile = _SRGB[np.ascontiguousarray(rgb[rows].transpose(2, 0, 1))]
        luma = _luma(tile)
        tone = curve[np.uint16(np.clip(luma, 0, 1) * 65535)]
        r, g, b = tile
        high = np.maximum(np.maximum(r, g), b)
        low = np.minimum(np.minimum(r, g), b)
        muted = 1 - (high - low) / np.maximum(high, 1e-6)

        # Cap shadow noise and boost muted colors while keeping hue in gamut.
        gain = np.minimum(tone / np.maximum(luma, 1e-6), 4)
        gain *= 1 + settings.color_boost * (0.45 + 0.55 * muted**2)
        np.minimum(gain, (1 - tone) / np.maximum(high - luma, 1e-6), out=gain)
        np.minimum(gain, tone / np.maximum(luma - low, 1e-6), out=gain)
        tile -= luma
        tile *= gain
        tile += tone
        np.clip(tile, 0, 1, out=tile)
        tile *= 255
        out[rows] = np.rint(tile, out=tile).transpose(1, 2, 0)
    return out


def color_features(rgb: np.ndarray) -> np.ndarray:
    """Weight each hue anchor by its share of sRGB chroma and by brightness."""
    channels = np.moveaxis(rgb, -1, 0)
    r, g, b = channels
    anchors = np.stack((
        r - np.maximum(g, b), np.minimum(r, g) - b,
        g - np.maximum(r, b), np.minimum(g, b) - r,
        b - np.maximum(r, g), np.minimum(b, r) - g,
    ), axis=-1)
    np.maximum(anchors, 0, out=anchors)
    chroma = anchors.sum(axis=-1)
    # A grey interpolates only between identity entries in the colour cube.
    anchors *= np.clip(chroma * (_COLOR_GRID_SIZE - 1) - 1, 0, 1)[..., None]
    bright = np.clip((_luma(channels) - 0.2) / 0.6, 0, 1)[..., None]
    return np.concatenate((anchors * (1 - bright), anchors * bright), axis=-1)


@lru_cache(maxsize=1)
def _color_lut(coefficients: ColorCoefficients) -> ImageFilter.Color3DLUT:
    axis = np.linspace(0, 1, _COLOR_GRID_SIZE, dtype=np.float32)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    rgb = np.stack((r, g, b), axis=-1)
    red, blue = np.moveaxis(color_features(rgb) @ np.asarray(coefficients, dtype=np.float32), -1, 0)
    green = -(0.2126 * red + 0.0722 * blue) / 0.7152
    corrected = rgb + np.stack((red, green, blue), axis=-1)

    # Reduce chroma just enough to fit sRGB without clipping individual channels.
    luma = _luma(np.moveaxis(rgb, -1, 0))
    scale = np.minimum((1 - luma) / np.maximum(corrected.max(axis=-1) - luma, 1e-6),
                       luma / np.maximum(luma - corrected.min(axis=-1), 1e-6))
    corrected += (np.minimum(scale, 1) - 1)[..., None] * (corrected - luma[..., None])
    return ImageFilter.Color3DLUT(_COLOR_GRID_SIZE, corrected.reshape(-1, 3))


def apply_auto_color(image: Image.Image, coefficients: ColorCoefficients = AUTO_V3_COLOR) -> Image.Image:
    """Apply v3 colour to an RGB image already rendered with the v2 tone and colour boost."""
    return image.filter(_color_lut(coefficients))
