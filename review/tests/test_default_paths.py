"""Every default DB path is the one canonical trial_out/trial.db (DAN-14).

Reads the source text rather than importing photo_cull or the server, so nothing touches the
filesystem, the GPU or Ollama. Run from the repo root: venv/bin/python -m unittest review.tests.test_default_paths -v
"""
import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CANON = "trial_out/trial.db"


def src(rel):
    return (ROOT / rel).read_text()


def module_constant(rel, name):
    for node in ast.parse(src(rel)).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {rel}")


class DefaultPaths(unittest.TestCase):
    def test_photo_cull_db_default(self):
        self.assertEqual(module_constant("photo_cull.py", "DB_DEFAULT"), CANON)

    def test_photo_cull_csv_sits_beside_db(self):
        csv = module_constant("photo_cull.py", "CSV_DEFAULT")
        self.assertEqual(Path(csv).parent, Path(CANON).parent)

    def test_photo_cull_subcommands_use_db_default(self):
        s = src("photo_cull.py")
        self.assertNotIn("cull.db", s)
        for m in re.finditer(r'add_argument\("--db"[^)]*\)', s):
            self.assertIn("Path(DB_DEFAULT)", m.group(0))

    def test_review_server_db_default(self):
        s = src("review/server.py")
        self.assertRegex(s, r'add_argument\("--db",[^)]*default=Path\("trial_out/trial\.db"\)')
        self.assertIn('"db": Path("trial_out/trial.db")', s)

    def test_annotations_default_sits_beside_db(self):
        s = src("review/server.py")
        self.assertIn('a.annotations or a.db.with_name("annotations.db")', s)

    def test_previews_and_eval_sample(self):
        for rel in ("review/previews.py", "eval/sample.py"):
            self.assertRegex(src(rel), r'"--db".*default=ROOT / "trial_out" / "trial\.db"', rel)

    def test_sample_for_review(self):
        self.assertIn('Path("trial_out/trial.db")', src("review/sample_for_review.py"))

    def test_shell_scripts(self):
        self.assertIn('DB="${1:-$HERE/trial_out/trial.db}"', src("dbshell.sh"))
        self.assertIn("DB=${DB:-$PROJ/trial_out/trial.db}", src("ops/watch_ingest.sh"))

    def test_no_cull_db_in_readmes(self):
        for rel in ("README.md", "review/README.md"):
            self.assertNotIn("cull.db", src(rel), rel)


if __name__ == "__main__":
    unittest.main()
