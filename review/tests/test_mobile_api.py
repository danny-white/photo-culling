"""Integration tests for the /m routes, against the real trial.db (read-only) with a throwaway
annotations.db, cache and state dir. Skipped when trial.db is missing. Run from the repo root:
    ./venv/bin/python -m unittest discover -s review/tests -t .
"""
import errno
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "review"))
sys.path.insert(0, str(ROOT))
TRIAL_DB = ROOT / "trial_out" / "trial.db"
DAY = "2026/2026-10-01"
from review.tests.helpers import FakePC, anno_connection, require_nas  # noqa: E402
from review.tests.people_world import World  # noqa: E402


@unittest.skipUnless(TRIAL_DB.exists(), "needs trial_out/trial.db")
class MobileApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from flask import Flask
        import mobile
        import photo_cull as pc
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)

        def db_ro():
            con = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            return con

        def anno():
            return anno_connection(tmp / "annotations.db")

        (tmp / "static").mkdir()
        (tmp / "inbox").mkdir()          # Send writes cull-decisions.tsv here
        (tmp / "static" / "index.html").write_text("<!doctype html><title>Culling Bay</title>")
        app = Flask(__name__)
        cls.bp = mobile.make_blueprint(
            db_ro=db_ro, anno=anno, pc=pc, cache_dir=tmp, static_dir=tmp / "static", state_dir=tmp / "state",
            inbox=tmp / "inbox", check_mount=False, ingest_log=tmp / "ingest.log",
            ollama_url="http://127.0.0.1:9")   # nothing listens there: Ollama "not answering"
        app.register_blueprint(cls.bp)
        cls.log = tmp / "ingest.log"
        cls.inbox = tmp / "inbox"
        cls.anno_path = tmp / "annotations.db"
        cls.db_ro = staticmethod(db_ro)
        # The 32 source frames can have Lightroom and/or staged HDR companions.
        with closing(db_ro()) as con:
            cls.hdr_count = con.execute(
                "SELECT count(*) FROM images WHERE filename LIKE '%-HDR.dng' AND path LIKE ? AND status='ok'",
                (f"%/{DAY}/%",)).fetchone()[0]
            cls.has_lr_hdr = bool(con.execute(
                "SELECT 1 FROM images WHERE filename='DSC05040-HDR.dng' AND path LIKE ? AND status='ok'",
                (f"%/{DAY}/%",)).fetchone())
        cls.anno = staticmethod(anno)
        cls.client = app.test_client()
        cls.state_dir = tmp / "state"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_app_shell(self):
        r = self.client.get("/m/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Culling Bay", r.data)
        r.close()

    def test_days_newest_first(self):
        days = self.client.get("/m/api/days").get_json()["days"]
        self.assertGreater(len(days), 300)
        dated = [d["date"] for d in days if d["date"]]
        self.assertEqual(dated, sorted(dated, reverse=True))
        d = next(d for d in days if d["day"] == DAY)
        self.assertEqual(d["frames"], 32 + self.hdr_count)
        self.assertEqual(d["stacks"], 16)
        self.assertEqual(d["decided"], 0)
        self.assertEqual(len(d["thumbs"]), 3)
        self.assertIn("place", d)          # filled once photo_cull.py geotag has run
        self.assertIn("lr_done", d)
        self.assertIn("summary", d)        # filled once photo_cull.py daysum has run

    def test_panorama_rebuild_requires_guard_and_matching_revision(self):
        from review import panorama
        path = self.inbox / "merges" / "test-Pano.dng"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"old")
        row = dict(staged_path=str(path), output_file=path.name, created_at="r1", source_ids="[1,2,3,4]")
        url = "/m/api/pano/123"
        body = dict(included=[4, 3, 1], full=True, revision="r1")
        headers = {"X-Culling-Bay": "1"}
        with patch.object(panorama, "lookup", return_value=row):
            self.assertEqual(self.client.post(url, json=body).status_code, 403)
            self.assertEqual(self.client.post(url, headers=headers, json=dict(body, revision="old")).status_code, 409)
            self.assertEqual(self.client.post(url, headers=headers, json=body).status_code, 202)
            self.assertEqual(self.client.post(url, headers=headers, json=body).status_code, 409)
            self.assertEqual(self.client.get(url).get_json(), {"state": "queued"})
            queued = panorama.read_job(self.state_dir / "pano-jobs/123.json")
            self.assertEqual(queued["included"], [1, 3, 4])
            self.assertEqual(path.read_bytes(), b"old")

    def test_day_stacks(self):
        body = self.client.get(f"/m/api/day/{DAY}").get_json()
        st = body["stacks"]
        self.assertEqual(sum(len(s["frames"]) for s in st), 32 + self.hdr_count)
        by_file = {f["file"]: s for s in st for f in s["frames"]}
        bracket = by_file["DSC05040.ARW"]
        self.assertEqual(bracket["kind"], "bracket")
        lead = next(f for f in bracket["frames"] if f["id"] == bracket["lead"])
        if self.has_lr_hdr:
            self.assertEqual(lead["file"], "DSC05040-HDR.dng")
            value = bracket["merged"]["hdr_value"]
            self.assertNotIn("inspection", value)
            lead = next(f for f in bracket["frames"] if f["id"] == value["base_id"])
        self.assertEqual(lead["file"], "DSC05040.ARW")
        # DSC05036 was its own press: the camera's sequence numbers split it from the burst after it,
        # which the 2-second gap rule had joined
        self.assertEqual(by_file["DSC05036.ARW"]["kind"], "single")
        burst = by_file["DSC05037.ARW"]
        self.assertEqual(burst["kind"], "burst")
        self.assertEqual(len(burst["frames"]), 3)
        lead = next(f for f in burst["frames"] if f["id"] == burst["lead"])
        self.assertEqual(lead["file"], "DSC05039.ARW")          # sharpness 445, the burst's highest
        five = by_file["DSC05051.ARW"]                          # numbered 1, 2, 3, 2, 5 by the camera
        self.assertEqual((five["kind"], sum(not f.get("is_merged") for f in five["frames"])), ("bracket", 5))
        self.assertEqual(len(st), 16)
        self.assertTrue(all(f["af"] and 0 <= f["af"][0] <= 1 for s in st for f in s["frames"] if not f.get("is_merged")))
        self.assertIsNone(body["progress"])
        self.assertEqual(body["budget"], {"stacks": 5, "per_hour": 10, "hours": 0.19,   # an 11-minute shoot
                                          "basis": "the minimum of 5, for 11 min of shooting"})
        self.assertTrue(all(f["decision"] is None for s in st for f in s["frames"]))
        self.assertNotIn("path", st[0]["frames"][0])            # library paths stay on the server

    def test_a_small_day_asks_for_a_third_of_its_stacks(self):
        small = [d for d in self.client.get("/m/api/days").get_json()["days"] if 0 < d["stacks"] < 5]
        if not small:
            self.skipTest("no day with fewer than five stacks in this library")
        for d in small[:6]:
            with self.subTest(d["day"]):
                body = self.client.get(f"/m/api/day/{d['day']}").get_json()
                self.assertEqual(len(body["stacks"]), d["stacks"])
                self.assertEqual(body["budget"]["stacks"], -(-d["stacks"] // 3))   # not every stack
                self.assertTrue(body["budget"]["basis"])

    def test_ping_answers_with_no_body(self):
        r = self.client.get("/m/api/ping")
        self.assertEqual((r.status_code, r.data), (204, b""))

    H = {"X-Culling-Bay": "1"}

    def need_nas(self, *rowids):
        """Skip the running test unless the NAS holds these photos (a real RAW decode or file read)."""
        con = self.db_ro()
        try:
            paths = [con.execute("SELECT path FROM images WHERE rowid=?", (i,)).fetchone()[0] for i in rowids]
        finally:
            con.close()
        require_nas(self, *paths)

    def frames(self):
        body = self.client.get(f"/m/api/day/{DAY}").get_json()
        return {f["file"]: f for s in body["stacks"] for f in s["frames"]}, body

    @property
    def practice_file(self):
        return self.state_dir / "practice.json"

    def practice_challenge(self, cid="test-light", path=None):
        if path is None:
            con = self.db_ro()
            try:
                path = con.execute("SELECT path FROM images WHERE filename='DSC05040.ARW' AND path LIKE ?",
                                   (f"%/{DAY}/%",)).fetchone()[0]
            finally:
                con.close()
        return {"id": cid, "path": path, "title": "Test lantern", "mode": "phone", "minutes": 10,
                "tools": ["Color › Mix", "Crop"], "aim": "Keep the light warm.", "why": "One clear light source.",
                "hints": ["Start with the light."], "level": "easy", "picked_by": "Claude", "added": "2026-11-21"}

    def write_practice(self, challenges):
        self.practice_file.write_text(json.dumps({"challenges": challenges}), encoding="utf-8")

    def clear_practice(self):
        self.practice_file.unlink(missing_ok=True)

    def test_writes_need_the_header(self):
        r = self.client.post("/m/api/decide", json={"action_id": "x", "day": DAY, "changes": []})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/m/api/decide", data="{}", headers=self.H)   # not JSON
        self.assertEqual(r.status_code, 403)

    def test_decide_replay_and_undo(self):
        fr, _ = self.frames()
        a, b = fr["DSC05049.ARW"]["id"], fr["DSC05050.ARW"]["id"]
        note = "Burst reject \u00b7 kept DSC05050"
        body = {"action_id": "t-keep", "day": DAY, "label": "Kept DSC05050",
                "changes": [{"id": b, "flag": "pick", "via": "card"},
                            {"id": a, "flag": "reject", "note": note, "via": "card"}]}
        self.assertTrue(self.client.post("/m/api/decide", json=body, headers=self.H).get_json()["ok"])
        self.assertTrue(self.client.post("/m/api/decide", json=body, headers=self.H).get_json()["replay"])
        fr, _ = self.frames()
        self.assertEqual(fr["DSC05049.ARW"]["decision"]["flag"], "reject")
        self.assertEqual(fr["DSC05049.ARW"]["decision"]["note"], note)
        self.assertEqual(fr["DSC05050.ARW"]["decision"]["state"], "draft")
        # a second action over the first, then undo it: back to the first action's rows exactly
        body2 = {"action_id": "t-rescue", "day": DAY, "label": "Rescued",
                 "changes": [{"id": a, "flag": "pick", "via": "rescue"}]}
        self.client.post("/m/api/decide", json=body2, headers=self.H)
        self.assertEqual(self.frames()[0]["DSC05049.ARW"]["decision"]["flag"], "pick")
        self.client.post("/m/api/undo", json={"action_id": "t-rescue"}, headers=self.H)
        self.assertEqual(self.frames()[0]["DSC05049.ARW"]["decision"]["note"], note)
        self.client.post("/m/api/undo", json={"action_id": "t-keep"}, headers=self.H)
        fr, _ = self.frames()
        self.assertIsNone(fr["DSC05049.ARW"]["decision"])
        self.assertIsNone(fr["DSC05050.ARW"]["decision"])

    def test_decide_rejects_bad_input(self):
        fr, _ = self.frames()
        x = fr["DSC05061.ARW"]["id"]
        bad = [{"id": x, "flag": "maybe", "via": "card"}, {"id": x, "flag": "pick", "via": "nope"},
               {"id": 10 ** 9, "flag": "pick", "via": "card"}]
        for c in bad:
            r = self.client.post("/m/api/decide", json={"action_id": "bad", "day": DAY, "changes": [c]}, headers=self.H)
            self.assertEqual(r.status_code, 400, c)
        r = self.client.post("/m/api/decide", json={"action_id": "bad2", "day": "2026/other", "changes": [
            {"id": x, "flag": "pick", "via": "card"}]}, headers=self.H)
        self.assertEqual(r.status_code, 400)

    def test_progress_rejects_invalid_integer_inputs(self):
        url = f"/m/api/day/{DAY}/progress"
        bodies = [{"pass": 1, "cursor": cursor} for cursor in (float("nan"), 1.5, "7", True, 2 ** 70, -2 ** 63 - 1)]
        bodies.append({"pass": 1, "cursor": 0, "lead": 2 ** 70})
        for body in bodies:
            with self.subTest(body=body):
                r = self.client.put(url, json=body, headers=self.H)
                self.assertEqual(r.status_code, 400)
                self.assertIn("error", r.get_json())

    def test_progress(self):
        r = self.client.put(f"/m/api/day/{DAY}/progress", json={"pass": 2, "cursor": 5}, headers=self.H)
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(self.frames()[1]["progress"], {"pass": 2, "cursor": 5})
        self.assertEqual(self.client.put(f"/m/api/day/{DAY}/progress", json={"pass": 3, "cursor": 0},
                                         headers=self.H).status_code, 400)

    def test_details_for_the_sheet(self):
        f = self.frames()[0]["DSC05036.ARW"]
        self.assertTrue(f["caption"])
        self.assertIn("lens", f)

    def test_crop(self):
        import rawpy
        from PIL import Image
        fid = self.frames()[0]["DSC05036.ARW"]["id"]
        self.need_nas(fid)
        with patch("rawpy.imread", wraps=rawpy.imread) as imread:      # counts real decodes
            r = self.client.get(f"/m/api/crop/{fid}?x=0.5&y=0.5&w=800&h=600")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(Image.open(io.BytesIO(r.data)).size, (800, 600))
            self.assertTrue(r.headers["X-Crop-Box"].endswith("of 7968x5320"))
            r.close()
            r = self.client.get(f"/m/api/crop/{fid}?x=1&y=0&w=5000&h=400")   # clamped to the corner
            self.assertTrue(r.headers["X-Crop-Box"].startswith("5568,0,2400,400"), r.headers["X-Crop-Box"])
            r.close()
            # a count, not a stopwatch: the second crop must come from the first one's decode
            self.assertEqual(imread.call_count, 1, "the second crop should reuse the decode")
        self.assertEqual(self.client.get(f"/m/api/crop/{fid}").status_code, 400)

    def test_gps_health(self):
        g = self.client.get("/m/api/gps-health").get_json()
        self.assertIn(g["status"], ("ok", "warn", "bad", "pending"))
        self.assertLessEqual(len(g["recent"]), 5)
        self.assertEqual(g["recent"], sorted(g["recent"], key=lambda d: d["last_ts"], reverse=True))
        self.assertIn("Location Information Link", g["advice"])

    def test_unknown_day(self):
        self.assertEqual(self.client.get("/m/api/day/2026/nope").status_code, 404)

    def test_image(self):
        from PIL import Image
        body = self.client.get(f"/m/api/day/{DAY}").get_json()
        rowid = body["stacks"][0]["lead"]
        self.need_nas(rowid)
        r = self.client.get(f"/m/api/img/{rowid}?s=thumb")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "image/jpeg")
        self.assertEqual(max(Image.open(io.BytesIO(r.data)).size), 320)
        r.close()

    def test_gallery_day_one_per_stack_in_time_order(self):
        body = self.client.get(f"/m/api/gallery/day/{DAY}").get_json()
        photos = body["photos"]
        self.assertEqual(len(photos), 16)                       # one per stack
        ts = [p["ts"] for p in photos]
        self.assertEqual(ts, sorted(ts))
        self.assertTrue(all(p["raw"] and p["date"] == "2026-10-01" for p in photos))
        self.assertNotIn("path", photos[0])
        every = self.client.get(f"/m/api/gallery/day/{DAY}?bursts=0").get_json()["photos"]
        self.assertEqual(len(every), 32 + self.hdr_count)
        self.assertEqual(self.client.get("/m/api/gallery/day/1999/nope").status_code, 404)

    def test_gallery_search_by_file_name(self):
        body = self.client.get("/m/api/gallery/search?q=DSC05040").get_json()
        # camera file numbers wrap, so the same name turns up on other days too; a source's tile shows its merge
        self.assertTrue(all(p["file"].startswith("DSC05040") for p in body["photos"]), body["photos"])
        self.assertIn("2026-10-01", [p["date"] for p in body["photos"]])
        self.assertEqual(body["signals"], ["words"])
        self.assertEqual(self.client.get("/m/api/gallery/search").status_code, 400)

    def test_gallery_best_needs_a_pick_or_three_stars(self):
        lead = self.client.get(f"/m/api/gallery/day/{DAY}").get_json()["photos"][0]
        self.assertFalse(lead["picked"])
        none = self.client.get(f"/m/api/gallery/day/{DAY}?best=1").get_json()["photos"]
        self.assertNotIn(lead["id"], [p["id"] for p in none])

    def test_export_carries_the_capture_time(self):
        from PIL import Image
        lead = self.client.get(f"/m/api/gallery/day/{DAY}").get_json()["photos"][0]
        self.need_nas(lead["id"])
        r = self.client.get(f"/m/api/export/{lead['id']}?s=large&dl=1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "image/jpeg")
        self.assertTrue(r.headers["Content-Disposition"].startswith("attachment;"))
        self.assertIn(Path(lead["file"]).stem + ".jpg", r.headers["Content-Disposition"])
        im = Image.open(io.BytesIO(r.data))
        self.assertEqual(max(im.size), 3000)
        self.assertTrue(im.getexif().get_ifd(0x8769)[36867].startswith("2026:10:01 "))
        r.close()
        self.assertEqual(self.client.get("/m/api/export/999999999").status_code, 404)

    def test_export_of_a_jpeg_is_the_original_file(self):
        con = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
        try:
            rowid, path = con.execute("SELECT rowid, path FROM images WHERE status='ok' AND lower(path) LIKE '%.jpg' "
                                      "LIMIT 1").fetchone()
        finally:
            con.close()
        require_nas(self, path)
        r = self.client.get(f"/m/api/export/{rowid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, Path(path).read_bytes())
        r.close()

    def test_export_original_raw_is_a_download_of_the_file(self):
        lead = self.client.get(f"/m/api/gallery/day/{DAY}").get_json()["photos"][0]
        self.need_nas(lead["id"])
        self.assertTrue(lead["raw"])
        self.assertGreater(lead["bytes"], 1_000_000)
        r = self.client.get(f"/m/api/export/{lead['id']}?s=original")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["Content-Disposition"].startswith("attachment;"))
        self.assertIn(lead["file"], r.headers["Content-Disposition"])
        self.assertEqual(len(r.data), lead["bytes"])
        r.close()

    def test_phone_timing_reports(self):
        r = self.client.post("/m/api/perf", json={"items": [{"type": "viewer_photo", "ms": 300}]}, headers=self.H)
        self.assertEqual(r.get_json(), {"logged": 1})
        self.assertEqual(self.client.post("/m/api/perf", json={"items": "x"}, headers=self.H).status_code, 400)
        self.assertEqual(self.client.post("/m/api/perf", json={"items": []}).status_code, 403)

    # --------------------------------------------------------------- Practice
    def test_practice_list_without_file(self):
        self.clear_practice()
        body = self.client.get("/m/api/practice").get_json()
        self.assertEqual(body, {"challenges": [], "missing": 0})

    def test_practice_malformed_file_is_safe(self):
        self.practice_file.write_text('{"challenges": ["/private/path', encoding="utf-8")
        body = self.client.get("/m/api/practice").get_json()
        self.assertEqual(body["challenges"], [])
        self.assertNotIn("missing", body)
        self.assertEqual(body["error"], "practice.json is malformed")
        self.assertNotIn("/private/path", str(body))

    def test_practice_missing_path_and_order(self):
        a = self.practice_challenge("third", path=None)
        b = self.practice_challenge("missing", path="/path/not/in/the/library.ARW")
        c = self.practice_challenge("first", path=a["path"])
        self.write_practice([a, b, c])
        body = self.client.get("/m/api/practice").get_json()
        self.assertEqual(body["missing"], 1)
        self.assertEqual([x["id"] for x in body["challenges"]], ["third", "first"])
        self.assertNotIn("path", body["challenges"][0])
        self.assertEqual(body["challenges"][0]["photo"]["file"], "DSC05040.ARW")

    def desktop_pair(self, parent_path=None, companion_path=None):
        parent = self.practice_challenge("aurora", path=parent_path)
        parent.update(mode="mac", needs_desktop=True, desktop_reason="Uses Enhance › Denoise.")
        companion = self.practice_challenge("aurora-phone", path=companion_path or parent["path"])
        companion["companion_of"] = "aurora"
        return parent, companion

    def test_practice_desktop_fields_default_when_absent(self):
        self.write_practice([self.practice_challenge()])
        self.addCleanup(self.clear_practice)
        c = self.client.get("/m/api/practice").get_json()["challenges"][0]
        self.assertIs(c["needs_desktop"], False)
        self.assertIsNone(c["desktop_reason"])
        self.assertIsNone(c["companion_of"])
        self.assertEqual(c["companions"], [])

    def test_practice_desktop_pair(self):
        parent, companion = self.desktop_pair()
        self.write_practice([parent, companion, self.practice_challenge("plain", path=parent["path"])])
        self.addCleanup(self.clear_practice)
        body = self.client.get("/m/api/practice").get_json()
        got = {c["id"]: c for c in body["challenges"]}
        self.assertEqual([c["id"] for c in body["challenges"]], ["aurora", "aurora-phone", "plain"])
        self.assertIs(got["aurora"]["needs_desktop"], True)
        self.assertEqual(got["aurora"]["desktop_reason"], "Uses Enhance › Denoise.")
        self.assertIsNone(got["aurora"]["companion_of"])
        self.assertEqual(got["aurora"]["companions"], ["aurora-phone"])
        self.assertIs(got["aurora-phone"]["needs_desktop"], False)
        self.assertIsNone(got["aurora-phone"]["desktop_reason"])
        self.assertEqual(got["aurora-phone"]["companion_of"], "aurora")
        self.assertEqual(got["aurora-phone"]["companions"], [])
        self.assertEqual(got["plain"]["companions"], [])
        # each member keeps its own status and note
        url = "/m/api/practice/aurora-phone"
        self.client.post(url, json={"status": "done", "note": "Phone pass."}, headers=self.H)
        got = {c["id"]: c for c in self.client.get("/m/api/practice").get_json()["challenges"]}
        self.assertEqual((got["aurora-phone"]["status"], got["aurora-phone"]["note"]), ("done", "Phone pass."))
        self.assertEqual((got["aurora"]["status"], got["aurora"]["note"]), ("todo", ""))

    def test_practice_companion_link_nulled_when_a_photo_is_missing(self):
        gone = "/path/not/in/the/library.ARW"
        # the parent's photo is missing: the companion stands alone
        parent, companion = self.desktop_pair(parent_path=gone, companion_path=self.practice_challenge()["path"])
        self.write_practice([parent, companion])
        self.addCleanup(self.clear_practice)
        body = self.client.get("/m/api/practice").get_json()
        self.assertEqual(body["missing"], 1)
        self.assertEqual([c["id"] for c in body["challenges"]], ["aurora-phone"])
        self.assertIsNone(body["challenges"][0]["companion_of"])
        self.assertEqual(body["challenges"][0]["companions"], [])
        # the companion's photo is missing: the parent lists no companions
        parent, companion = self.desktop_pair(companion_path=gone)
        companion["title"] = "Second file, a different size"   # practice.json is re-read when its mtime or size changes
        self.write_practice([parent, companion])
        body = self.client.get("/m/api/practice").get_json()
        self.assertEqual(body["missing"], 1)
        self.assertEqual([c["id"] for c in body["challenges"]], ["aurora"])
        self.assertEqual(body["challenges"][0]["companions"], [])
        self.assertIs(body["challenges"][0]["needs_desktop"], True)

    def test_practice_desktop_file_rules(self):
        self.addCleanup(self.clear_practice)

        def case(name, mutate):
            parent, companion = self.desktop_pair()
            others = mutate(parent, companion)
            self.write_practice([parent, companion] + (others if isinstance(others, list) else []))
            body = self.client.get("/m/api/practice").get_json()
            with self.subTest(name):
                self.assertEqual(body["challenges"], [])
                self.assertEqual(body["error"], "practice.json is malformed")
                self.assertNotIn("missing", body)

        case("needs_desktop not a bool", lambda p, c: p.update(needs_desktop="yes"))
        case("needs_desktop null", lambda p, c: p.update(needs_desktop=None))
        case("desktop_reason not a string", lambda p, c: p.update(desktop_reason=5))
        case("companion_of not a string", lambda p, c: c.update(companion_of=["aurora"]))
        case("companion_of unknown id", lambda p, c: c.update(companion_of="nope"))
        case("companion_of itself", lambda p, c: c.update(companion_of="aurora-phone"))
        case("parent not needs_desktop", lambda p, c: p.update(needs_desktop=False))
        case("parent without needs_desktop", lambda p, c: p.pop("needs_desktop"))
        case("parent is itself a companion", lambda p, c: p.update(companion_of="aurora-phone"))
        case("companion needs desktop", lambda p, c: c.update(needs_desktop=True))
        case("companion of a companion",
             lambda p, c: [dict(self.practice_challenge("second", path=p["path"]), companion_of="aurora-phone")])

    def test_practice_lightroom_passes_through_and_is_optional(self):
        self.addCleanup(self.clear_practice)
        lr = {"albums": ["Sun Peaks", "3+", "Picked"], "find_in": "Sun Peaks", "captured": "2025-01-18T13:13:02",
              "edited": True, "checked": "2026-11-25"}
        synced = dict(self.practice_challenge("synced"), lightroom=lr)
        local = dict(self.practice_challenge("local"),
                     lightroom={"albums": [], "find_in": None, "captured": None, "edited": False, "checked": "2026-11-25"})
        unknown = self.practice_challenge("unknown")
        self.write_practice([synced, local, unknown])
        body = self.client.get("/m/api/practice").get_json()
        by_id = {c["id"]: c for c in body["challenges"]}
        self.assertEqual(by_id["synced"]["lightroom"], lr)
        self.assertEqual(by_id["local"]["lightroom"]["albums"], [])
        self.assertNotIn("lightroom", by_id["unknown"])          # nobody checked: the app offers the download
        self.assertNotIn("path", by_id["synced"])

    def test_practice_lightroom_file_rules(self):
        self.addCleanup(self.clear_practice)
        good = {"albums": ["Picked"], "find_in": "Picked", "captured": None, "edited": False, "checked": "2026-11-25"}

        def case(name, lr):
            self.write_practice([dict(self.practice_challenge(), lightroom=lr)])
            body = self.client.get("/m/api/practice").get_json()
            with self.subTest(name):
                self.assertEqual(body["challenges"], [])
                self.assertEqual(body["error"], "practice.json is malformed")

        case("not an object", ["Picked"])
        case("albums not a list", dict(good, albums="Picked"))
        case("album not a string", dict(good, albums=["Picked", 3]))
        case("find_in not one of the albums", dict(good, find_in="Edited"))
        case("edited missing", {k: v for k, v in good.items() if k != "edited"})
        case("edited not a bool", dict(good, edited="yes"))
        case("checked missing", {k: v for k, v in good.items() if k != "checked"})
        case("captured not a string", dict(good, captured=20250118))

    def test_practice_table_created_in_fresh_annotations_db(self):
        import mobile
        import photo_cull as pc
        from flask import Flask

        fresh_db = self.state_dir / "fresh-annotations.db"
        fresh_state = self.state_dir / "fresh-state"

        def fresh_anno():
            con = sqlite3.connect(fresh_db)
            con.row_factory = sqlite3.Row
            return con

        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=self.db_ro, anno=fresh_anno, pc=pc, cache_dir=self.state_dir / "fresh-cache",
            static_dir=self.state_dir / "static", state_dir=fresh_state,
            inbox=self.inbox, check_mount=False, ingest_log=self.state_dir / "fresh-ingest.log",
            ollama_url="http://127.0.0.1:9"))
        self.assertEqual(app.test_client().get("/m/api/practice").status_code, 200)
        with sqlite3.connect(fresh_db) as con:
            columns = {r[1] for r in con.execute("PRAGMA table_info(practice_state)")}
        self.assertEqual(columns, {"id", "status", "note", "updated_at", "downloaded_at", "done_at"})

    def test_practice_status_transitions_and_note(self):
        self.write_practice([self.practice_challenge(path="/not-in-library.ARW")])
        self.addCleanup(self.clear_practice)
        url = "/m/api/practice/test-light"

        downloaded = self.client.post(url, json={"status": "downloaded"}, headers=self.H).get_json()
        first_download = downloaded["downloaded_at"]
        self.assertEqual(downloaded["status"], "downloaded")
        self.assertIsNotNone(first_download)

        done = self.client.post(url, json={"status": "done", "note": "Warm light."}, headers=self.H).get_json()
        first_done = done["done_at"]
        self.assertEqual((done["status"], done["note"]), ("done", "Warm light."))
        self.assertIsNotNone(first_done)

        redownload = self.client.post(url, json={"status": "downloaded"}, headers=self.H).get_json()
        self.assertEqual(redownload["status"], "done")
        self.assertEqual(redownload["done_at"], first_done)
        self.assertEqual(redownload["downloaded_at"], first_download)

        noted = self.client.post(url, json={"note": "Less yellow next time."}, headers=self.H).get_json()
        self.assertEqual((noted["status"], noted["note"], noted["done_at"]),
                         ("done", "Less yellow next time.", first_done))
        skipped = self.client.post(url, json={"status": "skipped"}, headers=self.H).get_json()
        self.assertEqual(skipped["status"], "skipped")
        self.assertIsNone(skipped["done_at"])
        waiting = self.client.post(url, json={"status": "todo"}, headers=self.H).get_json()
        self.assertEqual(waiting["status"], "todo")
        self.assertIsNone(waiting["done_at"])
        self.assertEqual(waiting["downloaded_at"], first_download)

    def test_practice_write_validation_and_unknown_challenge(self):
        self.write_practice([self.practice_challenge(path="/not-in-library.ARW")])
        self.addCleanup(self.clear_practice)
        url = "/m/api/practice/test-light"
        self.assertEqual(self.client.post(url, json={}, headers=self.H).status_code, 400)
        self.assertEqual(self.client.post(url, json={"status": "finished"}, headers=self.H).status_code, 400)
        self.assertEqual(self.client.post(url, json={"status": ["done"]}, headers=self.H).status_code, 400)
        self.assertEqual(self.client.post(url, json={"note": 42}, headers=self.H).status_code, 400)
        self.assertEqual(self.client.post(url, json={"note": "x" * 2001}, headers=self.H).status_code, 400)
        self.assertEqual(self.client.post(url, json={"status": "todo", "extra": True}, headers=self.H).status_code, 400)
        self.assertEqual(self.client.post("/m/api/practice/no-such-id", json={"status": "done"},
                                          headers=self.H).status_code, 404)
        self.assertEqual(self.client.post(url, json={"status": "done"}).status_code, 403)

    # ------------------------------------------------ the contract the iPhone app relies on (review/API.md)
    def assert_shape(self, obj, shape, where):
        """shape: {field: type, a tuple of types, or (type, None) when the field can be null}"""
        for k, t in shape.items():
            self.assertIn(k, obj, f"{where}: missing {k}")
            nullable = isinstance(t, tuple) and t[-1] is None
            t = t[0] if nullable else t
            v = obj[k]
            if v is None:
                self.assertTrue(nullable, f"{where}.{k} is null but the contract says it can't be")
            else:
                types = t if isinstance(t, tuple) else (t,)
                ok = isinstance(v, types) and not (isinstance(v, bool) and bool not in types)
                self.assertTrue(ok, f"{where}.{k}: {type(v).__name__}, expected {t}")

    DAY = {"day": str, "folder": str, "date": (str, None), "frames": int, "stacks": int, "thumbs": list,
           "last_ts": (int, float), "place": (str, None), "places": list, "gps_frames": int,
           "summary": (str, None), "decided": int, "sent": int, "landed": int, "conflicts": int,
           "lr_done": int, "finished": bool, "sent_at": (str, None), "unsent": int,
           "open_stacks": (int, None)}
    PHOTO = {"id": int, "day": str, "date": (str, None), "ts": ((int, float), None), "file": str,
             "bytes": (int, None), "camera": (str, None), "lens": (str, None), "caption": (str, None),
             "place": (str, None), "stars": int, "picked": bool, "rejected": bool, "raw": bool,
             "stack": (dict, None)}

    def test_contract_days(self):
        days = self.client.get("/m/api/days").get_json()["days"]
        for d in days[:50]:
            self.assert_shape(d, self.DAY, "Day")

    def test_contract_gallery(self):
        day = self.client.get(f"/m/api/gallery/day/{DAY}").get_json()
        self.assert_shape(day, {"day": str, "date": (str, None), "summary": (str, None), "photos": list}, "GalleryDay")
        for p in day["photos"]:
            self.assert_shape(p, self.PHOTO, "Photo")
        found = self.client.get("/m/api/gallery/search?q=DSC05040").get_json()
        self.assert_shape(found, {"query": str, "total": int, "signals": list, "notes": list, "photos": list}, "Search")
        for p in found["photos"]:
            self.assert_shape(p, self.PHOTO, "Photo")
        like = self.client.get(f"/m/api/gallery/like/{day['photos'][0]['id']}").get_json()
        self.assert_shape(like, {"total": int, "signals": list, "notes": list, "photos": list}, "Like")

    def test_contract_practice(self):
        self.write_practice([self.practice_challenge()])
        self.addCleanup(self.clear_practice)
        body = self.client.get("/m/api/practice").get_json()
        self.assert_shape(body, {"challenges": list, "missing": int}, "Practice")
        challenge = body["challenges"][0]
        self.assert_shape(challenge, {"id": str, "title": str, "mode": str, "minutes": int, "tools": list,
                                     "aim": str, "why": str, "hints": list, "level": str, "picked_by": str,
                                     "added": str, "photo": dict, "status": str, "note": str,
                                     "updated_at": (str, None), "downloaded_at": (str, None), "done_at": (str, None),
                                     "needs_desktop": bool, "desktop_reason": (str, None),
                                     "companion_of": (str, None), "companions": list},
                          "PracticeChallenge")
        self.assert_shape(challenge["photo"], self.PHOTO, "PracticePhoto")
        self.assertNotIn("path", challenge)
        saved = self.client.post("/m/api/practice/test-light", json={"status": "downloaded"}, headers=self.H).get_json()
        self.assert_shape(saved, {"ok": bool, "id": str, "status": str, "note": str,
                                  "updated_at": str, "downloaded_at": str, "done_at": (str, None)},
                          "PracticeState")

    # ------------------------------------------------ the Cull half of the contract
    STACK = {"id": int, "kind": str, "lead": int, "frames": list,
             "scene": int, "closest": (int, None), "rank": (int, None),
             "score": ((int, float), None), "suggested": bool, "likely_reject": bool}
    PRECULL = {"scored": bool, "scored_stacks": int, "total_stacks": int, "flagged": int,
               "cutoff": (int, float), "model_version": str, "personal_model": (str, None)}
    FRAME = {"id": int, "file": str, "partners": list, "partner_ids": list, "sharpness": ((int, float), None),
             "af": (list, None), "badges": list, "lr": (dict, None), "decision": (dict, None),
             "lens": (str, None), "caption": (str, None), "blown_pct": ((int, float), None),
             "mean_lum": ((int, float), None), "place": (str, None)}
    LR = {"pick": int, "rating": int, "by": str, "stars_by": str}
    DECISION = {"flag": str, "stars": (int, None), "note": str, "state": str, "outcome": (str, None)}
    BUDGET = {"stacks": int, "per_hour": int, "hours": (int, float), "basis": str}
    PROGRESS = {"pass": int, "cursor": int}
    CULL_DAY = {"day": str, "folder": str, "date": (str, None), "summary": (str, None), "budget": dict,
                "precull": dict, "stacks": list, "progress": (dict, None)}
    DAY_MATCH = {"day": str, "n": int, "ids": list, "match_ids": list, "why": str}
    KINDS = {"single", "burst", "bracket", "pano"}
    BADGES = {"Blown", "Dark", "Softer"}

    def wipe(self):
        """Back to a day with no phone state, whatever a test left behind (and out of the inbox)."""
        con = sqlite3.connect(self.anno_path)
        try:
            for t in ("cull_decisions", "cull_days", "cull_receipts", "lr_state"):
                try:
                    con.execute(f"DELETE FROM {t}")
                except sqlite3.OperationalError:    # the table appears with the first API call
                    pass
            con.commit()
        finally:
            con.close()
        (self.inbox / "cull-decisions.tsv").unlink(missing_ok=True)
        for f in (self.inbox / "applied").glob("*"):
            f.unlink()

    def test_contract_cull_day(self):
        self.addCleanup(self.wipe)
        trial = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
        try:
            path = trial.execute("SELECT path FROM images WHERE filename='DSC05040.ARW' AND path LIKE ?",
                                 (f"%/{DAY}/%",)).fetchone()[0]
        finally:
            trial.close()
        self.client.get(f"/m/api/day/{DAY}")                       # creates the cull_* tables
        con = sqlite3.connect(self.anno_path)
        con.execute("INSERT INTO lr_state(path, day, pick, rating, flag_by, stars_by, seen_at) "
                    "VALUES (?,?,?,?,?,?,?)", (path, DAY, -1, 2, "you", "phone", "2026-10-02T09:00:00"))
        con.commit()
        con.close()
        body = self.client.get(f"/m/api/day/{DAY}").get_json()
        self.assert_shape(body, self.CULL_DAY, "CullDay")
        self.assertEqual((body["day"], body["folder"], body["date"]), (DAY, "2026-10-01", "2026-10-01"))
        self.assert_shape(body["budget"], self.BUDGET, "Budget")
        self.assert_shape(body["precull"], self.PRECULL, "Precull")
        if body["progress"] is not None:
            self.assert_shape(body["progress"], self.PROGRESS, "Progress")
        kinds, lrs = set(), []
        for i, s in enumerate(body["stacks"]):
            self.assert_shape(s, self.STACK, "Stack")
            self.assertEqual(s["id"], i)                           # a stack's id is its position
            self.assertIn(s["kind"], self.KINDS)
            kinds.add(s["kind"])
            self.assertIn(s["lead"], [f["id"] for f in s["frames"]])
            self.assertEqual(s["kind"] == "single", len(s["frames"]) == 1)
            for f in s["frames"]:
                self.assert_shape(f, self.FRAME, "Frame")
                self.assertTrue(set(f["badges"]) <= self.BADGES, f["badges"])
                self.assertLessEqual(len(f["badges"]), 1)
                self.assertEqual(len(f["partners"]), len(f["partner_ids"]))
                if f["af"] is not None:
                    self.assertEqual(len(f["af"]), 2)
                if f["lr"] is not None:
                    self.assert_shape(f["lr"], self.LR, "Lr")
                    lrs.append(f)
        self.assertEqual(kinds, {"single", "burst", "bracket"})
        self.assertEqual([f["file"] for f in lrs], ["DSC05040.ARW"])
        self.assertEqual(lrs[0]["lr"], {"pick": -1, "rating": 2, "by": "you", "stars_by": "phone"})

    def test_contract_cull_search(self):
        found = self.client.get("/m/api/search?q=DSC05040").get_json()
        self.assert_shape(found, {"query": str, "days": list, "photos": int, "signals": list, "notes": list}, "DaySearch")
        self.assertEqual(found["query"], "DSC05040")
        self.assertEqual(found["signals"], ["words"])
        for d in found["days"]:
            self.assert_shape(d, self.DAY_MATCH, "DayMatch")
            self.assertLessEqual(len(d["ids"]), 4)
            self.assertEqual(d["ids"], d["match_ids"][:4])
        hit = next(d for d in found["days"] if d["day"] == DAY)
        self.assertGreaterEqual(hit["n"], 1)
        self.assertIn(self.frames()[0]["DSC05040.ARW"]["id"], hit["match_ids"])
        # only dates: the days in that span, with nothing matched inside them
        dated = self.client.get("/m/api/search?q=2026-10-01").get_json()
        self.assertEqual(dated["signals"], ["dates"])
        self.assertEqual(dated["photos"], 0)
        self.assertEqual([d["day"] for d in dated["days"]], [DAY])
        self.assertEqual(dated["days"][0], {"day": DAY, "n": 0, "ids": [], "match_ids": [], "why": ""})
        self.assertEqual(self.client.get("/m/api/search?q=%20").status_code, 400)
        self.assertEqual(self.client.get("/m/api/search?q=%20").get_json(), {"error": "missing q"})

    def test_contract_cull_like(self):
        fid = self.frames()[0]["DSC05036.ARW"]["id"]
        like = self.client.get(f"/m/api/like/{fid}").get_json()
        self.assert_shape(like, {"days": list, "photos": int, "signals": list, "notes": list}, "DayLike")
        self.assertNotIn("query", like)
        for d in like["days"]:
            self.assert_shape(d, self.DAY_MATCH, "DayMatch")
            self.assertNotEqual(d["day"], DAY)                      # its own day is the one you are in
        self.assertEqual(self.client.get("/m/api/like/999999999").status_code, 404)

    def test_contract_cull_write_round_trip(self):
        self.addCleanup(self.wipe)
        self.wipe()
        fr, _ = self.frames()
        a, b = fr["DSC05061.ARW"]["id"], fr["DSC05036.ARW"]["id"]
        post = lambda path, body: self.client.post(path, json=body, headers=self.H)

        # decide: stars are kept for a pick and dropped for a reject
        act = str(uuid.uuid4())
        body = {"action_id": act, "day": DAY, "label": "Kept DSC05061 ★ 4",
                "changes": [{"id": a, "flag": "pick", "stars": 4, "via": "card"},
                            {"id": b, "flag": "reject", "stars": 5, "note": "too soft", "via": "burst"}]}
        r = post("/m/api/decide", body)
        self.assertEqual((r.status_code, r.get_json()), (200, {"ok": True}))
        fr, day = self.frames()
        self.assert_shape(fr["DSC05061.ARW"]["decision"], self.DECISION, "Decision")
        self.assertEqual(fr["DSC05061.ARW"]["decision"],
                         {"flag": "pick", "stars": 4, "note": "", "state": "draft", "outcome": None})
        self.assertEqual(fr["DSC05036.ARW"]["decision"],
                         {"flag": "reject", "stars": None, "note": "too soft", "state": "draft", "outcome": None})
        # the same action_id again is acknowledged and ignored, whatever the body says
        again = dict(body, changes=[{"id": a, "flag": "none", "via": "card"}])
        self.assertEqual(post("/m/api/decide", body).get_json(), {"ok": True, "replay": True})
        self.assertEqual(post("/m/api/decide", again).get_json(), {"ok": True, "replay": True})
        self.assertEqual(self.frames()[0]["DSC05061.ARW"]["decision"]["flag"], "pick")

        # undo puts the rows back as they were: no decision at all
        self.assertEqual(post("/m/api/undo", {"action_id": act}).get_json(), {"ok": True, "finished": False, "reopened": False, "open_stacks": None})
        fr, _ = self.frames()
        self.assertIsNone(fr["DSC05061.ARW"]["decision"])
        self.assertIsNone(fr["DSC05036.ARW"]["decision"])
        self.assertEqual(post("/m/api/undo", {"action_id": act}).get_json(),
                         {"ok": True, "replay": True, "finished": False})
        self.assertEqual(post("/m/api/decide", body).get_json(), {"ok": True, "replay": True})   # still seen
        self.assertIsNone(self.frames()[0]["DSC05061.ARW"]["decision"])
        r = post("/m/api/undo", {"action_id": "never-made"})
        self.assertEqual((r.status_code, r.get_json()), (404, {"error": "unknown action"}))

        # decide again under a new id, save progress, then send
        act2 = str(uuid.uuid4())
        post("/m/api/decide", dict(body, action_id=act2))
        r = self.client.put(f"/m/api/day/{DAY}/progress", json={"pass": 2, "cursor": 3, "finished": False}, headers=self.H)
        self.assertEqual((r.status_code, r.get_json()), (200, {"ok": True}))
        fr, day = self.frames()
        self.assertEqual(day["progress"], {"pass": 2, "cursor": 3})
        r = post(f"/m/api/day/{DAY}/send", {})
        sent = r.get_json()
        self.assertEqual((r.status_code, sent["ok"], sent["queued"]), (200, True, 2))
        self.assertGreaterEqual(sent["file_rows"], 2)               # pair partners ride along
        self.assertEqual(set(sent), {"ok", "queued", "file_rows"})
        fr, day = self.frames()
        self.assertEqual({fr["DSC05061.ARW"]["decision"]["state"], fr["DSC05036.ARW"]["decision"]["state"]}, {"queued"})
        self.assertEqual(day["progress"], {"pass": 2, "cursor": 3})  # Send keeps the position
        rows = (self.inbox / "cull-decisions.tsv").read_text().splitlines()
        self.assertEqual(rows[0], "#cull-decisions v1")
        self.assertIn("2026-10-01\tDSC05061.ARW\tpick\t4\t", "\n".join(rows))
        self.assertEqual(sum(not row.startswith("#") for row in rows), sent["file_rows"])
        # nothing new: still ok, with zeros
        self.assertEqual(post(f"/m/api/day/{DAY}/send", {}).get_json(), {"ok": True, "queued": 0, "file_rows": 0})

        # reset clears the decisions, the position, and the rows waiting in the inbox
        r = post(f"/m/api/day/{DAY}/reset", {})
        self.assertEqual((r.status_code, r.get_json()), (200, {"ok": True, "cleared": 2, "withdrawn": sent["file_rows"]}))
        fr, day = self.frames()
        self.assertTrue(all(f["decision"] is None for f in fr.values()))
        self.assertIsNone(day["progress"])
        self.assertFalse((self.inbox / "cull-decisions.tsv").exists())
        self.assertEqual(post(f"/m/api/day/{DAY}/reset", {}).get_json(), {"ok": True, "cleared": 0, "withdrawn": 0})

    def test_send_several_days_at_once(self):
        self.addCleanup(self.wipe)
        self.wipe()
        other = "2026/2026-08-09"
        con = self.anno()
        try:
            for day in (DAY, other):
                path = self.db_ro().execute(
                    "SELECT path FROM images WHERE path LIKE ? AND lower(filename) LIKE '%.arw' ORDER BY rowid LIMIT 1",
                    (f"%/{day}/%",)).fetchone()[0]
                con.execute("INSERT INTO cull_decisions(path, day, flag, stars, note, via, decided_at, state) "
                            "VALUES (?,?,?,?,?,?,?,?)", (path, day, "pick", None, "", "test", "2026-11-23T00:00:00", "draft"))
            con.commit()
        finally:
            con.close()
        listed = {d["day"]: d for d in self.client.get("/m/api/days").get_json()["days"]}
        self.assertEqual((listed[DAY]["unsent"], listed[other]["unsent"]), (1, 1))
        r = self.client.post("/m/api/send", json={"days": [DAY, other, DAY]}, headers=self.H)
        body = r.get_json()
        self.assertEqual((r.status_code, body["ok"], body["queued"]), (200, True, 2))
        self.assertEqual(body["days"], [{"day": DAY, "queued": 1}, {"day": other, "queued": 1}])
        listed = {d["day"]: d for d in self.client.get("/m/api/days").get_json()["days"]}
        self.assertEqual((listed[DAY]["unsent"], listed[other]["unsent"]), (0, 0))
        self.assertTrue(listed[DAY]["sent_at"] and listed[other]["sent_at"])
        rows = (self.inbox / "cull-decisions.tsv").read_text()
        self.assertIn("2026-10-01\t", rows)
        self.assertIn("2026-08-09\t", rows)
        # bad bodies, an unknown day, and the header
        for bad in ({}, {"days": []}, {"days": "x"}, {"days": [1]}):
            self.assertEqual(self.client.post("/m/api/send", json=bad, headers=self.H).status_code, 400)
        r = self.client.post("/m/api/send", json={"days": [DAY, "1999/1999-01-01"]}, headers=self.H)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.client.post("/m/api/send", json={"days": [DAY]}).status_code, 403)

    def test_contract_cull_send_before_any_progress_leaves_progress_null(self):
        self.addCleanup(self.wipe)
        self.wipe()
        r = self.client.post(f"/m/api/day/{DAY}/send", json={}, headers=self.H)
        self.assertEqual(r.get_json(), {"ok": True, "queued": 0, "file_rows": 0})
        self.assertIsNone(self.frames()[1]["progress"])

    def test_contract_cull_progress_follows_path_when_stacks_change(self):
        import stacks
        self.addCleanup(self.wipe)
        self.wipe()
        day = self.frames()[1]
        target = day["stacks"][1]
        put = lambda body: self.client.put(f"/m/api/day/{DAY}/progress", json=body, headers=self.H)
        body = {"pass": 2, "cursor": target["id"], "lead": target["lead"]}
        self.assertEqual(put(body).get_json(), {"ok": True})
        with closing(self.db_ro()) as con:
            path = con.execute("SELECT path FROM images WHERE rowid=?", (target["lead"],)).fetchone()[0]
        with closing(self.anno()) as con, con:
            self.assertEqual(con.execute("SELECT cursor_path FROM cull_days WHERE day=?", (DAY,)).fetchone()[0], path)

        build = stacks.build_stacks
        def earlier_stack(rows, **kw):
            extra = dict(rows[0], rowid=-1, filename="earlier.JPG", path=f"/mnt/passport/Pictures/{DAY}/earlier.JPG",
                         capture_ts=min(r["capture_ts"] for r in rows) - 3600, seq=None, drive=None)
            return build([extra] + rows, **kw)
        with patch.object(stacks, "build_stacks", side_effect=earlier_stack):
            changed = self.frames()[1]
        self.assertEqual(len(changed["stacks"]), len(day["stacks"]) + 1)
        self.assertEqual(changed["progress"], {"pass": 2, "cursor": target["id"] + 1})
        self.assertEqual(changed["stacks"][changed["progress"]["cursor"]]["lead"], target["lead"])
        self.assertEqual([s["id"] for s in changed["stacks"]], list(range(len(changed["stacks"]))))

        # The saved photo can become a pair partner, or leave the response altogether.
        def as_partner(rows, **kw):
            result = build([r for r in rows if r["rowid"] != target["lead"]], **kw)
            result[-1]["frames"][0]["partners"].append(Path(path).name)
            result[-1]["frames"][0]["partner_ids"].append(target["lead"])
            return result
        with patch.object(stacks, "build_stacks", side_effect=as_partner):
            paired = self.frames()[1]
            self.assertEqual(paired["progress"]["cursor"], len(paired["stacks"]) - 1)
        with patch.object(stacks, "build_stacks", side_effect=lambda rows, **kw: build(
                [r for r in rows if r["rowid"] != target["lead"]], **kw)):
            self.assertEqual(self.frames()[1]["progress"], {"pass": 2, "cursor": target["id"]})

        # A later save from an old client replaces the anchor with its integer cursor.
        self.assertEqual(put({"pass": 1, "cursor": 4}).status_code, 200)
        self.assertEqual(self.frames()[1]["progress"], {"pass": 1, "cursor": 4})
        with closing(self.anno()) as con, con:
            self.assertIsNone(con.execute("SELECT cursor_path FROM cull_days WHERE day=?", (DAY,)).fetchone()[0])

    def test_contract_cull_progress_migrates_old_days_table(self):
        self.addCleanup(self.wipe)
        self.wipe()
        with closing(self.anno()) as con, con:
            con.execute("DROP TABLE IF EXISTS cull_days")
            con.execute("CREATE TABLE cull_days(day TEXT PRIMARY KEY, pass INTEGER, cursor INTEGER, "
                        "finished_at TEXT, sent_at TEXT)")
            con.execute("INSERT INTO cull_days VALUES (?, 2, 3, 'finished', 'sent')", (DAY,))
        for _ in range(2):
            self.assertEqual(self.frames()[1]["progress"], {"pass": 2, "cursor": 3})
        with closing(self.anno()) as con, con:
            row = dict(con.execute("SELECT * FROM cull_days WHERE day=?", (DAY,)).fetchone())
        self.assertEqual(row, {"day": DAY, "pass": 2, "cursor": 3, "cursor_path": None,
                               "finished_at": "finished", "sent_at": "sent"})
        lead = self.frames()[1]["stacks"][3]["lead"]
        r = self.client.put(f"/m/api/day/{DAY}/progress", json={"pass": 2, "cursor": 3, "lead": lead}, headers=self.H)
        self.assertEqual(r.status_code, 200)
        with closing(self.anno()) as con, con:
            self.assertIsInstance(con.execute("SELECT cursor_path FROM cull_days WHERE day=?", (DAY,)).fetchone()[0], str)

    def test_contract_cull_queued_decide_and_undo_withdraw_partners(self):
        import stacks
        self.addCleanup(self.wipe)
        self.wipe()
        frame = self.frames()[0]["DSC05061.ARW"]
        pair = stacks.pair_frames
        def paired(rows):
            frames = pair(rows)
            for f in frames:
                if f["rowid"] == frame["id"]:
                    f["partners"].append(dict(f, rowid=-1, filename="DSC05061.JPG",
                                               path=str(Path(f["path"]).with_suffix(".JPG"))))
            return frames
        post = lambda path, body: self.client.post(path, json=body, headers=self.H)
        action = str(uuid.uuid4())
        original = {"action_id": action, "day": DAY,
                    "changes": [{"id": frame["id"], "flag": "pick", "stars": 4, "via": "card"}]}
        inbox = self.inbox / "cull-decisions.tsv"
        other = "2026-09-29\tother.ARW\treject\t\t\n"
        with patch.object(stacks, "pair_frames", side_effect=paired):
            self.assertEqual(post("/m/api/decide", original).status_code, 200)
            self.assertEqual(post(f"/m/api/day/{DAY}/send", {}).get_json()["file_rows"], 2)
            inbox.write_text(inbox.read_text() + other)
            queued = inbox.read_bytes()
            self.assertIn(b"DSC05061.JPG", queued)
            # A retry never withdraws the original action's queued rows.
            self.assertEqual(post("/m/api/decide", original).get_json(), {"ok": True, "replay": True})
            self.assertEqual(inbox.read_bytes(), queued)

            second = str(uuid.uuid4())
            self.assertEqual(post("/m/api/decide", dict(original, action_id=second, changes=[
                {"id": frame["id"], "flag": "reject", "via": "card"}])).status_code, 200)
            self.assertEqual(inbox.read_text().splitlines()[1:], [other.rstrip("\n")])
            self.assertEqual(self.frames()[0][frame["file"]]["decision"]["state"], "draft")
            # Undoing the second decision restores the queued pick and both file rows.
            self.assertEqual(post("/m/api/undo", {"action_id": second}).get_json(), {"ok": True, "finished": False, "reopened": False, "open_stacks": None})
            self.assertEqual(set(inbox.read_text().splitlines()), set(queued.decode().splitlines()))
            self.assertEqual(self.frames()[0][frame["file"]]["decision"]["state"], "queued")
            self.assertEqual(post("/m/api/undo", {"action_id": action}).get_json(), {"ok": True, "finished": False, "reopened": False, "open_stacks": None})
            self.assertIsNone(self.frames()[0][frame["file"]]["decision"])
            self.assertEqual(inbox.read_text().splitlines()[1:], [other.rstrip("\n")])

            # A replayed undo must not withdraw a later action on the same photo.
            post("/m/api/decide", dict(original, action_id=str(uuid.uuid4())))
            post(f"/m/api/day/{DAY}/send", {})
            queued = inbox.read_bytes()
            self.assertEqual(post("/m/api/undo", {"action_id": action}).get_json(),
                             {"ok": True, "replay": True, "finished": False})
            self.assertEqual(inbox.read_bytes(), queued)

    def sync_5061(self, outcome):
        with closing(self.anno()) as con:
            version = con.execute("SELECT send_version FROM cull_decisions WHERE path LIKE '%/DSC05061.ARW'").fetchone()[0]
        detail = "pick" if outcome == "applied" else "you rejected it"
        applied = self.inbox / "applied"
        applied.mkdir(exist_ok=True)
        (applied / "20261001-120000-receipt.tsv").write_text(
            f"#cull-receipt v1\n2026-10-01\tDSC05061.ARW\t{outcome}\t{detail}\t{version}\n")
        self.bp.ingest_lightroom_reports()
        self.bp.ingest_lightroom_reports()

    def test_contract_cull_undo_refuses_once_in_lightroom(self):
        self.addCleanup(self.wipe)
        frame = self.frames()[0]["DSC05061.ARW"]
        post = lambda path, body: self.client.post(path, json=body, headers=self.H)
        for outcome, state in (("applied", "landed"), ("your_flag_kept", "conflict")):
            with self.subTest(state=state):
                self.wipe()
                action = str(uuid.uuid4())
                post("/m/api/decide", {"action_id": action, "day": DAY,
                                      "changes": [{"id": frame["id"], "flag": "pick", "via": "card"}]})
                post(f"/m/api/day/{DAY}/send", {})
                self.sync_5061(outcome)
                before = self.cull_snapshot()
                r = post("/m/api/undo", {"action_id": action})
                self.assertEqual(r.status_code, 409)
                self.assertEqual(set(r.get_json()), {"error", "applied"})
                self.assertEqual(r.get_json()["applied"], 1)
                self.assertIn("already in Lightroom", r.get_json()["error"])
                after = self.cull_snapshot()
                self.assertEqual(after[0]["cull_actions"], before[0]["cull_actions"])   # not marked undone
                self.assertEqual(after[1], before[1])                                   # inbox untouched
                decision = self.frames()[0][frame["file"]]["decision"]
                self.assertEqual((decision["flag"], decision["state"]), ("pick", state))

    def cull_snapshot(self):
        """Decisions, actions, progress and inbox, for assertions that failures change nothing."""
        with closing(self.anno()) as con, con:
            rows = {t: [dict(r) for r in con.execute(f"SELECT * FROM {t} ORDER BY rowid")]
                    for t in ("cull_decisions", "cull_actions", "cull_days")}
        inbox = self.inbox / "cull-decisions.tsv"
        return rows, inbox.read_bytes() if inbox.exists() else None

    def test_contract_cull_unavailable_inbox_keeps_decide_and_undo_unchanged(self):
        from flask import Flask
        import mobile
        self.addCleanup(self.wipe)
        self.wipe()
        frame = self.frames()[0]["DSC05061.ARW"]
        app = Flask(__name__)
        tmp = Path(self.tmp.name)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=self.db_ro, anno=self.anno, pc=None, cache_dir=tmp, static_dir=tmp, state_dir=tmp / "unmounted",
            inbox=self.inbox, check_mount=True))
        unavailable = app.test_client()   # this temp inbox is not a mount
        for method, route, body in (("put", "progress", {"pass": 2, "cursor": 0}),
                                     ("post", "send", {}), ("post", "reset", {})):
            r = getattr(unavailable, method)(f"/m/api/day/no-such-day/{route}", json=body, headers=self.H)
            self.assertEqual((r.status_code, r.get_json()), (404, {"error": "no such day"}))
        post = lambda path, body: self.client.post(path, json=body, headers=self.H)
        original = {"action_id": str(uuid.uuid4()), "day": DAY,
                    "changes": [{"id": frame["id"], "flag": "pick", "via": "card"}]}
        post("/m/api/decide", original)
        post(f"/m/api/day/{DAY}/send", {})
        second = dict(original, action_id=str(uuid.uuid4()))
        before = self.cull_snapshot()
        for path, body in (("/m/api/decide", second), ("/m/api/undo", {"action_id": original["action_id"]})):
            r = unavailable.post(path, json=body, headers=self.H)
            self.assertEqual(r.status_code, 503)
            self.assertIsInstance(r.get_json()["error"], str)
            self.assertEqual(self.cull_snapshot(), before)
        self.assertEqual(unavailable.post("/m/api/decide", json=original, headers=self.H).get_json(),
                         {"ok": True, "replay": True})
        self.assertEqual(self.cull_snapshot(), before)
        # Restoring a queued before-row also needs the inbox, even if the current row is draft.
        post("/m/api/decide", second)
        before = self.cull_snapshot()
        r = unavailable.post("/m/api/undo", json={"action_id": second["action_id"]}, headers=self.H)
        self.assertEqual(r.status_code, 503)
        self.assertEqual(self.cull_snapshot(), before)

    def test_contract_cull_progress_finished_sticks(self):
        self.addCleanup(self.wipe)
        self.wipe()
        put = lambda body: self.client.put(f"/m/api/day/{DAY}/progress", json=body, headers=self.H)
        put({"pass": 2, "cursor": 0, "finished": True})
        put({"pass": 1, "cursor": 4, "finished": False})
        self.assertEqual(self.frames()[1]["progress"], {"pass": 1, "cursor": 4})
        day = next(d for d in self.client.get("/m/api/days").get_json()["days"] if d["day"] == DAY)
        self.assertTrue(day["finished"])                            # finished: false does not take it back

    def test_contract_cull_reset_refuses_once_in_lightroom(self):
        self.addCleanup(self.wipe)
        self.wipe()
        fr, _ = self.frames()
        x = fr["DSC05061.ARW"]["id"]
        post = lambda path, body: self.client.post(path, json=body, headers=self.H)
        post("/m/api/decide", {"action_id": str(uuid.uuid4()), "day": DAY,
                               "changes": [{"id": x, "flag": "pick", "via": "card"}]})
        post(f"/m/api/day/{DAY}/send", {})
        self.sync_5061("applied")
        fr, _ = self.frames()
        self.assertEqual(fr["DSC05061.ARW"]["decision"]["state"], "landed")
        r = post(f"/m/api/day/{DAY}/reset", {})
        self.assertEqual(r.status_code, 409)
        body = r.get_json()
        self.assertEqual(body["applied"], 1)
        self.assertIn("already in Lightroom", body["error"])
        self.assertEqual(self.frames()[0]["DSC05061.ARW"]["decision"]["state"], "landed")   # nothing was cleared

    def test_contract_cull_write_errors(self):
        self.addCleanup(self.wipe)
        self.wipe()
        fr, _ = self.frames()
        x = fr["DSC05061.ARW"]["id"]
        before = self.cull_snapshot()
        for method, path in (("post", "/m/api/decide"), ("post", "/m/api/undo"), ("put", f"/m/api/day/{DAY}/progress"),
                             ("post", f"/m/api/day/{DAY}/send"), ("post", f"/m/api/day/{DAY}/reset")):
            r = getattr(self.client, method)(path, json={})            # no X-Culling-Bay header
            self.assertEqual(r.status_code, 403, path)
            self.assertIn("error", r.get_json())
            for raw in ("", "null", "[]", '[{"id": 1}]', '"text"', "42", "true", "{invalid"):
                with self.subTest(path=path, body=raw):
                    r = getattr(self.client, method)(path, data=raw, content_type="application/json", headers=self.H)
                    self.assertEqual(r.status_code, 400)
                    self.assertEqual(set(r.get_json()), {"error"})
                    self.assertIsInstance(r.get_json()["error"], str)
            self.assertEqual(getattr(self.client, method)(path, headers=self.H).status_code, 400)
        post = lambda body: self.client.post("/m/api/decide", json=body, headers=self.H)
        for body in ({}, {"action_id": "e1", "day": DAY}, {"action_id": "e2", "day": DAY, "changes": []},
                     {"action_id": "e3", "changes": [{"id": x, "flag": "pick", "via": "card"}]},
                     {"action_id": "e4", "day": DAY, "changes": [{"id": str(x), "flag": "pick", "via": "card"}]}):
            r = post(body)
            self.assertEqual(r.status_code, 400, body)
            self.assertIsInstance(r.get_json()["error"], str)
        valid = {"action_id": "bad-body", "day": DAY, "changes": [{"id": x, "flag": "pick", "via": "card"}]}
        bad_bodies = [dict(valid, changes=c) for c in (None, {}, "change", 1, True, [None], [[]], ["change"], [1])]
        bad_bodies += [dict(valid, **{key: value}) for key in ("action_id", "day")
                       for value in (None, "", [], {}, True, 1)]
        bad_bodies += [dict(valid, label=v) for v in (False, 1, [], {})]
        bad_changes = [{"id": v} for v in (True, False, None, "1", 1.5, [], {}, 999999999)]
        bad_changes += [{"stars": v} for v in (True, False, 0, -1, 6, 2.5, "3", [], {})]
        bad_changes += [{"note": v} for v in (True, 1, [], {})]
        bad_changes += [{key: v} for key in ("flag", "via") for v in (None, "invalid", [], {})]
        with closing(self.db_ro()) as con:
            other = con.execute("SELECT rowid FROM images WHERE path NOT LIKE ? LIMIT 1", (f"%/{DAY}/%",)).fetchone()[0]
        bad_changes.append({"id": other})
        bad_bodies += [dict(valid, changes=[dict(valid["changes"][0], **change)]) for change in bad_changes]
        for body in bad_bodies:
            with self.subTest(body=body):
                r = post(body)
                self.assertEqual(r.status_code, 400)
                self.assertIsInstance(r.get_json()["error"], str)
        bad_progress = [{}, {"pass": 1}, {"pass": 0, "cursor": 1}, {"pass": 2, "cursor": "1"}]
        bad_progress += [dict({"pass": 2, "cursor": 0}, **{key: value})
                         for key, values in (("pass", (True, False, 1.0, None, "2", [], {})),
                                             ("cursor", (True, False, 1.0, None, [], {})),
                                             ("lead", (True, False, 1.0, "1", [], {}, 999999999, other)),
                                             ("finished", (None, 0, 1, "true", [], {}))) for value in values]
        for p in bad_progress:
            r = self.client.put(f"/m/api/day/{DAY}/progress", json=p, headers=self.H)
            self.assertEqual(r.status_code, 400, p)
            self.assertIsInstance(r.get_json()["error"], str)
        for body in ({}, {"action_id": None}, {"action_id": ""}, {"action_id": []}, {"action_id": {}}, {"action_id": True}):
            r = self.client.post("/m/api/undo", json=body, headers=self.H)
            self.assertEqual(r.status_code, 400, body)
            self.assertIsInstance(r.get_json()["error"], str)
        self.assertEqual(self.cull_snapshot(), before)
        r = self.client.put(f"/m/api/day/{DAY}/progress", json={"pass": 2, "cursor": 0, "lead": None}, headers=self.H)
        self.assertEqual(r.status_code, 200)    # a null lead is the same as none

        # Null/omitted strings and stars are allowed; reject/none ignore stars of any type.
        for flag, stars in (("pick", None), ("pick", 1), ("pick", 5), ("reject", {"ignored": True}), ("none", True)):
            body = dict(valid, action_id=str(uuid.uuid4()), label=None,
                        changes=[dict(valid["changes"][0], flag=flag, stars=stars, note=None)])
            self.assertEqual(post(body).status_code, 200)
            decision = self.frames()[0]["DSC05061.ARW"]["decision"]
            self.assertEqual(decision["stars"], stars if flag == "pick" else None)
            self.assertEqual(decision["note"], "")
            with closing(self.anno()) as con, con:
                self.assertEqual(con.execute("SELECT label FROM cull_actions WHERE action_id=?",
                                             (body["action_id"],)).fetchone()[0], "")
        self.assertEqual(post({"action_id": "e5", "day": DAY, "changes": [{"id": x, "flag": "none", "via": "sweep"}]})
                         .get_json(), {"ok": True})                 # the whole flag and via lists are accepted

    def test_contract_cull_writes_reject_unknown_days(self):
        import stacks
        self.addCleanup(self.wipe)
        self.wipe()
        self.frames()   # initialise the phone tables
        before = self.cull_snapshot()
        for day in ("no-such-day", "2026"):
            for method, route, body in (("put", "progress", {"pass": 2, "cursor": 0}),
                                         ("post", "send", {}), ("post", "reset", {})):
                with self.subTest(day=day, route=route), patch.object(stacks, "build_stacks", side_effect=AssertionError):
                    r = getattr(self.client, method)(f"/m/api/day/{day}/{route}", json=body, headers=self.H)
                    self.assertEqual((r.status_code, r.get_json()), (404, {"error": "no such day"}))
                    self.assertEqual(self.cull_snapshot(), before)

    def test_contract_cull_writes_accept_days_with_only_phone_state(self):
        import stacks
        self.addCleanup(self.wipe)
        self.frames()
        day = "vanished/day"
        for table in ("cull_days", "cull_decisions"):
            for method, route, body in (("put", "progress", {"pass": 2, "cursor": 0}),
                                         ("post", "send", {}), ("post", "reset", {})):
                with self.subTest(table=table, route=route):
                    self.wipe()
                    with closing(self.anno()) as con, con:
                        if table == "cull_days":
                            con.execute("INSERT INTO cull_days(day) VALUES (?)", (day,))
                        else:
                            con.execute("INSERT INTO cull_decisions(path, day, flag, via, decided_at) VALUES (?,?,?,?,?)",
                                        (f"/mnt/passport/Pictures/{day}/gone.ARW", day, "reject", "card", "now"))
                    with patch.object(stacks, "build_stacks", side_effect=AssertionError):
                        r = getattr(self.client, method)(f"/m/api/day/{day}/{route}", json=body, headers=self.H)
                    self.assertEqual(r.status_code, 200, r.get_json())
                    self.assertTrue(r.get_json()["ok"])

    def test_json_reads_revalidate_with_an_etag(self):
        r = self.client.get(f"/m/api/gallery/day/{DAY}")
        tag = r.headers["ETag"]
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        again = self.client.get(f"/m/api/gallery/day/{DAY}", headers={"If-None-Match": tag})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.data, b"")


if __name__ == "__main__":
    unittest.main()

    def test_pipeline_health(self):
        from datetime import datetime, timedelta
        now = datetime.now().astimezone()
        at = lambda h: (now - timedelta(hours=h)).isoformat(timespec="seconds")
        self.log.write_text("\n".join([
            "first line is skipped as a possible partial line",
            f"[{at(400)}] run FAILED for /mnt/passport/Pictures/2025/2025-01-01 -- leaving unmarked",   # over a week old
            f"[{at(30)}] run FAILED for /mnt/passport/Pictures/2026/2026-09-29 -- leaving unmarked, will retry next poll",
            f"[{at(29)}] done: /mnt/passport/Pictures/2026/2026-09-29 -> /mnt/Passport_AICullInbox/pending.tsv",
            f"[{at(5)}] export FAILED for /mnt/passport/Pictures/2026/2026-10-01 -- leaving unmarked, will retry next poll",
            f"[{at(3)}] processing /mnt/passport/Pictures/2026/2026-10-01", ""]))
        d = self.client.get("/m/api/pipeline-health").get_json()
        self.assertIn(d["status"], ("warn", "bad"))
        titles = [a["title"] for a in d["alerts"]]
        self.assertIn("Ollama not answering", titles)
        self.assertIn("Ingest export failing", titles)          # no later done: for that folder
        self.assertNotIn("Ingest run failing", titles)           # 2026-09-29 was done afterwards
        self.assertTrue(all(a["level"] in ("warn", "bad") and a["fix"] for a in d["alerts"]))
        steps = [(r["step"], r["resolved"]) for r in d["recent"]]
        self.assertEqual(steps, [("run", True), ("export", False)])   # the old one is left out
        self.assertEqual(d["last_ingest"]["shoot"], "2026-09-29")
        self.assertIsNone(d["model"]["installed"])
        self.assertGreater(d["index"]["ok"], 40000)



@unittest.skipUnless(TRIAL_DB.exists(), "needs trial_out/trial.db")
class DecodeAhead(unittest.TestCase):
    """A card's picture being asked for starts its full RAW decode in the background, so its
    1:1 check (and the viewer's HD zoom) is ready by the time you ask. A fake decoder stands in
    for rawpy, counting its calls."""

    def setUp(self):
        from flask import Flask
        from PIL import Image
        import mobile
        import photo_cull as pc
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.calls = []
        self.lock = threading.Lock()
        self.decode_seconds = 0.4

        def fake_decode(path):
            with self.lock:
                self.calls.append(Path(path).name)
            time.sleep(self.decode_seconds)
            return Image.new("RGB", (600, 400), "grey")

        self.regions = []

        def fake_region(path, x, y, w, h):
            with self.lock:
                self.regions.append(Path(path).name)
            return Image.new("RGB", (w, h), "grey"), (0, 0, w, h, 600, 400)

        def db_ro():
            con = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            return con

        def anno():
            return anno_connection(tmp / "annotations.db")

        (tmp / "static").mkdir()
        (tmp / "inbox").mkdir()
        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=db_ro, anno=anno, pc=FakePC(), cache_dir=tmp, static_dir=tmp / "static", state_dir=tmp / "state",
            inbox=tmp / "inbox", check_mount=False, ingest_log=tmp / "ingest.log",
            ollama_url="http://127.0.0.1:9", raw_decoder=fake_decode, region_decoder=fake_region))
        self.client = app.test_client()
        con = db_ro()
        try:
            self.raws = [r[0] for r in con.execute(
                "SELECT rowid FROM images WHERE path LIKE ? AND lower(filename) LIKE '%.arw' ORDER BY rowid LIMIT 3",
                (f"%/{DAY}/%",))]
            self.many_raws = [r[0] for r in con.execute(
                "SELECT rowid FROM images WHERE lower(filename) LIKE '%.arw' ORDER BY rowid LIMIT ?",
                (mobile.FULL_CACHE_FRAMES + 4,))]
        finally:
            con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def wait_for_calls(self, n, seconds=5.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with self.lock:
                if len(self.calls) >= n:
                    return True
            time.sleep(0.02)
        return False

    def test_crops_keep_working_once_the_decode_cache_is_full(self):
        # the cache holds FULL_CACHE_FRAMES decodes; the ones after that evict the oldest
        self.decode_seconds = 0
        for rid in self.many_raws:
            r = self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=64&h=64")
            self.assertEqual(r.status_code, 200, f"crop of {rid}: {r.get_json()}")
        # the oldest was evicted and decodes again; the newest is still cached
        before = len(self.calls)
        self.assertEqual(self.client.get(f"/m/api/crop/{self.many_raws[-1]}?x=0.5&y=0.5&w=64&h=64").status_code, 200)
        self.assertEqual(len(self.calls), before)
        self.assertEqual(self.client.get(f"/m/api/crop/{self.many_raws[0]}?x=0.5&y=0.5&w=64&h=64").status_code, 200)
        self.assertEqual(len(self.calls), before + 1)

    def test_crop_rejects_nonfinite_centres_and_invalid_ids(self):
        self.decode_seconds = 0
        rid = self.raws[0]
        crop = f"/m/api/crop/{rid}?y=0.5&w=200&h=200&x="
        invalid = [crop + x for x in ("inf", "-inf", "nan")]
        invalid += [f"/m/api/crop/{2 ** 70}?x=0.5&y=0.5",
                    f"/m/api/crop/{rid}?x=0.5&y=0.5&w=nan&h=200"]
        for url in invalid:
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 400)
                self.assertIn("error", r.get_json())
        self.assertEqual(self.calls, [])
        r = self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w={2 ** 70}&h={2 ** 70}")
        self.assertEqual((r.status_code, r.headers["X-Crop-Box"]), (200, "0,0,600,400 of 600x400"))

    def test_a_cards_picture_starts_its_decode_and_the_crop_uses_it(self):
        rid = self.raws[0]
        self.assertEqual(self.client.get(f"/m/api/img/{rid}?s=view").status_code, 200)
        self.assertTrue(self.wait_for_calls(1), "the view request should start a background decode")
        time.sleep(0.6)                                   # let it finish
        r = self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=200&h=200")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.calls), 1)              # the crop came from the decode-ahead

    def test_a_crop_during_the_decode_waits_for_it_rather_than_decoding_again(self):
        rid = self.raws[1]
        self.client.get(f"/m/api/img/{rid}?s=view")
        self.assertTrue(self.wait_for_calls(1))
        r = self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=200&h=200")   # still decoding
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.calls), 1)

    def test_warm_starts_the_decodes_a_saved_day_never_asks_for(self):
        # a day saved on the phone never asks for its cards' pictures; the app names them instead
        a, b = self.raws[0], self.raws[1]
        r = self.client.get(f"/m/api/warm?ids={a},{b}")
        self.assertEqual((r.status_code, r.data), (204, b""))
        self.assertTrue(self.wait_for_calls(2), "both photos should be decoded ahead")
        time.sleep(0.6)
        before = len(self.calls)
        for rid in (a, b):                                  # the 1:1 checks come from those decodes
            self.assertEqual(self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=64&h=64").status_code, 200)
        self.assertEqual(len(self.calls), before)

    def test_warm_takes_the_most_urgent_first(self):
        self.client.get(f"/m/api/warm?ids={self.raws[2]},{self.raws[0]}")
        self.assertTrue(self.wait_for_calls(1))
        con = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
        try:
            first = con.execute("SELECT filename FROM images WHERE rowid=?", (self.raws[2],)).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(self.calls[0], first)

    def test_warm_skips_what_it_cannot_use(self):
        con = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
        try:
            jpeg = con.execute("SELECT rowid FROM images WHERE status='ok' AND lower(filename) LIKE '%.jpg' LIMIT 1").fetchone()[0]
        finally:
            con.close()
        for query in ("", "ids=", "ids=abc,,-3", f"ids={2 ** 70}", "ids=999999999", f"ids={jpeg}"):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(f"/m/api/warm?{query}").status_code, 204)
        time.sleep(0.5)
        self.assertEqual(self.calls, [])

    def test_warm_names_at_most_four_photos(self):
        self.decode_seconds = 0
        ids = ",".join(str(i) for i in self.many_raws[:6])
        self.client.get(f"/m/api/warm?ids={ids}")
        self.wait_for_calls(4)
        time.sleep(0.5)
        self.assertEqual(len(self.calls), 4)

    def test_thumbnails_do_not_start_a_decode(self):
        self.client.get(f"/m/api/img/{self.raws[2]}?s=thumb")
        time.sleep(0.5)
        self.assertEqual(self.calls, [])

    def test_a_decoded_photo_is_not_decoded_again(self):
        rid = self.raws[0]
        self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=200&h=200")      # decoded on request
        self.client.get(f"/m/api/img/{rid}?s=view")                       # already in memory
        time.sleep(0.5)
        self.assertEqual(len(self.calls), 1)

    def test_offline_saving_neither_warms_nor_fills_the_cache(self):
        rid = self.raws[1]
        self.client.get(f"/m/api/img/{rid}?s=view&warm=0")                 # no decode-ahead
        time.sleep(0.5)
        self.assertEqual(self.calls, [])
        for _ in range(2):                                                  # keep=0: the crop's area only
            r = self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=200&h=200&keep=0")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["X-Crop-Box"], "0,0,200,200 of 600x400")
        self.assertEqual((len(self.calls), len(self.regions)), (0, 2))      # no full decode, nothing kept
        self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=200&h=200")        # an ordinary 1:1 decodes and keeps
        self.client.get(f"/m/api/crop/{rid}?x=0.5&y=0.5&w=200&h=200&keep=0") # which keep=0 then uses
        self.assertEqual((len(self.calls), len(self.regions)), (1, 2))


class ExportLookContract(unittest.TestCase):
    def setUp(self):
        import numpy as np
        import mobile
        from PIL import Image

        self.world = World(days={})
        self.addCleanup(self.world.close)
        gradient = Image.linear_gradient("L").point(lambda p: 22 + p * 52 / 255)
        self.frame = gradient.resize((3100, 128)).convert("RGB")
        self.regular_decode = Mock(return_value=self.frame)
        self.client = self.world.client(raw_decoder=self.regular_decode)
        perf_log = self.world.dir / "perf.jsonl"
        mobile.perf.install(self.world.app, perf_log)
        handler = next(h for h in mobile.perf.LOG.handlers if Path(h.baseFilename) == perf_log)
        self.addCleanup(handler.close)
        self.addCleanup(mobile.perf.LOG.removeHandler, handler)
        linear = np.rint((np.asarray(self.frame) / 255) ** 2.4 * 65535).astype(np.uint16)
        self.headroom = self.enterContext(patch.object(
            mobile.raw_render, "decode_raw_headroom", return_value=linear))

    def add_file(self, name, data):
        path = self.world.dir / name
        path.write_bytes(data)
        with self.world.con:
            cur = self.world.con.execute(
                "INSERT INTO images(path, filename, capture_ts, gps_lat, gps_lon, status) VALUES(?,?,?,?,?,'ok')",
                (str(path), name, 1_700_000_000, 47.5, -122.25))
        return f"/m/api/export/{cur.lastrowid}"

    def test_contract_export_auto_applies_only_to_requested_raw_renders(self):
        from PIL import Image, ImageStat

        url = self.add_file("sample.ARW", b"fixture RAW")
        for size, edge in (("full", 3100), ("large", 3000)):
            with self.subTest(size=size):
                base = url + f"?s={size}&dl=1"
                plain = self.client.get(base)
                auto = self.client.get(base + "&look=auto")
                self.assertEqual((plain.status_code, auto.status_code), (200, 200))
                self.assertEqual(auto.mimetype, "image/jpeg")
                self.assertEqual(auto.headers["Content-Disposition"], 'attachment; filename="sample.jpg"')
                with Image.open(io.BytesIO(plain.data)) as before, Image.open(io.BytesIO(auto.data)) as after:
                    self.assertEqual(max(before.size), edge)
                    self.assertEqual(after.size, before.size)
                    self.assertNotEqual(ImageStat.Stat(after).mean[0], ImageStat.Stat(before).mean[0])
                    self.assertEqual(after.info["exif"], before.info["exif"])
                    self.assertIn(36867, after.getexif().get_ifd(0x8769))
                    self.assertEqual(after.getexif().get_ifd(0x8825)[3], "W")
                self.assertEqual(self.client.get(base + "&look=unknown").data, plain.data)
                self.assertEqual(self.client.get(base + "&look=auto").data, auto.data)
        self.assertEqual(self.headroom.call_count, 2)

    def test_contract_export_auto_without_gps(self):
        from PIL import Image

        url = self.add_file("sample.ARW", b"fixture RAW")
        for size in ("full", "large"):
            with self.subTest(size=size):
                plain = self.client.get(url + f"?s={size}&gps=0")
                auto = self.client.get(url + f"?s={size}&look=auto&gps=0")
                self.assertEqual((plain.status_code, auto.status_code), (200, 200))
                self.assertEqual(auto.headers["X-Culling-Bay-Location"], "removed")
                self.assertEqual(auto.headers["Cache-Control"], "no-store")
                with Image.open(io.BytesIO(auto.data)) as after:
                    self.assertNotIn(0x8825, after.getexif())
                    self.assertIn(36867, after.getexif().get_ifd(0x8769))
                    self.assertNotEqual(auto.data, plain.data)
        self.assertEqual(self.headroom.call_count, 2)

    def test_contract_export_auto_keeps_original_raw_bytes(self):
        url = self.add_file("sample.ARW", b"fixture RAW")
        with self.client.get(url + "?s=original&look=auto") as response:
            self.assertEqual((response.status_code, response.data), (200, b"fixture RAW"))
            self.assertIn("attachment; filename=sample.ARW", response.headers["Content-Disposition"])

    def test_contract_export_auto_keeps_nonraw_behavior(self):
        for ext, kind, fmt in (("jpg", "image/jpeg", "JPEG"), ("heic", "image/heic", "HEIF")):
            with self.subTest(ext=ext):
                encoded = io.BytesIO()
                self.frame.save(encoded, fmt)
                url = self.add_file(f"sample.{ext}", encoded.getvalue())
                with self.client.get(url + "?look=auto") as auto:
                    self.assertEqual(auto.status_code, 200)
                    self.assertEqual(auto.mimetype, kind)
                    self.assertEqual(auto.data, encoded.getvalue())
                plain = self.client.get(url + "?s=large")
                auto = self.client.get(url + "?s=large&look=auto")
                self.assertEqual((plain.status_code, auto.status_code), (200, 200))
                self.assertEqual(auto.mimetype, "image/jpeg")
                self.assertEqual(auto.data, plain.data)

    def prepare(self, *urls, size="large", look="auto"):
        ids = [int(url.rsplit("/", 1)[1]) for url in urls]
        return self.client.post("/m/api/export/prepare", json={"ids": ids, "s": size, "look": look})

    def test_prepare_validates_and_limits_ids(self):
        from PIL import Image
        import mobile

        endpoint = "/m/api/export/prepare"
        self.assertEqual(self.client.post(endpoint, json=[]).status_code, 400)
        self.assertEqual(self.client.post(endpoint, json={"ids": "1"}).status_code, 400)
        self.assertEqual(self.client.post(endpoint, json={"ids": [], "s": "original"}).status_code, 400)
        jpg = self.add_file("plain.jpg", b"")
        self.assertEqual(self.prepare(jpg, "/999999").get_json(), {"queued": 0})

        ids = [int(self.add_file(f"limit{i}.arw", b"").rsplit("/", 1)[1]) for i in range(21)]
        rendered = threading.Event()
        calls = []

        def render(path, *, faces, edge):
            calls.append((path.name, edge))
            if len(calls) == 20:
                rendered.set()
            return Image.new("RGB", (8, 8)), dict(gpu="off", decode="cpu")

        with patch.object(mobile.gpu_export, "render_auto", side_effect=render):
            ans = self.client.post(endpoint, json={
                "ids": [0, -1, False, True, "1", 1.0, 2**63, ids[0], ids[0], *ids[1:]],
                "s": "full", "look": "auto",
            })
            self.assertEqual((ans.status_code, ans.get_json()), (202, {"queued": 20}))
            self.assertTrue(rendered.wait(5))
            self.assertEqual(calls, [(f"limit{i}.arw", None) for i in range(20)])

    def test_prepare_without_auto_warms_regular_decode(self):
        photo = self.add_file("warm.arw", b"")
        decoded = threading.Event()

        def decode(path):
            decoded.set()
            return self.frame

        self.regular_decode.side_effect = decode
        self.assertEqual(self.prepare(photo, look=None).get_json(), {"queued": 1})
        self.assertTrue(decoded.wait(5))
        response = self.client.get(photo + "?s=large")
        self.assertEqual(response.status_code, 200)
        self.regular_decode.assert_called_once()
        self.headroom.assert_not_called()

    def test_prepare_cache_hit_serves_both_gps_options(self):
        from PIL import Image

        photo = self.add_file("prepared.arw", b"")
        marker = self.add_file("marker.arw", b"")
        next_started = threading.Event()
        linear = self.headroom.return_value

        def decode(path):
            if path.name == "marker.arw":
                next_started.set()
            return linear

        self.headroom.side_effect = decode
        response = self.prepare(photo, marker)
        self.assertEqual((response.status_code, response.get_json()), (202, {"queued": 2}))
        self.assertTrue(next_started.wait(5))     # the FIFO worker has published the first result
        for gps in (0, 1):
            with self.subTest(gps=gps):
                result = self.client.get(photo + f"?s=large&look=auto&gps={gps}")
                self.assertEqual(result.status_code, 200)
                self.assertIn('render_cache;desc="hit"', result.headers["Server-Timing"])
                with Image.open(io.BytesIO(result.data)) as image:
                    self.assertEqual(max(image.size), 3000)
                    self.assertEqual(0x8825 in image.getexif(), bool(gps))
                    self.assertIn(36867, image.getexif().get_ifd(0x8769))
                    if gps:
                        self.assertEqual(image.getexif().get_ifd(0x8825)[3], "W")
                if not gps:
                    self.assertEqual(result.headers["X-Culling-Bay-Location"], "removed")
        self.assertEqual(self.headroom.call_count, 2)

    def test_export_waits_for_in_flight_prepare(self):
        import mobile

        photo = self.add_file("in-flight.arw", b"")
        started, waited, release = (threading.Event() for _ in range(3))
        linear = self.headroom.return_value
        stage = mobile.perf.stage

        def decode(path):
            started.set()
            self.assertTrue(release.wait(10))
            return linear

        @contextmanager
        def track_wait(name):
            if name == "render_wait":
                waited.set()
            with stage(name):
                yield

        self.headroom.side_effect = decode
        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(mobile.perf, "stage", track_wait):
            self.assertEqual(self.prepare(photo).status_code, 202)
            try:
                self.assertTrue(started.wait(5))
                export = pool.submit(self.world.app.test_client().get, photo + "?s=large&look=auto")
                self.assertTrue(waited.wait(5))
                self.assertFalse(export.done())
            finally:
                release.set()
            result = export.result(timeout=5)
        self.assertEqual(result.status_code, 200)
        self.assertIn('render_cache;desc="wait"', result.headers["Server-Timing"])
        self.headroom.assert_called_once()

    def test_new_prepare_replaces_pending_work_in_fifo_order(self):
        from PIL import Image
        import mobile

        photos = [self.add_file(f"queue{i}.arw", b"") for i in range(4)]
        started, release, finished = (threading.Event() for _ in range(3))
        calls = []

        def render(path, *, faces, edge):
            calls.append(path.name)
            if path.name == "queue0.arw":
                started.set()
                self.assertTrue(release.wait(10))
            if path.name == "queue2.arw":
                finished.set()
            return Image.new("RGB", (8, 8)), dict(gpu="off", decode="cpu")

        with patch.object(mobile.gpu_export, "render_auto", side_effect=render):
            self.assertEqual(self.prepare(*photos[:2]).get_json(), {"queued": 2})
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.prepare(photos[3], photos[2]).get_json(), {"queued": 2})
            finally:
                release.set()
            self.assertTrue(finished.wait(5))
            self.assertEqual(calls, ["queue0.arw", "queue3.arw", "queue2.arw"])

    def test_render_cache_expires(self):
        import mobile

        url = self.add_file("expires.arw", b"") + "?look=auto"
        with patch.object(mobile, "RENDER_TTL_S", 0.05):
            self.assertEqual(self.client.get(url).status_code, 200)
            time.sleep(0.08)
            result = self.client.get(url)
        self.assertEqual(result.status_code, 200)
        self.assertIn('render_cache;desc="miss"', result.headers["Server-Timing"])
        self.assertEqual(self.headroom.call_count, 2)

    def test_render_cache_evicts_oldest_by_bytes(self):
        import mobile

        a, b, c = [self.add_file(f"bytes{i}.arw", b"") + "?look=auto" for i in range(3)]
        with patch.object(mobile, "RENDER_CACHE_BYTES", 2 * self.frame.width * self.frame.height * 4):
            for url, expected in [(a, "miss"), (b, "miss"), (a, "hit"), (c, "miss"), (b, "hit"), (a, "miss")]:
                result = self.client.get(url)
                self.assertEqual(result.status_code, 200)
                self.assertIn(f'render_cache;desc="{expected}"', result.headers["Server-Timing"])
        self.assertEqual(self.headroom.call_count, 4)


class ImportStatusContract(unittest.TestCase):
    idle = dict(state="idle", folder=None, step=None, step_number=None, step_total=None,
                done=None, total=None, started_at=None, updated_at=None, last=None)
    last = dict(folder="2026-11-26", finished_at="2026-11-30T03:19:00+00:00", photo_count=400)
    now = datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc)

    def setUp(self):
        from flask import Flask
        import mobile
        import photo_cull as pc

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "ingest-status.json"
        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=None, anno=None, pc=pc, cache_dir=root, static_dir=root,
            state_dir=root / "mobile", inbox=root / "inbox", check_mount=False))
        self.client = app.test_client()
        clock = self.enterContext(patch("mobile.datetime", wraps=datetime))
        clock.now.return_value = self.now
        self.clock = clock

    def get(self, **kwargs):
        return self.client.get("/m/api/ingest-status", **kwargs)

    def save_running(self):
        status = dict(self.idle, state="running", folder="2026-11-30", step="faces",
                      step_number=4, step_total=10, done=120, total=400, last=self.last,
                      started_at=(self.now - timedelta(minutes=5)).isoformat(), updated_at=self.now.isoformat())
        self.path.write_text(json.dumps(status))
        return status

    def test_contract_ingest_status_running(self):
        status = self.save_running()
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), status)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertEqual(self.get(headers={"If-None-Match": response.headers["ETag"]}).status_code, 304)

    def test_contract_ingest_status_stalled_invalidates_the_running_etag(self):
        status = self.save_running()
        running = self.get()
        self.clock.now.return_value = self.now + timedelta(minutes=21)
        response = self.get(headers={"If-None-Match": running.headers["ETag"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), dict(status, state="stalled"))
        self.assertNotEqual(response.headers["ETag"], running.headers["ETag"])

    def test_contract_ingest_status_idle(self):
        status = dict(self.idle, last=self.last, updated_at=self.now.isoformat())
        self.path.write_text(json.dumps(status))
        self.assertEqual(self.get().get_json(), status)

    def test_contract_ingest_status_waiting_copy(self):
        status = dict(self.idle, state="waiting_copy", folder="2026-11-30", last=self.last,
                      updated_at=(self.now - timedelta(hours=1)).isoformat())
        self.path.write_text(json.dumps(status))
        self.assertEqual(self.get().get_json(), status)

    def test_contract_ingest_status_missing(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), self.idle)

    def test_contract_ingest_status_unreadable(self):
        self.path.write_text("{")
        self.assertEqual(self.get().get_json(), self.idle)


class HealthFixture(unittest.TestCase):
    """A blueprint over a small temp DB, a temp ingest log and a temp known-unreadable list, so the
    real snapshot's counts don't matter."""
    LIB = "/mnt/passport/Pictures"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "t.db"
        self.known = self.dir / "known-unreadable.txt"
        self.log = self.dir / "ingest.log"
        self.n = 0

    def add(self, folder, *, n=1, status="error", size=100, cls="model", attempts=1, msg="Server disconnected"):
        """n rows under LIB/<folder>; returns their paths."""
        import photo_cull as pc
        con = pc.connect(self.db)
        paths = []
        for _ in range(n):
            self.n += 1
            path = f"{self.LIB}/{folder}/IMG_{self.n:05d}.ARW"
            con.execute("INSERT INTO images(path, filename, size, status, attempts, error_class, error_msg, processed_at) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (path, Path(path).name, size, status, attempts, cls if status == "error" else None,
                         msg if status == "error" else None, "2026-01-01T00:00:00+00:00"))
            paths.append(path)
        con.commit()
        con.close()
        return paths

    def health(self):
        from flask import Flask
        import mobile
        import photo_cull as pc
        if not self.db.exists():
            pc.connect(self.db).close()

        def db_ro():
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            return con

        (self.dir / "static").mkdir(exist_ok=True)
        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=db_ro, anno=lambda: sqlite3.connect(self.dir / "annotations.db"), pc=pc, cache_dir=self.dir,
            static_dir=self.dir / "static", state_dir=self.dir / "state", inbox=self.dir / "inbox",
            check_mount=False, ingest_log=self.log, known_unreadable=self.known,
            ollama_url="http://127.0.0.1:9"))
        return app.test_client().get("/m/api/pipeline-health").get_json()

    def alert(self, d, suffix):
        found = [a for a in d["alerts"] if a["title"].endswith(suffix)]
        return found[0] if found else None


class PipelineHealthRawDamage(HealthFixture):
    def test_damaged_raw_is_reported_until_acknowledged(self):
        damaged, healthy, _, jpeg, pano = self.add("2024/2024-04-14", n=5, status="ok")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE images SET raw_check='damaged', raw_check_msg=? WHERE path=?",
                         ("data corrupted at 123", damaged))
            conn.execute("UPDATE images SET raw_check='ok' WHERE path=?", (healthy,))
            conn.execute("UPDATE images SET path=? WHERE path=?", (str(Path(jpeg).with_suffix(".jpg")), jpeg))
            conn.execute("UPDATE images SET path=?, raw_check='unsupported' WHERE path=?",
                         (str(Path(pano).with_name("IMG_6590-Pano.dng")), pano))

        data = self.health()
        alert = self.alert(data, "only the preview survives")
        self.assertEqual(alert["title"], "1 original damaged: only the preview survives")
        self.assertEqual(alert["level"], "warn")
        self.assertIn("1 in 2024-04-14", alert["detail"])
        self.assertIn(Path(damaged).name, alert["detail"])
        self.assertIn("Lightroom", alert["detail"])
        self.assertIn("NAME-2.CR3", alert["fix"])
        self.assertIsNone(self.alert(data, "can't be read"))
        index = data["index"]
        self.assertEqual(index["ok"], 5)
        self.assertEqual(index["raw_unsupported"], 1)
        self.assertEqual(index["raw_unchecked"], 1)
        self.assertEqual((index["raw_damaged"], index["acknowledged_raw_damaged"]), (1, 0))
        self.assertEqual(index["raw_damaged_files"], [{"path": damaged, "size": 100,
                                                       "error": "data corrupted at 123"}])

        self.known.write_text(f"{damaged}\n")
        data = self.health()
        self.assertIsNone(self.alert(data, "only the preview survives"))
        index = data["index"]
        self.assertEqual(index["raw_unsupported"], 1)
        self.assertEqual((index["raw_damaged"], index["acknowledged_raw_damaged"]), (0, 1))
        self.assertEqual(index["raw_damaged_files"], [])


class PipelineHealthFailures(HealthFixture):
    """The two alerts for photos that failed to tag: still waiting for a retry, and originals that
    can't be read. A small temp DB with an error row of each kind."""

    def seed(self):
        self.add("2026/2026-09-29", n=3, cls="model", attempts=1)
        self.add("2026/2026-09-29", n=2, cls="timeout", attempts=2)
        self.add("2026/2026-06-27", n=2, cls="io", attempts=3, msg="Input/output error")
        self.add("2024/2024-04-14", n=3, cls="io", size=0, msg="Input/output error")       # as ingested in August
        self.add("2024/2024-04-14", n=1, cls="empty", size=0, msg="The file on the NAS is empty (0 bytes)")
        self.add("2024/2024-12-25", n=1, cls="io", attempts=4, msg="broken data stream")  # out of tries
        acked = self.add("2025/2025-01-01", n=1, cls="io", size=0)[0]       # the one Danny listed
        self.add("2026/2026-10-01", n=4, status="ok", attempts=1)
        self.known.write_text(f"{acked}\n")
        return acked

    def test_a_retry_alert_and_a_cant_be_read_alert(self):
        self.seed()
        d = self.health()
        wait = self.alert(d, "waiting for a retry")
        self.assertEqual(wait["title"], "7 photos waiting for a retry")
        self.assertEqual(wait["level"], "warn")
        self.assertIn("5 in 2026-09-29 and 2 in 2026-06-27", wait["detail"])
        self.assertIn("Causes: model (3), timeout (2), io (2)", wait["detail"])
        self.assertIn("every 15 minutes", wait["fix"])
        self.assertIn("up to 4 tries", wait["fix"])
        self.assertIn("cd ~/photo-culling && ./venv/bin/python photo_cull.py run <folder> "
                      "--db trial_out/trial.db --retry-failed", wait["fix"])
        bad = self.alert(d, "can't be read")
        self.assertEqual(bad["title"], "5 originals can't be read")
        self.assertEqual(bad["level"], "warn")
        self.assertIn("4 in 2024-04-14 and 1 in 2024-12-25", bad["detail"])
        self.assertRegex(bad["detail"], r"IMG_\d{5}\.ARW")                      # a few file names
        self.assertIn("another copy", bad["fix"])
        self.assertIn("camera card", bad["fix"])
        self.assertIn("~/photo-culling/trial_out/known-unreadable.txt", bad["fix"])
        self.assertIn(d["status"], ("warn", "bad"))

    def test_index_block(self):
        acked = self.seed()
        idx = self.health()["index"]
        self.assertEqual(idx["retrying"], 7)
        self.assertEqual(idx["unreadable"], 5)
        self.assertEqual(idx["acknowledged_unreadable"], 1)
        self.assertEqual(idx["caption_errors"], 13)                             # every error row, as before
        self.assertEqual(len(idx["unreadable_files"]), 5)
        first = idx["unreadable_files"][0]
        self.assertEqual(set(first), {"path", "size", "error"})
        self.assertEqual(first["path"], f"{self.LIB}/2024/2024-04-14/IMG_00008.ARW")   # sorted by path
        self.assertEqual((first["size"], first["error"]), (0, "Input/output error"))
        self.assertNotIn(acked, [f["path"] for f in idx["unreadable_files"]])
        self.assertEqual(idx["ok"], 4)

    def test_known_unreadable_file_format(self):
        paths = self.add("2024/2024-04-14", n=5, cls="io", size=0)
        self.known.write_text("\n".join([
            "# the 14 April 2024 shoot, accepted as lost",
            "",
            f"  {paths[0]}  ",                            # spaces around a path
            f"{paths[1]} # card was reformatted",          # a trailing comment
            f"#{paths[2]}",                                # commented out: still reported
            "/some/other/file.ARW"]))                      # not in the DB: ignored
        d = self.health()
        self.assertEqual(d["index"]["acknowledged_unreadable"], 2)
        self.assertEqual(d["index"]["unreadable"], 3)
        self.assertEqual(self.alert(d, "can't be read")["title"], "3 originals can't be read")

    def test_a_missing_list_means_nothing_is_acknowledged(self):
        self.add("2024/2024-04-14", n=2, cls="io", size=0)
        self.assertFalse(self.known.exists())
        d = self.health()
        self.assertEqual(d["index"]["acknowledged_unreadable"], 0)
        self.assertEqual(d["index"]["unreadable"], 2)

    def test_listing_every_unreadable_file_silences_the_alert(self):
        paths = self.add("2024/2024-04-14", n=3, cls="io", size=0)
        self.known.write_text("\n".join(paths))
        d = self.health()
        self.assertIsNone(self.alert(d, "can't be read"))
        self.assertEqual((d["index"]["unreadable"], d["index"]["acknowledged_unreadable"]), (0, 3))
        self.assertEqual(d["index"]["unreadable_files"], [])

    def test_unreadable_files_is_capped_at_100_but_the_count_is_not(self):
        self.add("2024/2024-04-14", n=130, cls="io", size=0)
        idx = self.health()["index"]
        self.assertEqual(idx["unreadable"], 130)
        self.assertEqual(len(idx["unreadable_files"]), 100)

    def test_one_photo_reads_in_the_singular(self):
        self.add("2026/2026-09-29", n=1)
        self.add("2024/2024-04-14", n=1, cls="empty", size=0)
        d = self.health()
        self.assertEqual(self.alert(d, "waiting for a retry")["title"], "1 photo waiting for a retry")
        self.assertEqual(self.alert(d, "can't be read")["title"], "1 original can't be read")

    def test_rows_with_missing_attempts_or_class_are_still_retried(self):
        paths = self.add("2026/2026-09-29", n=2)
        import photo_cull as pc
        con = pc.connect(self.db)
        con.execute("UPDATE images SET attempts=NULL WHERE path=?", (paths[0],))
        con.execute("UPDATE images SET error_class=NULL WHERE path=?", (paths[1],))
        con.commit()
        con.close()
        d = self.health()
        self.assertEqual((d["index"]["retrying"], d["index"]["unreadable"]), (2, 0))
        self.assertIn("unknown (1)", self.alert(d, "waiting for a retry")["detail"])

    def test_the_retry_limit_comes_from_photo_cull(self):
        import photo_cull as pc
        self.add("2026/2026-09-29", n=1, attempts=pc.MAX_ATTEMPTS - 1)
        self.add("2026/2026-09-29", n=1, attempts=pc.MAX_ATTEMPTS)
        idx = self.health()["index"]
        self.assertEqual((idx["retrying"], idx["unreadable"]), (1, 1))

    def test_nothing_failed_nothing_alerted(self):
        self.add("2026/2026-10-01", n=3, status="ok")
        d = self.health()
        self.assertIsNone(self.alert(d, "waiting for a retry"))
        self.assertIsNone(self.alert(d, "can't be read"))
        idx = d["index"]
        self.assertEqual((idx["retrying"], idx["unreadable"], idx["acknowledged_unreadable"], idx["unreadable_files"]),
                         (0, 0, 0, []))
        self.assertEqual(idx["caption_errors"], 0)


class PipelineHealthFaces(HealthFixture):
    """The faces step's alerts: ok photos with no faces_checked row at the current face version, and
    the face model missing. The model folder is faked, so the real models/ doesn't matter."""

    def models(self, present=True):
        import photo_cull as pc
        d = Path(tempfile.mkdtemp(dir=self.dir))
        if present:
            (d / "detection").mkdir()
            (d / "detection" / "model.onnx").write_bytes(b"")
        p = patch.object(pc, "FACE_DIR", d)
        p.start()
        self.addCleanup(p.stop)

    def check(self, paths, version=None):
        import photo_cull as pc
        con = pc.connect(self.db)
        con.executemany("INSERT INTO faces_checked(path, face_version, faces, checked_at) VALUES(?,?,0,'t')",
                        [(p, version or pc.FACE_VERSION) for p in paths])
        con.commit()
        con.close()

    def test_photos_not_checked_for_faces_are_counted(self):
        self.models()
        paths = self.add("2026/2026-10-01", n=3, status="ok")
        self.check(paths[:1])
        a = self.alert(self.health(), "not checked for faces")
        self.assertEqual((a["level"], a["title"]), ("warn", "2 photos not checked for faces"))
        self.assertIn("won't show under People", a["detail"])
        self.assertIn("photo_cull.py faces --db trial_out/trial.db", a["fix"])

    def test_every_photo_checked_means_no_alert(self):
        self.models()
        self.check(self.add("2026/2026-10-01", n=3, status="ok"))
        self.assertIsNone(self.alert(self.health(), "not checked for faces"))

    def test_a_check_by_another_face_version_does_not_count(self):
        self.models()
        self.check(self.add("2026/2026-10-01", n=2, status="ok"), version="old-model")
        self.assertEqual(self.alert(self.health(), "not checked for faces")["title"], "2 photos not checked for faces")

    def test_photos_that_did_not_tag_and_ones_from_the_last_half_hour_are_not_counted(self):
        import photo_cull as pc
        from datetime import datetime, timezone
        self.models()
        self.add("2026/2026-10-01", n=2, status="error")
        con = pc.connect(self.db)
        con.execute("INSERT INTO images(path, filename, status, processed_at) VALUES('/x/new.ARW', 'new.ARW', 'ok', ?)",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
        con.commit()
        con.close()
        self.assertIsNone(self.alert(self.health(), "not checked for faces"))

    def test_a_missing_face_model_is_its_own_alert(self):
        self.models(present=False)
        self.add("2026/2026-10-01", n=2, status="ok")
        d = self.health()
        a = self.alert(d, "Face model missing")
        self.assertEqual(a["level"], "warn")
        self.assertIn("huggingface.co/immich-app/buffalo_l", a["fix"])
        self.assertIsNone(self.alert(d, "not checked for faces"))     # the count waits for the model

    def test_a_faces_failure_in_the_log_is_resolved_once_the_photos_are_checked(self):
        from datetime import datetime
        self.models()
        paths = self.add("2026/2026-10-01", n=2, status="ok")
        at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.log.write_text("first line is skipped as a possible partial line\n"
                            f"[{at}] faces FAILED for /x/2026/2026-10-01 (non-fatal, continuing)\n")
        self.assertEqual([(r["step"], r["resolved"]) for r in self.health()["recent"]], [("faces", False)])
        self.check(paths)
        self.assertEqual([(r["step"], r["resolved"]) for r in self.health()["recent"]], [("faces", True)])


class PipelineHealthPeople(HealthFixture):
    """The People alerts: faces at the current version that were never grouped, or grouped over a day
    before the newest one was found. The fix is `faces-group`."""
    FIX = "photo_cull.py faces-group --db trial_out/trial.db"

    def faces(self, n=3, at="2026-03-02T12:00:00+00:00", version=None):
        import photo_cull as pc
        con = pc.connect(self.db)
        con.executemany("INSERT INTO faces(path, face_version, created_at) VALUES(?,?,?)",
                        [(f"/x/{i}.ARW", version or pc.FACE_VERSION, at) for i in range(n)])
        con.commit()
        con.close()

    def grouped(self, at):
        import photo_cull as pc
        con = pc.connect(self.db)
        con.execute("INSERT OR REPLACE INTO face_groups_meta(k, v) VALUES('computed_at', ?)", (at,))
        con.commit()
        con.close()

    def title(self):
        found = [a for a in self.health()["alerts"] if "people" in a["title"].lower()]
        return found[0] if found else None

    def test_faces_never_grouped(self):
        self.faces(3)
        a = self.title()
        self.assertEqual((a["level"], a["title"]), ("warn", "Faces not grouped into people yet"))
        self.assertIn("3 faces", a["detail"])
        self.assertIn(self.FIX, a["fix"])

    def test_faces_grouped_recently_are_fine(self):
        self.faces(3, at="2026-03-02T12:00:00+00:00")
        self.grouped("2026-03-02T09:00:00.123456+00:00")           # newer faces, but under a day behind
        self.assertIsNone(self.title())
        self.grouped("2026-03-03T00:00:00.000000+00:00")
        self.assertIsNone(self.title())

    def test_a_grouping_over_a_day_older_than_the_newest_face(self):
        self.faces(3, at="2026-03-05T12:00:00+00:00")
        self.grouped("2026-03-02T09:00:00.123456+00:00")
        a = self.title()
        self.assertEqual((a["level"], a["title"]), ("warn", "People grouping is out of date"))
        self.assertIn("2026-03-05", a["detail"])
        self.assertIn("2026-03-02", a["detail"])
        self.assertIn(self.FIX, a["fix"])

    def test_no_faces_and_faces_of_another_version_need_no_grouping(self):
        self.assertIsNone(self.title())
        self.faces(3, version="old-model")
        self.assertIsNone(self.title())

    def test_a_database_that_has_no_grouping_table_yet_counts_as_never_grouped(self):
        import photo_cull as pc
        self.faces(2)
        con = pc.connect(self.db)
        con.execute("DROP TABLE face_groups_meta")
        con.commit()
        con.close()
        self.assertEqual(self.title()["title"], "Faces not grouped into people yet")

    def test_a_faces_group_failure_in_the_log_is_resolved_once_the_faces_are_grouped(self):
        from datetime import datetime
        self.faces(2)
        at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.log.write_text("first line is skipped as a possible partial line\n"
                            f"[{at}] faces-group FAILED for /x/2026/2026-10-01 (non-fatal, continuing)\n")
        self.assertEqual([(r["step"], r["resolved"]) for r in self.health()["recent"]], [("faces-group", False)])
        self.grouped("2026-03-02T13:00:00.000000+00:00")
        self.assertEqual([(r["step"], r["resolved"]) for r in self.health()["recent"]], [("faces-group", True)])


class PeopleContract(unittest.TestCase):
    """The shapes review/API.md promises for People, on a made-up library (review/tests/people_world.py):
    no real photo or person, and it runs without trial.db."""
    assert_shape = MobileApi.assert_shape
    PHOTO = MobileApi.PHOTO
    H = {"X-Culling-Bay": "1"}
    PERSON = {"id": int, "name": str, "photos": int, "faces": int, "cover": (int, None), "suggestions": int,
              "doubts": int}
    GROUP = {"key": int, "faces": int, "photos": int, "days": int, "cover": int}

    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.group()
        self.c = self.w.client()

    def get(self, url, status=200):
        r = self.c.get("/m/api" + url)
        self.assertEqual(r.status_code, status, url)
        return r.get_json()

    def post(self, url, body, status=200):
        r = self.c.post("/m/api" + url, json=body, headers=self.H)
        self.assertEqual(r.status_code, status, f"{url} {body}: {r.get_json()}")
        return r.get_json()

    def name(self, who, person):
        return self.post("/people", {"name": who, "group": min(self.w.ids(person))}, 201)

    def error(self, body, where):
        self.assert_shape(body, {"error": str}, where)

    def test_contract_people_list(self):
        alex = self.name("Alex", "alex")
        self.name("Sam", "sam")
        body = self.get("/people")
        self.assert_shape(body, {"people": list, "groups": list, "faces_checked": int, "photos_ok": int}, "People")
        self.assertEqual([p["name"] for p in body["people"]], ["Alex", "Sam"])           # most photos first
        for p in body["people"]:
            self.assert_shape(p, self.PERSON, "Person")
        self.assertEqual(len(body["groups"]), 1)
        for g in body["groups"]:
            self.assert_shape(g, self.GROUP, "Group")
            self.assertNotIn("maybe", g)                                                  # absent when there is none
        self.assert_shape(alex, self.PERSON, "Person (201)")

    def test_contract_people_list_before_any_grouping(self):
        w = World()
        self.addCleanup(w.close)
        r = w.client().get("/m/api/people")
        self.assertEqual(r.status_code, 200)
        self.assert_shape(r.get_json(), {"people": list, "groups": list, "faces_checked": int, "photos_ok": int}, "People")
        self.assertEqual((r.get_json()["people"], r.get_json()["groups"]), ([], []))

    def test_contract_person_and_group_photos(self):
        alex = self.name("Alex", "alex")
        body = self.get(f"/people/{alex['id']}")
        self.assert_shape(body, {"id": int, "name": str, "total": int, "photos": list}, "PersonPhotos")
        self.assertGreater(len(body["photos"]), 0)
        for p in body["photos"]:
            self.assert_shape(p, self.PHOTO, "Photo")
        group = self.get(f"/people/group/{min(self.w.ids('sam'))}")
        self.assert_shape(group, {"key": int, "total": int, "photos": list}, "GroupPhotos")
        for p in group["photos"]:
            self.assert_shape(p, self.PHOTO, "Photo")
        self.error(self.get("/people/9999", 404), "unknown person")
        self.error(self.get("/people/group/9999", 404), "unknown group")

    def test_contract_person_faces_and_suggestions(self):
        alex = self.name("Alex", "alex")
        faces = self.get(f"/people/{alex['id']}/faces?offset=1&limit=4")
        self.assert_shape(faces, {"total": int, "faces": list}, "PersonFaces")
        self.assertEqual((faces["total"], len(faces["faces"])), (18, 4))
        for f in faces["faces"]:
            self.assert_shape(f, {"id": int, "photo": int, "how": str}, "PersonFace")
            self.assertIn(f["how"], ("confirmed", "auto"))
        mine = self.w.add_lookalikes("alex", 4, "2026/2026-01-06")
        self.w.add_group(mine)
        sug = self.get(f"/people/{alex['id']}/suggestions")
        self.assert_shape(sug, {"faces": list, "groups": list}, "Suggestions")
        self.assertEqual(sorted(f["id"] for f in sug["faces"]), sorted(mine))
        for f in sug["faces"]:
            self.assert_shape(f, {"id": int, "photo": int, "sim": float}, "SuggestedFace")
        (g,) = sug["groups"]
        self.assert_shape(g, self.GROUP, "Group")
        self.assert_shape(g["maybe"], {"id": int, "name": str}, "Group.maybe")
        self.assertEqual(g["maybe"]["id"], alex["id"])
        self.assertEqual(self.get("/people")["people"][0]["suggestions"], 4)
        doubts = self.get(f"/people/{alex['id']}/doubts")
        self.assertEqual(doubts, {"faces": [], "groups": []})              # every face of hers is one Danny named
        for url in ("/people/9999/faces", "/people/9999/suggestions", "/people/9999/doubts"):
            self.error(self.get(url, 404), url)
        self.error(self.get(f"/people/{alex['id']}/faces?limit=0", 400), "bad limit")

    def test_contract_doubts(self):
        alex = self.name("Alex", "alex")
        mine = self.w.add_lookalikes("alex", 3, "2026/2026-01-06")        # about 0.45 like her: under 0.55
        con = sqlite3.connect(self.w.db)
        try:
            groups = {}
            for face, grp in con.execute("SELECT face_id, grp FROM face_groups WHERE grp IS NOT NULL"):
                groups.setdefault(grp, []).append(face)
        finally:
            con.close()
        groups[min(self.w.ids("alex"))] += mine                              # ... but in her group: filed, and doubted
        self.w.write_groups(groups)
        doubts = self.get(f"/people/{alex['id']}/doubts")
        self.assert_shape(doubts, {"faces": list, "groups": list}, "Doubts")
        self.assertEqual((sorted(f["id"] for f in doubts["faces"]), doubts["groups"]), (sorted(mine), []))
        for f in doubts["faces"]:
            self.assert_shape(f, {"id": int, "photo": int, "sim": float}, "DoubtedFace")
            self.assertLess(f["sim"], 0.55)
        self.assertEqual([f["sim"] for f in doubts["faces"]], sorted(f["sim"] for f in doubts["faces"]))
        person = next(p for p in self.get("/people")["people"] if p["id"] == alex["id"])
        self.assert_shape(person, self.PERSON, "Person")
        self.assertEqual(person["doubts"], 3)

    def test_contract_photo_faces(self):
        self.name("Alex", "alex")
        face = self.w.ids("alex")[0]
        photo = next(f["photo"] for f in self.w.faces if f["id"] == face)
        body = self.get(f"/photo/{photo}/faces")
        self.assert_shape(body, {"faces": list}, "PhotoFaces")
        (f,) = body["faces"]
        self.assert_shape(f, {"id": int, "box": list, "how": str}, "PhotoFace")
        self.assertTrue(len(f["box"]) == 4 and all(isinstance(v, float) and 0 <= v <= 1 for v in f["box"]))
        self.assert_shape(f["person"], {"id": int, "name": str}, "PhotoFace.person")
        self.assertEqual(f["how"], "confirmed")
        other = next(x["photo"] for x in self.w.faces if x["person"] == "robin")
        (g,) = self.get(f"/photo/{other}/faces")["faces"]
        self.assertEqual((g["how"], "person" in g), ("none", False))
        self.error(self.get("/photo/99999999/faces", 404), "unknown photo")

    def test_contract_face_picture(self):
        from io import BytesIO
        from PIL import Image
        face = self.w.ids("alex")[0]
        for s, edge in (("small", 160), ("large", 480)):
            r = self.c.get(f"/m/api/face/{face}?s={s}")
            self.assertEqual((r.status_code, r.mimetype), (200, "image/jpeg"))
            self.assertEqual(Image.open(BytesIO(r.data)).size, (edge, edge))
            self.assertIn("max-age=86400", r.headers["Cache-Control"])
        self.error(self.get("/face/99999999", 404), "unknown face")

    def test_contract_people_writes(self):
        alex = self.name("Alex", "alex")
        sam = self.name("Sam", "sam")
        face = self.w.ids("alex")[0]
        for body, where in ((self.post(f"/people/{alex['id']}", {"name": "Alexandra", "cover": face}), "rename"),
                            (self.post(f"/people/{alex['id']}/add", {"faces": [self.w.ids("casey")[0]]}), "add"),
                            (self.post(f"/people/{alex['id']}/review", {"yes": [], "no": [self.w.ids("casey")[0]]}), "review"),
                            (self.post("/faces", {"faces": [face], "action": "not", "person": alex["id"]}), "not"),
                            (self.post("/faces", {"faces": [face], "action": "move", "person": sam["id"]}), "move"),
                            (self.post(f"/people/{sam['id']}/merge", {"into": alex["id"]}), "merge")):
            self.assert_shape(body, self.PERSON, f"{where} -> Person")
        self.assertEqual(body["id"], alex["id"])                                           # merge answers with `into`
        self.assertEqual(self.post("/faces", {"faces": [face], "action": "ignore"}), {"ok": True})
        self.assertEqual(self.post(f"/people/group/{min(self.w.ids('robin'))}/hide", {}), {"ok": True})
        self.assertEqual(self.post(f"/people/{alex['id']}/delete", {}), {"ok": True})

    def test_contract_people_write_errors(self):
        alex = self.name("Alex", "alex")
        taken = self.post("/people", {"name": "alex", "group": min(self.w.ids("sam"))}, 409)
        self.assert_shape(taken, {"error": str, "person": dict}, "409")
        self.assert_shape(taken["person"], self.PERSON, "409.person")
        self.assertEqual(taken["person"], alex)
        for url, body, status in (("/people", {"name": "", "group": 1}, 400), ("/people", {"name": "Z"}, 400),
                                  ("/people", {"name": "Z", "group": 12345678}, 404),
                                  ("/people", {"name": "Z", "faces": [12345678]}, 404),
                                  ("/people/9999", {"name": "Z"}, 404), ("/people/9999/delete", {}, 404),
                                  (f"/people/{alex['id']}/merge", {"into": alex["id"]}, 400),
                                  (f"/people/{alex['id']}/merge", {"into": 9999}, 404),
                                  ("/faces", {"faces": [], "action": "ignore"}, 400),
                                  ("/faces", {"faces": [self.w.ids("alex")[0]], "action": "bogus"}, 400),
                                  ("/people/group/9999/hide", {}, 404)):
            self.error(self.post(url, body, status), f"{url} {body}")
        r = self.c.post("/m/api/people", json={"name": "Z", "group": 1})
        self.assertEqual(r.status_code, 403)                                               # no X-Culling-Bay header

    def test_every_people_route_is_in_api_md(self):
        import re
        doc = (ROOT / "review" / "API.md").read_text()
        rules = [r for r in self.w.app.url_map.iter_rules() if re.search(r"/api/(people|faces?|photo/<int:rowid>/faces)", r.rule)]
        self.assertGreaterEqual(len(rules), 15)
        for r in rules:
            path = re.sub(r"<int:key>", "<key>", re.sub(r"<int:(?!key)\w+>", "<id>", r.rule))
            self.assertTrue(path in doc, f"{r.rule} is not in review/API.md")


class PipelineHealthWatcher(HealthFixture):
    """The ingest log: is the watcher alive, and which of its lines count as failures."""

    def write_log(self, lines, age_hours=None):
        """Lines as (hours ago, text). The file's own time is set to the newest line's, unless
        age_hours says otherwise (a run that is still writing)."""
        from datetime import datetime, timedelta
        now = datetime.now().astimezone()
        out = ["first line is skipped as a possible partial line"]
        for hours, text in lines:
            out.append(f"[{(now - timedelta(hours=hours)).isoformat(timespec='seconds')}] {text}")
        self.log.write_text("\n".join(out) + "\n")
        newest = min(h for h, _ in lines) if lines else 0
        t = time.time() - 3600 * (newest if age_hours is None else age_hours)
        os.utime(self.log, (t, t))

    def test_an_old_log_means_the_watcher_has_stopped(self):
        self.write_log([(7, "poll: 394 folders, 0 changed, 0 processed, 22s"), (5.2, "processing /x/2026/2026-10-01")])
        d = self.health()
        a = self.alert(d, "hours")
        self.assertEqual(a["title"], "Ingest watcher hasn't run for 5 hours")
        self.assertEqual(a["level"], "bad")
        self.assertEqual(d["status"], "bad")
        self.assertIn("ingest_watch.log", a["fix"])
        self.assertIn("photo-cull-ingest.timer", a["fix"])

    def test_the_hourly_heartbeat_keeps_it_quiet(self):
        self.write_log([(9, "done: /x/2026/2026-10-01 -> /inbox/pending.tsv"),
                        (1.2, "poll: 394 folders, 0 changed, 0 processed, 3s")])
        d = self.health()
        self.assertIsNone(self.alert(d, "hours"))

    def test_just_under_two_hours_is_fine_and_just_over_is_not(self):
        self.write_log([(1.9, "poll: 394 folders, 0 changed, 0 processed, 3s")])
        self.assertIsNone(self.alert(self.health(), "hours"))
        self.write_log([(2.1, "poll: 394 folders, 0 changed, 0 processed, 3s")])
        self.assertEqual(self.alert(self.health(), "hours")["title"], "Ingest watcher hasn't run for 2 hours")

    def test_no_log_no_alert(self):
        self.assertFalse(self.log.exists())
        d = self.health()
        self.assertIsNone(self.alert(d, "hours"))
        self.assertIsNone(d["last_poll"])

    def test_a_long_run_still_writing_the_log_is_alive(self):
        # A backlog run writes a line per photo but no timestamped line for hours.
        self.write_log([(6, "processing /x/2026/2026-10-01")], age_hours=0.01)
        self.assertIsNone(self.alert(self.health(), "hours"))

    def test_last_poll_is_the_newest_timestamped_line(self):
        from datetime import datetime, timedelta
        self.write_log([(3, "poll: 394 folders, 0 changed, 0 processed, 3s"), (0.5, "done: /x/2026/2026-10-01 -> /i/p.tsv")])
        d = self.health()
        got = datetime.fromisoformat(d["last_poll"])
        self.assertLess(abs((datetime.now().astimezone() - timedelta(hours=0.5) - got).total_seconds()), 5)
        self.assertEqual(d["last_ingest"]["shoot"], "2026-10-01")

    def test_poll_and_retry_lines_are_not_failures(self):
        self.write_log([
            (3, "run deferred: Ollama not answering"),
            (2.5, "retry pending for /x/2026/2026-09-29: 35 photos"),
            (2, "poll: 394 folders, 1 changed, 1 processed, 40s"),
            (1.5, "poll: 5 folders, 0 changed, 0 processed, 1s FAILED"),     # never a failure, whatever it says
            (1, "marker upgraded for /x/2026/2026-02-02 (nothing changed since it was finished)")])
        d = self.health()
        self.assertEqual(d["recent"], [])
        titles = [a["title"] for a in d["alerts"]]
        self.assertFalse([t for t in titles if t.startswith("Ingest")], titles)

    def test_real_failures_still_count(self):
        self.write_log([(3, "export FAILED for /x/2026/2026-10-01 -- leaving unmarked, will retry next poll"),
                        (0.2, "poll: 394 folders, 1 changed, 1 processed, 40s")])
        d = self.health()
        self.assertEqual([r["step"] for r in d["recent"]], ["export"])
        self.assertIn("Ingest export failing", [a["title"] for a in d["alerts"]])


class PipelineHealthMisplaced(HealthFixture):
    """Photos outside YYYY/YYYY-MM-DD/<file> (e.g. a nested 2026/2026/2026-12-05 import) raise
    a pipeline-health alert; standard folders and the legacy 2022/PNGs folder do not."""

    def test_standard_and_legacy_folders_are_clean(self):
        self.add("2026/2026-10-01", n=2, status="ok")
        self.add("2022/PNGs", n=2, status="ok")
        d = self.health()
        self.assertIsNone(self.alert(d, "in wrong folder"))

    def test_nested_or_mismatched_folders_alert(self):
        self.add("2026/2026/2026-12-05", n=3, status="ok")
        self.add("2025/2026-12-05", n=1, status="ok")
        d = self.health()
        a = self.alert(d, "in wrong folder")
        self.assertIsNotNone(a)
        self.assertEqual(a["level"], "warn")
        self.assertEqual(a["title"], "4 photos in wrong folder")
        self.assertIn("3 in 2026/2026/2026-12-05", a["detail"])
        self.assertIn("1 in 2025/2026-12-05", a["detail"])
        self.assertTrue(a["fix"])


class PanoramaConfirmation(unittest.TestCase):
    def setUp(self):
        self.world = World(days={})
        self.addCleanup(self.world.close)
        ids = []
        for index, phash in enumerate(("0" * 16, "f" * 16, "0" * 16)):
            row, _ = self.world.photo(DAY, ts=1_700_000_000 + index)
            self.world.con.execute("UPDATE images SET phash=?, camera='test' WHERE rowid=?", (phash, row))
            ids.append(row)
        self.world.commit()
        self.pano_key = ",".join(map(str, ids))
        self.cache = self.world.dir / "state" / "pano.json"
        self.pc = FakePC()
        self.client = self.world.client(pc_module=self.pc)

    def stack_kind(self):
        response = self.client.get(f"/m/api/day/{DAY}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()["stacks"][0]["kind"]

    def test_pano_retries_after_source_storage_recovers(self):
        self.pc.load_error = OSError(errno.EIO, "photo storage temporarily unavailable")
        self.assertEqual(self.stack_kind(), "burst")
        self.assertFalse(self.cache.exists())

        self.pc.load_error = None
        with patch("stacks.pano_confirmed", return_value=True) as confirm:
            self.assertEqual(self.stack_kind(), "pano")
            self.assertEqual(self.stack_kind(), "pano")
            confirm.assert_called_once()

    def test_pano_ignores_legacy_negatives_but_keeps_conclusive_results(self):
        other_key = "100,101,102"
        self.cache.write_text(json.dumps({self.pano_key: False, other_key: True}))
        with patch("stacks.pano_confirmed", return_value=False) as confirm:
            self.assertEqual(self.stack_kind(), "burst")
            self.assertEqual(self.stack_kind(), "burst")
            confirm.assert_called_once()
        self.assertEqual(json.loads(self.cache.read_text())["results"], {
            self.pano_key: False,
            other_key: True,
        })

    def test_pano_source_read_does_not_block_an_unrelated_decision(self):
        other_day = "2026/2026-10-02"
        other_frame, _ = self.world.photo(other_day)
        self.world.commit()
        entered, release = threading.Event(), threading.Event()
        load = self.pc.load_source

        def stall(path):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("simulated photo storage read was not released")
            return load(path)

        with patch.object(self.pc, "load_source", side_effect=stall), ThreadPoolExecutor(max_workers=2) as pool:
            opening = pool.submit(self.stack_kind)
            try:
                self.assertTrue(entered.wait(2))
                deciding = pool.submit(lambda: self.world.app.test_client().post(
                    "/m/api/decide", headers={"X-Culling-Bay": "1"}, json={
                        "day": other_day, "action_id": "during-pano-check", "changes": [
                            {"id": other_frame, "flag": "pick", "via": "card"}]}))
                self.assertEqual(deciding.result(timeout=2).status_code, 200)
            finally:
                release.set()
            self.assertEqual(opening.result(timeout=2), "burst")


@unittest.skipUnless(TRIAL_DB.exists(), "needs trial_out/trial.db")
class PressPanos(unittest.TestCase):
    """The 29 Sep 2026 beach panorama was shot press by press (DSC04906..DSC04912, each its own
    press) and showed as seven single cards. The day now has it as one pano stack, measured from
    this PC's thumbnails (review/cache, read only here) and remembered in pano_steps.json."""
    DAY = "2026/2026-09-29"

    def setUp(self):
        from flask import Flask
        import mobile
        import photo_cull as pc
        import previews
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        cache = ROOT / "review" / "cache"
        con = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
        try:
            paths = [r[0] for r in con.execute(
                "SELECT path FROM images WHERE path LIKE ? AND filename BETWEEN 'DSC04906' AND 'DSC04913'",
                (f"%/{self.DAY}/%",))]
        finally:
            con.close()
        if len(paths) < 7 or not all(previews.preview_path(cache, p, 320).exists() for p in paths):
            self.skipTest("needs the 29 Sep thumbnails in review/cache")

        def db_ro():
            c = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            return c

        (tmp / "static").mkdir()
        (tmp / "inbox").mkdir()
        self.state = tmp / "state"
        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=db_ro, anno=lambda: anno_connection(tmp / "annotations.db"), pc=pc, cache_dir=cache,
            static_dir=tmp / "static", state_dir=self.state, inbox=tmp / "inbox", check_mount=False,
            ingest_log=tmp / "ingest.log", ollama_url="http://127.0.0.1:9", backup_status=tmp / "b.json",
            known_unreadable=tmp / "k.txt"))
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_beach_sweep_is_one_pano_card(self):
        body = self.client.get(f"/m/api/day/{self.DAY}").get_json()
        files = lambda s: [f["file"] for f in s["frames"]]
        pano = next(s for s in body["stacks"] if "DSC04906.ARW" in files(s))
        self.assertEqual(pano["kind"], "pano")
        expected = [f"DSC049{n:02d}.ARW" for n in range(6, 13)]
        if pano.get("merged"):
            self.assertEqual(pano["merged"]["source_count"], 7)
            self.assertEqual(pano["lead"], pano["merged"]["id"])
            expected.insert(0, "DSC04912-Pano.dng")
        self.assertEqual(files(pano), expected)
        before = next(s for s in body["stacks"] if "DSC04905.ARW" in files(s))
        self.assertNotEqual(before["kind"], "pano")                     # a different shot, kept apart
        steps = json.loads((self.state / "pano_steps.json").read_text())
        self.assertGreaterEqual(len(steps), 6)                          # the pairs were measured and kept

    def test_the_days_list_counts_the_pano_as_one_stack(self):
        day = next(d for d in self.client.get("/m/api/days").get_json()["days"] if d["day"] == self.DAY)
        body = self.client.get(f"/m/api/day/{self.DAY}").get_json()
        self.assertEqual(day["stacks"], len(body["stacks"]))


@unittest.skipUnless(shutil.which("exiftool"), "needs ExifTool")
class ExportContract(unittest.TestCase):
    TAKEN = "2026:09:29 15:35:35"

    def setUp(self):
        from flask import Flask
        from PIL import Image
        import mobile
        import photo_cull as pc

        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.tmp / "images.db"
        self.raw = self.tmp / "camera.arw"
        Image.new("RGB", (80, 60)).save(self.raw, format="TIFF")
        self.jpeg = self.tagged_photo("camera.jpg", "JPEG")
        self.heic = self.tagged_photo("phone.heic", "HEIF")
        # A HEIC can carry ISO 6709 coordinates in the QuickTime container as well as in EXIF.
        def box(name, payload):
            return struct.pack(">I4s", len(payload) + 8, name) + payload

        coordinates = b"+47.1234-122.1234/"
        user_data = box(b"\xa9xyz", struct.pack(">HH", len(coordinates), 0) + coordinates)
        with self.heic.open("ab") as file:
            file.write(box(b"moov", box(b"mvhd", bytes(100)) + box(b"udta", user_data)))

        ts = datetime.strptime(self.TAKEN, "%Y:%m:%d %H:%M:%S").timestamp()
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE images (path, filename, capture_ts, gps_lat, gps_lon)")
            con.executemany("INSERT INTO images VALUES (?, ?, ?, ?, ?)", [
                (str(path), path.name, ts, 47.1234, -122.1234)
                for path in (self.raw, self.jpeg, self.heic)
            ])

        def db_ro():
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            return con

        def raw_decode(path):
            self.assertEqual(path, self.raw)
            return Image.new("RGB", (3200, 120))

        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=db_ro, anno=lambda: anno_connection(self.tmp / "annotations.db"), pc=pc,
            cache_dir=self.tmp, static_dir=self.tmp, state_dir=self.tmp / "state",
            inbox=self.tmp / "inbox", check_mount=False, raw_decoder=raw_decode))
        self.client = app.test_client()

    def tagged_photo(self, name, format):
        from PIL import Image

        path = self.tmp / name
        Image.new("RGB", (80, 60), "red").save(path, format=format)
        tags = [
            f"-EXIF:DateTimeOriginal={self.TAKEN}", "-EXIF:OffsetTimeOriginal=-07:00",
            "-EXIF:SubSecTimeOriginal=25", "-EXIF:Orientation#=6",
            "-EXIF:GPSLatitude=47.1234", "-EXIF:GPSLatitudeRef=N",
            "-EXIF:GPSLongitude=122.1234", "-EXIF:GPSLongitudeRef=W",
            "-EXIF:GPSAltitude=54", "-XMP-exif:GPSDestLatitude=20",
            "-XMP-iptcExt:LocationShownCity=FixtureCity",
            "-XMP-photoshop:City=FixtureCity",
        ]
        if format == "JPEG":
            tags += ["-IPTC:Sub-location=FixturePlace", "-IPTC:Country-PrimaryLocationName=FixtureCountry",
                     "-Comment=FixturePlace"]
        subprocess.run(["exiftool", "-overwrite_original", *tags, str(path)],
                       check=True, capture_output=True)
        return path

    def read_tags(self, file):
        out = subprocess.check_output(["exiftool", "-j", "-G1:2:4", "-a", "-s", "-ee3", str(file)])
        return json.loads(out)[0]

    def assert_clean(self, response, kind, filename, *, attachment=False):
        from PIL import Image

        self.assertEqual(response.status_code, 200, response.get_json(silent=True))
        self.assertEqual(response.mimetype, kind)
        self.assertEqual(response.headers["X-Culling-Bay-Location"], "removed")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertTrue(response.headers["Content-Disposition"].startswith(
            "attachment;" if attachment else "inline;"))
        self.assertIn(filename, response.headers["Content-Disposition"])
        self.assertEqual(response.content_length, len(response.data))
        output = self.tmp / ("export-" + filename)
        output.write_bytes(response.data)
        tags = self.read_tags(output)
        locations = [tag for tag in tags if ":Location:" in tag or
                     any(word in tag.lower() for word in ("gps", "latitude", "longitude", "location", "city"))]
        self.assertEqual(locations, [])
        self.assertIn(self.TAKEN, [value for key, value in tags.items() if key.endswith(":DateTimeOriginal")])
        self.assertNotIn(b"Fixture", response.data)
        self.assertNotIn(b"+47.1234-122.1234/", response.data)
        with Image.open(output) as image:
            image.load()
            return image.size, {key.rsplit(":", 1)[-1]: value for key, value in tags.items()}

    def test_contract_export_without_location_rendered_raw(self):
        for query in ("gps=0", "s=large&gps=0&dl=1"):
            with self.subTest(query=query), self.client.get(f"/m/api/export/1?{query}") as response:
                size, _ = self.assert_clean(response, "image/jpeg", "camera.jpg", attachment="dl=" in query)
                self.assertEqual(max(size), 3000 if "s=large" in query else 3200)
        with self.client.get("/m/api/export/1?s=large") as response:
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("X-Culling-Bay-Location", response.headers)
            output = self.tmp / "unstripped.jpg"
            output.write_bytes(response.data)
            self.assertTrue(any(tag.endswith(":GPSLongitude") for tag in self.read_tags(output)))

    def test_contract_export_without_location_original_jpeg_and_heic(self):
        for photo_id, source, kind in ((2, self.jpeg, "image/jpeg"), (3, self.heic, "image/heic")):
            original = source.read_bytes()
            tags = self.read_tags(source)
            self.assertTrue(any(tag.endswith(":GPSAltitude") for tag in tags))
            self.assertTrue(any(tag.endswith(":LocationShownCity") for tag in tags))
            extra = ":Sub-location" if kind == "image/jpeg" else ":GPSCoordinates"
            self.assertTrue(any(tag.endswith(extra) for tag in tags))
            for query in ("gps=0", "s=original&gps=0"):
                with self.subTest(source=source.name, query=query), self.client.get(
                        f"/m/api/export/{photo_id}?{query}") as response:
                    _, tags = self.assert_clean(response, kind, source.name, attachment="original" in query)
                    self.assertEqual(tags["Orientation"], "Rotate 90 CW")
                    self.assertEqual(tags["OffsetTimeOriginal"], "-07:00")
                    self.assertEqual(str(tags["SubSecTimeOriginal"]), "25")
            for query in ("", "?gps=1", "?s=original"):
                with self.client.get(f"/m/api/export/{photo_id}{query}") as response:
                    self.assertEqual(response.data, original)
                    self.assertNotIn("X-Culling-Bay-Location", response.headers)
            self.assertEqual(source.read_bytes(), original)

    def test_contract_export_without_location_large_jpeg_and_heic(self):
        for photo_id, name in ((2, "camera.jpg"), (3, "phone.jpg")):
            with self.subTest(name=name), self.client.get(f"/m/api/export/{photo_id}?s=large&gps=0") as response:
                self.assert_clean(response, "image/jpeg", name)

    def test_contract_export_without_location_refuses_unsafe_originals(self):
        with self.client.get("/m/api/export/1?s=original&gps=0") as response:
            self.assertEqual(response.status_code, 415)
            self.assertIn("error", response.get_json())
            self.assertNotIn("X-Culling-Bay-Location", response.headers)
        with self.client.get("/m/api/export/1?s=original") as response:
            self.assertEqual(response.data, self.raw.read_bytes())
        with self.client.get("/m/api/export/999?s=original&gps=0") as response:
            self.assertEqual(response.status_code, 404)

    def test_contract_export_without_location_refuses_failed_stripping(self):
        with patch("mobile.subprocess.run", side_effect=FileNotFoundError("exiftool")), self.client.get(
                "/m/api/export/2?gps=0") as response:
            self.assertEqual(response.status_code, 415)
            self.assertIn("error", response.get_json())
            self.assertNotIn("X-Culling-Bay-Location", response.headers)


@unittest.skipUnless(TRIAL_DB.exists(), "needs trial_out/trial.db")
class PhotoInfo(unittest.TestCase):
    """GET /m/api/info/<id>: the camera details of one photo for the app's (i) sheet, read from the
    file with exiftool when first asked and kept in memory."""

    def setUp(self):
        from flask import Flask
        import mobile
        import photo_cull as pc
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.fake = tmp / "fake.db"                     # rows that point at files we control
        with closing(sqlite3.connect(self.fake)) as con, con:
            con.execute("CREATE TABLE images (path TEXT, filename TEXT, place TEXT)")
            con.execute("INSERT INTO images (rowid, path, filename, place) VALUES (1, ?, 'GONE.ARW', NULL)",
                        (str(tmp / "GONE.ARW"),))
            (tmp / "NOTRAW.ARW").write_text("not a photo")
            con.execute("INSERT INTO images (rowid, path, filename, place) VALUES (2, ?, 'NOTRAW.ARW', NULL)",
                        (str(tmp / "NOTRAW.ARW"),))
        self.use_fake = False

        def db_ro():
            target = f"file:{self.fake}?mode=ro" if self.use_fake else f"file:{TRIAL_DB}?mode=ro"
            c = sqlite3.connect(target, uri=True)
            c.row_factory = sqlite3.Row
            return c

        (tmp / "static").mkdir()
        (tmp / "inbox").mkdir()
        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=db_ro, anno=lambda: anno_connection(tmp / "annotations.db"), pc=pc, cache_dir=tmp,
            static_dir=tmp / "static", state_dir=tmp / "state", inbox=tmp / "inbox", check_mount=False,
            ingest_log=tmp / "ingest.log", ollama_url="http://127.0.0.1:9", backup_status=tmp / "b.json",
            known_unreadable=tmp / "k.txt"))
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def rowid(self, where):
        with closing(sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)) as con:
            r = con.execute(f"SELECT rowid, path FROM images WHERE {where} LIMIT 1").fetchone()
        if r is None or not Path(r[1]).exists():
            self.skipTest("needs the NAS and a matching photo")
        return r[0]

    def test_a_sony_raw(self):
        rid = self.rowid("filename='DSC04912.ARW' AND path LIKE '%/2026-09-29/%'")
        info = self.client.get(f"/m/api/info/{rid}").get_json()
        self.assertEqual((info["format"], info["camera"], info["iso"], info["aperture"]), ("ARW", "Sony ILCE-7RM3", 100, 4))
        self.assertAlmostEqual(info["shutter_s"], 1 / 2500)
        self.assertEqual((info["width"], info["height"]), (8000, 5320))
        self.assertEqual(info["file"], "DSC04912.ARW")
        self.assertGreater(info["bytes"], 40_000_000)
        self.assertEqual(info["taken"][:19], "2026:09:29 15:35:35")
        for key in ("lens", "focal_mm", "ev", "program", "metering", "flash", "white_balance", "offset", "gps", "place"):
            self.assertIn(key, info)

    def test_the_second_ask_is_answered_from_memory(self):
        import mobile
        rid = self.rowid("filename='DSC04912.ARW' AND path LIKE '%/2026-09-29/%'")
        self.client.get(f"/m/api/info/{rid}")
        with patch.object(mobile.subprocess, "run", side_effect=AssertionError("exiftool ran again")):
            self.assertEqual(self.client.get(f"/m/api/info/{rid}").status_code, 200)

    def test_an_iphone_photo_names_the_phone_and_has_gps(self):
        rid = self.rowid("lower(filename) LIKE '%.heic' AND status='ok' AND gps_lat IS NOT NULL")
        info = self.client.get(f"/m/api/info/{rid}").get_json()
        self.assertTrue(info["camera"].startswith("Apple iPhone"))
        self.assertEqual(len(info["gps"]), 2)

    def test_unknown_missing_and_unreadable(self):
        self.assertEqual(self.client.get("/m/api/info/999999999").status_code, 404)
        self.use_fake = True
        r = self.client.get("/m/api/info/1")
        self.assertEqual((r.status_code, r.get_json()["error"]), (503, "photo storage unavailable"))
        import mobile
        nothing = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"Error: File format error")
        with patch.object(mobile.subprocess, "run", return_value=nothing):
            r = self.client.get("/m/api/info/2")                       # a failure is not remembered
        self.assertEqual(r.status_code, 415)
        self.assertIn("File format error", r.get_json()["error"])
        info = self.client.get("/m/api/info/2").get_json()          # exiftool says what the file is
        self.assertEqual((info["format"], info["camera"], info["iso"]), ("TXT", None, None))
