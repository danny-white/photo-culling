import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
try:
    import cv2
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
        def worth(level, ev, iso, ref_iso):     # level as the reference shows it
            gain = 2. ** -ev
            return float(h.worth(torch.tensor(level / gain), gain, iso, ref_iso))
        # Three stops of shutter are eight times the light, three stops of ISO are none.
        self.assertAlmostEqual(worth(.1, 3, 100, 100), 8, delta=.3)
        self.assertAlmostEqual(worth(.1, 3, 800, 100), 1, delta=.05)
        # A darker frame at a lower ISO can hold nearly as much light as the reference.
        self.assertAlmostEqual(worth(.5, -3, 100, 640), .8, delta=.06)
        self.assertAlmostEqual(worth(.5, -3, 100, 100), 1 / 8, delta=.01)
        # Near black the higher ISO still wins: it lifts the signal over the read noise.
        self.assertGreater(worth(.0002, 3, 1600, 200), 5)

    def merge_still(self, scene, shots, seed=1):
        rng = np.random.default_rng(seed)
        frames = []
        for ev, iso in shots:
            signal = scene * 2. ** ev
            noisy = signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))
            frames.append(self.frame(ev, np.minimum(noisy, 1).astype(np.float32), iso))
        H, W = scene.shape[:2]
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            return h.merge_n_frames_gpu(frames, torch.device("cpu"))[0], frames

    def test_noise_is_close_to_the_least_the_frames_allow(self):
        # Shadows, midtones and light parts side by side, for brackets on auto ISO and on a fixed one.
        scene = np.repeat(np.repeat(np.float32([.0005, .004, .03, .2, .4]), 128)[None, :, None], 480, 0).repeat(3, 2)
        for shots in ([(-3, 100), (0, 200), (3, 1600)], [(-3, 100), (0, 640), (3, 5120)], [(-3, 100), (0, 100), (3, 100)]):
            merged, _ = self.merge_still(scene, shots)
            for k in range(5):
                level = float(scene[0, k * 128 + 64, 0])
                part = merged[20:-20, k * 128 + 24:k * 128 + 104]
                best = sum(1 / (4. ** -ev * h.noise_variance(np.float32(level * 2. ** ev), iso)) for ev, iso in shots if level * 2. ** ev < .8) ** -.5
                self.assertLess(part.std(), 1.1 * best, (shots, level))
                self.assertAlmostEqual(part.mean(), level, delta=.02 * level + best / 20)

    def test_grain_is_even_where_something_moved(self):
        # A coat in deep shadow that moved: only the reference shows it, in coloured specks among clean surroundings.
        H, W = 480, 640
        scene = np.full((H, W, 3), .004, np.float32)
        shots = [(-3, 100), (0, 200), (3, 1600)]
        rng = np.random.default_rng(3)
        frames = []
        for ev, iso in shots:
            at = scene.copy()
            if ev == 0:
                at[140:340, 200:440] = .0012
                at[140:340, 300:304] = .02       # a seam in it
            signal = at * 2. ** ev
            frames.append(self.frame(ev, (signal + rng.normal(size=at.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32), iso))
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        coat, before = merged[180:300, 340:400], frames[1].img[180:300, 340:400]
        self.assertAlmostEqual(coat.mean(), .0012, delta=.00004)            # still where the reference has it
        self.assertLess(coat.std(), .7 * before.std())
        # Not smoother than the parts that all frames show, and the seam is as sharp as it was.
        self.assertGreater(coat.std(), .5 * merged[20:100, 340:400].std())
        np.testing.assert_allclose(merged[180:300, 296:308].mean(0), frames[1].img[180:300, 296:308].mean(0), atol=.0004)

    def test_shadows_that_only_the_reference_shows_have_no_tint(self):
        # Red was too dark by a third of the read noise in the reference. Around leaves that swayed, the shadows were teal.
        H, W = 480, 640
        rng = np.random.default_rng(6)
        frames = []
        for ev in (-3, 0, 3):
            at = np.full((H, W, 3), .002, np.float32)
            if ev == 0:
                at[140:340, 200:440] = .0006
                at[..., 0] -= .00007
            signal = at * 2. ** ev
            frames.append(self.frame(ev, (signal + rng.normal(size=at.shape) * np.sqrt(h.noise_variance(signal, 100))).astype(np.float32)))
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        red, green, blue = merged[180:300, 240:400].mean((0, 1))
        self.assertAlmostEqual(red / green, 1, delta=.03)       # .89 as the reference has it
        self.assertAlmostEqual(blue / green, 1, delta=.03)
        self.assertAlmostEqual(green, .0006, delta=.00008)

    def test_black_level_error_does_not_pass_for_movement(self):
        # Black is off by up to the read noise, up in one part of the sensor and down in another. In deep shadow
        # brighter frames were left out in patches for it, which showed as dark and coloured clumps.
        H, W, gain = 1536, 640, 1 / 8
        rng = np.random.default_rng(7)
        shot = lambda signal, iso: torch.from_numpy((signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32))[None]
        scene = np.full((3, H, W), .0008, np.float32)
        error = .0002 * np.tanh(np.linspace(-3, 3, H, dtype=np.float32))[None, :, None]
        moved = scene.copy()
        moved[:, 300:, 300:320] = .0002
        base, donor = shot(scene + error, 100), shot(moved / gain, 400)
        cells = self.misfit(base, donor, gain, 100, 400)
        black = h.spread(cells, np.arange(H), np.arange(W), "cpu")[1]
        np.testing.assert_allclose(black[0, :, 40:-40].mean((0, 2)), -error[0, 40:-40, 0], atol=.00005)
        with_it = h.agreement(base, donor, gain, 100, 400, black=black)[0, 0]
        without = h.agreement(base, donor, gain, 100, 400)[0, 0]
        for rows in (slice(20, 180), slice(-180, -20)):
            self.assertLess(without[rows, 20:270].mean(), .5)
            self.assertGreater(with_it[rows, 20:270].mean(), .97)
        self.assertLess(with_it[-180:-20, 304:316].max(), .1)       # what did move is still seen
        # Rows in strips are the same as in one piece.
        torch.testing.assert_close(h.spread(cells, np.arange(100, 130), np.arange(W), "cpu")[1], black[:, :, 100:130])

    def test_a_crowd_that_moved_does_not_pass_for_an_offset_in_black(self):
        # Dark clothes and hair, elsewhere in the brighter frame. The mask had gaps, and what they showed tinted a whole crowd purple.
        H, W, gain, iso = 960, 1920, 1 / 8, 8000
        limit = h.black_error(iso, iso, gain)
        rng = np.random.default_rng(5)
        shot = lambda signal: torch.from_numpy((signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32))[None, :, ::4, ::4]
        scene = np.full((3, H, W), 2 * limit, np.float32)
        other = scene.copy()
        other[:, :, :1100] += np.float32([.5, -.5, .4])[:, None, None] * limit
        moved = torch.zeros(H // 4, W // 4)
        moved[:, :275] = (torch.arange(275) % 5 < 2).float()
        base, donor = shot(scene), shot(other / gain)
        cells = h.smooth_misfit(base, donor * gain, donor.amax(1, keepdim=True), moved, iso, iso, gain)
        self.assertLess(np.abs(cells[:, :30, 1:]).max() / limit, .1)

    def test_an_offset_in_black_is_not_carried_far(self):
        # It was measured at one side only. Half a picture away, where everything had moved, it is anybody's guess.
        H, W, gain, iso = 960, 3200, 1 / 8, 8000
        limit = h.black_error(iso, iso, gain)
        rng = np.random.default_rng(5)
        shot = lambda signal: torch.from_numpy((signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32))[None, :, ::4, ::4]
        scene = np.full((3, H, W), 2 * limit, np.float32)
        moved = torch.zeros(H // 4, W // 4)
        moved[:, :600] = 1
        base, donor = shot(scene), shot((scene + .4 * limit) / gain)
        black = h.smooth_misfit(base, donor * gain, donor.amax(1, keepdim=True), moved, iso, iso, gain)[..., 1:] / limit
        np.testing.assert_allclose(black[:, 80:], .4, atol=.1)
        self.assertLess(np.abs(black[:, :45]).max(), .1)

    def test_a_gap_in_a_crowd_does_not_speak_for_all_of_it(self):
        # Where nearly everything had moved, a single gap was off by nearly the read noise, and that went for 9 x 9 cells around.
        H, W, gain, iso = 960, 1920, 1 / 8, 5000
        limit = h.black_error(iso, iso, gain)
        rng = np.random.default_rng(5)
        shot = lambda signal: torch.from_numpy((signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32))[None, :, ::4, ::4]
        scene = np.full((3, H, W), 2 * limit, np.float32)
        other = scene.copy()
        other[:, 300:660, 300:660] += np.float32([.5, 0, .8])[:, None, None] * limit
        moved = torch.zeros(H // 4, W // 4)
        moved[:, :400] = 1
        moved[75:165, 75:165] = 0
        base, donor = shot(scene), shot(other / gain)
        black = h.smooth_misfit(base, donor * gain, donor.amax(1, keepdim=True), moved, iso, iso, gain)[..., 1:] / limit
        self.assertLess(np.abs(black[:, :40]).max(), .4)        # .8 in the gap

    def test_darker_frames_do_not_tint_the_shadows_of_the_brightest(self):
        # A sunset, all at one ISO, with the brightest frame as the reference. Black was off a little in the darker ones,
        # and times 8 that made the ground purple.
        iso, H, W = 5000, 480, 640
        read = float(np.sqrt(h.noise_model(iso)[1]))
        rng = np.random.default_rng(4)
        scene = np.full((H, W, 3), 12 * read, np.float32)
        scene[:200] = .3
        frames = []
        for ev, error in ((-6, [.4, -.4, .4]), (-3, [.4, -.4, .4]), (0, [0, 0, 0])):
            signal = scene * 2. ** ev
            noisy = signal + np.float32(error) * read + rng.normal(size=scene.shape) * np.sqrt(h.noise_variance(signal, iso))
            frames.append(self.frame(ev, noisy.astype(np.float32), iso))
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "pick_reference", return_value=2), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        red, green, blue = merged[260:-20, 20:-20].mean((0, 1))
        self.assertAlmostEqual(red / green, 1, delta=.01)
        self.assertAlmostEqual(blue / green, 1, delta=.01)

    def misfit(self, base, donor, gain, base_iso, donor_iso):
        donor = donor[:, :, ::4, ::4]
        return h.smooth_misfit(base[:, :, ::4, ::4], donor * gain, donor.amax(1, keepdim=True), torch.zeros(donor.shape[2:]), base_iso, donor_iso, gain)

    def test_a_dark_window_frame_in_a_brighter_wall_has_no_blotches(self):
        # Black is off by half the read noise in the brighter frame. Measured mostly on the wall, where that frame is a little
        # darker, it came out with the wrong sign, and the brighter frame was left out of the window frame in spots.
        H, W = 480, 640
        rng = np.random.default_rng(6)
        frames = []
        for ev in (-3, 0, 3):
            at = np.full((H, W, 3), .0022, np.float32)
            at[:, 290:350] = .0002
            if ev == 3:
                at = np.where(at > .001, at * .94, at + .00013)
            signal = at * 2. ** ev
            frames.append(self.frame(ev, (signal + rng.normal(size=at.shape) * np.sqrt(h.noise_variance(signal, 100))).astype(np.float32), 100))
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        least = np.sqrt(h.noise_variance(np.float64(.00033 * 8), 100)) / 8
        self.assertLess(merged[60:-60, 300:340].std() / least, 1.12)

    def test_what_noise_made_dark_does_not_pass_for_an_offset_in_black(self):
        # A wall just too bright to measure black on. Only the samples that were dark by chance counted, and it turned green.
        H, W = 512, 640
        for ref_iso, iso, gain in ((100, 100, 1 / 8), (640, 5120, 1 / 8), (100, 100, 8)):
            rng = np.random.default_rng(8)
            shot = lambda signal, iso: torch.from_numpy((signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32))[None]
            limit = h.black_error(ref_iso, iso, gain)
            wall = np.full((3, H, W), 10.4 * limit, np.float32)
            cells = self.misfit(shot(wall, ref_iso), shot(wall / gain, iso), gain, ref_iso, iso)
            self.assertLess(np.abs(cells[..., 1:]).max() / limit, .3, msg=(ref_iso, iso, gain))

    def test_a_brighter_sky_does_not_spoil_the_black_level_of_the_roof(self):
        # One frame showed the sky 3% darker. Next to it that passed for an offset in black, and the roof was left
        # to the noisy reference, with its green cast.
        H, W, gain = 512, 640, 1 / 8
        rng = np.random.default_rng(3)
        shot = lambda signal, iso: torch.from_numpy((signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32))[None]
        scene = np.full((3, H, W), .0009, np.float32)
        scene[:, :200] = .08
        other = scene.copy()
        other[:, :200] *= .97
        base, donor = shot(scene + .0001, 100), shot(other / gain, 100)
        cells = self.misfit(base, donor, gain, 100, 100)
        share, black = h.spread(cells, np.arange(H), np.arange(W), "cpu")
        self.assertAlmostEqual(float(share[0, :, 40:190].mean()), -.03, delta=.004)
        np.testing.assert_allclose(black[0, :, 205:].numpy(), -.0001, atol=.00006)
        self.assertGreater(h.agreement(base, donor, gain / (1 + share), 100, 100, black=black)[0, 0, 212:-20, 20:-20].mean(), .97)

    def test_colour_fringes_along_a_roof_do_not_tint_a_clipped_sky(self):
        # Green clips in the reference, and at the roof every colour is a little out of place, more in one frame.
        H, W = 960, 1280
        neutral = np.float32([.5, 1, .6])
        y, x = np.mgrid[:H, :W].astype(np.float32)
        frames = []
        for ev in (-3, 0, 3):
            layers = []
            for c, slip in enumerate((-4, 0, 4)):
                roof = np.clip((y - 200 - .2 * x - slip * (1 + .8 * (ev < 0))) / 120, 0, 1)      # out of focus
                layers.append((1.6 * (1 - roof) + .002 * roof) * neutral[c])
            frames.append(self.frame(ev, np.minimum(np.stack(layers, -1) * 2. ** ev, 1).astype(np.float32), neutral=neutral))
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, stats = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        self.assertEqual(stats["ref_frame"], "0.ARW")
        sky = (merged / neutral)[y < 180 + .2 * x]
        np.testing.assert_allclose(sky[:, [0, 2]] / sky[:, [1]], 1, atol=.01)

    def test_a_shutter_that_lets_less_through_at_one_side_leaves_no_patches(self):
        # 10% less over the last few hundred pixels: too narrow for exposure_match. The frame was left out in patches there.
        H, W = 480, 3200
        rng = np.random.default_rng(4)
        x = np.arange(W, dtype=np.float32)[None, :, None]
        frames = []
        for ev, iso in ((-1.5, 100), (0, 320)):
            signal = np.full((H, W, 3), .1, np.float32) * 2. ** ev * (1 - .1 * np.exp(-x / 250) * (ev < 0))
            frames.append(self.frame(ev, (signal + rng.normal(size=signal.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32), iso))
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
        soft = cv2.GaussianBlur(merged, (0, 0), 4)[30:-30]
        side, middle = soft[:, 10:400], soft[:, 1600:1990]
        self.assertAlmostEqual(side.mean() / middle.mean(), 1, delta=.004)
        self.assertLess(side.std() / side.mean(), .003)        # .0045 to .006 with patches, .0015 is noise
        self.assertLess(merged[30:-30, 10:400].std(), 1.1 * merged[30:-30, 1600:1990].std())

    def test_a_faint_edge_that_moved_leaves_no_trace(self):
        # A strap that hangs elsewhere in the reference. Pixel by pixel the difference is lost in the noise, and
        # the movement mask doesn't see it. The merge is calm enough to show a line 5 % off.
        H, W = 480, 640
        for moved_in, strap in ((-3, .0022), (3, .0032)):
            rng = np.random.default_rng(5)
            frames = []
            for ev, iso in [(-3, 100), (0, 640), (3, 5120)]:
                at = np.full((H, W, 3), .004, np.float32)
                if ev == moved_in:
                    at[:, 300:340] = strap
                signal = at * 2. ** ev
                frames.append(self.frame(ev, (signal + rng.normal(size=at.shape) * np.sqrt(h.noise_variance(signal, iso))).astype(np.float32), iso))
            with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
                 patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
                merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"))
            self.assertAlmostEqual(merged[60:-60, 304:336].mean() / merged[60:-60, 60:240].mean(), 1, delta=.025, msg=moved_in)

    def test_darker_frame_shows_in_the_inspection_maps_only_in_highlights(self):
        # It adds light everywhere now. The maps, and the warning about movement, are about what it is there for.
        H, W = 480, 640
        scene = np.full((H, W, 3), .1, np.float32)
        scene[:, 400:] = 2
        frames = [self.frame(ev, np.minimum(scene * 2. ** ev, 1).astype(np.float32)) for ev in (-3, 0, 3)]
        frames[0].img[200:300, 100:200] = .1 / 8 * 2.5      # something else stood here in the darker frame
        evidence = []
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3, dtype=np.float32), {})), \
             patch.object(h, "local_offsets", return_value=(np.zeros((H // 16, W // 16, 2), np.float32), 1.)):
            merged, _ = h.merge_n_frames_gpu(frames, torch.device("cpu"), evidence=evidence)
        recovered, _, protected, _, _, _, _, dark = np.concatenate(evidence, axis=1)
        self.assertLess(dark[:, :95].max(), .01)
        self.assertGreater(dark[:, 110:].min(), .99)
        self.assertLess(protected[40:80, 15:60].max(), .01)     # where it was turned away
        np.testing.assert_allclose(merged[210:290, 110:190], .1, rtol=.02)

    def test_grain_of_a_frame_is_left_alone_where_nothing_moved(self):
        noise = torch.from_numpy(np.random.default_rng(0).normal(.01, .001, (1, 3, 64, 64)).astype(np.float32))
        same = torch.full((1, 3, 64, 64), 1e-6)
        self.assertIs(h.even_grain(noise, noise, same, same, torch.ones(1, 1, 64, 64)), noise)

    def test_grain_does_not_depend_on_what_else_is_in_the_strip(self):
        noise = torch.from_numpy(np.random.default_rng(0).normal(.01, .001, (1, 3, 64, 128)).astype(np.float32))
        local, spread, clear = h.blur2d(noise, 2.5), torch.full((1, 3, 64, 128), 1e-6), torch.ones(1, 1, 64, 128)
        could = spread * .85 ** 2                 # most of the picture: 15% less grain if nothing had moved
        could[..., 96:] = spread[..., 96:] * .3   # and one part where much was left out
        whole = h.even_grain(noise, local, spread, could, clear)[..., :80]
        alone = h.even_grain(noise[..., :88], local[..., :88], spread[..., :88], could[..., :88], clear[..., :88])[..., :80]
        self.assertLess(float((whole - alone).abs().max()), 1e-7)
        self.assertLess(float(whole.std() / noise[..., :80].std()), .92)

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
