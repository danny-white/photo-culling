"""DAN-487: an Undo keeps a finished day finished when every stack still has a decision, and reopens it,
saying how many stacks are open, when it doesn't. Made-up library (a temp trial.db and annotations.db).
    ./venv/bin/python -m unittest discover -s review/tests -t . -k finished_after_undo
"""
import contextlib
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from review.tests.people_world import World

import stacks

DAY = "2026/2026-10-01"
H = {"X-Culling-Bay": "1"}
T0 = 1_700_000_000


class FinishedAfterUndo(unittest.TestCase):
    def setUp(self):
        self.w = World(days={})
        self.addCleanup(self.w.close)
        self.n = 0

    # ---------------------------------------------------------------- the library
    def single(self):
        """A photo of its own: ten minutes from the last, so a stack of one."""
        self.n += 1
        return self.w.photo(DAY, ts=T0 + self.n * 600)[0]

    def burst(self, frames=2):
        """Frames a second apart: one stack."""
        self.n += 1
        return [self.w.photo(DAY, ts=T0 + self.n * 600 + k)[0] for k in range(frames)]

    def start(self):
        self.w.con.execute("UPDATE images SET camera='cam'")      # a burst needs one camera
        self.w.commit()
        self.c = self.w.client()

    # ---------------------------------------------------------------- taps
    def post(self, path, body, status=200):
        r = self.c.post(f"/m/api/{path}", json=body, headers=H)
        self.assertEqual(r.status_code, status, r.get_json())
        return r.get_json()

    def decide(self, action, *marks):
        """marks: (frame id, flag)"""
        self.post("decide", {"day": DAY, "action_id": action, "changes": [
            {"id": i, "flag": flag, "via": "card"} for i, flag in marks]})

    def finish(self):
        r = self.c.put(f"/m/api/day/{DAY}/progress", headers=H, json={"pass": 2, "cursor": 0, "finished": True})
        self.assertEqual(r.status_code, 200)

    def undo(self, action):
        return self.post("undo", {"action_id": action})

    def mark(self):
        rows = self.w.labels("cull_days")
        return rows[0]["finished_at"] if rows else None

    def row(self):
        return {d["day"]: d for d in self.c.get("/m/api/days").get_json()["days"]}[DAY]

    def lightroom(self, frame_id, *, pick=0, rating=0, by="you", stars_by="you"):
        path = self.w.con.execute("SELECT path FROM images WHERE rowid=?", (frame_id,)).fetchone()[0]
        with contextlib.closing(self.w.anno()) as con, con:
            con.execute("INSERT OR REPLACE INTO lr_state(path, day, pick, rating, flag_by, stars_by, seen_at) "
                        "VALUES (?,?,?,?,?,?,'2026-10-02T10:00:00')", (path, DAY, pick, rating, by, stars_by))

    def decided_day(self):
        """Three stacks, each decided on the phone, then the day finished. Returns the ids."""
        a, b, c = self.single(), self.single(), self.single()
        self.start()
        self.decide("a", (a, "pick"))
        self.decide("b", (b, "reject"))
        self.decide("c", (c, "pick"))
        self.finish()
        return a, b, c

    # ---------------------------------------------------------------- the two cases
    def test_undo_that_leaves_every_stack_decided_keeps_the_finished_mark_finished_after_undo(self):
        a, b, c = self.decided_day()
        self.decide("c-again", (c, "reject"))
        mark = self.mark()
        self.assertTrue(mark)
        self.assertEqual(self.undo("c-again"), {"ok": True, "finished": True, "reopened": False, "open_stacks": 0})
        self.assertEqual(self.mark(), mark)                      # the original stamp, not a new one
        self.assertTrue(self.row()["finished"])
        self.assertIsNone(self.row()["open_stacks"])

    def test_undo_that_leaves_a_stack_open_clears_the_mark_and_says_how_many_finished_after_undo(self):
        a, b, c = self.decided_day()
        self.assertEqual(self.undo("c"), {"ok": True, "finished": False, "reopened": True, "open_stacks": 1})
        self.assertIsNone(self.mark())
        row = self.row()
        self.assertFalse(row["finished"])
        self.assertEqual(row["open_stacks"], 1)
        self.assertEqual(self.undo("b"), {"ok": True, "finished": False, "reopened": False, "open_stacks": None})
        self.assertEqual(self.row()["open_stacks"], 2)

    def test_merge_sources_saved_without_a_flag_do_not_hold_a_day_open_finished_after_undo(self):
        source, (s1, s2), other = self.single(), self.burst(), self.single()
        self.start()
        note = "Merged into A-HDR.dng"
        self.post("decide", {"day": DAY, "action_id": "sources", "changes": [
            {"id": i, "flag": "none", "note": note, "via": "card"} for i in (source, s1, s2)]})
        self.assertEqual(self.row()["open_stacks"], 1)           # only the photo nobody has looked at
        self.decide("other", (other, "pick"))
        self.assertEqual(self.row()["open_stacks"], 0)
        self.finish()
        self.decide("again", (other, "reject"))
        self.assertEqual(self.undo("again")["finished"], True)
        self.decide("untag", (source, "none"))                   # a flag taken back has no note: still open
        self.assertEqual(self.undo("other")["open_stacks"], 2)

    def test_a_day_that_was_never_finished_stays_unfinished_though_everything_is_decided_finished_after_undo(self):
        a, b = self.single(), self.single()
        self.start()
        self.decide("a", (a, "pick"))
        self.decide("b", (b, "reject"))
        self.decide("b-again", (b, "pick"))
        self.assertEqual(self.row()["open_stacks"], 0)
        self.assertEqual(self.undo("b-again"), {"ok": True, "finished": False, "reopened": False, "open_stacks": None})
        self.assertIsNone(self.mark())
        self.assertFalse(self.row()["finished"])

    def test_days_list_counts_the_open_stacks_of_a_started_unfinished_day_finished_after_undo(self):
        a, b, c = self.single(), self.single(), self.single()
        self.start()
        self.assertIsNone(self.row()["open_stacks"])             # not started
        self.decide("a", (a, "pick"))
        self.assertEqual(self.row()["open_stacks"], 2)
        self.lightroom(b, rating=3, stars_by="you")              # you rated it in Lightroom
        self.assertEqual(self.row()["open_stacks"], 1)
        self.decide("c", (c, "reject"))
        self.assertEqual(self.row()["open_stacks"], 0)
        self.finish()
        self.assertIsNone(self.row()["open_stacks"])             # finished days say nothing

    def test_days_list_revalidates_when_the_open_count_changes_finished_after_undo(self):
        a, b = self.single(), self.single()
        self.start()
        self.decide("a", (a, "pick"))
        first = self.c.get("/m/api/days")
        same = self.c.get("/m/api/days", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(same.status_code, 304)
        self.decide("b", (b, "pick"))
        changed = self.c.get("/m/api/days", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.get_json()["days"][0]["open_stacks"], 0)

    # ---------------------------------------------------------------- decided by hand in Lightroom
    def test_remaining_stacks_decided_only_in_lightroom_stay_finished_finished_after_undo(self):
        cases = {
            "picked": lambda ids: [self.lightroom(ids[0], pick=1, rating=0, stars_by="")],
            "stars": lambda ids: [self.lightroom(ids[1], pick=0, rating=3, by="", stars_by="you")],
            "all rejected": lambda ids: [self.lightroom(i, pick=-1, by="you", stars_by="") for i in ids],
        }
        for name, mark in cases.items():
            with self.subTest(name):
                self.setUp()
                frames, other = self.burst(2), self.single()
                self.start()
                self.decide("other", (other, "pick"))
                self.decide("phone", *[(i, "reject") for i in frames])
                mark(frames)
                self.finish()
                self.assertEqual(self.undo("phone"), {"ok": True, "finished": True, "reopened": False, "open_stacks": 0})
                self.assertTrue(self.mark())

    def test_lightroom_marks_that_the_apps_do_not_count_reopen_the_day_finished_after_undo(self):
        for name, args in {"a flag the plug-in set": dict(pick=1, by="phone", stars_by=""),
                           "one of two rejected": None,
                           "unrated": dict(pick=0, by="", stars_by="you", rating=0)}.items():
            with self.subTest(name):
                self.setUp()
                frames, other = self.burst(2), self.single()
                self.start()
                self.decide("other", (other, "pick"))
                self.decide("phone", *[(i, "reject") for i in frames])
                if args:
                    self.lightroom(frames[0], **args)
                else:
                    self.lightroom(frames[0], pick=-1, by="you", stars_by="")
                self.finish()
                self.assertEqual(self.undo("phone"), {"ok": True, "finished": False, "reopened": True, "open_stacks": 1})

    # ---------------------------------------------------------------- the apps' rule for a stack
    def test_a_half_rejected_stack_is_undecided_finished_after_undo(self):
        first, second = self.burst(2)
        other = self.single()
        self.start()
        self.decide("other", (other, "pick"))
        self.decide("one", (first, "reject"))
        self.decide("two", (second, "reject"))
        self.finish()
        self.assertEqual(self.undo("two"), {"ok": True, "finished": False, "reopened": True, "open_stacks": 1})

    def test_a_pick_anywhere_in_a_burst_decides_it_finished_after_undo(self):
        first, second = self.burst(2)
        other = self.single()
        self.start()
        self.decide("other", (other, "pick"))
        self.decide("keep", (first, "pick"), (second, "reject"))
        self.decide("then-other", (other, "reject"))
        self.finish()
        self.assertEqual(self.undo("then-other")["finished"], True)

    def test_a_merged_stack_counts_the_merged_frame_with_its_sources_finished_after_undo(self):
        sources = self.burst(3)
        self.w.con.executemany("UPDATE images SET drive='bracket' WHERE rowid=?", [(i,) for i in sources])
        name = self.w.con.execute("SELECT filename FROM images WHERE rowid=?", (sources[0],)).fetchone()[0]
        hdr = self.w.photo(DAY, ts=T0 + self.n * 600 + 10)[0]
        self.w.con.execute("UPDATE images SET filename=?, path=replace(path, ?, ?) WHERE rowid=?",
                           (name.replace(".ARW", "-HDR.dng"), name, name.replace(".ARW", "-HDR.dng"), hdr))
        other = self.single()
        self.start()
        day = self.c.get(f"/m/api/day/{DAY}").get_json()
        merged = next(s for s in day["stacks"] if s.get("merged"))
        self.assertEqual(len(merged["frames"]), 4)               # the DNG and its three sources
        self.assertEqual(len(day["stacks"]), 2)
        # the sources all rejected, the merged DNG left alone: not every frame is rejected
        self.decide("other", (other, "pick"))
        self.decide("sources", *[(i, "reject") for i in sources])
        self.decide("other-again", (other, "reject"))
        self.finish()
        self.assertEqual(self.undo("other-again"), {"ok": True, "finished": False, "reopened": True, "open_stacks": 1})
        # the merged DNG kept: decided, with the sources rejected or not
        self.decide("dng", (hdr, "pick"))
        self.decide("other-3", (other, "pick"))
        self.finish()
        self.assertEqual(self.undo("other-3"), {"ok": True, "finished": True, "reopened": False, "open_stacks": 0})

    def test_a_panorama_is_one_stack_finished_after_undo(self):
        p1, p2, other = self.single(), self.single(), self.single()
        self.start()
        # the first two presses sweep: one panorama stack, as the pixel measurement would say
        sweep = lambda groups, measure: ([groups[0] + groups[1]] + groups[2:], {0})
        with patch.object(stacks, "merge_press_sweeps", sweep):
            day = self.c.get(f"/m/api/day/{DAY}").get_json()
            self.assertEqual([s["kind"] for s in day["stacks"]], ["pano", "single"])
            self.decide("pano", (p1, "pick"))                    # decides the whole stack, the other press too
            self.decide("other", (other, "pick"))
            self.decide("other-again", (other, "reject"))
            self.finish()
            self.assertEqual(self.undo("other-again"), {"ok": True, "finished": True, "reopened": False, "open_stacks": 0})

    # ---------------------------------------------------------------- when the stacks can't be worked out
    def test_a_day_whose_photos_are_gone_is_reopened_finished_after_undo(self):
        a, b, c = self.decided_day()
        self.decide("c-again", (c, "reject"))
        self.w.con.execute("DELETE FROM images")
        self.w.commit()
        self.assertEqual(self.undo("c-again"), {"ok": True, "finished": False, "reopened": True, "open_stacks": None})
        self.assertIsNone(self.mark())

    def test_grouping_that_fails_reopens_the_day_finished_after_undo(self):
        a, b, c = self.decided_day()
        self.decide("c-again", (c, "reject"))
        with patch.object(stacks, "build_stacks", side_effect=RuntimeError("no")), \
                self.assertLogs("mobile", "WARNING"):
            self.assertEqual(self.undo("c-again"),
                             {"ok": True, "finished": False, "reopened": True, "open_stacks": None})

    # ---------------------------------------------------------------- replay, reset
    def test_replays_answer_with_the_day_as_it_is_and_change_nothing_finished_after_undo(self):
        a, b, c = self.decided_day()
        self.assertEqual(self.undo("c")["reopened"], True)
        self.assertEqual(self.undo("c"), {"ok": True, "replay": True, "finished": False})
        self.assertIsNone(self.mark())
        self.finish()                                            # finished again, by someone else's tap
        mark = self.mark()
        self.assertEqual(self.undo("c"), {"ok": True, "replay": True, "finished": True})
        self.assertEqual(self.mark(), mark)
        self.assertEqual(self.undo("c"), {"ok": True, "replay": True, "finished": True})
        self.assertEqual(self.post("undo", {"action_id": "never-made"}, 404), {"error": "unknown action"})

    def test_undo_after_start_over_does_not_bring_the_mark_back_finished_after_undo(self):
        a, b, c = self.decided_day()
        self.decide("c-again", (c, "reject"))
        self.assertTrue(self.mark())
        self.post(f"day/{DAY}/reset", {})
        self.assertIsNone(self.mark())                           # Start over clears it, as its purpose is
        self.assertFalse(self.row()["finished"])
        self.assertEqual(self.undo("c-again"), {"ok": True, "finished": False, "reopened": False, "open_stacks": None})
        self.assertIsNone(self.mark())
        self.assertFalse(self.row()["finished"])
        self.assertEqual(self.undo("a")["finished"], False)
        self.assertIsNone(self.mark())

    # ---------------------------------------------------------------- locks and races
    def test_an_undo_groups_the_day_without_holding_the_decision_lock_finished_after_undo(self):
        a, b, c = self.decided_day()
        other = self.single()
        self.w.commit()                                          # a new photo: the day must be grouped afresh
        grouping, release = threading.Event(), threading.Event()
        real = stacks.build_stacks

        def slow(rows, measure=None):
            grouping.set()
            if not release.wait(5):
                raise TimeoutError("grouping was not released")
            return real(rows, measure=measure)

        with patch.object(stacks, "build_stacks", slow), ThreadPoolExecutor(max_workers=1) as pool:
            undoing = pool.submit(lambda: self.w.app.test_client().post(
                "/m/api/undo", json={"action_id": "c"}, headers=H))
            try:
                self.assertTrue(grouping.wait(2))
                # other taps are not waiting on it
                r = self.w.app.test_client().post("/m/api/decide", headers=H, json={
                    "day": DAY, "action_id": "late", "changes": [{"id": other, "flag": "pick", "via": "card"}]})
                self.assertEqual(r.status_code, 200)
                # and what you did by hand in Lightroom meanwhile is counted when the undo is applied
                self.lightroom(c, pick=1, stars_by="")
            finally:
                release.set()
            answer = undoing.result(timeout=5).get_json()
        self.assertEqual(answer, {"ok": True, "finished": True, "reopened": False, "open_stacks": 0})
        self.assertTrue(self.mark())

    def test_a_second_undo_between_grouping_and_applying_is_counted_finished_after_undo(self):
        a, b, c = self.decided_day()
        grouping, release = threading.Event(), threading.Event()
        real, calls = stacks.build_stacks, []

        def slow(rows, measure=None):
            calls.append(1)
            if len(calls) == 1:                                  # only the first Undo is held up
                grouping.set()
                if not release.wait(5):
                    raise TimeoutError("grouping was not released")
            return real(rows, measure=measure)

        with patch.object(stacks, "build_stacks", slow), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(lambda: self.w.app.test_client().post(
                "/m/api/undo", json={"action_id": "c"}, headers=H))
            try:
                self.assertTrue(grouping.wait(2))
                second = self.w.app.test_client().post("/m/api/undo", json={"action_id": "b"}, headers=H)
                self.assertEqual(second.get_json(),
                                 {"ok": True, "finished": False, "reopened": True, "open_stacks": 1})
            finally:
                release.set()
            answer = first.result(timeout=5).get_json()
        # the day was reopened before the first Undo got its turn: it neither reports it nor marks it again
        self.assertEqual(answer, {"ok": True, "finished": False, "reopened": False, "open_stacks": None})
        self.assertIsNone(self.mark())
        self.assertEqual(self.row()["open_stacks"], 2)


if __name__ == "__main__":
    unittest.main()
