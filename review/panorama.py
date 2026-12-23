"""Panorama metadata and durable requests shared by the review UI and ingest worker."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image

from review import previews

log = logging.getLogger(__name__)


def safe_crop(valid):
    """Largest inscribed rectangle on a conservative grid, as normalized x, y, width, height."""
    h, w = valid.shape
    step = max(1, (max(w, h) + 799) // 800)
    rows, cols = np.arange(0, h, step), np.arange(0, w, step)
    grid = np.logical_and.reduceat(np.logical_and.reduceat(valid, rows, axis=0), cols, axis=1)
    heights = [0] * len(cols)
    best = area = 0
    for y, row in enumerate(grid.tolist(), 1):
        stack = []
        for x, ok in enumerate(row + [False]):
            height = 0
            if x < len(cols):
                height = heights[x] = heights[x] + 1 if ok else 0
            start = x
            while stack and stack[-1][1] > height:
                start, n = stack.pop()
                if (x - start) * n > area:
                    area = (x - start) * n
                    best = (start, y - n, x, y)
            if height and (not stack or height > stack[-1][1]):
                stack.append((start, height))
    if not best:
        return None
    l, t, r, b = [v * step for v in best]
    return [l / w, t / h, (min(w, r) - l) / w, (min(h, b) - t) / h]


@lru_cache(maxsize=64)
def legacy_crop(path, mtime):
    """Only infer padding touching the outer edge for older renders without an alpha mask."""
    from scipy.ndimage import binary_propagation, binary_dilation
    with Image.open(path) as im:
        dark = np.asarray(im.convert("L")) < 12
    empty = binary_propagation(np.zeros_like(dark), mask=dark, border_value=1)
    if not empty.any():
        return None
    crop = safe_crop(~binary_dilation(empty, iterations=2))
    return crop if crop and crop[2] * crop[3] >= .5 else None


def metadata(record, frames, cache_dir):
    """Publish only display fields. Convert stitch-order indices to stable source IDs."""
    stats = json.loads(record.get("stats_json") or "{}")
    ids = json.loads(record["source_ids"])
    if sorted(ids) != sorted(f["id"] for f in frames):
        return None
    used = stats.get("included_ids", ids)
    weak = [used[k] for k in stats.get("weak_frames", []) if 0 <= k < len(used)]
    path = record["final_path"] or record["staged_path"]
    crop = stats.get("crop")
    if not crop and stats.get("pipeline") in ("hugin", "opencv-fallback"):
        preview = previews.preview_path(cache_dir, path, previews.SIZES["view"])
        try:
            crop = legacy_crop(preview, preview.stat().st_mtime_ns)
        except OSError:
            pass
    return dict(revision=record["created_at"], width=stats.get("width"), height=stats.get("height"),
                crop=crop, seams=stats.get("seams", []), weak=weak, included=used,
                used=stats.get("frames_used"), projection=stats.get("proj"),
                fallback=stats.get("pipeline") == "opencv-fallback", full=stats.get("full", False),
                retry=bool(record["staged_path"] and not record["final_path"]
                           and all(f["file"].lower().endswith(".arw") for f in frames)))


def lookup(db, rowid):
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    return cur.execute("""
        SELECT m.* FROM merges m JOIN images i ON i.path=m.staged_path
        WHERE i.rowid=? AND m.status='ok' AND m.kind='pano' AND m.final_path IS NULL
        ORDER BY m.created_at DESC, m.id DESC LIMIT 1
    """, (rowid,)).fetchone()


def validate(record, body, inbox):
    if not record or record["created_at"] != body.get("revision"):
        raise ValueError("Panorama changed or moved. Reopen the day.")
    selected = body.get("included")
    ids = json.loads(record["source_ids"])
    if (type(body.get("full")) is not bool or not isinstance(selected, list)
            or len(selected) > len(ids) or any(type(i) is not int for i in selected) or len(selected) < 3
            or len(set(selected)) != len(selected) or not set(selected) <= set(ids)):
        raise ValueError("Choose at least three original RAWs from this panorama.")
    path = Path(record["staged_path"])
    if (not path.is_file() or not path.resolve().is_relative_to((inbox / "merges").resolve())
            or path.name != record["output_file"]):
        raise ValueError("The staged panorama is no longer available.")
    return [i for i in ids if i in selected]


def read_job(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {"state": "idle"}


def write_job(path, job, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(job, state=state, updated=time.time())))
    os.replace(tmp, path)


@contextmanager
def locked(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "queue.lock").open("a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def enqueue(directory, rowid, revision, included, full):
    path = directory / f"{rowid}.json"
    with locked(directory):
        if read_job(path)["state"] in ("queued", "running"):
            raise ValueError("A render is already in progress.")
        write_job(path, dict(id=rowid, revision=revision, included=included, full=full), "queued")


def render(db, inbox, job, stitch, cache_dir):
    from merge_pipeline import VERSIONS, publish_staged
    record = lookup(db, job["id"])
    ids = validate(record, job, inbox)
    folder = Path(record["folder"])
    paths = [Path(db.execute("SELECT path FROM images WHERE rowid=?", (i,)).fetchone()[0]) for i in ids]
    if any(p.parent != folder or p.name not in record["source_key"].split(",") or
           p.suffix.lower() != ".arw" or not p.is_file() for p in paths):
        raise ValueError("Source changed")
    staged = Path(record["staged_path"])
    tmp = staged.with_name(f".{uuid.uuid4().hex}.tmp.dng")
    try:
        # On the CPU, like every panorama, so it never queues for the card.
        stats = stitch(paths, tmp, half_size=not job["full"])
        if not stats.get("ok") or not tmp.stat().st_size:
            raise ValueError("Incomplete stitch")
        stats.update(included_ids=ids, full=job["full"], dng_path=str(staged))
        # Keep the full stack identity so exclusions can be reversed in a later retry.
        def update():
            current = lookup(db, job["id"])
            validate(current, job, inbox)
            if current["id"] != record["id"]:
                raise ValueError("Stack changed")
            info = tmp.stat()
            db.execute("UPDATE images SET size=?, mtime=? WHERE rowid=?",
                       (info.st_size, info.st_mtime, job["id"]))
            db.execute("UPDATE merges SET stats_json=?,created_at=?,version=? WHERE id=?",
                       (json.dumps(stats), new_revision(), VERSIONS["pano"], record["id"]))
            retire_duplicates(db, staged, record["id"])
        publish_staged(db, tmp, staged, update)
        for edge in previews.SIZES.values():
            try:
                previews.preview_path(cache_dir, str(staged), edge).unlink(missing_ok=True)
            except OSError:
                log.exception("Could not invalidate panorama preview")
    finally:
        tmp.unlink(missing_ok=True)


def new_revision():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def retire_duplicates(db, staged, current):
    db.execute("""UPDATE merges SET status='superseded' WHERE kind='pano' AND status='ok'
                  AND staged_path=? AND final_path IS NULL AND id<>?""", (str(staged), current))


def process_one(db_path, inbox):
    from pano_hugin import stitch_panorama_dng
    directory = db_path.parent / "mobile" / "pano-jobs"
    # A single worker owns running jobs. A previous worker killed mid-render leaves a retryable error.
    with (directory / "worker.lock").open("a") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with locked(directory):
            pending = []
            for path in directory.glob("*.json"):
                job = read_job(path)
                if job["state"] == "running":
                    write_job(path, job, "failed")
                elif job["state"] == "queued":
                    pending.append((job["updated"], path, job))
            if not pending:
                return
            _, path, job = min(pending)
            write_job(path, job, "running")
        try:
            with sqlite3.connect(db_path, timeout=30) as db:
                render(db, inbox, job, stitch_panorama_dng, previews.CACHE)
            state = "done"
        except Exception:
            log.exception("Panorama rebuild failed for %s", job["id"])
            state = "failed"
        with locked(directory):
            write_job(path, job, state)


if __name__ == "__main__":
    import sys
    process_one(Path(sys.argv[1]), Path(sys.argv[2]))
