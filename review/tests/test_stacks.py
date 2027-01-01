"""Tests for review/stacks.py. Run from the repo root:
    ./venv/bin/python -m unittest discover -s review/tests -t .
"""
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "review"))
sys.path.insert(0, str(ROOT))
import stacks  # noqa: E402

_ids = iter(range(1, 10_000))


def row(filename, ts, sharp=200.0, flag="ok", lum=100.0, camera="SONY ILCE-7RM3", phash="0" * 16, blown=0.0,
        drive=None, seq=None, ev=None, af=None):
    return {"rowid": next(_ids), "filename": filename, "path": "/mnt/passport/Pictures/2026/2026-10-01/" + filename,
            "capture_ts": ts, "camera": camera, "sharpness": sharp, "exposure_flag": flag,
            "mean_lum": lum, "phash": phash, "blown_pct": blown, "drive": drive, "seq": seq, "ev": ev,
            "af_u": af[0] if af else None, "af_v": af[1] if af else None}


def copy_row(filename, ts=10, size=5_533_712, phash="ae49b695c94a63b4", in_lr=None, **more):
    """A row with what raw_copies compares: made from a real pair, DSC_0188.NEF and DSC_0188-2.NEF."""
    r = dict(row(filename, ts, phash=phash, camera="NIKON D40", **more), size=size)
    return r if in_lr is None else dict(r, in_lr=in_lr)


class RawCopies(unittest.TestCase):
    """A RAW that is in its folder twice is one frame: the copy Lightroom has."""
    def shown(self, *rows):
        return [(f["filename"], [p["filename"] for p in f["partners"]]) for f in stacks.pair_frames(list(rows))]

    def test_the_copy_lightroom_has_is_shown(self):
        for held in ("DSC_0188.NEF", "DSC_0188-2.NEF"):
            rows = [copy_row(n, in_lr=n == held) for n in ("DSC_0188.NEF", "DSC_0188-2.NEF")]
            self.assertEqual(self.shown(*rows), [(held, [])])
            hidden = next(r["rowid"] for r in rows if r["filename"] != held)
            self.assertEqual(stacks.raw_copies(rows), {hidden: next(r["rowid"] for r in rows if r["filename"] == held)})

    def test_the_plain_name_when_lightroom_has_neither_or_has_not_said(self):
        for known in (False, None):
            self.assertEqual(self.shown(copy_row("DSC_0188-2.NEF", in_lr=known), copy_row("DSC_0188.NEF", in_lr=known)),
                             [("DSC_0188.NEF", [])])

    def test_copies_lightroom_both_has_are_both_shown(self):
        self.assertEqual(len(self.shown(copy_row("A.NEF", in_lr=True), copy_row("A-2.NEF", in_lr=True))), 2)
        self.assertEqual(self.shown(copy_row("A.NEF", in_lr=True), copy_row("A-2.NEF", in_lr=True), copy_row("A-3.NEF", in_lr=False)),
                         [("A-2.NEF", []), ("A.NEF", [])])

    def test_the_jpeg_of_the_hidden_copy_rides_along(self):
        jpeg = copy_row("DSC_0188-2.jpg", size=3_144_158)
        self.assertEqual(self.shown(copy_row("DSC_0188.NEF", in_lr=True), copy_row("DSC_0188-2.NEF", in_lr=False), jpeg),
                         [("DSC_0188.NEF", ["DSC_0188-2.jpg"])])

    def test_what_is_not_a_copy_stays(self):
        first = copy_row("DSC_0188.NEF")
        for other in (copy_row("DSC_0189.NEF"),                     # a neighbour in the burst, however alike
                      copy_row("DSC_0188-2.NEF", ts=10.5),          # another moment
                      copy_row("DSC_0188-2.NEF", size=5_533_713),   # another file
                      copy_row("DSC_0188-2.NEF", phash="0" * 16),   # another picture
                      copy_row("DSC_0188-2.NEF", size=None),        # not measured
                      copy_row("DSC_0188-2.DNG"),                   # converted
                      dict(copy_row("DSC_0188-2.NEF"), path="/mnt/passport/Pictures/2015/2015-06-24/DSC_0188-2.NEF")):
            self.assertEqual(stacks.raw_copies([first, other]), {}, other)
        self.assertEqual(stacks.raw_copies([copy_row("A-HDR.dng"), copy_row("A-HDR-2.dng")]), {})
        self.assertEqual(stacks.raw_copies([copy_row("A.JPG"), copy_row("A-2.JPG")]), {})

    def test_a_burst_shot_twice_over_is_its_real_length(self):
        rows = [copy_row(f"DSC_0{188 + i}{end}.NEF", ts=10 + i * .5, size=5_500_000 + i, in_lr=not end)
                for i in range(3) for end in ("", "-2")]
        s = stacks.build_stacks(rows)
        self.assertEqual([[f["file"] for f in st["frames"]] for st in s], [["DSC_0188.NEF", "DSC_0189.NEF", "DSC_0190.NEF"]])


class CameraTags(unittest.TestCase):
    """Sony numbers the frames of each shutter press; the stacks follow the presses."""
    def sizes(self, rows):
        return [len(g) for g in stacks.group_bursts(stacks.pair_frames(rows))]

    def test_a_new_press_starts_a_new_stack_however_close(self):
        rows = [row("A.ARW", 0, drive="continuous", seq=1), row("B.ARW", .1, drive="continuous", seq=2),
                row("C.ARW", .9, drive="continuous", seq=1),            # a second press 0.8 s later
                row("D.ARW", 1.5, drive="single", seq=0), row("E.ARW", 2.0, drive="single", seq=0)]
        self.assertEqual(self.sizes(rows), [2, 1, 1, 1])

    def test_a_press_stays_whole_through_a_buffer_stall(self):
        rows = [row("A.ARW", 0, drive="continuous", seq=1), row("B.ARW", 0.1, drive="continuous", seq=2),
                row("C.ARW", 4.0, drive="continuous", seq=3)]
        self.assertEqual(self.sizes(rows), [3])

    def test_untagged_frames_keep_the_gap_rule(self):
        rows = [row("A.CR2", 0, camera="Canon"), row("B.CR2", 1, camera="Canon"),
                row("C.CR2", 1.5, camera="Canon", drive="continuous"), row("D.CR2", 2.0, camera="Canon", drive="continuous")]
        self.assertEqual(self.sizes(rows), [4])

    def test_a_tagged_bracket_is_exact_and_leads_with_the_base_exposure(self):
        rows = [row("A.ARW", 0, drive="bracket", seq=1, ev=-0.7, lum=100, sharp=100),
                row("B.ARW", .3, drive="bracket", seq=2, ev=-3.7, lum=95, sharp=400),
                row("C.ARW", .6, drive="bracket", seq=3, ev=2.3, lum=105, sharp=100),
                row("D.ARW", .9, drive="bracket", seq=1, ev=-0.7)]    # the next bracket
        s = stacks.build_stacks(rows)
        self.assertEqual([(x["kind"], len(x["frames"])) for x in s], [("bracket", 3), ("single", 1)])
        self.assertEqual(s[0]["lead"], s[0]["frames"][0]["id"], "the base exposure, not the sharpest")

    def test_a_five_frame_bracket_with_sonys_odd_numbers_stays_whole(self):
        rows = [row(f"{c}.ARW", 24 + i * .2, drive="bracket", seq=n) for i, (c, n) in enumerate(zip("ABCDE", (1, 2, 3, 3, 5)))]
        rows.append(row("F.ARW", 45, drive="continuous", seq=1))
        s = stacks.build_stacks(rows)
        self.assertEqual([(x["kind"], len(x["frames"])) for x in s], [("bracket", 5), ("single", 1)])
        self.assertEqual(s[0]["lead"], s[0]["frames"][0]["id"])

    def test_a_canon_bracket_never_runs_into_other_frames(self):
        rows = [row("A.CR2", 0, camera="Canon", drive="continuous"), row("B.CR2", .5, camera="Canon", drive="bracket"),
                row("C.CR2", 1, camera="Canon", drive="bracket"), row("D.CR2", 1.5, camera="Canon", drive="bracket")]
        s = stacks.build_stacks(rows)
        self.assertEqual([(x["kind"], len(x["frames"])) for x in s], [("single", 1), ("bracket", 3)])

    def test_frames_carry_their_af_point(self):
        s = stacks.build_stacks([row("A.ARW", 0, af=(.25, .6)), row("B.ARW", 10)])
        self.assertEqual([f["af"] for x in s for f in x["frames"]], [[.25, .6], None])


class Constants(unittest.TestCase):
    def test_match_photo_cull(self):
        import photo_cull as pc
        self.assertEqual(stacks.BURST_GAP_S, pc.BURST_GAP_S)
        self.assertEqual(stacks.RAW_EXTENSIONS, pc.RAW_EXTENSIONS)
        self.assertEqual(stacks.BLOWN_PCT, pc.BLOWN_PCT_SEVERE)
        self.assertEqual(stacks.DARK_LUM, pc.MEAN_LUM_LOW)


class Pairing(unittest.TestCase):
    def test_raw_and_jpeg_are_one_frame(self):
        frames = stacks.pair_frames([row("DSC0001.JPG", 10), row("DSC0001.ARW", 10)])
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["filename"], "DSC0001.ARW")
        self.assertEqual([p["filename"] for p in frames[0]["partners"]], ["DSC0001.JPG"])

    def test_lone_jpeg_stands_alone(self):
        frames = stacks.pair_frames([row("IMG_1.JPG", 10), row("DSC0002.ARW", 11)])
        self.assertEqual([f["filename"] for f in frames], ["IMG_1.JPG", "DSC0002.ARW"])

    def test_a_pair_is_never_a_burst(self):
        s = stacks.build_stacks([row("DSC0001.ARW", 10), row("DSC0001.JPG", 10)])
        self.assertEqual(len(s), 1)
        self.assertEqual(s[0]["kind"], "single")
        self.assertEqual(s[0]["frames"][0]["partners"], ["DSC0001.JPG"])


class Bursts(unittest.TestCase):
    def test_gap_and_camera(self):
        frames = stacks.pair_frames([
            row("A.ARW", 0), row("B.ARW", 1.5), row("C.ARW", 3.4),   # 1.9 s apart: still one burst
            row("D.ARW", 6.0),                                        # 2.6 s: new burst
            row("E.ARW", 6.5, camera="OTHER"),                         # other camera: new
            row("F.ARW", None), row("G.ARW", None)])                   # no time: singles
        sizes = [len(g) for g in stacks.group_bursts(frames)]
        self.assertEqual(sizes, [3, 1, 1, 1, 1])

    def test_lead_is_sharpest_earliest_on_tie(self):
        g = [row("A.ARW", 0, sharp=300), row("B.ARW", 1, sharp=450), row("C.ARW", 2, sharp=450)]
        self.assertEqual(stacks.lead_of(g, False)["filename"], "B.ARW")


class Brackets(unittest.TestCase):
    # shaped like 2026-10-01 DSC05040-42: normal, dark, bright in the same second
    def bracket(self):
        return [row("N.ARW", 0, sharp=242, flag="ok", lum=102),
                row("D.ARW", 0, sharp=16, flag="under", lum=32),
                row("B.ARW", 0, sharp=411, flag="over", lum=183)]

    def test_detected(self):
        self.assertTrue(stacks.is_bracket(self.bracket()))

    def test_ordinary_burst_is_not(self):
        g = [row("A.ARW", 0, lum=94), row("B.ARW", 1, lum=95), row("C.ARW", 1, lum=93)]
        self.assertFalse(stacks.is_bracket(g))

    def test_lead_is_the_normal_exposure_not_the_sharpest(self):
        self.assertEqual(stacks.lead_of(self.bracket(), True)["filename"], "N.ARW")

    def test_no_badges_inside_a_bracket(self):
        s = stacks.build_stacks(self.bracket())[0]
        self.assertEqual(s["kind"], "bracket")
        self.assertEqual([f["badges"] for f in s["frames"]], [[], [], []])


class Badges(unittest.TestCase):
    def test_measured_badges(self):
        g = [row("A.ARW", 0, sharp=400), row("B.ARW", 1, sharp=120), row("C.ARW", 1, sharp=20),
             row("D.ARW", 1, flag="under", sharp=5, lum=20), row("E.ARW", 1, flag="over", blown=40),
             row("F.ARW", 1, sharp=180), row("G.ARW", 1, flag="over", lum=200, blown=3)]
        got = [stacks.badges_of(f, g, False) for f in g]
        # B: 120 < 35% of 400; F: 180 is not; G: a bright frame, but not severely blown
        self.assertEqual(got, [[], ["Softer"], ["Softer"], ["Dark"], ["Blown"], [], []])

    def test_a_single_frame_is_never_soft(self):
        f = row("A.ARW", 0, sharp=3)   # smooth sky or bokeh scores this low too
        self.assertEqual(stacks.badges_of(f, [f], False), [])


class Budget(unittest.TestCase):
    """The soft goal: a third of the stacks, capped at 10 an hour of shooting (never below 5)."""

    def test_pauses_are_capped(self):
        rows = [row("A.ARW", 0), row("B.ARW", 1800), row("C.ARW", 3600 * 5)]   # two long pauses
        self.assertAlmostEqual(stacks.shooting_hours(rows), 20 / 60)          # 10 + 10 minutes

    def test_a_third_of_the_stacks(self):
        rows = [row(f"{i}.ARW", i * 170) for i in range(33)]                  # 33 stacks in 1.5 h
        self.assertEqual(len(stacks.build_stacks(rows)), 33)
        goal = stacks.keep_goal(rows)
        self.assertEqual(goal["stacks"], 11)                                  # not 10 x 1.5 h = 16
        self.assertEqual(goal["basis"], "a third of 33 stacks")
        self.assertEqual((goal["per_hour"], goal["hours"]), (10, 1.51))
        self.assertEqual(stacks.keep_budget(rows), 11)

    def test_ten_an_hour_caps_a_busy_shoot(self):
        rows = [row(f"{i}.ARW", i * 60) for i in range(121)]                  # 121 stacks in 2 h
        goal = stacks.keep_goal(rows)
        self.assertEqual(goal["stacks"], 20)                                  # not a third, 41
        self.assertEqual(goal["basis"], "10 an hour for 2.0 h of shooting")

    def test_the_hours_cap_is_never_below_five(self):
        rows = [row(f"{i}.ARW", i * 60) for i in range(18)]                   # 18 stacks in 17 minutes
        goal = stacks.keep_goal(rows)
        self.assertEqual(goal["stacks"], 5)                                   # a third is 6; 10 x 0.28 h is 3
        self.assertEqual(goal["basis"], "the minimum of 5, for 17 min of shooting")

    def test_a_small_day_is_not_asked_to_keep_everything(self):
        three = [row("A.ARW", 0), row("B.ARW", 60), row("C.ARW", 120)]
        self.assertEqual(stacks.keep_budget(three), 1)                        # was 3 of 3
        self.assertEqual(stacks.keep_goal(three)["basis"], "a third of 3 stacks")
        self.assertEqual(stacks.keep_budget(three, 3), 1)                     # the caller may pass the count it has
        self.assertEqual(stacks.keep_budget(three, 4), 2)
        self.assertEqual(stacks.keep_budget(three, 2), 1)

    def test_any_day_with_photos_keeps_at_least_one(self):
        self.assertEqual(stacks.keep_budget([row("A.ARW", 0)]), 1)            # a one-photo day: keep it
        self.assertEqual(stacks.keep_goal([row("A.ARW", 0)])["basis"], "the day’s one stack")
        self.assertEqual(stacks.keep_budget([row("A.ARW", None)]), 1)         # no capture times at all
        empty = stacks.keep_goal([])
        self.assertEqual((empty["stacks"], empty["basis"]), (0, ""))          # nothing to keep

    def test_a_burst_is_one_stack(self):
        burst = [row(f"{i}.ARW", i * 0.2) for i in range(10)]                 # ten frames in two seconds
        self.assertEqual(len(stacks.build_stacks(burst)), 1)
        self.assertEqual(stacks.keep_budget(burst), 1)


class Panorama(unittest.TestCase):
    @staticmethod
    def sweep(step, n=5, w=256, h=170):
        rng = np.random.default_rng(7)
        world = rng.random((h, w + step * n + 10))
        k = np.ones(5) / 5
        world = np.apply_along_axis(lambda r: np.convolve(r, k, "same"), 1, world)
        return [world[:, i * step:i * step + w] for i in range(n)]

    def test_phash_candidate(self):
        far = ["0000000000000000", "00000000ffffffff", "ffffffff00000000"]
        near = ["0000000000000000", "0000000000000003", "0000000000000007"]
        self.assertTrue(stacks.pano_candidate([row(f"{i}.ARW", i, phash=p) for i, p in enumerate(far)]))
        self.assertFalse(stacks.pano_candidate([row(f"{i}.ARW", i, phash=p) for i, p in enumerate(near)]))

    def test_steady_sweep_confirms(self):
        self.assertTrue(stacks.pano_confirmed(self.sweep(40)))

    def test_still_frames_do_not(self):
        frames = self.sweep(40)
        self.assertFalse(stacks.pano_confirmed([frames[0]] * 4))

    def test_back_and_forth_does_not(self):
        f = self.sweep(40)
        self.assertFalse(stacks.pano_confirmed([f[0], f[1], f[0], f[1]]))

    def test_vertical_sweep_confirms(self):
        self.assertTrue(stacks.pano_confirmed([g.T for g in self.sweep(30, w=170, h=256)]))


if __name__ == "__main__":
    unittest.main()


class PressSweeps(unittest.TestCase):
    """A panorama shot press by press: each frame its own press, so group_bursts keeps them apart,
    and merge_press_sweeps joins the presses whose pictures slide steadily one way."""

    def presses(self, n, start=0.0, gap=1.0, camera="SONY ILCE-7RM3"):
        return [row(f"P{i:02d}.ARW", start + i * gap, drive="continuous", seq=1, camera=camera,
                    sharp=200.0 + i) for i in range(n)]

    @staticmethod
    def measure_from(steps_by_pair):
        return lambda a, b: steps_by_pair.get((a["filename"], b["filename"]))

    def sweep_measure(self, rows, step=(0.0, -0.22, 0.10)):
        return self.measure_from({(a["filename"], b["filename"]): step for a, b in zip(rows, rows[1:])})

    def test_segments_of_a_clean_sweep(self):
        self.assertEqual(stacks.sweep_segments([(0, -0.2, 0.1)] * 5), [(0, 5)])

    def test_a_reversal_or_a_weak_overlap_splits_or_ends_a_sweep(self):
        left, right, weak = (0, -0.2, 0.1), (0, 0.2, 0.1), (0, -0.2, 0.02)
        self.assertEqual(stacks.sweep_segments([left, left, right, right]), [(0, 2), (2, 4)])
        self.assertEqual(stacks.sweep_segments([left, left, weak, left, left]), [(0, 2), (3, 5)])
        self.assertEqual(stacks.sweep_segments([left, None, left]), [])              # too short either side

    def test_small_or_sideways_or_uneven_steps_are_no_sweep(self):
        self.assertEqual(stacks.sweep_segments([(0, -0.05, 0.1)] * 4), [])           # under 8 % of the frame
        self.assertEqual(stacks.sweep_segments([(0.15, -0.12, 0.1)] * 4), [(0, 4)])   # mostly down: a vertical sweep
        self.assertEqual(stacks.sweep_segments([(0.12, -0.12, 0.1)] * 4), [])         # as much across as along
        self.assertEqual(stacks.sweep_segments([(0, -0.1, 0.1), (0, -0.4, 0.1), (0, -0.1, 0.1)]), [])  # uneven

    def test_presses_that_sweep_become_one_pano_stack(self):
        rows = self.presses(6)
        sts = stacks.build_stacks(rows, measure=self.sweep_measure(rows))
        self.assertEqual([s["kind"] for s in sts], ["pano"])
        self.assertEqual([f["file"] for f in sts[0]["frames"]], [r["filename"] for r in rows])
        self.assertEqual(sts[0]["lead"], rows[-1]["rowid"])                         # the sharpest frame
        self.assertFalse(sts[0]["pano_candidate"])

    def test_without_a_measure_they_stay_separate(self):
        self.assertEqual([s["kind"] for s in stacks.build_stacks(self.presses(6))], ["single"] * 6)

    def test_frames_either_side_that_do_not_fit_stay_out(self):
        rows = self.presses(7)
        steps = {(a["filename"], b["filename"]): (0, -0.22, 0.1) for a, b in zip(rows[1:6], rows[2:6])}
        steps[(rows[0]["filename"], rows[1]["filename"])] = (0.03, 0.0, 0.03)          # a different shot first
        sts = stacks.build_stacks(rows, measure=self.measure_from(steps))
        self.assertEqual([(s["kind"], len(s["frames"])) for s in sts],
                         [("single", 1), ("pano", 5), ("single", 1)])

    def test_presses_too_far_apart_or_from_two_cameras_are_not_joined(self):
        slow = self.presses(5, gap=4.0)
        self.assertEqual({s["kind"] for s in stacks.build_stacks(slow, measure=self.sweep_measure(slow))}, {"single"})
        mixed = self.presses(4)
        mixed[2]["camera"] = "Apple iPhone 17 Pro"
        self.assertNotIn("pano", {s["kind"] for s in stacks.build_stacks(mixed, measure=self.sweep_measure(mixed))})

    def test_a_burst_in_the_middle_continues_or_breaks_the_sweep(self):
        rows = self.presses(3) + [row("B1.ARW", 3.0, drive="continuous", seq=1), row("B2.ARW", 3.1, drive="continuous", seq=2)] \
            + self.presses(3, start=4.0)
        # When the burst continues the sweep, the whole sequence becomes one pano
        kinds = [(s["kind"], len(s["frames"])) for s in stacks.build_stacks(rows, measure=lambda a, b: (0, -0.22, 0.1))]
        self.assertEqual(kinds, [("pano", 8)])
        # When the burst is stationary (not sweeping), it still splits the run
        def broken(a, b):
            if "B" in a["filename"] or "B" in b["filename"]:
                return (0.0, -0.01, 0.3)
            return (0.0, -0.22, 0.1)
        kinds_broken = [(s["kind"], len(s["frames"])) for s in stacks.build_stacks(rows, measure=broken)]
        self.assertEqual(kinds_broken, [("pano", 3), ("burst", 2), ("pano", 3)])

    def burst(self, n, start=0.0, different=True, name="B"):
        """One long press whose neighbours look like different pictures (or, as usual, don't)."""
        looks = ("0" * 16, "f" * 16) if different else ("0" * 16, "0" * 15 + "1")
        return [row(f"{name}{i:02d}.ARW", start + i * 0.5, drive="continuous", seq=i + 1, phash=looks[i % 2])
                for i in range(n)]

    def kinds(self, rows, steps):
        """steps[i] is the step from rows[i] to rows[i + 1]."""
        measure = self.measure_from({(a["filename"], b["filename"]): s for a, b, s in zip(rows, rows[1:], steps)})
        return [(s["kind"], len(s["frames"])) for s in stacks.build_stacks(rows, measure=measure)]

    def test_a_whole_burst_that_sweeps_is_a_pano(self):
        left = (0.0, -0.2, 0.2)
        self.assertEqual(self.kinds(self.burst(10), [left] * 9), [("pano", 10)])
        self.assertEqual(self.kinds(self.burst(10), [(0.0, 0.0, 0.05)] + [left] * 8), [("single", 1), ("pano", 9)])

    def test_a_burst_that_only_partly_slides_stays_a_burst(self):
        left, still = (0.0, -0.2, 0.2), (0.0, -0.01, 0.3)
        self.assertEqual(self.kinds(self.burst(10), [left] * 6 + [still] * 3), [("burst", 10)])   # following a runner
        self.assertEqual(self.kinds(self.burst(3), [left] * 2), [("burst", 3)])                   # too few frames
        self.assertEqual(self.kinds(self.burst(5), [(0.0, -0.09, 0.2)] * 4), [("burst", 5)])      # too little slide

    def test_an_ordinary_burst_is_not_even_measured(self):
        def measure(a, b):
            self.fail("measured a burst of near-identical frames")
        self.assertEqual([s["kind"] for s in stacks.build_stacks(self.burst(8, different=False), measure=measure)], ["burst"])

    def test_a_frame_taken_twice_between_two_sweeps_leaves_them_one(self):
        left, twice = (0.0, -0.2, 0.2), (0.01, -0.02, 0.36)
        self.assertEqual(stacks.sweep_segments([left] * 3 + [twice] + [left] * 3), [(0, 7)])
        self.assertEqual(stacks.sweep_segments([left] * 3 + [twice, twice] + [left] * 3), [(0, 3), (5, 8)])
        self.assertEqual(stacks.sweep_segments([left] + [twice] + [left] * 3), [(2, 5)])          # one piece is no sweep
        self.assertEqual(stacks.sweep_segments([left] * 3 + [(0.0, 0.0, 0.05)] + [left] * 3), [(0, 3), (4, 7)])
        right = (0.0, 0.2, 0.2)
        self.assertEqual(stacks.sweep_segments([left] * 3 + [twice] + [right] * 3), [(0, 3), (4, 7)])

    def test_a_second_row_joins_but_a_second_try_does_not(self):
        left, right = (0.0, -0.2, 0.2), (0.0, 0.2, 0.2)
        row_down, same_row = (-0.17, -0.03, 0.07), (0.0, 0.03, 0.46)
        self.assertEqual(self.kinds(self.burst(10), [right] * 4 + [row_down] + [left] * 4), [("pano", 10)])
        self.assertEqual(self.kinds(self.burst(10), [right] * 4 + [same_row] + [left] * 4), [("pano", 5), ("pano", 5)])
        self.assertEqual(self.kinds(self.burst(10), [right] * 4 + [(-0.17, 0.0, 0.02)] + [left] * 4),
                         [("pano", 5), ("pano", 5)])                                             # no overlap at the turn

    def test_tight_overlap_step_with_strong_peak_stays_in_sweep(self):
        # 0.065 shift with strong peak (0.35) does not split the sweep
        steps = [(0, -0.15, 0.30), (0, -0.14, 0.30), (0, -0.065, 0.35), (0, -0.13, 0.30), (0, -0.12, 0.30)]
        self.assertEqual(stacks.sweep_segments(steps), [(0, 5)])

    def test_derived_pano_dng_does_not_chop_off_final_frame(self):
        rows = self.presses(5) + [row("P04-Pano.dng", 4.1, drive=None, seq=None)]
        sts = stacks.build_stacks(rows, measure=self.sweep_measure(rows[:5]))
        self.assertEqual([(s["kind"], len(s["frames"])) for s in sts], [("pano", 5), ("single", 1)])
        self.assertEqual(sts[1]["frames"][0]["file"], "P04-Pano.dng")

    def test_derived_hdr_dng_does_not_corrupt_or_glue_brackets(self):
        rows = [
            row("A1.ARW", 0.0, drive="bracket", seq=1, ev=-0.7, lum=110),
            row("A2.ARW", 0.1, drive="bracket", seq=2, ev=-3.7, lum=50),
            row("A3.ARW", 0.2, drive="bracket", seq=3, ev=2.3, lum=180),
            row("A1-HDR.dng", 0.3, drive=None, seq=None, ev=-3.7, lum=68),
            row("B1.ARW", 1.1, drive="bracket", seq=1, ev=-0.7, lum=110),
            row("B2.ARW", 1.2, drive="bracket", seq=2, ev=-3.7, lum=49),
            row("B3.ARW", 1.3, drive="bracket", seq=3, ev=2.3, lum=179),
        ]
        sts = stacks.build_stacks(rows)
        self.assertEqual([(s["kind"], len(s["frames"])) for s in sts],
                         [("bracket", 3), ("single", 1), ("bracket", 3)])

    def test_consecutive_canon_brackets_split_into_triples(self):
        rows = [
            row("IMG_1.JPG", 0.00, camera="Canon", drive="bracket", seq=None, lum=135),
            row("IMG_2.JPG", 0.19, camera="Canon", drive="bracket", seq=None, lum=115),
            row("IMG_3.JPG", 0.39, camera="Canon", drive="bracket", seq=None, lum=158),
            row("IMG_4.JPG", 1.01, camera="Canon", drive="bracket", seq=None, lum=137),
            row("IMG_5.JPG", 1.19, camera="Canon", drive="bracket", seq=None, lum=118),
            row("IMG_6.JPG", 1.39, camera="Canon", drive="bracket", seq=None, lum=159),
        ]
        sts = stacks.build_stacks(rows)
        self.assertEqual([(s["kind"], len(s["frames"])) for s in sts], [("bracket", 3), ("bracket", 3)])

    def test_culled_sony_bracket_frames_far_apart_do_not_glue(self):
        rows = [
            row("DSC1.ARW", 0.0, drive="bracket", seq=1, ev=0.0, lum=45),
            row("DSC2.ARW", 35.0, drive="bracket", seq=2, ev=0.0, lum=45),
            row("DSC3.ARW", 47.0, drive="bracket", seq=3, ev=0.0, lum=45),
        ]
        sts = stacks.build_stacks(rows)
        self.assertEqual([s["kind"] for s in sts], ["single", "single", "single"])

    def test_pano_confirmed_rejects_unrelated_noise_frames(self):
        rng = np.random.default_rng(42)
        noise = [rng.random((120, 160)).astype(np.float32) for _ in range(4)]
        self.assertFalse(stacks.pano_confirmed(noise))

    def test_attach_merges_attaches_hdr_and_pano_and_hides_standalone(self):
        rows = [
            row("DSC05040.ARW", 0.0, drive="bracket", seq=1, ev=-0.7, lum=110),
            row("DSC05041.ARW", 0.1, drive="bracket", seq=2, ev=-3.7, lum=50),
            row("DSC05042.ARW", 0.2, drive="bracket", seq=3, ev=2.3, lum=180),
            row("DSC05040-HDR.dng", 0.3, drive=None, seq=None, lum=95),
            row("DSC05099.ARW", 10.0, drive="single", seq=0),
        ]
        st = stacks.build_stacks(rows)
        self.assertEqual([(s["kind"], len(s["frames"])) for s in st], [("bracket", 3), ("single", 1), ("single", 1)])
        attached = stacks.attach_merges(st)
        self.assertEqual([(s["kind"], len(s["frames"])) for s in attached], [("bracket", 4), ("single", 1)])
        b = attached[0]
        self.assertEqual(b["merged"]["file"], "DSC05040-HDR.dng")
        self.assertEqual(b["merged"]["kind"], "hdr")
        self.assertEqual(b["merged"]["source_count"], 3)
        self.assertEqual(b["lead"], b["frames"][0]["id"])
        self.assertTrue(b["frames"][0]["is_merged"])
        self.assertTrue(all(not f["is_merged"] for f in b["frames"][1:]))

    def test_phase_step_finds_a_known_slide(self):
        rng = np.random.default_rng(1)
        scene = rng.random((120, 400)).astype(np.float32)
        a, b = scene[:, :200], scene[:, 40:240]                                        # b is 40 px further right
        dy, dx, peak = stacks.phase_step(a, b)
        self.assertAlmostEqual(dx, -40 / 200, places=2)
        self.assertAlmostEqual(dy, 0.0, places=2)
        self.assertGreater(peak, 0.1)
        _, _, unrelated = stacks.phase_step(a, rng.random((120, 200)).astype(np.float32))
        self.assertLess(unrelated, stacks.PANO_STEP_MIN_PEAK)
