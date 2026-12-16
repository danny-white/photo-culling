"""`run --reprocess-stale`: re-run ok rows whose prompt_version differs from the current prompt,
in place, without ever replacing a good result with an error. Temp DB, temp folders and a fake
Ollama client: the real model is never called. Run from the repo root:
    ./venv/bin/python -m unittest review.tests.test_reprocess_stale -v
"""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ollama
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import photo_cull as pc  # noqa: E402

OLD = "000000000000"          # any prompt_version that isn't the current prompt


class FakeClient:
    """Stands in for ollama.Client."""

    def __init__(self, *a, **kw):
        self.timeout = kw.get("timeout")

    def list(self):
        return {"models": []}


class Fixture(unittest.TestCase):
    """A temp library (two shoot folders), a temp DB, and a scripted analyze_vlm."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "t.db"
        self.a = self.root / "lib" / "2026" / "2026-01-01"
        self.b = self.root / "lib" / "2026" / "2026-01-02"
        for d in (self.a, self.b):
            d.mkdir(parents=True)
        self.calls = []                  # file names the model was asked about, in order
        self.script = []                 # per model call: an exception to raise, or None for success
        self.loaded = []                 # file names load_source was asked to open

        def fake_analyze(*args, **kwargs):
            self.calls.append(self.current)
            step = self.script.pop(0) if self.script else None
            if step is not None:
                raise step
            return pc.coerce_vlm({"caption": "a grey square"}), "fake-model"

        # process_one has no file name for analyze_vlm, so note it from load_source
        def load_and_note(path):
            self.current = path.name
            self.loaded.append(path.name)
            return Image.new("RGB", (64, 64), (120, 120, 120))

        patches = [
            mock.patch.object(pc, "load_source", load_and_note),
            mock.patch.object(pc, "analyze_vlm", fake_analyze),
            mock.patch.object(pc, "read_exif", lambda p: {"capture_ts": None, "camera": None, "lens": None}),
            mock.patch.object(pc, "harness_version", lambda: "test"),
            mock.patch.object(ollama, "Client", FakeClient),
            mock.patch.object(pc.time, "sleep"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    # helpers
    def put(self, folder, name, size=10):
        p = folder / name
        p.write_bytes(b"x" * size)
        return p

    def cli(self, *argv):
        """Run photo_cull's CLI in-process. Returns (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                args = pc.build_parser().parse_args([str(a) for a in argv])
                args.func(args)
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
                if isinstance(e.code, str):
                    err.write(e.code)
        return code, out.getvalue(), err.getvalue()

    def run_cli(self, *folders, extra=()):
        return self.cli("run", *folders, "--db", self.db, *extra)

    def register(self, *folders):
        conn = pc.connect(self.db)
        for f in folders:
            pc.register_targets(conn, f, recursive=True)
        conn.close()

    def set_row(self, path, **fields):
        conn = pc.connect(self.db)
        pc.upsert_result(conn, str(path), fields)
        conn.close()

    def rows(self):
        conn = pc.connect(self.db)
        try:
            return {Path(r["path"]).name: dict(r) for r in conn.execute("SELECT * FROM images")}
        finally:
            conn.close()

    def seed_ok(self, folder, name, prompt_version=OLD, caption="old caption"):
        """A photo already analysed fine under `prompt_version`."""
        p = self.put(folder, name)
        self.register(folder)
        self.set_row(p, status="ok", attempts=1, caption=caption, verdict="keep",
                     base_verdict="keep", quality_stars=4, prompt_version=prompt_version)
        return p


class ReprocessStale(Fixture):
    def test_stale_rows_rerun_and_current_ones_do_not(self):
        self.seed_ok(self.a, "stale.ARW")
        self.seed_ok(self.a, "current.ARW", prompt_version=pc.VLM_PROMPT_VERSION)
        self.seed_ok(self.a, "null.ARW", prompt_version=None)
        self.register(self.a)
        code, out, err = self.run_cli(self.a, extra=["--reprocess-stale"])
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(self.calls), ["null.ARW", "stale.ARW"])
        rows = self.rows()
        for n in ("stale.ARW", "null.ARW"):
            self.assertEqual(rows[n]["prompt_version"], pc.VLM_PROMPT_VERSION)
            self.assertEqual(rows[n]["caption"], "a grey square")
        self.assertEqual(rows["current.ARW"]["caption"], "old caption")
        self.assertNotIn("current.ARW", self.calls)

    def test_stale_rows_outside_the_named_folders_are_untouched(self):
        self.seed_ok(self.a, "mine.ARW")
        self.seed_ok(self.b, "theirs.ARW")
        self.register(self.a, self.b)
        self.run_cli(self.a, extra=["--reprocess-stale"])
        self.assertEqual(self.calls, ["mine.ARW"])
        self.assertEqual(self.rows()["theirs.ARW"]["prompt_version"], OLD)

    def test_limit_caps_the_number_processed(self):
        for n in ("1.ARW", "2.ARW", "3.ARW"):
            self.seed_ok(self.a, n)
        self.register(self.a)
        code, out, err = self.run_cli(self.a, extra=["--reprocess-stale", "--limit", "2"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls, ["1.ARW", "2.ARW"])
        rows = self.rows()
        self.assertEqual(rows["1.ARW"]["prompt_version"], pc.VLM_PROMPT_VERSION)
        self.assertEqual(rows["2.ARW"]["prompt_version"], pc.VLM_PROMPT_VERSION)
        # not reached: still a good old row, never flipped to pending
        self.assertEqual(rows["3.ARW"]["status"], "ok")
        self.assertEqual(rows["3.ARW"]["prompt_version"], OLD)
        self.assertEqual(rows["3.ARW"]["caption"], "old caption")

    def test_a_failed_rerun_keeps_the_previous_result_intact(self):
        p = self.seed_ok(self.a, "stale.ARW")
        before = self.rows()["stale.ARW"]
        self.script = [ValueError("bad json")]
        code, out, err = self.run_cli(self.a, extra=["--reprocess-stale"])
        self.assertEqual(code, 0, err)
        self.assertIn("KEPT previous result: json_parse", out)
        after = self.rows()["stale.ARW"]
        self.assertEqual(after, before)
        self.assertEqual(after["status"], "ok")
        self.assertEqual(after["caption"], "old caption")
        self.assertEqual(after["verdict"], "keep")
        self.assertEqual(after["prompt_version"], OLD)
        self.assertEqual(after["attempts"], 1)
        self.assertEqual(self.calls, ["stale.ARW"])

    def test_force_also_never_overwrites_a_good_result_with_an_error(self):
        self.seed_ok(self.a, "stale.ARW", prompt_version=pc.VLM_PROMPT_VERSION)
        self.script = [ValueError("bad json")]
        code, out, err = self.run_cli(self.a, extra=["--force"])
        self.assertEqual(code, 0, err)
        self.assertIn("KEPT previous result: json_parse", out)
        row = self.rows()["stale.ARW"]
        self.assertEqual((row["status"], row["caption"], row["prompt_version"]), ("ok", "old caption",
                                                                                  pc.VLM_PROMPT_VERSION))

    def test_force_does_not_list_a_stale_row_twice(self):
        self.seed_ok(self.a, "stale.ARW")
        self.register(self.a)
        self.run_cli(self.a, extra=["--reprocess-stale", "--force"])
        self.assertEqual(self.calls, ["stale.ARW"])


class StaleWarning(Fixture):
    def test_without_the_flag_stale_rows_are_left_alone_and_counted(self):
        self.seed_ok(self.a, "old1.ARW")
        self.seed_ok(self.a, "old2.ARW", prompt_version=None)
        self.seed_ok(self.a, "current.ARW", prompt_version=pc.VLM_PROMPT_VERSION)
        self.seed_ok(self.b, "elsewhere.ARW")
        self.register(self.a, self.b)
        code, out, err = self.run_cli(self.a)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls, [])
        self.assertIn("2 photo(s) here were analysed with an older prompt; "
                      "--reprocess-stale re-runs them.", out)
        self.assertEqual(self.rows()["old1.ARW"]["prompt_version"], OLD)

    def test_no_warning_when_nothing_is_stale(self):
        self.seed_ok(self.a, "current.ARW", prompt_version=pc.VLM_PROMPT_VERSION)
        self.register(self.a)
        code, out, err = self.run_cli(self.a)
        self.assertEqual(code, 0, err)
        self.assertNotIn("older prompt", out)


if __name__ == "__main__":
    unittest.main()
