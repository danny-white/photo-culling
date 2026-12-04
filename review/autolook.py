"""Scene-based tone and color for linear, camera-white-balanced RAW RGB."""

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class AutoSettings:
    exposure_floor: float = 0.353
    low_key_floor: float = 0.480
    shadow_lift: float = 0.481
    contrast: float = 0.111
    color_boost: float = 0.354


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
    for start in range(0, rgb.shape[0], 128):
        rows = slice(start, start + 128)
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
