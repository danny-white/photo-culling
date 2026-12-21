import importlib.util
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import pano_hugin as ph


def project(frames, cps=()):
    """A minimal Hugin project: image lines with y/p/r/v and control-point lines."""
    lines = ["p f1 w1000 h500 v120"]
    lines += [f'i w6000 h4000 f0 v{v} r{r} p{p} y{y} n"prev_{k:03d}.tif"'
              for k, (y, p, r, v) in enumerate(frames)]
    lines += [f"c n{a} N{b} x1 y1 X2 Y2 t0" for a, b in cps]
    return "\n".join(lines) + "\n"


class Geometry(unittest.TestCase):
    def test_undistort_maps_identity_without_profile_and_stretch_at_corners(self):
        mx, my = ph.undistort_maps(9, 5, None)
        self.assertTrue(np.array_equal(mx[0], np.arange(9)) and np.array_equal(my[:, 0], np.arange(5)))
        knots = [0.0, 0.0, 1638.4]  # +10 % at the corner, nothing at the centre
        mx, my = ph.undistort_maps(9, 5, knots)
        self.assertAlmostEqual(float(mx[2, 4]), 4.0)
        self.assertAlmostEqual(float(mx[0, 0]), 4 - 4 * 1.1, places=4)
        self.assertAlmostEqual(float(my[4, 8]), 2 + 2 * 1.1, places=4)

    def test_inscribed_preview_preserves_valid_pixels(self):
        from review.panorama import safe_crop
        valid = np.zeros((10, 20), bool)
        valid[1:9, 2:19] = True
        valid[0, 10:15] = True
        self.assertEqual(safe_crop(valid), [.1, .1, .85, .8])
        self.assertIsNone(safe_crop(np.zeros_like(valid)))
        self.assertEqual(safe_crop(np.ones_like(valid)), [0, 0, 1, 1])

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "requires the merge worker's OpenCV")
    def test_seam_guide_traces_once_inside_valid_pixels(self):
        from PIL import Image
        mask = np.zeros((100, 160), np.uint8)
        for y in range(100):
            mask[y, 80 + y // 4:] = 255
        valid = np.ones(mask.shape, bool)
        valid[:10] = False
        with tempfile.TemporaryDirectory() as tmp:
            Image.fromarray(mask).save(Path(tmp) / "mask-1.tif")
            lines = ph.seam_lines(Path(tmp), 160, 100, valid)
        self.assertEqual(len(lines), 1)
        start, end = sorted((lines[0][0][1], lines[0][-1][1]))
        self.assertTrue(.10 <= start < .15)
        self.assertGreater(end, .95)
        self.assertTrue(all(abs(x * 160 - (80 + y * 25)) < 2 for x, y in lines[0]))

    def test_projection_rule(self):
        narrow = project([(-20, 0, 0, 50), (0, 0, 0, 50)])
        wide = project([(-60, 0, 0, 50), (0, 0, 0, 50), (60, 0, 0, 50)])
        tilted = project([(-25, 12, 0, 50), (25, 12, 0, 50)])       # 100 deg, looking up 12
        slight = project([(-25, 8.3, 0, 50), (25, 8.3, 0, 50)])     # 100 deg, looking up 8.3
        self.assertEqual([ph.choose_projection(t) for t in (narrow, wide, tilted, slight)], [0, 1, 0, 1])

    def test_sweep_tilt(self):
        yaws = [-40, -20, 0, 20, 40]
        level = project([(y, 1.0, 0, 50) for y in yaws])
        self.assertAlmostEqual(ph.sweep_tilt_deg(level), 0.0, places=6)
        tilted = project([(y, math.degrees(math.radians(y) * 0.05), 0, 50) for y in yaws])
        self.assertAlmostEqual(ph.sweep_tilt_deg(tilted), math.degrees(0.05), places=4)
        two_rows = project([(y, 20 * (k % 2), 0, 50) for k, y in enumerate(yaws)])
        self.assertIsNone(ph.sweep_tilt_deg(two_rows))
        self.assertIsNone(ph.sweep_tilt_deg(project([(0, 0, 0, 50), (20, 0, 0, 50)])))

    def test_control_points_per_image(self):
        text = project([(0, 0, 0, 50)] * 3, cps=[(0, 1), (0, 1), (1, 2)])
        self.assertEqual(ph.cps_per_image(text), [2, 3, 1])

    def test_weak_frames_placed_from_neighbours(self):
        im = [dict(y=y, p=p, r=r, v=50) for y, p, r in
              [(0, 1, 0.5), (20, 3, 1.5), (40, 9, 9), (60, 5, 2.5), (80, 9, 9)]]
        pos = ph.weak_frame_positions(im, [2, 4])
        self.assertEqual(pos[2], (40.0, 4.0, 2.0))              # interpolated between 1 and 3
        self.assertEqual(pos[4], (80.0, 5.0, 2.5))              # one step past the last strong frame


class Tools(unittest.TestCase):
    def test_reports_missing_tools(self):
        with patch.dict(os.environ, {"PATH": "/nonexistent", "HUGIN_ENV": ""}):
            msg = ph.available()
        self.assertTrue(msg.startswith("missing Hugin tools: pto_gen"))

    def test_stitch_refuses_without_tools(self):
        with patch.object(ph, "available", return_value="missing Hugin tools: nona"):
            with self.assertRaisesRegex(RuntimeError, "nona"):
                ph.stitch_panorama_dng(["a.ARW", "b.ARW"], "out.dng")


if __name__ == "__main__":
    unittest.main()
