import json
import unittest
import weakref
from unittest.mock import Mock, patch

import numpy as np
try:
    import cv2
    import pano_render as pr
except ImportError:
    pr = None


def texture(h, w, seed=0):
    noise = np.random.default_rng(seed).random((h, w), np.float32)
    return .2 + cv2.GaussianBlur(noise, (0, 0), 2)


@unittest.skipIf(pr is None, "requires merge dependencies")
class PanoRender(unittest.TestCase):
    def test_exposure_prefers_exact_values_that_agree_with_exif(self):
        exif = {"ExposureTime": 1 / 60, "ISO": 100, "FNumber": 2}
        self.assertAlmostEqual(pr.exposure({**exif, "SonyExposureTime2": 1 / 64}), 100 / 64 / 4)
        self.assertAlmostEqual(pr.exposure({**exif, "SonyExposureTime2": 1 / 8}), 100 / 60 / 4)

    def test_field_of_view_comes_from_the_35mm_equivalent(self):
        """A Canon without one says 50 mm, but its smaller sensor sees what 80 mm would."""
        shots = [{"ExposureTime": 1, "FocalLength": 50, "FocalLength35efl": 80.4},
                 {"ExposureTime": 1, "FocalLength": 50, "FocalLength35efl": 80.4, "FocalLengthIn35mmFormat": 75},
                 {"ExposureTime": 1, "FocalLength": 50}]
        with patch.object(pr.subprocess, "run", return_value=Mock(stdout=json.dumps(shots))):
            self.assertEqual([f.lens.focal_35mm for f in pr.read_frames(["a", "b", "c"])], [80.4, 75, 50])

    def test_most_frames_decide_the_orientation(self):
        self.assertEqual(pr.common_flip([pr.Frame("a", 1, flip=f) for f in (6, 0, 6)]), 6)

    def test_clipped_channels_are_estimated_and_the_rest_untouched(self):
        neutral = np.array([.4, 1, .65], np.float32)
        true = np.full((160, 160, 3), .5, np.float32) * neutral
        true[60:100, 60:100] = 1.4 * neutral      # only green passes the clip
        rgb = np.minimum(true, 1)
        self.assertAlmostEqual(pr.recover_highlights(rgb, neutral), 1600 / 25600)
        np.testing.assert_allclose(rgb, true, rtol=.02)

    def test_warp_is_exact_where_nothing_moves_and_follows_a_shift(self):
        h, w, hfov = 200, 300, 40
        image = np.dstack([texture(h, w)] * 3)
        canvas = pr.Canvas(0, w, h, hfov, 0, 0, w, h)
        same, valid = pr.warp(image, pr.Lens(), canvas, np.eye(3), hfov, (0, 0, w, h))
        inside = valid > 0
        self.assertGreater(inside.mean(), .97)
        np.testing.assert_allclose(same[inside], image[inside], atol=2e-3)
        moved, _ = pr.warp(image, pr.Lens(), canvas, np.eye(3), hfov, (0, 0, w, h),
                           lambda x, y: (np.full_like(x, 5), np.full_like(y, -3)))
        np.testing.assert_allclose(moved[20:-20, 20:-20], image[17:-23, 25:-15], atol=2e-3)

    def test_canvas_points_undo_rays(self):
        x, y = np.meshgrid(np.linspace(50, 900, 7), np.linspace(20, 400, 5))
        for proj in (0, 1, 2):
            canvas = pr.Canvas(proj, 1000, 500, 90, 10, 5, 990, 480)
            back = canvas.points(canvas.rays(x, y))
            np.testing.assert_allclose(back, (x, y), atol=1e-6)

    def test_blend_keeps_even_tones_and_hides_a_step(self):
        W, H = 5000, 700        # two tiles, seam elsewhere
        left, right = np.full((H, 3000, 3), .5, np.float32), np.full((H, 3000, 3), .52, np.float32)
        frames = [((0, 0, 3000, H), left, np.ones((H, 3000), np.uint8)),
                  ((2000, 0, W, H), right, np.ones((H, 3000), np.uint8))]
        out = np.zeros((H, W, 3), np.float32)

        def emit(x, y, block):
            out[y:y + block.shape[0], x:x + block.shape[1]] = block
        pr.compose(frames, lambda x0, y0, x1, y1: np.broadcast_to(np.arange(x0, x1) >= 2500, (y1 - y0, x1 - x0)).astype(int),
                   W, H, emit)
        np.testing.assert_allclose(out[:, :1500], .5, atol=1e-4)
        np.testing.assert_allclose(out[:, -1500:], .52, atol=1e-4)
        self.assertLess(np.abs(np.diff(out[H // 2, :, 1])).max(), .0005)

    def test_frames_that_share_a_tile_are_held_one_at_a_time(self):
        """A slow sweep of 22 frames was killed at the ingest's 6 GB with all of them in memory."""
        H, W, n = 300, 1200, 8
        frames = [((100 * i, 0, 100 * i + 500, H), np.full((H, 500, 3), .5, np.float32), np.ones((H, 500), np.uint8))
                  for i in range(n)]
        real, held, most = pr.fill_outside, [], []

        def fill(img, valid):
            most.append(sum(r() is not None for r in held))
            filled = real(img, valid)
            held.append(weakref.ref(filled))
            return filled
        with patch.object(pr, "fill_outside", fill):
            pr.compose(frames, lambda x0, y0, x1, y1: np.broadcast_to(np.clip(np.arange(x0, x1) // 100, 0, n - 1),
                       (y1 - y0, x1 - x0)), W, H, lambda x, y, block: None)
        self.assertEqual((len(most), max(most)), (n, 0))

    def test_seam_shifts_are_measured_and_taken_out(self):
        scene = texture(700, 1200, 3)
        a, b = scene[:, :800], np.roll(scene, (2, 6), (0, 1))[:, 400:]
        frames = [((0, 0, 800, 700), a, np.ones(a.shape, bool)), ((400, 0, 1200, 700), b, np.ones(b.shape, bool))]
        owners = (np.arange(1200) >= 600)[None].repeat(700, 0).astype(int)
        joins = pr.seam_errors(frames, pr.seam_points(owners, 1, 40), linear=False)
        self.assertGreater(len(joins), 8)
        np.testing.assert_allclose(np.median(joins[:, 4:6], axis=0), (6, 2), atol=.1)
        shifts = pr.LocalShifts(joins, reach=100)
        at = np.array([600.0]), np.array([350.0])
        (ax, ay), (bx, by) = shifts.at(0, *at), shifts.at(1, *at)
        np.testing.assert_allclose((bx - ax, by - ay), ([6], [2]), atol=.3)
        self.assertLess(np.abs(shifts.at(0, np.array([50.0]), np.array([350.0]))).max(), .1)

    def followed(self, person, frames=4, step=180, size=1):
        """A camera turning past a scene, step pixels per frame. person(i): where someone is in frame i."""
        scene, out = texture(560, 800 + step * frames, 1), []
        for i in range(frames):
            image, at = scene[:, step * i:step * i + 800].copy(), person and person(i)
            if at:
                x, y = at
                image[y:y + 160, x:x + 120] = texture(160, 120, 9)[:, :800 - x]
            image = image.repeat(size, 0).repeat(size, 1)
            out.append(((step * i * size, 0, (step * i + 800) * size, 560 * size), image, np.ones(image.shape, bool)))
        return pr.followed(out)

    def test_scenery_alone_has_nothing_that_was_followed(self):
        self.assertEqual(self.followed(None), 0)

    def test_someone_who_stays_put_in_the_scene_was_not_followed(self):
        self.assertEqual(self.followed(lambda i: (600 - 180 * i, 200) if i < 4 else None), 0)

    def test_someone_kept_in_view_was_followed(self):
        self.assertGreater(self.followed(lambda i: (300, 200)), 10)
        self.assertGreater(self.followed(lambda i: (300 + 40 * i, 200 - 6 * i)), 10)
        self.assertGreater(self.followed(lambda i: (300, 200), frames=2), 5)

    def test_followed_means_the_same_for_every_size_of_frame(self):
        self.assertGreater(self.followed(lambda i: (300, 200), size=3), 10)
        self.assertEqual(self.followed(None, size=3), 0)

    def test_a_contradicted_measurement_is_dropped(self):
        joins = np.array([[600, y, 0, 1, 2, 1, .5] for y in range(0, 400, 40)], float)
        joins[4, 4] = 30
        kept = pr.LocalShifts(joins, reach=100).joins
        self.assertEqual((len(kept), kept[:, 4].max()), (9, 2))


if __name__ == "__main__":
    unittest.main()
