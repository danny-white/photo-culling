import csv
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

try:
    import rawpy
    import torch
except (ImportError, OSError):
    torch = None
else:
    from review import raw_gpu


def bayer(height=24, width=26):
    return SimpleNamespace(
        raw_type=rawpy.RawType.Flat, num_colors=3, color_desc=b"RGBG",
        raw_pattern=np.array([[0, 1], [3, 2]], np.uint8),
        raw_image_visible=np.full((height, width), 1024, np.uint16),
        black_level_per_channel=[0] * 4, white_level=4095,
        camera_whitebalance=[1, 1, 1, 1], color_matrix=np.zeros((3, 4)),
        rgb_xyz_matrix=np.eye(4, 3, dtype=np.float32),
        sizes=SimpleNamespace(flip=0, pixel_aspect=1, width=width, height=height,
                              iwidth=width, iheight=height, top_margin=0, left_margin=0),
    )


@unittest.skipIf(torch is None, "Requires torch and rawpy")
class RawGpuTests(unittest.TestCase):
    def test_supports(self):
        for pattern in ([[0, 1], [3, 2]], [[2, 1], [1, 0]], [[3, 0], [2, 1]], [[1, 2], [0, 3]]):
            raw = bayer()
            raw.raw_pattern = np.array(pattern)
            self.assertTrue(raw_gpu.supports(raw))
        for attr, value in (
            ("raw_pattern", None), ("raw_pattern", np.zeros((6, 6), np.uint8)),
            ("raw_pattern", np.array([[0, 2], [1, 3]])), ("raw_type", rawpy.RawType.Stack),
            ("num_colors", 4), ("color_desc", b"RGBE"), ("color_desc", b"CMYG"),
            ("raw_image_visible", np.zeros((24, 26, 3), np.uint16)),
            ("camera_whitebalance", [0] * 4), ("rgb_xyz_matrix", np.zeros((4, 3))),
        ):
            with self.subTest(attr=attr, value=value):
                raw = bayer()
                setattr(raw, attr, value)
                self.assertFalse(raw_gpu.supports(raw))
                with self.assertRaises(ValueError):
                    raw_gpu.postprocess_torch(raw, device="cpu")

    def test_black_and_white_balance(self):
        mosaic = torch.tensor([[110, 120], [140, 25]], dtype=torch.uint16)
        scaled, clip = raw_gpu._scale(mosaic, bayer().raw_pattern, [10, 20, 30, 40],
                                      410, [4, 2, 1, 3])
        np.testing.assert_array_equal(scaled.numpy(), [[16383, 8191], [12287, 0]])
        self.assertEqual(clip, 16383)
        self.assertEqual(mosaic[0, 0].item(), 110)

    def test_maximum_threshold_and_missing_second_green(self):
        for value, expected in ((750, 49151), (751, 65535), (1200, 65535)):
            plane = torch.tensor([[value, 500], [500, 0]], dtype=torch.uint16)
            scaled, _ = raw_gpu._scale(plane, bayer().raw_pattern, [0] * 4, 1000, [2, 1, 1, 0])
            self.assertEqual(scaled[0, 0].item(), expected)
            self.assertEqual(scaled[0, 1], scaled[1, 0])
            self.assertEqual(scaled[0, 1].item(), int(500 * 32767.5 / (751 if value == 751 else 1000)))

    def test_orientation(self):
        image = torch.arange(6).reshape(2, 3, 1)
        for flip, expected in enumerate((
            [[0, 1, 2], [3, 4, 5]], [[2, 1, 0], [5, 4, 3]],
            [[3, 4, 5], [0, 1, 2]], [[5, 4, 3], [2, 1, 0]],
            [[0, 3], [1, 4], [2, 5]], [[2, 5], [1, 4], [0, 3]],
            [[3, 0], [4, 1], [5, 2]], [[5, 2], [4, 1], [3, 0]],
        )):
            self.assertEqual(raw_gpu._orient(image, flip)[:, :, 0].tolist(), expected)

    def test_demosaic_constant_fields(self):
        table = raw_gpu._lab_table("cpu")
        matrix = np.eye(3).tolist()
        for levels in ((4000, 4000, 4000), (15000, 333, 1777)):
            for sites in ([(0, 0), (1, 1)], [(1, 0), (0, 1)]):
                plane = torch.full((21, 23), float(levels[1]))
                for (y, x), value in zip(sites, levels[::2]):
                    plane[y::2, x::2] = value
                for rgb in (raw_gpu._bilinear(plane, sites), raw_gpu._ahd(plane, sites, matrix, table)):
                    for channel, level in zip(rgb, levels):
                        self.assertTrue(torch.all(channel == level))

    def test_blend(self):
        rgb = torch.tensor([[123, 333, 565], [33611, 27859, 22168], [40000, 42000, 44000]]).float()
        actual = torch.stack(raw_gpu._blend(rgb.T, 31940), dim=1)
        self.assertEqual(actual.tolist(), [[123, 333, 565], [32795, 27862, 22979], [42000] * 3])

    def test_strip_boundaries_and_visible_origin(self):
        raw = bayer(65, 39)
        raw.raw_image_visible = np.random.default_rng(7).integers(0, 4096, (65, 39), dtype=np.uint16)
        for algorithm in ("ahd", "fast"):
            expected = raw_gpu.postprocess_torch(raw, device="cpu", demosaic=algorithm)
            raw.sizes.top_margin = 1
            raw.raw_pattern = raw.raw_pattern[::-1]
            with patch.object(raw_gpu, "_STRIP", 16):
                actual = raw_gpu.postprocess_torch(raw, device="cpu", demosaic=algorithm)
            np.testing.assert_array_equal(actual, expected)
            raw.sizes.top_margin = 0
            raw.raw_pattern = raw.raw_pattern[::-1]

    def test_real_raw(self):
        manifest = Path(__file__).resolve().parents[2] / "eval/auto-look/photos.tsv"
        with manifest.open(encoding="utf-8", newline="") as f:
            path = next(csv.DictReader(f, delimiter="\t"))["source_path"]
        try:
            with open(path, "rb") as f:
                f.read(1)
        except OSError as exc:
            self.skipTest(f"NAS unavailable: {exc}")
        with rawpy.imread(path) as raw:
            self.assertTrue(raw_gpu.supports(raw))
            actual = raw_gpu.postprocess_torch(raw, device="cpu")
            reference = raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                                        gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend)
        self.assertEqual(actual.dtype, np.uint16)
        self.assertEqual(actual.shape, reference.shape)
        squared = 0
        for y in range(0, len(actual), 128):
            d = np.subtract(actual[y:y+128], reference[y:y+128], dtype=np.float32)
            squared += np.square(d).sum(dtype=np.float64)
        # Rare homogeneity ties may flip with platform-specific powf rounding.
        self.assertLess(np.sqrt(squared / actual.size), 2.0)
