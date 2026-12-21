import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
try:
    import torch
    import hdr_merge as h
except ImportError:
    torch = None


@unittest.skipIf(torch is None, "requires merge dependencies")
class FusionTests(unittest.TestCase):
    def frame(self, ev, data, iso=100):
        return h.FrameInfo(Path(f"{ev}.ARW"), ev, "SONY", "test", [1]*3, None, iso, data.copy())

    def test_clipped_intermediate_and_edges(self):
        scene = np.repeat(np.array([.1, 1.5, 4, 8, 12, 16], np.float32), 64)
        scene = np.broadcast_to(scene[None,:,None], (401,384,3)).copy()
        frames = [self.frame(ev, (scene * 2.**ev).clip(0,1)) for ev in (-6,-3,0,3,6)]
        maps = []
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3,dtype=np.float32), {})), \
             patch.object(h, "alignment_check", return_value=None):
            output, stats = h.merge_n_frames_gpu(frames, torch.device("cpu"), evidence=maps)
        np.testing.assert_allclose(output[:,32::64], scene[:,32::64], atol=.005)
        self.assertEqual(np.concatenate(maps, axis=1).shape, (8,101,96))
        shift = np.eye(3,dtype=np.float32)
        shift[0,2] = .25
        _, ok = h.warp_strip_homography_gpu(scene, shift, 0, 128, torch.device("cpu"))
        self.assertFalse(ok[:,:,:,-1].any())

    def test_iso_does_not_buy_photons(self):
        scene = np.zeros((4,4,3))
        base = self.frame(0,scene)
        for frame in [self.frame(3,scene,400), self.frame(6,scene,3200)]:
            self.assertEqual(h.light_ratio(frame,base), 2)

    def test_bad_warp(self):
        H = np.eye(3)
        H[0,2] = .5
        self.assertEqual(h.alignment_check(H, None, None, None, None, 1), "insufficient overlap")
