"""GET /m/api/waiting (DAN-486): every kind of thing that can be stuck between a cull and Lightroom."""
import re
import sqlite3
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import merge_pipeline
from review.tests.people_world import LIB, World      # puts review/ on the path
from review import waiting

DAY, OTHER = "2026/2026-10-01", "2026/2026-10-02"


def ago(**delta):
    return (datetime.now() - timedelta(**delta)).isoformat(timespec="seconds")


class WaitingTests(unittest.TestCase):
    def setUp(self):
        self.world = World(days={})
        self.addCleanup(self.world.close)
        self.con = self.world.con
        merge_pipeline.ensure_merges_schema(self.con)
        self.con.commit()
        self.inbox = self.world.dir / "inbox"
        self.client = self.world.client()
        self.get()                      # the first request creates the cull tables

    def get(self):
        response = self.client.get("/m/api/waiting")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def decide(self, day, state, sent_at=None):
        path = self.world.photo(day)[1]
        self.con.commit()
        with sqlite3.connect(self.world.anno_path) as anno:
            anno.execute("INSERT INTO cull_decisions(path, day, flag, via, decided_at, state, sent_at) "
                         "VALUES(?,?,'pick','tap',?,?,?)", (path, day, ago(hours=9), state, sent_at))
        return Path(path).name

    def merge(self, name, status="ok", error=None, final=None, staged=True, on_disk=True, kind="hdr"):
        path = self.inbox / "merges" / DAY / name
        if on_disk:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"dng")
        self.con.execute(
            "INSERT INTO merges(kind, folder, source_key, source_ids, output_file, staged_path, final_path, version, "
            "status, error_msg, created_at) VALUES(?,?,?,'[]',?,?,?,'v',?,?,?)",
            (kind, f"{LIB}/{DAY}", name, name, str(path) if staged else None, final, status, error,
             f"2026-10-0{len(name) % 9 + 1}"))
        self.con.commit()
        return path

    def test_nothing_waiting(self):
        self.decide(DAY, "landed", ago(hours=1))
        self.decide(DAY, "conflict", ago(hours=1))
        got = self.get()
        self.assertEqual({k: v for k, v in got.items() if k not in ("index", "plugin")},
                         {"unsent": [], "sent": [], "merges_waiting": [], "merges_failed": [], "unmatched": [], "held": None})
        self.assertEqual(got["index"], {"state": "unknown", "generated_at": None, "age_s": None})

    def test_culls_by_day_newest_first(self):
        for day in (DAY, OTHER, OTHER):
            self.decide(day, "draft")
        self.decide(DAY, "queued", ago(minutes=2))
        self.decide(DAY, "queued", ago(hours=4))
        lost = self.decide(OTHER, "missing", ago(hours=1))
        got = self.get()
        self.assertEqual([(r["day"], r["n"]) for r in got["unsent"]], [(OTHER, 2), (DAY, 1)])
        self.assertEqual([(r["day"], r["n"], r["overdue"]) for r in got["sent"]], [(DAY, 2, 1)])
        self.assertEqual([(r["day"], r["file"]) for r in got["unmatched"]], [(OTHER, lost)])

    def test_a_merge_waits_until_lightroom_takes_it(self):
        path = self.merge("DSC1-HDR.dng")
        self.merge("DSC22-HDR.dng", final=f"{LIB}/{DAY}/DSC22-HDR.dng")         # already in the library
        self.merge("DSC333-Pano.dng", status="superseded", kind="pano")
        self.merge("DSC4444-HDR.dng", on_disk=False)                             # imported, not indexed yet
        waiting_now = self.get()["merges_waiting"]
        self.assertEqual([(m["kind"], m["file"], m["day"]) for m in waiting_now], [("hdr", "DSC1-HDR.dng", DAY)])
        self.con.execute("INSERT INTO images(path, filename, status) VALUES(?,?,'ok')",
                         (f"{LIB}/{DAY}/{path.name}", path.name))
        self.con.commit()
        self.assertEqual(self.get()["merges_waiting"], [])      # indexed in the library, before the row is reconciled

    def test_failed_merges_say_why_in_words(self):
        errors = {      # the six from Dec 2026, as the pipeline recorded them
            "DSC04270-Pano.dng": "Degenerate camera pitch (54.3 deg)",
            "DSC06996-HDR.dng": "The size of tensor a (1992) must match the size of tensor b (1330) at non-singleton dimension 3",
            "IMG_6614-Pano.dng": "b'Unsupported file format or not RAW file'",
            "DSC_0133-Pano.dng": "b'Input/output error'",
            "new.dng": "Something new\n--- hugin log tail ---\n$ nona -o x", "none.dng": None}
        for name, error in errors.items():
            self.merge(name, status="error", error=error, staged=False, on_disk=False)
        got = {m["file"]: m["reason"] for m in self.get()["merges_failed"]}
        self.assertEqual(got.keys(), errors.keys())
        self.assertEqual(len({got[n] for n in list(errors)[:4]} & {r for _, r in waiting.MERGE_REASONS}), 4)
        self.assertEqual((got["new.dng"], got["none.dng"]), ("Something new", "No reason was recorded."))

    def test_refusals_say_why_in_words(self):
        for error, words in (       # what pano_hugin.py and hdr_merge.py raise since DAN-475
                ("not one scene: the frames would be rolled 40 degrees apart", "do not show one scene"),
                ("not a sweep: together the frames show only 1.05 times what one does", "nearly the same view"),
                ("nothing links frame 3, 4 of 6 to the others\n--- hugin log tail ---\n$ cpfind", "nothing in common"),
                ("the frames don't line up: 9 pixels apart along the seams", "do not line up"),
                ("The frames don't line up: a.ARW 0.2", "do not line up"),
                ("The bracket's frames differ in size", "not all the same size"),
                ("enblend timed out after 900 s", "took too long")):
            self.assertIn(words, waiting.merge_reason(error))

    def index(self, mirror):
        import time
        self.inbox.mkdir(exist_ok=True)
        (self.inbox / "lr-index.tsv").write_text(f"#lr-index v1\n#generated\t{int(time.time()) - 60}\n#mirror\t{mirror}\n")

    def test_held_removals_come_from_the_plugins_last_index(self):
        self.index("0+ 0- held:58 of 100 photos would leave Picked")
        got = self.get()
        self.assertEqual(got["held"], "58 of 100 photos would leave Picked")
        self.assertEqual(got["index"]["state"], "fresh")
        self.index("0+ 58-")
        self.assertIsNone(self.get()["held"])

    def test_plugin_version_is_the_one_in_this_repo(self):
        core = (waiting.PLUGIN_INFO.parent / "CullCore.lua").read_text()
        running = re.search(r"M\.VERSION\s*= '([\d.]+)'", core)
        self.assertEqual(self.get()["plugin"], running and running[1])
        self.assertIsNone(waiting.plugin_version(self.world.dir / "none.lua"))

    def test_no_merges_table_and_no_inbox(self):
        self.con.execute("DROP TABLE merges")
        self.con.commit()
        self.assertEqual(self.get()["merges_waiting"], [])

    def test_an_unmounted_inbox_does_not_hide_waiting_merges(self):
        self.merge("DSC1-HDR.dng", on_disk=False)
        real = waiting.report
        with patch.object(waiting, "report", lambda *a, **k: real(*a, **dict(k, inbox_ready=False))):
            self.assertEqual(len(self.get()["merges_waiting"]), 1)


if __name__ == "__main__":
    unittest.main()
