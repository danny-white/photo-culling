"""Exercise stack selection and DNG bookkeeping without a GPU or a live photo library."""
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import merge_pipeline as pipeline


def previews_path(cache, path, edge):
    return pipeline.previews.preview_path(cache, str(path), edge)


def frames(folder, kind, count):
    rows = []
    bracket = kind == "hdr"
    for i in range(count):
        # The counter rolls over mid-bracket, so sorting names would reorder the sources.
        number = (99999 + i) % 100000 if bracket else 100 + i
        name = f"DSC{number:05d}.ARW"
        rows.append(dict(
            rowid=(1 if bracket else 11) + i, filename=name, path=str(folder / name),
            capture_ts=100 + i * 0.5 if bracket else 200 + i, camera="Sony", lens="35mm",
            drive="bracket" if bracket else "single", seq=i + 1 if bracket else 0,
            ev=(0, -2, 2)[i % 3] if bracket else 0, status="ok",
        ))
    return rows


def sweep(a, b):
    return 0, 0.2, 0.1


def write_dng(paths, tmp):
    tmp.write_bytes(b"dummy dng")
    return {"ok": True, "frames": len(paths), "dng_path": str(tmp)}


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path("/Pictures/2026/2026-10-01")
        self.hdr = frames(self.folder, "hdr", 3)
        self.pano = frames(self.folder, "pano", 4)

    def test_hdr_order_and_existing_key(self):
        rows = self.hdr[::-1]
        candidate, = pipeline.eligible_merge_candidates(rows, set())
        self.assertEqual(candidate, {
            "kind": "hdr", "folder": str(self.folder),
            "source_key": "DSC00000.ARW,DSC00001.ARW,DSC99999.ARW",
            "source_ids": [1, 2, 3],
            "source_paths": [Path(r["path"]) for r in self.hdr],
            "output_file": "DSC99999-HDR.dng", "lead_capture_ts": 100,
            "camera": "Sony", "lens": "35mm",
        })
        existing = {("hdr", candidate["source_key"])}
        self.assertEqual(pipeline.eligible_merge_candidates(rows, existing), [])

    def test_hdr_rejects_short_identical_or_missing_ev_and_inferred_brackets(self):
        inferred = [dict(row, drive=None, exposure_flag=flag, mean_lum=lum)
                    for row, flag, lum in zip(self.hdr, ["ok", "under", "over"], [100, 20, 200])]
        for rows in (self.hdr[:2], [dict(r, ev=1) for r in self.hdr],
                     [self.hdr[0], *(dict(r, ev=None) for r in self.hdr[1:])], inferred):
            with self.subTest(rows=rows):
                self.assertEqual(pipeline.eligible_merge_candidates(rows, set()), [])

    def test_three_frame_pano_requires_every_peak_four_frames_use_stack_threshold(self):
        for count, peaks, expected in ((3, [0.08, 0.12], True), (3, [0.12, 0.079], False),
                                       (3, [0.04, 0.1], False), (4, [0.04] * 3, True)):
            with self.subTest(peaks=peaks):
                measure = Mock(side_effect=[(0, 0.2, peak) for peak in peaks])
                result = pipeline.eligible_merge_candidates(self.pano[:count], set(), measure)
                self.assertEqual(len(result), int(expected))
                self.assertEqual(measure.call_count, count - 1)
                if expected:
                    self.assertEqual(result[0]["kind"], "pano")
                    self.assertEqual(result[0]["output_file"], f"DSC0010{count - 1}-Pano.dng")
        self.assertEqual(pipeline.eligible_merge_candidates(self.pano[:3], set()), [])

    def test_a_sweep_shot_as_one_press_is_merged(self):
        rows = [dict(self.pano[0], rowid=50 + i, filename=f"DSC0020{i}.ARW", path=str(self.folder / f"DSC0020{i}.ARW"),
                     capture_ts=1000 + i, drive="continuous", seq=i + 1, phash=("0" if i % 2 else "f") * 16)
                for i in range(6)]
        found = pipeline.eligible_merge_candidates(rows, set(), lambda a, b: (0, 0.2, 0.2))
        self.assertEqual([(c["kind"], len(c["source_paths"]), c["output_file"]) for c in found],
                         [("pano", 6, "DSC00205-Pano.dng")])

    def test_a_burst_over_in_under_two_seconds_is_not_a_sweep(self):
        for step, expected in ((0.2, 0), (0.6, 0), (0.7, 1), (1, 1)):
            with self.subTest(step=step):
                rows = [dict(row, capture_ts=200 + i * step) for i, row in enumerate(self.pano)]
                self.assertEqual(len(pipeline.eligible_merge_candidates(rows, set(), sweep)), expected)

    def test_lightroom_output_matches_any_source_stem(self):
        for rows, name in ((self.hdr, "DSC00000-HDR.dng"), (self.pano, "DSC00101-Pano.dng"),
                           (self.hdr, "dsc00001-hDr.TIF"), (self.pano, "DSC00102-Pano-2.DNG")):
            with self.subTest(name=name):
                output = dict(rows[0], filename=name, path=str(self.folder / name),
                              rowid=25, capture_ts=rows[0]["capture_ts"] + 0.1)
                self.assertEqual(pipeline.eligible_merge_candidates(rows + [output], set(), sweep), [])

    def test_stage_path(self):
        inbox = Path("/inbox")
        self.assertEqual(pipeline.stage_output_path(inbox, str(self.folder), "x.dng"),
                         inbox / "merges/2026/2026-10-01/x.dng")
        self.assertEqual(pipeline.stage_output_path(inbox, "/Pictures/travel", "x.dng"),
                         inbox / "merges/misc/travel/x.dng")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.folder = root / "Pictures/2026/2026-10-01"
        self.folder.mkdir(parents=True)
        self.inbox = root / "inbox"
        self.cache = root / "cache"
        self.cache.mkdir()
        self.db = root / "test.db"
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("""
            CREATE TABLE images (
                path TEXT PRIMARY KEY, filename TEXT, status TEXT, capture_ts REAL, camera TEXT,
                lens TEXT, drive TEXT, seq INTEGER, ev REAL, size INTEGER, mtime REAL, processed_at TEXT
            )
        """)
        self.hdr = frames(self.folder, "hdr", 3)
        self.pano = frames(self.folder, "pano", 4)
        self.insert(self.hdr + self.pano)
        self.preview = Mock()

    def insert(self, rows):
        with self.conn:
            self.conn.executemany("""
                INSERT INTO images (rowid, path, filename, status, capture_ts, camera, lens, drive, seq, ev)
                VALUES (:rowid, :path, :filename, :status, :capture_ts, :camera, :lens, :drive, :seq, :ev)
            """, rows)

    def run_folder(self, **kwargs):
        options = dict(measure=sweep, hdr_fn=write_dng, pano_fn=write_dng,
                       use_gpu_lease=False, preview_fn=self.preview, cache_dir=self.cache)
        options.update(kwargs)
        return pipeline.run_merge_for_folder(self.conn, str(self.folder), self.inbox, **options)

    def records(self):
        return self.conn.execute("SELECT * FROM merges ORDER BY kind").fetchall()

    def image(self, path):
        return self.conn.execute("SELECT rowid, * FROM images WHERE path=?", (str(path),)).fetchone()

    def test_schema_and_dry_run(self):
        pipeline.ensure_merges_schema(self.conn)
        pipeline.ensure_merges_schema(self.conn)
        columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(merges)")]
        self.assertEqual(columns, "id kind folder source_key source_ids output_file staged_path "
                                  "final_path version status error_msg stats_json created_at".split())
        result = self.run_folder(dry_run=True)
        self.assertEqual(result["outputs"], ["DSC99999-HDR.dng", "DSC00103-Pano.dng"])
        self.assertEqual(self.records(), [])
        self.assertFalse(self.inbox.exists())
        self.preview.assert_not_called()

    def test_files_carry_the_version_the_database_has(self):
        # hdr-v6 was first built with v5 written into its files.
        code = Path(pipeline.__file__).with_name("hdr_merge.py").read_text()
        version = pipeline.VERSIONS["hdr"].removeprefix("hdr-")
        self.assertIn(f'software="CullingBay HDR {version}"', code)

    def test_atomic_staging_metadata_and_idempotency(self):
        hdr, pano = Mock(side_effect=write_dng), Mock(side_effect=write_dng)
        with patch.object(pipeline.os, "replace", wraps=os.replace) as replace:
            result = self.run_folder(hdr_fn=hdr, pano_fn=pano)
        self.assertEqual(result["ok"], 2)
        self.assertEqual(replace.call_count, 2)
        self.assertEqual(len(self.records()), 2)
        for record, fn, rows, version in zip(self.records(), [hdr, pano], [self.hdr, self.pano],
                                             ["hdr-v6", "pano-v5"]):
            staged = self.inbox / "merges/2026/2026-10-01" / record["output_file"]
            tmp = Path(str(staged) + ".tmp.dng")
            fn.assert_called_once_with([Path(r["path"]) for r in rows], tmp)
            replace.assert_any_call(tmp, staged)
            self.assertFalse(tmp.exists())
            self.assertEqual(staged.read_bytes(), b"dummy dng")
            self.assertEqual(record["staged_path"], str(staged))
            self.assertIsNone(record["final_path"])
            self.assertEqual(record["status"], "ok")
            self.assertEqual(record["version"], version)
            self.assertEqual(json.loads(record["source_ids"]), [r["rowid"] for r in rows])
            self.assertEqual(json.loads(record["stats_json"])["dng_path"], str(staged))
            self.assertIsNone(record["error_msg"])
            self.assertTrue(record["created_at"])
            image = self.image(staged)
            self.assertEqual(image["filename"], staged.name)
            self.assertEqual(image["status"], "ok")
            self.assertAlmostEqual(image["capture_ts"], rows[0]["capture_ts"] + 0.1)
            self.assertEqual((image["camera"], image["lens"]), ("Sony", "35mm"))
            self.assertEqual(image["mtime"], staged.stat().st_mtime)
            self.assertEqual(image["size"], staged.stat().st_size)
            self.assertTrue(image["processed_at"])
            self.preview.assert_any_call(staged)
        self.assertEqual(self.run_folder(hdr_fn=hdr, pano_fn=pano)["candidates"], 0)
        self.assertEqual(len(self.records()), 2)
        self.assertEqual((hdr.call_count, pano.call_count, self.preview.call_count), (1, 1, 2))

    def test_redo_restages_one_kind_in_place_and_drops_stale_previews(self):
        self.assertEqual(self.run_folder()["ok"], 2)
        before = {r["kind"]: dict(r) for r in self.records()}
        pano_staged = Path(before["pano"]["staged_path"])
        image_id = self.image(pano_staged)["rowid"]
        stale = [previews_path(self.cache, pano_staged, e) for e in pipeline.previews.SIZES.values()]
        for f in stale:
            f.write_bytes(b"old preview")

        def restitch(paths, output):
            Path(output).write_bytes(b"new pano")
            return {"ok": True, "pipeline": "hugin", "dng_path": str(output)}
        hdr = Mock(side_effect=write_dng)
        result = self.run_folder(hdr_fn=hdr, pano_fn=restitch, redo=("pano",))
        self.assertEqual((result["candidates"], result["ok"]), (1, 1))
        hdr.assert_not_called()
        after = {r["kind"]: dict(r) for r in self.records()}
        self.assertEqual(after["hdr"], before["hdr"])
        self.assertEqual(after["pano"]["id"], before["pano"]["id"])
        self.assertEqual(after["pano"]["version"], "pano-v5")
        self.assertEqual(json.loads(after["pano"]["stats_json"])["pipeline"], "hugin")
        self.assertEqual(pano_staged.read_bytes(), b"new pano")
        self.assertEqual(self.image(pano_staged)["rowid"], image_id)
        self.assertFalse(any(f.exists() for f in stale))
        self.assertEqual(self.run_folder()["candidates"], 0)

    def test_failed_redo_keeps_previous_file_record_and_preview(self):
        self.run_folder()
        before = dict(self.records()[1])
        path = Path(before["staged_path"])
        preview = previews_path(self.cache, path, 320)
        preview.write_bytes(b"previous")
        with self.assertLogs(pipeline.log, "ERROR"):
            result = self.run_folder(pano_fn=Mock(side_effect=RuntimeError("no match")), redo=("pano",))
        self.assertEqual(result["errors"], 1)
        self.assertEqual(before, dict(self.records()[1]))
        self.assertEqual(path.read_bytes(), b"dummy dng")
        self.assertEqual(preview.read_bytes(), b"previous")

    def test_failed_commit_restores_the_previous_staged_dng(self):
        self.run_folder()
        before = dict(self.records()[1])
        staged = Path(before["staged_path"])
        tmp = staged.with_suffix(".tmp")
        tmp.write_bytes(b"replacement")
        # A deferred check fails on commit, after the new DNG is already in place.
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("CREATE TABLE dependency (ref INTEGER REFERENCES merges(id) "
                          "DEFERRABLE INITIALLY DEFERRED)")

        def update():
            self.conn.execute("UPDATE merges SET version='new' WHERE kind='pano'")
            self.conn.execute("INSERT INTO dependency VALUES (-1)")

        with self.assertRaises(sqlite3.IntegrityError):
            pipeline.publish_staged(self.conn, tmp, staged, update)
        self.assertFalse(tmp.exists())
        self.assertEqual(staged.read_bytes(), b"dummy dng")
        self.assertEqual(before, dict(self.records()[1]))

    def test_redetected_sweep_retires_previous_membership(self):
        self.run_folder()
        self.conn.execute("UPDATE merges SET source_key='old' WHERE kind='pano'")
        self.assertEqual(self.run_folder()["ok"], 1)
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT status FROM merges WHERE kind='pano' ORDER BY id")], ["superseded", "ok"])

    def test_manual_rebuild_uses_ordered_subset_and_stable_stack(self):
        from review import panorama
        self.run_folder()
        record = self.records()[1]
        path = Path(record["staged_path"])
        rowid = self.image(path)["rowid"]
        for row in self.pano:
            Path(row["path"]).touch()
        ids = json.loads(record["source_ids"])
        job = dict(id=rowid, revision=record["created_at"], included=ids[:3][::-1], full=True)
        for bad in ([ids[0]] * 3, ids[:2], ids[:2] + [1000], ids[:2] + [True]):
            with self.assertRaises(ValueError):
                panorama.validate(record, dict(job, included=bad), self.inbox)
        directory = self.cache / "jobs"
        panorama.enqueue(directory, rowid, job["revision"], job["included"], True)
        with self.assertRaises(ValueError):
            panorama.enqueue(directory, rowid, job["revision"], ids, True)

        def render(paths, tmp, half_size):
            self.assertFalse(half_size)
            self.assertEqual(paths, [Path(row["path"]) for row in self.pano[:3]])
            self.assertEqual(path.read_bytes(), b"dummy dng")
            tmp.write_bytes(b"full-size")
            return {"ok": True, "weak_frames": [1], "frames_used": 3}

        with patch.object(pipeline, "_gpu_lease") as lease:
            panorama.render(self.conn, self.inbox, job, render, self.cache)
        lease.assert_not_called()
        self.assertEqual(path.read_bytes(), b"full-size")
        updated = panorama.lookup(self.conn, rowid)
        self.assertEqual(updated["source_key"], record["source_key"])
        metadata = panorama.metadata(dict(updated), [{"id": i, "file": f"{i}.ARW"} for i in ids], self.cache)
        self.assertEqual(metadata["weak"], [ids[1]])
        self.assertEqual(metadata["included"], ids[:3])
        self.assertTrue(metadata["full"])
        with self.assertRaises(ValueError):
            panorama.validate(updated, job, self.inbox)

    def test_only_direct_children_and_existing_image_updated_in_place(self):
        nested = frames(self.folder / "subfolder", "hdr", 3)
        self.insert([dict(row, rowid=row["rowid"] + 30, capture_ts=row["capture_ts"] + 500)
                     for row in nested])
        staged = pipeline.stage_output_path(self.inbox, str(self.folder), "DSC99999-HDR.dng")
        self.conn.execute("INSERT INTO images (path, status) VALUES (?, 'pending')", (str(staged),))
        original_id = self.image(staged)["rowid"]
        self.assertEqual(self.run_folder()["ok"], 2)
        updated = self.image(staged)
        self.assertEqual((updated["rowid"], updated["status"]), (original_id, "ok"))
        self.assertEqual(updated["filename"], staged.name)

    def test_default_pano_measure_uses_local_thumbnails(self):
        import numpy as np
        from PIL import Image

        # Slide a fixed texture horizontally. Each pair has a strong correlation peak.
        texture = np.random.default_rng(42).integers(0, 255, (80, 200), dtype=np.uint8)
        thumbs = [Image.fromarray(texture[:, i:i + 100]) for i in (0, 15, 30, 45)]
        with patch.object(Image, "open", side_effect=thumbs) as read:
            result = self.run_folder(measure=None, dry_run=True)
        self.assertEqual(read.call_count, 4)
        self.assertIn("DSC00103-Pano.dng", result["outputs"])

    def test_failure_cleans_temp_continues_and_retries_in_place(self):
        def broken(paths, tmp):
            tmp.write_bytes(b"partial")
            raise RuntimeError("decode failed")

        with self.assertLogs(pipeline.log, "ERROR"):
            result = self.run_folder(hdr_fn=broken)
        self.assertEqual((result["ok"], result["errors"]), (1, 1))
        failed, success = self.records()
        self.assertEqual((failed["status"], failed["error_msg"]), ("error", "decode failed"))
        self.assertEqual(success["status"], "ok")
        staged = pipeline.stage_output_path(self.inbox, str(self.folder), failed["output_file"])
        self.assertFalse(staged.exists())
        self.assertIsNone(self.image(staged))
        self.assertFalse(list(self.inbox.rglob("*.tmp.dng")))
        self.preview.assert_called_once_with(Path(success["staged_path"]))
        self.assertEqual(self.run_folder()["ok"], 1)
        retried, _ = self.records()
        self.assertEqual(retried["id"], failed["id"])
        self.assertEqual(retried["status"], "ok")
        self.assertIsNone(retried["error_msg"])

    def test_returned_pano_error_and_preview_failure(self):
        self.preview.side_effect = OSError("preview unavailable")
        with self.assertLogs(pipeline.log, "WARNING"):
            self.run_folder(pano_fn=lambda paths, tmp: {"ok": False, "error": "no matches"})
        hdr, pano = self.records()
        self.assertEqual(hdr["status"], "ok")
        self.assertEqual((pano["status"], pano["error_msg"]), ("error", "no matches"))
        self.assertEqual(self.preview.call_count, 1)

    def test_refused_or_missing_scheduler_merges_on_the_cpu(self):
        import gpu_queue
        import types

        class ForbiddenError(Exception):
            pass

        def refused(*args, **kwargs):
            raise ForbiddenError("priority_or_profile_forbidden")

        for cause in (dict(side_effect=refused), dict(side_effect=ImportError("scheduler missing")),
                      dict(side_effect=lambda *a, **k: contextlib.nullcontext(gpu_queue._NullLease(skipped=True)))):
            devices = []

            def hdr(paths, tmp, device="cuda"):
                devices.append(device)
                return write_dng(paths, tmp)
            with self.subTest(cause=cause), patch("gpu_queue.lease", **cause), \
                    patch.object(pipeline.previews, "ensure_previews", create=True) as preview:
                result = self.run_folder(use_gpu_lease=True, preview_fn=None, hdr_fn=hdr, redo=("hdr", "pano"))
                self.assertEqual((result["ok"], result["errors"]), (2, 0))
                self.assertEqual(devices, ["cpu"])
                self.assertEqual(preview.call_count, 2)

    def test_only_hdr_asks_for_the_gpu_and_as_ingest(self):
        granted = Mock(skipped=False)
        with patch("gpu_queue.lease", side_effect=lambda *a, **k: contextlib.nullcontext(granted)) as lease:
            self.assertEqual(self.run_folder(use_gpu_lease=True)["ok"], 2)
        lease.assert_called_once()
        self.assertEqual(lease.call_args.args, ("photo-ingest", "photo-merge.v1"))
        self.assertEqual(lease.call_args.kwargs["priority"], "background")
        granted.finish.assert_called_once_with("ok", "unknown", 1)

    def test_comparison_pictures_of_failed_and_replaced_merges_are_deleted(self):
        from review import hdr_render
        assets = self.inbox.parent / "assets"
        keys = iter(c * 32 for c in "abcdef")

        def hdr(paths, tmp):
            key = next(keys)
            (assets / key).mkdir(parents=True)
            return dict(write_dng(paths, tmp), inspection={"key": key})

        def left():
            return sorted(p.name[0] for p in assets.iterdir())
        with patch.object(hdr_render, "ASSETS", assets):
            with patch.object(pipeline.os, "replace", side_effect=OSError("inbox gone")), \
                    self.assertLogs(pipeline.log, "ERROR"):
                self.assertEqual(self.run_folder(hdr_fn=hdr)["errors"], 2)
            self.assertEqual(left(), [])
            self.assertEqual(self.run_folder(hdr_fn=hdr)["ok"], 2)
            self.assertEqual(left(), ["b"])
            self.assertEqual(self.run_folder(hdr_fn=hdr, redo=("hdr",))["ok"], 1)
            self.assertEqual(left(), ["c"])

    def test_reconcile_disk_and_already_indexed_file(self):
        self.run_folder()
        reconcile = pipeline.reconcile_moved_merges
        self.assertEqual(reconcile(self.conn, self.folder), 0)
        hdr, pano = self.records()
        hdr_final = self.folder / hdr["output_file"]
        pano_final = self.folder / pano["output_file"]
        original_id = self.image(hdr["staged_path"])["rowid"]
        Path(hdr["staged_path"]).rename(hdr_final)
        self.conn.execute("INSERT INTO images (path, filename, status) VALUES (?, ?, 'ok')",
                          (str(pano_final), pano_final.name))
        indexed_id = self.image(pano_final)["rowid"]
        self.assertEqual(reconcile(self.conn, self.folder), 2)
        self.assertEqual(reconcile(self.conn, self.folder), 0)
        self.assertEqual(self.image(hdr_final)["rowid"], original_id)
        self.assertEqual(self.image(pano_final)["rowid"], indexed_id)
        for record in self.records():
            self.assertEqual(record["final_path"], str(self.folder / record["output_file"]))
            self.assertIsNone(self.image(record["staged_path"]))
        self.assertEqual(self.run_folder()["candidates"], 0)

    def test_backfill_cli_limits_dry_run_and_leaves_db_untouched(self):
        run = subprocess.run([sys.executable, pipeline.__file__, "--db", str(self.db),
                              "--backfill", "--inbox", str(self.inbox), "--dry-run",
                              "--no-gpu-lease", "--limit", "1"],
                             check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(run.stdout)["outputs"], ["DSC99999-HDR.dng"])
        self.assertFalse(self.inbox.exists())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='merges'").fetchone())


if __name__ == "__main__":
    unittest.main()
