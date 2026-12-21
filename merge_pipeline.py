#!/usr/bin/env python3
"""Select HDR brackets and panorama sweeps, then stage their DNGs for Lightroom."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import shutil
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from review import previews, stacks, panorama
from review.hdr_render import drop_assets, inspection_key

ROOT = Path(__file__).resolve().parent
VERSIONS = {"hdr": "hdr-v2", "pano": "pano-v4"}
MERGED = re.compile(r"(.+)-(hdr|pano)(?:-\d+)?$", re.IGNORECASE)
log = logging.getLogger(__name__)


def ensure_merges_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS merges (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            kind        TEXT NOT NULL,
            folder      TEXT NOT NULL,
            source_key  TEXT NOT NULL,
            source_ids  TEXT NOT NULL,
            output_file TEXT NOT NULL,
            staged_path TEXT,
            final_path  TEXT,
            version     TEXT NOT NULL,
            status      TEXT NOT NULL,
            error_msg   TEXT,
            stats_json  TEXT,
            created_at  TEXT NOT NULL,
            UNIQUE(kind, folder, source_key)
        )
    """)


def eligible_merge_candidates(rows: list[dict], existing_merges: set[tuple[str, str]],
                              measure=None) -> list[dict]:
    """Select from one shoot. Keep the stable filename key separate from shot order."""
    merged_stems = set()
    sources = {}
    for row in rows:
        match = MERGED.fullmatch(Path(row["filename"]).stem)
        if match:
            merged_stems.add((match[2].lower(), match[1].lower()))
        else:
            # An interleaved Lightroom output must not split its own source stack.
            sources[row["rowid"]] = row

    # Reuse the exact phase peaks that confirmed the sweep in build_stacks.
    steps = {}

    def step(a, b):
        key = (a["rowid"], b["rowid"])
        if key not in steps:
            steps[key] = measure(a, b)
        return steps[key]

    candidates = []
    for stack in stacks.build_stacks(list(sources.values()), measure=step if measure is not None else None):
        if stack["kind"] not in ("bracket", "pano"):
            continue
        # Stack frames are display records. Drive, EV and EXIF live on the original rows.
        frames = [sources[f["id"]] for f in stack["frames"]]
        if len(frames) < 3:
            continue
        if stack["kind"] == "bracket":
            if not all(f.get("drive") == "bracket" for f in frames):
                continue
            if len({f["ev"] for f in frames if f.get("ev") is not None}) < 2:
                continue
            kind, suffix, naming_frame = "hdr", "HDR", frames[0]
        else:
            if len(frames) == 3:
                if measure is None or not all(
                    (s := step(a, b)) is not None and s[2] >= 0.08
                    for a, b in zip(frames, frames[1:])
                ):
                    continue
            kind, suffix, naming_frame = "pano", "Pano", frames[-1]

        key = ",".join(sorted(f["filename"] for f in frames))
        if (kind, key) in existing_merges or any(
            (kind, Path(f["filename"]).stem.lower()) in merged_stems for f in frames
        ):
            continue
        lead = sources[stack["lead"]]
        candidates.append({
            "kind": kind,
            "folder": str(Path(lead["path"]).parent),
            "source_key": key,
            "source_ids": [f["rowid"] for f in frames],
            "source_paths": [Path(f["path"]) for f in frames],
            "output_file": f'{Path(naming_frame["filename"]).stem}-{suffix}.dng',
            "lead_capture_ts": lead["capture_ts"],
            "camera": lead.get("camera"),
            "lens": lead.get("lens"),
        })
    return candidates


def stage_output_path(inbox_dir: Path, folder: str, output_file: str) -> Path:
    day = Path(folder).name
    year = day[:4] if day[:4].isdigit() else "misc"
    return inbox_dir / "merges" / year / day / output_file


def _thumbnail_measure():
    """Match mobile's phase measurements using only the local 320px preview cache."""
    import numpy as np
    from PIL import Image

    @lru_cache(maxsize=2)
    def grey(path):
        with Image.open(previews.preview_path(previews.CACHE, path, previews.SIZES["thumb"])) as im:
            return np.asarray(im.convert("L"), dtype=np.float32)

    def measure(a, b):
        try:
            left, right = grey(a["path"]), grey(b["path"])
        except (OSError, ValueError):
            return None
        return stacks.phase_step(left, right) if left.shape == right.shape else None

    return measure


def _folder_candidates(conn, folder, measure, redo=()):
    prefix = folder.rstrip("/") + "/"
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    rows = [dict(row) for row in cur.execute("""
        SELECT rowid, * FROM images
        WHERE status='ok' AND path >= ? AND path < ? AND path = ? || filename
    """, (prefix, prefix[:-1] + "0", prefix))]
    existing = {(kind, key) for kind, key in conn.execute(
        "SELECT kind, source_key FROM merges WHERE folder=? AND status='ok'", (folder,)
    ) if kind not in redo}
    return eligible_merge_candidates(rows, existing, measure=measure)


@contextmanager
def _gpu_lease(enabled):
    """Yield the device to merge on. Without a grant (busy, down, or not allowed) that is the CPU:
    slower, but it neither fails the merge nor takes the card from whoever holds it."""
    # Only acquisition can fall back. Never run a failed merge twice.
    with ExitStack() as stack:
        lease, device = None, "cuda"
        if enabled:
            try:
                import gpu_queue
                lease = stack.enter_context(gpu_queue.lease(
                    "photo-ingest", "photo-merge.v1", priority="background",
                    timeout=gpu_queue.INGEST_ACQUIRE_TIMEOUT, on_unavailable="skip",
                ))
            except Exception as exc:  # noqa: BLE001 - every scheduler refusal has its own type
                log.warning("No GPU grant, merging on the CPU (%s: %s)", type(exc).__name__, exc)
                device = "cpu"
        if lease is not None:
            if lease.skipped:
                device = "cpu"
            lease.check_active()
        yield device
        if lease is not None:
            lease.finish("ok", "unknown", 1)


def _hdr(paths, output, device="cuda"):
    from hdr_merge import merge_bracket_to_dng
    return merge_bracket_to_dng(paths, output, device=device)


def _pano(paths, output):
    """Hugin first (DAN-474). If it fails, the OpenCV stitcher still stages a panorama, and the
    stats say why."""
    from pano_hugin import stitch_panorama_dng
    try:
        return stitch_panorama_dng(paths, output, half_size=True)
    except Exception as exc:
        reason = (str(exc) or type(exc).__name__).splitlines()[0][:300]
        log.warning("Hugin panorama failed for %s, using the OpenCV stitcher (%s)", output, reason)
        Path(output).unlink(missing_ok=True)
    from pano_merge import stitch_panorama_16bit_dng
    # No GPU lease is held for a panorama, so the fallback stays off the card too.
    stats = stitch_panorama_16bit_dng(paths, output, half_size=True, device="cpu") or {}
    return dict(stats, pipeline="opencv-fallback", hugin_error=reason)


def _preview(path):
    ensure = getattr(previews, "ensure_previews", None)
    if ensure is not None:
        return ensure(path)
    # The standalone preview builder uses string paths and reports failures by name.
    result = previews.make(str(path))
    if result in ("unreadable", "undecodable"):
        log.warning("Preview %s for %s", result, path)


def publish_staged(conn, tmp, staged, update):
    """Install a finished render with its DB revision. Restore the previous file on commit failure."""
    backup = staged.with_name(f".{uuid.uuid4().hex}.backup")
    before = staged.stat() if staged.exists() else None
    if before:
        try:
            shutil.copy2(staged, backup)
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
    installed = False
    try:
        with conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            update()
            if before and (not staged.exists() or staged.stat().st_mtime_ns != before.st_mtime_ns):
                raise RuntimeError("Staged file changed while rendering")
            if not before and staged.exists():
                raise RuntimeError("Another render arrived")
            os.replace(tmp, staged)
            installed = True
    except BaseException:
        if installed:
            if before:
                os.replace(backup, staged)
            else:
                staged.unlink(missing_ok=True)
        backup.unlink(missing_ok=True)
        raise
    backup.unlink(missing_ok=True)


def _stage(conn, candidate, staged, merge_fn, use_gpu_lease):
    staged.parent.mkdir(parents=True, exist_ok=True)
    tmp = staged.with_name(staged.name + ".tmp.dng")
    stats = {}
    try:
        # Panoramas are stitched on the CPU, so they never queue for the card.
        with _gpu_lease(use_gpu_lease and candidate["kind"] == "hdr") as device:
            on = {"device": device} if device != "cuda" else {}
            stats = merge_fn(candidate["source_paths"], tmp, **on) or {}
            if stats.get("ok") is False:
                raise RuntimeError(stats.get("error") or "Merge failed")
            if stats.get("dng_path") == str(tmp):
                stats = dict(stats, dng_path=str(staged))
            stats_json = json.dumps(stats)
            info = tmp.stat()
            if not info.st_size:
                raise ValueError("Merge produced an empty DNG")
        publish_staged(conn, tmp, staged, lambda: _record(
            conn, candidate, staged, stats_json=stats_json, info=info))
    except BaseException:
        tmp.unlink(missing_ok=True)
        drop_assets((stats.get("inspection") or {}).get("key"))
        raise
    return stats_json, info


def _record(conn, candidate, staged, *, stats_json=None, info=None, error=None):
    now = datetime.now(timezone.utc).isoformat()
    status = "ok" if error is None else "error"
    if error and conn.execute(
        "SELECT 1 FROM merges WHERE kind=? AND folder=? AND source_key=? AND status='ok'",
        (candidate["kind"], candidate["folder"], candidate["source_key"])
    ).fetchone():
        return
    conn.execute("""
        INSERT INTO merges (kind, folder, source_key, source_ids, output_file, staged_path,
                            version, status, error_msg, stats_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(kind, folder, source_key) DO UPDATE SET
            source_ids=excluded.source_ids, output_file=excluded.output_file,
            staged_path=excluded.staged_path, final_path=NULL, version=excluded.version,
            status=excluded.status, error_msg=excluded.error_msg,
            stats_json=excluded.stats_json, created_at=excluded.created_at
    """, (candidate["kind"], candidate["folder"], candidate["source_key"],
          json.dumps(candidate["source_ids"]), candidate["output_file"],
          str(staged) if error is None else None, VERSIONS[candidate["kind"]],
          status, error, stats_json, now))
    if error is None:
        ts = candidate["lead_capture_ts"]
        conn.execute("""
            INSERT INTO images (path, filename, status, capture_ts, camera, lens,
                                size, mtime, processed_at)
            VALUES (?, ?, 'ok', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                filename=excluded.filename, status='ok', capture_ts=excluded.capture_ts,
                camera=excluded.camera, lens=excluded.lens, size=excluded.size,
                mtime=excluded.mtime, processed_at=excluded.processed_at
        """, (str(staged), candidate["output_file"], ts + 0.1 if ts is not None else None,
              candidate["camera"], candidate["lens"], info.st_size, info.st_mtime, now))
        if candidate["kind"] == "pano":
            current = conn.execute("SELECT id FROM merges WHERE kind='pano' AND folder=? AND source_key=?",
                                   (candidate["folder"], candidate["source_key"])).fetchone()[0]
            panorama.retire_duplicates(conn, staged, current)



def run_merge_for_folder(conn, folder, inbox_dir, *, measure=None, dry_run=False,
                         hdr_fn=None, pano_fn=None, preview_fn=None, use_gpu_lease=True,
                         limit=0, redo=(), cache_dir=None) -> dict:
    """Run independent merges. Successful rows suppress repeats, errors are retryable.
    redo: kinds to merge again even where a successful row exists. The row and its image row are
    updated in place, so ids, stacks and decisions carry over."""
    ensure_merges_schema(conn)
    folder = str(Path(folder))
    cache_dir = Path(cache_dir) if cache_dir else previews.CACHE
    candidates = _folder_candidates(conn, folder, measure or _thumbnail_measure(), redo)
    if limit:
        candidates = candidates[:limit]
    summary = {"folder": folder, "candidates": len(candidates), "ok": 0, "errors": 0,
               "outputs": [c["output_file"] for c in candidates]}
    if dry_run:
        return summary

    merge_fns = {"hdr": hdr_fn or _hdr, "pano": pano_fn or _pano}
    preview_fn = preview_fn or _preview
    for candidate in candidates:
        staged = stage_output_path(Path(inbox_dir), folder, candidate["output_file"])
        replaced = conn.execute(
            "SELECT stats_json FROM merges WHERE kind=? AND folder=? AND source_key=?",
            (candidate["kind"], candidate["folder"], candidate["source_key"])).fetchone()
        try:
            stats_json, info = _stage(conn, candidate, staged, merge_fns[candidate["kind"]], use_gpu_lease)
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            with conn:
                _record(conn, candidate, staged, error=error)
            log.error("Merge failed for %s (%s)", staged, error)
            summary["errors"] += 1
            continue
        summary["ok"] += 1
        if replaced:
            drop_assets(inspection_key(replaced[0]))
        # Previews are keyed by path, and a redo writes the same path: drop the old merge's.
        for edge in previews.SIZES.values():
            previews.preview_path(cache_dir, str(staged), edge).unlink(missing_ok=True)
        try:
            key = inspection_key(stats_json)
            if candidate["kind"] == "hdr" and key and preview_fn is _preview:
                from PIL import Image
                from review.hdr_render import asset_dir
                with Image.open(asset_dir(key) / "hdr-view.jpg") as im:
                    for edge in sorted(previews.SIZES.values(), reverse=True):
                        im.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                        previews.write_atomic(im, previews.preview_path(cache_dir, str(staged), edge), quality=93)
            else:
                preview_fn(staged)
        except Exception as exc:
            log.warning("Preview failed for %s (%s)", staged, exc)
    return summary


def reconcile_moved_merges(conn, folder) -> int:
    """Keep the final image row if indexed, otherwise move the staged row in place.

    The full-size HDR comparison pictures are for deciding before the import, so they go once the
    merge is in the library. The measurements in stats_json stay; only their key is removed."""
    ensure_merges_schema(conn)
    folder = str(Path(folder))
    pending = conn.execute("""
        SELECT id, output_file, staged_path, stats_json FROM merges
        WHERE folder=? AND final_path IS NULL AND status='ok'
    """, (folder,)).fetchall()
    moved = 0
    finished = []
    with conn:
        for merge_id, filename, staged, stats_json in pending:
            final = str(Path(folder) / filename)
            indexed = conn.execute("SELECT status FROM images WHERE path=?", (final,)).fetchone()
            if not indexed and not Path(final).is_file():
                continue
            if indexed and indexed[0] != "ok":
                continue    # not readable yet: the staged row is the only one the app can show
            if staged and staged != final:
                if indexed:
                    conn.execute("DELETE FROM images WHERE path=?", (staged,))
                else:
                    conn.execute("UPDATE images SET path=? WHERE path=?", (final, staged))
            conn.execute("UPDATE merges SET final_path=? WHERE id=?", (final, merge_id))
            key = inspection_key(stats_json)
            if key:
                stats = json.loads(stats_json)
                del stats["inspection"]["key"]
                conn.execute("UPDATE merges SET stats_json=? WHERE id=?", (json.dumps(stats), merge_id))
                finished.append(key)
            moved += 1
    for key in finished:    # after the commit, so no row ever names pictures that are gone
        drop_assets(key)
    return moved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "trial_out" / "trial.db")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--folder", type=Path, help="Process one shoot folder")
    scope.add_argument("--backfill", action="store_true", help="Process indexed folders, newest names first")
    parser.add_argument("--inbox", type=Path, default=Path("/mnt/Passport_AICullInbox"))
    parser.add_argument("--dry-run", action="store_true", help="List outputs without running merges or reconciliation")
    parser.add_argument("--limit", type=int, default=0, help="Maximum candidates across all folders (0 for all)")
    parser.add_argument("--no-gpu-lease", action="store_true")
    parser.add_argument("--redo", action="append", choices=sorted(VERSIONS), default=[],
                        help="Merge this kind again where it already succeeded (repeatable)")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be nonnegative")

    errors = 0
    remaining = args.limit
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)) as conn:
        if args.dry_run:
            # Closing without a commit also rolls back first-run schema creation.
            conn.execute("BEGIN")
        if args.backfill:
            folders = sorted({Path(path).parent for (path,) in conn.execute(
                "SELECT path FROM images WHERE status='ok'"
            ) if not Path(path).is_relative_to(args.inbox)}, reverse=True)
        else:
            folders = [args.folder]
        for folder in folders:
            moved = 0 if args.dry_run else reconcile_moved_merges(conn, folder)
            result = run_merge_for_folder(conn, folder, args.inbox, dry_run=args.dry_run,
                                          use_gpu_lease=not args.no_gpu_lease, limit=remaining,
                                          redo=tuple(args.redo))
            print(json.dumps(dict(result, reconciled=moved, dry_run=args.dry_run)), flush=True)
            errors += result["errors"]
            if args.limit:
                remaining -= result["candidates"]
                if not remaining:
                    break
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
