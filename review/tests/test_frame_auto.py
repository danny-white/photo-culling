import hashlib
import io
import shlex
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from ops import frame_auto as frame
from photo_cull import PET_VERSION


NOW = datetime(2026, 12, 12, 12)
CAPTURE = "2026-12-12T12:00:00"


class FeedTests(unittest.TestCase):
    def test_parse_and_rolling_window(self):
        boundary = NOW - timedelta(days=730)
        dates = [boundary, boundary - timedelta(seconds=1), NOW, NOW + timedelta(seconds=1)]
        feed = "#frame-auto v1\r\n" + "".join(
            f"Pictures/Shoot {i}/été.ARW\t{stamp:%Y-%m-%dT%H:%M:%S}\r\n"
            for i, stamp in enumerate(dates)
        )
        parsed = frame.parse_tsv(io.StringIO(feed))
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[0], frame.Photo("Pictures/Shoot 0/été.ARW", boundary))
        self.assertEqual(frame.within_window(parsed, NOW), [parsed[0], parsed[2]])
        self.assertEqual(frame.parse_tsv(io.StringIO("#frame-auto v1\n")), [])

    def test_rejects_bad_header_rows_and_traversal(self):
        for bad in (
            "", "#frame-auto v2\n", f"#frame-auto v1\n/absolute.ARW\t{CAPTURE}\n",
            f"#frame-auto v1\nPictures/../escape.ARW\t{CAPTURE}\n",
            f"#frame-auto v1\nPictures//bad.ARW\t{CAPTURE}\n",
            "#frame-auto v1\nA.ARW\t2026-12-12T12:00:00Z\n",
            "#frame-auto v1\nA.ARW\t2026-12-12T2:00:00\n",
            f"#frame-auto v1\nA.ARW\t{CAPTURE}\nA.ARW\t{CAPTURE}\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                frame.parse_tsv(io.StringIO(bad))

    def test_names_and_case_insensitive_collisions_are_stable(self):
        first = frame.Photo("a/DSC.ARW", NOW)
        second = frame.Photo("b/dsc.NEF", NOW)
        third = frame.Photo("c/DSC.ARW", NOW - timedelta(days=1))
        suffix = hashlib.sha1(second.relpath.encode()).hexdigest()[:6]
        expected = {
            first.relpath: "20261212-DSC.jpg", second.relpath: f"20261212-dsc-{suffix}.jpg",
            third.relpath: "20261211-DSC.jpg",
        }
        self.assertEqual(frame.output_names([first, second, third]), expected)
        self.assertEqual(frame.output_names([third, second, first]), expected)


class CacheTests(unittest.TestCase):
    def test_manifest_round_trip_and_diff(self):
        with tempfile.TemporaryDirectory() as scratch:
            cache = Path(scratch)
            source = frame.RenderInput(1000, 12345, CAPTURE, frame.RENDER_VERSION)
            entry = frame.Render("20261212-a.jpg", source, "a" * 64, 3)
            manifest = cache / "manifest.json"
            self.assertEqual(frame.load_manifest(manifest), ({}, {}))
            frame.save_manifest(manifest, {"shoot/a.ARW": entry}, {entry.output_name: entry.jpeg_sha256})
            self.assertEqual(frame.load_manifest(manifest),
                             ({"shoot/a.ARW": entry}, {entry.output_name: entry.jpeg_sha256}))
            self.assertTrue(frame.needs_render(entry, source, cache))
            blob = cache / entry.blob_name
            blob.write_bytes(b"123")
            self.assertFalse(frame.needs_render(entry, source, cache))
            self.assertFalse(frame.needs_render(replace(entry, output_name="renamed.jpg"), source, cache))
            self.assertTrue(frame.needs_render(None, source, cache))
            for change in (dict(source_size=9), dict(source_mtime_ns=2),
                           dict(version="new look"), dict(capture="2026-12-09T00:00:00")):
                with self.subTest(change=change):
                    self.assertTrue(frame.needs_render(entry, replace(source, **change), cache))
            blob.write_bytes(b"broken")
            self.assertTrue(frame.needs_render(entry, source, cache))

    def test_faces_match_by_shoot_and_filename_and_skip_pets(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE images (path, filename);
                CREATE TABLE faces (path, x0, y0, x1, y1, score, face_version);
            """)
            other = "/other/different/a.ARW"
            match = "/other/wanted/a.ARW"
            db.executemany("INSERT INTO images VALUES (?, 'a.ARW')", [(other,), (match,)])
            db.executemany("INSERT INTO faces VALUES (?, 0.1, 0.2, 0.3, 0.4, ?, ?)", [
                (other, .9, "human"), (match, .9, PET_VERSION), (match, .64, "human"),
                (match, .65, "human"),
            ])
            paths = frame.indexed_paths(db, {("wanted", "a.ARW")})
            self.assertEqual(frame.face_boxes(db, paths, Path("/root/wanted/a.ARW")), [
                (.1, .2, .3, .4, .65),
            ])
            self.assertIsNone(frame.face_boxes(db, paths, Path("/root/missing/a.ARW")))

    def test_jpeg_uses_auto_export_and_tags_already_upright_pixels(self):
        photo = frame.Photo("shoot/a.ARW", NOW)
        faces = [(.1, .2, .3, .4, .65)]
        with tempfile.TemporaryDirectory() as scratch, patch.object(
            frame.gpu_export, "render_auto", return_value=(Image.new("RGB", (20, 40)), {"gpu": "yes"})
        ) as render:
            target = Path(scratch) / "test.jpg"
            self.assertTrue(frame.render_jpeg(Path(photo.relpath), photo, faces, target))
            render.assert_called_once_with(Path(photo.relpath), faces=faces, edge=1600)
            with Image.open(target) as image:
                exif = image.getexif()
                self.assertEqual(image.size, (20, 40))
                self.assertEqual(exif[274], 1)
                self.assertEqual(exif.get_ifd(0x8769)[36867], "2026:12:12 12:00:00")
                self.assertNotIn(0x8825, exif)


class FakeSmb:
    def __init__(self, files=(), *, missing=False):
        self.files = dict(files)
        self.missing = missing
        self.batches = []
        self.put_error = False

    def __call__(self, args, *, cwd, input, **_):
        assert args[:6] == ["smbclient", frame.SHARE, "-U", "guest%", "-m", "SMB3"]
        directory = args[args.index("-D") + 1]
        if args[-2:] == ["-c", "ls"]:
            assert directory == frame.GALLERY
            if self.missing:
                return subprocess.CompletedProcess(args, 1, r"cd \Galleries\frame-auto\: NT_STATUS_OBJECT_NAME_NOT_FOUND", "")
            rows = [(".", "D", 0), ("..", "D", 0), ("folder.jpg", "D", 0)]
            rows.extend((name, "A", size) for name, size in self.files.items())
            listing = "".join(f"  {name:<30}{attrs:>7} {size:>8}  Sat Dec 12 12:00:00 2026\n"
                              for name, attrs, size in rows)
            return subprocess.CompletedProcess(args, 0, listing + "\n\t\t100 blocks of size 1024. 50 blocks available\n", "")
        commands = [shlex.split(line) for line in input.splitlines()]
        self.batches.append(commands)
        assert commands.pop() == ["quit"]
        prompt = "smb: \\" + directory.replace("/", "\\") + "\\> "
        if commands == [["mkdir", "frame-auto"]]:
            assert self.missing and directory == "Galleries"
            self.missing = False
        else:
            assert directory == frame.GALLERY
            for action, name, *rest in commands:
                if action == "put":
                    target, = rest
                    assert frame.REMOTE_TEMP.fullmatch(target)
                    if self.put_error:
                        # A diagnostic can accompany a zero exit status after later commands ran.
                        self.files[target] = 1
                        return subprocess.CompletedProcess(args, 0, prompt + "NT_STATUS_DISK_FULL\n", "")
                    self.files[target] = (cwd / name).stat().st_size
                elif action == "rename":
                    target, flag = rest
                    assert flag == "-f" and name.endswith(".tmp") and target.endswith(".jpg")
                    self.files[target] = self.files.pop(name)
                else:
                    assert action == "del" and not rest
                    del self.files[name]
        return subprocess.CompletedProcess(args, 0, prompt * (len(commands) + 1), "")


class MirrorTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.cache = Path(scratch.name)
        source = frame.RenderInput(1000, 12345, CAPTURE, frame.RENDER_VERSION)
        self.new = frame.Render("20261212-New; space.jpg", source, "a" * 64, 5)
        self.same = frame.Render("20261212-same.jpg", source, "b" * 64, 4)
        self.changed = frame.Render("20261212-changed.jpg", source, "c" * 64, 4)
        for entry in (self.new, self.same, self.changed):
            (self.cache / entry.blob_name).write_bytes(b"x" * entry.jpeg_size)

    def test_mirror_plan_uses_uploaded_hash_and_remote_size_and_respects_limit(self):
        ready = [self.new, self.same, self.changed]
        wanted = {entry.output_name for entry in ready} | {"failed.jpg"}
        remote = {self.same.output_name: 4, self.changed.output_name: 4,
                  "failed.jpg": 12, "old.JPG": 9, "readme.txt": 1}
        mirrored = {self.same.output_name: self.same.jpeg_sha256, self.changed.output_name: "old hash"}
        self.assertEqual(frame.mirror_plan(ready, wanted, remote, mirrored, allow_delete=True),
                         ([self.new, self.changed], ["old.JPG"]))
        self.assertEqual(frame.mirror_plan(ready, wanted, remote, mirrored, allow_delete=False),
                         ([self.new, self.changed], []))
        remote[self.same.output_name] = 1
        self.assertIn(self.same, frame.mirror_plan(ready, wanted, remote, mirrored, allow_delete=True)[0])

    def test_batches_create_and_upload_with_scoped_commands(self):
        smb = FakeSmb(missing=True)
        summary = frame.Summary()
        mirrored = {}
        with patch.object(frame.subprocess, "run", side_effect=smb):
            frame.mirror(frame.SmbClient(self.cache), [self.new, self.same],
                         {self.new.output_name, self.same.output_name}, mirrored,
                         save=lambda: None, summary=summary, allow_delete=True)
        self.assertEqual([len(batch) for batch in smb.batches], [1, 2, 2])
        self.assertEqual(summary.uploaded, 2)
        self.assertEqual(smb.files, {self.new.output_name: 5, self.same.output_name: 4})
        self.assertEqual(mirrored[self.new.output_name], self.new.jpeg_sha256)

    def test_failed_put_leaves_final_and_deletes_for_retry(self):
        smb = FakeSmb({self.changed.output_name: 4, "old.JPG": 2, "notes.txt": 3})
        smb.put_error = True
        summary = frame.Summary()
        mirrored = {self.changed.output_name: "previous"}
        with patch.object(frame.subprocess, "run", side_effect=smb):
            with self.assertRaisesRegex(frame.SmbError, "NT_STATUS_DISK_FULL"):
                frame.mirror(frame.SmbClient(self.cache), [self.changed], {self.changed.output_name},
                             mirrored, save=lambda: None, summary=summary, allow_delete=True)
            self.assertNotIn(self.changed.output_name, mirrored)
            self.assertEqual((summary.uploaded, summary.deleted), (0, 0))
            self.assertIn("old.JPG", smb.files)
            smb.put_error = False
            frame.mirror(frame.SmbClient(self.cache), [self.changed], {self.changed.output_name},
                         mirrored, save=lambda: None, summary=summary, allow_delete=True)
        self.assertEqual((summary.uploaded, summary.deleted), (1, 1))
        self.assertEqual(smb.files, {self.changed.output_name: 4, "notes.txt": 3})

    def test_one_bad_raw_does_not_block_other_photos(self):
        source_dir = self.cache / "originals"
        source_dir.mkdir()
        for name in ("bad.ARW", "good.ARW"):
            (source_dir / name).touch()
        tsv = self.cache / "list.tsv"
        tsv.write_text(f"{frame.HEADER}\nbad.ARW\t{CAPTURE}\ngood.ARW\t{CAPTURE}\n", encoding="utf-8")
        smb = FakeSmb({"20261212-bad.jpg": 2, "old.JPG": 3})
        summary = frame.Summary()
        with (patch.object(frame.gpu_export, "render_auto",
                           side_effect=[ValueError("bad RAW"), (Image.new("RGB", (20, 30)), {"gpu": "busy"})]),
              patch.object(frame.subprocess, "run", side_effect=smb),
              redirect_stderr(io.StringIO())):
            frame.run(tsv, self.cache / "no.db", source_dir, self.cache / "cache",
                      summary=summary, now=NOW, dry_run=False, limit=None)
        self.assertEqual((summary.listed, summary.in_window, summary.rendered, summary.unchanged,
                          summary.uploaded, summary.deleted, summary.failed), (2, 2, 1, 0, 1, 1, 1))
        self.assertEqual(summary.on_gpu, 0)  # A CPU fallback still renders but is not counted as GPU.
        self.assertEqual(set(smb.files), {"20261212-bad.jpg", "20261212-good.jpg"})

    def test_dry_run_never_writes_cache_or_calls_smb(self):
        (self.cache / "a.ARW").touch()
        tsv = self.cache / "list.tsv"
        tsv.write_text(f"{frame.HEADER}\na.ARW\t{CAPTURE}\n", encoding="utf-8")
        cache = self.cache / "dry-cache"
        with (patch.object(frame.subprocess, "run") as smb,
              patch.object(frame.gpu_export, "render_auto") as render,
              redirect_stdout(io.StringIO()) as stdout):
            frame.run(tsv, self.cache / "no.db", self.cache, cache,
                      summary=frame.Summary(), now=NOW, dry_run=True, limit=1)
        self.assertIn("would render", stdout.getvalue())
        self.assertFalse(cache.exists())
        smb.assert_not_called()
        render.assert_not_called()
