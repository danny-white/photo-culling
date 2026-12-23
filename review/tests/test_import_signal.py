"""Run the host and ingest watchers with a temp share and a stub systemctl."""

import io
import json
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from ops import import_signal
from review.tests.test_watch_ingest import ROOT, STUB_FIND, STUB_PY, WatcherCase


HELPER = ROOT / "ops" / "import_signal.py"

STUB_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >> "${0%/*}/systemctl.log"
case "$2" in
    show)
        if [ -f "${0%/*}/unit-state" ]; then cat "${0%/*}/unit-state"
        else echo inactive; fi ;;
    start)
        [ ! -f "${0%/*}/start-fails" ] ;;
    *) exit 1 ;;
esac
"""


class ImportSignal(WatcherCase):
    def setUp(self):
        super().setUp()
        self.manifests = self.root / "ImportManifests"
        self.manifests.mkdir()
        self.trial = self.root / "trial_out"
        self.request = self.trial / import_signal.REQUEST
        self.state = self.trial / import_signal.STATE
        self.systemctl = self.bin / "systemctl"
        self.write_exec(self.systemctl, STUB_SYSTEMCTL)

    def host(self, *args):
        result = subprocess.run(
            [sys.executable, str(HELPER), "watch", "--once", "--no-check-mount",
             "--mount", str(self.root), "--library", str(self.lib), "--manifests",
             str(self.manifests), "--trial-out", str(self.trial), "--systemctl",
             str(self.systemctl), *args],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def watcher(self, **overrides):
        args = dict(mount=self.root, library=self.lib, manifests=self.manifests, trial_out=self.trial,
                    check_mount=False, systemctl=str(self.systemctl), verify_for=600, probe_timeout=2)
        self.trial.mkdir(exist_ok=True)
        return import_signal.Watcher(SimpleNamespace(**(args | overrides)))

    def poll(self, **overrides):
        result = super().poll(IMPORT_SIGNAL_PY=sys.executable, IMPORT_SIGNAL_REQUEST=self.request,
                              INGEST_LOCK=self.trial / import_signal.LOCK, INGEST_LOCK_WAIT=0, **overrides)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def record(self, import_id, *files, state="complete", extra=()):
        entries = [dict(dest_rel=str(file.relative_to(self.lib)), size=file.stat().st_size,
                        outcome="copied", state="done", kind="raw") for file in files]
        filename = self.manifests / (import_id + ".json")
        tmp = filename.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(version=1, import_id=import_id, state=state,
                                       files=[*entries, *extra])))
        tmp.replace(filename)

    def starts(self):
        log = self.bin / "systemctl.log"
        return [line for line in log.read_text().splitlines() if " start " in line] if log.exists() else []

    def wait_for(self, path):
        until = time.monotonic() + 5
        while not path.exists() and time.monotonic() < until:
            time.sleep(.01)
        self.assertTrue(path.exists(), path)

    def hold_tagging(self):
        self.write_exec(self.py, STUB_PY.split("\n", 1)[0] + """
if [ "$1" = photo_cull.py ] && [ "$2" = run ] && mkdir "$STUB_DIR/tagging" 2>/dev/null; then
    for ((i=0; i<500; i++)); do
        [ ! -f "$STUB_DIR/release" ] || break
        sleep .02
    done
fi
""" + STUB_PY.split("\n", 1)[1])

    def test_partial_copy_waits_for_all_listed_files_and_sizes(self):
        self.host()
        shoot = self.folder("2026-12-13", n=1, dir_age=0)
        raw = shoot / "IMG_0000.ARW"
        other = self.add_file(shoot, "clip.mov", 600, size=7)
        self.record("partial", raw, other)
        other.unlink()
        self.host()
        self.assertEqual(self.starts(), [])
        self.assertFalse(self.request.exists())
        self.add_file(shoot, other.name, 600, size=6)
        self.host()
        self.assertEqual(self.starts(), [])
        self.add_file(shoot, other.name, 600, size=7)
        self.host()
        self.assertEqual(len(self.starts()), 1)
        self.poll()
        self.assertEqual(self.runs(), [shoot.name])

    def test_import_waives_the_wait_only_for_the_named_folder(self):
        self.host()
        shoot = self.folder("2026-12-14", n=1, age=600, dir_age=0)
        unrelated = self.folder("2026-12-15", n=1, age=600, dir_age=0)
        extra = [dict(dest_rel=name, size=1, state="done", outcome="copied") for name in
                 (None, "../2026/2026-12-15/IMG_0000.ARW", "2025/2026-12-15/IMG_0000.ARW",
                  str(unrelated / "IMG_0000.ARW"))]
        self.record("done", *shoot.iterdir(), extra=extra)
        self.host()
        self.assertEqual(self.starts(), ["--user start --no-block photo-cull-ingest.service"])
        self.poll()
        self.assertEqual(self.runs(), [shoot.name])
        self.assertFalse(self.request.exists())
        self.clear_calls()
        self.touch_dir(shoot, 0)
        self.record("same-card-again", *shoot.iterdir())
        self.host()
        self.poll()
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.marker_text(shoot), self.signature(shoot))

    def test_missing_record_keeps_the_normal_quiet_window(self):
        shoot = self.folder("2026-12-16", n=1, age=3600, dir_age=0)
        self.host()
        self.poll()
        self.assertEqual(self.starts(), [])
        self.assertEqual(self.runs(), [])
        self.touch_dir(shoot, 3600)
        self.poll()
        self.assertEqual(self.runs(), [shoot.name])

    def test_baseline_existing_records_but_notice_an_incomplete_record_replaced(self):
        done = self.folder("2026-12-16", n=1, dir_age=0)
        resumed = self.folder("2026-12-17", n=1, dir_age=0)
        self.record("old", *done.iterdir())
        self.record("resume", *resumed.iterdir(), state="incomplete")
        self.host()
        self.host()
        self.assertEqual(self.starts(), [])
        self.record("resume", *resumed.iterdir())
        self.host()
        self.poll()
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.runs(), [resumed.name])

    def test_pending_record_and_dispatch_survive_restarts(self):
        self.host()
        shoot = self.folder("2026-12-18", n=1, dir_age=0)
        photo = next(shoot.iterdir())
        self.record("pending", photo)
        photo.unlink()
        self.host()
        self.assertEqual(self.starts(), [])
        self.add_file(shoot, photo.name, 600)
        self.host()
        self.assertTrue(self.request.exists())
        self.host()
        self.assertEqual(len(self.starts()), 1)
        self.poll()
        self.assertEqual(self.runs(), [shoot.name])
        self.record("pending", photo)
        self.host()
        self.assertEqual(len(self.starts()), 1)
        # Losing the host checkpoint starts a fresh baseline.
        self.state.write_text('{"version":1,"records":{"bad":null}}')
        self.host()
        self.assertEqual(len(self.starts()), 1)

    def test_outage_does_not_checkpoint_or_repeat_logs(self):
        watcher = self.watcher(check_mount=True)
        lines = io.StringIO()
        with redirect_stdout(lines):
            self.assertFalse(watcher.poll())  # a plain temp directory is no mount
            self.assertFalse(watcher.poll())
            self.assertFalse(self.state.exists())
            shoot = self.folder("2026-12-19", n=1, dir_age=0)
            self.record("already-there", *shoot.iterdir())
            with patch.object(type(self.root), "is_mount", return_value=True):
                self.assertTrue(watcher.poll())
                checkpoint = self.state.read_text()
                offline = self.lib.with_name("offline")
                self.lib.rename(offline)
                self.assertFalse(watcher.poll())
                self.assertEqual(self.state.read_text(), checkpoint)
                self.assertFalse(watcher.poll())
                offline.rename(self.lib)
                new = self.add_file(shoot, "new.ARW", 600)
                self.record("during-outage", new)
                self.assertTrue(watcher.poll())
        self.assertEqual(lines.getvalue().count("waiting for Passport:"), 2)
        self.assertEqual(lines.getvalue().count("can read Passport again"), 2)
        self.assertEqual(len(self.starts()), 1)

    def test_a_slow_share_keeps_only_one_read_outstanding(self):
        watcher = self.watcher(probe_timeout=.02)
        release = threading.Event()
        original_scan = import_signal.scan

        def blocked_scan(*args):
            release.wait(5)
            return original_scan(*args)

        with redirect_stdout(io.StringIO()), patch.object(import_signal, "scan", side_effect=blocked_scan) as scan:
            try:
                self.assertFalse(watcher.poll())
                self.assertFalse(watcher.poll())
                self.assertEqual(scan.call_count, 1)
                self.assertFalse(self.state.exists())
            finally:
                release.set()
                watcher.probe.result(timeout=5)
            self.assertTrue(watcher.poll())
        self.assertEqual(self.starts(), [])

    def test_an_import_arriving_during_ingest_waits_then_gets_a_new_start(self):
        self.host()
        shoot = self.folder("2026-12-20", n=1, dir_age=0)
        self.record("first", *shoot.iterdir())
        self.host()
        self.hold_tagging()
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(self.poll)
            try:
                self.wait_for(self.stub / "tagging")
                later = self.add_file(shoot, "next.ARW", 600)
                self.record("second", later)
                self.host()
                self.assertEqual(len(self.starts()), 1)
                self.assertFalse(self.request.exists())
            finally:
                (self.stub / "release").touch()
            running.result()
        # A container can still be shutting down after the shell releases the lock.
        (self.bin / "unit-state").write_text("activating\n")
        self.host()
        self.assertEqual(len(self.starts()), 1)
        (self.bin / "unit-state").unlink()
        self.host()
        self.poll()
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual(self.runs(), [shoot.name, shoot.name])

    def test_two_ingests_cannot_run_concurrently(self):
        shoot = self.folder("2026-12-21", n=1)
        self.hold_tagging()
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(self.poll)
            try:
                self.wait_for(self.stub / "tagging")
                calls = self.calls()
                self.poll()
                self.assertEqual(self.calls(), calls)
            finally:
                (self.stub / "release").touch()
            running.result()
        self.assertEqual(self.runs(), [shoot.name])

    def test_second_source_in_same_folder_keeps_the_wait(self):
        self.host()
        for number, name in enumerate((".DSC.JPG.a1B2c3", "unlisted.ARW", "recent.xmp"), 1):
            with self.subTest(name=name):
                shoot = self.folder(f"2026-12-2{number}", n=1, dir_age=0)
                self.record(f"complete-{number}", *shoot.iterdir())
                self.host()
                self.add_file(shoot, name, 3600)
                self.poll()
                self.assertEqual(self.runs(), [])
                self.assertIsNone(self.marker_text(shoot))

    def test_an_old_unlisted_photo_must_match_the_database(self):
        shoot = self.folder("2026-12-23", n=1, dir_age=0)
        old = self.add_file(shoot, "previous.ARW", 7200)
        args = (self.lib, str(shoot.relative_to(self.lib)), {"IMG_0000.ARW": 10}, self.db,
                {".arw"}, 900, time.time() + 901)
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE images (path TEXT PRIMARY KEY, mtime REAL, size INTEGER)")
            conn.execute("INSERT INTO images VALUES (?, ?, ?)",
                         (str(old.with_name("missing.ARW")), old.stat().st_mtime, old.stat().st_size))
            conn.commit()
            self.assertFalse(import_signal.allow_early(*args))
            conn.execute("UPDATE images SET path = ?", (str(old),))
            conn.commit()
            self.assertTrue(import_signal.allow_early(*args))

    def test_verification_shares_a_listing_and_idle_polls_do_not_read_records(self):
        watcher = self.watcher()
        self.assertTrue(watcher.poll())
        shoot = self.folder("2026-12-23", n=2, dir_age=0)
        for i, photo in enumerate(shoot.iterdir()):
            self.record(f"shared-{i}", photo)
        with patch.object(import_signal, "folder_files", wraps=import_signal.folder_files) as list_files:
            self.assertTrue(watcher.poll())
            list_files.assert_called_once_with(self.lib, str(shoot.relative_to(self.lib)))
        with patch.object(import_signal.json, "load", side_effect=AssertionError("idle read")):
            self.assertTrue(watcher.poll())
        self.assertEqual(len(self.starts()), 1)

    def test_disk_is_rechecked_just_before_tagging(self):
        self.host()
        shoot = self.folder("2026-12-24", n=1, dir_age=0)
        self.record("ready-at-scan", *shoot.iterdir())
        self.host()
        inject = """if mkdir "$STUB_DIR/first-find" 2>/dev/null; then
    :
else
    printf unfinished > "$1/.other.ARW.aBc123"
fi
"""
        first, rest = STUB_FIND.split("\n", 1)
        self.write_exec(self.bin / "find", first + "\n" + inject + rest)
        self.poll()
        self.assertEqual(len(self.finds()), 2)
        self.assertEqual(self.runs(), [])

    def test_failed_start_and_failed_tagging_do_not_trigger_again(self):
        self.host()
        shoot = self.folder("2026-12-25", n=1, dir_age=0)
        self.record("container-failure", *shoot.iterdir())
        (self.bin / "start-fails").touch()
        self.assertIn("leaving the request for the timer", self.host().stdout)
        self.host()
        self.assertEqual(len(self.starts()), 1)
        (self.bin / "start-fails").unlink()
        (self.stub / "rc.run").write_text("3")
        self.poll()  # the timer tries the durable request
        self.assertEqual(self.runs(), [shoot.name])
        self.assertIn("Ollama not answering", self.log_text())
        self.host()
        self.assertEqual(len(self.starts()), 1)
        self.assertFalse(self.request.exists())

    def test_unverified_record_expires_without_a_start(self):
        self.host()
        shoot = self.folder("2026-12-26", n=1, dir_age=0)
        photo = next(shoot.iterdir())
        self.record("missing-file", photo)
        photo.unlink()
        self.host("--verify-for", "0")
        self.add_file(shoot, photo.name, 600)
        self.host()
        self.assertEqual(self.starts(), [])
