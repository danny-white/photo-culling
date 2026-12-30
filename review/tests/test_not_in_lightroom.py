"""DAN-571: the days list says which days have not been brought into Lightroom (`not_in_lightroom`).
    ./venv/bin/python -m unittest discover -s review/tests -t . -k not_in_lightroom
"""
import contextlib
import unittest

from review.tests.people_world import LIB, World

DAY = "2026/2026-10-01"
T0 = 1_700_000_000


class NotInLightroom(unittest.TestCase):
    def setUp(self):
        self.w = World(days={})
        self.addCleanup(self.w.close)

    def start(self, *names):
        for i, name in enumerate(names):
            self.w.con.execute(
                "INSERT INTO images(path, filename, status, capture_ts, camera, processed_at) VALUES(?,?,?,?,?,?)",
                (f"{LIB}/{DAY}/{name}", name, "ok", T0 + i * 600, "cam", "2026-01-01T00:00:00+00:00"))
        self.w.commit()
        self.c = self.w.client()
        self.c.get("/m/api/days")           # makes the annotations tables

    def lightroom(self, *names, day=DAY):
        with contextlib.closing(self.w.anno()) as con, con:
            con.executemany("INSERT INTO lr_state(path, day, pick, rating, flag_by, stars_by, seen_at) "
                            "VALUES (?,?,0,0,'','','2026-10-02T10:00:00')",
                            [(f"{LIB}/{day}/{n}", day) for n in names])

    def flag(self):
        return {d["day"]: d for d in self.c.get("/m/api/days").get_json()["days"]}[DAY]["not_in_lightroom"]

    def test_unknown_until_lightroom_has_reported(self):
        self.start("A.ARW", "B.ARW")
        self.assertIsNone(self.flag())

    def test_a_day_counts_while_more_than_half_is_missing(self):
        self.start("A.ARW", "B.ARW", "C.ARW", "D.ARW")
        self.lightroom("X.ARW", day="2026/2026-09-01")
        self.assertIs(self.flag(), True)
        self.lightroom("A.ARW")
        self.assertIs(self.flag(), True)
        self.lightroom("B.ARW")                 # half and half: only leftovers are missing
        self.assertIs(self.flag(), False)

    def test_one_file_of_a_raw_and_jpeg_pair_is_enough(self):
        self.start("A.ARW", "A.JPG", "B.ARW", "B.JPG")
        self.lightroom("A.JPG", "B.JPG")
        self.assertIs(self.flag(), False)

    def test_a_landed_decision_counts_before_the_next_report(self):
        self.start("A.ARW")
        self.lightroom("X.ARW", day="2026/2026-09-01")
        self.assertIs(self.flag(), True)
        with contextlib.closing(self.w.anno()) as con, con:
            con.execute("INSERT INTO cull_decisions(path, day, flag, via, decided_at, state) "
                        "VALUES (?,?,'pick','card','2026-10-02T10:00:00','landed')", (f"{LIB}/{DAY}/A.ARW", DAY))
        self.assertIs(self.flag(), False)


if __name__ == "__main__":
    unittest.main()
