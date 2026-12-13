import unittest

import numpy as np
from PIL import Image, ImageFilter

from review.autolook import AutoSettings, output_sharpen, plan_auto_look
from review.autolook_gpu import apply_auto_look_torch

try:
    import torch
except (ImportError, OSError):
    torch = None

if torch is not None:
    from review.export_gpu import export_auto_torch, thumbnail_8bit_torch, thumbnail_lanczos_torch, unsharp_mask_torch


@unittest.skipIf(torch is None, "Torch is unavailable")
class ExportTorchTests(unittest.TestCase):
    def setUp(self):
        threads = torch.get_num_threads()
        torch.set_num_threads(min(threads, 4))
        self.addCleanup(torch.set_num_threads, threads)
        self.rng = np.random.default_rng(42)

    def rgb(self, h, w):
        return self.rng.integers(0, 256, (h, w, 3), dtype=np.uint8)

    def check_finishing(self, device, shapes):
        for h, w, edge in shapes:
            with self.subTest(device=device, h=h, w=w, edge=edge):
                arr = self.rgb(h, w)
                pil = Image.fromarray(arr)
                pil.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                resized = thumbnail_lanczos_torch(torch.from_numpy(arr).to(device), edge)
                self.assertEqual(resized.device.type, device)
                self.assertEqual(resized.dtype, torch.uint8)
                np.testing.assert_array_equal(resized.cpu().numpy(), np.asarray(pil))

                # Use the same input on each side so resize and sharpen are checked independently.
                sharpened = unsharp_mask_torch(torch.tensor(np.asarray(pil), device=device))
                np.testing.assert_array_equal(sharpened.cpu().numpy(), np.asarray(output_sharpen(pil)))

    def test_cpu_finishing(self):
        self.check_finishing("cpu", [(1, 1, 1), (3, 7, 3), (11, 4, 6), (333, 3, 100),
                                     (25, 39, 11), (2667, 4000, 3000)])

    def test_sharpen_rounding_and_wide_box(self):
        arr = self.rgb(3, 7)
        for radius, percent, threshold in ((0, 42, 3), (1, 100, 3), (2, 150, 0), (6, 42, 3)):
            with self.subTest(radius=radius, percent=percent, threshold=threshold):
                pil = Image.fromarray(arr).filter(ImageFilter.UnsharpMask(radius, percent, threshold))
                actual = unsharp_mask_torch(torch.from_numpy(arr), radius, percent, threshold)
                np.testing.assert_array_equal(actual.numpy(), np.asarray(pil))

    def check_export(self, device):
        rgb16 = self.rng.integers(0, 65536, (129, 195, 3), dtype=np.uint16)
        settings = AutoSettings()
        plan = plan_auto_look(rgb16, settings)
        look = apply_auto_look_torch(rgb16, plan, settings, device=device)
        for edge in (None, 0, 200, 130, 40):
            with self.subTest(device=device, edge=edge):
                pil = Image.fromarray(look)
                if edge and edge < max(pil.size):
                    pil.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                    np.testing.assert_array_equal(thumbnail_8bit_torch(look, edge, device), np.asarray(pil))
                    pil = output_sharpen(pil)
                actual = export_auto_torch(rgb16, plan, settings, edge=edge, device=device)
                np.testing.assert_array_equal(actual, np.asarray(pil))

    def test_cpu_export(self):
        self.check_export("cpu")

    def test_integer_reduce_fallback(self):
        for h, w, edge in ((16, 24, 6), (25, 39, 10)):
            with self.subTest(h=h, w=w, edge=edge):
                arr = self.rgb(h, w)
                self.assertIsNone(thumbnail_lanczos_torch(torch.from_numpy(arr), edge))
                pil = Image.fromarray(arr)
                pil.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                np.testing.assert_array_equal(thumbnail_8bit_torch(arr, edge, "cpu"), np.asarray(pil))

    def check_integer_reduce_on_device(self, device):
        for h, w, edge in ((24, 24, 6), (25, 41, 10), (57, 32, 7), (3, 57, 9), (3, 401, 100),
                           (900, 3, 100), (79, 121, 12)):
            with self.subTest(device=device, h=h, w=w, edge=edge):
                arr = self.rgb(h, w)
                pil = Image.fromarray(arr)
                pil.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                resized = thumbnail_lanczos_torch(torch.from_numpy(arr).to(device), edge, allow_reduce=True)
                self.assertEqual(resized.device.type, device)
                np.testing.assert_array_equal(resized.cpu().numpy(), np.asarray(pil))

    def test_cpu_integer_reduce_on_device(self):
        self.check_integer_reduce_on_device("cpu")

    @unittest.skipUnless(torch is not None and torch.cuda.is_available(), "CUDA is unavailable")
    def test_cuda_equivalence(self):
        self.check_finishing("cuda", [(1, 1, 1), (3, 7, 3), (2667, 4000, 3000)])
        self.check_export("cuda")
        self.check_integer_reduce_on_device("cuda")
