"""Find in Lightroom (DAN-427): identity, status and freshness, on synthetic databases so no NAS or
trial.db is needed. The route test at the end uses the real trial.db when it is there."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "review"))
sys.path.insert(0, str(ROOT))
import find_in_lightroom as fil  # noqa: E402
from review.tests.helpers import anno_connection  # noqa: E402

NOW = 1_800_000_000.0
LIB = "/mnt/passport/Pictures"


def ts(local: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(local).replace(tzinfo=fil.LIBRARY_TZ).timestamp()


IMAGES = [  # rowid 1..
    ("2025/2025-01-18", "DSC03308.ARW", "2025-01-18T13:13:02"),   # 1 picked and mirrored
    ("2025/2025-01-18", "DSC03309.ARW", "2025-01-18T13:13:09"),   # 2 picked, not mirrored
    ("2025/2025-01-18", "DSC03310.ARW", "2025-01-18T13:14:00"),   # 3 unpicked
    ("2025/2025-01-18", "DSC03311.ARW", "2025-01-18T13:15:00"),   # 4 rejected
    ("2025/2025-01-18", "DSC03312.ARW", "2025-01-18T13:16:00"),   # 5 not imported
    ("2025/2025-01-18", "DSC03313.ARW", "2025-01-18T13:17:00"),   # 6 virtual copy
    ("2025/2025-01-18", "DSC03314.ARW", "2025-01-18T13:18:00"),   # 7 and 8: RAW + JPEG
    ("2025/2025-01-18", "DSC03314.JPG", "2025-01-18T13:18:00"),
    ("2025/2025-01-18", "DSC03320.ARW", "2025-01-18T13:19:00"),   # 9 renamed in Lightroom
    ("2025/2025-02-01", "DSC03308.ARW", "2025-02-01T09:00:00"),   # 10 same camera number, other day
    ("2025/2025-01-18", "DSC03315.ARW", "2025-01-18T13:20:00"),   # 11 picked, mirror never reported it
]
INDEX = (
    "#lr-index v1\n#generated\t{gen}\n#mirror\t1+ 0-\n"
    "2025-01-18\tDSC03308.ARW\t2025-01-18T13:13:02\t1\t3\t0\t\t11\n"
    "2025-01-18\tDSC03309.ARW\t2025-01-18T13:13:09\t1\t0\t0\t\t10\n"
    "2025-01-18\tDSC03313.ARW\t2025-01-18T13:17:00\t1\t4\t0\t\t11\n"
    "2025-01-18\tDSC03313.ARW\t2025-01-18T13:17:00\t1\t4\t1\tCopy 1\t10\n"
    "2025-01-18\tDSC03320-renamed.ARW\t2025-01-18T13:19:00\t1\t0\t0\t\t11\n"
)


class World:
    def __init__(self, test, *, generated=NOW - 60, index=True, report=True):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        self.inbox = tmp / "inbox"
        self.inbox.mkdir()
        self.images = sqlite3.connect(":memory:")
        self.images.row_factory = sqlite3.Row
        self.images.execute("CREATE TABLE images(path TEXT PRIMARY KEY, filename TEXT, capture_ts REAL)")
        for day, file, when in IMAGES:
            self.images.execute("INSERT INTO images VALUES (?,?,?)", (f"{LIB}/{day}/{file}", file, ts(when)))
        self.anno = anno_connection(tmp / "annotations.db")
        self.anno.execute("CREATE TABLE lr_state(path TEXT PRIMARY KEY, day TEXT, pick INTEGER, rating INTEGER,"
                          " flag_by TEXT, stars_by TEXT, seen_at TEXT, report_at TEXT)")
        if report:   # the last whole-catalog Sync saw everything except photo 5 and 10
            for day, file, _ in IMAGES:
                if file in ("DSC03312.ARW",) or day.endswith("02-01"):
                    continue
                pick = {"DSC03311.ARW": -1, "DSC03308.ARW": 1, "DSC03309.ARW": 1, "DSC03315.ARW": 1}.get(file, 0)
                self.anno.execute("INSERT INTO lr_state VALUES (?,?,?,?,?,?,?,?)",
                                  (f"{LIB}/{day}/{file}", day, pick, 0, "", "", "2026-12-10T09:00:00", "x"))
        self.anno.commit()
        test.addCleanup(self.anno.close)
        test.addCleanup(self.images.close)
        if index:
            (self.inbox / fil.INDEX_NAME).write_text(INDEX.format(gen=generated), encoding="utf-8")

    def find(self, **kw):
        return fil.find(self.images, self.anno, self.inbox, NOW, **kw)


class FindInLightroom(unittest.TestCase):
    def test_exact_match_by_photo_id_picked_and_mirrored(self):
        out = World(self).find(rowid=1)
        self.assertEqual((out["match"], out["status"]), ("exact", "in_picked"))
        self.assertEqual(out["next_steps"], ["check_sync"])
        self.assertEqual(out["cloud"], "unconfirmed")        # membership is not confirmed cloud availability
        self.assertEqual(out["query"]["text"], "DSC03308.ARW")
        self.assertEqual((out["query"]["date"], out["query"]["time"]), ("2025-01-18", "13:13:02"))
        self.assertTrue(out["query"]["syntax_verified"])
        self.assertEqual(out["freshness"]["state"], "fresh")
        self.assertTrue(out["lightroom"]["in_smart"] and out["lightroom"]["in_picked"])

    def test_the_search_text_carries_the_extension_so_the_search_is_specific(self):
        """Lightroom mobile's search is much more specific with the whole file name (DAN-427): a bare
        stem found 32 photos."""
        out = World(self).find(rowid=1)
        self.assertEqual(out["query"]["text"], out["photo"]["file"])
        self.assertTrue(out["query"]["text"].endswith(".ARW"))
        self.assertNotEqual(out["query"]["text"], out["photo"]["file"].rsplit(".", 1)[0])
        self.assertTrue(out["query"]["syntax_verified"])

    def test_a_resolved_published_jpeg_searches_for_the_library_file_with_its_extension(self):
        out = World(self).find(name="20250118-DSC03308-Edit-2.jpg", date="2025-01-18")
        self.assertEqual(out["query"]["text"], "DSC03308.ARW")

    def test_published_jpeg_resolves_by_day_and_stem(self):
        out = World(self).find(name="20250118-DSC03308.jpg", date="2025-01-18")
        self.assertEqual((out["match"], out["photo"]["id"]), ("exact", 1))

    def test_same_camera_number_on_another_day_is_not_confused(self):
        out = World(self).find(name="20250201-DSC03308.jpg", date="2025-02-01")
        self.assertEqual(out["photo"]["id"], 10)
        self.assertEqual(out["status"], "not_imported")

    def test_duplicate_filenames_are_ambiguous_and_never_guessed(self):
        out = World(self).find(name="20250118-DSC03314.jpg", date="2025-01-18")
        self.assertEqual((out["match"], out["status"], out["photo"]), ("ambiguous", "ambiguous", None))
        self.assertEqual(sorted(c["file"] for c in out["candidates"]), ["DSC03314.ARW", "DSC03314.JPG"])
        self.assertEqual(out["next_steps"], ["identify_manually"])
        self.assertIsNone(out["query"])

    def test_a_name_with_no_date_is_never_guessed(self):
        out = World(self).find(name="DSC03308.jpg")
        self.assertEqual((out["match"], out["status"]), ("unmatched", "unmatched"))

    def test_old_published_jpeg_with_edit_suffix_matches_on_base_stem(self):
        out = World(self).find(name="20250118-DSC03308-Edit-2.jpg", date="2025-01-18")
        self.assertEqual((out["match"], out["photo"]["id"]), ("base-stem", 1))
        self.assertEqual(out["status"], "in_picked")

    def test_old_published_jpeg_that_matches_nothing_is_unmatched(self):
        out = World(self).find(name="20250118-IMG_0001.jpg", date="2025-01-18")
        self.assertEqual((out["status"], out["next_steps"]), ("unmatched", ["identify_manually"]))

    def test_virtual_copy_is_reported_beside_the_master_not_instead_of_it(self):
        out = World(self).find(rowid=6)
        self.assertEqual(out["status"], "in_picked")
        self.assertEqual(out["lightroom"]["rating"], 4)
        self.assertEqual(len(out["lightroom"]["virtual_copies"]), 1)
        self.assertEqual(out["lightroom"]["virtual_copies"][0]["copy_name"], "Copy 1")
        self.assertFalse(out["lightroom"]["virtual_copies"][0]["in_picked"])

    def test_renamed_file_is_a_hint_not_a_match(self):
        w = World(self)
        w.anno.execute("DELETE FROM lr_state WHERE path LIKE '%DSC03320%'")
        w.anno.commit()
        out = w.find(rowid=9)
        self.assertNotEqual(out["status"], "in_picked")
        self.assertEqual(out["status"], "not_imported")
        self.assertEqual(out["hint"], {"file": "DSC03320-renamed.ARW", "captured": "2025-01-18T13:19:00"})
        self.assertEqual(out["next_steps"][0], "identify_manually")
        self.assertIsNone(out["lightroom"]["pick"])

    def test_picked_but_not_mirrored(self):
        out = World(self).find(rowid=2)
        self.assertEqual((out["status"], out["next_steps"]), ("picked_not_mirrored", ["reconcile"]))
        self.assertTrue(out["lightroom"]["in_smart"])
        self.assertFalse(out["lightroom"]["in_picked"])

    def test_picked_at_last_sync_but_unknown_to_the_mirror(self):
        out = World(self).find(rowid=11)
        self.assertEqual((out["status"], out["next_steps"]), ("picked_mirror_unknown", ["reconcile"]))

    def test_unpicked_and_rejected_point_at_the_cull_workflow(self):
        w = World(self)
        self.assertEqual((w.find(rowid=3)["status"], w.find(rowid=3)["next_steps"]), ("not_picked", ["use_cull"]))
        self.assertEqual((w.find(rowid=4)["status"], w.find(rowid=4)["next_steps"]), ("rejected", ["use_cull"]))

    def test_unpicked_but_still_in_picked_waits_for_the_mirror_to_remove_it(self):
        w = World(self)
        w.anno.executescript(fil.SCHEMA)
        (w.inbox / fil.INDEX_NAME).write_text(
            INDEX.format(gen=NOW - 60) + "2025-01-18\tDSC03310.ARW\t2025-01-18T13:14:00\t0\t0\t0\t\t01\n")
        self.assertEqual(w.find(rowid=3)["status"], "unpicked_pending_removal")

    def test_not_imported(self):
        out = World(self).find(rowid=5)
        self.assertEqual((out["status"], out["next_steps"]), ("not_imported", ["import"]))
        self.assertEqual(out["lightroom"]["catalog"], "absent")

    def test_stale_metadata_says_last_known_and_adds_the_mac_step(self):
        out = World(self, generated=NOW - 3 * 3600).find(rowid=1)
        self.assertEqual(out["freshness"]["state"], "stale")
        self.assertEqual(out["freshness"]["age_s"], 3 * 3600)
        self.assertEqual(out["status"], "in_picked")           # last known, not hidden
        self.assertEqual(out["next_steps"], ["check_sync", "open_mac"])

    def test_mac_offline_inbox_gone_serves_the_cached_index_with_its_age(self):
        w = World(self)
        self.assertEqual(w.find(rowid=1)["freshness"]["state"], "fresh")
        (w.inbox / fil.INDEX_NAME).unlink()                     # Passport unmounted / Mac off
        out = fil.find(w.images, w.anno, w.inbox, NOW + 2 * 3600, rowid=1)
        self.assertEqual((out["status"], out["freshness"]["state"]), ("in_picked", "stale"))
        self.assertIn("open_mac", out["next_steps"])

    def test_nothing_ever_reported_is_unknown_not_not_imported(self):
        out = World(self, index=False, report=False).find(rowid=5)
        self.assertEqual((out["status"], out["freshness"]["state"]), ("unknown", "unknown"))
        self.assertEqual(out["next_steps"], ["open_mac"])

    def test_catalog_report_alone_gives_pick_state_without_collection_claims(self):
        out = World(self, index=False).find(rowid=1)
        self.assertEqual(out["status"], "picked_mirror_unknown")
        self.assertIsNone(out["lightroom"]["in_picked"])

    def test_a_half_written_index_never_replaces_the_cache(self):
        w = World(self)
        w.find(rowid=1)
        (w.inbox / fil.INDEX_NAME).write_text("#lr-index v1\n#generated\t1\n2025-01-18\tDSC0")
        self.assertEqual(w.find(rowid=1)["status"], "in_picked")

    def test_a_new_index_replaces_the_old_one(self):
        w = World(self)
        w.find(rowid=1)
        (w.inbox / fil.INDEX_NAME).write_text(f"#lr-index v1\n#generated\t{NOW - 5}\n")
        self.assertEqual(w.find(rowid=1)["status"], "picked_mirror_unknown")

    def test_split_name(self):
        self.assertEqual(fil.split_name("20150223-DSC_0116.jpg"), ("2015-02-23", "dsc_0116", "dsc_0116"))
        self.assertEqual(fil.split_name("DSC01234-Edit-2.jpg")[2], "dsc01234")


class LightroomFindRoute(unittest.TestCase):
    TRIAL = ROOT / "trial_out" / "trial.db"

    @unittest.skipUnless(TRIAL.exists(), "needs trial_out/trial.db")
    def test_route_validates_and_answers(self):
        from flask import Flask
        import mobile
        import photo_cull as pc
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = Path(tmp.name)
        (t / "static").mkdir(); (t / "inbox").mkdir()

        def ro():
            con = sqlite3.connect(f"file:{self.TRIAL}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            return con
        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=ro, anno=lambda: anno_connection(t / "a.db"), pc=pc, cache_dir=t, static_dir=t / "static",
            state_dir=t / "state", inbox=t / "inbox", check_mount=False, ingest_log=t / "i.log",
            ollama_url="http://127.0.0.1:9"))
        client = app.test_client()
        self.assertEqual(client.get("/m/api/find-in-lightroom").status_code, 400)
        self.assertEqual(client.get("/m/api/find-in-lightroom?id=abc").status_code, 400)
        self.assertEqual(client.get("/m/api/find-in-lightroom?name=x.jpg&date=bad").status_code, 400)
        rid = ro().execute("SELECT rowid FROM images LIMIT 1").fetchone()[0]
        body = client.get(f"/m/api/find-in-lightroom?id={rid}").get_json()
        self.assertEqual(body["match"], "exact")
        self.assertEqual(body["freshness"]["state"], "unknown")
        self.assertEqual(body["cloud"], "unconfirmed")


if __name__ == "__main__":
    unittest.main()
