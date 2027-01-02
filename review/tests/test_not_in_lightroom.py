"""DAN-571: the days list counts the photos Lightroom doesn't have, and the app can ask for them to be added.
    ./venv/bin/python -m unittest discover -s review/tests -t . -k not_in_lightroom
"""
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from review.tests.people_world import LIB, World

import lightroom_sync
import mobile

DAY = "2026/2026-10-01"
OTHER = "2026/2026-09-01"
T0 = 1_700_000_000
H = {"X-Culling-Bay": "1"}


class PhotoGroups(unittest.TestCase):
    def groups(self, *rows):
        days = lightroom_sync.photo_groups([(f"{LIB}/{p}", ts, size, ph) for p, ts, size, ph in rows], LIB)
        return {d: sorted(sorted(p[len(LIB) + 1:] for p in g) for g in groups) for d, groups in days.items()}

    def test_a_raw_and_its_jpeg_are_one_photo_whatever_their_times(self):
        self.assertEqual(self.groups((f"{DAY}/A.NEF", T0, 1, "x"), (f"{DAY}/A.jpg", T0 + 9, 2, "y")),
                         {DAY: [[f"{DAY}/A.NEF", f"{DAY}/A.jpg"]]})

    def test_a_renamed_half_matches_only_at_the_same_moment(self):
        rows = [(f"{DAY}/A-2.NEF", T0 + .4, 1, "x"), (f"{DAY}/A.jpg", T0, 2, "y")]
        self.assertEqual(self.groups(*rows), {DAY: [[f"{DAY}/A-2.NEF", f"{DAY}/A.jpg"]]})
        rows[1] = (f"{DAY}/A.jpg", T0 + 60, 2, "y")
        self.assertEqual(len(self.groups(*rows)[DAY]), 2)
        rows = [(f"{DAY}/A-2.NEF", None, 1, "x"), (f"{DAY}/A.jpg", None, 2, "y")]
        self.assertEqual(len(self.groups(*rows)[DAY]), 2)

    def test_burst_neighbours_stay_apart(self):
        self.assertEqual(len(self.groups((f"{DAY}/D1.ARW", T0, 5, "x"), (f"{DAY}/D2.ARW", T0, 5, "x"))[DAY]), 2)

    def test_an_exact_copy_in_another_folder_counts(self):
        got = self.groups((f"{DAY}/A.png", T0, 5, "x"), ("2022/PNGs/A.png", T0, 5, "x"), ("2022/PNGs/B.png", T0, 6, "z"))
        self.assertEqual(got[DAY], [["2022/PNGs/A.png", f"{DAY}/A.png"]])
        got = self.groups((f"{DAY}/A.png", T0, 5, "x"), ("2022/PNGs/A.png", T0, 6, "x"))
        self.assertEqual(got[DAY], [[f"{DAY}/A.png"]])

    def test_only_one_copy_is_added(self):
        d = f"{LIB}/{DAY}"
        self.assertEqual(lightroom_sync.files_to_add([f"{d}/A.JPG", f"{d}/A-2.JPG"], d), [f"{d}/A.JPG"])
        self.assertEqual(lightroom_sync.files_to_add([f"{d}/A.JPG", f"{d}/A.ARW"], d), [f"{d}/A.JPG", f"{d}/A.ARW"])


class FolderListing(unittest.TestCase):
    def test_gone_needs_a_library_that_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Pictures"
            folders = lightroom_sync.Folders(str(root))
            folders.refresh([DAY])                                  # the share is not mounted
            self.assertFalse(folders.gone(DAY, "x/A.ARW"))
            (root / DAY).mkdir(parents=True)
            (root / DAY / "A.ARW").touch()
            folders.refresh([DAY])
            self.assertFalse(folders.gone(DAY, "x/A.ARW"))
            self.assertTrue(folders.gone(DAY, "x/B.ARW"))
            (root / DAY / "A.ARW").unlink()
            (root / DAY).rmdir()
            folders.refresh([DAY])                                  # the whole day was deleted
            self.assertTrue(folders.gone(DAY, "x/A.ARW"))


class NotInLightroom(unittest.TestCase):
    def setUp(self):
        self.w = World(days={})
        self.addCleanup(self.w.close)
        self.inbox = self.w.dir / "inbox"
        (self.inbox / "applied").mkdir(parents=True)
        self.library = self.w.dir / "Pictures"

    def start(self, *names, **blueprint):
        for i, name in enumerate(names):
            self.w.con.execute(
                "INSERT INTO images(path, filename, status, capture_ts, camera, processed_at) VALUES(?,?,?,?,?,?)",
                (f"{LIB}/{DAY}/{name}", name, "ok", T0 + i * 600, "cam", "2026-01-01T00:00:00+00:00"))
        self.w.con.execute("INSERT INTO images(path, filename, status, capture_ts, processed_at) VALUES(?,?,?,?,?)",
                           (f"{LIB}/{OTHER}/X.ARW", "X.ARW", "ok", T0 - 9000, "2026-01-01T00:00:00+00:00"))
        self.w.commit()
        self.c = self.w.client(**blueprint)
        self.c.get("/m/api/days")           # makes the annotations tables

    def report(self, stamp, *names, day=DAY, kind="catalog", rows=None):
        """A report from the plug-in, read the way the worker does (it must look the same twice)."""
        rows = rows or [f"{day.rsplit('/', 1)[1]}\t{n}\t0\t0\t\t" for n in names]
        (self.inbox / "applied" / f"{stamp}-{kind}.tsv").write_text("\n".join([f"#cull-{kind} v1", *rows]) + "\n")
        self.w.bp.ingest_lightroom_reports()
        self.w.bp.ingest_lightroom_reports()

    def day(self):
        return {d["day"]: d for d in self.c.get("/m/api/days").get_json()["days"]}[DAY]

    def count(self):
        return self.day()["not_in_lightroom"]

    def add(self, day=DAY):
        return self.c.post(f"/m/api/day/{day}/lightroom", json={}, headers=H)

    def asked(self):
        return (self.inbox / "lightroom-add.tsv").read_text().splitlines()

    def test_unknown_until_lightroom_has_reported(self):
        self.start("A.ARW", "B.ARW")
        self.assertIsNone(self.count())

    def test_every_missing_photo_counts_once(self):
        self.start("A.ARW", "A.JPG", "B.ARW", "C.ARW")
        self.report("20261002-100000", "X.ARW", day=OTHER)
        self.assertEqual(self.count(), 3)
        self.report("20261002-100500", "A.JPG", "B.ARW")
        self.assertEqual(self.count(), 1)
        self.report("20261002-101000", "C.ARW")
        self.assertEqual(self.count(), 0)

    def test_a_landed_decision_counts_before_the_next_report(self):
        self.start("A.ARW")
        self.report("20261002-100000", "X.ARW", day=OTHER)
        with contextlib.closing(self.w.anno()) as con, con:
            con.execute("INSERT INTO cull_decisions(path, day, flag, via, decided_at, state) "
                        "VALUES (?,?,'pick','card','2026-10-02T10:00:00','landed')", (f"{LIB}/{DAY}/A.ARW", DAY))
        self.assertEqual(self.count(), 0)

    def test_a_photo_removed_from_the_catalog_is_missing_again(self):
        names = [f"P{i}.ARW" for i in range(10)]
        self.start(*names)
        self.report("20261002-100000", *names)
        self.assertEqual(self.count(), 0)
        self.report("20261002-110000", "P0.ARW", "P1.ARW")          # a quick sync: says nothing of the others
        self.assertEqual(self.count(), 0)
        self.report("20261002-120000", *names[:9])                  # the whole catalog, without P9
        self.assertEqual(self.count(), 1)
        self.report("20261002-130000", *names)
        self.assertEqual(self.count(), 0)

    def test_a_file_deleted_from_the_nas_no_longer_counts(self):
        folder = self.library / DAY
        folder.mkdir(parents=True)
        (folder / "A.ARW").touch()
        (folder / "B.ARW").touch()
        folders = lightroom_sync.Folders(str(self.library))
        self.start("A.ARW", "B.ARW", library_folders=folders)
        self.report("20261002-100000", "X.ARW", day=OTHER)
        self.assertEqual(self.count(), 2)
        (folder / "B.ARW").unlink()
        folders.refresh([DAY])
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.add().get_json()["photos"], 1)
        self.assertEqual(self.asked(), ["#cull-add v1", "2026-10-01\tA.ARW"])

    def test_adding_asks_the_plugin_and_clears_when_they_arrive(self):
        self.start("A.ARW", "A.JPG", "B.ARW", "C.ARW")
        self.report("20261002-100000", "C.ARW")
        self.assertEqual(self.add().get_json(), {"ok": True, "photos": 2})
        self.assertEqual(self.asked(), ["#cull-add v1", "2026-10-01\tA.ARW", "2026-10-01\tA.JPG", "2026-10-01\tB.ARW"])
        self.assertEqual((self.count(), self.day()["adding_to_lightroom"]), (2, 2))
        self.report("20261002-100500", "A.ARW", "A.JPG", "B.ARW", "C.ARW")
        self.assertEqual((self.count(), self.day()["adding_to_lightroom"]), (0, 0))
        self.add(OTHER)                                             # what arrived is not asked for again
        self.assertEqual(self.asked(), ["#cull-add v1", "2026-09-01\tX.ARW"])

    def test_two_days_wait_in_one_file(self):
        self.start("A.ARW", "C.ARW")
        self.report("20261002-100000", "C.ARW")
        self.add()
        self.add(OTHER)
        self.add()
        self.assertEqual(self.asked(), ["#cull-add v1", "2026-09-01\tX.ARW", "2026-10-01\tA.ARW"])

    def test_what_lightroom_refuses_says_why_and_can_be_asked_again(self):
        self.start("A.ARW", "B.ARW", "C.ARW")
        self.report("20261002-100000", "C.ARW")
        self.add()
        self.report("20261002-100500", kind="receipt", rows=["2026-10-01\tA.ARW\tadd_failed\tUnsupported file\t"])
        day = self.day()
        self.assertEqual((day["not_in_lightroom"], day["adding_to_lightroom"], day["lightroom_error"]),
                         (2, 1, "Unsupported file"))
        self.add()
        day = self.day()
        self.assertEqual((day["adding_to_lightroom"], day["lightroom_error"]), (2, None))

    def arrive(self, *names, status="ok", day=DAY):
        for name in names:
            self.w.con.execute(
                "INSERT INTO images(path, filename, status, capture_ts) VALUES(?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET status=excluded.status",
                (f"{LIB}/{day}/{name}", name, status, T0 + 600 * (ord(name[0]) + 50)))
        self.w.commit()
        self.w.bp.add_new_photos()

    def test_new_photos_are_asked_for_by_themselves_and_only_once(self):
        self.start("A.ARW", "B.ARW")
        self.report("20261002-100000", "A.ARW")
        self.w.bp.add_new_photos()                                  # B was missing before this began
        self.assertFalse((self.inbox / "lightroom-add.tsv").exists())
        self.arrive("N.ARW", "N.JPG", "M.ARW")
        self.assertEqual(self.asked(), ["#cull-add v1", "2026-10-01\tM.ARW", "2026-10-01\tN.ARW", "2026-10-01\tN.JPG"])
        with mock.patch.object(mobile, "DAYS_TTL_S", 0):
            self.assertEqual(self.day()["adding_to_lightroom"], 2)
        (self.inbox / "lightroom-add.tsv").unlink()                 # the plug-in took them
        self.report("20261002-100500", "A.ARW", "N.ARW", "N.JPG", "M.ARW")
        self.report("20261002-110000", "A.ARW", "N.ARW", "N.JPG")   # M was taken out of Lightroom
        self.arrive("N.ARW")
        self.assertFalse((self.inbox / "lightroom-add.tsv").exists())

    def test_new_photos_wait_for_their_day_to_be_processed(self):
        self.start("A.ARW")
        self.report("20261002-100000", "A.ARW")
        self.w.bp.add_new_photos()
        self.arrive("N.ARW", status="pending")
        self.arrive("M.ARW")
        self.assertFalse((self.inbox / "lightroom-add.tsv").exists())
        self.arrive("N.ARW")
        self.assertEqual(self.asked(), ["#cull-add v1", "2026-10-01\tM.ARW", "2026-10-01\tN.ARW"])

    def test_new_photos_are_asked_for_once_the_inbox_is_back(self):
        self.start("A.ARW")
        self.report("20261002-100000", "A.ARW")
        self.w.bp.add_new_photos()
        with mock.patch.object(lightroom_sync, "write_requests", side_effect=OSError("away")):
            with self.assertRaises(Exception):
                self.arrive("N.ARW")
        self.w.bp.add_new_photos()
        self.assertEqual(self.asked(), ["#cull-add v1", "2026-10-01\tN.ARW"])

    def test_unknown_day(self):
        self.start("A.ARW")
        self.assertEqual(self.add("2026/2026-11-11").status_code, 404)

    def test_nothing_is_asked_while_the_inbox_is_away(self):
        self.start("A.ARW", check_mount=True, library_folders=lightroom_sync.Folders(str(self.library)))
        self.assertEqual(self.add().status_code, 503)
        with contextlib.closing(self.w.anno()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM lr_requests").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
