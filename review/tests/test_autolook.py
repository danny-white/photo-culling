import unittest
from dataclasses import fields
from hashlib import sha256

import numpy as np
from PIL import Image

from review.autolook import (
    _SRGB, _luma, AutoSettings, apply_auto_color, auto_look, auto_look_regions,
    plan_auto_look, plan_auto_look_from,
)


def linear_rgb(srgb):
    linear = np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)
    return np.rint(linear * 65535).astype(np.uint16)


def gray_frame(values):
    gray = np.tile(values, (130, 1))
    return linear_rgb(np.repeat(gray[..., None], 3, axis=-1))


def autolook_frames():
    rng = np.random.default_rng(302)
    yield "random", rng.integers(0, 65536, (267, 319, 3), dtype=np.uint16), None

    ramp = np.r_[np.linspace(0.004, 0.18, 288), np.linspace(0.65, 0.98, 45)]
    light = ramp[None, :] * np.linspace(0.86, 1.0, 301)[:, None]
    backlit = linear_rgb(light[..., None] * [1.03, 1.0, 0.97])
    yield "backlit", backlit, [(0.25, 0.25, 0.6, 0.7, 0.94)]

    # Width exercises the two-pass sharpening and noise triggers chroma denoising.
    noisy = np.clip(0.10 + rng.normal(0, 0.045, (151, 4001, 3)), 0.0, 1.0)
    yield "noisy_dark", linear_rgb(noisy), None
    yield "tiny", rng.integers(0, 65536, (9, 13, 3), dtype=np.uint16)[:, ::-1], None


class AutoLookTests(unittest.TestCase):
    def test_plan_from_pieces_matches_every_field(self):
        settings = AutoSettings()
        for name, rgb, faces in autolook_frames():
            with self.subTest(frame=name):
                step, center = auto_look_regions(rgb.shape)
                luma = _luma(_SRGB[rgb[::step, ::step].transpose(2, 0, 1)])
                crop = rgb[center].copy() if center is not None else None
                if crop is not None:
                    self.assertLessEqual(max(crop.shape[:2]), 512)
                expected = plan_auto_look(rgb, settings, faces=faces)
                actual = plan_auto_look_from(luma, crop, rgb.shape, settings, faces=faces)
                for field in fields(expected):
                    with self.subTest(field=field.name):
                        a, b = getattr(actual, field.name), getattr(expected, field.name)
                        if isinstance(b, np.ndarray):
                            np.testing.assert_array_equal(a, b)
                        else:
                            self.assertEqual(a, b)

    def test_matches_pre_refactor_output_bytes(self):
        # Captured before splitting auto_look, using sha256(auto_look(...).tobytes()).
        expected = {
            "random": "5ef1e181acd394a3a73894841143f5627e08f57ef616472f1660e92b90531cc8",
            "backlit": "ab078a6c3f09e64df40453faf2243132dd90f83afa46b083c00589538b7ed866",
            "noisy_dark": "8c76e2ccf0ce5a655f49ab6ff24a197133014b36246f3dd74117255805012fe9",
            "tiny": "df3634cd7f9770ae91f4ae615f2f93f7d58a8320c069c1ee1bbe2e149f86361e",
        }
        for name, rgb, faces in autolook_frames():
            with self.subTest(frame=name):
                self.assertEqual(sha256(auto_look(rgb, faces=faces).tobytes()).hexdigest(), expected[name])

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

    def test_backlit_face_fill_lifts_shadowed_face_only_when_backlit(self):
        # Backlit portrait: bright 0.94 sky/rim on top/sides, dark 0.16 face in center.
        backlit = np.full((200, 200, 3), 0.92, dtype=np.float32)
        backlit[40:180, 30:170] = 0.16
        face_box = [(0.30, 0.30, 0.70, 0.70, 0.90)]
        without_face = auto_look(linear_rgb(backlit)) / 255
        with_face = auto_look(linear_rgb(backlit), faces=face_box) / 255
        self.assertGreater(with_face[80:120, 80:120].mean(), without_face[80:120, 80:120].mean() + 0.03)
        # Bright background stays below hard clip.
        self.assertLess(with_face[:20, :20].mean(), 0.99)

    def test_non_backlit_moody_portrait_is_not_over_brightened_by_face_box(self):
        # Moody portrait: low-contrast dark frame (max ~0.55) with dark face (0.14).
        moody = np.full((200, 200, 3), 0.45, dtype=np.float32)
        moody[40:160, 40:160] = 0.14
        face_box = [(0.25, 0.25, 0.75, 0.75, 0.92)]
        without_face = auto_look(linear_rgb(moody))
        with_face = auto_look(linear_rgb(moody), faces=face_box)
        np.testing.assert_array_equal(with_face, without_face)

    def test_noise_gated_sharpening_and_shadow_chroma_denoise(self):
        rng = np.random.default_rng(290)
        # Clean step edge should gain crisp local contrast; noisy dark patch should smooth chroma noise.
        clean = np.full((160, 160, 3), 0.42, dtype=np.float32)
        clean[:, 80:] = 0.52
        clean_out = auto_look(linear_rgb(clean)).astype(np.float32) / 255
        self.assertGreater(clean_out[80, 81, 0] - clean_out[80, 78, 0], 0.10)

        noisy_dark = np.clip(0.10 + rng.normal(0.0, 0.045, (160, 160, 3)), 0.0, 1.0).astype(np.float32)
        denoised = auto_look(linear_rgb(noisy_dark)).astype(np.float32) / 255
        raw_chroma = auto_look(linear_rgb(noisy_dark), AutoSettings(shadow_chroma_denoise=0.0)).astype(np.float32) / 255
        self.assertLess((denoised[..., 0] - denoised[..., 2]).std(),
                        (raw_chroma[..., 0] - raw_chroma[..., 2]).std())
