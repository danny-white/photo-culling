"""LAION aesthetic scoring, personal preference model, and day-level pre-cull helpers (DAN-450).

Pure scoring/scene/look-alike math lives alongside the CLI so review/mobile.py can import this
module without importing torch or transformers.

CLI usage (run with a Python that has torch + transformers for `score`, e.g. photo-intelligence/.venv):
  python review/scores.py score --db trial_out/trial.db --folder /mnt/passport/Pictures/2026/2026-10-18
  python review/scores.py score --db trial_out/trial.db --unculled-first
  python review/scores.py train-personal --db trial_out/trial.db --annotations trial_out/annotations.db
  python review/scores.py import-lab --db trial_out/trial.db --lab-db ~/danny-MS-7C37/photo-intelligence/runs/cull37/scores.sqlite3
  python review/scores.py eval-log --annotations trial_out/annotations.db
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
CACHE = Path(__file__).resolve().parent / "cache"
DEFAULT_DB = ROOT / "trial_out" / "trial.db"
DEFAULT_ANNO = ROOT / "trial_out" / "annotations.db"
# clip/ and heads/, not in git. In the container this is the read-only models mount.
DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[1] / "models" / "laion"

LAION_MODEL_VERSION = "laion:clip-l14-ava1:v1"
CLIP_EMBED_VERSION = "clip:ViT-B-32__openai:v1"
PERSONAL_MODEL_NAME = "personal_clip_b32"
PERSONAL_MODEL_VERSION = "v1"
GPU_PROFILE = "photo-laion.v1"

REJECT_SHARE = 0.15       # flag the day's lowest 15% of scored stacks
MIN_SCORED_SHARE = 0.50   # require at least half of a day's stacks scored before flagging
SCENE_QUICK_S = 30.0      # consecutive stacks within 30 s share a scene regardless of similarity
SCENE_GAP_S = 180.0       # or within 3 min if CLIP B/32 cosine >= SCENE_SIM
SCENE_SIM = 0.75
LIKE_GAP_S = 600.0        # closest look-alike within 10 min and CLIP B/32 cosine >= LIKE_SIM
LIKE_SIM = 0.85
RIDGE = 2000.0            # strong L2 penalty for 512-dim CLIP B/32 logistic regression
PREVIEW_EDGE = 1616       # Culling Bay view preview edge (review/previews.py)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS photo_scores (
    path          TEXT NOT NULL,
    model_version TEXT NOT NULL,
    score         REAL NOT NULL,
    scored_at     TEXT NOT NULL,
    PRIMARY KEY (path, model_version)
);
CREATE INDEX IF NOT EXISTS idx_photo_scores_version ON photo_scores(model_version);
CREATE TABLE IF NOT EXISTS scoring_models (
    name       TEXT PRIMARY KEY,
    version    TEXT NOT NULL,
    payload    TEXT NOT NULL,
    trained_at TEXT NOT NULL
);
"""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_tables(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA_SQL)


def preview_path(cache_dir: Path, path: str, edge: int = PREVIEW_EDGE) -> Path:
    return cache_dir / f"m-{hashlib.md5(f'm:{path}:{edge}'.encode()).hexdigest()}.jpg"


# ---------------------------------------------------------------------------
# Pure day-level math: scenes, look-alikes, personal model, combined score
# ---------------------------------------------------------------------------

def within_day_z(values: np.ndarray) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    if len(arr) == 0:
        return arr
    std = float(arr.std())
    if std <= 0.0 or not math.isfinite(std):
        return np.zeros_like(arr)
    return (arr - float(arr.mean())) / std


def fit_personal_model(x: np.ndarray, y: np.ndarray, *, ridge: float = RIDGE, steps: int = 15) -> np.ndarray:
    """Ridge logistic regression by Newton's method; last element is the intercept."""
    x_aug = np.c_[np.asarray(x, dtype=np.float64), np.ones(len(x), dtype=np.float64)]
    y_arr = np.asarray(y, dtype=np.float64)
    w = np.zeros(x_aug.shape[1], dtype=np.float64)
    penalty = np.eye(len(w), dtype=np.float64) * ridge
    penalty[-1, -1] = 1e-3
    for _ in range(steps):
        z = np.clip(x_aug @ w, -30.0, 30.0)
        p = 1.0 / (1.0 + np.exp(-z))
        hessian = (x_aug * (p * (1.0 - p))[:, None]).T @ x_aug + penalty
        grad = x_aug.T @ (p - y_arr) + penalty @ w
        w -= np.linalg.solve(hessian, grad)
    return w


def stack_source_frames(stack: dict) -> list[dict]:
    """Frames carrying real camera timestamps (source RAWs for a merged pano/HDR stack)."""
    frames = stack.get("frames") or []
    if stack.get("merged") and len(frames) > 1:
        return frames[1:]
    return frames


def stack_time_span(stack: dict, ts_by_id: dict[int, float | None]) -> tuple[float | None, float | None]:
    """(t0, t1) capture timestamp span for a stack, timing merged panos/HDRs by their sources."""
    times = [
        float(ts_by_id[f["id"]])
        for f in stack_source_frames(stack)
        if f.get("id") in ts_by_id and ts_by_id[f["id"]] is not None
    ]
    if not times:
        times = [
            float(ts_by_id[f["id"]])
            for f in (stack.get("frames") or [])
            if f.get("id") in ts_by_id and ts_by_id[f["id"]] is not None
        ]
    if not times:
        return None, None
    return min(times), max(times)


def scenes_of(intervals: list[tuple[float | None, float | None]], sim: np.ndarray) -> list[int]:
    """Assign 0-indexed scene numbers to stacks in shot order."""
    n = len(intervals)
    if n == 0:
        return []
    out = [0]
    for i in range(1, n):
        t0 = intervals[i][0]
        prev_t1 = intervals[i - 1][1]
        if t0 is None or prev_t1 is None:
            same = False
        else:
            gap = t0 - prev_t1
            same = gap <= SCENE_QUICK_S or (gap <= SCENE_GAP_S and float(sim[i, i - 1]) >= SCENE_SIM)
        out.append(out[-1] if same else out[-1] + 1)
    return out


def closest_of(times: list[float | None], sim: np.ndarray, i: int) -> int | None:
    """Index of the most similar stack shot within LIKE_GAP_S with cosine >= LIKE_SIM, or None."""
    ti = times[i]
    if ti is None:
        return None
    best_j = None
    best_s = -1.0
    for j, tj in enumerate(times):
        if j == i or tj is None:
            continue
        if abs(tj - ti) <= LIKE_GAP_S:
            s = float(sim[i, j])
            if s >= LIKE_SIM and s > best_s:
                best_s = s
                best_j = j
    return best_j


def _unit_vec(vec: np.ndarray | None) -> np.ndarray | None:
    if vec is None:
        return None
    v = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(v))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return v / norm


def _stack_lead_path(stack: dict) -> str | None:
    lead_id = stack.get("lead")
    for f in stack.get("frames") or []:
        if f.get("id") == lead_id and f.get("path"):
            return f["path"]
    frames = stack.get("frames") or []
    return frames[0].get("path") if frames else None


def _stack_clip(stack: dict, clip_by_path: dict[str, np.ndarray]) -> np.ndarray | None:
    lead_path = _stack_lead_path(stack)
    if lead_path and lead_path in clip_by_path:
        v = _unit_vec(clip_by_path[lead_path])
        if v is not None:
            return v
    for f in stack_source_frames(stack):
        p = f.get("path")
        if p and p in clip_by_path:
            v = _unit_vec(clip_by_path[p])
            if v is not None:
                return v
    return None


def _stack_aesthetic(stack: dict, aesthetic_by_path: dict[str, float | None]) -> float:
    lead_path = _stack_lead_path(stack)
    if lead_path and aesthetic_by_path.get(lead_path) is not None:
        return float(aesthetic_by_path[lead_path])
    vals = [
        float(aesthetic_by_path[f["path"]])
        for f in stack_source_frames(stack)
        if f.get("path") and aesthetic_by_path.get(f["path"]) is not None
    ]
    return max(vals) if vals else 0.0


def _stack_laion(stack: dict, laion_by_path: dict[str, float]) -> float | None:
    vals = [
        float(laion_by_path[f["path"]])
        for f in (stack.get("frames") or [])
        if f.get("path") and f["path"] in laion_by_path and math.isfinite(laion_by_path[f["path"]])
    ]
    return max(vals) if vals else None


def score_day_stacks(
    day_stacks: list[dict],
    *,
    budget_stacks: int,
    ts_by_id: dict[int, float | None],
    laion_by_path: dict[str, float],
    aesthetic_by_path: dict[str, float | None],
    clip_by_path: dict[str, np.ndarray],
    personal_model: dict | None = None,
) -> tuple[dict, list[dict]]:
    """Compute scene ids, closest look-alikes, ranks, suggested and likely_reject flags.

    Expects each frame in `day_stacks` to still carry its `path` key.
    Never raises on missing scores, missing embeddings or missing personal model.
    """
    n = len(day_stacks)
    if n == 0:
        return (
            {
                "scored": False,
                "scored_stacks": 0,
                "total_stacks": 0,
                "flagged": 0,
                "cutoff": REJECT_SHARE,
                "model_version": LAION_MODEL_VERSION,
                "personal_model": personal_model.get("version") if personal_model else None,
            },
            [],
        )

    intervals = [stack_time_span(s, ts_by_id) for s in day_stacks]
    t0s = [iv[0] for iv in intervals]

    vecs = [_stack_clip(s, clip_by_path) for s in day_stacks]
    dim = next((len(v) for v in vecs if v is not None), 0)
    if dim > 0:
        mat = np.zeros((n, dim), dtype=np.float32)
        for i, v in enumerate(vecs):
            if v is not None and len(v) == dim:
                mat[i] = v
        sim = mat @ mat.T
    else:
        sim = np.zeros((n, n), dtype=np.float32)

    scenes = scenes_of(intervals, sim)
    closests = [closest_of(t0s, sim, i) for i in range(n)]

    laion_vals = [_stack_laion(s, laion_by_path) for s in day_stacks]
    scored_idx = [i for i, v in enumerate(laion_vals) if v is not None]
    scored_ok = len(scored_idx) >= 2 and (len(scored_idx) / n) >= MIN_SCORED_SHARE

    per_stack = [
        {
            "scene": int(scenes[i]),
            "closest": closests[i],
            "rank": None,
            "score": None,
            "suggested": False,
            "likely_reject": False,
        }
        for i in range(n)
    ]

    flagged_count = 0
    used_personal_version = None
    if scored_ok:
        m = len(scored_idx)
        z_laion = within_day_z(np.array([laion_vals[i] for i in scored_idx], dtype=np.float64))
        z_aest = within_day_z(
            np.array([_stack_aesthetic(day_stacks[i], aesthetic_by_path) for i in scored_idx], dtype=np.float64)
        )
        z_pers = np.zeros(m, dtype=np.float64)

        if personal_model and isinstance(personal_model.get("weights"), list):
            w = np.asarray(personal_model["weights"], dtype=np.float64)
            scale = float(personal_model.get("scale") or 1.0)
            if scale <= 0.0 or not math.isfinite(scale):
                scale = 1.0
            vec_positions = [
                pos for pos, i in enumerate(scored_idx)
                if vecs[i] is not None and len(vecs[i]) == len(w) - 1
            ]
            if len(vec_positions) >= 2:
                x = np.array([vecs[scored_idx[pos]] for pos in vec_positions], dtype=np.float64)
                x = (x - x.mean(axis=0)) / scale
                raw_p = x @ w[:-1] + w[-1]
                z_sub = within_day_z(raw_p)
                for pos, val in zip(vec_positions, z_sub):
                    z_pers[pos] = val
                used_personal_version = personal_model.get("version")

        total = z_laion + z_aest + z_pers
        order = np.argsort(-total, kind="stable")
        rank_by_pos = {int(pos): r for r, pos in enumerate(order, 1)}
        flagged_count = int(round(m * REJECT_SHARE))
        for pos, i in enumerate(scored_idx):
            r = rank_by_pos[pos]
            per_stack[i]["rank"] = r
            per_stack[i]["score"] = round(float(total[pos]), 4)
            per_stack[i]["suggested"] = bool(r <= budget_stacks)
            per_stack[i]["likely_reject"] = bool(flagged_count > 0 and r > m - flagged_count)

    meta = {
        "scored": scored_ok,
        "scored_stacks": len(scored_idx),
        "total_stacks": n,
        "flagged": flagged_count,
        "cutoff": REJECT_SHARE,
        "model_version": LAION_MODEL_VERSION,
        "personal_model": used_personal_version,
    }
    return meta, per_stack


def load_personal_model(con: sqlite3.Connection) -> dict | None:
    try:
        row = con.execute(
            "SELECT version, payload, trained_at FROM scoring_models WHERE name=?",
            (PERSONAL_MODEL_NAME,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    try:
        data = json.loads(row[1])
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("weights"), list):
        return None
    data.setdefault("version", row[0])
    data.setdefault("trained_at", row[2])
    return data


def load_day_scoring_inputs(
    con: sqlite3.Connection,
    paths: list[str],
) -> tuple[dict[str, float], dict[str, float | None], dict[str, np.ndarray], dict | None]:
    """Read LAION scores, VLM aesthetic ratings, CLIP B/32 vectors, and personal model from trial.db."""
    if not paths:
        return {}, {}, {}, load_personal_model(con)
    q = ",".join("?" * len(paths))
    laion_by_path: dict[str, float] = {}
    try:
        for path, score in con.execute(
            f"SELECT path, score FROM photo_scores WHERE model_version=? AND path IN ({q})",
            [LAION_MODEL_VERSION, *paths],
        ):
            if score is not None and math.isfinite(score):
                laion_by_path[path] = float(score)
    except sqlite3.OperationalError:
        pass

    aesthetic_by_path: dict[str, float | None] = {}
    for path, aest in con.execute(f"SELECT path, aesthetic FROM images WHERE path IN ({q})", paths):
        aesthetic_by_path[path] = float(aest) if aest is not None else None

    clip_by_path: dict[str, np.ndarray] = {}
    try:
        for path, blob in con.execute(
            f"SELECT path, vector FROM embeddings WHERE embed_version=? AND path IN ({q})",
            [CLIP_EMBED_VERSION, *paths],
        ):
            if blob:
                clip_by_path[path] = np.frombuffer(blob, dtype=np.float32)
    except sqlite3.OperationalError:
        pass

    personal = load_personal_model(con)
    return laion_by_path, aesthetic_by_path, clip_by_path, personal


# ---------------------------------------------------------------------------
# Train personal model from Danny's fully culled days
# ---------------------------------------------------------------------------

def train_personal_model(db_path: Path, anno_path: Path) -> dict:
    sys.path.insert(0, str(ROOT))
    from review import stacks as S

    with contextlib.closing(sqlite3.connect(f"file:{anno_path}?mode=ro", uri=True)) as a:
        days: dict[str, dict[str, int]] = defaultdict(dict)
        for path, day, pick in a.execute("SELECT path, day, pick FROM lr_state"):
            days[day][path] = int(pick)

    chosen: dict[str, dict[str, int]] = {}
    for day, frames in sorted(days.items()):
        counts = Counter(frames.values())
        if counts[1] >= 3 and counts[-1] >= 10 and (counts[1] + counts[-1]) / len(frames) >= 0.85:
            chosen[day] = frames

    if not chosen:
        raise RuntimeError("No fully culled days found in annotations.db lr_state")

    t = sqlite3.connect(db_path, timeout=60)
    t.row_factory = sqlite3.Row
    try:
        ensure_tables(t)
        day_vecs: list[np.ndarray] = []
        day_keeps: list[float] = []
        day_slices: list[tuple[int, int]] = []
        used_days = 0

        for day, picks in sorted(chosen.items()):
            paths = sorted(picks)
            q = ",".join("?" * len(paths))
            rows = []
            for r in t.execute(
                f"SELECT rowid, path, filename, capture_ts, camera, sharpness, exposure_flag, "
                f"mean_lum, blown_pct, crushed_pct, phash, place, drive, seq, ev, af_u, af_v "
                f"FROM images WHERE status='ok' AND path IN ({q})",
                paths,
            ):
                d = dict(r)
                if S.is_derived(d["filename"]) or d["capture_ts"] is None:
                    continue
                rows.append(d)
            if not rows:
                continue
            path_by_id = {r["rowid"]: r["path"] for r in rows}
            emb_rows = dict(
                t.execute(
                    f"SELECT path, vector FROM embeddings WHERE embed_version=? AND path IN ({q})",
                    [CLIP_EMBED_VERSION, *paths],
                )
            )
            day_stacks = S.build_stacks(rows)
            start = len(day_vecs)
            for s in day_stacks:
                lead_path = path_by_id.get(s["lead"])
                blob = emb_rows.get(lead_path) if lead_path else None
                if not blob:
                    continue
                v = _unit_vec(np.frombuffer(blob, dtype=np.float32))
                if v is None:
                    continue
                kept = any(
                    picks.get(path_by_id.get(fid), 0) == 1
                    for f in s["frames"]
                    for fid in (f["id"], *f["partner_ids"])
                )
                day_vecs.append(v)
                day_keeps.append(1.0 if kept else 0.0)
            if len(day_vecs) > start:
                day_slices.append((start, len(day_vecs)))
                used_days += 1

        if len(day_vecs) < 20:
            raise RuntimeError(f"Too few training stacks ({len(day_vecs)}) to fit personal model")

        x = np.array(day_vecs, dtype=np.float64)
        for a_i, b_i in day_slices:
            x[a_i:b_i] -= x[a_i:b_i].mean(axis=0)
        scale = float(x.std()) or 1.0
        x /= scale
        y = np.array(day_keeps, dtype=np.float64)
        w = fit_personal_model(x, y, ridge=RIDGE)

        trained_at = now_utc()
        payload = {
            "version": PERSONAL_MODEL_VERSION,
            "embed_version": CLIP_EMBED_VERSION,
            "ridge": RIDGE,
            "scale": scale,
            "days": used_days,
            "stacks": int(len(y)),
            "keeps": int(y.sum()),
            "weights": [float(v) for v in w],
            "trained_at": trained_at,
        }
        with t:
            t.execute(
                "INSERT OR REPLACE INTO scoring_models(name, version, payload, trained_at) VALUES (?,?,?,?)",
                (PERSONAL_MODEL_NAME, PERSONAL_MODEL_VERSION, json.dumps(payload), trained_at),
            )
        return payload
    finally:
        t.close()


# ---------------------------------------------------------------------------
# LAION GPU inference worker (isolated child process) and scheduler driver
# ---------------------------------------------------------------------------

def _load_laion_model(model_dir: Path, device: str):
    import torch
    from torch import nn
    from transformers import CLIPImageProcessor, CLIPVisionModelWithProjection

    clip_dir = model_dir / "clip"
    head_path = model_dir / "heads" / "sac+logos+ava1-l14-linearMSE.pth"
    if not clip_dir.is_dir() or not head_path.is_file():
        raise FileNotFoundError(
            f"LAION weights not found under {model_dir} (expected clip/ and heads/sac+logos+ava1-l14-linearMSE.pth)"
        )

    class LaionAesthetic(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder, info = CLIPVisionModelWithProjection.from_pretrained(
                clip_dir, local_files_only=True, output_loading_info=True
            )
            if info.get("missing_keys") or info.get("mismatched_keys"):
                raise RuntimeError(f"Incomplete CLIP encoder: {info.get('missing_keys')}")
            self.processor = CLIPImageProcessor.from_pretrained(clip_dir, local_files_only=True)
            state = torch.load(head_path, map_location="cpu", weights_only=True)
            dims = [768, 1024, 128, 64, 16, 1]
            indices = [0, 2, 4, 6, 7]
            self.head = nn.ModuleList()
            for i, idx in enumerate(indices):
                layer = nn.Linear(dims[i], dims[i + 1])
                layer.load_state_dict({k: state[f"layers.{idx}.{k}"] for k in ("weight", "bias")})
                self.head.append(layer)

        def forward(self, x):
            out = self.encoder(pixel_values=x)
            vec = nn.functional.normalize(out.image_embeds.float(), dim=-1)
            s = vec
            for layer in self.head:
                s = layer(s)
            return s.flatten()

    return LaionAesthetic().to(device).eval()


def run_worker(db_path: Path, cache_dir: Path, model_dir: Path, listing_path: Path,
               *, device: str, batch_size: int) -> None:
    import torch
    from PIL import Image, ImageOps

    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cuda":
        total_mem = torch.cuda.get_device_properties(0).total_memory
        frac = min(0.9, (3072 * (2 ** 20)) / total_mem)
        torch.cuda.set_per_process_memory_fraction(frac)

    model = _load_laion_model(model_dir, device)
    paths = json.loads(listing_path.read_text(encoding="utf-8"))

    con = sqlite3.connect(db_path, timeout=60)
    try:
        ensure_tables(con)
        with torch.inference_mode():
            for start in range(0, len(paths), batch_size):
                chunk = paths[start:start + batch_size]
                imgs = []
                valid_paths = []
                for p in chunk:
                    src_file = preview_path(cache_dir, p)
                    if not src_file.is_file():
                        continue
                    try:
                        with Image.open(src_file) as src:
                            imgs.append(ImageOps.exif_transpose(src).convert("RGB"))
                        valid_paths.append(p)
                    except OSError:
                        continue
                if not imgs:
                    continue
                pix = model.processor(images=imgs, return_tensors="pt").pixel_values.to(device)
                preds = model(pix).detach().cpu().tolist()
                ts = now_utc()
                rows = []
                for p, sc in zip(valid_paths, preds):
                    val = float(sc)
                    if not math.isfinite(val):
                        raise ValueError(f"Non-finite LAION score for {p}")
                    rows.append((p, LAION_MODEL_VERSION, val, ts))
                with con:
                    con.executemany(
                        "INSERT OR REPLACE INTO photo_scores(path, model_version, score, scored_at) "
                        "VALUES (?,?,?,?)",
                        rows,
                    )
    finally:
        con.close()


def _select_todo(
    db_path: Path,
    cache_dir: Path,
    *,
    folder: str | None = None,
    anno_path: Path | None = None,
    unculled_first: bool = False,
    unculled_only: bool = False,
    limit: int = 0,
) -> tuple[list[str], int]:
    con = sqlite3.connect(db_path, timeout=60)
    try:
        ensure_tables(con)
        if folder:
            prefix = folder.rstrip("/") + "/"
            all_paths = [
                r[0]
                for r in con.execute(
                    "SELECT path FROM images WHERE status='ok' AND path >= ? AND path < ? ORDER BY path DESC",
                    (prefix, prefix[:-1] + "0"),
                )
            ]
        else:
            all_paths = [
                r[0]
                for r in con.execute("SELECT path FROM images WHERE status='ok' ORDER BY path DESC")
            ]
        done = {
            r[0]
            for r in con.execute(
                "SELECT path FROM photo_scores WHERE model_version=?",
                (LAION_MODEL_VERSION,),
            )
        }
    finally:
        con.close()

    todo = [p for p in all_paths if p not in done and preview_path(cache_dir, p).is_file()]

    if (unculled_first or unculled_only) and anno_path and anno_path.is_file():
        culled_days: set[str] = set()
        with contextlib.closing(sqlite3.connect(f"file:{anno_path}?mode=ro", uri=True)) as a:
            try:
                for (d,) in a.execute("SELECT DISTINCT day FROM lr_state WHERE pick != 0 OR rating > 0"):
                    culled_days.add(d)
            except sqlite3.OperationalError:
                pass
            try:
                for (d,) in a.execute("SELECT DISTINCT day FROM cull_decisions WHERE flag != 'none'"):
                    culled_days.add(d)
            except sqlite3.OperationalError:
                pass

        def _day_of(p: str) -> str:
            parts = p.split("/")
            return "/".join(parts[-3:-1]) if len(parts) >= 3 else ""

        unculled = [p for p in todo if _day_of(p) not in culled_days]
        culled = [p for p in todo if _day_of(p) in culled_days]
        todo = unculled if unculled_only else (unculled + culled)

    total_candidates = len(all_paths)
    if limit > 0:
        todo = todo[:limit]
    return todo, total_candidates


def score_photos(
    db_path: Path,
    cache_dir: Path,
    model_dir: Path,
    *,
    folder: str | None = None,
    anno_path: Path | None = None,
    unculled_first: bool = False,
    unculled_only: bool = False,
    limit: int = 0,
    batch_size: int = 16,
    lease_batch: int = 300,
    device: str = "auto",
) -> int:
    sys.path.insert(0, str(ROOT))
    import gpu_queue

    todo, total_candidates = _select_todo(
        db_path,
        cache_dir,
        folder=folder,
        anno_path=anno_path,
        unculled_first=unculled_first,
        unculled_only=unculled_only,
        limit=limit,
    )
    if not todo:
        print(f"Nothing to score ({total_candidates} ok photos already scored or missing previews).", flush=True)
        return 0

    total = len(todo)
    scored = 0
    yields = 0
    t0 = time.monotonic()
    print(f"Scoring {total} photos with {LAION_MODEL_VERSION} (batch={batch_size}, lease={lease_batch})", flush=True)

    with gpu_queue.Workflow("photo-ingest", priority="background", total=total) as wf:
        idx = 0
        while idx < total:
            wf.wait_if_paused()
            chunk = todo[idx:idx + lease_batch]
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", prefix="laion-batch-", delete=False, encoding="utf-8"
            ) as tmp:
                json.dump(chunk, tmp)
                listing_path = Path(tmp.name)

            yielded = False
            try:
                with gpu_queue.lease(
                    "photo-ingest",
                    GPU_PROFILE,
                    priority="background",
                    parent=wf.id,
                    timeout=gpu_queue.INGEST_ACQUIRE_TIMEOUT,
                    total=len(chunk),
                ) as lease:
                    lease.check_active()
                    t_start = time.monotonic()
                    cmd = [
                        sys.executable,
                        str(Path(__file__).resolve()),
                        "worker",
                        "--db", str(db_path),
                        "--cache", str(cache_dir),
                        "--model-dir", str(model_dir),
                        "--listing", str(listing_path),
                        "--device", device,
                        "--batch-size", str(batch_size),
                    ]
                    env = dict(os.environ)
                    if device != "cpu":
                        env.setdefault("CUDA_VISIBLE_DEVICES", "0")
                    proc = subprocess.Popen(cmd, env=env)
                    try:
                        while proc.poll() is None:
                            lease.check_active()
                            if lease.should_yield:
                                yielded = True
                                break
                            if time.monotonic() - t_start > 165:
                                raise TimeoutError("LAION worker exceeded lease deadline")
                            time.sleep(0.25)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait()

                    if not yielded and proc.returncode != 0:
                        raise RuntimeError(f"LAION worker exited with code {proc.returncode}")
                    run_ms = int((time.monotonic() - t_start) * 1000)
                    lease.finish("ok", "child_exit", len(chunk), run_ms=run_ms)
            finally:
                with contextlib.suppress(OSError):
                    listing_path.unlink(missing_ok=True)

            if yielded:
                # Re-query remaining in this chunk so partial progress is kept.
                with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as con:
                    q = ",".join("?" * len(chunk))
                    done_in_chunk = {
                        r[0]
                        for r in con.execute(
                            f"SELECT path FROM photo_scores WHERE model_version=? AND path IN ({q})",
                            [LAION_MODEL_VERSION, *chunk],
                        )
                    }
                scored += len(done_in_chunk)
                remaining_chunk = [p for p in chunk if p not in done_in_chunk]
                todo = todo[:idx] + remaining_chunk + todo[idx + len(chunk):]
                total = len(todo)
                wf.advance(scored)
                yields += 1
                print(f"[{scored}/{total}] yielded GPU ({yields}), pausing 15s", flush=True)
                if yields > 40:
                    raise RuntimeError("Yielded GPU 40 times; resume later")
                time.sleep(15)
                continue

            idx += len(chunk)
            scored += len(chunk)
            wf.advance(scored)
            elapsed = max(time.monotonic() - t0, 1e-6)
            rate = scored / elapsed
            left_min = (total - scored) / rate / 60.0 if rate > 0 else 0.0
            print(f"[{scored}/{total}]  {rate:.1f}/s  ~{left_min:.1f} min left", flush=True)

    print(f"Scored {scored} photos in {(time.monotonic() - t0) / 60.0:.1f} min", flush=True)
    return scored


def import_lab_scores(db_path: Path, lab_db: Path) -> int:
    """Seed photo_scores from the DAN-450 lab sqlite db (same CLIP L/14 + AVA head)."""
    with contextlib.closing(sqlite3.connect(f"file:{lab_db}?mode=ro", uri=True)) as src:
        lab_rows = [
            (p, float(s))
            for p, s in src.execute("SELECT path, score FROM scores WHERE model='laion'")
            if s is not None and math.isfinite(s)
        ]
    con = sqlite3.connect(db_path, timeout=60)
    try:
        ensure_tables(con)
        known = {r[0] for r in con.execute("SELECT path FROM images WHERE status='ok'")}
        ts = now_utc()
        to_insert = [(p, LAION_MODEL_VERSION, s, ts) for p, s in lab_rows if p in known]
        with con:
            con.executemany(
                "INSERT OR IGNORE INTO photo_scores(path, model_version, score, scored_at) VALUES (?,?,?,?)",
                to_insert,
            )
        return len(to_insert)
    finally:
        con.close()


def eval_log(anno_path: Path) -> None:
    """Summarize logged precull decisions from annotations.db."""
    with contextlib.closing(sqlite3.connect(f"file:{anno_path}?mode=ro", uri=True)) as con:
        try:
            rows = con.execute(
                "SELECT day, path, flag, likely_reject, suggested, via, logged_at "
                "FROM precull_log ORDER BY id"
            ).fetchall()
        except sqlite3.OperationalError:
            print("No precull_log table yet.")
            return
    if not rows:
        print("No precull decisions logged yet.")
        return
    # Latest decision per (day, path)
    latest: dict[tuple[str, str], tuple] = {}
    for r in rows:
        latest[(r[0], r[1])] = r
    flagged = [r for r in latest.values() if r[3] == 1]
    flagged_kept = [r for r in flagged if r[2] == "pick"]
    flagged_rej = [r for r in flagged if r[2] == "reject"]
    print(f"Logged decisions: {len(latest)} unique photos across {len({r[0] for r in latest.values()})} days")
    if flagged:
        keep_share = len(flagged_kept) / len(flagged)
        print(f"Flagged as likely_reject: {len(flagged)} decided "
              f"({len(flagged_kept)} picked = {keep_share:.1%}, {len(flagged_rej)} rejected)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_score = sub.add_parser("score", help="Score photos with LAION aesthetic model")
    p_score.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_score.add_argument("--annotations", type=Path, default=DEFAULT_ANNO)
    p_score.add_argument("--cache", type=Path, default=CACHE)
    p_score.add_argument("--model-dir", type=Path, default=Path(os.environ.get("PHOTO_LAION_MODEL_DIR", DEFAULT_MODEL_DIR)))
    p_score.add_argument("--folder", help="Only photos under this shoot folder")
    p_score.add_argument("--unculled-first", action="store_true", help="Score unculled days before culled days")
    p_score.add_argument("--unculled-only", action="store_true", help="Only score days with no flags/stars")
    p_score.add_argument("--limit", type=int, default=0)
    p_score.add_argument("--batch-size", type=int, default=16)
    p_score.add_argument("--lease-batch", type=int, default=300)
    p_score.add_argument("--device", default="auto", choices=("auto", "cuda", "cpu"))

    p_worker = sub.add_parser("worker", help="Internal isolated GPU worker")
    p_worker.add_argument("--db", type=Path, required=True)
    p_worker.add_argument("--cache", type=Path, required=True)
    p_worker.add_argument("--model-dir", type=Path, required=True)
    p_worker.add_argument("--listing", type=Path, required=True)
    p_worker.add_argument("--device", default="auto")
    p_worker.add_argument("--batch-size", type=int, default=16)

    p_train = sub.add_parser("train-personal", help="Train and save personal CLIP B/32 ridge logistic model")
    p_train.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_train.add_argument("--annotations", type=Path, default=DEFAULT_ANNO)

    p_imp = sub.add_parser("import-lab", help="Import existing LAION scores from photo-intelligence lab db")
    p_imp.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_imp.add_argument("--lab-db", type=Path, required=True)

    p_eval = sub.add_parser("eval-log", help="Summarize logged precull decisions")
    p_eval.add_argument("--annotations", type=Path, default=DEFAULT_ANNO)

    args = ap.parse_args(argv)
    if args.cmd == "score":
        score_photos(
            args.db,
            args.cache,
            args.model_dir,
            folder=args.folder,
            anno_path=args.annotations,
            unculled_first=args.unculled_first,
            unculled_only=args.unculled_only,
            limit=args.limit,
            batch_size=args.batch_size,
            lease_batch=args.lease_batch,
            device=args.device,
        )
        return 0
    if args.cmd == "worker":
        run_worker(args.db, args.cache, args.model_dir, args.listing, device=args.device, batch_size=args.batch_size)
        return 0
    if args.cmd == "train-personal":
        info = train_personal_model(args.db, args.annotations)
        print(
            f"Trained {PERSONAL_MODEL_NAME} ({info['version']}): "
            f"{info['days']} days, {info['stacks']} stacks ({info['keeps']} keeps), scale={info['scale']:.4f}"
        )
        return 0
    if args.cmd == "import-lab":
        n = import_lab_scores(args.db, args.lab_db)
        print(f"Imported {n} LAION scores from {args.lab_db}")
        return 0
    if args.cmd == "eval-log":
        eval_log(args.annotations)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
