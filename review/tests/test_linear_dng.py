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


@unittest.skipIf(ld is None, "requires merge dependencies")
class Calm(unittest.TestCase):
    GREEN = np.array([[False, True], [True, False]])

    def frame(self, H=600, W=400, texture=0):
        """A flat grey scene as the camera's noise and a demosaicer leave it, and that noise's size.

        texture: stripes as part of the scene, in units of the noise."""
        rng = np.random.default_rng(0)
        electrons, black = ld.noise_model(800)
        level = np.where(np.arange(W) < 200, .05, .2)[None].repeat(H, 0)
        sigma = np.sqrt(1.3 * (level / electrons + black))
        n = rng.normal(size=(H, W)) * sigma
        # A missing green: two neighbours along a direction picked from noise, and noise of red and blue.
        pairs = [(np.roll(n, 1, k) + np.roll(n, -1, k)) / 2 for k in (0, 1)]
        guess = np.where(rng.random((H, W)) < .5, *pairs) + rng.normal(size=(H, W)) * sigma * .65
        y, x = np.mgrid[:H, :W]
        n = np.where(self.GREEN[y % 2, x % 2], n, guess)
        stripes = np.where(x % 4 < 2, 1, -1) * texture * sigma
        scene = ((level + stripes)[..., None] * NEUTRAL).astype(np.float32)
        return scene, scene + (n[..., None] * NEUTRAL).astype(np.float32), stripes

    def test_less_grain_and_the_same_colours_and_edges(self):
        scene, rgb, _ = self.frame()
        out = ld.calm(rgb.copy(), self.GREEN, NEUTRAL, 800)
        for part in (np.s_[20:-20, 20:150], np.s_[20:-20, 250:380]):
            self.assertLess((out - scene)[part][..., 1].std(), .85 * (rgb - scene)[part][..., 1].std())
        np.testing.assert_allclose((out / NEUTRAL).std(-1), (rgb / NEUTRAL).std(-1), atol=1e-6)     # greys stay grey
        np.testing.assert_array_equal(out[::2, 1::2], rgb[::2, 1::2])      # a measured green isn't touched
        np.testing.assert_array_equal(out[:, 190:210], rgb[:, 190:210])    # nor anything around an edge

    def test_faint_texture_is_kept(self):
        # Stripes weaker than the noise hardly show, but they are the scene.
        scene, rgb, stripes = self.frame(texture=.9)
        out = ld.calm(rgb.copy(), self.GREEN, NEUTRAL, 800)
        part = np.s_[20:-20, 20:150]
        self.assertGreater((out - rgb + scene)[part][..., 1].astype(float).ravel() @ stripes[part].ravel(),
                           .95 * (scene[part][..., 1].astype(float).ravel() @ stripes[part].ravel()))

    def test_green_sites_follow_the_way_the_picture_is_turned(self):
        class Raw:
            raw_pattern, color_desc = np.array([[0, 1], [3, 2]]), b"RGBG"
            raw_image_visible = np.zeros((6, 8))
            class sizes: flip = 0
        sensor = np.zeros((6, 8), bool)
        for y in range(6):
            for x in range(8):
                sensor[y, x] = b"RGBG"[Raw.raw_pattern[y % 2, x % 2]] == ord("G")
        turned = {0: sensor, 3: sensor[::-1, ::-1], 5: np.rot90(sensor), 6: np.rot90(sensor, -1)}
        for flip, picture in turned.items():
            Raw.sizes.flip = flip
            np.testing.assert_array_equal(ld.green_sites(Raw), picture[:2, :2], str(flip))
            np.testing.assert_array_equal(ld.green_sites(Raw, 0), sensor[:2, :2])


if __name__ == "__main__":
    unittest.main()
