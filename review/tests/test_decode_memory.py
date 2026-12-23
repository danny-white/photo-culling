"""The review server's memory budget for full-size pictures (DAN-484)."""
import contextlib
import functools
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from review import decode_memory  # noqa: E402


class Budget(unittest.TestCase):
    def setUp(self):
        self.memory = decode_memory.DecodeMemory(100)
        self.dropped = []

    def keep(self, key, size):
        self.memory.keep(key, size, lambda: self.dropped.append(key))

    def test_a_decode_drops_the_least_recently_used_pictures_it_needs_room_for(self):
        for key in "abc":
            self.keep(key, 30)
        self.memory.touch("a")
        with self.memory.reserve(50):
            self.assertCountEqual(self.dropped, ["b", "c"])
            self.assertEqual(self.memory.usage(), dict(kept=30, pictures=1, reserved=50))
        self.assertEqual(self.memory.usage(), dict(kept=30, pictures=1, reserved=0))

    def test_nothing_is_dropped_while_there_is_room(self):
        self.keep("a", 30)
        with self.memory.reserve(70):
            self.assertEqual(self.dropped, [])

    def test_keeping_a_picture_again_does_not_count_it_twice(self):
        self.keep("a", 30)
        self.keep("a", 40)
        self.memory.forget("missing")
        self.assertEqual(self.memory.usage()["kept"], 40)
        self.memory.forget("a")
        self.assertEqual(self.memory.usage(), dict(kept=0, pictures=0, reserved=0))

    def test_a_dropped_picture_is_gone_before_the_decode_it_made_room_for(self):
        for make_room in (self.memory.reserve, self.memory.claim):
            pictures = {"a": np.zeros(60, np.uint8), "b": np.zeros(40, np.uint8)}
            alive = [weakref.ref(p) for p in pictures.values()]
            for key in pictures:
                self.memory.keep(key, pictures[key].nbytes,
                                 functools.partial(lambda key, picture: pictures.pop(key), key, pictures[key]))
            with self.subTest(make_room.__name__), make_room(90):
                self.assertEqual([ref() for ref in alive], [None, None])

    def test_a_claim_never_waits_and_new_decodes_wait_for_it(self):
        entered = threading.Event()

        def decode():
            with self.memory.reserve(50):
                entered.set()

        with self.memory.reserve(80), self.memory.claim(70):
            thread = threading.Thread(target=decode)
            thread.start()
            self.assertFalse(entered.wait(0.1))
        self.assertTrue(entered.wait(5))
        thread.join(5)
        self.assertEqual(self.memory.usage()["reserved"], 0)

    def test_decodes_together_never_pass_the_budget(self):
        held, most, lock = [0], [0], threading.Lock()

        def decode(size):
            with self.memory.reserve(size, background=size % 2 == 0):
                with lock:
                    held[0] += size
                    most[0] = max(most[0], held[0])
                time.sleep(0.002)
                with lock:
                    held[0] -= size

        with ThreadPoolExecutor(12) as pool:
            list(pool.map(decode, [31, 44, 60, 25, 90, 13, 52] * 12))
        self.assertLessEqual(most[0], 100)
        self.assertGreater(most[0], 60, "decodes that fit together should overlap")
        self.assertEqual(self.memory.usage()["reserved"], 0)

    def test_one_bigger_than_the_budget_runs_alone(self):
        self.keep("a", 30)
        with self.memory.reserve(5000):
            self.assertEqual((self.dropped, self.memory.usage()["reserved"]), (["a"], 100))

    def test_a_failed_decode_gives_its_memory_back(self):
        with contextlib.suppress(ValueError), self.memory.reserve(80):
            raise ValueError("damaged file")
        self.assertEqual(self.memory.usage()["reserved"], 0)

    def test_a_request_someone_waits_for_goes_before_decode_ahead(self):
        order, first = [], threading.Event()

        def run(name, background):
            with self.memory.reserve(80, background):
                order.append(name)

        with self.memory.reserve(80):
            ahead = threading.Thread(target=run, args=("ahead", True))
            ahead.start()
            time.sleep(0.05)
            asked = threading.Thread(target=run, args=("asked", False))
            asked.start()
            time.sleep(0.05)
            first.set()
        for thread in (ahead, asked):
            thread.join(5)
        self.assertEqual(order, ["asked", "ahead"])


class FakeRaw:
    """An open RAW of 600 x 400 that notes when it is closed."""
    sizes = SimpleNamespace(raw_width=600, raw_height=400)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        pass


class ServerDecodes(unittest.TestCase):
    """The routes share one budget, with LibRaw replaced by a slow fake that counts its overlap."""

    def setUp(self):
        from flask import Flask
        import mobile
        import photo_cull as pc
        import rawpy
        self.mobile = mobile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "trial.db"
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("CREATE TABLE images(path TEXT PRIMARY KEY, filename TEXT, status TEXT, capture_ts REAL, "
                        "gps_lat REAL, gps_lon REAL)")
            for i in range(12):
                name = f"DSC{i:05d}-HDR.dng"
                con.execute("INSERT INTO images VALUES(?,?,'ok',NULL,NULL,NULL)", (f"/library/2026/2026-09-29/{name}", name))
        for name in ("static", "inbox", "cache"):
            (self.dir / name).mkdir()

        def connect():
            con = sqlite3.connect(self.db)
            con.row_factory = sqlite3.Row
            return con

        self.decodes, self.running, self.most, lock = [], 0, 0, threading.Lock()

        def develop(raw, ev=0.0):
            with lock:
                self.running += 1
                self.most = max(self.most, self.running)
                self.decodes.append(ev)
            time.sleep(0.03)
            with lock:
                self.running -= 1
            return np.full((400, 600, 3), 90, np.uint8)

        # room for two of these decodes (600 x 400 x 20 bytes = 4.8 MB each)
        for patcher in (patch.object(decode_memory, "BUDGET", 10_000_000),
                        patch.object(mobile.raw_render, "develop", develop),
                        patch.object(mobile.raw_render, "has_preview", lambda path: False),
                        patch.object(rawpy, "imread", lambda *a: FakeRaw())):
            patcher.start()
            self.addCleanup(patcher.stop)
        app = Flask(__name__)
        self.bp = mobile.make_blueprint(
            db_ro=connect, anno=lambda: sqlite3.connect(self.dir / "annotations.db"), pc=pc,
            cache_dir=self.dir / "cache", static_dir=self.dir / "static", state_dir=self.dir / "state",
            inbox=self.dir / "inbox", check_mount=False, ingest_log=self.dir / "ingest.log",
            ollama_url="http://127.0.0.1:9")
        app.register_blueprint(self.bp)
        self.app = app

    def get_all(self, urls):
        def get(url):
            with self.app.test_client().get(url) as response:
                return response.status_code
        with ThreadPoolExecutor(len(urls)) as pool:
            return list(pool.map(get, urls))

    def test_a_grid_of_new_merges_takes_turns(self):
        # Each needs a whole decode. All at once, they used to pass the container's 4 GB.
        codes = self.get_all([f"/m/api/img/{i}?s=thumb" for i in range(1, 13)])
        self.assertEqual(codes, [200] * 12)
        self.assertEqual(len(self.decodes), 12)
        self.assertLessEqual(self.most, 2)

    def test_a_merges_picture_and_its_zoom_share_one_decode(self):
        codes = self.get_all(["/m/api/img/1?s=view", "/m/api/img/1?s=thumb", "/m/api/crop/1?x=.5&y=.5",
                              "/m/api/crop/1?x=.1&y=.1"])
        self.assertEqual((codes, len(self.decodes)), ([200] * 4, 1))

    def test_a_jpeg_xl_merge_opens_without_libraw(self):
        try:
            import linear_dng
            import tifffile  # noqa: F401
        except ImportError:
            self.skipTest("requires merge dependencies")
        path = self.dir / "DSC00099-Pano.dng"
        grey = np.full((400, 600, 1), .1) * [.4, 1, .65] * 64511 + 1024
        with patch("linear_dng.subprocess.run"):        # exiftool copies the shot data from a RAW
            linear_dng.write_dng(path, grey.astype(np.uint16), neutral=np.array([.4, 1, .65]), exposure=1.0,
                                 profile=linear_dng.camera_profile("SONY", "ILCE-7RM3"), source=path, software="test")
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO images VALUES(?,?,'ok',NULL,NULL,NULL)", (str(path), path.name))
        self.assertEqual(self.get_all(["/m/api/crop/13?x=.5&y=.5", "/m/api/crop/13?x=.5&y=.5&ev=1.5",
                                       "/m/api/img/13?s=thumb"]), [200] * 3)
        self.assertEqual(self.decodes, [])

    def test_different_exposures_and_decode_ahead_stay_within_the_budget(self):
        urls = [f"/m/api/crop/{i}?x=.5&y=.5&ev={ev}" for i in range(1, 5) for ev in (0, 1.5, 2.5)]
        self.assertEqual(self.get_all([*urls, "/m/api/warm?ids=6,7,8,9"]), [200] * 12 + [204])
        self.assertLessEqual(self.most, 2)


class Shrink(unittest.TestCase):
    def test_it_makes_the_picture_thumbnail_would(self):
        import mobile
        from PIL import Image
        rng = np.random.default_rng(1)
        for h, w in ((1064, 1593), (2779, 933), (400, 300), (1000, 3201)):
            frame = np.asarray(Image.fromarray(rng.integers(0, 255, (h // 9, w // 9, 3), np.uint8))
                               .resize((w, h), Image.BICUBIC))
            for edge in (1616, 700, 320, 100):
                with self.subTest(size=(w, h), edge=edge):
                    want = Image.fromarray(frame)
                    want.thumbnail((edge, edge), Image.LANCZOS)
                    got = mobile.shrink(frame, edge)
                    self.assertEqual(got.size, want.size)
                    difference = np.abs(np.asarray(got, np.int16) - np.asarray(want, np.int16))
                    self.assertLessEqual(difference.max(), 1)


class ExposureTable(unittest.TestCase):
    def test_it_matches_the_calculation_it_replaced(self):
        values = np.arange(256, dtype=np.uint8)
        for ev in (-2.0, -0.7, 0.3, 1.5, 3.0):
            lin = np.power(np.clip(values.astype(np.float32) / 255.0, 0.0, 1.0), 2.2) * float(2.0 ** ev)
            before = np.clip(np.power(np.clip(lin, 0.0, 1.0), 1.0 / 2.2) * 255.0, 0.0, 255.0).astype(np.uint8)
            import mobile
            np.testing.assert_array_equal(mobile.ev_table(ev), before)


if __name__ == "__main__":
    unittest.main()
