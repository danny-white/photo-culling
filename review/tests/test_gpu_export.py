import os
import subprocess
import sys
import unittest
from contextlib import nullcontext
from dataclasses import fields
from unittest.mock import Mock, patch

import numpy as np
import rawpy

from review import autolook, gpu_export
from review.tests.test_autolook import autolook_frames

try:
    import torch
except (ImportError, OSError):
    torch = None


class OptionalTorchTests(unittest.TestCase):
    def test_import_and_render_without_torch(self):
        subprocess.run([sys.executable, "-c", """
import sys
from unittest.mock import patch
import numpy as np
from review import gpu_export
assert "torch" not in sys.modules, "importing gpu_export loaded Torch"
sys.modules["torch"] = None
with patch.dict("os.environ", CULLING_GPU_EXPORT="auto"):
    with patch.object(gpu_export.raw_render, "decode_raw_headroom",
                      return_value=np.zeros((16, 18, 3), dtype=np.uint16)):
        image, info = gpu_export.render_auto("photo.ARW", faces=None, edge=None)
assert image.size == (18, 16)
assert info["gpu"] == "no-torch"
assert info["decode"] == "cpu"
"""], check=True)


@unittest.skipIf(torch is None, "Requires Torch")
class GpuExportTests(unittest.TestCase):
    def setUp(self):
        threads = torch.get_num_threads()
        torch.set_num_threads(min(threads, 4))
        self.addCleanup(torch.set_num_threads, threads)
        self.enterContext(patch.dict(os.environ, CULLING_GPU_EXPORT="cpu"))

    def check_render(self, frame, faces, edge, decode):
        with patch.object(gpu_export.raw_render, "decode_raw_headroom", return_value=frame) as cpu:
            actual, info = gpu_export.render_auto("photo.ARW", faces=faces, edge=edge)
            cpu.assert_not_called()
            with patch.dict(os.environ, CULLING_GPU_EXPORT="off"):
                expected, _ = gpu_export.render_auto("photo.ARW", faces=faces, edge=edge)
        self.assertEqual((info["gpu"], info["decode"]), ("yes", decode))
        for key in ("auto_decode", "auto_look", "resize", "auto_unpack"):
            self.assertGreaterEqual(info[key], 0)
        self.assertEqual((actual.mode, actual.size), (expected.mode, expected.size))
        diff = np.abs(np.asarray(expected, dtype=np.int16) - np.asarray(actual))
        self.assertGreaterEqual(np.mean(diff <= 1), 0.999)
        self.assertLessEqual(diff.max(), 3)

    def test_torch_with_libraw_decode_matches_cpu(self):
        for name, frame, faces in autolook_frames():
            with self.subTest(frame=name):
                raw = Mock(raw_type=rawpy.RawType.Stack)
                raw.postprocess.return_value = np.ascontiguousarray(frame)
                edge = {"random": 250, "backlit": 80, "tiny": 250, "noisy_dark": 3000}[name]
                with patch.object(rawpy, "imread", return_value=nullcontext(raw)):
                    for limit in (None, edge):
                        self.check_render(frame, faces, limit, "cpu")
                self.assertEqual(raw.unpack.call_count, 2)
                raw.postprocess.assert_called_with(use_camera_wb=True, no_auto_bright=True,
                                                  output_bps=16, gamma=(1, 1),
                                                  highlight_mode=rawpy.HighlightMode.Blend)

    def test_torch_with_device_decode_keeps_orientation(self):
        from review import raw_gpu
        from review.tests.test_raw_gpu import bayer

        raw = bayer()
        raw.unpack = Mock()
        raw.sizes.flip = 6
        raw.raw_image_visible[0:7] = 2500
        frame = raw_gpu.postprocess_torch(raw, device="cpu")
        self.assertEqual(frame.shape, (26, 24, 3))
        with patch.object(rawpy, "imread", return_value=nullcontext(raw)):
            self.check_render(frame, None, 22, "gpu")
        raw.unpack.assert_called_once()

    def test_torch_sample_and_crop_give_the_same_plan(self):
        for name, frame, faces in autolook_frames():
            with self.subTest(frame=name):
                expected = autolook.plan_auto_look(frame, autolook.AutoSettings(), faces=faces)
                actual = gpu_export._plan_torch(torch.from_numpy(np.ascontiguousarray(frame)), faces)
                for field in fields(expected):
                    np.testing.assert_equal(getattr(actual, field.name), getattr(expected, field.name),
                                            err_msg=field.name)

    def test_failed_torch_render_clears_cache_and_falls_back(self):
        _, frame, faces = next(autolook_frames())
        with patch.object(gpu_export, "_render_torch", side_effect=torch.OutOfMemoryError), \
                patch.object(torch.cuda, "empty_cache") as empty, \
                patch.object(gpu_export.raw_render, "decode_raw_headroom", return_value=frame) as cpu, \
                self.assertLogs(gpu_export.log, level="WARNING") as logs:
            result, info = gpu_export.render_auto("/photos/oom.ARW", faces=faces, edge=None)
        self.assertEqual((info["gpu"], info["decode"]), ("error:OutOfMemoryError", "cpu"))
        self.assertEqual(len(logs.output), 1)
        self.assertIn("oom.ARW", logs.output[0])
        self.assertIn("OutOfMemoryError", logs.output[0])
        empty.assert_called_once()
        cpu.assert_called_once()
        np.testing.assert_array_equal(result, autolook.auto_look(frame, faces=faces))

    def check_cpu_route(self, status):
        frame = np.zeros((20, 21, 3), dtype=np.uint16)
        with patch.object(gpu_export, "_render_torch") as gpu, \
                patch.object(gpu_export.raw_render, "decode_raw_headroom", return_value=frame) as cpu:
            result, info = gpu_export.render_auto("photo.ARW", faces=None, edge=None)
        self.assertEqual((info["gpu"], info["decode"]), (status, "cpu"))
        self.assertEqual(result.size, (21, 20))
        gpu.assert_not_called()
        cpu.assert_called_once()

    def test_busy_gate_falls_back(self):
        with gpu_export.GpuGate._lock, patch.object(gpu_export, "_GATE", gpu_export.GpuGate(timeout=0.01)):
            self.check_cpu_route("busy")

    def test_free_vram_below_threshold_falls_back(self):
        with patch.dict(os.environ, CULLING_GPU_EXPORT="auto", CULLING_GPU_MIN_FREE_MB="64"), \
                patch.object(torch.cuda, "is_available", return_value=True), \
                patch.object(torch.cuda, "mem_get_info", return_value=(63 * 1024**2, 2 * 1024**3)):
            self.check_cpu_route("busy")

    def test_off_falls_back(self):
        with patch.dict(os.environ, CULLING_GPU_EXPORT="off"), patch.object(torch.cuda, "is_available") as cuda:
            self.check_cpu_route("off")
        cuda.assert_not_called()
