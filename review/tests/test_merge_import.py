"""What happens around a merged DNG between staging and its place in the library: the export that
reads its unjudged row, and the decisions that have to follow it when Lightroom moves the file."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import merge_pipeline
from review import hdr_render
from review.tests.people_world import LIB, World, pc

DAY = "2026/2026-10-01"
STAGED = f"/mnt/Passport_AICullInbox/merges/{DAY}/IMG_00001-HDR.dng"
FINAL = f"{LIB}/{DAY}/IMG_00001-HDR.dng"
KEY = "a" * 32
MEASURED = dict(recovered_pct=4.2, clipped_pct=5, remaining_pct=0, shadow_pct=1, shadow_stops=0,
                protected_pct=0, excluded_count=0, highlights=[.5, .5], shadows=None, motion=None,
                remaining=None)


class StagedMerge(unittest.TestCase):
    """A bracket of three RAWs and its HDR, staged in the inbox."""

    def setUp(self):
        self.world = World(days={})
        self.addCleanup(self.world.close)
        self.con = self.world.con
        self.sources = [self.world.photo(DAY, ts=1000 + i / 2) for i in range(3)]
        for i, (rowid, _) in enumerate(self.sources):
            self.con.execute("UPDATE images SET camera='Sony', drive='bracket', seq=?, ev=?, base_verdict=?, aesthetic=6, "
                             "sharpness=500, exposure_flag='ok', blown_pct=0 WHERE rowid=?",
                             (i + 1, (0, -2, 2)[i], "keep" if i == 0 else "review", rowid))
        merge_pipeline.ensure_merges_schema(self.con)
        names = [Path(p).name for _, p in self.sources]
        self.con.execute(
            "INSERT INTO merges(kind, folder, source_key, source_ids, output_file, staged_path, version, "
            "status, stats_json, created_at) VALUES('hdr',?,?,?,?,?,'hdr-v2','ok',?,'t')",
            (f"{LIB}/{DAY}", ",".join(names), json.dumps([r for r, _ in self.sources]), Path(STAGED).name,
             STAGED, json.dumps({"ref_frame": names[0], "inspection": dict(MEASURED, key=KEY)})))
        self.staged_id = self.add_dng(STAGED)
        assets = tempfile.TemporaryDirectory()
        self.addCleanup(assets.cleanup)
        self.assets = Path(assets.name)
        patcher = patch.object(hdr_render, "ASSETS", self.assets)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.assets / KEY).mkdir()
        (self.assets / KEY / "hdr-view.jpg").write_bytes(b"picture")

    def add_dng(self, path, status="ok"):
        rowid = self.con.execute("INSERT INTO images(path, filename, status, capture_ts, camera) VALUES(?,?,?,1000.1,'Sony')",
                                 (path, Path(path).name, status)).lastrowid
        self.con.commit()
        return rowid

    def reconcile(self):
        return merge_pipeline.reconcile_moved_merges(self.con, f"{LIB}/{DAY}")


class ExportTests(StagedMerge):
    def test_export_and_rederive_pass_over_an_unjudged_merge(self):
        def judged():
            return [tuple(r) for r in self.con.execute(
                "SELECT path, verdict, burst_size, is_best_in_burst FROM images ORDER BY path")]
        pc.cluster_bursts(self.con, 2.0)
        self.con.commit()
        with_merge = {r[0]: r[1:] for r in judged()}
        self.assertEqual(with_merge.pop(STAGED), (None, 1, 1))    # the column defaults
        self.assertEqual(with_merge[self.sources[0][1]], ("keep", 3, 1))
        self.con.execute("DELETE FROM images WHERE path=?", (STAGED,))
        pc.cluster_bursts(self.con, 2.0)
        self.assertEqual({r[0]: r[1:] for r in judged()}, with_merge)

        self.add_dng(STAGED)
        args = pc.build_parser().parse_args(["rederive", "--db", str(self.world.db)])
        with contextlib.redirect_stdout(io.StringIO()):
            args.func(args)
        self.assertIsNone(self.con.execute("SELECT verdict FROM images WHERE path=?", (STAGED,)).fetchone()[0])


class ImportTests(StagedMerge):
    def setUp(self):
        super().setUp()
        self.client = self.world.client()
        self.client.environ_base["HTTP_X_CULLING_BAY"] = "1"

    def day(self):
        r = self.client.get(f"/m/api/day/{DAY}")
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def card(self):
        stacks = self.day()["stacks"]
        self.assertEqual(len(stacks), 1, "the merge must not appear twice")
        return stacks[0]

    def decide(self, action, rowid, flag="pick", stars=5):
        r = self.client.post("/m/api/decide", json=dict(
            action_id=action, day=DAY, label="x", changes=[dict(id=rowid, flag=flag, stars=stars, via="card")]))
        self.assertEqual(r.status_code, 200, r.get_json())

    def decisions(self):
        return {r["path"]: (r["flag"], r["stars"]) for r in self.world.labels("cull_decisions")}

    def test_decision_follows_the_merge_through_every_step_of_the_import(self):
        self.decide("a1", self.staged_id)
        self.assertEqual(self.client.put(f"/m/api/day/{DAY}/progress", json={
            "pass": 1, "cursor": 0, "lead": self.staged_id}).status_code, 200)
        self.assertTrue(self.card()["merged"]["staged"])

        # Lightroom has moved the file, but ingest has not read it yet.
        library_id = self.add_dng(FINAL, status="pending")
        self.assertEqual(self.card()["lead"], self.staged_id)
        self.assertEqual(self.reconcile(), 0)
        self.assertEqual(self.card()["frames"][0]["decision"]["flag"], "pick")
        self.assertEqual(list(self.decisions()), [STAGED])

        # Ingest has read it, and has not reached the merges step.
        self.con.execute("UPDATE images SET status='ok' WHERE rowid=?", (library_id,))
        self.con.commit()
        card = self.card()
        self.assertEqual((card["lead"], card["merged"]["staged"]), (library_id, False))
        self.assertEqual((card["frames"][0]["decision"]["flag"], card["frames"][0]["decision"]["stars"]), ("pick", 5))
        with self.client.get(f"/m/api/img/{library_id}?hdr={KEY}") as picture:
            self.assertEqual(picture.status_code, 200)

        self.assertEqual(self.reconcile(), 1)
        self.assertEqual(self.card()["frames"][0]["decision"]["flag"], "pick")
        self.assertEqual(self.decisions(), {FINAL: ("pick", 5)})
        self.assertEqual(self.world.labels("cull_days")[0]["cursor_path"], FINAL)
        self.assertEqual(self.client.post("/m/api/undo", json={"action_id": "a1"}).status_code, 200)
        self.assertEqual(self.decisions(), {})

    def test_undo_restores_an_earlier_decision_at_the_library_path(self):
        self.decide("a1", self.staged_id, stars=3)
        self.decide("a2", self.staged_id, stars=5)
        self.add_dng(FINAL)
        self.reconcile()
        self.world.bp.carry_decisions()
        self.assertEqual(self.client.post("/m/api/undo", json={"action_id": "a2"}).status_code, 200)
        self.assertEqual(self.decisions(), {FINAL: ("pick", 3)})

    def test_a_phone_still_holding_the_staged_id_decides_the_library_photo(self):
        self.day()
        self.add_dng(FINAL)
        self.decide("late", self.staged_id, stars=4)
        self.assertEqual(self.decisions(), {FINAL: ("pick", 4)})

    def test_the_newer_row_wins_and_repeating_changes_nothing(self):
        self.decide("a1", self.staged_id, stars=3)
        with contextlib.closing(self.world.anno()) as anno, anno:
            anno.execute("INSERT INTO cull_decisions(path, day, flag, note, via, decided_at) "
                         "VALUES(?,?,'reject','','card','2000-01-01T00:00:00')", (FINAL, DAY))
            for path, pick, at in ((STAGED, 1, "2026-10-01T09:00:00"), (FINAL, -1, "2026-10-01T10:00:00")):
                anno.execute("INSERT INTO lr_state VALUES(?,?,?,0,'you','','t',?,NULL)", (path, DAY, pick, at))
        self.add_dng(FINAL)
        for _ in range(2):
            self.world.bp.carry_decisions()
            self.assertEqual(self.decisions(), {FINAL: ("pick", 3)})
            self.assertEqual([(r["path"], r["pick"]) for r in self.world.labels("lr_state")], [(FINAL, -1)])

    def test_import_deletes_the_comparison_pictures_and_keeps_the_verdict(self):
        before = self.card()
        self.assertEqual(before["frames"][0]["hdr_key"], KEY)
        other = self.assets / ("b" * 32)
        other.mkdir()
        self.add_dng(FINAL)
        self.assertEqual(self.reconcile(), 1)
        self.assertFalse((self.assets / KEY).exists())
        self.assertTrue(other.exists(), "only this merge's pictures may go")
        after = self.card()
        self.assertNotIn("hdr_key", after["frames"][0])
        self.assertNotIn("inspection", after["merged"]["hdr_value"])
        for part in ("verdict", "summary", "warning"):
            self.assertEqual(after["merged"]["hdr_value"][part], before["merged"]["hdr_value"][part])


if __name__ == "__main__":
    unittest.main()
