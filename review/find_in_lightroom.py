"""Find in Lightroom: which Lightroom Classic photo is this Culling Bay / Highlights photo, and why is it
(or is it not) available in Lightroom on the phone.

Pure read side. Nothing here talks to the Mac. What the server knows about Classic comes from two
files the AI Cull plug-in leaves in the inbox:

  * `applied/<stamp>-catalog.tsv`: every catalog photo's flag and rating at the last manual Sync
    (read into `lr_state` by the receipt scan);
  * `lr-index.tsv`: written by the plug-in's Picked mirror (every ~5 minutes while Classic runs, when
    the mirror is on, and after a manual mirror): the photos that are picked or in the regular
    Picked collection, with virtual copies and collection membership, plus when it was written.

The index is cached in `lr_index` / `lr_index_meta` so a Mac that is off, or an inbox that is not
mounted, still gives the last known answer with its age. Cloud availability is never observable from
Classic's SDK, so it is always reported `unconfirmed`: membership of Picked is not the same as having
reached Lightroom on the phone.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

INDEX_NAME = "lr-index.tsv"
INDEX_HEADER = "#lr-index v1"
# The plug-in rewrites the index about every 5 minutes while Classic runs; past this the answer is
# "last known", which is also what a closed Mac looks like.
STALE_AFTER_S = 20 * 60
LIBRARY_TZ = ZoneInfo("America/Los_Angeles")   # how the server read camera clocks (see Photo.ts)

SCHEMA = """
CREATE TABLE IF NOT EXISTS lr_index(
  folder    TEXT NOT NULL,
  file      TEXT NOT NULL,
  capture   TEXT,
  pick      INTEGER NOT NULL,
  rating    INTEGER NOT NULL,
  virtual   INTEGER NOT NULL,
  copy_name TEXT NOT NULL DEFAULT '',
  in_smart  INTEGER NOT NULL,
  in_picked INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS lr_index_key ON lr_index(folder, file);
CREATE TABLE IF NOT EXISTS lr_index_meta(key TEXT PRIMARY KEY, value TEXT);
"""

SUFFIXES = ("-enhanced-nr", "-enhanced-sr", "-enhanced", "-pano", "-hdr", "-edit")
_DATE_PREFIX = re.compile(r"^(\d{4})(\d{2})(\d{2})-(.+)$")


# ------------------------------------------------------------------------------------------ names
def split_name(name: str) -> tuple[str | None, str, str]:
    """A published or library file name -> (date from a YYYYMMDD- prefix, exact stem, base stem), the
    stems lower case. The base stem also drops Lightroom's `-Edit`/`-Enhanced-NR` suffixes and a
    trailing `-2` (what the Highlights tab's album compare does)."""
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
    stem = leaf.rsplit(".", 1)[0] if "." in leaf.strip(".") else leaf
    date = None
    m = _DATE_PREFIX.match(stem)
    if m and 1990 <= int(m[1]) <= 2100:
        date, stem = f"{m[1]}-{m[2]}-{m[3]}", m[4]
    exact = stem.lower()
    base, changed = exact, True
    while changed:
        changed = False
        for suffix in SUFFIXES:
            if base.endswith(suffix):
                base, changed = base[: -len(suffix)], True
        m = re.match(r"^(.*)-(\d{1,2})$", base)
        if m and len(m[1]) >= 4:
            base, changed = m[1], True
    return date, exact, base


def capture_text(ts: float | None) -> str | None:
    """Capture time as local wall time, `2025-01-18T13:13:02`, from the epoch the server stores."""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), LIBRARY_TZ).strftime("%Y-%m-%dT%H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return None


def folder_date(path: str) -> str | None:
    m = re.search(r"/(\d{4}-\d{2}-\d{2})/[^/]+$", path.replace("\\", "/"))
    return m[1] if m else None


# ------------------------------------------------------------------------------------- the index
def parse_index(text: str) -> tuple[dict, list[tuple]]:
    """`lr-index.tsv` -> ({generated, mirror...}, rows). ValueError when it is not a whole v1 file, so
    a half-written file never replaces the cache."""
    lines = text.split("\n")
    if not text.endswith("\n") or lines[0].rstrip("\r") != INDEX_HEADER:
        raise ValueError("Invalid or incomplete Lightroom index")
    meta, rows = {}, []
    for line in lines[1:]:
        line = line.rstrip("\r")
        if not line:
            continue
        parts = line.split("\t")
        if line.startswith("#"):
            if len(parts) >= 2:
                meta[parts[0][1:]] = parts[1]
            continue
        if len(parts) != 8:
            raise ValueError("Invalid Lightroom index row")
        folder, file, capture, pick, rating, virtual, copy_name, flags = parts
        if not folder or not file or flags not in ("00", "01", "10", "11"):
            raise ValueError("Invalid Lightroom index row")
        pick, rating, virtual = int(pick), int(rating), int(virtual)
        if pick not in (-1, 0, 1) or not 0 <= rating <= 5 or virtual not in (0, 1):
            raise ValueError("Invalid Lightroom index row")
        rows.append((folder, file, capture or None, pick, rating, virtual, copy_name,
                     int(flags[0]), int(flags[1])))
    try:
        meta["generated"] = float(meta["generated"])
    except (KeyError, ValueError):
        raise ValueError("Lightroom index has no write time") from None
    return meta, rows


def refresh_index(con, inbox: Path | None, now: float) -> None:
    """Read `lr-index.tsv` into the cache when it changed. A missing, unmounted or broken file leaves
    the cache as it was (last known)."""
    con.executescript(SCHEMA)
    if inbox is None:
        return
    path = Path(inbox) / INDEX_NAME
    try:
        info = path.stat()
        signature = f"{info.st_size}:{info.st_mtime_ns}"
        have = con.execute("SELECT value FROM lr_index_meta WHERE key='signature'").fetchone()
        if have and have[0] == signature:
            return
        meta, rows = parse_index(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return
    with con:
        con.execute("DELETE FROM lr_index")
        con.executemany("INSERT INTO lr_index VALUES (?,?,?,?,?,?,?,?,?)", rows)
        for key, value in (("signature", signature), ("generated", repr(meta["generated"])),
                           ("loaded", repr(now)), ("mirror", meta.get("mirror", ""))):
            con.execute("INSERT OR REPLACE INTO lr_index_meta VALUES (?,?)", (key, value))


def freshness(con, now: float) -> dict:
    meta = dict(con.execute("SELECT key, value FROM lr_index_meta").fetchall())
    if "generated" not in meta:
        return {"state": "unknown", "generated_at": None, "age_s": None, "mirror": ""}
    generated = float(meta["generated"])
    age = max(0, int(now - generated))
    return {"state": "fresh" if age <= STALE_AFTER_S else "stale",
            "generated_at": datetime.fromtimestamp(generated, timezone.utc).isoformat(timespec="seconds"),
            "age_s": age, "mirror": meta.get("mirror", "")}


# ------------------------------------------------------------------------------------- identity
def _candidate(row) -> dict:
    path = row["path"]
    return {"id": row["rowid"], "path": path, "folder": Path(path).parent.name, "file": row["filename"],
            "date": folder_date(path), "ts": row["capture_ts"], "captured": capture_text(row["capture_ts"])}


def resolve(images, *, rowid: int | None = None, name: str | None = None, date: str | None = None) -> dict:
    """Which library photo this is. `rowid` (Practice, the phone's own photo) is exact. A published
    file name (Highlights: `20250118-DSC03308-Edit.jpg`) matches a library file by day and file name
    stem; more than one candidate is `ambiguous` and is never resolved by a guess.

    -> {"match": exact | base-stem | ambiguous | unmatched, "photo": {...}|None, "candidates": [...]}"""
    if rowid is not None:
        row = images.execute("SELECT rowid, path, filename, capture_ts FROM images WHERE rowid=?",
                             (rowid,)).fetchone()
        if row is None:
            return {"match": "unmatched", "photo": None, "candidates": []}
        return {"match": "exact", "photo": _candidate(row), "candidates": []}
    prefix, exact, base = split_name(name or "")
    day = date or prefix
    if not exact or not day:
        return {"match": "unmatched", "photo": None, "candidates": []}
    rows = [r for r in images.execute(
                "SELECT rowid, path, filename, capture_ts FROM images WHERE path LIKE ?", (f"%/{day}/%",))
            if "/" in r["path"] and folder_date(r["path"]) == day]
    for kind, key in (("exact", exact), ("base-stem", base)):
        found = [r for r in rows if split_name(r["filename"] or "")[1] == key]
        if not found and kind == "base-stem":
            found = [r for r in rows if split_name(r["filename"] or "")[2] == key]
        if len(found) == 1:
            return {"match": kind, "photo": _candidate(found[0]), "candidates": []}
        if len(found) > 1:
            return {"match": "ambiguous", "photo": None, "candidates": [_candidate(r) for r in found]}
    return {"match": "unmatched", "photo": None, "candidates": []}


# ------------------------------------------------------------------------------------- the answer
def _row(r) -> dict:
    return {"pick": r["pick"], "rating": r["rating"], "capture": r["capture"], "copy_name": r["copy_name"],
            "in_smart": bool(r["in_smart"]), "in_picked": bool(r["in_picked"])}


def lightroom_state(anno, photo: dict, fresh: dict) -> dict:
    """What Classic held for this photo: {catalog: in|absent|unknown, source, pick, rating, ...}."""
    folder, file = photo["folder"], photo["file"]
    rows = anno.execute("SELECT * FROM lr_index WHERE folder=? AND file=?", (folder, file)).fetchall()
    master = next((_row(r) for r in rows if not r["virtual"]), None)
    copies = [_row(r) for r in rows if r["virtual"]]
    state = {"catalog": "unknown", "source": None, "pick": None, "rating": None, "capture": None,
             "in_smart": None, "in_picked": None, "virtual_copies": copies, "seen_at": None}
    if master:
        state.update(master, catalog="in", source="index", seen_at=fresh["generated_at"])
        return state
    legacy = anno.execute("SELECT pick, rating, seen_at FROM lr_state WHERE path=?", (photo["path"],)).fetchone()
    if legacy:
        state.update(catalog="in", source="catalog-report", pick=legacy["pick"], rating=legacy["rating"],
                     seen_at=legacy["seen_at"])
    elif anno.execute("SELECT 1 FROM lr_state LIMIT 1").fetchone():
        state.update(catalog="absent", source="catalog-report")
    return state


def possible_rename(anno, photo: dict) -> dict | None:
    """A hint, never a match: the one other file in the same folder with the same capture second."""
    if not photo.get("captured"):
        return None
    rows = anno.execute("SELECT * FROM lr_index WHERE folder=? AND capture=? AND virtual=0",
                        (photo["folder"], photo["captured"])).fetchall()
    rows = [r for r in rows if r["file"] != photo["file"]]
    return {"file": rows[0]["file"], "captured": rows[0]["capture"]} if len(rows) == 1 else None


def _status(lr: dict, fresh: dict) -> tuple[str, list[str]]:
    if lr["catalog"] == "unknown":
        return "unknown", ["open_mac"]
    if lr["catalog"] == "absent":
        return "not_imported", ["import"]
    pick, indexed = lr["pick"], lr["source"] == "index"
    if pick == -1:
        return "rejected", ["use_cull"]
    if pick == 0:
        if indexed and lr["in_picked"]:
            return "unpicked_pending_removal", ["reconcile"]
        return "not_picked", ["use_cull"]
    if not indexed:
        # Picked at the last Sync, but the Picked mirror has not reported it.
        return "picked_mirror_unknown", ["reconcile"]
    if not lr["in_picked"]:
        return "picked_not_mirrored", ["reconcile"]
    return "in_picked", ["check_sync"]


def find(images, anno, inbox: Path | None, now: float, *, rowid=None, name=None, date=None) -> dict:
    """The whole answer for GET /m/api/find-in-lightroom."""
    refresh_index(anno, inbox, now)
    fresh = freshness(anno, now)
    who = resolve(images, rowid=rowid, name=name, date=date)
    out = {"match": who["match"], "photo": None, "candidates": who["candidates"], "freshness": fresh,
           "lightroom": None, "status": None, "next_steps": [], "query": None, "hint": None,
           "cloud": "unconfirmed", "checked_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")}
    photo = who["photo"]
    if photo is None:
        out["status"] = "ambiguous" if who["match"] == "ambiguous" else "unmatched"
        out["next_steps"] = ["identify_manually"]
        return out
    lr = lightroom_state(anno, photo, fresh)
    status, steps = _status(lr, fresh)
    if status in ("unknown", "not_imported"):
        out["hint"] = possible_rename(anno, photo)
        if out["hint"]:
            steps = ["identify_manually"] + steps
    if fresh["state"] != "fresh" and status not in ("unknown",):
        steps = steps + ["open_mac"]            # a Mac that is off shows as an old index
    captured = lr["capture"] or photo["captured"]
    # `text` is the whole file name, extension included: Lightroom mobile's search treats a full name as
    # far more specific than the bare stem ("DSC06034" found 32 photos on 2026-12-16). Danny confirmed the
    # full name (DSC06034.ARW) finds the photo in Lightroom mobile the same day, hence syntax_verified.
    out.update(photo={k: photo[k] for k in ("id", "folder", "file", "date", "captured")}, lightroom=lr,
               status=status, next_steps=steps,
               query={"text": photo["file"], "file": photo["file"],
                      "date": (captured or photo["date"] or "")[:10] or None,
                      "time": captured[11:19] if captured and len(captured) >= 19 else None,
                      "syntax_verified": True})
    return out
