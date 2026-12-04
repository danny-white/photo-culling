"""Lightroom Auto queue contract, using a temporary inbox and photo index."""
import io
import os
import shutil
import subprocess
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from PIL import Image

from review.tests.people_world import ROOT, World
from review.tests.helpers import FakePC

import mobile


class LightroomAutoApi(unittest.TestCase):
    route = "/m/api/lr-auto"
    day = "2026/2026-01-01"

    def setUp(self):
        self.world = World(days={})
        self.addCleanup(self.world.close)
        self.root = self.world.dir
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        self.first, self.first_path = self.world.photo(self.day)
        self.second, _ = self.world.photo("2026/2026-01-02")
        self.third, _ = self.world.photo(self.day)
        self.world.con.commit()
        self.client = self.make_client()

    def make_client(self, check_mount=False):
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(mobile.make_blueprint(
            db_ro=self.world.db_ro, anno=self.world.anno, pc=FakePC(), cache_dir=self.root,
            static_dir=self.root, state_dir=self.root / "state", inbox=self.inbox, check_mount=check_mount,
        ))
        return app.test_client()

    def create(self, ids, size="large", remove_location=True):
        response = self.client.post(self.route, json={"ids": ids, "size": size, "remove_location": remove_location})
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        body = response.get_json()
        self.assertRegex(body["id"], r"^[0-9a-f]{32}$")
        return body, self.inbox / "lr-auto" / body["id"]

    def test_create_and_list_waiting_requests(self):
        self.assertEqual(self.client.get(self.route).get_json(), {"requests": []})
        with closing(self.world.anno()) as con:
            con.executescript(mobile.SCHEMA)
            con.execute("INSERT INTO lr_state VALUES(?,?,?,?,?,?,?)",
                        (self.first_path, self.day, 0, 0, "", "", "2026-01-01"))
            con.commit()
        one, one_dir = self.create([self.second, self.first, self.second])
        self.assertEqual(one, {"id": one_dir.name, "count": 2, "not_in_lightroom": [self.second]})
        self.assertEqual((one_dir / "request.tsv").read_text(),
                         "#lr-auto-request v1\n#size=3000\n#remove_location=1\n"
                         "2026-01-02\tIMG_00002.ARW\n2026-01-01\tIMG_00001.ARW\n")
        two, two_dir = self.create([self.third], size="full", remove_location=False)
        self.assertEqual((two_dir / "request.tsv").read_text(),
                         "#lr-auto-request v1\n#size=0\n#remove_location=0\n2026-01-01\tIMG_00003.ARW\n")
        self.assertCountEqual((p.name for p in one_dir.parent.iterdir()), [one["id"], two["id"]])
        os.utime(one_dir / "request.tsv", (100, 100))
        self.assertEqual(self.client.get(self.route).get_json()["requests"][1], {
            "id": one["id"], "created_at": datetime.fromtimestamp(100, timezone.utc).isoformat(),
            "count": 2, "state": "waiting", "done_at": None,
            "files": [{"photo_id": self.second}, {"photo_id": self.first}],
        })

    def test_rejects_bad_input_and_unknown_ids(self):
        for ids in ([], [self.first] * 51, "1", [True], [1.0], [0], [2**63]):
            with self.subTest(ids=ids):
                r = self.client.post(self.route, json={"ids": ids, "size": "large", "remove_location": True})
                self.assertEqual(r.status_code, 400)
        for options in ({"size": "original", "remove_location": True}, {"size": "full", "remove_location": "true"},
                        {"size": "large"}):
            with self.subTest(options=options):
                self.assertEqual(self.client.post(self.route, json={"ids": [self.first], **options}).status_code, 400)
        self.assertEqual(self.client.post(self.route, data="{}", content_type="text/plain").status_code, 400)
        r = self.client.post(self.route, json={"ids": [self.first, 999], "size": "large", "remove_location": True})
        self.assertEqual(r.status_code, 404)
        self.assertFalse((self.inbox / "lr-auto").exists())

    def test_mounted_inbox_required(self):
        body, directory = self.create([self.first])
        checked = self.make_client(check_mount=True)
        with patch.object(mobile.os.path, "ismount", return_value=False):
            r = checked.post(self.route, json={"ids": [self.first], "size": "full", "remove_location": True})
            self.assertEqual(r.status_code, 503)
            self.assertEqual(checked.delete(f"{self.route}/{body['id']}").status_code, 503)
        self.assertEqual(list(directory.parent.iterdir()), [directory])

    def test_publishes_only_complete_requests(self):
        ids = [self.first, self.second, self.third]
        ids.extend(self.world.photo(self.day)[0] for _ in range(47))
        self.world.con.commit()
        with patch.object(Path, "rename", side_effect=OSError("fake publish failure")):
            with self.assertLogs(mobile.log, level="ERROR"):
                failed = self.client.post(self.route, json={"ids": ids, "size": "large", "remove_location": True})
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(list((self.inbox / "lr-auto").iterdir()), [])
        body, directory = self.create(ids)
        self.assertEqual(body["count"], 50)
        self.assertEqual(len((directory / "request.tsv").read_text().splitlines()), 53)

    def test_done_download_and_delete(self):
        body, directory = self.create([self.first, self.second, self.third])
        prefix = f"{self.route}/{body['id']}"
        url = prefix + "/01.jpg"
        jpeg = io.BytesIO()
        Image.new("RGB", (8, 8), "white").save(jpeg, "JPEG")
        (directory / "01.jpg").write_bytes(jpeg.getvalue())
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(self.route).get_json()["requests"][0]["state"], "waiting")
        (directory / "done.tsv").write_text(
            "#lr-auto-done v1\n2026-01-01\tIMG_00003.ARW\tfailed: render failed\n"
            "2026-01-01\tIMG_00001.ARW\t01.jpg\n2026-01-02\tIMG_00002.ARW\tmissing\n", encoding="utf-8")
        os.utime(directory / "done.tsv", (200, 200))
        item, = self.client.get(self.route).get_json()["requests"]
        self.assertEqual(item["state"], "done")
        self.assertEqual(item["done_at"], datetime.fromtimestamp(200, timezone.utc).isoformat())
        self.assertEqual(item["files"], [
            {"photo_id": self.first, "url": url}, {"photo_id": self.second, "state": "missing"},
            {"photo_id": self.third, "state": "failed", "error": "render failed"},
        ])
        with self.client.get(url) as download:
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.mimetype, "image/jpeg")
            self.assertEqual(download.data, jpeg.getvalue())
            self.assertEqual(download.headers["Content-Disposition"], "attachment; filename=01.jpg")
        self.assertEqual(self.client.delete(prefix).status_code, 204)
        self.assertEqual(self.client.delete(prefix).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertFalse(directory.exists())
        self.assertEqual(self.client.get(self.route).get_json(), {"requests": []})
        waiting, waiting_dir = self.create([self.first])
        self.assertEqual(self.client.delete(f"{self.route}/{waiting['id']}").status_code, 204)
        self.assertFalse(waiting_dir.exists())

    def test_cannot_download_unlisted_or_linked_files(self):
        body, directory = self.create([self.first, self.second])
        prefix = f"{self.route}/{body['id']}"
        outside = self.root / "outside.jpg"
        outside.write_bytes(b"outside the request")
        (directory / "link.jpg").symlink_to(outside)
        (directory / "unlisted.jpg").write_bytes(b"unlisted")
        (directory / "done.tsv").write_text(
            "#lr-auto-done v1\n2026-01-01\tIMG_00001.ARW\tlink.jpg\n"
            "2026-01-02\tIMG_00002.ARW\t../outside.jpg\n", encoding="utf-8")
        for name in ("link.jpg", "unlisted.jpg", "request.tsv", "..%2Foutside.jpg", "%2e%2e%5coutside.jpg"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(f"{prefix}/{name}").status_code, 404)
        self.assertEqual(self.client.delete(f"{self.route}/%2e%2e").status_code, 404)
        alias = "f" * 32
        (directory.parent / alias).symlink_to(directory, target_is_directory=True)
        self.assertEqual(self.client.get(f"{self.route}/{alias}/link.jpg").status_code, 404)
        self.assertEqual(self.client.delete(f"{self.route}/{alias}").status_code, 404)
        self.assertEqual(len(self.client.get(self.route).get_json()["requests"]), 1)
        self.assertTrue(outside.is_file())

    @unittest.skipUnless(shutil.which("lua5.1"), "needs lua5.1")
    def test_request_round_trips_through_fake_lightroom(self):
        body, directory = self.create([self.first, self.second])
        photos = self.root / "photos.tsv"
        photos.write_text(f"{self.first_path}\t0\t0\t\n", encoding="utf-8")
        subprocess.run(["lua5.1", "lightroom-plugin/tests/run_sync.lua", str(photos),
                        str(directory.parent.parent / "pending.tsv")], cwd=ROOT, check=True, capture_output=True)
        item, = self.client.get(self.route).get_json()["requests"]
        self.assertEqual(item["id"], body["id"])
        self.assertEqual(item["state"], "done")
        self.assertEqual(item["files"][1], {"photo_id": self.second, "state": "missing"})
        with self.client.get(item["files"][0]["url"]) as download:
            self.assertEqual(download.data, f"fake JPEG from {self.first_path}".encode())
