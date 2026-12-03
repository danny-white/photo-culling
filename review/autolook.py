"""A histogram-based Auto look for decoded 8-bit sRGB."""

import numpy as np


def _luma(rgb: np.ndarray) -> np.ndarray:
    r, g, b = rgb
    return g + 0.2126 * (r - g) + 0.0722 * (b - g)


def _tone_settings(rgb: np.ndarray) -> tuple[float, float, float, float, float]:
    # Sample across the frame. Bound the stretch to keep flat scenes and noise in check.
    step = max(1, int((rgb.shape[0] * rgb.shape[1] / 65_536) ** 0.5))
    sample = rgb[::step, ::step].transpose(2, 0, 1).astype(np.float32) / 255
    low, shadow, middle, highlight, high = np.percentile(_luma(sample), [0.5, 25, 50, 75, 99.5])
    black = min(low, 0.12)
    white = max(high, 0.82)
    middle = np.clip((middle - black) / (white - black), 0.01, 0.99)
    gamma = np.clip(1 + 0.60 * (np.log(0.48) / np.log(middle) - 1), 0.75, 1.32)
    lift = 0.12 + 0.22 * np.clip((0.32 - shadow) / 0.28, 0, 1)
    pull = 0.16 + 0.24 * np.clip((highlight - 0.62) / 0.30, 0, 1)
    return black, white, gamma, lift, pull


def auto_look(rgb: np.ndarray) -> np.ndarray:
    """Return a new uint8 RGB image with a gentle tone curve and vibrance boost."""
    if rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[2] != 3 or not rgb.size:
        raise ValueError("Auto look needs a non-empty uint8 RGB image")

    black, white, gamma, lift, pull = _tone_settings(rgb)
    out = np.empty_like(rgb)
    for start in range(0, rgb.shape[0], 128):
        rows = slice(start, start + 128)
        tile = rgb[rows].transpose(2, 0, 1).astype(np.float32, order="C") / 255
        luma = _luma(tile)
        tone = np.clip((luma - black) / (white - black), 0, 1) ** gamma
        # Open shadows, soften highlights, and add a small S-curve around the middle.
        tone += tone * (1 - tone) * (lift * (1 - tone) - pull * tone + 0.24 * (tone - 0.5))

        # Keep the same chroma direction and camera white balance. Boost muted colors
        # gently and limit chroma at the gamut boundary instead of clipping channels.
        r, g, b = tile
        high = np.maximum(np.maximum(r, g), b)
        low = np.minimum(np.minimum(r, g), b)
        muted = 1 - (high - low) / np.maximum(high, 1e-6)
        gain = np.minimum(tone / np.maximum(luma, 1e-6), 1.5) * (1 + 0.10 * muted**2)
        np.minimum(gain, (1 - tone) / np.maximum(high - luma, 1e-6), out=gain)
        np.minimum(gain, tone / np.maximum(luma - low, 1e-6), out=gain)
        tile -= luma
        tile *= gain
        tile += tone
        np.clip(tile, 0, 1, out=tile)
        tile *= 255
        out[rows] = np.rint(tile, out=tile).transpose(1, 2, 0)
    return out
