"""DAN-554: an HDR merge and one of its RAWs, developed alike for the RAW or merge card.
    ./venv-pets/bin/python -m unittest discover -s review/tests -t . -k test_compare
"""
import contextlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from review import compare
from review.tests.people_world import LIB, World

try:
    import cv2
    import imagecodecs
except ImportError:
    imagecodecs = None

FOLDER = f"{LIB}/2026/2026-10-01"


class Scale(unittest.TestCase):
    def test_light_survives_the_scale(self):
        x = np.float32([-.003, 0, .0005, .01, .18, 1, 8, 60])
        np.testing.assert_allclose(compare.decode(compare.encode(x)), x, rtol=2e-3, atol=2e-6)

    def test_out_of_range_is_held_at_the_ends(self):
        self.assertEqual(compare.encode(np.float32([-1, 1000])).tolist(), [0, 65535])


@unittest.skipIf(imagecodecs is None, "needs imagecodecs and cv2")
class Pair(unittest.TestCase):
    """A made-up scene: dark ground, a bright patterned sky that the RAW clips, and a RAW shot at another
    exposure, a few pixels off."""
    GAIN, SHIFT = .4, (6, -4)       # the RAW's brightness to the merge's; where the merge's spots are on the RAW

    @classmethod
    def setUpClass(cls):
        rng = np.random.default_rng(5)
        h, w = 1200, 1800
        blobs = cv2.GaussianBlur(rng.normal(0, 1, (h + 80, w + 80)).astype(np.float32), (0, 0), 4)
        scene = .02 * np.exp2(blobs / blobs.std())
        scene[:400] *= 80
        scene = np.repeat(scene[..., None], 3, 2) * np.float32([1, .9, .8])
        dx, dy = cls.SHIFT
        merge = scene[40:40 + h, 40:40 + w]
        seen = scene[40 - dy:40 - dy + h, 40 - dx:40 - dx + w] / cls.GAIN
        seen = np.minimum(seen + rng.normal(0, .001, seen.shape), 1).astype(np.float32)
        cls.merge = merge
        cam = np.clip(seen * 16384 + 1024.5, 0, 65535).astype(np.uint16)
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.folder = Path(cls.temp.name) / "pair"
        with (mock.patch.object(compare, "read_merge", return_value=(compare.encode(merge), None, None)),
              mock.patch.object(compare, "read_raw", return_value=cam)):
            cls.about = compare.make("a-HDR.dng", "a.ARW", cls.folder)

    def picture(self, side, name="fit"):
        return imagecodecs.jpegxl_decode((self.folder / side / f"{name}.jxl").read_bytes())

    def test_the_raw_is_brought_to_the_merges_brightness(self):
        self.assertAlmostEqual(self.about["gain"], self.GAIN, delta=.01)
        merge, raw = (compare.decode(self.picture(s))[700:, 100:-100] for s in ("merge", "raw"))
        self.assertAlmostEqual(float(np.median(raw / merge)), 1, delta=.02)

    def test_a_crop_shows_the_same_spot_on_both_sides(self):
        for x, y in ((.5, .7), (0, 1), (.98, .6)):
            with self.subTest(x=x, y=y):
                crops = [compare.crop(self.folder, s, self.about, x, y, 500, 400) for s in ("merge", "raw")]
                self.assertEqual(crops[0][1], crops[1][1])
                a, b = (compare.luma(compare.decode(imagecodecs.jpegxl_decode(c[0]))) for c in crops)
                self.assertEqual(a.shape, (400, 500))
                left, top = crops[0][1]
                np.testing.assert_allclose(np.median(a / compare.luma(self.merge[top:top + 400, left:left + 500])), 1, atol=.01)
                a, b = a[20:-20, 20:-20], b[20:-20, 20:-20]
                self.assertGreater(np.corrcoef(np.log(a).ravel(), np.log(b).ravel())[0, 1], .98)

    def test_it_points_at_clipped_detail_and_at_the_dark(self):
        self.assertLess(self.about["highlights"][1], 400 / 1200)
        self.assertGreater(self.about["clipped_pct"], 10)

    def test_the_grain_of_dark_areas_survives(self):
        grain = lambda p: (p - cv2.GaussianBlur(p, (0, 0), 2)).std()
        noisy = np.random.default_rng(1).normal(.004, .0012, (600, 600, 3)).astype(np.float32)
        code = compare.encode(noisy)
        for distance in (compare.TILE_DISTANCE, compare.CROP_DISTANCE):
            code = imagecodecs.jpegxl_decode(compare._jxl(code, distance))
        self.assertGreater(grain(code.astype(np.float32)), .93 * grain(compare.encode(noisy).astype(np.float32)))

    def test_frames_of_another_shape_are_refused(self):
        target = Path(self.temp.name) / "other"
        with (mock.patch.object(compare, "read_merge", return_value=(compare.encode(self.merge), None, None)),
              mock.patch.object(compare, "read_raw", return_value=np.full((1200, 1200, 3), 2000, np.uint16)),
              self.assertRaises(ValueError)):
            compare.make("a-HDR.dng", "a.ARW", target)
        self.assertFalse(target.exists() or list(Path(self.temp.name).glob("other*")))


class Cache(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.made = []

        def maker(merge, raw, folder):
            self.made.append(Path(raw).name)
            work = folder.with_suffix(".tmp")
            work.mkdir(parents=True)
            (work / "about.json").write_text(json.dumps({"of": Path(raw).name}))
            work.rename(folder)
        self.pairs = compare.Pairs(self.root / "compare", lambda size: contextlib.nullcontext(), maker)
        opened = mock.MagicMock()
        opened.__enter__.return_value.sizes.raw_width = opened.__enter__.return_value.sizes.raw_height = 10
        patch = mock.patch("rawpy.imread", return_value=opened)
        patch.start()
        self.addCleanup(patch.stop)

    def photo(self, name, text="x"):
        (self.root / name).write_text(text)
        return self.root / name

    def test_a_pair_is_made_once_even_when_asked_for_twice_at_once(self):
        merge, raw = self.photo("a-HDR.dng"), self.photo("a.ARW")
        asks = [threading.Thread(target=self.pairs.get, args=(merge, raw)) for _ in range(4)]
        [t.start() for t in asks], [t.join() for t in asks]
        self.assertEqual(self.made, ["a.ARW"])

    def test_a_merge_made_again_gets_a_new_key(self):
        merge, raw = self.photo("a-HDR.dng"), self.photo("a.ARW")
        first, _ = self.pairs.get(merge, raw)
        self.photo("a-HDR.dng", "longer")
        self.assertNotEqual(self.pairs.get(merge, raw)[0], first)

    def test_only_the_latest_are_kept(self):
        merge = self.photo("a-HDR.dng")
        with mock.patch.object(compare, "KEEP", 3):
            keys = [self.pairs.get(merge, self.photo(f"{k}.ARW"))[0] for k in range(5)]
        self.assertLessEqual(len(list((self.root / "compare").iterdir())), 3)
        self.assertIsNotNone(self.pairs.named(keys[-1]))

    def test_only_a_key_opens_a_folder(self):
        for key in ("", "..", "../../etc", "a" * 24, "A" * 24):
            self.assertIsNone(self.pairs.named(key))


class Routes(unittest.TestCase):
    def setUp(self):
        self.w = World(days={})
        self.addCleanup(self.w.close)
        self.ids = {}
        for name in ("a-HDR.dng", "a.ARW", "b.JPG", "c-Pano.dng"):
            self.ids[name] = self.w.con.execute(
                "INSERT INTO images(path, filename, status, capture_ts, processed_at) VALUES(?,?,'ok',1700000000,'')",
                (f"{FOLDER}/{name}", name)).lastrowid
        self.w.commit()
        self.c = self.w.client()

    def ask(self, merge, raw, query=""):
        return self.c.get(f"/m/api/compare/{self.ids.get(merge, 999)}/{self.ids.get(raw, 999)}{query}")

    def test_only_an_hdr_and_a_raw_can_be_compared(self):
        for pair in (("a.ARW", "a.ARW"), ("a-HDR.dng", "b.JPG"), ("c-Pano.dng", "a.ARW"), ("a-HDR.dng", "c-Pano.dng"),
                     ("a-HDR.dng", "nothing"), ("nothing", "a.ARW")):
            self.assertEqual(self.ask(*pair).status_code, 404, pair)

    def test_the_description(self):
        about = {"width": 90, "height": 60, "clipped_pct": 1.5, "highlights": [.1, .2], "shadows": None, "floor": 1,
                 "slope": 2, "range": 3, "map_low": -10, "map_high": 6, "gain": 1, "move": []}
        with mock.patch.object(compare.Pairs, "get", return_value=("k" * 24, about)):
            got = self.ask("a-HDR.dng", "a.ARW").get_json()
        self.assertEqual(got["spots"], {"highlights": [.1, .2], "shadows": None, "face": None})
        self.assertEqual(got["scale"], {"floor": 1, "slope": 2, "range": 3, "map_low": -10, "map_high": 6})

    def test_the_face_is_a_persons(self):
        import photo_cull as pc
        for version, box, score in ((pc.PET_VERSION, (.1, .1, .9, .9), .95), (pc.FACE_VERSION, (.5, .5, .7, .7), .6),
                                    (pc.FACE_VERSION, (.2, .3, .3, .4), .9), (pc.FACE_VERSION, (.8, .8, .85, .85), .9)):
            self.w.con.execute("INSERT INTO faces(path, face_version, x0, y0, x1, y1, score) VALUES(?,?,?,?,?,?,?)",
                               (f"{FOLDER}/a.ARW", version, *box, score))
        self.w.commit()
        about = dict.fromkeys(("width", "height", "clipped_pct", "highlights", "shadows", "floor", "slope", "range",
                               "map_low", "map_high"))
        with mock.patch.object(compare.Pairs, "get", return_value=("k" * 24, about)):
            self.assertEqual(self.ask("a-HDR.dng", "a.ARW").get_json()["spots"]["face"], [.25, .35])

    def test_warm_answers_at_once(self):
        with mock.patch.object(compare.Pairs, "warm") as warm:
            self.assertEqual(self.ask("a-HDR.dng", "a.ARW", "?warm=1").status_code, 202)
        warm.assert_called_once()

    def test_a_pair_that_cannot_be_made_says_so(self):
        with mock.patch.object(compare.Pairs, "get", side_effect=ValueError("no")):
            self.assertEqual(self.ask("a-HDR.dng", "a.ARW").status_code, 415)

    def test_unknown_pictures(self):
        for path in ("/m/api/compare/" + "a" * 24 + "/raw/fit.jxl", "/m/api/compare/zz/raw/fit.jxl"):
            self.assertEqual(self.c.get(path).status_code, 404)


if __name__ == "__main__":
    unittest.main()
