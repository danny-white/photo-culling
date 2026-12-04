import unittest

import numpy as np
from PIL import Image

from review.autolook import apply_auto_color, auto_look


def linear_rgb(srgb):
    linear = np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)
    return np.rint(linear * 65535).astype(np.uint16)


def gray_frame(values):
    gray = np.tile(values, (130, 1))
    return linear_rgb(np.repeat(gray[..., None], 3, axis=-1))


class AutoLookTests(unittest.TestCase):
    def test_low_key_frame_stays_dark(self):
        values = np.r_[np.linspace(0.008, 0.14, 250), np.linspace(0.26, 0.48, 6)]
        toned = auto_look(gray_frame(values))
        self.assertLess(np.median(toned) / 255, 0.23)

    def test_bright_flat_frame_keeps_brightness_and_contrast(self):
        values = np.linspace(0.80, 0.89, 256)
        toned = auto_look(gray_frame(values)) / 255
        self.assertGreaterEqual(toned.mean(), values.mean() - 1 / 255)
        self.assertLessEqual(toned.std(), values.std() + 1 / 255)

    def test_backlit_frame_lifts_shadows_and_retains_highlight_detail(self):
        values = np.r_[np.linspace(0.10, 0.17, 230), np.linspace(0.54, 1, 26)]
        toned = auto_look(gray_frame(values)) / 255
        self.assertGreater(np.median(toned), np.median(values) + 0.02)
        self.assertGreater(np.ptp(toned[:, -26:]), 0.04)
        self.assertLess(toned.max(), 1)

    def test_neutrals_stay_neutral_and_tones_keep_their_order(self):
        toned = auto_look(gray_frame(np.linspace(0.02, 0.98, 256)))
        np.testing.assert_array_equal(toned[..., 0], toned[..., 1])
        np.testing.assert_array_equal(toned[..., 1], toned[..., 2])
        self.assertTrue(np.all(np.diff(toned[0, :, 0].astype(np.int16)) >= 0))

    def test_v3_preserves_every_srgb_gray(self):
        gray = np.repeat(np.arange(256, dtype=np.uint8)[None, :, None], 3, axis=-1)
        corrected = np.asarray(apply_auto_color(Image.fromarray(gray)))
        np.testing.assert_array_equal(corrected, gray)

    def test_output_is_repeatable_in_range_and_keeps_input(self):
        rgb = np.random.default_rng(222).integers(0, 65536, (137, 320, 3), dtype=np.uint16)
        original = rgb.copy()
        toned = auto_look(rgb)
        self.assertEqual(toned.dtype, np.uint8)
        self.assertEqual(toned.shape, rgb.shape)
        self.assertTrue(0 <= toned.min() <= toned.max() <= 255)
        np.testing.assert_array_equal(toned, auto_look(rgb))
        np.testing.assert_array_equal(rgb, original)

    def test_v3_changes_color_and_is_repeatable_in_range(self):
        rgb = np.random.default_rng(223).integers(0, 65536, (137, 320, 3), dtype=np.uint16)
        toned = auto_look(rgb)
        image = Image.fromarray(toned)
        corrected = np.asarray(apply_auto_color(image))
        self.assertEqual(corrected.dtype, np.uint8)
        self.assertEqual(corrected.shape, rgb.shape)
        self.assertTrue(0 <= corrected.min() <= corrected.max() <= 255)
        self.assertTrue(np.any(corrected != toned))
        np.testing.assert_array_equal(corrected, np.asarray(apply_auto_color(image)))
        np.testing.assert_array_equal(np.asarray(image), toned)

    def test_chroma_keeps_its_direction(self):
        ramp = np.linspace(0.2, 0.65, 256)
        srgb = np.stack([ramp + 0.12, ramp + 0.04, ramp], axis=-1)[None, ...]
        toned = auto_look(linear_rgb(srgb)).astype(np.int16)
        np.testing.assert_allclose(toned[..., 0] - toned[..., 1],
                                   2 * (toned[..., 1] - toned[..., 2]), atol=2)
