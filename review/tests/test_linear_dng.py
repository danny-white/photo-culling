import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
try:
    import cv2  # noqa: F401
    import linear_dng as ld
    import tifffile
except ImportError:
    ld = None

NEUTRAL = np.array([.4, 1, .65])


@unittest.skipIf(ld is None, "requires merge dependencies")
class LinearDng(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = self.dir / "x.dng"

    def write(self, grey, dtype, exposure=0.0, **kw):
        """A picture of neutral greys given as fractions of the white level."""
        black, white = ld.levels(dtype)
        pixels = (np.asarray(grey, np.float32)[..., None] * NEUTRAL * (white - black) + black).astype(dtype)
        profile = ld.camera_profile("SONY", "ILCE-7RM3")
        with patch("linear_dng.subprocess.run"):        # exiftool copies the shot data from a RAW
            ld.write_dng(self.path, pixels, neutral=NEUTRAL, profile=profile, exposure=exposure,
                         source=self.path, software="test", **kw)
        return pixels

    def test_pixels_come_back_exactly_with_noise_below_black(self):
        import imagecodecs
        grey = np.random.default_rng(1).normal(0, .003, (600, 700))
        for dtype in (np.uint16, np.float16):
            pixels = self.write(grey, dtype)
            self.assertTrue((pixels < ld.levels(dtype)[0]).any())
            with tifffile.TiffFile(self.path) as tif:
                page = tif.pages[0].pages[0]
                offset, count = page.dataoffsets[0], page.databytecounts[0]
                self.assertEqual((page.photometric, page.shape), (ld.LINEAR_RAW, (600, 700, 3)))
            tile = imagecodecs.jpegxl_decode(self.path.read_bytes()[offset:offset + count])
            np.testing.assert_array_equal(tile, pixels[:512, :512])

    def test_shadow_scale_undoes_exposure(self):
        for stops, scale in ((0, 1), (3, .125)):
            self.write(np.full((64, 64), .1), np.uint16, exposure=stops)
            with tifffile.TiffFile(self.path) as tif:
                num, den = tif.pages[0].tags[50739].value
            self.assertAlmostEqual(num / den, scale)

    def test_readers_apply_exposure_and_keep_greys_grey(self):
        for dtype in (np.uint16, np.float16):
            self.write(np.full((300, 520), .02), dtype, exposure=3 - .15)
            linear = ld.read_headroom(self.path) / 65535
            np.testing.assert_allclose(linear, .16, atol=.002)
            self.assertEqual(ld.read_headroom(self.path, max_pixels=50000).shape, (150, 260, 3))
            picture = ld.read_picture(self.path)
            self.assertLessEqual(int(np.ptp(picture[100, 100].astype(int))), 1)
            self.assertGreater(ld.read_picture(self.path, 1).mean(), picture.mean())

    def test_reader_refuses_other_files(self):
        tifffile.imwrite(self.path, np.zeros((8, 8, 3), np.uint8))
        with self.assertRaises(ValueError):
            ld.read_picture(self.path)


if __name__ == "__main__":
    unittest.main()
