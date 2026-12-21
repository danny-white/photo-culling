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
    def frame(self, ev, data, iso=100):
        return h.FrameInfo(Path(f"{ev}.ARW"), ev, "SONY", "test", [1]*3, None, iso, data.copy())

    def test_clipped_intermediate_and_edges(self):
        scene = np.repeat(np.array([.1, 1.5, 4, 8, 12, 16], np.float32), 64)
        scene = np.broadcast_to(scene[None,:,None], (401,384,3)).copy()
        frames = [self.frame(ev, (scene * 2.**ev).clip(0,1)) for ev in (-6,-3,0,3,6)]
        maps = []
        with patch.object(h, "solve_homography_gpu", return_value=(np.eye(3,dtype=np.float32), {})), \
             patch.object(h, "alignment_check", return_value=None):
            output, stats = h.merge_n_frames_gpu(frames, torch.device("cpu"), evidence=maps)
        np.testing.assert_allclose(output[:,32::64], scene[:,32::64], atol=.005)
        self.assertEqual(np.concatenate(maps, axis=1).shape, (8,101,96))
        shift = np.eye(3,dtype=np.float32)
        shift[0,2] = .25
        _, ok = h.warp_strip_homography_gpu(scene, shift, 0, 128, torch.device("cpu"))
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

    def test_iso_does_not_buy_photons(self):
        scene = np.zeros((4,4,3))
        base = self.frame(0,scene)
        for frame in [self.frame(3,scene,400), self.frame(6,scene,3200)]:
            self.assertEqual(h.light_ratio(frame,base), 2)

    def test_bad_warp(self):
        H = np.eye(3)
        H[0,2] = .5
        self.assertEqual(h.alignment_check(H, None, None, None, None, 1), "insufficient overlap")


class InspectionTests(unittest.TestCase):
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
