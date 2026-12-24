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

    # Lightroom's panoramas: a curve and a black level for each colour, and its crop on the preview.
    BLACK = (100, 300, 200)
    CURVES = ((.001, .06, .9), (0, .05, .95), (.002, .1, .8))

    def lightroom(self, linear, crop=None, angle=0, preview=(64, 128), opcode=8, white_xy=False,
                  software="Adobe Photoshop Lightroom Classic 14.3.1"):
        """A DNG as Lightroom writes a panorama. linear: greys as fractions of white."""
        import imagecodecs
        import struct
        h, w = linear.shape
        stored = np.zeros((h, w, 3), np.uint16)
        opcodes = struct.pack(">I", 3)
        for c, (black, curve) in enumerate(zip(self.BLACK, self.CURVES)):
            x = np.linspace(0, 1, 65536)
            stored[..., c] = np.interp(linear * NEUTRAL[c], np.polynomial.polynomial.polyval(x, curve), x) * (65535 - black) + black
            body = struct.pack(">9I3d", 0, 0, h, w, c, 1, 1, 1, 2, *curve)
            opcodes += struct.pack(">4I", opcode, 0x01030000, 0, len(body)) + body
        xmp = f'<x crs:HasCrop="{bool(crop)}" crs:CropAngle="{angle}" ' + " ".join(
            f'crs:Crop{side}="{v}"' for side, v in zip(("Left", "Top", "Right", "Bottom"), crop or ())) + "/>"
        flat = lambda values, unit: [n for v in values for n in (round(v * unit), unit)]
        top = [(50706, 1, 4, (1, 7, 0, 0), True), (50722, 10, 9, flat(ld.CAMERA_PROFILES["SONY ILCE-7RM3"]["cm2"], 10000), True),
               (50728, 5, 3, flat(NEUTRAL, 10000), True), (50730, 10, 1, (0, 1), True), (700, 1, len(xmp), xmp.encode(), True)]
        if white_xy:        # as in a panorama of JPEGs: one matrix, and the light as x and y
            cm = np.reshape(ld.CAMERA_PROFILES["SONY ILCE-7RM3"]["cm2"], (3, 3))
            xyz = np.linalg.solve(cm, NEUTRAL)
            light = xyz[:2] / xyz.sum()
            scale = (cm @ (xyz / xyz[1]) / NEUTRAL)[0]          # the same colour, another brightness
            self.assertAlmostEqual(scale, 1 / xyz[1])
            top[1:3] = [(50721, *top[1][1:]), (50729, 5, 2, flat(light, 1000000), True)]
        raw = [(50714, 5, 3, flat(self.BLACK, 256), True), (50717, 4, 3, (65535,) * 3, True), (51009, 7, len(opcodes), opcodes, True)]
        tile = 128
        padded = np.pad(stored, ((0, -h % tile), (0, -w % tile), (0, 0)))
        tiles = [imagecodecs.jpegxl_encode(padded[y:y + tile, x:x + tile].copy(), lossless=True)
                 for y in range(0, h, tile) for x in range(0, w, tile)]
        with tifffile.TiffWriter(self.path) as tif:
            tif.write(np.zeros((*preview, 3), np.uint8), photometric="rgb", subfiletype=1, subifds=2, extratags=top,
                      software=software, metadata=None)
            tif.write(iter(tiles), shape=stored.shape, dtype=np.uint16, photometric="rgb", planarconfig="contig",
                      tile=(tile, tile), compression=ld.JXL_DNG, subfiletype=0, metadata=None, software=False, extratags=raw)
            data = imagecodecs.jpegxl_encode(np.full((200, 400, 3), 90, np.uint8), lossless=True)
            tif.write(iter([data]), shape=(200, 400, 3), dtype=np.uint8, photometric="rgb", compression=ld.JXL_DNG,
                      rowsperstrip=200, subfiletype=1, metadata=None, software=False)
        with tifffile.TiffFile(self.path, mode="r+b") as tif:
            tif.pages[0].pages[0].tags["PhotometricInterpretation"].overwrite(ld.LINEAR_RAW)

    def test_lightroom_panorama_goes_through_its_curves(self):
        ramp = np.tile(np.linspace(.05, .6, 520), (300, 1))
        self.lightroom(ramp)
        got = ld.read_headroom(self.path) / 65535
        self.assertEqual(got.shape, (300, 520, 3))
        np.testing.assert_allclose(got, np.repeat(ramp[..., None], 3, 2), atol=.002)      # greys, and as bright

    def test_a_white_point_given_as_xy_keeps_greys_grey(self):
        self.lightroom(np.full((128, 128), .2), white_xy=True)
        got = ld.read_headroom(self.path)[64, 64] / 65535
        self.assertLess(np.ptp(got), .002)

    def test_lightroom_crop_is_applied_when_its_preview_shows_it(self):
        ramp = np.tile(np.linspace(.05, .6, 640), (512, 1))
        crop = (.1, .25, .9, .75)                                                         # x 64-576, y 128-384
        self.lightroom(ramp, crop, preview=(64, 128))
        got = ld.read_headroom(self.path) / 65535
        self.assertEqual(got.shape, (256, 512, 3))
        np.testing.assert_allclose(got[..., 1], ramp[128:384, 64:576], atol=.002)
        self.assertEqual(ld.read_headroom(self.path, max_pixels=50000).shape, (128, 256, 3))
        for other in ({"preview": (102, 128)}, {"angle": 1.5}, {"software": "Culling Bay panorama v5"}):
            self.lightroom(ramp, crop, **{"preview": (64, 128), **other})
            self.assertEqual(ld.read_headroom(self.path).shape, (512, 640, 3), other)

    def test_unknown_lightroom_corrections_are_refused(self):
        self.lightroom(np.full((128, 128), .2), opcode=9)
        with self.assertRaises(ValueError):
            ld.read_cost(self.path)

    def test_the_larger_lightroom_preview_is_found(self):
        self.lightroom(np.full((128, 128), .2))
        self.assertEqual(ld.larger_preview(self.path).shape, (200, 400, 3))
        self.write(np.full((64, 64), .1), np.uint16)
        self.assertIsNone(ld.larger_preview(self.path))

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
