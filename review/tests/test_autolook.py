import numpy as np

from review.autolook import auto_look


def ramp(dark, bright):
    gray = np.tile(np.linspace(dark, bright, 256).round().astype(np.uint8), (130, 1))
    return np.repeat(gray[..., None], 3, axis=-1)


def test_dark_frame_moves_toward_midtone():
    dark = ramp(12, 75)
    assert np.median(auto_look(dark)) > np.median(dark) + 20


def test_bright_frame_moves_toward_midtone():
    bright = ramp(185, 240)
    assert np.median(auto_look(bright)) < np.median(bright) - 8


def test_low_contrast_frame_gains_contrast():
    flat = ramp(110, 135)
    toned = auto_look(flat)
    assert np.ptp(toned) > np.ptp(flat) + 8
    assert abs(np.median(toned) - np.median(flat)) < 8


def test_balanced_frame_changes_little_and_keeps_neutrals():
    balanced = ramp(6, 249)
    toned = auto_look(balanced)
    assert np.abs(toned.astype(np.int16) - balanced).mean() < 6
    np.testing.assert_array_equal(toned[..., 0], toned[..., 1])
    np.testing.assert_array_equal(toned[..., 1], toned[..., 2])
    assert np.all(np.diff(toned[0, :, 0].astype(np.int16)) >= 0)


def test_output_is_repeatable_in_range_and_keeps_input():
    rgb = np.random.default_rng(222).integers(0, 256, (137, 320, 3), dtype=np.uint8)
    original = rgb.copy()
    toned = auto_look(rgb)
    assert toned.dtype == np.uint8
    assert toned.shape == rgb.shape
    assert 0 <= toned.min() <= toned.max() <= 255
    np.testing.assert_array_equal(toned, auto_look(rgb))
    np.testing.assert_array_equal(rgb, original)


def test_chroma_keeps_its_direction_under_vibrance():
    rgb = ramp(80, 170)
    rgb[..., 0] += 36
    rgb[..., 1] += 12
    toned = auto_look(rgb).astype(np.int16)
    # The same R-G to G-B ratio, within 8-bit rounding.
    np.testing.assert_allclose(toned[..., 0] - toned[..., 1],
                               2 * (toned[..., 1] - toned[..., 2]), atol=2)
