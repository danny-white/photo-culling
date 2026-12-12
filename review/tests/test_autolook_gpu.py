import unittest

import numpy as np

from review.autolook import auto_look
from review.autolook_gpu import auto_look_gpu
from review.tests.test_autolook import autolook_frames

try:
    import torch
except (ImportError, OSError):
    torch = None


@unittest.skipIf(torch is None, "Torch is unavailable")
class AutoLookTorchTests(unittest.TestCase):
    def check_equivalence(self, device):
        for name, rgb, faces in autolook_frames():
            with self.subTest(frame=name, device=device):
                cpu = auto_look(rgb, faces=faces)
                actual = auto_look_gpu(rgb, faces=faces, device=device)
                self.assertEqual(actual.dtype, np.uint8)
                self.assertEqual(actual.shape, cpu.shape)
                diff = np.abs(cpu.astype(np.int16) - actual)
                self.assertGreaterEqual(np.mean(diff <= 1), 0.999)
                self.assertLessEqual(diff.max(), 3)

    def test_cpu_equivalence(self):
        # A large intra-op pool is slower for the small tiles in these tests.
        threads = torch.get_num_threads()
        try:
            torch.set_num_threads(min(threads, 4))
            self.check_equivalence("cpu")
        finally:
            torch.set_num_threads(threads)

    @unittest.skipUnless(torch is not None and torch.cuda.is_available(), "CUDA is unavailable")
    def test_cuda_equivalence(self):
        self.check_equivalence("cuda")
