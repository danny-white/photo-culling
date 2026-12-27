"""DAN-541, DAN-542: the days list counts a day's open merges (`open_merges`), and a merge nobody has decided
beside a source picked in Lightroom is still an open stack. Made-up library (a temp trial.db and annotations.db).
    ./venv/bin/python -m unittest discover -s review/tests -t . -k new_merges
"""
import contextlib
import unittest

from review.tests.people_world import LIB, World

DAY = "2026/2026-10-01"
H = {"X-Culling-Bay": "1"}
T0 = 1_700_000_000


class NewMerges(unittest.TestCase):
    def setUp(self):
        self.w = World(days={})
        self.addCleanup(self.w.close)
        self.n = 0
        self.c = None
        self.group = {}

    # ---------------------------------------------------------------- the library
    def add(self, name, ts, drive=None, seq=None):
        cur = self.w.con.execute(
            "INSERT INTO images(path, filename, status, capture_ts, camera, drive, seq, processed_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (f"{LIB}/{DAY}/{name}", name, "ok", ts, "cam", drive, seq, "2026-01-01T00:00:00+00:00"))
        return cur.lastrowid

    def single(self):
        self.n += 1
        return self.add(f"IMG_{self.n:04d}.ARW", T0 + self.n * 600)

    def merge(self, sources=3):
        """A bracket and its HDR. Returns (merged id, [source ids])."""
        self.n += 1
        ts, stem = T0 + self.n * 600, f"IMG_{self.n:04d}"
        srcs = [self.add(f"{stem}{k}.ARW", ts + k, drive="bracket", seq=k + 1) for k in range(sources)]
        dng = self.add(f"{stem}0-HDR.dng", ts + 120)
        self.group[dng] = [dng] + srcs
        return dng, srcs

    def start(self):
        self.w.commit()
        self.c = self.w.client()
        self.c.get("/m/api/days")           # makes the annotations tables

    # ---------------------------------------------------------------- taps
    def decide(self, action, *marks):
        r = self.c.post("/m/api/decide", headers=H, json={"day": DAY, "action_id": action, "changes": [
            {"id": i, "flag": flag, "via": "card"} for i, flag in marks]})
        self.assertEqual(r.status_code, 200, r.get_json())

    def ids_of(self, merged):
        """The merged DNG and its sources, as the stack has them."""
        return self.group[merged]

    def lightroom(self, frame_id, *, pick=0, rating=0, by="you", stars_by="you"):
        path = self.w.con.execute("SELECT path FROM images WHERE rowid=?", (frame_id,)).fetchone()[0]
        with contextlib.closing(self.w.anno()) as con, con:
            con.execute("INSERT OR REPLACE INTO lr_state(path, day, pick, rating, flag_by, stars_by, seen_at) "
                        "VALUES (?,?,?,?,?,?,'2026-10-02T10:00:00')", (path, DAY, pick, rating, by, stars_by))

    def row(self):
        return {d["day"]: d for d in self.c.get("/m/api/days").get_json()["days"]}[DAY]

    # ---------------------------------------------------------------- the counts
    def test_open_merges_counts_the_open_stacks_that_are_merges_new_merges(self):
        shot = self.single()
        (m1, _), (m2, _), (m3, _) = self.merge(), self.merge(), self.merge()
        self.start()
        row = self.row()
        self.assertEqual(row["stacks"], 4)
        self.assertEqual(row["open_merges"], 3)
        self.decide("a", (shot, "pick"))
        row = self.row()
        self.assertEqual((row["open_stacks"], row["open_merges"]), (3, 3))
        self.decide("b", (m1, "pick"))
        self.decide("c", *[(i, "reject") for i in self.ids_of(m2)])
        row = self.row()
        self.assertEqual((row["open_stacks"], row["open_merges"]), (1, 1))
        self.decide("d", (m3, "pick"))
        row = self.row()
        self.assertEqual((row["open_stacks"], row["open_merges"]), (0, 0))

    def test_a_mix_of_open_stacks_and_merges_new_merges(self):
        picked, other = self.single(), self.single()
        self.merge()
        self.start()
        self.decide("a", (picked, "pick"))
        row = self.row()
        self.assertEqual((row["open_stacks"], row["open_merges"]), (2, 1))

    def test_a_day_without_merges_says_nothing_and_a_finished_day_too_new_merges(self):
        self.single()
        self.start()
        self.assertIsNone(self.row()["open_merges"])

    def test_a_finished_day_still_counts_its_open_merges_new_merges(self):
        self.merge()
        self.start()
        self.assertEqual(self.row()["open_merges"], 1)
        r = self.c.put(f"/m/api/day/{DAY}/progress", headers=H, json={"pass": 2, "cursor": 0, "finished": True})
        self.assertEqual(r.status_code, 200)
        row = self.row()
        self.assertEqual((row["finished"], row["open_stacks"], row["open_merges"]), (True, None, 1))

    def test_merges_sources_all_rejected_in_lightroom_stay_open_new_merges(self):
        (m, sources), shot = self.merge(), self.single()
        self.start()
        for s in sources:
            self.lightroom(s, pick=-1, stars_by="")
        row = self.row()
        self.assertEqual((row["open_merges"], row["lr_done"]), (1, 0))

    # ---------------------------------------------------------------- the RAW or the merge
    def test_a_merge_beside_a_source_picked_in_lightroom_is_open_raw_or_merge(self):
        (m, sources), shot = self.merge(), self.single()
        self.start()
        self.lightroom(sources[1], pick=1, stars_by="")
        self.lightroom(shot, pick=1, stars_by="")
        row = self.row()
        # the single is done in Lightroom; the merge is not
        self.assertEqual((row["lr_done"], row["open_merges"]), (1, 1))
        self.decide("x", (shot, "pick"))
        row = self.row()
        self.assertEqual((row["open_stacks"], row["open_merges"]), (1, 1))

    def test_stars_in_lightroom_count_as_a_pick_raw_or_merge(self):
        (m, sources), shot = self.merge(), self.single()
        self.start()
        self.lightroom(sources[0], rating=4, stars_by="you")
        self.decide("x", (shot, "pick"))
        self.assertEqual(self.row()["open_merges"], 1)

    def test_each_answer_settles_the_stack_raw_or_merge(self):
        for name, marks in {
            "keep raw": lambda m, s: [(m, "reject")],
            "use merge": lambda m, s: [(m, "pick")] + [(i, "none") for i in s],
            "keep both": lambda m, s: [(m, "pick")],
        }.items():
            with self.subTest(name):
                self.w.close()
                self.setUp()
                (m, sources), shot = self.merge(), self.single()
                self.start()
                self.lightroom(sources[1], pick=1, stars_by="")
                self.decide("shot", (shot, "pick"))
                self.assertEqual(self.row()["open_stacks"], 1)
                self.decide("answer", *marks(m, sources))
                row = self.row()
                self.assertEqual((row["open_stacks"], row["open_merges"]), (0, 0))

    def test_a_merge_you_decided_is_not_asked_again_raw_or_merge(self):
        (m, sources), shot = self.merge(), self.single()
        self.start()
        self.decide("a", (m, "reject"))
        self.lightroom(sources[0], pick=1, stars_by="")
        self.decide("shot", (shot, "pick"))
        self.assertEqual(self.row()["open_stacks"], 0)

    def test_a_source_picked_on_the_phone_decides_the_stack_raw_or_merge(self):
        (m, sources), shot = self.merge(), self.single()
        self.start()
        self.decide("a", (sources[0], "pick"))
        self.lightroom(sources[1], pick=1, stars_by="")
        self.decide("shot", (shot, "pick"))
        self.assertEqual(self.row()["open_stacks"], 0)


if __name__ == "__main__":
    unittest.main()
