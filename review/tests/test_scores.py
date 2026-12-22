"""Unit and integration tests for DAN-450 pre-cull scoring, scenes, look-alikes, and logging."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "review"))

from review import mobile, scores  # noqa: E402


def _vec(angle_deg: float, dim: int = 8) -> np.ndarray:
    rad = np.deg2rad(angle_deg)
    v = np.zeros(dim, dtype=np.float32)
    v[0] = np.cos(rad)
    v[1] = np.sin(rad)
    return v


class ScoreMathTests(unittest.TestCase):
    def test_scenes_quick_and_similarity_rules(self):
        # 0->1: 20s apart, totally different -> same scene (<= 30s)
        # 1->2: 100s apart, cosine 0.99 -> same scene (<= 180s and >= 0.75)
        # 2->3: 100s apart, cosine 0.0 -> new scene (low similarity)
        # 3->4: 240s apart, cosine 1.0 -> new scene (> 180s)
        intervals = [(0, 0), (20, 20), (120, 120), (220, 220), (460, 460)]
        vecs = np.array([_vec(0), _vec(90), _vec(95), _vec(0), _vec(0)], dtype=np.float32)
        sim = vecs @ vecs.T
        self.assertEqual(scores.scenes_of(intervals, sim), [0, 0, 0, 1, 2])

    def test_closest_lookalike_respects_time_and_similarity(self):
        times = [0.0, 120.0, 200.0, 1000.0]
        # 0 and 2 are cosine ~0.998 within 200s; 0 and 1 are cosine ~0.866; 0 and 3 are cosine 1.0 but >600s
        vecs = np.array([_vec(0), _vec(30), _vec(3), _vec(0)], dtype=np.float32)
        sim = vecs @ vecs.T
        self.assertEqual(scores.closest_of(times, sim, 0), 2)
        self.assertEqual(scores.closest_of(times, sim, 3), None)

    def test_merged_panorama_uses_source_timestamps(self):
        # Merged DNG has merge timestamp 99999; sources were shot at 100..104
        stack = {
            "kind": "pano",
            "lead": 10,
            "merged": {"kind": "pano", "id": 1},
            "frames": [
                {"id": 10, "path": "/lib/2025/2025-10-05/DSC00475-Pano.dng"},
                {"id": 11, "path": "/lib/2025/2025-10-05/DSC00475.ARW"},
                {"id": 12, "path": "/lib/2025/2025-10-05/DSC00476.ARW"},
            ],
        }
        ts = {10: 99999.0, 11: 100.0, 12: 104.0}
        self.assertEqual(scores.stack_time_span(stack, ts), (100.0, 104.0))

    def test_score_day_stacks_full_and_unscored(self):
        # 10 stacks: lowest 15% -> round(1.5) = 2 flagged; budget = 3 -> 3 suggested
        day_stacks = []
        ts_by_id = {}
        laion = {}
        aest = {}
        clip = {}
        for i in range(10):
            path = f"/mnt/passport/Pictures/2026/2026-10-01/DSC0{i:04d}.ARW"
            day_stacks.append({"kind": "single", "lead": i + 1, "frames": [{"id": i + 1, "path": path}]})
            ts_by_id[i + 1] = float(i * 10)
            laion[path] = float(i)  # stack 0 worst, stack 9 best
            aest[path] = float(i)
            clip[path] = _vec(i * 5)

        meta, per = scores.score_day_stacks(
            day_stacks,
            budget_stacks=3,
            ts_by_id=ts_by_id,
            laion_by_path=laion,
            aesthetic_by_path=aest,
            clip_by_path=clip,
            personal_model=None,
        )
        self.assertTrue(meta["scored"])
        self.assertEqual(meta["flagged"], 2)
        self.assertEqual([p["rank"] for p in per], list(range(10, 0, -1)))
        self.assertEqual([i for i, p in enumerate(per) if p["likely_reject"]], [0, 1])
        self.assertEqual([i for i, p in enumerate(per) if p["suggested"]], [7, 8, 9])

        # Unscored day: never flags anything, still computes scenes/closest
        meta_u, per_u = scores.score_day_stacks(
            day_stacks,
            budget_stacks=3,
            ts_by_id=ts_by_id,
            laion_by_path={},
            aesthetic_by_path=aest,
            clip_by_path=clip,
            personal_model=None,
        )
        self.assertFalse(meta_u["scored"])
        self.assertEqual(meta_u["flagged"], 0)
        self.assertTrue(all(p["rank"] is None and not p["likely_reject"] and not p["suggested"] for p in per_u))
        self.assertTrue(all(p["scene"] == 0 for p in per_u))

    def test_partial_scores_never_flag_unscored_stack(self):
        day_stacks = []
        ts_by_id = {}
        laion = {}
        aest = {}
        for i in range(8):
            path = f"/mnt/passport/Pictures/2026/2026-10-01/DSC0{i:04d}.ARW"
            day_stacks.append({"kind": "single", "lead": i + 1, "frames": [{"id": i + 1, "path": path}]})
            ts_by_id[i + 1] = float(i * 5)
            aest[path] = float(i)
            if i != 0:  # stack 0 is missing LAION score
                laion[path] = float(i)
        meta, per = scores.score_day_stacks(
            day_stacks,
            budget_stacks=2,
            ts_by_id=ts_by_id,
            laion_by_path=laion,
            aesthetic_by_path=aest,
            clip_by_path={},
            personal_model=None,
        )
        self.assertTrue(meta["scored"])
        self.assertEqual(meta["scored_stacks"], 7)
        self.assertIsNone(per[0]["rank"])
        self.assertFalse(per[0]["likely_reject"])
        self.assertTrue(per[1]["likely_reject"])

    def test_fit_personal_model_separates_synthetic_classes(self):
        rng = np.random.default_rng(7)
        x = rng.normal(size=(80, 16))
        y = (x[:, 0] > 0).astype(float)
        w = scores.fit_personal_model(x, y, ridge=10.0)
        self.assertEqual(len(w), 17)
        self.assertGreater(w[0], 0.0)
        preds = (x @ w[:-1] + w[-1]) > 0
        self.assertGreater(float((preds == y).mean()), 0.9)


class DayApiPrecullTests(unittest.TestCase):
    H = {"X-Culling-Bay": "1"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db_path = root / "trial.db"
        self.anno_path = root / "annotations.db"
        self.day = "2026/2026-10-15"

        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE images (
                path TEXT PRIMARY KEY, filename TEXT, mtime REAL, size INTEGER,
                status TEXT DEFAULT 'ok', capture_ts REAL, camera TEXT, lens TEXT,
                sharpness REAL, blown_pct REAL, crushed_pct REAL, mean_lum REAL,
                exposure_flag TEXT, caption TEXT, aesthetic INTEGER, phash TEXT,
                place TEXT, drive TEXT, seq INTEGER, ev REAL, af_u REAL, af_v REAL
            );
            CREATE TABLE embeddings (
                path TEXT NOT NULL, embed_version TEXT NOT NULL, model TEXT,
                dims INTEGER, vector BLOB, created_at TEXT,
                PRIMARY KEY (path, embed_version)
            );
            CREATE TABLE day_summaries (folder TEXT PRIMARY KEY, summary TEXT);
            """
        )
        scores.ensure_tables(con)
        for i in range(10):
            p = f"/mnt/passport/Pictures/{self.day}/DSC0{i:04d}.ARW"
            con.execute(
                "INSERT INTO images(path, filename, status, capture_ts, camera, sharpness, "
                "exposure_flag, mean_lum, blown_pct, aesthetic) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (p, f"DSC0{i:04d}.ARW", "ok", 1700000000.0 + i * 10.0, "ILCE-7M4", 100.0,
                 "ok", 120.0, 0.0, i),
            )
            con.execute(
                "INSERT INTO photo_scores(path, model_version, score, scored_at) VALUES (?,?,?,?)",
                (p, scores.LAION_MODEL_VERSION, 3.0 + i * 0.5, "2026-12-21T00:00:00+00:00"),
            )
            vec = _vec(i * 4, dim=512).tobytes()
            con.execute(
                "INSERT INTO embeddings(path, embed_version, model, dims, vector, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (p, scores.CLIP_EMBED_VERSION, "ViT-B-32__openai", 512, vec, "2026-12-21T00:00:00+00:00"),
            )
        con.commit()
        con.close()

        from flask import Flask

        app = Flask(__name__)

        def db_ro():
            c = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            return c

        def anno():
            c = sqlite3.connect(self.anno_path)
            c.row_factory = sqlite3.Row
            return c

        import photo_cull as pc

        bp = mobile.make_blueprint(
            db_ro=db_ro,
            anno=anno,
            pc=pc,
            cache_dir=root / "cache",
            static_dir=ROOT / "review" / "static",
            state_dir=root / "state",
            inbox=root / "inbox",
            check_mount=False,
            receipt_poll_s=None,
            people_feed_s=None,
        )
        app.register_blueprint(bp, url_prefix="/m")
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_day_api_exposes_precull_and_logs_decisions(self):
        resp = self.client.get(f"/m/api/day/{self.day}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["precull"]["scored"])
        self.assertEqual(body["precull"]["flagged"], 2)
        self.assertEqual(len(body["stacks"]), 10)
        flagged_stacks = [s for s in body["stacks"] if s["likely_reject"]]
        self.assertEqual(len(flagged_stacks), 2)
        self.assertEqual([s["id"] for s in flagged_stacks], [0, 1])

        # Decide from precull view: reject stack 0, pick stack 1 (a false positive keep)
        r = self.client.post(
            "/m/api/decide",
            headers=self.H,
            json={
                "action_id": "act-precull-1",
                "day": self.day,
                "label": "Likely rejects pass",
                "changes": [
                    {"id": body["stacks"][0]["lead"], "flag": "reject", "via": "precull"},
                    {"id": body["stacks"][1]["lead"], "flag": "pick", "via": "precull"},
                ],
            },
        )
        self.assertEqual(r.status_code, 200)

        con = sqlite3.connect(self.anno_path)
        rows = con.execute(
            "SELECT day, action_id, flag, via, likely_reject, suggested, rank, model_version "
            "FROM precull_log ORDER BY id"
        ).fetchall()
        con.close()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][:6], (self.day, "act-precull-1", "reject", "precull", 1, 0))
        self.assertEqual(rows[1][:6], (self.day, "act-precull-1", "pick", "precull", 1, 0))
        self.assertEqual(rows[0][7], scores.LAION_MODEL_VERSION)

        # Undo still works cleanly
        u = self.client.post("/m/api/undo", headers=self.H, json={"action_id": "act-precull-1"})
        self.assertEqual(u.status_code, 200)


if __name__ == "__main__":
    unittest.main()
