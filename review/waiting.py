"""What is still on its way to Lightroom, for the "What's waiting" panel in Photo Workflow (DAN-486).

Pure read side, like find_in_lightroom.py: it reports what the two databases and the plug-in's last
Lightroom index say, and never asks the Mac. Each list clears itself once its cause is gone.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import find_in_lightroom

# merge_pipeline records the exception text. These are the ones seen so far, in words.
MERGE_REASONS = (
    ("Degenerate camera pitch", "The stitcher could not work out how the camera was tilted."),
    ("not one scene", "The frames do not show one scene, so no panorama was made."),
    ("not a sweep", "The frames all show nearly the same view, so there is no panorama to make."),
    ("nothing links frame", "Some frames have nothing in common with the others."),
    ("don't line up", "The frames do not line up."),
    ("alignment failed", "The frames do not line up."),
    ("differ in size", "The frames are not all the same size."),
    ("must match the size of tensor", "The frames are not all the same size."),
    ("timed out", "The merge took too long and was stopped."),
    ("Unsupported file format or not RAW", "A source photo is not a raw file the PC can read."),
    ("Input/output error", "A source photo could not be read. It may be damaged."),
)
HELD = " held:"
PLUGIN_INFO = Path(__file__).resolve().parents[1] / "lightroom-plugin/AICull.lrplugin/Info.lua"


def plugin_version(info: Path = PLUGIN_INFO) -> str | None:
    """The AI Cull Sync version that belongs with this server."""
    try:
        text = info.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"VERSION\s*=\s*\{\s*major\s*=\s*(\d+),\s*minor\s*=\s*(\d+),\s*revision\s*=\s*(\d+)", text)
    return ".".join(match.groups()) if match else None


def merge_reason(error: str | None) -> str:
    text = (error or "").strip()
    for sign, reason in MERGE_REASONS:
        if sign in text:
            return reason
    return text.split("\n")[0].strip()[:200] or "No reason was recorded."      # below it: the stitcher's log


def _day(folder: str, root: str) -> str:
    return folder[len(root) + 1:] if folder.startswith(root + "/") else folder


def merges(images, imported_sql: str, root: str, inbox_ready: bool) -> tuple[list, list]:
    """(waiting for Lightroom, failed on the PC), newest first."""
    try:
        rows = images.execute(
            f"SELECT m.id, m.kind, m.folder, m.output_file, m.staged_path, m.status, m.error_msg, m.created_at "
            f"FROM merges m WHERE m.status='error' OR (m.status='ok' AND m.staged_path IS NOT NULL "
            f"AND COALESCE(m.final_path, '')='' AND NOT {imported_sql}) ORDER BY m.created_at DESC, m.id DESC").fetchall()
    except sqlite3.OperationalError:            # no merges table yet
        return [], []
    waiting, failed = [], []
    for m in rows:
        item = {"id": m["id"], "kind": m["kind"], "file": m["output_file"], "day": _day(m["folder"], root),
                "at": m["created_at"]}
        if m["status"] == "error":
            failed.append(dict(item, reason=merge_reason(m["error_msg"])))
        # Lightroom moves the file out of the inbox; the watcher indexes it a few minutes later.
        elif not inbox_ready or Path(m["staged_path"]).exists():
            waiting.append(item)
    return waiting, failed


def report(images, anno, inbox: Path | None, now: float, *, imported_sql: str, overdue_sql: str,
           cutoff: str, root: str, inbox_ready: bool = True) -> dict:
    unsent = [dict(r) for r in anno.execute(
        "SELECT day, COUNT(*) n, MAX(decided_at) at FROM cull_decisions WHERE state='draft' "
        "GROUP BY day ORDER BY day DESC")]
    sent = [dict(r) for r in anno.execute(
        f"SELECT day, COUNT(*) n, MIN(sent_at) at, SUM({overdue_sql}) overdue FROM cull_decisions "
        "WHERE state='queued' GROUP BY day ORDER BY day DESC", (cutoff,))]
    unmatched = [{"day": r["day"], "file": Path(r["path"]).name, "at": r["sent_at"]} for r in anno.execute(
        "SELECT day, path, sent_at FROM cull_decisions WHERE state='missing' ORDER BY day DESC, path")]
    waiting, failed = merges(images, imported_sql, root, inbox_ready)
    find_in_lightroom.refresh_index(anno, inbox if inbox_ready else None, now)
    index = find_in_lightroom.freshness(anno, now)
    _, found, held = index.pop("mirror").partition(HELD)
    return {"unsent": unsent, "sent": sent, "merges_waiting": waiting, "merges_failed": failed,
            "unmatched": unmatched, "held": held if found else None, "index": index, "plugin": plugin_version()}
