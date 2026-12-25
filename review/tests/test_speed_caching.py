"""Tests for DAN-513 and DAN-514 speed & caching improvements."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from PIL import Image

from review.tests.people_world import World

import mobile
import stacks


class StaleWhileRevalidateDays(unittest.TestCase):
    day = "2026/2026-01-02"

    def setUp(self):
        self.world = World(days={self.day: {"alex": 2}})
        self.addCleanup(self.world.close)
        self.client = self.world.client()

    def test_stale_days_returns_immediately_and_refreshes_in_background(self):
        started = threading.Event()
        release = threading.Event()
        real_build = stacks.build_stacks
        calls = 0

        def gated_build(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                started.set()
                release.wait(timeout=5)
            return real_build(*args, **kwargs)

        def get_days(_=None):
            with self.world.app.test_client() as client:
                return client.get("/m/api/days").get_json()["days"]

        with patch.object(stacks, "build_stacks", side_effect=gated_build), patch.object(mobile, "DAYS_TTL_S", 0.01):
            first = get_days()
            self.assertEqual(first[0]["frames"], 2)
            self.assertEqual(calls, 1)

            self.world.photo(self.day)
            self.world.commit()
            time.sleep(0.02)

            t0 = time.monotonic()
            with ThreadPoolExecutor(max_workers=3) as pool:
                stale_pages = list(pool.map(get_days, range(3)))
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5, "stale requests must not block on days_rebuild")
            self.assertTrue(all(p[0]["frames"] == 2 for p in stale_pages))
            self.assertTrue(started.wait(timeout=2), "background rebuild should start")
            self.assertEqual(calls, 2, "concurrent stale requests should coalesce into one background rebuild")

            release.set()
            deadline = time.monotonic() + 3.0
            refreshed = None
            while time.monotonic() < deadline:
                refreshed = get_days()
                if refreshed[0]["frames"] == 3:
                    break
                time.sleep(0.02)
            self.assertIsNotNone(refreshed)
            self.assertEqual(refreshed[0]["frames"], 3)
            self.assertEqual(calls, 2)


class HealthCachingAndImmutableImages(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db_path = root / "trial.db"
        self.backup = root / "backup-status.json"
        self.known = root / "known-unreadable.txt"
        self.log = root / "ingest.log"
        self.cache = root / "cache"
        self.cache.mkdir()
        (root / "static").mkdir()
        (root / "inbox").mkdir()
        self.photo_path = root / "2026" / "2026-10-01" / "DSC00001.jpg"
        self.photo_path.parent.mkdir(parents=True)
        Image.new("RGB", (640, 480), (90, 120, 150)).save(self.photo_path, "JPEG")

        con = sqlite3.connect(self.db_path)
        con.executescript("""
            CREATE TABLE images (
                path TEXT PRIMARY KEY, filename TEXT, status TEXT, camera TEXT,
                capture_ts REAL, gps_lat REAL, gps_lon REAL, gps_checked TEXT,
                shot_checked TEXT, processed_at TEXT, size INTEGER, place TEXT,
                error_class TEXT, error_msg TEXT, attempts INTEGER DEFAULT 0
            );
            CREATE TABLE embeddings (path TEXT, embed_version TEXT);
            CREATE TABLE faces_checked (path TEXT, face_version TEXT);
            CREATE TABLE day_summaries (folder TEXT PRIMARY KEY, summary TEXT);
        """)
        con.execute(
            "INSERT INTO images(path, filename, status, camera, capture_ts, gps_lat, gps_lon, gps_checked, shot_checked, processed_at, size) "
            "VALUES (?, 'DSC00001.jpg', 'ok', 'SONY ILCE-7RM3', 1760000000, 34.0, -118.0, '2026-10-01', '2026-10-01', '2026-10-01T00:00:00', 1000)",
            (str(self.photo_path),),
        )
        con.execute(
            "INSERT INTO images(path, filename, status, camera, capture_ts, gps_lat, gps_lon, gps_checked, shot_checked, processed_at, size) "
            "VALUES ('/mnt/passport/Pictures/2026/2026-10-01/DSC00001.ARW', 'DSC00001.ARW', 'ok', 'SONY ILCE-7RM3', 1760000000, 34.0, -118.0, '2026-10-01', '2026-10-01', '2026-10-01T00:00:00', 1000)"
        )
        con.commit()
        con.close()

        self.backup.write_text(json.dumps({
            "at": "2026-12-24T01:00:00-08:00", "ok": True, "last_ok_at": "2026-12-24T01:00:00-08:00",
            "dest": "/mnt/nas_drive/backups/culling-bay", "folder": "2026-12-24", "files": [],
            "push": {"ok": True, "skipped": False, "ahead_before": 0, "message": "ok"},
        }))

        self.db_opens = 0

        def db_ro():
            self.db_opens += 1
            c = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            return c

        def anno():
            c = sqlite3.connect(root / "annotations.db")
            c.row_factory = sqlite3.Row
            return c

        import photo_cull as pc
        app = Flask(__name__)
        app.register_blueprint(mobile.make_blueprint(
            db_ro=db_ro, anno=anno, pc=pc,
            cache_dir=self.cache, static_dir=root / "static", state_dir=root / "state",
            inbox=root / "inbox", check_mount=False, ingest_log=self.log,
            known_unreadable=self.known, backup_status=self.backup,
            ollama_url="http://127.0.0.1:9",
        ))
        self.client = app.test_client()

    def test_gps_health_caches_and_invalidates_on_db_write(self):
        first = self.client.get("/m/api/gps-health").get_json()
        self.assertEqual(first["status"], "ok")
        opens_after_first = self.db_opens

        second = self.client.get("/m/api/gps-health").get_json()
        self.assertEqual(second, first)
        # Only db_stamp() ran (1 PRAGMA database_list), not a full scan open
        self.assertEqual(self.db_opens, opens_after_first + 1)

        # Adding a newer Sony shoot without GPS invalidates immediately via file_stamp
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO images(path, filename, status, camera, capture_ts, gps_lat, gps_lon, gps_checked, shot_checked, processed_at, size) "
            "VALUES ('/mnt/passport/Pictures/2026/2026-10-02/DSC00002.ARW', 'DSC00002.ARW', 'ok', 'SONY ILCE-7RM3', 1760100000, NULL, NULL, '2026-10-02', '2026-10-02', '2026-10-02T00:00:00', 1000)"
        )
        con.commit()
        con.close()

        third = self.client.get("/m/api/gps-health").get_json()
        self.assertEqual(third["status"], "bad")

    def test_pipeline_health_caches_and_invalidates_on_backup_change(self):
        with patch("urllib.request.urlopen", side_effect=OSError("offline")) as urlopen:
            first = self.client.get("/m/api/pipeline-health").get_json()
            self.assertEqual(urlopen.call_count, 1)

            second = self.client.get("/m/api/pipeline-health").get_json()
            self.assertEqual(second, first)
            self.assertEqual(urlopen.call_count, 1, "cached pipeline-health should not re-hit Ollama or scan SQLite")

            # Same-millisecond rewrite of backup-status.json invalidates immediately
            doc = json.loads(self.backup.read_text())
            doc["ok"] = False
            doc["error"] = "disk full"
            self.backup.write_text(json.dumps(doc))
            third = self.client.get("/m/api/pipeline-health").get_json()
            self.assertEqual(urlopen.call_count, 2)
            self.assertIn("Last backup failed: disk full", [a["title"] for a in third["alerts"]])

    def test_img_route_returns_immutable_private_cache_header(self):
        for size in ("thumb", "view"):
            r = self.client.get(f"/m/api/img/1?s={size}&warm=0")
            self.assertEqual(r.status_code, 200)
            cc = r.headers.get("Cache-Control", "")
            self.assertIn("private", cc)
            self.assertIn("max-age=604800", cc)
            self.assertIn("immutable", cc)
            r.close()

    def test_sync_summary_reports_failed_merges_and_soft_info_never_errors(self):
        con = sqlite3.connect(self.db_path)
        con.executescript("""
            CREATE TABLE merges (
                id INTEGER PRIMARY KEY, kind TEXT, folder TEXT, source_key TEXT,
                source_ids TEXT, output_file TEXT, staged_path TEXT, final_path TEXT,
                version INTEGER, status TEXT, error_msg TEXT, stats_json TEXT, created_at TEXT
            );
            INSERT INTO merges(kind, folder, output_file, status, error_msg, source_ids, created_at)
            VALUES ('pano', '/mnt/passport/Pictures/2026/2026-10-01', 'DSC00001-Pano.dng',
                    'refused', 'degenerate pitch', '[1,2,3]', '2026-12-24T00:00:00');
        """)
        con.commit()
        con.close()
        r = self.client.get("/m/api/sync-summary")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["failed_total"], 1)
        self.assertEqual(body["failed_merges"][0]["day"], "2026/2026-10-01")
        self.assertEqual(body["failed_merges"][0]["sources"], 3)

        # Missing original with ?soft=1 returns 200 {available: False} instead of 503
        soft = self.client.get("/m/api/info/2?soft=1")
        self.assertEqual(soft.status_code, 200)
        self.assertEqual(soft.get_json(), {"available": False})


if __name__ == "__main__":
    unittest.main()
