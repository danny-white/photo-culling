"""Server validation and recoverable storage responses with a temporary library."""
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "review"))
sys.path.insert(0, str(ROOT))

import mobile
import photo_cull as pc
import server


class MonitorRequests(unittest.TestCase):
    HEADERS = {"X-Culling-Bay": "1"}

    def test_local_monitor_action_and_request_limit(self):
        client = server.app.test_client()
        with patch.object(server, "_active_runs", return_value=[]) as active:
            response = client.post("/api/intervene", json={"action": "pause"}, headers=self.HEADERS)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json, {"ok": False, "msg": "no running process"})

            with patch.dict(server.app.config, {"MAX_CONTENT_LENGTH": 512}):
                response = client.post("/api/intervene", json={"action": "pause", "other": "x" * 512},
                                       headers=self.HEADERS)
                self.assertEqual(response.status_code, 413)
                self.assertIn("error", response.json)
            self.assertEqual(active.call_count, 1)

    def test_valid_hosts_can_open_the_monitor(self):
        client = server.app.test_client()
        for host in ("127.0.0.1:8000", "localhost:8000"):
            with self.subTest(host=host), client.get("/", headers={"Host": host}) as response:
                self.assertEqual(response.status_code, 200)

    def test_monitor_requests_require_the_configured_host_and_write_header(self):
        client = server.app.test_client()
        response = client.get("/", headers={"Host": "unconfigured.example"})
        self.assertEqual(response.status_code, 400)
        with patch.object(server, "_active_runs", return_value=[]) as active:
            response = client.post("/api/intervene", json={"action": "pause"})
            self.assertEqual(response.status_code, 403)
            self.assertIn("error", response.json)
            active.assert_not_called()

    def test_semantic_search_accepts_only_integer_result_counts(self):
        response = server.app.test_client().get("/api/semantic_search", query_string={"q": "dusk", "k": "many"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json)


class MobileRequests(unittest.TestCase):
    DAY = "2026/2026-10-01"
    HEADERS = {"X-Culling-Bay": "1"}

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library = self.tmp / "Pictures"
        folder = library / self.DAY
        folder.mkdir(parents=True)
        self.inbox = self.tmp / "inbox"
        self.inbox.mkdir()
        cache = self.tmp / "cache"
        cache.mkdir()
        self.enterContext(patch.object(mobile, "LIBRARY_ROOT", str(library)))
        self.jpeg = folder / "photo.jpg"
        self.raw = folder / "photo.ARW"
        self.other_jpeg = folder / "second.jpg"
        db = self.tmp / "images.db"
        annotations = self.tmp / "annotations.db"
        self.fail_commit = False

        class Connection(sqlite3.Connection):
            def commit(con):
                if self.fail_commit and con.in_transaction:
                    e = sqlite3.OperationalError("database is locked")
                    e.sqlite_errorcode = sqlite3.SQLITE_BUSY
                    raise e
                return super().commit()

        def anno():
            con = sqlite3.connect(annotations, factory=Connection)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            return con

        self.anno = anno

        with closing(pc.connect(db)) as con, con:
            con.executemany("INSERT INTO images (path, filename, status) VALUES (?, ?, 'ok')",
                            [(str(path), path.name) for path in (self.jpeg, self.raw, self.other_jpeg)])

        def db_ro():
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            return con

        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=db_ro, anno=self.anno, pc=pc, cache_dir=cache, static_dir=self.tmp,
            state_dir=self.tmp / "state", inbox=self.inbox, check_mount=False,
            ingest_log=self.tmp / "ingest.log", known_unreadable=self.tmp / "known-unreadable.txt",
            ollama_url="http://127.0.0.1:9", ingest_timer_status=lambda: {"active": False}))
        self.client = app.test_client()

    def decide(self, rid=1, *, note="", label="Pick", count=1):
        body = {"action_id": f"pick-{rid}", "day": self.DAY, "label": label,
                "changes": [{"id": rid, "flag": "pick", "via": "card", "note": note}] * count}
        return self.client.post("/m/api/decide", json=body, headers=self.HEADERS)

    def send(self):
        return self.client.post(f"/m/api/day/{self.DAY}/send", json={}, headers=self.HEADERS)

    def test_inactive_timer_is_visible_in_health(self):
        response = self.client.get("/m/api/pipeline-health").get_json()
        self.assertIn("Ingest timer inactive", [item["title"] for item in response["alerts"]])

    def test_bad_numeric_or_oversized_tap_inputs_get_json_400(self):
        bad = [
            self.decide(2 ** 63),
            self.decide(note="x" * 501),
            self.decide(label="x" * 501),
            self.decide(count=501),
            self.client.put(f"/m/api/day/{self.DAY}/progress", headers=self.HEADERS,
                            json={"pass": 1, "cursor": 2 ** 63}),
            self.client.get(f"/m/api/img/{2 ** 63}"),
            self.client.get("/m/api/crop/1?x=NaN&y=0.5"),
        ]
        for response in bad:
            self.assertEqual(response.status_code, 400)
            self.assertIn("error", response.json)
        self.assertFalse((self.tmp / "annotations.db").exists())

    def test_missing_source_retries_and_valid_or_corrupt_source_has_distinct_response(self):
        for path in ("/m/api/img/1?warm=0", "/m/api/crop/1?x=0.5&y=0.5",
                     "/m/api/crop/2?x=0.5&y=0.5&keep=0", "/m/api/export/1", "/m/api/export/1?gps=0",
                     "/m/api/export/2", "/m/api/export/2?s=original"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json, {"error": "photo storage unavailable"})

        self.jpeg.write_bytes(b"broken JPEG")
        self.assertEqual(self.client.get("/m/api/img/1?warm=0").status_code, 415)
        Image.new("RGB", (80, 60)).save(self.jpeg)
        with self.client.get("/m/api/img/1?warm=0") as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "image/jpeg")

    def test_send_retries_after_inbox_failure_and_preserves_notes_in_merge(self):
        self.assertEqual(self.decide(note="First\rsecond\u2028third").status_code, 200)
        inbox_file = self.inbox / mobile.DECISIONS_FILE
        real_replace = mobile.os.replace

        def fail_replacement(src, dest):
            if dest == inbox_file:
                raise OSError("share temporarily unavailable")
            return real_replace(src, dest)

        with patch.object(mobile.os, "replace", side_effect=fail_replacement):
            response = self.send()
            self.assertEqual(response.status_code, 503)
            self.assertIn("error", response.json)
        with closing(self.anno()) as con:
            self.assertEqual(con.execute("SELECT state FROM cull_decisions").fetchone()[0], "draft")

        self.assertEqual(self.send().status_code, 200)
        with inbox_file.open("a", encoding="utf-8") as fh:
            fh.write("2026-10-01\tlegacy.jpg\tpick\t\tOld\rline\u2028separator\n")
        self.assertEqual(self.decide(3, note="Other photo").status_code, 200)
        self.assertEqual(self.send().status_code, 200)
        content = inbox_file.read_text()
        self.assertIn("\tphoto.jpg\tpick\t\tFirst second third\n", content)
        self.assertIn("\tsecond.jpg\tpick\t\tOther photo\n", content)
        self.assertIn("\tlegacy.jpg\tpick\t\tOld line separator\n", content)

    def test_retry_after_database_commit_failure_converges(self):
        self.assertEqual(self.decide().status_code, 200)
        self.fail_commit = True
        response = self.send()
        self.assertEqual(response.status_code, 503)
        self.assertIn("error", response.json)
        inbox_file = self.inbox / mobile.DECISIONS_FILE
        self.assertTrue(inbox_file.exists())
        with closing(self.anno()) as con:
            self.assertEqual(con.execute("SELECT state FROM cull_decisions").fetchone()[0], "draft")

        self.fail_commit = False
        self.assertEqual(self.send().status_code, 200)
        with closing(self.anno()) as con:
            state, version = con.execute("SELECT state, send_version FROM cull_decisions").fetchone()
        self.assertEqual(state, "queued")
        content = inbox_file.read_text()
        self.assertEqual(content.count("\tphoto.jpg\tpick"), 1)
        self.assertIn(f"\tphoto.jpg\t{version}\n", content)
