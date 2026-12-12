import errno
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest import mock

import rawpy

import photo_cull as pc


class CheckRawTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_check_raw_decodes_libraw_errors(self):
        path = self.root / "broken.CR3"
        for error in (rawpy.LibRawDataError, rawpy.LibRawIOError, rawpy.LibRawFileUnsupportedError):
            with self.subTest(error=error.__name__):
                with mock.patch.object(pc, "_unpack_raw", side_effect=error(b"data corrupted at 123")) as unpack:
                    self.assertEqual(pc.check_raw(path), ("damaged", "data corrupted at 123"))
                unpack.assert_called_once_with(path)

    def test_check_raw_success_unpacks_sensor_data(self):
        path = self.root / "original.CR3"
        path.write_bytes(b"original")
        raw = mock.MagicMock()
        shape = mock.PropertyMock(return_value=(4000, 6000))
        type(raw.raw_image_visible).shape = shape
        reader = mock.MagicMock()
        reader.__enter__.return_value = raw

        with mock.patch.object(rawpy, "imread", return_value=reader) as imread:
            self.assertEqual(pc.check_raw(path), ("ok", None))
        imread.assert_called_once()
        raw.unpack.assert_called_once_with()
        shape.assert_called_once_with()

    def test_check_raw_ignores_non_raw_and_missing_files(self):
        with mock.patch.object(rawpy, "imread") as imread:
            self.assertIsNone(pc.check_raw(self.root / "preview.jpg"))
            self.assertIsNone(pc.check_raw(self.root / "missing.CR3"))
        imread.assert_not_called()

    def test_check_raw_ignores_os_errors(self):
        for error in (PermissionError(), OSError(errno.EIO, "mount dropped")):
            with self.subTest(error=error):
                with mock.patch.object(pc, "_unpack_raw", side_effect=error):
                    self.assertIsNone(pc.check_raw(self.root / "original.CR3"))


class RawCheckDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "index.db"

    def cli(self, *argv):
        args = pc.build_parser().parse_args([*(str(arg) for arg in argv), "--db", str(self.db)])
        out = io.StringIO()
        with redirect_stdout(out):
            args.func(args)
        return out.getvalue()

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT status, verdict, raw_check, raw_check_msg, raw_checked_at "
                                "FROM images ORDER BY path").fetchall()

    def test_raw_check_command_backfills_and_can_force_a_recheck(self):
        folder = self.root / "2024_04%14"
        other = self.root / "2024x04y14"
        originals = [folder / name for name in ("01.CR3", "02.arw", "03.NEF", "04.DNG", "05.jpg", "06.CR3")]
        originals.append(other / "07.RAF")
        first, broken, missing, checked, _, _, outside = originals
        statuses = ["ok", "ok", "ok", "ok", "ok", "error", "ok"]
        results = dict.fromkeys(originals, ("ok", None))
        results[broken] = ("damaged", "data corrupted at 123")
        results[missing] = None
        with closing(pc.connect(self.db)) as conn, conn:
            conn.executemany("INSERT INTO images(path, status, verdict) VALUES (?, ?, 'keep')",
                             [(str(p), status) for p, status in zip(originals, statuses)])
            conn.execute("UPDATE images SET raw_check='ok' WHERE path=?", (str(checked),))

        with mock.patch.object(pc, "check_raw", side_effect=results.__getitem__) as check:
            self.assertIn("checked 1, ok 1, damaged 0, skipped 0", self.cli("raw-check", folder, "--limit", 1))
            check.assert_called_once_with(first)
            check.reset_mock()
            out = self.cli("raw-check", folder)
            self.assertEqual(check.call_args_list, [mock.call(broken), mock.call(missing)])
            self.assertIn("checked 1, ok 0, damaged 1, skipped 1", out)
            self.assertIn(f"{broken}: data corrupted at 123", out)
            current = self.rows()
            self.assertEqual([r[2] for r in current], ["ok", "damaged", None, "ok", None, None, None])
            self.assertEqual(current[1][3], "data corrupted at 123")
            self.assertTrue(current[1][4].endswith("+00:00"))
            self.assertEqual(current[2][2:], (None, None, None))
            self.assertIn("RAW checks: 2 ok / 1 damaged / 2 not checked", self.cli("status"))

            check.reset_mock()
            results[broken] = ("ok", None)
            out = self.cli("raw-check", "--force")
            self.assertEqual(check.call_args_list, [mock.call(p) for p in (first, broken, missing, checked, outside)])
            self.assertIn("checked 4, ok 4, damaged 0, skipped 1", out)
            current = self.rows()
            self.assertEqual([r[:2] for r in current], [(status, "keep") for status in statuses])
            self.assertEqual([r[2] for r in current], ["ok", "ok", None, "ok", None, None, "ok"])
            self.assertIsNone(current[1][3])

    def test_connect_migrates_raw_check_columns(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE images (path TEXT PRIMARY KEY, status TEXT, capture_ts REAL)")
            conn.execute("INSERT INTO images(path, status) VALUES ('original.CR3', 'ok')")
        with closing(pc.connect(self.db)) as conn:
            row = conn.execute("SELECT status, raw_check, raw_check_msg, raw_checked_at FROM images").fetchone()
        self.assertEqual(tuple(row), ("ok", None, None, None))


TRUNCATED_CR3 = Path(os.environ.get("DAN368_TRUNCATED_CR3", ""))


class RealRawCheckTests(unittest.TestCase):
    @unittest.skipUnless(TRUNCATED_CR3.is_file(), "DAN368_TRUNCATED_CR3 does not point to a file")
    def test_truncated_cr3(self):
        result = pc.check_raw(TRUNCATED_CR3)
        self.assertIsNotNone(result)
        self.assertEqual(result[0], "damaged")
