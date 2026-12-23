import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
try:
    import torch
    import hdr_merge as h
except ImportError:
    torch = None


@unittest.skipIf(torch is None, "requires merge dependencies")
class FusionTests(unittest.TestCase):
    def frame(self, ev, data, iso=100, neutral=None):
        return h.FrameInfo(Path(f"{ev}.ARW"), ev, "SONY", "test",
                           list(neutral) if neutral is not None else [1]*3, None, iso, data.copy())

    def test_clipped_sun_keeps_its_colour_without_a_rim(self):
        # Realistic camera neutral (Sony A7R III daylight: R/G/B ≈ [0.41, 1, 0.64]).
        neutral = np.array([0.41, 1.0, 0.64], np.float32)
        H, W = 128, 128
        yy, xx = np.mgrid[:H, :W].astype(np.float32)
        r = np.hypot(yy - H / 2, xx - W / 2)
        # Warm sky rising smoothly into a bright sun core that clips even at -3 EV.
        # Sky tint in WB space: warm golden [1.6, 1.0, 0.5] -> in camera space * neutral.
        tint = np.array([1.6, 1.0, 0.5], np.float32) * neutral
        intensity = 0.25 + 14.0 * np.exp(-((r / 28.0) ** 2))
        scene = intensity[:, :, None] * tint[None, None, :]
        # Keep a midtone border well below clip in all frames and a sun core clipped in all frames.
        frames = [self.frame(ev, (scene * (2.0 ** ev)).clip(0, 1).astype(np.float32), neutral=neutral)
                  for ev in (-3, 0, 3)]
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "alignment_check", return_value=None):
            output, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))

        wb = output / neutral
        luma = wb @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        darkest_clipped = (frames[0].img.max(axis=-1) >= 0.995)
        self.assertGreater(darkest_clipped.sum(), 400, "test scene must have a real clipped disk")

        # 1. Red and green clip in the core of the sun. They are estimated from blue, which does not.
        core = r < 6
        np.testing.assert_allclose(output[core], scene[core], rtol=.2)

        # 2. Clipped pixels must not be dimmer than the recovered sky ring around them.
        import scipy.ndimage as ndi
        ring = ndi.binary_dilation(darkest_clipped, iterations=3) & ~darkest_clipped
        self.assertGreaterEqual(float(luma[core].min()), float(np.percentile(luma[ring], 95)),
                                "clipped core is dimmer than surrounding sky")
        # No dark dip anywhere inside the clipped region compared to the ring median.
        self.assertGreaterEqual(float(luma[darkest_clipped].min()), float(np.median(luma[ring])) * 0.95)

        # 3. Pixels where the darkest frame still has real unclipped data are not flattened.
        unclipped_hi = (frames[0].img.max(axis=-1) > 0.3) & (frames[0].img.max(axis=-1) < 0.85)
        np.testing.assert_allclose(output[unclipped_hi], scene[unclipped_hi], atol=0.02)

    def test_all_clipped_full_frame_fallback_is_neutral(self):
        neutral = np.array([0.41, 1.0, 0.64], np.float32)
        white = np.ones((128, 128, 3), np.float32)
        frames = [self.frame(ev, white, neutral=neutral) for ev in (-3, 0, 3)]
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "alignment_check", return_value=None):
            output, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        wb = output / neutral
        np.testing.assert_allclose(wb[..., 0], wb[..., 1], rtol=1e-3)
        np.testing.assert_allclose(wb[..., 2], wb[..., 1], rtol=1e-3)
        self.assertGreaterEqual(float(wb.min()), 1.0)

    def test_clipped_intermediate_and_edges(self):
        scene = np.repeat(np.array([.1, 1.5, 4, 8, 12, 16], np.float32), 64)
        scene = np.broadcast_to(scene[None,:,None], (401,384,3)).copy()
        frames = [self.frame(ev, (scene * 2.**ev).clip(0,1)) for ev in (-6,-3,0,3,6)]
        maps = []
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3,dtype=np.float32), {})), \
             patch.object(h, "alignment_check", return_value=None):
            output, stats = h.merge_n_frames_gpu(frames, torch.device("cpu"), evidence=maps)
        # The middle frame is mostly clipped, so the darkest is the reference and sets the scale.
        self.assertEqual(stats["ref_frame"], "-6.ARW")
        output = output * 2 ** 6
        np.testing.assert_allclose(output[:,32::64], scene[:,32::64], atol=.005)
        self.assertEqual(np.concatenate(maps, axis=1).shape, (8,101,96))
        shift = np.eye(3,dtype=np.float32)
        shift[0,2] = .25
        _, ok = h.warp_strip(scene, shift, 0, 128, torch.device("cpu"))
        self.assertFalse(ok[:,:,:,-1].any())

    def test_thin_moving_shadow_edge_excludes_bright_donor(self):
        # The shifted boundary is narrower than the old morphological opening.
        # The rest of the wall should still benefit from the long exposure.
        ref = torch.full((1, 3, 128, 160), .016)
        ref[:, :, :, :80] = .006
        moved = ref.clone()
        moved[:, :, :, 80:83] = .006
        mask = h.compute_v1_region_mask_gpu(ref, moved, moved[:, :1] * 8, True)
        np.testing.assert_allclose(mask[20:-20, 79:84], 1, atol=1e-6)
        self.assertLess(mask[:, :35].max(), .01)
        self.assertLess(mask[:, -35:].max(), .01)

    def test_dark_object_before_a_bright_sky_is_left_out(self):
        # Near clipping the reference is only a lower limit. A head that had moved there in another
        # frame, darker or brighter, ended up as a dark patch in the sky.
        for level, sky in ((.9, .9), (1., 1.6)):
            for light in (1 / 8, 8.):
                ref = torch.full((1, 3, 200, 200), level)
                scene = torch.full_like(ref, sky)
                scene[:, :, 80:120, 80:120] = .04
                donor = (scene * light).clamp(max=1)
                with self.subTest(level=level, light=light):
                    mask = h.compute_v1_region_mask_gpu(ref, donor / light, donor.amax(1, keepdim=True), light > 1)
                    np.testing.assert_allclose(mask[82:118, 82:118], 1, atol=1e-6)
                    self.assertLess(mask[:20].max(), .01)
                    keep = h.agreement(ref, donor, 1 / light, 100, 100)[0, 0]
                    self.assertEqual(float(keep[84:116, 84:116].max()), 0)
                    self.assertEqual(float(keep[:70].min()), 1)

    def test_hidden_highlights_match_the_sky_around_them(self):
        base = np.ones((400, 400, 3), np.float32)
        base[300:] = .2
        estimate = base * 1.1
        estimate[300:] = .2
        measured = np.full((100, 100, 3), 3., np.float32)
        measured[75:] = .2
        sure = np.ones((100, 100), bool)
        sure[30:50, 30:50] = False
        measured[30:50, 30:50] = .04
        h.level_highlights(estimate, base, measured, sure)
        np.testing.assert_allclose(estimate[130:190, 130:190], 3, rtol=.05)
        np.testing.assert_array_equal(estimate[300:], base[300:])

    def test_uneven_shutter_is_matched_but_a_moved_object_is_not(self):
        # At 1/8000 s one corner of the dark frame was 0.4 stops off after a straight fit, and the
        # clouds filled in from it there were too bright, with a visible edge.
        H, W = 1600, 2400
        y, x = np.mgrid[:H:4, :W:4].astype(np.float32)
        scene = .3 + .1 * np.sin(x / 90) * np.sin(y / 70)
        corner = -.6 * np.exp(-((x / 500) ** 2 + (y / 400) ** 2))
        moved = np.hypot(x - 1500, y - 900) < 150
        tensor = lambda v: torch.from_numpy(np.repeat(v[None, None], 3, 1).astype(np.float32))
        ref = tensor(scene)
        error = {}
        for name, change in (("corner", 0), ("moved", .5 * moved)):
            donor = scene / 8 * 2 ** (change - corner - .6)
            match, count = h.exposure_match(ref, tensor(donor), 8., 100, 100)
            self.assertGreater(count, 400)
            gain = h.gain_field(8., match, np.arange(0, H, 4), np.arange(0, W, 4), H, W, torch.device("cpu"))
            error[name] = np.log2(gain[0, 0].numpy() * donor / scene)
        self.assertLess(np.abs(error["corner"][:60, :60]).max(), .3)
        self.assertLess(np.abs(error["corner"]).mean(), .03)
        # What moved stays different, so that the movement masks still see it.
        self.assertGreater(np.median(error["moved"][moved]), .35)

    def test_noise_around_black_stays_noise(self):
        # A night picture had 100,000 single pixels up to thousands of times too bright: where the noise
        # of the ISO 12800 frame fell just below black, its weight divided by almost nothing.
        rng = np.random.default_rng(4)
        H, W = 480, 640
        scene = np.full((H, W, 3), .0002, np.float32)
        scene[100:380, 200:440] = .3
        def shot(ev, iso):
            signal = scene * 2 ** ev
            return self.frame(ev, np.minimum(signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso)), 1).astype(np.float32), iso)
        frames = [shot(-3, 320), shot(0, 2500), shot(3, 12800)]
        limit = max(np.abs(f.img[:, :180]).max() * 2 ** -f.ev_log2 for f in frames)
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        dark = merged[:, :180]
        self.assertLess(np.abs(dark).max(), limit)
        self.assertAlmostEqual(float(dark.mean()), .0002, delta=.0001)

    def test_a_lamp_is_not_darker_than_its_glow(self):
        # The motion mask closes the middle of what it finds. A street lamp with a slightly different
        # glow in each frame was left out whole, and guessed at a fifth of its brightness.
        H, W = 480, 640
        y, x = np.mgrid[:H, :W].astype(np.float32)
        far = np.hypot(x - 320, y - 240)
        scene = np.repeat((.02 + 40 * np.exp(-(far / 38) ** 2))[..., None], 3, 2).astype(np.float32)
        ring = (far > 78) & (far < 100)
        def shot(ev, change=1.):
            return self.frame(ev, np.minimum(np.where(ring[..., None], scene * change, scene) * 2. ** ev, 1).astype(np.float32))
        frames = [shot(-3, 2.), shot(0), shot(3)]
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        self.assertGreater(merged[far < 40].min(), 7.9)
        glow = (far > 52) & (far < 66)
        np.testing.assert_allclose(merged[glow], scene[glow], rtol=.1)

    def test_a_head_before_a_lit_sky_is_still_left_out(self):
        clipped = torch.ones(1, 3, 100, 100)
        donor = torch.full_like(clipped, .4)
        donor[:, :, 10:30, 10:30] = 1       # the sun, in both frames
        donor[:, :, 40:60, 10:30] = .02     # a head that hides the sky in the darker one
        lit = h.steady_lamps(clipped, donor * 8, donor[:, :1], .7)
        self.assertTrue(lit[10:36, 10:30].all())
        self.assertFalse(lit[40:60, 10:30].any())
        self.assertFalse(lit[70:].any())

    def test_iso_does_not_buy_photons(self):
        scene = np.zeros((4,4,3))
        base = self.frame(0,scene)
        for frame in [self.frame(3,scene,400), self.frame(6,scene,3200)]:
            self.assertEqual(h.light_ratio(frame,base), 2)

    def test_bad_warp(self):
        H = np.eye(3)
        H[0,2] = .5
        self.assertEqual(h.alignment_check(H, 1.0), "insufficient overlap")
        self.assertEqual(h.alignment_check(np.eye(3), .1), "poor registration")
        self.assertEqual(h.alignment_check(np.eye(3), float("nan")), "insufficient common tones")
        self.assertIsNone(h.alignment_check(np.eye(3), .9))


class InspectionTests(unittest.TestCase):
    def test_plain_clipped_raw_preview_is_not_pink(self):
        import tempfile
        from PIL import Image
        from review import hdr_render
        neutral = np.array([0.41, 1.0, 0.64], np.float32)
        base = np.broadcast_to((0.12 * neutral)[None, None, :], (64, 64, 3)).copy()
        base[20:44, 20:44] = 1.0               # all 3 channels clipped in camera space
        base[16:20, 20:44] = [1.0, 1.0, 0.5]   # R & G clipped, B unclipped
        hdr = base.copy()
        with tempfile.TemporaryDirectory() as td:
            with patch.object(hdr_render, "ASSETS", Path(td)):
                key = hdr_render.save_pair(base, hdr, neutral, None)
                d = Path(td) / key
                for ev, suffix in hdr_render.SHIFTS.items():
                    rgb = np.asarray(Image.open(d / f"base-{suffix}.jpg"), dtype=np.int16)
                    core = rgb[24:40, 24:40]
                    # Clipped core must be neutral (not pink/magenta).
                    self.assertLessEqual(int(np.abs(core[..., 0] - core[..., 1]).max()), 3,
                                         f"base-{suffix} core R-G cast: {core[0, 0]}")
                    self.assertLessEqual(int(np.abs(core[..., 2] - core[..., 1]).max()), 3,
                                         f"base-{suffix} core B-G cast: {core[0, 0]}")
                    # Partially clipped warm ring must not turn magenta (B must not exceed G).
                    ring = rgb[17:19, 24:40]
                    self.assertLessEqual(int((ring[..., 2] - ring[..., 1]).max()), 3,
                                         f"base-{suffix} ring magenta cast: {ring[0, 0]}")

    def test_same_transform_preserves_midtones_across_shifts(self):
        from review.hdr_render import render, transform, SHIFTS
        base = np.full((32, 48, 3), .08, np.float32)
        hdr = base.copy()
        hdr[-1] = 12
        color = transform(base, [1, 1, 1], None)
        for ev in SHIFTS:
            np.testing.assert_array_equal(np.asarray(render(hdr, color, ev))[:-1],
                                          np.asarray(render(base, color, ev))[:-1])

    def test_warning_is_independent_and_unknown_does_not_claim_gain(self):
        from review.stacks import _hdr_value_of
        sources = [dict(file='a', id=1), dict(file='b', id=2)]
        info = dict(key='a'*32, recovered_pct=2, shadow_pct=0, shadow_stops=0,
                    protected_pct=18, excluded_count=0, remaining_pct=0)
        value = _hdr_value_of(sources, dict(ref_frame='b', inspection=info))
        self.assertEqual((value['base_id'], value['verdict'], value['warning']), (2, 'caution', True))
        self.assertIn('2.0% recovered', value['summary'])
        info.update(protected_pct=2, recovered_pct=0, shadow_pct=48, shadow_stops=2.9, excluded_count=1)
        risk = _hdr_value_of(sources, dict(inspection=info))
        self.assertEqual(risk['verdict'], 'caution')
        self.assertTrue(risk['summary'].startswith('Check alignment'))
        self.assertIn('2.9 stops', risk['summary'])
        info.update(excluded_count=0)
        self.assertEqual(_hdr_value_of(sources, dict(inspection=info))['verdict'], 'worth')
        legacy = _hdr_value_of(sources, dict(hdr_max=9))
        self.assertNotIn('inspection', legacy)
        self.assertIn('unknown', legacy['summary'])

    def test_revision_is_bound_to_exact_pair(self):
        import sqlite3
        from review.hdr_render import lookup
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE images(filename,path);
            INSERT INTO images VALUES ('a','/a'),('b','/b'),('out','/out');
            CREATE TABLE merges(kind,status,staged_path,final_path,source_ids,stats_json,folder,output_file);
            INSERT INTO merges VALUES ('hdr','ok','/out',NULL,'[1,2]',
              '{"ref_frame":"b","inspection":{"key":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}','/lib','out');
        """)
        key = 'a'*32
        self.assertEqual(lookup(db, 2, key)[1], 'base')
        self.assertEqual(lookup(db, 3, key)[1], 'hdr')
        for row, rev in [(1, key), (2, 'b'*32), (3, '../')]:
            with self.assertRaises(ValueError):
                lookup(db, row, rev)


@unittest.skipIf(torch is None, "requires merge dependencies")
class RepairTests(unittest.TestCase):
    def test_detect_and_repair_dng_without_raws(self):
        import tempfile
        import hdr_repair as hr

        neutral = np.array([0.41, 1.0, 0.64], np.float32)
        H, W = 96, 96
        yy, xx = np.mgrid[:H, :W].astype(np.float32)
        r = np.hypot(yy - H / 2, xx - W / 2)
        # Recovered warm sky around a flat ~(1,1,1) base-fallback sun disk.
        sky = (0.3 + 5.5 * np.exp(-((r / 24.0) ** 2)))[:, :, None] * (np.array([1.5, 1.0, 0.5], np.float32) * neutral)
        img = sky.astype(np.float32)
        disk = r < 14
        img[disk] = 0.9995117  # exact float16 value observed in DSC04856-HDR.dng

        ref = h.FrameInfo(Path("ref.ARW"), 0.0, "SONY", "ILCE-7RM3", neutral.tolist(), None, 100.0, None)
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "test-HDR.dng"
            repaired = Path(td) / "test-HDR-repaired.dng"
            with patch("hdr_repair.subprocess.run"):
                hr.write_compressed_float16_dng(src, img, ref, tile_size=64)
                orig_bytes = src.read_bytes()

                # Dry-run report: detects the disk without modifying the file.
                dry = hr.inspect_or_repair_dng(src, apply=False, workers=2)
                self.assertEqual(dry["status"], "affected")
                self.assertEqual(dry["affected_pixels"], int(disk.sum()))
                self.assertEqual(src.read_bytes(), orig_bytes)

                # Repair to separate output without any RAWs.
                rep = hr.inspect_or_repair_dng(src, out_path=repaired, workers=2)
                self.assertEqual(rep["status"], "repaired")
                self.assertEqual(src.read_bytes(), orig_bytes)

                fixed, meta = hr.read_float16_dng(repaired, workers=2)
                wb = fixed / np.array(meta.as_shot_neutral, np.float32)
                core = r < 5
                core_wb = wb[core]
                spread = (core_wb.max(axis=-1) - core_wb.min(axis=-1)) / core_wb.mean(axis=-1)
                self.assertLess(float(spread.max()), 0.02)
                # Brighter than surrounding sky, and unclipped pixels untouched.
                self.assertGreater(float(core_wb.mean()), 5.0)
                outside = ~disk
                np.testing.assert_allclose(fixed[outside], img[outside], rtol=1e-2, atol=1e-2)

                # Re-scanning the repaired DNG reports clean.
                again = hr.inspect_or_repair_dng(repaired, apply=False, workers=2)
                self.assertEqual(again["status"], "clean")
