"""Culling Bay Mobile: the phone app's routes, under /m.

A Flask blueprint that review/server.py registers. It reads trial.db read-only through the
server's db_ro(), and keeps the phone's own state in annotations.db (cull_* tables), which the
review server already owns. Stack rules live in stacks.py.
"""
from __future__ import annotations

import collections
import contextlib
import errno
import fcntl
import functools
import hashlib
import io
import json
import logging
import math
import mimetypes
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from flask import (Blueprint, Response, abort, jsonify, render_template_string, request,
                   send_file, send_from_directory, url_for)
from PIL import Image, ImageOps

import find_in_lightroom
import lightroom_sync
import people
import perf
import previews
import region_decode
import search
import stacks
from review import compare, decode_memory, gpu_export, raw_render, hdr_render, panorama, scores, waiting

log = logging.getLogger(__name__)

mimetypes.add_type("application/manifest+json", ".webmanifest")

LIBRARY_ROOT = "/mnt/passport/Pictures"
INBOX = Path("/mnt/Passport_AICullInbox")          # the narrow rw mount the watcher also writes
INBOX_SOURCE = "//mycloud/Passport/AICullInbox"     # ...and must come from this share (as in watch_ingest.sh)
INGEST_LOG = Path(__file__).resolve().parents[1] / "trial_out" / "ingest_watch.log"   # ops/watch_ingest.sh
KNOWN_UNREADABLE = INGEST_LOG.parent / "known-unreadable.txt"   # originals Danny has accepted as lost
OLLAMA_URL = "http://localhost:11434"
DECISIONS_FILE = "cull-decisions.tsv"
DECISIONS_HEADER = "#cull-decisions v1"
RECEIPT_RE = re.compile(r"(?P<stamp>\d{8}-\d{6})(?:-[0-9A-Za-z-]+)?-(?P<kind>receipt|catalog)\.tsv")
RECEIPT_POLL_S = 5
TSV_SEPARATORS = re.compile(r"[\r\n\t\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
TRANSIENT_STORAGE_ERRNOS = {errno.ENOENT, errno.EIO, errno.ESTALE, errno.ENOTCONN, errno.ENODEV,
                            errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH,
                            errno.ECONNRESET, errno.EACCES, errno.EPERM, errno.ENOSPC,
                            errno.EAGAIN, errno.EBUSY, errno.EROFS, errno.ENXIO}
MAX_ACTION_ID = 200
MAX_DAY_ID = 1000
MAX_DECISION_TEXT = 500
MAX_CHANGES = 500
LOST_AFTER = timedelta(seconds=60)  # allow time for a sync to finish archiving its inbox
RESEND_AFTER = timedelta(hours=3)
FULL_REPORT_SHARE = 0.8             # a catalog report this large, of what Lightroom held, covers all of it
OVERDUE_QUEUED_SQL = "(state='queued' AND COALESCE(sent_at, decided_at)<=?)"
UNSENT_SQL = f"(state IN ('draft','missing') OR {OVERDUE_QUEUED_SQL})"
IMG_EDGE = {"thumb": 320, "view": 1616}   # 1616 = the embedded preview's full width
FACE_EDGE = {"small": 160, "large": 480}  # a face's square picture, in px
FACE_PAD = 1.3           # a face's picture is its box enlarged by this much, so a little hair and chin show
DAYS_TTL_S = 30
HEALTH_TTL_S = 30
IMG_CACHE_CONTROL = "private, max-age=604800, immutable"
AS_IS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".heic": "image/heic", ".heif": "image/heif"}
EXPORT_DATE_TAGS = (
    "EXIF:DateTimeOriginal", "EXIF:CreateDate", "EXIF:ModifyDate", "EXIF:SubSecTime*",
    "EXIF:OffsetTime*", "XMP-exif:DateTimeOriginal", "XMP-xmp:CreateDate",
    "XMP-photoshop:DateCreated", "IPTC:DateCreated", "IPTC:TimeCreated",
    "Keys:CreationDate", "ItemList:ContentCreateDate", "UserData:DateTimeOriginal",
)
LOCATION_TAG = re.compile(r"gps|location|latitude|longitude|geotag|geoposition|^city$|province|"
                          r"country|postal|street|^state$|motionphotovideo", re.I)
CROP_MAX = 2400          # longest side of a crop, in source pixels
MERGED_DNG = re.compile(r"-(hdr|pano)(-\d+)?\.dng$", re.I)   # three colours a pixel, not a sensor's mosaic
REGION_BYTES = 150 * 1024**2   # region_decode's peak for a 42 MP ARW is 120 MB
AUTO_EXTRA = 4           # bytes a pixel an Auto render takes beyond its decode
EXPORTS_AT_ONCE = 2      # each holds a whole picture, and Pillow's copy of it, while it is encoded
FULL_CACHE_FRAMES = 16   # full decodes kept in memory at most (~127 MB each for 42 MP); decode_memory
                         # drops the oldest sooner when a decode needs the room
DECODES_AT_ONCE = 2      # decodes someone is waiting for (a 1:1 check, an HD zoom, a save)
WARM_WORKERS = 2         # decode-ahead: RAWs decoded in the background once their picture is asked for
WARM_QUEUE = 4           # decode-ahead requests waiting; swiping fast drops the oldest
WARM_ASK = 4             # photos one /m/api/warm request may name (the card on screen, the next ones)
EXPORT_EDGES = {"full": None, "large": 3000}
PREPARE_ASK = 20         # ExportModel.shareLimit
RENDER_TTL_S = 120
RENDER_CACHE_BYTES = 600 * 1024**2
INFO_CACHE = 512         # /m/api/info answers kept in memory (reading a RAW's tags takes ~0.1 s on the NAS)
# The tags /m/api/info reads with exiftool. "#" asks for the plain number; the others come as
# exiftool's own words ("Manual", "Multi-segment", "Off, Did not fire").
INFO_TAGS = ("FileType", "FileSize#", "ImageWidth#", "ImageHeight#", "Megapixels#", "Make", "Model",
             "LensModel", "LensID", "ISO#", "ExposureTime#", "FNumber#", "FocalLength#",
             "FocalLengthIn35mmFormat#", "ExposureCompensation#", "ExposureProgram", "MeteringMode", "Flash",
             "WhiteBalance", "FocusMode", "DateTimeOriginal", "SubSecTimeOriginal", "OffsetTimeOriginal",
             "GPSLatitude#", "GPSLongitude#")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cull_decisions(
  path       TEXT PRIMARY KEY,
  day        TEXT NOT NULL,
  flag       TEXT NOT NULL CHECK (flag IN ('pick','reject','none')),
  stars      INTEGER,
  note       TEXT NOT NULL DEFAULT '',
  via        TEXT NOT NULL,
  decided_at TEXT NOT NULL,
  state      TEXT NOT NULL DEFAULT 'draft',
  outcome    TEXT,
  sent_at    TEXT,
  landed_at  TEXT,
  send_version TEXT);
CREATE INDEX IF NOT EXISTS cull_decisions_day ON cull_decisions(day);
CREATE TABLE IF NOT EXISTS cull_actions(
  action_id  TEXT PRIMARY KEY,
  day        TEXT NOT NULL,
  at         TEXT NOT NULL,
  label      TEXT,
  before     TEXT NOT NULL,
  undone     INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cull_days(
  day         TEXT PRIMARY KEY,
  pass        INTEGER,
  cursor      INTEGER,
  cursor_path TEXT,
  finished_at TEXT,
  sent_at     TEXT);
CREATE TABLE IF NOT EXISTS cull_receipts(
  name    TEXT PRIMARY KEY,
  read_at TEXT,
  rows    INTEGER,
  signature TEXT,
  phone_report_at TEXT);
CREATE TABLE IF NOT EXISTS lr_state(      -- what Lightroom held at the last sync that covered the photo
  path     TEXT PRIMARY KEY,
  day      TEXT NOT NULL,
  pick     INTEGER NOT NULL,            -- 1 picked, 0 unflagged, -1 rejected
  rating   INTEGER NOT NULL,
  flag_by  TEXT NOT NULL,               -- 'you' (by hand), 'phone' (the plugin, from a Send), ''
  stars_by TEXT NOT NULL,
  seen_at  TEXT NOT NULL,
  report_at TEXT,
  gone_at   TEXT);                      -- when a full catalog report no longer listed the photo
CREATE INDEX IF NOT EXISTS lr_state_day ON lr_state(day);
CREATE TABLE IF NOT EXISTS lr_requests(   -- photos the app asked the plug-in to add to Lightroom
  path         TEXT PRIMARY KEY,
  day          TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  error        TEXT);                   -- why Lightroom could not add it; null while it is waiting
CREATE TABLE IF NOT EXISTS lr_offered(    -- photos add_new_photos is done with: asked for once, or older than it
  path         TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS practice_state(
  id            TEXT PRIMARY KEY,
  status        TEXT NOT NULL,
  note          TEXT NOT NULL DEFAULT '',
  updated_at    TEXT NOT NULL,
  downloaded_at TEXT,
  done_at       TEXT);
CREATE TABLE IF NOT EXISTS precull_log(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  day           TEXT NOT NULL,
  action_id     TEXT NOT NULL,
  path          TEXT NOT NULL,
  flag          TEXT NOT NULL,
  via           TEXT NOT NULL,
  likely_reject INTEGER,
  suggested     INTEGER,
  rank          INTEGER,
  score         REAL,
  model_version TEXT,
  logged_at     TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS precull_log_day ON precull_log(day);
"""

ROW_COLS = ("rowid, path, filename, capture_ts, camera, sharpness, exposure_flag, mean_lum, "
            "blown_pct, crushed_pct, phash, place, drive, seq, ev, af_u, af_v, size")
DETAIL_COLS = "rowid, lens, caption, blown_pct, mean_lum, place"
FLAGS = ("pick", "reject", "none")
# A RAW saved because its merge was kept has no flag, only the note "Merged into <file>". It is settled:
# the apps' isMergeSource and the plug-in's decisionNote read the note the same way.
FLAG_OR_SOURCE_SQL = "CASE WHEN flag='none' AND note LIKE 'Merged into %' THEN 'source' ELSE flag END"
VIAS = ("sweep", "card", "burst", "rescue", "precull", "compare", "survey")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def resend_cutoff() -> str:
    return (datetime.now() - RESEND_AFTER).isoformat(timespec="seconds")


class InboxUnavailable(RuntimeError):
    """Retryable failure saving a decision to the Lightroom inbox."""


def sqlite_int(value) -> bool:
    return type(value) is int and -(2 ** 63) <= value < 2 ** 63


def bounded_text(value, limit: int) -> bool:
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def lr_marks(con, day: str | None = None) -> dict[str, int]:
    """What you did in Lightroom, by path: -1 when you rejected the photo, 1 when you picked it or gave it
    stars (without a reject). The app's lrMark(), as a number."""
    where, args = ("day=? AND ", (day,)) if day else ("", ())
    marks = {}
    for r in con.execute(f"SELECT path, pick, rating, flag_by, stars_by FROM lr_state WHERE {where}"
                         "((flag_by='you' AND pick != 0) OR (stars_by='you' AND rating > 0))", args):
        marks[r["path"]] = -1 if r["flag_by"] == "you" and r["pick"] == -1 else 1
    return marks


def lr_paths(con) -> set[str]:
    """The photos Lightroom is known to have: those its catalog reports list, and those whose decision has
    landed since. Empty until the first report."""
    paths, gone = set(), set()
    for r in con.execute("SELECT path, gone_at FROM lr_state"):
        (gone if r["gone_at"] else paths).add(r["path"])
    if paths:
        paths.update(r["path"] for r in con.execute(
            "SELECT path FROM cull_decisions WHERE state IN ('landed','conflict')") if r["path"] not in gone)
    return paths


def is_merge_stack(paths) -> bool:
    """A stack with a merge: stacks.attach_merges puts the merged DNG first, ahead of its source RAWs."""
    return len(paths) > 1 and bool(MERGED_DNG.search(paths[0]))


def merge_asks_raw_or_merge(paths, flag_of, lr_of) -> bool:
    """A merge nobody has decided, beside a source you picked or rated in Lightroom and have not
    decided on the phone: the stack is open, and the card asks Keep RAW, Use merge or Keep both
    (DAN-542). Counting the Lightroom pick as the decision skipped such merges."""
    if not is_merge_stack(paths) or flag_of(paths[0]) not in (None, "none") or lr_of(paths[0]) is not None:
        return False
    sources = paths[1:]
    flags = [flag_of(p) for p in sources]
    if "pick" in flags:
        return False
    return any(lr_of(p) == 1 and f not in ("reject", "source") for p, f in zip(sources, flags))


def stack_decided(paths, flag_of, lr_of) -> bool:
    """The apps' status(): a stack has a decision when a frame is picked, or every frame is rejected, on
    the phone; or, failing that, when you picked or rated a frame in Lightroom, or rejected every frame
    there; or when all it has left are saved merge sources and rejects. flag_of(path) is the phone's
    FLAG_OR_SOURCE_SQL or None, lr_of(path) is lr_marks()'s -1, 1 or None. A merge you have not
    decided on does not count as decided by a source you picked in Lightroom."""
    flags = [flag_of(p) for p in paths]
    if "pick" in flags or all(f == "reject" for f in flags):
        return True
    if merge_asks_raw_or_merge(paths, flag_of, lr_of):
        return False
    marks = [lr_of(p) for p in paths]
    return 1 in marks or all(m == -1 for m in marks) or all(f in ("reject", "source") for f in flags)


def guarded(fn):
    """Writes need a JSON body and the X-Culling-Bay header. A cross-site page can send neither
    without a CORS preflight, which this server never answers."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        if request.headers.get("X-Culling-Bay") != "1":
            return jsonify({"error": "missing X-Culling-Bay header"}), 403
        if not request.is_json and request.get_data():
            return jsonify({"error": "missing JSON content type"}), 403
        try:
            body = request.get_json(silent=True)
        except RecursionError:
            body = None
        if not isinstance(body, dict):
            return jsonify({"error": "a JSON object body is required"}), 400
        return fn(*a, **kw)
    return wrapper


def day_of(path: str) -> str | None:
    """'/mnt/passport/Pictures/2026/2026-10-01/DSC05036.ARW' -> '2026/2026-10-01'.
    Also maps inbox-staged merges ('.../merges/2026/2026-10-01/DSC05040-HDR.dng' -> '2026/2026-10-01')."""
    if path.startswith(LIBRARY_ROOT + "/"):
        rel = path[len(LIBRARY_ROOT) + 1:]
        return rel.rsplit("/", 1)[0] if "/" in rel else None
    marker = "/merges/"
    idx = path.find(marker)
    if idx != -1:
        rel = path[idx + len(marker):]
        return rel.rsplit("/", 1)[0] if "/" in rel else None
    return None


_YEAR_RE = re.compile(r"^\d{4}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LEGACY_FOLDERS = ("2022/PNGs",)


def is_expected_library_path(path: str) -> bool:
    """True if path is <LIBRARY_ROOT>/YYYY/YYYY-MM-DD/<file> (with matching year) or a known legacy folder."""
    if not path.startswith(LIBRARY_ROOT + "/"):
        return False
    rel = path[len(LIBRARY_ROOT) + 1:]
    parts = rel.split("/")
    if len(parts) == 3 and f"{parts[0]}/{parts[1]}" in _LEGACY_FOLDERS:
        return True
    if len(parts) != 3:
        return False
    year, folder, _ = parts
    if not (_YEAR_RE.match(year) and _DATE_RE.match(folder) and folder.startswith(year + "-")):
        return False
    return day_date(f"{year}/{folder}") is not None


def day_date(day: str) -> str | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", day.rsplit("/", 1)[-1])
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    except ValueError:
        return None


def read_known_unreadable(path: Path) -> set[str]:
    """Paths listed in known-unreadable.txt: one per line, `#` starts a comment (a whole line, or
    after a space), a missing file is an empty list."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    out = set()
    for line in text.splitlines():
        line = line.split(" #", 1)[0].strip()
        if line and not line.startswith("#"):
            out.add(line)
    return out


def tsv_row(path: str, d: dict) -> tuple[tuple[str, str], str]:
    """One cull-decisions.tsv line for a file, keyed like the plugin matches: (folder, file)."""
    p = Path(path)
    stars = str(d["stars"]) if d["flag"] == "pick" and d.get("stars") else ""
    note = TSV_SEPARATORS.sub(" ", d.get("note") or "")
    return (p.parent.name, p.name), "\t".join((p.parent.name, p.name, d["flag"], stars, note))


def failure_reason(pc, e: Exception) -> tuple[str, bool]:
    """(one line saying what went wrong, whether it is a type of failure nobody expected). An
    unreadable or unsupported file (LoadError, OSError: the NAS, a bad RAW) says enough in a
    line; anything else is a bug, and its log entry keeps the traceback. The line is plain ASCII
    with no quotes, so it can also go in the Server-Timing header."""
    text = " ".join(pc._exc_text(e).replace('"', "'").split()).encode("ascii", "replace").decode()
    return f"{type(e).__name__}: {text}"[:120], not isinstance(e, (OSError, getattr(pc, "LoadError", OSError)))


def storage_failure(e: BaseException | None) -> bool:
    """Recognize Python, LibRaw and wrapped I/O failures without treating corrupt data as I/O."""
    while e is not None:
        if isinstance(e, OSError) and e.errno in TRANSIENT_STORAGE_ERRNOS:
            return True
        if type(e).__name__ == "LibRawIOError":
            return True
        if not isinstance(e, ValueError):
            message = str(e).lower()
            if any(text in message for text in ("no such file", "input/output error", "stale file handle",
                                                "permission denied", "timed out", "host is down")):
                return True
        e = e.__cause__
    return False


def ev_table(ev: float) -> np.ndarray:
    """What an exposure shift does to each 8-bit value. (Working it out for every pixel of a
    large JPEG took over 1 GB.)"""
    lin = np.power(np.arange(256, dtype=np.float32) / 255.0, 2.2) * float(2.0 ** ev)
    return (np.power(np.clip(lin, 0.0, 1.0), 1.0 / 2.2) * 255.0).astype(np.uint8)


def shrink(frame: np.ndarray, edge: int) -> Image.Image:
    """A full decode at `edge` px, as Image.thumbnail makes it. Pillow halves (or thirds, ...) a big
    picture before the fine resize; doing that part in strips saves a copy of the whole frame, which
    is 0.2 GB for a panorama."""
    h, w = frame.shape[:2]
    scale = edge / max(w, h)
    if scale >= 1:
        return Image.fromarray(frame)
    size = max(1, round(w * scale)), max(1, round(h * scale))
    factor = max(1, int(min(w / size[0], h / size[1]) / 2))
    if factor == 1:
        return Image.fromarray(frame).resize(size, Image.LANCZOS)
    step = 256 // factor * factor
    small = np.concatenate([np.asarray(Image.fromarray(frame[y:y + step]).reduce(factor))
                            for y in range(0, h, step)])
    # the last row and column may stand for fewer pixels than the others
    return Image.fromarray(small).resize(size, Image.LANCZOS, box=(0, 0, w / factor, h / factor))


def decode_failed(pc, rowid: int, path: str | None, e: Exception):
    """Return a retryable 503 for a storage read failure, or 415 for a decode failure."""
    unavailable = storage_failure(e)
    reason, unexpected = failure_reason(pc, e)
    log.warning("decode failed for photo %s (%s): %s", rowid, Path(path).name if path else "unknown file",
                reason, exc_info=e if unexpected and not unavailable else None)
    perf.note(error=reason)
    if unavailable:
        return jsonify(error="photo storage unavailable"), 503
    return jsonify({"error": f"decode failed: {pc._exc_text(e)[:120]}"}), 415


def confirm_location_removed(response: Response) -> Response:
    response.headers["X-Culling-Bay-Location"] = "removed"
    response.headers["Cache-Control"] = "no-store"
    return response


def location_free_export(path: str, filename: str, kind: str, attachment: bool) -> Response:
    """Send a stripped JPEG or HEIF copy."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / ("photo" + Path(path).suffix.lower())
        # Copy only dates and display metadata back. Location can also be in XMP, IPTC or HEIF keys.
        subprocess.run(
            ["exiftool", "-config", "", "-all=", "-trailer:all=", "-MotionPhotoVideo=",
             "-UserData:all=", "-ItemList:all=", "-Keys:all=",
             "-QuickTime:GPS*=", "-QuickTime:Location*=",
             "-tagsFromFile", "@", "-EXIF:Orientation", "-EXIF:ColorSpace", "-ICC_Profile",
             *[f"-{tag}" for tag in EXPORT_DATE_TAGS], "-o", str(copy), path],
            capture_output=True, timeout=30, check=True)
        scanned = subprocess.run(
            ["exiftool", "-config", "", "-j", "-G1:2:4", "-s", "-a", "-ee3", str(copy)],
            capture_output=True, timeout=15, check=True)
        tags, = json.loads(scanned.stdout)
        expected = {"JPEG"} if kind == "image/jpeg" else {"HEIC", "HEIF"}
        file_type = next((value for key, value in tags.items()
                          if key.startswith("File:") and key.endswith(":FileType")), None)
        if (file_type not in expected or any(
                ":Location:" in key or LOCATION_TAG.search(key.rsplit(":", 1)[-1]) for key in tags)):
            raise ValueError("location metadata could not be removed")
        # The descriptor stays readable after the temporary copy is unlinked.
        stream = copy.open("rb")
        try:
            response = send_file(stream, mimetype=kind, as_attachment=attachment, download_name=filename,
                                 conditional=False)
            response.content_length = os.fstat(stream.fileno()).st_size
        except Exception:
            stream.close()
            raise
    return confirm_location_removed(response)


def face_square(box, width: int, height: int) -> tuple[int, int, int]:
    """(left, top, side) in pixels of the square picture of a face: its box (fractions of the upright
    photo) enlarged by FACE_PAD around its centre, and moved inside the photo if it would stick out."""
    x0, y0, x1, y1 = box
    side = max(8.0, min(max((x1 - x0) * width, (y1 - y0) * height) * FACE_PAD, width, height))
    left = min(max((x0 + x1) / 2 * width - side / 2, 0.0), width - side)
    top = min(max((y0 + y1) / 2 * height - side / 2, 0.0), height - side)
    return round(left), round(top), round(side)


def make_blueprint(*, db_ro, anno, pc, cache_dir: Path, static_dir: Path, state_dir: Path,
                   inbox: Path = INBOX, check_mount: bool = True, ingest_log: Path = INGEST_LOG,
                   known_unreadable: Path = KNOWN_UNREADABLE, ollama_url: str = OLLAMA_URL, ios_dir: Path | None = None,
                   raw_decoder=None, region_decoder=None, backup_status: Path | None = None,
                   prime_search: bool = False, people_refresh_s: float = people.REFRESH_S,
                   people_feed_s: float | None = None, ingest_timer_status=None,
                   receipt_poll_s: float | None = None,
                   library_folders: lightroom_sync.Folders | None = None) -> Blueprint:
    """db_ro/anno: the server's connection helpers. pc: the photo_cull module (image loading).
    state_dir: where derived per-day data is cached (trial_out/mobile). inbox: where Send writes
    cull-decisions.tsv and the plugin leaves receipts; check_mount refuses to write unless it is
    the narrow AICullInbox mount (tests turn it off and pass a temp dir). known_unreadable: the
    list of originals pipeline-health stops reporting as unreadable. raw_decoder(path) ->
    PIL image replaces the rawpy decode (tests pass a fast fake); region_decoder(path, x, y, w, h)
    -> (image, box) replaces region_decode.decode_region for the offline crops. backup_status: the file
    ops/backup.sh writes after each run, read by the pipeline-health alerts (default: next to the DB).
    prime_search: after the search index is built, also load CLIP's text half and the caption model
    in Ollama, and build the People index (the server turns it on; tests leave it off, so they don't load
    a 250 MB model each). people_refresh_s: how often the People index looks for a new grouping run.
    people_feed_s: write the inbox's people.tsv for the Lightroom plug-in this many seconds after the last change
    to who is in which photo (and once at start); None writes none, as the tests want. The writer is on the
    blueprint as `bp.people_feed`. receipt_poll_s enables the report worker at that interval. library_folders: which
    originals are still on the NAS (default: the library itself, or nothing when check_mount is off)."""
    bp = Blueprint("mobile", __name__, url_prefix="/m")

    @bp.url_value_preprocessor
    def check_route_ids(endpoint, values):
        if values and any(type(value) is int and not sqlite_int(value) for value in values.values()):
            abort(400, description="database id is out of range")

    @bp.errorhandler(400)
    def invalid_request(error):
        return jsonify(error=error.description), 400

    @bp.errorhandler(InboxUnavailable)
    def retry_inbox(error):
        log.warning("Lightroom inbox update failed: %s", error.__cause__)
        return jsonify(error="Lightroom inbox unavailable; try again"), 503

    @bp.errorhandler(sqlite3.OperationalError)
    def database_error(error):
        code = getattr(error, "sqlite_errorcode", 0) & 0xff
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return jsonify(error="Database busy; try again"), 503
        log.error("Culling Bay database operation failed", exc_info=error)
        return jsonify(error="internal server error"), 500

    ios_dir = (ios_dir if ios_dir is not None else state_dir.parent / "ios").resolve()
    backup_status = backup_status if backup_status is not None else state_dir.parent / "backup-status.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    pano_file = state_dir / "pano.json"
    pano_lock = threading.Lock()
    practice_file = state_dir / "practice.json"
    practice_cache = {"stamp": object(), "items": [], "error": None}
    practice_lock = threading.Lock()
    lock = threading.Lock()
    days_lock = threading.Lock()
    days_build_lock = threading.Lock()
    days_snapshot = None
    days_key = None
    days_checked = 0.0
    days_rebuilding = False
    gps_health_lock = threading.Lock()
    gps_health_cache = {"stamp": None, "at": 0.0, "body": None}
    pipeline_health_lock = threading.Lock()
    pipeline_health_cache = {"stamp": None, "at": 0.0, "body": None}
    sync_summary_lock = threading.Lock()
    sync_summary_cache = {"stamp": None, "at": 0.0, "body": None}
    opened_days = collections.OrderedDict()
    opened_days_lock = threading.Lock()
    precull_by_day = collections.OrderedDict()
    memory = decode_memory.DecodeMemory()             # what full decodes and Auto renders may take in all
    full_cache: dict[str, np.ndarray] = {}           # path -> full-resolution decode, oldest first
    full_lock = threading.Lock()
    decode_slots = threading.Semaphore(DECODES_AT_ONCE)
    offline_slots = threading.Semaphore(2)            # the phone saving days for offline: two at a time
    export_slots = threading.Semaphore(EXPORTS_AT_ONCE)
    decoding: dict[str, threading.Event] = {}         # path -> set when its decode has finished
    ahead: set[str] = set()                           # decoded in the background, not yet used
    warm_pending: collections.deque[str] = collections.deque(maxlen=WARM_QUEUE)
    warm_cond = threading.Condition()
    if library_folders is None and check_mount:       # tests have no library on disk
        library_folders = lightroom_sync.Folders(LIBRARY_ROOT)

    def fake_raw(path: Path, ev: float) -> np.ndarray:
        if abs(ev) >= 0.05:
            try:
                return np.asarray(raw_decoder(path, ev=ev))
            except TypeError:
                pass
        return np.asarray(raw_decoder(path))

    @contextlib.contextmanager
    def decoded(src: Path, ev: float = 0.0, background: bool = False):
        """A photo's whole frame, upright, as an 8-bit RGB array. The memory its decode reserved is
        held until the block ends, so a caller that keeps the frame can have it counted first."""
        with contextlib.ExitStack() as held:
            if src.suffix.lower() not in stacks.RAW_EXTENSIONS:
                im = held.enter_context(Image.open(src))
                with perf.stage("decode_wait"):
                    held.enter_context(memory.reserve(im.width * im.height * decode_memory.OPENED, background))
                with perf.stage("full_decode"):
                    upright = ImageOps.exif_transpose(im).convert("RGB")
                    im.close()
                    frame = np.asarray(upright)
                    del upright
                    if abs(ev) >= 0.05:
                        frame = ev_table(ev)[frame]
            elif raw_decoder is not None:
                with perf.stage("full_decode"):
                    frame = fake_raw(src, ev)
            elif (cost := raw_render.merge_cost(src)) is not None:     # LibRaw can't read these
                with perf.stage("decode_wait"):
                    held.enter_context(memory.reserve(cost, background))
                with perf.stage("full_decode"):
                    frame = raw_render.develop_merge(src, ev)
            else:
                import rawpy
                raw = held.enter_context(rawpy.imread(str(src)))
                with perf.stage("decode_wait"):
                    held.enter_context(memory.reserve(
                        decode_memory.raw_cost(src, raw_render.pixels(raw)), background))
                with perf.stage("full_decode"):
                    frame = raw_render.develop(raw, ev)
                raw.close()                            # LibRaw's own copies go before the frame is used
            yield frame

    people_index = people.PeopleIndex(db_ro=db_ro, anno=anno, pc=pc, refresh_s=people_refresh_s)
    finder = search.Search(db_ro=db_ro, pc=pc, day_of=day_of, day_date=day_date, ollama_url=ollama_url,
                           library_root=LIBRARY_ROOT, people=people_index.name_photos)

    def warm_search():   # the first search would otherwise wait a few seconds for the vectors to load
        try:
            finder.index()
            if prime_search:
                finder.prime()
        except Exception:  # noqa: BLE001 - a search will try again, and report what is wrong
            pass
    threading.Thread(target=warm_search, daemon=True, name="search-warm-up").start()
    if prime_search:
        threading.Thread(target=people_index.warm, daemon=True, name="people-warm-up").start()

    def offline_decode(path: str) -> np.ndarray:
        """A full decode for the phone's offline copy of a day (`keep=0` on a crop): one at a
        time beside the decodes someone is waiting for, and not kept, so saving a day doesn't
        push your recent 1:1s out of the cache. A frame already in memory is used as it is."""
        with full_lock:
            frame = full_cache.get(path)
        if frame is not None:
            perf.note(decode_cache="hit")
            return frame
        perf.note(decode_cache="offline", ext=Path(path).suffix.lower())
        with perf.stage("decode_wait"):
            offline_slots.acquire()
        try:
            with decoded(Path(path)) as frame:
                return frame
        finally:
            offline_slots.release()

    def drop_frame(key: str, frame: np.ndarray) -> None:
        with full_lock:
            if full_cache.get(key) is frame:          # not one decoded again since
                del full_cache[key]
                ahead.discard(key)

    def full_decode(path: str, background: bool = False, ev: float = 0.0) -> np.ndarray:
        """The whole frame at full resolution, upright, as an RGB array. RAWs go through a full rawpy decode
        (about 2.5 s for a 42 MP ARW); anything else is opened directly. One decode per photo
        at a time: a request for a photo already being decoded (often decode-ahead's) waits for
        that decode instead of starting another. background: a decode-ahead, which neither
        records timings nor uses the slots kept for decodes someone is waiting for."""
        ev_key = 0.0 if abs(ev) < 0.05 else round(max(-2.0, min(3.0, float(ev))), 1)
        cache_key = path if ev_key == 0.0 else f"{path}@ev={ev_key:+.1f}"
        if path.lower().endswith("-pano.dng"):
            cache_key += "@" + str(os.stat(path).st_mtime_ns)
        waited = False
        while True:
            with full_lock:
                frame = full_cache.pop(cache_key, None)
                if frame is not None:
                    full_cache[cache_key] = frame     # most recently used goes last
                    memory.touch(cache_key)
                    if not background:
                        # hit: decoded for an earlier request; ahead: decode-ahead had it ready;
                        # ahead-wait: decode-ahead was still running and this waited for it.
                        first_use = cache_key in ahead
                        ahead.discard(cache_key)
                        perf.note(decode_cache=("ahead-wait" if waited else "ahead") if first_use else "hit")
                    return frame
                running = decoding.get(cache_key)
                if running is None:
                    decoding[cache_key] = done = threading.Event()
                    break
            if background:
                return None                           # someone else is decoding it already
            with perf.stage("decode_wait"):           # decode-ahead (or another request) is on it
                running.wait(timeout=60)
            waited = True                             # then take it from the cache, or decode it
        try:
            if not background:
                perf.note(decode_cache="miss", ext=Path(path).suffix.lower())
                with perf.stage("decode_wait"):       # queued behind other full decodes
                    decode_slots.acquire()
            try:
                with decoded(Path(path), ev_key, background) as frame:
                    with full_lock:
                        full_cache[cache_key] = frame
                        if background:
                            ahead.add(cache_key)
                        while len(full_cache) > FULL_CACHE_FRAMES:
                            oldest = next(iter(full_cache))
                            del full_cache[oldest]
                            ahead.discard(oldest)
                            memory.forget(oldest)
                    memory.keep(cache_key, frame.nbytes, functools.partial(drop_frame, cache_key, frame))
            finally:
                if not background:
                    decode_slots.release()
            return frame
        finally:
            with full_lock:
                decoding.pop(cache_key, None)
            done.set()

    def warm_decode(path: str) -> None:
        """Decode-ahead: a RAW's picture was just asked for (a card shown or pre-fetched, a
        photo in the viewer), so its 1:1 check or HD zoom is likely next. Queue a background
        decode unless it is cached, running or queued already."""
        if Path(path).suffix.lower() not in stacks.RAW_EXTENSIONS:
            return
        with full_lock:
            if path in full_cache or path in decoding:
                return
        with warm_cond:
            if path in warm_pending:
                return
            warm_pending.append(path)                 # a full queue drops its oldest request
            warm_cond.notify()

    def warm_worker() -> None:
        while True:
            with warm_cond:
                while not warm_pending:
                    warm_cond.wait()
                path = warm_pending.popleft()
            try:
                full_decode(path, background=True)
            except Exception as e:  # noqa: BLE001 - a failed decode-ahead is retried when asked for
                reason, unexpected = failure_reason(pc, e)
                log.warning("decode-ahead failed for %s: %s", Path(path).name, reason,
                            exc_info=e if unexpected else None)

    for _ in range(WARM_WORKERS):
        threading.Thread(target=warm_worker, daemon=True, name="decode-ahead").start()

    def anno_db() -> sqlite3.Connection:
        con = anno()
        try:
            con.executescript(SCHEMA)
            migrations = (("cull_days", "cursor_path"), ("cull_decisions", "send_version"),
                          ("cull_receipts", "signature"), ("cull_receipts", "phone_report_at"),
                          ("lr_state", "report_at"), ("lr_state", "gone_at"))
            for table, column in migrations:
                pragma = f"PRAGMA table_info({table})"
                if column not in {r["name"] for r in con.execute(pragma)}:
                    # Recheck under a database write lock in case another request migrated first.
                    with con:
                        con.execute("BEGIN IMMEDIATE")
                        if column not in {r["name"] for r in con.execute(pragma)}:
                            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        except Exception:
            con.close()
            raise
        return con

    def load_practice_file() -> tuple[list[dict], str | None]:
        """Read the hand-maintained challenge list again whenever practice.json changes."""
        try:
            st = practice_file.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        except OSError:
            stamp = ("unreadable",)
        with practice_lock:
            if stamp == practice_cache["stamp"]:
                return practice_cache["items"], practice_cache["error"]
            items, error = [], None
            if stamp == ("unreadable",):
                error = "practice.json could not be read"
            elif stamp is not None:
                try:
                    data = json.loads(practice_file.read_text(encoding="utf-8"))
                    raw = data.get("challenges") if isinstance(data, dict) else None
                    if not isinstance(raw, list):
                        raise ValueError("challenges must be a list")
                    seen = set()
                    for i, item in enumerate(raw):
                        if not isinstance(item, dict):
                            raise ValueError("challenge must be an object")
                        cid = item.get("id")
                        if not isinstance(cid, str) or not cid.strip() or len(cid) > 200 or cid in seen:
                            raise ValueError("challenge id is missing, invalid, or repeated")
                        seen.add(cid)
                        if not isinstance(item.get("path"), str) or not item["path"]:
                            raise ValueError("challenge path is missing")
                        for key in ("title", "aim", "why", "picked_by", "added"):
                            if not isinstance(item.get(key), str):
                                raise ValueError(f"challenge {key} must be a string")
                        if item.get("mode") not in ("phone", "mac"):
                            raise ValueError("challenge mode must be phone or mac")
                        if item.get("level") not in ("easy", "medium", "hard"):
                            raise ValueError("challenge level must be easy, medium, or hard")
                        if not isinstance(item.get("minutes"), int) or isinstance(item.get("minutes"), bool) or item["minutes"] < 1:
                            raise ValueError("challenge minutes must be a positive integer")
                        for key in ("tools", "hints"):
                            if key == "tools" and key not in item:
                                raise ValueError("challenge tools are missing")
                            values = item.get(key, [])
                            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                                raise ValueError(f"challenge {key} must be a list of strings")
                        for key, kind in (("needs_desktop", bool), ("desktop_reason", str), ("companion_of", str)):
                            if key in item and not isinstance(item[key], kind):
                                raise ValueError(f"challenge {key} must be a {kind.__name__}")
                        # Whether the photo is already in Lightroom on the phone, read once from Classic's
                        # catalog when the challenge was written (passive: nothing keeps it current).
                        if "lightroom" in item:
                            lr = item["lightroom"]
                            if not isinstance(lr, dict):
                                raise ValueError("challenge lightroom must be an object")
                            albums = lr.get("albums")
                            if not isinstance(albums, list) or any(not isinstance(a, str) for a in albums):
                                raise ValueError("lightroom albums must be a list of strings")
                            if lr.get("find_in") is not None and lr["find_in"] not in albums:
                                raise ValueError("lightroom find_in must be one of its albums")
                            if not isinstance(lr.get("edited"), bool) or not isinstance(lr.get("checked"), str):
                                raise ValueError("lightroom edited must be true or false and checked a date")
                            if lr.get("captured") is not None and not isinstance(lr["captured"], str):
                                raise ValueError("lightroom captured must be a string")
                        items.append(dict(item))
                    # A companion names a Needs Desktop challenge in this file, which is not itself a companion.
                    by_id = {i["id"]: i for i in items}
                    for item in items:
                        if "companion_of" not in item:
                            continue
                        parent = by_id.get(item["companion_of"])
                        if parent is None or parent.get("needs_desktop") is not True or "companion_of" in parent:
                            raise ValueError("companion_of must name a Needs Desktop challenge")
                        if item.get("needs_desktop") is True:
                            raise ValueError("a companion cannot need the desktop")
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError, AttributeError) as e:
                    # Do not include file content or paths in this message.
                    error = "practice.json is malformed" if not isinstance(e, OSError) else "practice.json could not be read"
                    items = []
            practice_cache.update(stamp=stamp, items=items, error=error)
            return items, error

    # ---------------------------------------------------------------- merges moved into the library
    # A merged DNG is culled while it is staged in the inbox. Lightroom then moves the file into
    # the shoot folder, where it is indexed as a new row. Decisions are kept by path, so they
    # have to follow it. LIBRARY_COPY is that new path.
    LIBRARY_COPY = "COALESCE(NULLIF(m.final_path, ''), m.folder || '/' || m.output_file)"
    IMPORTED = (f"EXISTS (SELECT 1 FROM images i WHERE i.path={LIBRARY_COPY} AND i.status='ok' "
                "AND i.path IS NOT m.staged_path)")
    carried_actions: set[str] = set()       # staged paths whose undo history has been moved

    def imported_merges() -> dict[str, str]:
        """{staged path: library path} for merges whose library copy is indexed."""
        with contextlib.closing(db_ro()) as con:
            try:
                return {r["staged_path"]: r["library"] for r in con.execute(
                    f"SELECT m.staged_path, {LIBRARY_COPY} library FROM merges m "
                    f"WHERE m.status='ok' AND m.staged_path IS NOT NULL AND {IMPORTED}")}
            except sqlite3.OperationalError:       # no merges table yet
                return {}

    def carry_decisions() -> None:
        """Move decisions, Lightroom state, the cursor and undo history from a merge's staged path
        to its library path. Safe to repeat: with nothing left at a staged path it writes nothing."""
        moves = imported_merges()
        if not moves:
            return
        staged = json.dumps(list(moves))
        inside = "IN (SELECT value FROM json_each(?))"
        with lock, contextlib.closing(anno_db()) as con:
            old = [(table, column, newest, r[0])
                   for table, column, newest in (("cull_decisions", "path", "decided_at"),
                                                 ("lr_state", "path", "COALESCE(report_at, seen_at)"),
                                                 ("cull_days", "cursor_path", None))
                   for r in con.execute(f"SELECT {column} FROM {table} WHERE {column} {inside}", (staged,))]
            uncarried = moves.keys() - carried_actions
            if not old and not uncarried:
                return
            with con:
                con.execute("BEGIN IMMEDIATE")
                for table, column, newest, path in old:
                    if newest:      # both paths have a row: the newer one is what was meant last
                        both = con.execute(f"SELECT path FROM {table} WHERE path IN (?, ?) "
                                           f"ORDER BY {newest} DESC, path=? DESC",
                                           (path, moves[path], moves[path])).fetchall()
                        for r in both[1:]:
                            con.execute(f"DELETE FROM {table} WHERE path=?", (r["path"],))
                    con.execute(f"UPDATE {table} SET {column}=? WHERE {column}=?", (moves[path], path))
                for a in con.execute("SELECT action_id, before FROM cull_actions WHERE undone=0 AND EXISTS "
                                     f"(SELECT 1 FROM json_each(before) WHERE key {inside})", (staged,)).fetchall():
                    before = {moves.get(p, p): dict(row, path=moves.get(p, p)) if row else row
                              for p, row in json.loads(a["before"]).items()}
                    con.execute("UPDATE cull_actions SET before=? WHERE action_id=?",
                                (json.dumps(before), a["action_id"]))
            carried_actions.update(moves)

    # ---------------------------------------------------------------- stacks
    def mark_copies(rows: list[dict]) -> list[dict]:
        """Say which of a RAW's identical copies Lightroom has, for stacks.raw_copies. Only those rows are
        marked: an opened day is grouped again when its rows change."""
        groups = stacks.raw_copy_groups(rows)
        if groups:
            with contextlib.closing(anno_db()) as con:
                held = lr_paths(con)
            for r in (r for g in groups for r in g):
                r["in_lr"] = r["path"] in held
        return rows

    def library_rows():
        con = db_ro()
        try:
            rows = [dict(r) for r in con.execute(f"SELECT {ROW_COLS} FROM images WHERE status='ok'")]
        finally:
            con.close()
        by_day: dict[str, list[dict]] = {}
        for r in mark_copies(rows):
            d = day_of(r["path"])
            if d:
                by_day.setdefault(d, []).append(r)
        return by_day

    def library_photos() -> dict[str, list[list[str]]]:
        """Each day's photos as the files that are one photo (lightroom_sync.photo_groups)."""
        with contextlib.closing(db_ro()) as con:
            return lightroom_sync.photo_groups(
                (tuple(r) for r in con.execute("SELECT path, capture_ts, size, phash FROM images WHERE status='ok'")),
                LIBRARY_ROOT)

    def day_summaries() -> dict[str, str]:
        """{shoot folder path: two-line summary} from photo_cull.py daysum; empty before it runs."""
        con = db_ro()
        try:
            return {r["folder"]: r["summary"] for r in con.execute("SELECT folder, summary FROM day_summaries")}
        except sqlite3.OperationalError:
            return {}
        finally:
            con.close()

    def day_merges(day: str) -> dict[tuple[str, str], dict]:
        """Recorded merges for a shoot folder, keyed by (kind, source_key)."""
        con = db_ro()
        try:
            folder = f"{LIBRARY_ROOT}/{day}"
            rows = con.execute(
                f"SELECT m.*, CASE WHEN {IMPORTED} THEN {LIBRARY_COPY} END library FROM merges m "
                "WHERE folder=? AND status='ok' ORDER BY created_at DESC, id DESC",
                (folder,),
            ).fetchall()
            current = {}
            seen = set()
            for r in rows:
                # A re-detected sweep may share the last frame and filename with an older merge.
                if r["kind"] == "pano":
                    if r["output_file"] in seen:
                        continue
                    seen.add(r["output_file"])
                current[r["kind"], r["source_key"]] = dict(r, final_path=r["library"] or r["final_path"])
            return current
        except sqlite3.OperationalError:
            return {}
        finally:
            con.close()

    def staged_merge_paths(day: str) -> set[str]:
        """Inbox-staged merged DNG paths belonging to `day` (not yet moved into Pictures)."""
        con = db_ro()
        try:
            return {r["staged_path"] for r in con.execute(
                "SELECT staged_path FROM merges WHERE folder=? AND status='ok' "
                "AND staged_path IS NOT NULL AND (final_path IS NULL OR final_path='')",
                (f"{LIBRARY_ROOT}/{day}",),
            )}
        except sqlite3.OperationalError:
            return set()
        finally:
            con.close()

    def day_rows(day: str) -> list[dict]:
        con = db_ro()
        try:
            prefix = f"{LIBRARY_ROOT}/{day}/"
            rows = [dict(r) for r in con.execute(
                f"SELECT {ROW_COLS} FROM images WHERE status='ok' AND path >= ? AND path < ?",
                (prefix, prefix[:-1] + "0"))]   # '0' sorts right after '/': exactly this folder's subtree
            # Also include inbox-staged merged DNGs belonging to this folder (not yet moved to Pictures).
            # Between the move and the end of ingest both rows exist: show the library one.
            try:
                staged = [r["staged_path"] for r in con.execute(
                    "SELECT staged_path FROM merges m WHERE folder=? AND status='ok' "
                    f"AND staged_path IS NOT NULL AND (final_path IS NULL OR final_path='') AND NOT {IMPORTED}",
                    (f"{LIBRARY_ROOT}/{day}",),
                )]
            except sqlite3.OperationalError:
                staged = []
            if staged:
                have = {r["path"] for r in rows}
                extra = [p for p in staged if p not in have]
                if extra:
                    q = ",".join("?" * len(extra))
                    rows.extend(dict(r) for r in con.execute(
                        f"SELECT {ROW_COLS} FROM images WHERE status='ok' AND path IN ({q})", extra))
        finally:
            con.close()
        folder_prefix = f"{LIBRARY_ROOT}/{day}/"
        return mark_copies([r for r in rows if (day_of(r["path"]) == day if r["path"].startswith(LIBRARY_ROOT + "/")
                                                else True)])

    def known_day(con, day: str) -> bool:
        """Accept library days or retained phone state, without building stacks."""
        if con.execute("SELECT 1 FROM cull_days WHERE day=?", (day,)).fetchone() or con.execute(
                "SELECT 1 FROM cull_decisions WHERE day=? LIMIT 1", (day,)).fetchone():
            return True
        library = db_ro()
        try:
            prefix = f"{LIBRARY_ROOT}/{day}/"
            # Unary + keeps SQLite on the path index instead of scanning the status index.
            return library.execute(
                "SELECT 1 FROM images WHERE +status='ok' AND path >= ? AND path < ? "
                "AND instr(substr(path, ?), '/')=0 LIMIT 1",
                (prefix, prefix[:-1] + "0", len(prefix) + 1)).fetchone() is not None
        finally:
            library.close()

    def load_pano() -> dict:
        try:
            data = json.loads(pano_file.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        if data.get("version") == 3:
            results = data.get("results")
            return results if isinstance(results, dict) else {}
        if data.get("version") == 2:
            # v2 caches used pano_confirmed without peak filtering and only checked [:8].
            return {}
        # Legacy unversioned caches also stored False when a source was unavailable.
        return {key: value for key, value in data.items() if value is True}

    # Panoramas shot press by press: stacks.merge_press_sweeps measures each pair of neighbouring
    # presses once, from the 320 px thumbnails this PC keeps (no NAS read), and the result is kept
    # by the pair's ids in pano_steps.json, so building a day's stacks again only looks them up.
    sweep_file = state_dir / "pano_steps.json"
    sweep_lock = threading.Lock()
    sweep = {"steps": None, "dirty": False}

    def sweep_steps() -> dict:
        if sweep["steps"] is None:
            try:
                data = json.loads(sweep_file.read_text())
                sweep["steps"] = data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                sweep["steps"] = {}
        return sweep["steps"]

    def thumb_grey(path: str):
        try:
            with Image.open(previews.preview_path(cache_dir, path, IMG_EDGE["thumb"])) as im:
                return np.asarray(im.convert("L"), np.float32)
        except (OSError, ValueError):
            return None

    def measure_step(a: dict, b: dict):
        """stacks.phase_step for two neighbouring presses. None when a thumbnail is not made yet
        (not kept, so it is tried again next time) or the two differ in shape (kept)."""
        key = f"{a['rowid']},{b['rowid']}"
        with sweep_lock:
            steps = sweep_steps()
            if key in steps:
                return tuple(steps[key]) if steps[key] else None
        ga, gb = thumb_grey(a["path"]), thumb_grey(b["path"])
        if ga is None or gb is None:
            return None
        step = stacks.phase_step(ga, gb) if ga.shape == gb.shape else None
        with sweep_lock:
            sweep_steps()[key] = [round(v, 5) for v in step] if step else None
            sweep["dirty"] = True
        return step

    def save_sweeps() -> None:
        with sweep_lock:
            if not sweep["dirty"]:
                return
            tmp = sweep_file.with_name(f"{sweep_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(json.dumps(sweep["steps"]))
                tmp.replace(sweep_file)
                sweep["dirty"] = False
            except OSError:
                log.warning("could not save %s", sweep_file.name, exc_info=True)

    def day_stacks_of(rows: list[dict]) -> list[dict]:
        """A day's stacks, with panoramas shot press by press joined into one stack each."""
        return stacks.build_stacks(rows, measure=measure_step)

    def file_stamp(path: Path):
        try:
            st = path.stat()
            return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        except FileNotFoundError:
            return None

    def small_file_sig(path: Path, limit: int = 65536):
        st = file_stamp(path)
        if st is None or st[1] > limit:
            return st
        try:
            return (st[0], path.read_bytes())
        except OSError:
            return st

    def db_stamp():
        with contextlib.closing(db_ro()) as con:
            filename = con.execute("PRAGMA database_list").fetchone()[2]
        if not filename:   # an in-memory library has no filesystem change signal
            return object()
        return (file_stamp(Path(filename)), file_stamp(Path(filename + "-wal")))

    def library_stamp():
        # The indexer can commit to the WAL or replace the database. New thumbnails
        # in the preview directory can also change the panorama grouping.
        stamp = db_stamp()
        if not isinstance(stamp, tuple):
            return stamp
        return (*stamp, file_stamp(cache_dir))

    def opened_day_stacks(day, rows):
        # An opened day's input is already in hand. Keep only recently viewed days.
        # The response decorates frames with fresh decisions and removes private paths.
        previews_key = file_stamp(cache_dir)
        with opened_days_lock:
            entry = opened_days.get(day)
        if entry is None or entry[0] != rows or entry[1] != previews_key:
            # Grouping a big day is slow: a decide or an Undo wants this lock too, so it is not held for it.
            entry = list(rows), previews_key, day_stacks_of(rows)
        with opened_days_lock:
            opened_days[day] = entry
            opened_days.move_to_end(day)
            if len(opened_days) > 8:
                opened_days.popitem(last=False)
            return [dict(stack, frames=[dict(frame) for frame in stack["frames"]]) for stack in entry[2]]

    def grey(path: str):
        im = pc.load_source(Path(path)).convert("L")
        im.thumbnail((256, 256))
        return im

    def confirm_panos(day_stacks: list[dict]) -> None:
        """Pixel check for phash candidates, cached by the burst's frame ids."""
        todo = [s for s in day_stacks if s["pano_candidate"]]
        if not todo:
            return
        with pano_lock:
            known = load_pano()
            changed = False
            for s in todo:
                key = ",".join(str(f["id"]) for f in s["frames"])
                if key not in known:
                    try:
                        greys = [thumb_grey(f["path"]) for f in s["frames"]]
                        if any(g is None for g in greys):
                            ims = [grey(f["path"]) for f in s["frames"]]
                            same = len({im.size for im in ims}) == 1
                            arrs = [np.asarray(im, dtype=float) for im in ims]
                        else:
                            same = len({g.shape for g in greys}) == 1
                            arrs = [g.astype(float) for g in greys]
                        known[key] = bool(same and stacks.pano_confirmed(arrs))
                    except Exception:  # an incomplete check can be tried on the next open
                        continue
                    changed = True
                if known[key]:
                    s["kind"] = "pano"
            if changed:
                tmp = pano_file.with_name(f"{pano_file.name}.{uuid.uuid4().hex}.tmp")
                try:
                    tmp.write_text(json.dumps({"version": 3, "results": known}))
                    tmp.replace(pano_file)
                except OSError:
                    log.warning("could not save %s", pano_file.name, exc_info=True)
                finally:
                    with contextlib.suppress(OSError):
                        tmp.unlink(missing_ok=True)

    # ---------------------------------------------------------------- Lightroom round trip
    def inbox_problem() -> str | None:
        if not check_mount:
            return None
        if not os.path.ismount(inbox):
            return f"{inbox} is not mounted"
        with open("/proc/mounts") as fh:
            if not any(line.split()[:2] == [INBOX_SOURCE, str(inbox)] for line in fh):
                return f"{inbox} is not mounted from {INBOX_SOURCE}"
        return None

    if people_feed_s is not None:
        feed = people.PeopleFeed(people_index, inbox, problem=inbox_problem, debounce_s=people_feed_s)
        people_index.on_change = feed.touch
        feed.touch()                      # the start-up write: what a restart or a wiped inbox needs
        bp.people_feed = feed

    @contextlib.contextmanager
    def inbox_write_lock():
        """Serialize changes to the shared inbox through the caller's database commit."""
        with contextlib.ExitStack() as stack:
            try:
                lk = stack.enter_context((state_dir / "decisions.lock").open("w"))
                fcntl.flock(lk, fcntl.LOCK_EX)
            except OSError as e:
                raise InboxUnavailable from e
            yield

    @contextlib.contextmanager
    def decide_lock(paths):
        with lock:
            marks = ",".join("?" for _ in paths)
            with contextlib.closing(anno_db()) as con:
                queued = con.execute(f"SELECT 1 FROM cull_decisions WHERE state='queued' "
                                     f"AND path IN ({marks}) LIMIT 1", tuple(paths)).fetchone()
            if queued is None:
                yield
                return
        with inbox_write_lock(), lock:
            yield

    def read_inbox(target: Path) -> tuple[dict, dict]:
        try:
            with target.open(encoding="utf-8", newline="") as stream:
                lines = stream.read().split("\n")
        except FileNotFoundError:  # Lightroom may have just archived the file.
            lines = []
        rows, versions = {}, {}
        for line in lines:
            line = line.removesuffix("\r")
            parts = line.split("\t", 4)
            if len(parts) >= 4 and parts[0] == "#version":
                versions[tuple(parts[1:3])] = parts[3]
            elif line and not line.startswith("#") and len(parts) >= 2:
                if len(parts) == 5:
                    parts[4] = TSV_SEPARATORS.sub(" ", parts[4])
                rows[tuple(parts[:2])] = "\t".join(parts)
        return rows, versions

    def replace_inbox(target: Path, rows: dict, versions: dict) -> None:
        tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("x", encoding="utf-8") as fh:
                fh.write(DECISIONS_HEADER + "\n")
                for key, row in rows.items():
                    if key in versions:
                        fh.write("\t".join(("#version", *key, versions[key])) + "\n")
                    fh.write(row + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)

    def write_rows(lines: dict, new_versions: dict) -> None:
        """Merge into cull-decisions.tsv under the caller's inbox write lock."""
        target = inbox / DECISIONS_FILE
        try:
            rows, versions = read_inbox(target)
            rows.update(lines)
            for key in lines:
                versions.pop(key, None)
            versions.update(new_versions)
            replace_inbox(target, rows, versions)
        except (OSError, UnicodeError) as e:
            raise InboxUnavailable from e

    def remove_rows(keys: set) -> int:
        """Remove matching rows under the caller's inbox write lock."""
        target = inbox / DECISIONS_FILE
        try:
            rows, versions = read_inbox(target)
            kept = {key: row for key, row in rows.items() if key not in keys}
            if len(kept) == len(rows):
                return 0
            if kept:
                replace_inbox(target, kept, versions)
            else:
                target.unlink(missing_ok=True)
            return len(rows) - len(kept)
        except (OSError, UnicodeError) as e:
            raise InboxUnavailable from e

    def partner_paths(day: str) -> dict[str, list[str]]:
        return {f["path"]: [p["path"] for p in f["partners"]] for f in stacks.pair_frames(day_rows(day))}

    def withdraw_queued(day: str, decisions: list[dict]) -> int:
        """Withdraw queued paths and their partners. Caller checks the inbox before any changes."""
        queued = [d["path"] for d in decisions if d["state"] == "queued"]
        if not queued:
            return 0
        partners = partner_paths(day)
        return remove_rows({(Path(p).parent.name, Path(p).name)
                            for q in queued for p in [q] + partners.get(q, [])})

    def decision_rows(decisions: list[dict]) -> tuple[dict, dict]:
        lines, versions, partners_by_day = {}, {}, {}
        for d in decisions:
            if d["day"] not in partners_by_day:
                partners_by_day[d["day"]] = partner_paths(d["day"])
            partners = partners_by_day[d["day"]]
            for p in [d["path"]] + partners.get(d["path"], []):
                key, line = tsv_row(p, d)
                lines[key] = line
                if d["send_version"] is not None:
                    versions[key] = d["send_version"]
        return lines, versions

    def queue_decisions(con, decisions: list[dict], *, restore: bool = False) -> int:
        """Write decisions (and their pair partners) and mark this version queued."""
        queued = [dict(d, send_version=(d.get("send_version") if restore else None) or uuid.uuid4().hex)
                  for d in decisions]
        lines, versions = decision_rows(queued)
        write_rows(lines, versions)
        at = now_iso()
        con.executemany("UPDATE cull_decisions SET state='queued', sent_at=?, send_version=? WHERE path=?",
                        [(at, d["send_version"], d["path"]) for d in queued])
        return len(lines)

    def library_keys() -> dict[tuple, str]:
        """(shoot folder, file name) -> library path: how the plugin's rows map back to files."""
        con = db_ro()
        try:
            # A merge can be indexed both staged and in the library: the library path wins.
            return {(Path(r["path"]).parent.name, r["filename"]): r["path"]
                    for r in con.execute("SELECT path, filename FROM images ORDER BY path LIKE ? || '/%'",
                                         (LIBRARY_ROOT,))}
        finally:
            con.close()

    receipt_scan_lock = threading.Lock()
    report_observations = {}
    report_read_errors = {}

    def report_signature(p: Path) -> str:
        info = p.stat()
        return f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_ino}"

    def parse_catalog(text: str, by_key: dict) -> list:
        """Prepare local database rows before taking the cull lock."""
        rows = []
        for line in text.split("\n")[1:]:
            if not line or line.startswith("#"):
                continue
            folder, file, pick, rating, flag_by, stars_by = line.rstrip("\r").split("\t")
            pick, rating = int(pick), int(rating)
            if pick not in (-1, 0, 1) or not 0 <= rating <= 5:
                raise ValueError("Invalid Lightroom catalog flag or rating")
            lib = by_key.get((folder, file))
            day = day_of(lib) if lib else None
            if day:
                rows.append((lib, day, pick, rating, flag_by, stars_by))
        return rows

    def note_gone(con, content: list, stamp: datetime, held: int) -> None:
        """Mark the photos a full catalog report no longer lists. A quick sync reports only the shoots it
        touched, so a report far smaller than what Lightroom held says nothing about the rest."""
        if not held or len(content) < FULL_REPORT_SHARE * held:
            return
        con.execute("UPDATE lr_state SET gone_at=? WHERE gone_at IS NULL AND COALESCE(report_at, '') < ? "
                    "AND path NOT IN (SELECT value FROM json_each(?))",
                    (now_iso(), stamp.isoformat(), json.dumps([row[0] for row in content])))

    def parse_receipt(text: str) -> tuple[dict, int, bool, dict]:
        outcomes, not_added = {}, {}
        lines = [line for line in text.split("\n")[1:] if line and not line.startswith("#")]
        for line in lines:
            parts = line.rstrip("\r").split("\t")
            if len(parts) not in (3, 4, 5) or not all(parts[:3]):
                raise ValueError("Invalid Lightroom receipt row")
            folder, file, outcome = parts[:3]
            if outcome in ("applied", "your_flag_kept", "your_stars_kept", "missing"):
                detail = parts[3] if len(parts) > 3 else ""
                version = parts[4] if len(parts) > 4 else None
                outcomes.setdefault((folder, file, version), {})[outcome] = detail
            elif outcome == "add_failed":
                not_added[(folder, file)] = (parts[3] if len(parts) > 3 else "") or "no reason given"
        # A receipt for caption repair or People alone says nothing about phone culls.
        return outcomes, len(lines), bool(outcomes) or text == "#cull-receipt v1\n", not_added

    def apply_receipt(con, summary, stamp: datetime) -> None:
        outcomes, _, phone_receipt, not_added = summary
        if not_added:
            for r in con.execute("SELECT path FROM lr_requests WHERE error IS NULL").fetchall():
                error = not_added.get(tuple(Path(r["path"]).parts[-2:]))
                if error:
                    con.execute("UPDATE lr_requests SET error=? WHERE path=?", (error, r["path"]))
        if not phone_receipt:
            return
        for d in con.execute("SELECT * FROM cull_decisions WHERE state='queued'").fetchall():
            path = Path(d["path"])
            version = d["send_version"]
            out = outcomes.get((path.parent.name, path.name, version))
            if version is None and d["sent_at"] and datetime.fromisoformat(d["sent_at"]) > stamp:
                continue
            if not out:
                continue
            if "your_flag_kept" in out:
                state, outcome = "conflict", out["your_flag_kept"]
            elif "missing" in out:
                state, outcome = "missing", "not in the Lightroom selection"
            elif out.get("applied") == d["flag"]:
                state, outcome = "landed", (f"your {out['your_stars_kept']} kept"
                                             if "your_stars_kept" in out else None)
            else:
                continue
            con.execute("UPDATE cull_decisions SET state=?, outcome=?, landed_at=? WHERE path=?",
                        (state, outcome, now_iso() if state == "landed" else None, d["path"]))

    def restore_lost_rows() -> None:
        """Recover queued rows removed by a sync holding an older inbox snapshot."""
        with contextlib.closing(anno_db()) as con:
            last_phone_report = con.execute("SELECT max(phone_report_at) FROM cull_receipts").fetchone()[0]
        if last_phone_report is None or inbox_problem() is not None:
            return
        cutoff = (datetime.now() - LOST_AFTER).isoformat(timespec="seconds")
        # The file lock covers foreground writes and their commits. Keep network access
        # outside the cull lock and any database write transaction.
        with inbox_write_lock():
            with contextlib.closing(anno_db()) as con:
                queued = [dict(d) for d in con.execute(
                    "SELECT * FROM cull_decisions WHERE state='queued' AND sent_at<=?", (min(cutoff, last_phone_report),))]
            if not queued:
                return
            pending, versions = read_inbox(inbox / DECISIONS_FILE)
            lost = []
            for d in queued:
                key, line = tsv_row(d["path"], d)
                if pending.get(key) != line or versions.get(key) != d["send_version"]:
                    lost.append(d)
            if lost:
                lines, versions = decision_rows(lost)
                write_rows(lines, versions)

    def ingest_receipts() -> None:
        """Scan stable reports on the worker, then acquire the cull lock for DB updates."""
        with receipt_scan_lock:
            applied = inbox / "applied"
            try:
                paths = sorted(applied.iterdir())
            except FileNotFoundError:
                paths = []
            with contextlib.closing(anno_db()) as con:
                seen = {r["name"]: r["signature"] for r in con.execute("SELECT name, signature FROM cull_receipts")}
            observations, reports = {}, []
            by_key = None
            waiting = False
            for path in paths:
                match = RECEIPT_RE.fullmatch(path.name)
                if not match:
                    continue
                signature = None
                try:
                    signature = report_signature(path)
                    observations[path.name] = signature
                    if seen.get(path.name) == signature:
                        continue
                    if report_observations.get(path.name) != signature:
                        waiting = True
                        continue
                    data = path.read_bytes()
                    if report_signature(path) != signature:
                        waiting = True
                        continue
                except FileNotFoundError:
                    waiting = True
                    continue
                except OSError as exc:
                    # An I/O error can clear without the file changing. Try again next poll.
                    failure = (signature, str(exc))
                    if report_read_errors.get(path.name) != failure:
                        log.warning("Could not read Lightroom report %s: %s", path.name, exc)
                        report_read_errors[path.name] = failure
                    continue
                report_read_errors.pop(path.name, None)
                kind = match["kind"]
                try:
                    stamp = datetime.strptime(match["stamp"], "%Y%m%d-%H%M%S")
                    text = data.decode("utf-8")
                    if not text.endswith("\n") or text.split("\n", 1)[0].rstrip("\r") != f"#cull-{kind} v1":
                        raise ValueError("Invalid or incomplete Lightroom report")
                    if kind == "catalog":
                        if by_key is None:
                            by_key = library_keys()
                        observed_at, report_at = now_iso(), stamp.isoformat()
                        content = [(*row, observed_at, report_at) for row in parse_catalog(text, by_key)]
                    else:
                        content = parse_receipt(text)
                except ValueError as exc:
                    log.warning("Skipping Lightroom report %s: %s", path.name, exc)
                    content, stamp = None, None
                reports.append((path.name, signature, kind, stamp, content))

            report_observations.clear()
            report_observations.update(observations)
            if reports:
                with lock, contextlib.closing(anno_db()) as con, con:
                    for name, signature, kind, stamp, content in reports:
                        n = -1
                        phone_report_at = None
                        if content is not None:
                            if kind == "catalog":
                                held = con.execute("SELECT COUNT(*) FROM lr_state WHERE gone_at IS NULL").fetchone()[0]
                                con.executemany(
                                    """INSERT INTO lr_state(path, day, pick, rating, flag_by, stars_by, seen_at, report_at)
                                       VALUES (?,?,?,?,?,?,?,?)
                                       ON CONFLICT(path) DO UPDATE SET
                                           day=excluded.day, pick=excluded.pick, rating=excluded.rating,
                                           flag_by=excluded.flag_by, stars_by=excluded.stars_by,
                                           seen_at=excluded.seen_at, report_at=excluded.report_at,
                                           gone_at=NULL
                                       WHERE excluded.report_at >= COALESCE(lr_state.report_at, '')""",
                                    content)
                                n = len(content)
                                note_gone(con, content, stamp, held)
                                con.execute("DELETE FROM lr_requests WHERE path IN "
                                            "(SELECT path FROM lr_state WHERE gone_at IS NULL)")
                            else:
                                apply_receipt(con, content, stamp)
                                n = content[1]
                                if content[2]:
                                    phone_report_at = stamp.isoformat()
                        con.execute("""INSERT OR REPLACE INTO cull_receipts
                                       (name, read_at, rows, signature, phone_report_at) VALUES (?,?,?,?,?)""",
                                    (name, now_iso(), n, signature, phone_report_at))
            if not waiting:
                restore_lost_rows()

    def write_add_requests(con) -> None:
        """Put every photo still waiting in the plug-in's file. The caller holds the inbox lock and commits."""
        in_lr = lr_paths(con)
        waiting = [r["path"] for r in con.execute("SELECT path FROM lr_requests WHERE error IS NULL ORDER BY path")]
        try:
            lightroom_sync.write_requests(inbox, [p for p in waiting if p not in in_lr])
        except OSError as e:
            raise InboxUnavailable from e

    offered_at = None       # the library_stamp() when add_new_photos last had nothing left to do

    def add_new_photos() -> None:
        """Ask the plug-in to add each photo new to the library, culled or not, once its day is processed.
        Each photo is asked for once, so one you take out of Lightroom stays out. The first run only notes
        what is there already."""
        nonlocal offered_at
        stamp = library_stamp()
        if stamp == offered_at:
            return
        with contextlib.closing(db_ro()) as con:
            rows = [(r["path"], r["status"], day_of(r["path"])) for r in con.execute("SELECT path, status FROM images")
                    if r["path"].startswith(LIBRARY_ROOT + "/")]
        with contextlib.closing(anno_db()) as con, con:
            offered = {r["path"] for r in con.execute("SELECT path FROM lr_offered")}
            reported = bool(lr_paths(con))
            if not offered:
                con.executemany("INSERT INTO lr_offered(path) VALUES (?)",
                                [(path,) for path, status, _ in rows if status != "pending"])
        busy = {day for _, status, day in rows if status == "pending"}
        new = {path: day for path, status, day in rows
               if offered and status == "ok" and day and day not in busy and path not in offered}
        if new:
            if not reported or inbox_problem():
                return                      # try again at the next poll
            if library_folders:
                library_folders.refresh(set(new.values()))
            groups = library_photos()
            with inbox_write_lock(), lock, contextlib.closing(anno_db()) as con:
                in_lr = lr_paths(con)
                wanted = [(path, day, now_iso()) for day in sorted(set(new.values()))
                          for files in lightroom_sync.missing(groups.get(day, []), day, LIBRARY_ROOT, in_lr, library_folders)
                          if not new.keys().isdisjoint(files)
                          for path in lightroom_sync.files_to_add(files, f"{LIBRARY_ROOT}/{day}")]
                con.execute("BEGIN IMMEDIATE")
                con.executemany("INSERT INTO lr_offered(path) VALUES (?)", [(path,) for path in new])
                con.executemany("INSERT OR IGNORE INTO lr_requests(path, day, requested_at) VALUES (?,?,?)", wanted)
                if wanted:
                    write_add_requests(con)
                con.commit()
            log.info("Asked Lightroom to add %d new photo file(s)", len(wanted))
        offered_at = stamp

    def receipt_worker() -> None:
        problem = None
        while True:
            try:
                carry_decisions()       # first: it needs no NAS, so a missing inbox can't hold it up
                ingest_receipts()
                add_new_photos()
            except Exception as exc:
                if str(exc) != problem:
                    log.warning("Lightroom receipt scan failed: %s", exc, exc_info=True)
                    problem = str(exc)
            else:
                problem = None
            time.sleep(receipt_poll_s)

    bp.ingest_lightroom_reports = ingest_receipts
    bp.carry_decisions = carry_decisions
    bp.add_new_photos = add_new_photos
    if receipt_poll_s is not None:
        threading.Thread(target=receipt_worker, daemon=True, name="lightroom-receipts").start()

    # ---------------------------------------------------------------- routes: iPhone builds
    def ios_file(name):
        # Even a fixed-name symlink must stay inside the delivery directory.
        try:
            path = (ios_dir / name).resolve()
            if path.is_relative_to(ios_dir) and path.is_file():
                return path
        except (OSError, RuntimeError):
            pass
        return None

    def ios_metadata():
        path = ios_file("latest.json")
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict)
                    or not all(isinstance(data.get(k), str) for k in
                               ("version", "git", "built_at", "sha256", "file"))
                    or type(data.get("build")) is not int or data["build"] < 0
                    or type(data.get("bytes")) is not int or data["bytes"] < 0
                    or data["file"] != f"CullingBay-{data['build']}.ipa"):
                return None
            datetime.fromisoformat(data["built_at"])
            return data
        except (OSError, ValueError):
            return None

    @bp.get("/ios/")
    def ios_index():
        latest = ios_metadata()
        previous = sorted(
            (p.name for p in ios_dir.glob("CullingBay-*.ipa")
             if re.fullmatch(r"CullingBay-[0-9]+\.ipa", p.name) and ios_file(p.name)
             and (latest is None or p.name != latest["file"])),
            key=lambda name: int(name[11:-4]), reverse=True)
        built = (datetime.fromisoformat(latest["built_at"]).astimezone()
                 .strftime("%Y-%m-%d %H:%M:%S %Z") if latest else "")
        html = render_template_string("""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Culling Bay builds</title><style>
:root { color-scheme: light dark; font: 17px/1.5 system-ui, sans-serif; }
body { max-width: 36rem; margin: auto; padding: 1.5rem; overflow-wrap: anywhere; }
h1 { font-size: 1.8rem; } a { color: light-dark(#174caa, #9fc4ff); }
.download { display: block; padding: 1rem; border-radius: .6rem; text-align: center;
background: #2055ae; color: white; font-weight: bold; text-decoration: none; }
dt { font-weight: bold; } dd { margin: 0 0 .6rem; }
li { margin: .6rem 0; }
</style></head><body><h1>Culling Bay builds</h1>
{% if latest %}<dl><dt>App</dt><dd>{{ latest.get('display_name', 'Culling Bay') }}</dd>
<dt>Version</dt><dd>{{ latest.version }}</dd>
<dt>Build</dt><dd>{{ latest.build }}</dd><dt>Git commit</dt><dd>{{ latest.git }}</dd>
<dt>Built (server local time)</dt><dd>{{ built }}</dd>
<dt>Size</dt><dd>{{ '%.1f'|format(latest.bytes / 1048576) }} MiB ({{ latest.bytes }} bytes)</dd></dl>
<a class="download" href="{{ url_for('mobile.ios_latest_ipa') }}">Download CullingBay.ipa</a>
<p>Download, then Share → SideStore, or open it from Files in SideStore.</p>
{% else %}<p>No build yet.</p>{% endif %}
<p><a href="{{ url_for('mobile.ios_source', _external=True) }}">SideStore source JSON</a>:
SideStore may refuse a plain-HTTP source; test this on the phone.</p>
{% if previous %}<h2>Previous builds</h2><ul>{% for name in previous %}
<li><a href="{{ url_for('mobile.ios_kept_ipa', name=name) }}">{{ name }}</a></li>
{% endfor %}</ul>{% endif %}</body></html>""", latest=latest, built=built, previous=previous)
        return Response(html, mimetype="text/html", headers={"Cache-Control": "no-cache"})

    def ios_download(name):
        path = ios_file(name)
        if path is None:
            return jsonify(error="iOS build not found"), 404
        response = send_file(path, as_attachment=True, download_name=name,
                             mimetype="application/octet-stream")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @bp.get("/ios/CullingBay.ipa")
    def ios_latest_ipa():
        return ios_download("CullingBay.ipa")

    @bp.get("/ios/latest.json")
    def ios_latest():
        data = ios_metadata()
        return jsonify(data) if data else (jsonify(error="No iOS build yet"), 404)

    @bp.get("/ios/source.json")
    def ios_source():
        data = ios_metadata()
        if data is None:
            return jsonify(error="No iOS build yet"), 404
        # Use the versioned file so a source fetch and subsequent download agree.
        download = url_for("mobile.ios_kept_ipa", name=data["file"], _external=True)
        version = {"version": data["version"], "buildVersion": str(data["build"]),
                   "date": data["built_at"], "downloadURL": download, "size": data["bytes"]}
        return jsonify(name="Culling Bay", identifier="co.dannywhite.cullingbay.source", news=[],
                       apps=[{"name": data.get("display_name", "Culling Bay"),
                              "bundleIdentifier": data.get("bundle_id", "co.dannywhite.cullingbay"),
                              "developerName": "Danny White",
                              "localizedDescription": "Browse and cull your photos with Culling Bay.",
                              "versions": [version], "version": data["version"],
                              "versionDate": data["built_at"], "downloadURL": download,
                              "size": data["bytes"]}])

    @bp.get("/ios/<path:name>")
    def ios_kept_ipa(name):
        # This also blocks unknown iOS paths from falling through to app_static.
        if not re.fullmatch(r"CullingBay-[0-9]+\.ipa", name):
            return jsonify(error="iOS build not found"), 404
        return ios_download(name)

    # ---------------------------------------------------------------- routes: app shell
    @bp.route("/")
    def app_index():
        return send_from_directory(static_dir, "index.html")

    @bp.route("/<path:p>")
    def app_static(p):
        if p.startswith("api/"):
            abort(404)
        return send_from_directory(static_dir, p)

    @bp.after_request
    def revalidate(resp):
        """JSON reads get an ETag, so the app can ask "anything new?" and get a bodiless 304."""
        if (request.method == "GET" and resp.status_code == 200 and resp.mimetype == "application/json"
                and not resp.direct_passthrough):
            resp.add_etag()
            resp.headers.setdefault("Cache-Control", "no-cache")
            resp.make_conditional(request)
        return resp

    # ---------------------------------------------------------------- routes: reads
    def _rebuild_days_bg():
        nonlocal days_snapshot, days_key, days_checked, days_rebuilding
        try:
            key = library_stamp()
            snap = build_days()
            with days_lock:
                days_snapshot = snap
                days_key = key
                days_checked = time.monotonic()
        except Exception:  # noqa: BLE001 - next request will retry
            log.warning("background days rebuild failed", exc_info=True)
        finally:
            with days_lock:
                days_rebuilding = False

    def refresh_days():
        nonlocal days_snapshot, days_key, days_checked, days_rebuilding
        now = time.monotonic()
        with days_lock:
            snap = days_snapshot
            if snap is not None and now - days_checked < DAYS_TTL_S:
                perf.note(days_cache="hit")
                return snap
            if snap is not None and days_rebuilding and DAYS_TTL_S > 0:
                perf.note(days_cache="stale")
                return snap
        key = library_stamp()
        with days_lock:
            snap = days_snapshot
            if snap is not None and key == days_key:
                days_checked = time.monotonic()
                perf.note(days_cache="hit")
                return snap
            if snap is not None and DAYS_TTL_S > 0:
                if not days_rebuilding:
                    days_rebuilding = True
                    threading.Thread(target=_rebuild_days_bg, daemon=True, name="days-rebuild").start()
                perf.note(days_cache="stale")
                return snap
        with days_build_lock:
            with days_lock:
                snap = days_snapshot
                if snap is not None and (time.monotonic() - days_checked < DAYS_TTL_S or key == days_key):
                    perf.note(days_cache="hit")
                    return snap
            key = library_stamp()
            with days_lock:
                if days_snapshot is not None and key == days_key:
                    days_checked = time.monotonic()
                    perf.note(days_cache="hit")
                    return days_snapshot
            perf.note(days_cache="miss")
            snap = build_days()
            with days_lock:
                days_snapshot = snap
                days_key = key
                days_checked = time.monotonic()
            return snap

    def _warm_days_startup():
        try:
            refresh_days()
        except Exception:  # noqa: BLE001 - first /m/api/days request will retry
            log.warning("startup days warm-up failed", exc_info=True)

    if prime_search:
        threading.Thread(target=_warm_days_startup, daemon=True, name="days-warm-up").start()

    def tiles_of(day: str, day_stacks: list[dict]) -> dict[str, dict]:
        """For each frame's path, the stack one Gallery tile stands for: the photo that leads it, its
        frames in shot order (a merge first), and what they were merged into (hdr, pano or None)."""
        out = {}
        for i, s in enumerate(day_stacks):
            tile = {"key": (day, i), "lead": s["lead"], "frames": [f["id"] for f in s["frames"]],
                    "merged": s["merged"]["kind"] if s.get("merged") else None}
            out.update((f["path"], tile) for f in s["frames"])
        return out

    def build_days():
        with perf.stage("days_rebuild"):
            by_day = library_rows()
            sums = day_summaries()
            summary = []
            stack_paths = {}
            merge_at = {}
            stack_tiles = {}
            copies = {}
            for d, rows in by_day.items():
                copies.update(stacks.raw_copies(rows))
                st = day_stacks_of(rows)
                if any(MERGED_DNG.search(r["filename"]) for r in rows):
                    st = stacks.attach_merges(st, day_merges(d))
                stack_paths[d] = [[f["path"] for f in s["frames"]] for s in st]
                merge_at[d] = [i for i, s in enumerate(st) if s.get("merged")]
                stack_tiles.update(tiles_of(d, st))
                towns = {}
                for r in rows:
                    if r.get("place"):
                        towns[r["place"]] = towns.get(r["place"], 0) + 1
                ranked = sorted(towns, key=towns.get, reverse=True)
                lead_ids = [s["lead"] for s in st]
                summary.append({
                    "day": d, "folder": d.rsplit("/", 1)[-1], "date": day_date(d),
                    "frames": sum(1 + len(f["partners"]) for s in st for f in s["frames"]),
                    "stacks": len(st),
                    "thumbs": [lead_ids[i * len(lead_ids) // 3] for i in range(min(3, len(lead_ids)))],
                    "last_ts": max((r["capture_ts"] or 0) for r in rows),
                    "place": ranked[0] if ranked else None,         # the town most frames were near
                    "places": ranked[:4],
                    "gps_frames": sum(towns.values()),
                    "summary": sums.get(f"{LIBRARY_ROOT}/{d}"),
                })
            summary.sort(key=lambda x: (x["date"] or "", x["last_ts"]), reverse=True)
            save_sweeps()
            return dict(days=summary, stack_paths=stack_paths, photos=library_photos(), stack_tiles=stack_tiles, merge_at=merge_at,
                        copies=copies)

    def lightroom_gap(photos: list[list[str]], requests: dict, *, known: bool) -> dict:
        """The days list's fields about photos Lightroom doesn't have; `requests` is {path: error or None}."""
        asked = [[requests[p] for p in files if p in requests] for files in photos]
        return {"not_in_lightroom": len(photos) if known else None,
                "adding_to_lightroom": sum(1 for errors in asked if None in errors),
                "lightroom_error": next((e for errors in asked if None not in errors for e in errors), None)}

    @bp.route("/api/days")
    def api_days():
        snapshot = refresh_days()
        con = anno_db()
        try:
            decided = {r["day"]: (r["n"], r["sent"], r["landed"], r["conflicts"], r["unsent"]) for r in con.execute(
                "SELECT day, COUNT(*) n, SUM(state!='draft') sent, SUM(state='landed') landed, "
                f"SUM(state='conflict') conflicts, SUM({UNSENT_SQL}) unsent "
                "FROM cull_decisions GROUP BY day", (resend_cutoff(),))}
            days_state = {r["day"]: dict(r) for r in con.execute("SELECT * FROM cull_days")}
            # what you did in Lightroom: a reject flag rejects; a pick flag or any star rating
            # (without a reject) means you have already been through the photo
            lr = lr_marks(con)
            in_lr = lr_paths(con)
            requests = {r["path"]: r["error"] for r in con.execute("SELECT path, error FROM lr_requests")}
            # started days not finished, and the finished ones with merges: their decisions, to count the
            # stacks still waiting for one
            open_days = [d for d, row in decided.items() if row[0] and (
                snapshot["merge_at"].get(d) or not days_state.get(d, {}).get("finished_at"))]
            flags = {r["path"]: r["flag"] for r in con.execute(
                f"SELECT path, {FLAG_OR_SOURCE_SQL} flag FROM cull_decisions WHERE day IN (SELECT value FROM json_each(?))",
                (json.dumps(open_days),))} if open_days else {}
        finally:
            con.close()
        absent = {day: photos for day, groups in snapshot["photos"].items()
                  if (photos := lightroom_sync.missing(groups, day, LIBRARY_ROOT, in_lr, library_folders))} if in_lr else {}
        if library_folders:
            library_folders.refresh_soon(absent)
        out = []
        for d in snapshot["days"]:
            n, sent, landed, conflicts, unsent = decided.get(d["day"], (0, 0, 0, 0, 0))
            ds = days_state.get(d["day"], {})
            # a stack is culled in Lightroom when you picked a frame there, or rejected all of them
            lr_done = sum(1 for paths in snapshot["stack_paths"].get(d["day"], [])
                          if (any(lr.get(p) == 1 for p in paths) and not merge_asks_raw_or_merge(paths, flags.get, lr.get))
                          or all(lr.get(p) == -1 for p in paths)) if lr else 0
            finished = bool(ds.get("finished_at"))
            # stacks with no decision yet, for a started day that is not finished (else None)
            waiting = None if finished or not n else sum(
                1 for paths in snapshot["stack_paths"].get(d["day"], [])
                if not stack_decided(paths, flags.get, lr.get))
            # the merges with no decision, on a finished day too: they can arrive after it was finished, and
            # until DAN-542 one beside a RAW picked in Lightroom was never asked about
            merges = snapshot["merge_at"].get(d["day"])
            open_merges = None if not merges else sum(
                1 for i in merges if not stack_decided(snapshot["stack_paths"][d["day"]][i], flags.get, lr.get))
            out.append(dict(d, decided=n, sent=sent, landed=landed, conflicts=conflicts, lr_done=lr_done,
                            finished=finished, sent_at=ds.get("sent_at"), unsent=unsent, open_stacks=waiting,
                            open_merges=open_merges,
                            **lightroom_gap(absent.get(d["day"], []), requests, known=bool(in_lr))))
        return jsonify({"days": out})

    @bp.route("/api/search")
    def api_search():
        """Days to review for a query: by words, places, dates, caption meaning and picture
        meaning (review/search.py). Each day comes with its matching photo ids."""
        q = request.args.get("q", "").strip()[:200]
        if not q:
            return jsonify({"error": "missing q"}), 400
        return jsonify(finder.search(q))

    @bp.route("/api/like/<int:rowid>")
    def api_like(rowid):
        """More like this: other days with photos like this one."""
        out = finder.like(rowid)
        if out is None:
            return jsonify({"error": "no such photo"}), 404
        return jsonify(out)

    def grouped_day_stacks(day, rows):
        """The stacks GET /api/day/<day> hands the apps (merges attached, panoramas confirmed), with the
        day's recorded merges."""
        day_stacks = opened_day_stacks(day, rows)
        confirm_panos(day_stacks)
        records = day_merges(day)
        return stacks.attach_merges(day_stacks, records), records

    @bp.route("/api/day/<path:day>")
    def api_day(day):
        with perf.stage("rows"):
            rows = day_rows(day)
        if not rows:
            return jsonify({"error": "no such day"}), 404
        carry_decisions()
        with perf.stage("stacks"):
            day_stacks, records = grouped_day_stacks(day, rows)
            for stack in day_stacks:
                merge = stack.get("merged")
                if not merge or merge["kind"] != "pano":
                    continue
                frames = stack["frames"]
                sources = frames[1:]
                rec = records.get(("pano", ",".join(sorted(f["file"] for f in sources))))
                if rec and (rec["final_path"] or rec["staged_path"]) == frames[0]["path"]:
                    info = panorama.metadata(rec, sources, cache_dir)
                    if info:
                        info["job"] = panorama.read_job(jobs / f"{merge['id']}.json")["state"]
                        merge["pano"] = info
                        frames[0]["pano_key"] = info["revision"]
            save_sweeps()
        paths = [p for s in day_stacks for f in s["frames"] for p in [f["path"]]]
        con = anno_db()
        try:
            q = ",".join("?" * len(paths))
            dec = {r["path"]: dict(r) for r in con.execute(
                f"SELECT path, flag, stars, note, state, outcome, {OVERDUE_QUEUED_SQL} overdue "
                f"FROM cull_decisions WHERE path IN ({q})", [resend_cutoff(), *paths])}
            ds = con.execute("SELECT * FROM cull_days WHERE day=?", (day,)).fetchone()
            lr = {r["path"]: dict(r) for r in con.execute(
                "SELECT path, pick, rating, flag_by, stars_by FROM lr_state WHERE day=?", (day,))}
        finally:
            con.close()
        ids = [f["id"] for s in day_stacks for f in s["frames"]]
        con = db_ro()
        try:
            q = ",".join("?" * len(ids))
            details = {r["rowid"]: dict(r) for r in con.execute(
                f"SELECT {DETAIL_COLS} FROM images WHERE rowid IN ({q})", ids)}
            laion_by_path, aesthetic_by_path, clip_by_path, personal_model = scores.load_day_scoring_inputs(
                con, paths
            )
        finally:
            con.close()
        budget = stacks.keep_goal(rows, len(day_stacks))
        ts_by_id = {r["rowid"]: r.get("capture_ts") for r in rows}
        precull_meta, precull_stacks = scores.score_day_stacks(
            day_stacks,
            budget_stacks=budget["stacks"],
            ts_by_id=ts_by_id,
            laion_by_path=laion_by_path,
            aesthetic_by_path=aesthetic_by_path,
            clip_by_path=clip_by_path,
            personal_model=personal_model,
        )
        day_precull_map = {}
        path_by_id = {r["rowid"]: r["path"] for r in rows}
        for s, ps in zip(day_stacks, precull_stacks):
            entry = {
                "likely_reject": 1 if ps["likely_reject"] else 0,
                "suggested": 1 if ps["suggested"] else 0,
                "rank": ps["rank"],
                "score": ps["score"],
                "model_version": precull_meta["model_version"] if precull_meta["scored"] else None,
            }
            for f in s["frames"]:
                day_precull_map[f["path"]] = entry
                for pid in f.get("partner_ids") or ():
                    pp = path_by_id.get(pid)
                    if pp:
                        day_precull_map[pp] = entry
        with opened_days_lock:
            precull_by_day[day] = day_precull_map
            precull_by_day.move_to_end(day)
            if len(precull_by_day) > 16:
                precull_by_day.popitem(last=False)
        progress = None
        if ds and ds["pass"] is not None:
            cursor = ds["cursor"]
            if ds["cursor_path"]:
                cursor = next((i for i, s in enumerate(day_stacks) for f in s["frames"]
                               if ds["cursor_path"] == f["path"] or any(
                                   path_by_id.get(pid) == ds["cursor_path"] for pid in f["partner_ids"])), cursor)
            progress = {"pass": ds["pass"], "cursor": cursor}
        for i, (s, ps) in enumerate(zip(day_stacks, precull_stacks)):
            s["id"] = i
            s["scene"] = ps["scene"]
            s["closest"] = ps["closest"]
            s["rank"] = ps["rank"]
            s["score"] = ps["score"]
            s["suggested"] = ps["suggested"]
            s["likely_reject"] = ps["likely_reject"]
            s.pop("pano_candidate", None)
            for f in s["frames"]:
                path = f.pop("path")
                l = lr.get(path)
                f["lr"] = ({"pick": l["pick"], "rating": l["rating"], "by": l["flag_by"], "stars_by": l["stars_by"]}
                           if l else None)
                d = dec.get(path)
                f["decision"] = ({k: d[k] for k in ("flag", "stars", "note", "state", "outcome")}
                                 if d else None)
                if d and d["overdue"]:
                    f["decision"]["resendable"] = True
                det = details.get(f["id"], {})
                f["lens"] = det.get("lens")
                f["caption"] = det.get("caption")
                f["blown_pct"] = det.get("blown_pct")
                f["mean_lum"] = det.get("mean_lum")
                f["place"] = det.get("place")
        return jsonify({
            "day": day, "folder": day.rsplit("/", 1)[-1], "date": day_date(day),
            "summary": day_summaries().get(f"{LIBRARY_ROOT}/{day}"),
            "budget": budget,
            "precull": precull_meta,
            "stacks": day_stacks,
            "progress": progress,
        })

    # ---------------------------------------------------------------- routes: writes
    def paths_for(ids: list[int]) -> dict[int, str]:
        con = db_ro()
        try:
            q = ",".join("?" * len(ids))
            paths = {r["rowid"]: r["path"] for r in con.execute(
                f"SELECT rowid, path FROM images WHERE rowid IN ({q})", ids)}
        finally:
            con.close()
        if any(not p.startswith(LIBRARY_ROOT + "/") for p in paths.values()):
            # A phone that opened the day before the import still sends the staged photo's id.
            moves = imported_merges()
            paths = {i: moves.get(p, p) for i, p in paths.items()}
        return paths

    @bp.route("/api/decide", methods=["POST"])
    @guarded
    def api_decide():
        """One tap: {action_id, day, label, changes: [{id, flag, stars?, note?, via}]}. The
        rows as they were go into cull_actions, so undo is exact. A repeated action_id (a retry
        after a dropped response) is acknowledged and ignored."""
        body = request.get_json(silent=True)
        action_id, day, changes = body.get("action_id"), body.get("day"), body.get("changes")
        if not action_id or not bounded_text(action_id, MAX_ACTION_ID) or not day or not bounded_text(day, MAX_DAY_ID):
            return jsonify(error=f"action_id (up to {MAX_ACTION_ID} characters), day and changes are required"), 400
        if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_CHANGES:
            return jsonify(error=f"changes must contain 1 to {MAX_CHANGES} objects"), 400
        if body.get("label") is not None and not bounded_text(body["label"], MAX_DECISION_TEXT):
            return jsonify(error=f"label must be null or text up to {MAX_DECISION_TEXT} characters"), 400
        for c in changes:
            if (not isinstance(c, dict) or c.get("flag") not in FLAGS or c.get("via") not in VIAS
                    or not sqlite_int(c.get("id"))):
                return jsonify(error="each change needs a valid id, flag and via"), 400
            if c["flag"] == "pick" and c.get("stars") is not None and (
                    type(c["stars"]) is not int or not 1 <= c["stars"] <= 5):
                return jsonify({"error": "pick stars must be an int from 1 to 5 or null"}), 400
            if c.get("note") is not None and not bounded_text(c["note"], MAX_DECISION_TEXT):
                return jsonify(error=f"note must be null or text up to {MAX_DECISION_TEXT} characters"), 400
        paths = paths_for([c["id"] for c in changes])
        staged = staged_merge_paths(day) if any(day_of(p) != day for p in paths.values()) else set()
        if len(paths) != len({c["id"] for c in changes}) or any(day_of(p) != day and p not in staged for p in paths.values()):
            return jsonify({"error": "unknown frame, or a frame from another day"}), 400
        with decide_lock(paths.values()):
            con = anno_db()
            try:
                if con.execute("SELECT 1 FROM cull_actions WHERE action_id=?", (action_id,)).fetchone():
                    return jsonify({"ok": True, "replay": True})
                q = ",".join("?" * len(paths))
                before = {r["path"]: dict(r) for r in con.execute(
                    f"SELECT * FROM cull_decisions WHERE path IN ({q})", list(paths.values()))}
                if any(d["state"] == "queued" for d in before.values()):
                    problem = inbox_problem()
                    if problem:
                        return jsonify({"error": problem + "; nothing was changed"}), 503
                con.execute("BEGIN IMMEDIATE")
                withdraw_queued(day, list(before.values()))
                at = now_iso()
                con.execute("INSERT INTO cull_actions(action_id, day, at, label, before) VALUES (?,?,?,?,?)",
                            (action_id, day, at, body.get("label") or "",
                             json.dumps({p: before.get(p) for p in paths.values()})))
                with opened_days_lock:
                    precull_map = precull_by_day.get(day) or {}
                for c in changes:
                    stars = c.get("stars") if c["flag"] == "pick" else None
                    path = paths[c["id"]]
                    con.execute(
                        """INSERT INTO cull_decisions(path, day, flag, stars, note, via, decided_at, state)
                           VALUES (?,?,?,?,?,?,?,'draft')
                           ON CONFLICT(path) DO UPDATE SET flag=excluded.flag, stars=excluded.stars,
                             note=excluded.note, via=excluded.via, decided_at=excluded.decided_at,
                             state='draft', outcome=NULL, sent_at=NULL, landed_at=NULL, send_version=NULL""",
                        (path, day, c["flag"], stars, c.get("note") or "", c["via"], at))
                    pm = precull_map.get(path)
                    if pm and pm.get("model_version"):
                        con.execute(
                            """INSERT INTO precull_log(day, action_id, path, flag, via, likely_reject,
                                 suggested, rank, score, model_version, logged_at)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (day, action_id, path, c["flag"], c["via"], pm["likely_reject"],
                             pm["suggested"], pm["rank"], pm["score"], pm["model_version"], at))
                con.commit()
            finally:
                con.close()
        return jsonify({"ok": True})

    @bp.route("/api/undo", methods=["POST"])
    @guarded
    def api_undo():
        action_id = request.get_json(silent=True).get("action_id")
        if not action_id or not bounded_text(action_id, MAX_ACTION_ID):
            return jsonify({"error": "action_id must be a non-empty string"}), 400
        layout = None
        while True:
            try:
                with lock, contextlib.closing(anno_db()) as con:
                    result = undo_action(con, action_id, inbox_locked=False, layout=layout)
                    if result is not None:
                        return result
                # An inbox mutation needs the file lock first. Recheck the action under
                # both locks because a Send, receipt or other Undo could have run since.
                with inbox_write_lock(), lock, contextlib.closing(anno_db()) as con:
                    return undo_action(con, action_id, inbox_locked=True, layout=layout)
            except NeedStacks as need:
                layout = day_layout(need.day)    # slow the first time: done with no lock held

    class NeedStacks(Exception):
        """Raised before anything is written: an Undo on a finished day needs its stacks."""
        def __init__(self, day):
            self.day = day

    def day_layout(day: str):
        """The frame paths of each stack of the day, as the apps get them, or False when they can't be
        worked out (the photos are gone, the library can't be read)."""
        try:
            rows = day_rows(day)
            if not rows:
                return False
            carry_decisions()
            day_stacks, _ = grouped_day_stacks(day, rows)
            return [[f["path"] for f in s["frames"]] for s in day_stacks]
        except Exception:
            log.warning("could not group %s for an Undo", day, exc_info=True)
            return False

    def undo_action(con, action_id: str, *, inbox_locked: bool, layout=None):
        """layout: day_layout() of the action's day, None until an Undo on a finished day asks for it."""
        a = con.execute("SELECT * FROM cull_actions WHERE action_id=?", (action_id,)).fetchone()
        if not a:
            return jsonify({"error": "unknown action"}), 404
        marked = con.execute("SELECT finished_at FROM cull_days WHERE day=?", (a["day"],)).fetchone()
        marked = bool(marked and marked["finished_at"])
        if a["undone"]:
            return jsonify({"ok": True, "replay": True, "finished": marked})
        if marked and layout is None:
            raise NeedStacks(a["day"])
        before = json.loads(a["before"])
        q = ",".join("?" * len(before))
        current = [dict(r) for r in con.execute(
            f"SELECT path, state FROM cull_decisions WHERE path IN ({q})", list(before))]
        applied = sum(r["state"] in ("landed", "conflict") for r in current)
        if applied:
            return jsonify({"error": f"{applied} decision(s) from this action are already in Lightroom; "
                                     "change those there", "applied": applied}), 409
        restore_queued = [r for r in before.values() if r and r["state"] == "queued"]
        if restore_queued or any(r["state"] == "queued" for r in current):
            if not inbox_locked:
                return None
            problem = inbox_problem()
            if problem:
                return jsonify({"error": problem + "; nothing was undone"}), 503
        con.execute("BEGIN IMMEDIATE")
        withdraw_queued(a["day"], current)
        for path, row in before.items():
            if row is None:
                con.execute("DELETE FROM cull_decisions WHERE path=?", (path,))
            else:
                cols = list(row)
                con.execute(
                    f"INSERT OR REPLACE INTO cull_decisions({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [row[c] for c in cols])
        if restore_queued:
            queue_decisions(con, restore_queued, restore=True)
        con.execute("UPDATE cull_actions SET undone=1 WHERE action_id=?", (action_id,))
        # A finished day stays finished when every stack still has a decision once this is undone; it
        # is read here, under the decision lock, so a tap or receipt that came meanwhile is counted.
        waiting = None
        if marked and layout:
            flags = {r["path"]: r["flag"] for r in con.execute(
                f"SELECT path, {FLAG_OR_SOURCE_SQL} flag FROM cull_decisions WHERE day=?", (a["day"],))}
            lr = lr_marks(con, a["day"])
            waiting = sum(1 for paths in layout if not stack_decided(paths, flags.get, lr.get))
        reopened = marked and waiting != 0
        if reopened:
            con.execute("UPDATE cull_days SET finished_at=NULL WHERE day=?", (a["day"],))
        con.commit()
        return jsonify({"ok": True, "finished": marked and not reopened, "reopened": reopened,
                        "open_stacks": waiting})

    @bp.route("/api/day/<path:day>/progress", methods=["PUT"])
    @guarded
    def api_progress(day):
        body = request.get_json(silent=True)
        p, cur = body.get("pass"), body.get("cursor")
        if type(p) is not int or p not in (1, 2) or not sqlite_int(cur):
            return jsonify({"error": "pass (1 or 2) and cursor are required"}), 400
        if "finished" in body and type(body["finished"]) is not bool:
            return jsonify({"error": "finished must be a bool"}), 400
        cursor_path = None
        if body.get("lead") is not None:     # null is the same as leaving it out
            if not sqlite_int(body["lead"]):
                return jsonify({"error": "lead must be an int"}), 400
            cursor_path = paths_for([body["lead"]]).get(body["lead"])
            if cursor_path is None or (day_of(cursor_path) != day and cursor_path not in staged_merge_paths(day)):
                return jsonify({"error": "unknown frame, or a frame from another day"}), 400
        with lock:
            con = anno_db()
            try:
                if not known_day(con, day):
                    return jsonify({"error": "no such day"}), 404
                con.execute(
                    """INSERT INTO cull_days(day, pass, cursor, cursor_path, finished_at) VALUES (?,?,?,?,?)
                       ON CONFLICT(day) DO UPDATE SET pass=excluded.pass, cursor=excluded.cursor,
                         cursor_path=excluded.cursor_path,
                         finished_at=COALESCE(excluded.finished_at, cull_days.finished_at)""",
                    (day, p, cur, cursor_path, now_iso() if body.get("finished") else None))
                con.commit()
            finally:
                con.close()
        return jsonify({"ok": True})

    @bp.route("/api/day/<path:day>/send", methods=["POST"])
    @guarded
    def api_send(day):
        """Queue the day's unsent decisions for the next Lightroom sync. Decisions that landed or
        met your own flag (conflict) are not sent again unless you change them on the phone."""
        problem = inbox_problem()
        with inbox_write_lock(), lock:
            con = anno_db()
            try:
                if not known_day(con, day):
                    return jsonify({"error": "no such day"}), 404
                if problem:
                    return jsonify({"error": problem + "; nothing was sent"}), 503
                con.execute("BEGIN IMMEDIATE")
                queued, rows, _ = send_days(con, [day])
                con.commit()
            finally:
                con.close()
        return jsonify({"ok": True, "queued": queued, "file_rows": rows})

    @bp.route("/api/day/<path:day>/lightroom", methods=["POST"])
    @guarded
    def api_add_to_lightroom(day):
        """Ask the plug-in to add the day's missing photos to Lightroom, whatever their flag. Asking again is
        safe: the request file is written afresh with everything still waiting."""
        groups = refresh_days()["photos"].get(day)
        if not groups:
            return jsonify({"error": "no such day"}), 404
        problem = inbox_problem()
        if problem:
            return jsonify({"error": problem + "; nothing was added"}), 503
        if library_folders:
            library_folders.refresh([day])
        with inbox_write_lock(), lock, contextlib.closing(anno_db()) as con:
            in_lr = lr_paths(con)
            photos = lightroom_sync.missing(groups, day, LIBRARY_ROOT, in_lr, library_folders)
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM lr_requests WHERE day=?", (day,))
            con.executemany("INSERT INTO lr_requests(path, day, requested_at) VALUES (?,?,?)",
                            [(p, day, now_iso()) for files in photos
                             for p in lightroom_sync.files_to_add(files, f"{LIBRARY_ROOT}/{day}")])
            write_add_requests(con)
            con.commit()
        return jsonify({"ok": True, "photos": len(photos)})

    def send_days(con, days: list[str]) -> tuple[int, int, dict[str, int]]:
        """Queue these days' unsent decisions in one write to the inbox and stamp each day sent.
        Returns (decisions, file rows, per day)."""
        per_day, todo = {}, []
        cutoff = resend_cutoff()
        for day in days:
            rows = [dict(r) for r in con.execute(
                f"SELECT * FROM cull_decisions WHERE day=? AND {UNSENT_SQL}", (day, cutoff))]
            per_day[day] = len(rows)
            todo += rows
        file_rows = queue_decisions(con, todo) if todo else 0
        at = now_iso()
        con.executemany("""INSERT INTO cull_days(day, sent_at) VALUES (?,?)
                           ON CONFLICT(day) DO UPDATE SET sent_at=excluded.sent_at""", [(d, at) for d in days])
        return len(todo), file_rows, per_day

    @bp.route("/api/send", methods=["POST"])
    @guarded
    def api_send_days():
        """Send to Lightroom for several days at once (the Cull tab's Send all): one write to
        the inbox file for every day listed."""
        body = request.get_json(silent=True) or {}
        days = body.get("days")
        if not isinstance(days, list) or not days or len(days) > 1000 or not all(bounded_text(d, MAX_DAY_ID) for d in days):
            return jsonify({"error": "days must be a non-empty list of day ids"}), 400
        days = list(dict.fromkeys(days))
        problem = inbox_problem()
        with inbox_write_lock(), lock:
            con = anno_db()
            try:
                unknown = [d for d in days if not known_day(con, d)]
                if unknown:
                    return jsonify({"error": "no such day: " + ", ".join(unknown[:5])}), 404
                if problem:
                    return jsonify({"error": problem + "; nothing was sent"}), 503
                con.execute("BEGIN IMMEDIATE")
                queued, rows, per_day = send_days(con, days)
                con.commit()
            finally:
                con.close()
        return jsonify({"ok": True, "queued": queued, "file_rows": rows,
                        "days": [{"day": d, "queued": per_day[d]} for d in days]})

    @bp.route("/api/day/<path:day>/reset", methods=["POST"])
    @guarded
    def api_reset(day):
        """Start a day over on the phone: clear its decisions and its pass and position. Allowed
        until anything from the day reaches Lightroom; rows already queued in the inbox are
        withdrawn. (A sync running at that very moment may still apply what it already read.)"""
        with inbox_write_lock(), lock:
            con = anno_db()
            try:
                if not known_day(con, day):
                    return jsonify({"error": "no such day"}), 404
                rows = [dict(r) for r in con.execute("SELECT path, state FROM cull_decisions WHERE day=?", (day,))]
                applied = sum(1 for r in rows if r["state"] in ("landed", "conflict"))
                if applied:
                    return jsonify({"error": f"{applied} decision(s) from this day are already in Lightroom; "
                                             "change those there", "applied": applied}), 409
                if any(r["state"] == "queued" for r in rows):
                    problem = inbox_problem()
                    if problem:
                        return jsonify({"error": problem + "; nothing was reset"}), 503
                con.execute("BEGIN IMMEDIATE")
                withdrawn = withdraw_queued(day, rows)
                con.execute("DELETE FROM cull_decisions WHERE day=?", (day,))
                con.execute("DELETE FROM cull_days WHERE day=?", (day,))
                con.commit()
            finally:
                con.close()
        return jsonify({"ok": True, "cleared": len(rows), "withdrawn": withdrawn})

    jobs = state_dir / "pano-jobs"

    @bp.get("/api/pano/<int:rowid>")
    def pano_progress(rowid):
        job = panorama.read_job(jobs / f"{rowid}.json")
        return jsonify(state=job["state"])

    @bp.post("/api/pano/<int:rowid>")
    @guarded
    def retry_panorama(rowid):
        """Schedule rendering on the ingest worker. The review process never writes trial.db."""
        if inbox_problem():
            return jsonify(error="Lightroom inbox unavailable. Try again later."), 503
        body = request.get_json()
        try:
            with contextlib.closing(db_ro()) as db:
                record = panorama.lookup(db, rowid)
                ids = panorama.validate(record, body, inbox)
            panorama.enqueue(jobs, rowid, record["created_at"], ids, body["full"])
        except ValueError as error:
            return jsonify(error=str(error)), 409
        return jsonify(state="queued"), 202

    def inspection(rowid):
        with contextlib.closing(db_ro()) as db:
            try:
                return hdr_render.lookup(db, rowid, request.args.get("hdr"))
            except ValueError:
                abort(404, description="HDR comparison unavailable")

    @bp.route("/api/crop/<int:rowid>")
    def api_crop(rowid):
        """A 1:1 crop from the full RAW: centre (x, y) as fractions of the upright frame, size
        (w, h) in source pixels, each at most CROP_MAX."""
        try:
            x, y = float(request.args["x"]), float(request.args["y"])
            w = max(64, min(CROP_MAX, int(request.args.get("w", 1200))))
            h = max(64, min(CROP_MAX, int(request.args.get("h", 1200))))
            ev = float(request.args.get("ev", 0.0))
        except (KeyError, ValueError):
            return jsonify(error="numeric x and y are required, with optional integer w, h and float ev"), 400
        if not math.isfinite(x) or not math.isfinite(y) or not math.isfinite(ev):
            return jsonify(error="x, y and ev must be finite"), 400
        ev = 0.0 if abs(ev) < 0.05 else round(max(-2.0, min(3.0, ev)), 1)
        con = db_ro()
        try:
            r = con.execute("SELECT path FROM images WHERE rowid=?", (rowid,)).fetchone()
        finally:
            con.close()
        if not r:
            return jsonify({"error": "not found"}), 404
        if "hdr" in request.args:
            directory, role = inspection(rowid)
            suffix = hdr_render.SHIFTS.get(ev)
            if not suffix:
                return jsonify(error="Unknown HDR shift"), 400
            path = str(directory / f"{role}-{suffix}.jpg")
            if not Path(path).is_file():
                return jsonify(error="Comparison unavailable"), 404
            r = {"path": path}
            ev = 0.0  # already rendered in linear light
        if ev == 0.0 and request.args.get("keep") == "0":
            # The phone saving a day for offline: a RAW not already in memory is decoded for the
            # crop's area only (region_decode, ~0.35 s against ~1.4 s for the whole frame).
            made = offline_region(r["path"], x, y, w, h)
            if made is not None:
                crop, (left, top_, w, h, W, H) = made
                return crop_response(crop, left, top_, w, h, W, H)
        try:
            # keep=0 otherwise: the whole frame decoded aside, not cached
            if ev == 0.0 and request.args.get("keep") == "0":
                frame = offline_decode(r["path"])
            else:
                frame = full_decode(r["path"], ev=ev)
        except Exception as e:
            return decode_failed(pc, rowid, r["path"], e)
        H, W = frame.shape[:2]
        w, h = min(w, W), min(h, H)
        cx = min(max(x, 0.0), 1.0) * W
        cy = min(max(y, 0.0), 1.0) * H
        left = int(min(max(cx - w / 2, 0), W - w))
        top_ = int(min(max(cy - h / 2, 0), H - h))
        crop = Image.fromarray(np.ascontiguousarray(frame[top_:top_ + h, left:left + w]))
        return crop_response(crop, left, top_, w, h, W, H)

    def crop_response(crop: Image.Image, left: int, top: int, w: int, h: int, W: int, H: int) -> Response:
        buf = io.BytesIO()
        with perf.stage("encode"):
            # Quality 80: a third smaller than 88 (317 KB to 215 KB for a 1200 px tile), with no
            # difference you can see at 1:1; the transfer to the phone is most of a zoom's wait.
            crop.save(buf, "JPEG", quality=97 if "hdr" in request.args else 80,
                      subsampling=0 if "hdr" in request.args else -1)
        resp = Response(buf.getvalue(), mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "max-age=3600"
        resp.headers["X-Crop-Box"] = f"{left},{top},{w},{h} of {W}x{H}"
        return resp

    def offline_region(path: str, x: float, y: float, w: int, h: int):
        """(crop, box) for an offline crop of a RAW not already in memory, or None to decode the
        whole frame instead (in memory already, not a RAW, or a RAW region_decode can't read)."""
        if Path(path).suffix.lower() not in stacks.RAW_EXTENSIONS or MERGED_DNG.search(path):
            return None
        with full_lock:
            if path in full_cache:
                return None
        decode = region_decoder or region_decode.decode_region
        with perf.stage("decode_wait"):
            offline_slots.acquire()
        try:
            with memory.reserve(REGION_BYTES), perf.stage("region_decode"):
                made = decode(path, x, y, w, h)
            perf.note(decode_cache="region", ext=Path(path).suffix.lower())
            return made
        except Exception as e:  # noqa: BLE001 - an unusual sensor layout: decode it whole instead
            log.info("region decode fell back for %s: %s", Path(path).name, pc._exc_text(e)[:120])
            return None
        finally:
            offline_slots.release()

    pairs = compare.Pairs(cache_dir / "compare", memory.reserve)

    @bp.route("/api/compare/<int:merge_id>/<int:raw_id>")
    def api_compare(merge_id, raw_id):
        """An HDR merge and one of its RAWs, developed alike (review/compare.py). warm=1 makes them in the
        background; otherwise the first request for a pair waits for it, some 10 s."""
        with contextlib.closing(db_ro()) as con:
            paths = dict(con.execute("SELECT rowid, path FROM images WHERE rowid IN (?, ?)", (merge_id, raw_id)))
            merge, raw = Path(paths.get(merge_id, "")), Path(paths.get(raw_id, ""))
            kind = MERGED_DNG.search(merge.name)
            if (not kind or kind[1].lower() != "hdr" or raw.parent != merge.parent or MERGED_DNG.search(raw.name)
                    or raw.suffix.lower() not in stacks.RAW_EXTENSIONS):
                return jsonify(error="not an HDR and one of its RAWs"), 404
            try:
                # Pets are in this table too, as whole bodies, and a dog's face can pass for a doubtful one.
                face = con.execute("SELECT x0, y0, x1, y1 FROM faces WHERE path = ? AND face_version = ? "
                                   "ORDER BY score >= 0.75 DESC, (x1 - x0) * (y1 - y0) DESC LIMIT 1",
                                   (str(raw), pc.FACE_VERSION)).fetchone()
            except sqlite3.OperationalError:        # no faces have been looked for yet
                face = None
        try:
            if request.args.get("warm") == "1":
                pairs.warm(merge, raw)
                return "", 202
            with perf.stage("compare"):
                key, about = pairs.get(merge, raw)
        except Exception as e:
            return decode_failed(pc, merge_id, str(merge), e)
        spots = {k: about[k] for k in ("highlights", "shadows")}
        spots["face"] = [round((face[0] + face[2]) / 2, 4), round((face[1] + face[3]) / 2, 4)] if face else None
        scale = {k: about[k] for k in ("floor", "slope", "range", "map_low", "map_high")}
        return jsonify(key=key, width=about["width"], height=about["height"], clipped_pct=about["clipped_pct"],
                       spots=spots, scale=scale)

    @bp.route("/api/compare/<key>/<side>/<what>.jxl")
    def api_compare_picture(key, side, what):
        """fit (the whole photo), map (its base map), or crop (x, y, w, h as for /api/crop)."""
        folder = pairs.named(key)
        if folder is None or side not in ("raw", "merge") or what not in ("fit", "map", "crop"):
            return jsonify(error="no such comparison"), 404
        headers = {"Cache-Control": "private, max-age=604800, immutable"}
        if what != "crop":
            return Response((folder / side / f"{what}.jxl").read_bytes(), mimetype="image/jxl", headers=headers)
        try:
            x, y = float(request.args["x"]), float(request.args["y"])
            w, h = (max(64, min(compare.MAX_CROP, int(request.args[k]))) for k in ("w", "h"))
        except (KeyError, ValueError):
            return jsonify(error="numeric x, y, w and h are required"), 400
        if not math.isfinite(x) or not math.isfinite(y):
            return jsonify(error="x and y must be finite"), 400
        about = pairs.about(folder)
        with perf.stage("compare_crop"):
            data, (left, top) = compare.crop(folder, side, about, x, y, w, h)
        headers["X-Crop-Box"] = (f"{left},{top},{min(w, about['width'])},{min(h, about['height'])} "
                                 f"of {about['width']}x{about['height']}")
        return Response(data, mimetype="image/jxl", headers=headers)

    @bp.route("/api/gps-health")
    def api_gps_health():
        """For the Pi status page: does the newest Sony shoot carry GPS? The camera records
        location only while its phone link is up, and the link drops without a word -- it was
        off from Aug 2025 to Oct 2026 before anyone noticed. ok: half or more of the newest
        shoot's frames have GPS; warn: some; bad: none; pending: not geotagged yet."""
        stamp = db_stamp()
        now = time.monotonic()
        with gps_health_lock:
            if (HEALTH_TTL_S > 0 and gps_health_cache["body"] is not None
                    and stamp == gps_health_cache["stamp"]
                    and now - gps_health_cache["at"] < HEALTH_TTL_S):
                perf.note(health_cache="hit")
                return jsonify(gps_health_cache["body"])
            con = db_ro()
            try:
                rows = con.execute(
                    "SELECT path, capture_ts, gps_lat IS NOT NULL AS has_gps, gps_checked FROM images "
                    "WHERE status='ok' AND camera LIKE 'SONY%' AND capture_ts IS NOT NULL").fetchall()
            finally:
                con.close()
            days: dict[str, dict] = {}
            last_gps = None
            for r in rows:
                d = day_of(r["path"])
                if not d:
                    continue
                x = days.setdefault(d, {"day": d, "date": day_date(d), "frames": 0, "with_gps": 0, "unchecked": 0, "last_ts": 0})
                x["frames"] += 1
                x["with_gps"] += r["has_gps"]
                x["unchecked"] += r["gps_checked"] is None
                x["last_ts"] = max(x["last_ts"], r["capture_ts"])
                if r["has_gps"] and (last_gps is None or r["capture_ts"] > last_gps):
                    last_gps = r["capture_ts"]
            recent = sorted(days.values(), key=lambda x: x["last_ts"], reverse=True)[:5]
            if not recent:
                body = {"status": "pending", "recent": [], "reason": "no Sony frames yet"}
            else:
                latest = recent[0]
                if latest["unchecked"] == latest["frames"]:
                    status = "pending"
                elif latest["with_gps"] * 2 >= latest["frames"]:
                    status = "ok"
                else:
                    status = "warn" if latest["with_gps"] else "bad"
                without_since = sum(1 for r in rows if last_gps is None or r["capture_ts"] > last_gps)
                body = {
                    "status": status,
                    "latest": latest,
                    "recent": recent,
                    "last_gps": datetime.fromtimestamp(last_gps).date().isoformat() if last_gps else None,
                    "without_since": without_since,
                    "advice": "Re-pair the camera's location link: Creators' App (or Imaging Edge Mobile) > "
                              "Location Information Link, with the phone's Bluetooth on.",
                }
            gps_health_cache["stamp"] = stamp
            gps_health_cache["at"] = time.monotonic()
            gps_health_cache["body"] = body
            perf.note(health_cache="miss")
            return jsonify(body)

    @bp.get("/api/ingest-status")
    def api_ingest_status():
        path = state_dir.parent / "ingest-status.json"
        idle = dict(state="idle", folder=None, step=None, step_number=None, step_total=None,
                    done=None, total=None, started_at=None, updated_at=None, last=None)
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return jsonify(idle)
        if not isinstance(saved, dict) or saved.get("state") not in ("idle", "running", "waiting_copy"):
            return jsonify(idle)
        status = {key: saved.get(key) for key in idle}
        if status["state"] == "running":
            try:
                updated = datetime.fromisoformat(status["updated_at"])
                stale = updated < datetime.now(timezone.utc) - timedelta(minutes=20)
            except (TypeError, ValueError):
                stale = True
            if stale:
                status["state"] = "stalled"
        return jsonify(status)

    @bp.get("/api/sync-summary")
    def api_sync_summary():
        """Unified sync & merge status for the top Studio Bar popover (DAN-524):
        unsent cull days, decisions queued for Lightroom, and failed/refused merges."""
        cutoff = resend_cutoff()
        con_a = anno_db()
        try:
            unsent_rows = con_a.execute(
                f"SELECT day, COUNT(*) n FROM cull_decisions WHERE {UNSENT_SQL} GROUP BY day ORDER BY day DESC",
                (cutoff,)).fetchall()
            queued_lr = con_a.execute(
                f"SELECT COUNT(*) FROM cull_decisions WHERE state='queued' AND NOT {OVERDUE_QUEUED_SQL}",
                (cutoff,)).fetchone()[0]
        finally:
            con_a.close()
        stamp = db_stamp()
        now = time.monotonic()
        with sync_summary_lock:
            if (HEALTH_TTL_S > 0 and sync_summary_cache["body"] is not None
                    and stamp == sync_summary_cache["stamp"]
                    and now - sync_summary_cache["at"] < HEALTH_TTL_S):
                failed_total, failed_merges = sync_summary_cache["body"]
            else:
                con = db_ro()
                try:
                    failed_total = con.execute(
                        "SELECT COUNT(*) FROM merges WHERE status != 'ok'").fetchone()[0]
                    rows = con.execute(
                        "SELECT kind, folder, output_file, status, error_msg, source_ids, created_at "
                        "FROM merges WHERE status != 'ok' ORDER BY created_at DESC, id DESC LIMIT 20"
                    ).fetchall()
                except sqlite3.OperationalError:
                    failed_total, rows = 0, []
                finally:
                    con.close()
                failed_merges = []
                for r in rows:
                    folder = r["folder"] or ""
                    day = folder[len(LIBRARY_ROOT) + 1:] if folder.startswith(LIBRARY_ROOT + "/") else folder
                    try:
                        src_n = len(json.loads(r["source_ids"])) if r["source_ids"] else 0
                    except (TypeError, ValueError):
                        src_n = 0
                    raw_err = (r["error_msg"] or r["status"] or "").splitlines()[0].split(" --- ", 1)[0].strip()
                    failed_merges.append({
                        "day": day, "kind": r["kind"], "file": r["output_file"],
                        "status": r["status"], "error": raw_err[:140],
                        "sources": src_n, "at": r["created_at"],
                    })
                sync_summary_cache["stamp"] = stamp
                sync_summary_cache["at"] = time.monotonic()
                sync_summary_cache["body"] = (failed_total, failed_merges)
        return jsonify({
            "unsent_days": [{"day": r["day"], "count": r["n"]} for r in unsent_rows],
            "unsent_decisions": sum(r["n"] for r in unsent_rows),
            "queued_lr": queued_lr,
            "failed_total": failed_total,
            "failed_merges": failed_merges,
        })

    def compute_pipeline_health(timer_active, mount, has_clip, has_face) -> dict:
        alerts: list[dict] = []
        def alert(level, title, detail, fix=""):
            alerts.append({"level": level, "title": title, "detail": detail, "fix": fix})
        if timer_active is False:
            alert("bad", "Ingest timer inactive", "New photos will wait until the ingest timer is started.",
                  "systemctl --user start photo-cull-ingest.timer")
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
        con = db_ro()
        try:
            ok = con.execute("SELECT COUNT(*) FROM images WHERE status='ok'").fetchone()[0]
            unindexed = con.execute(
                "SELECT COUNT(*) FROM images i WHERE status='ok' AND COALESCE(processed_at, '') < ? AND NOT EXISTS "
                "(SELECT 1 FROM embeddings e WHERE e.path = i.path AND e.embed_version = ?)",
                (cutoff, pc.EMBED_VERSION)).fetchone()[0]
            nopic = con.execute(
                "SELECT COUNT(*) FROM images i WHERE status='ok' AND COALESCE(processed_at, '') < ? AND NOT EXISTS "
                "(SELECT 1 FROM embeddings e WHERE e.path = i.path AND e.embed_version = ?)",
                (cutoff, pc.CLIP_VERSION)).fetchone()[0]
            noface = con.execute(
                "SELECT COUNT(*) FROM images i WHERE status='ok' AND COALESCE(processed_at, '') < ? AND NOT EXISTS "
                "(SELECT 1 FROM faces_checked f WHERE f.path = i.path AND f.face_version = ?)",
                (cutoff, pc.FACE_VERSION)).fetchone()[0]
            try:
                nfaces, newest_face = con.execute(
                    "SELECT COUNT(*), MAX(created_at) FROM faces WHERE face_version=?", (pc.FACE_VERSION,)).fetchone()
            except sqlite3.OperationalError:    # a database that never had the faces step
                nfaces, newest_face = 0, None
            try:
                grouped_at = next((r[1] for r in con.execute("SELECT k, v FROM face_groups_meta") if r[0] == "computed_at"), None)
            except sqlite3.OperationalError:    # faces-group has never run: the table isn't there
                grouped_at = None
            noshot = con.execute("SELECT COUNT(*) FROM images WHERE status='ok' AND shot_checked IS NULL "
                                 "AND COALESCE(processed_at, '') < ?", (cutoff,)).fetchone()[0]
            ungeo = con.execute("SELECT COUNT(*) FROM images WHERE status='ok' AND gps_checked IS NULL "
                                "AND COALESCE(processed_at, '') < ?", (cutoff,)).fetchone()[0]
            folders: dict[str, str] = {}
            misplaced_folders: collections.Counter[str] = collections.Counter()
            for r in con.execute("SELECT path, processed_at FROM images WHERE status='ok'"):
                p = r["path"]
                f = os.path.dirname(p)
                folders[f] = max(folders.get(f, ""), r["processed_at"] or "")
                if not is_expected_library_path(p):
                    rel_dir = f[len(LIBRARY_ROOT) + 1:] if f.startswith(LIBRARY_ROOT + "/") else f
                    misplaced_folders[rel_dir] += 1
            summed = {r["folder"] for r in con.execute("SELECT folder FROM day_summaries")}
            errored = con.execute("SELECT COUNT(*) FROM images WHERE status='error'").fetchone()[0]
            # Failed photos: those another try can still help, and those no try will (empty files,
            # or all their tries used). The same test as photo_cull's `--retry-failed`.
            retrying = con.execute(f"SELECT path, error_class FROM images WHERE {pc.RETRYABLE_SQL}").fetchall()
            unreadable_all = con.execute(
                f"SELECT path, size, error_class, error_msg FROM images WHERE status='error' "
                f"AND NOT ({pc.RETRYABLE_SQL}) ORDER BY path").fetchall()
            # Health reads the index before an ingest or backfill has necessarily migrated it.
            has_raw_check = any(r["name"] == "raw_check" for r in con.execute("PRAGMA table_info(images)"))
            raw_damaged_all = con.execute(
                "SELECT path, size, raw_check_msg FROM images WHERE status='ok' AND raw_check='damaged' "
                "ORDER BY path").fetchall() if has_raw_check else []
            raw_unsupported = con.execute(
                "SELECT COUNT(*) FROM images WHERE status='ok' AND raw_check='unsupported'"
            ).fetchone()[0] if has_raw_check else 0
            unchecked = " AND raw_check IS NULL" if has_raw_check else ""
            raw_unchecked = con.execute(
                f"SELECT COUNT(*) FROM images WHERE status='ok' AND {pc.RAW_PATH_SQL}{unchecked}",
                pc.RAW_PATH_PATTERNS).fetchone()[0]
        finally:
            con.close()
        known = read_known_unreadable(known_unreadable)
        unreadable = [r for r in unreadable_all if r["path"] not in known]
        acknowledged = len(unreadable_all) - len(unreadable)
        raw_damaged = [r for r in raw_damaged_all if r["path"] not in known]
        acknowledged_raw_damaged = len(raw_damaged_all) - len(raw_damaged)

        def by_folder(rows) -> str:
            """'35 in 2026-09-29, 7 in 2026-06-27 and 5 in 2024-04-14' for the three biggest folders."""
            top = collections.Counter(os.path.basename(os.path.dirname(r["path"])) for r in rows).most_common(3)
            names = [f"{n} in {f}" for f, n in top]
            return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
        unsummed = sorted(f for f, t in folders.items() if f not in summed and t < cutoff)

        model = {"name": pc.EMBED_MODEL, "installed": None}
        try:
            with urllib.request.urlopen(ollama_url + "/api/tags", timeout=3) as r:
                names = [m.get("name", "") for m in json.load(r).get("models", [])]
            model["installed"] = any(n == pc.EMBED_MODEL or n.startswith(pc.EMBED_MODEL + ":") for n in names)
        except Exception as e:  # noqa: BLE001
            model["error"] = f"{type(e).__name__}"
        if model["installed"] is False:
            alert("bad", "Search model missing",
                  f"{pc.EMBED_MODEL} isn't installed in Ollama, so photo search fails and new shoots go unindexed.",
                  f"ollama pull {pc.EMBED_MODEL}")
        elif model["installed"] is None:
            alert("warn", "Ollama not answering", "Search queries and new shoots' indexing need it.",
                  "systemctl status ollama")
        if unindexed:
            alert("bad" if unindexed >= 200 else "warn", f"{unindexed:,} photos not searchable",
                  "They have no search embedding.",
                  "cd ~/photo-culling && ./venv/bin/python photo_cull.py embed --db trial_out/trial.db")
        if not has_clip:
            alert("warn", "Picture search model missing", f"No CLIP model in {pc.CLIP_DIR}, so More like this "
                  "and searches by what's in a picture are off.",
                  f"Download visual/ and textual/ from huggingface.co/immich-app/{pc.CLIP_MODEL}")
        elif nopic:
            alert("warn", f"{nopic:,} photos without picture search", "They have no picture embedding yet.",
                  "cd ~/photo-culling && ./venv/bin/python photo_cull.py embed-images --db trial_out/trial.db")
        if not has_face:
            alert("warn", "Face model missing", f"No face model in {pc.FACE_DIR}, so new shoots' faces can't be "
                  "found and People stays empty.",
                  f"Download detection/ and recognition/ from huggingface.co/immich-app/{pc.FACE_MODEL}")
        elif noface:
            alert("warn", f"{noface:,} photos not checked for faces", "Their faces haven't been found yet, so they "
                  "won't show under People.",
                  "cd ~/photo-culling && ./venv/bin/python photo_cull.py faces --db trial_out/trial.db")
        group_fix = "cd ~/photo-culling && ./venv/bin/python photo_cull.py faces-group --db trial_out/trial.db"
        ungrouped = False
        if nfaces and not grouped_at:
            ungrouped = True
            alert("warn", "Faces not grouped into people yet", f"{nfaces:,} faces have been found but the grouping step "
                  "has never run, so People is empty.", group_fix)
        elif nfaces:
            try:
                behind = datetime.fromisoformat(newest_face) - datetime.fromisoformat(grouped_at)
            except (TypeError, ValueError):
                behind = timedelta(0)
            if behind > timedelta(days=1):
                ungrouped = True
                alert("warn", "People grouping is out of date",
                      f"The newest face was found on {newest_face[:10]} but the faces were last grouped on "
                      f"{grouped_at[:10]}, so newer faces are missing from People.", group_fix)
        if ungeo:
            alert("warn", f"{ungeo:,} photos not geotagged", "Their GPS and nearest town were never read.",
                  "cd ~/photo-culling && ./venv/bin/python photo_cull.py geotag --db trial_out/trial.db")
        if noshot:
            alert("warn", f"{noshot:,} photos without shot info", "Their drive mode and AF point were never read, "
                  "so their stacks use the 2-second rule and the focus check opens at the centre.",
                  "cd ~/photo-culling && ./venv/bin/python photo_cull.py shotinfo --db trial_out/trial.db")
        if unsummed:
            alert("warn", f"{len(unsummed)} day{'s' if len(unsummed) > 1 else ''} without a summary",
                  ", ".join(os.path.basename(f) for f in unsummed[:4]) + (" …" if len(unsummed) > 4 else ""),
                  "cd ~/photo-culling && ./venv/bin/python photo_cull.py daysum --db trial_out/trial.db")
        if retrying:
            n = len(retrying)
            classes = ", ".join(f"{k} ({c})" for k, c in collections.Counter(
                r["error_class"] or "unknown" for r in retrying).most_common())
            alert("warn", f"{n:,} photo{'s' if n > 1 else ''} waiting for a retry",
                  f"Tagging failed for {by_folder(retrying)}. Causes: {classes}.",
                  f"The watcher retries them every 15 minutes, up to {pc.MAX_ATTEMPTS} tries each. To do it now: "
                  "cd ~/photo-culling && ./venv/bin/python photo_cull.py run <folder> --db trial_out/trial.db --retry-failed")
        if unreadable:
            n = len(unreadable)
            names = ", ".join(os.path.basename(r["path"]) for r in unreadable[:3])
            alert("warn", f"{n:,} original{'s' if n > 1 else ''} can't be read",
                  f"{by_folder(unreadable)}, for example {names}. They are empty, damaged or out of retries, "
                  "so they never reach Culling Bay.",
                  "Look for another copy (the camera card, another drive). If they are gone for good, list their paths "
                  "in ~/photo-culling/trial_out/known-unreadable.txt (one per line) to silence this.")
        if raw_damaged:
            n = len(raw_damaged)
            names = ", ".join(os.path.basename(r["path"]) for r in raw_damaged[:3])
            alert("warn", f"{n:,} original{'s' if n > 1 else ''} damaged: only the preview survives",
                  f"{by_folder(raw_damaged)}, for example {names}. The camera's preview still shows in Culling Bay, "
                  "but the RAW data is cut short, so Lightroom can't develop the original.",
                  "Look for another copy on the camera card, the T7, or in the same folder under a name like "
                  "NAME-2.CR3. If the originals are gone for good, list their paths in "
                  "~/photo-culling/trial_out/known-unreadable.txt (one per line) to silence this.")
        if misplaced_folders:
            n_misplaced = sum(misplaced_folders.values())
            top = misplaced_folders.most_common(3)
            names = [f"{cnt} in {fld}" for fld, cnt in top]
            where = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
            if len(misplaced_folders) > 3:
                where += f" (and {len(misplaced_folders) - 3} more)"
            alert("warn", f"{n_misplaced:,} photo{'s' if n_misplaced != 1 else ''} in wrong folder",
                  f"Expected YYYY/YYYY-MM-DD/<file> under {LIBRARY_ROOT}; found {where}.",
                  "Move the files to /mnt/passport/Pictures/YYYY/YYYY-MM-DD/ on the NAS, "
                  "remove the old folder's .done marker in trial_out/ingest_markers/, and delete its stale rows from trial.db.")
        if check_mount and mount:
            alert("bad", "Ingest is stopped", f"{mount}; the watcher refuses to write until it is.",
                  "Remount the AICull inbox (see ~/nas-drive/docs/open-tasks.md)")

        # The watcher's log, last 7 days: failures, each marked resolved where the state says so.
        # "last_ingest" is the last shoot it finished; "last_poll" is the newest timestamped line,
        # which the watcher writes at least once an hour (a "poll:" line) even when nothing changed.
        recent, last, last_poll = [], None, None
        week = datetime.now().astimezone() - timedelta(days=7)
        log_mtime = None
        try:
            with open(ingest_log, "rb") as fh:
                log_mtime = datetime.fromtimestamp(os.fstat(fh.fileno()).st_mtime).astimezone()
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 600_000))
                tail = fh.read().decode("utf-8", "replace").splitlines()[1:]
        except OSError:
            tail = []
        done_after: dict[str, str] = {}
        for line in tail:
            m = re.match(r"^\[([^\]]+)\] (.*)$", line)
            if not m:
                continue
            try:
                at = datetime.fromisoformat(m.group(1))
            except ValueError:
                continue
            last_poll = at if last_poll is None or at > last_poll else last_poll
            msg = m.group(2)
            if msg.startswith("poll:"):          # the heartbeat: never a failure, whatever it says
                continue
            if msg.startswith("done: "):
                done_after[msg[6:].split(" -> ")[0]] = m.group(1)
                last = {"at": at.isoformat(timespec="seconds"), "shoot": os.path.basename(msg[6:].split(" -> ")[0])}
            if at < week or not ("FAILED" in msg or msg.startswith("ABORT")):
                continue
            step = "inbox" if msg.startswith("ABORT") else msg.split(" ", 1)[0]
            folder = (re.search(r" for (\S+)", msg) or [None, ""])[1]
            recent.append({"at": at.isoformat(timespec="seconds"), "step": step, "folder": folder, "what": msg[:160]})
        for r in recent:
            r["resolved"] = {"embed": not unindexed, "embed-images": not nopic, "faces": not noface, "faces-group": not ungrouped, "geotag": not ungeo, "shotinfo": not noshot, "daysum": not unsummed,
                             "inbox": check_mount and not mount}.get(
                r["step"], bool(r["folder"]) and done_after.get(r["folder"], "") > r["at"])
        if log_mtime is not None:
            # A single run can write no timestamped line for hours (a backlog ran 8 hours in
            # October) but it writes the log all the while, so the file's own time counts too.
            alive = max(last_poll, log_mtime) if last_poll else log_mtime
            silent = datetime.now().astimezone() - alive
            if silent > timedelta(hours=2):
                alert("bad", f"Ingest watcher hasn't run for {int(silent.total_seconds() // 3600)} hours",
                      "Nothing has been written to its log since "
                      f"{alive.strftime('%a %d %b %H:%M')}; it normally writes a line at least once an hour.",
                      "systemctl --user status photo-cull-ingest.timer photo-cull-ingest.service; "
                      "tail ~/photo-culling/trial_out/ingest_watch.log")
        for step in ("run", "export"):
            open_ = [r for r in recent if r["step"] == step and not r["resolved"]]
            if open_:
                alert("bad", f"Ingest {step} failing", f"{len(open_)} failure{'s' if len(open_) > 1 else ''} this week, last for "
                      f"{os.path.basename(open_[-1]['folder'])}; it retries every 15 minutes.", "tail ~/photo-culling/trial_out/ingest_watch.log")
        # The nightly backup (ops/backup.sh) leaves what it did in backup_status.
        backup = {"at": None, "ok": None, "last_ok_at": None, "folder": None, "push_ok": None}
        backup_fix = "tail ~/photo-culling/trial_out/backup.log"
        run_now = "systemctl --user start culling-bay-backup.service"
        try:
            bk = json.loads(backup_status.read_text(encoding="utf-8"))
            if not isinstance(bk, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            bk = None
            alert("warn", "No backup yet", "Phone decisions and the photo index are on this PC's disk only.", run_now)
        except (OSError, ValueError):
            bk = None
            alert("warn", "Backup status unreadable", f"{backup_status.name} is not valid, so nothing says whether "
                  "the last backup worked.", run_now)
        if bk is not None:
            def when(v):
                try:
                    t = datetime.fromisoformat(v)
                except (TypeError, ValueError):
                    return None
                return t if t.tzinfo else t.astimezone()
            push = bk.get("push") if isinstance(bk.get("push"), dict) else {}
            ran = when(bk.get("at"))
            good = when(bk.get("last_ok_at")) or (ran if bk.get("ok") is True else None)
            backup.update({"at": bk.get("at"), "ok": bk.get("ok"), "folder": bk.get("folder"),
                           "last_ok_at": good.isoformat(timespec="seconds") if good else None,
                           "push_ok": push.get("ok")})
            if bk.get("ok") is False:
                alert("bad", f"Last backup failed: {bk.get('error') or 'no reason recorded'}"[:200],
                      "Nothing new was saved by that run." + (f" The last good backup was on {good.date().isoformat()}."
                                                              if good else " No backup has worked yet."),
                      f"{backup_fix}, then {run_now}")
            if good is not None:
                days = (datetime.now().astimezone() - good).days
                if days >= 2:
                    alert("bad" if days >= 4 else "warn", f"Backup is {days} days old",
                          f"The last good backup was on {good.date().isoformat()}. The timer runs a backup every "
                          "night the PC is on.", f"{backup_fix}, then {run_now}")
            if push.get("ok") is False:
                alert("warn", f"GitHub push didn't go through: {push.get('message') or 'no reason recorded'}"[:200],
                      "The newest commits are on this PC only.",
                      "cd ~/photo-culling && git status -sb  (the reason is also in trial_out/backup.log)")
        status = "bad" if any(a["level"] == "bad" for a in alerts) else "warn" if alerts else "ok"
        return {
            "status": status, "alerts": alerts, "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "index": {"ok": ok, "unindexed": unindexed, "no_picture": nopic, "no_shot_info": noshot, "ungeotagged": ungeo, "unsummarised": len(unsummed),
                      "days": len(folders), "caption_errors": errored, "retrying": len(retrying),
                      "unreadable": len(unreadable), "acknowledged_unreadable": acknowledged,
                      "unreadable_files": [{"path": r["path"], "size": r["size"],
                                            "error": r["error_msg"] or r["error_class"]} for r in unreadable[:100]],
                      "raw_damaged": len(raw_damaged), "acknowledged_raw_damaged": acknowledged_raw_damaged,
                      "raw_unsupported": raw_unsupported, "raw_unchecked": raw_unchecked,
                      "raw_damaged_files": [{"path": r["path"], "size": r["size"], "error": r["raw_check_msg"]}
                                            for r in raw_damaged[:100]]},
            "model": model, "last_ingest": last, "recent": recent[-8:],
            "backup": backup,
            "last_poll": last_poll.isoformat(timespec="seconds") if last_poll else None,
        }

    @bp.route("/api/pipeline-health")
    def api_pipeline_health():
        """For the Pi status page: problems in the photo pipeline that don't stop the ingest, so
        never turn its systemd unit red. The search model vanished from Ollama in Aug 2026 and
        1,625 photos went unindexed for seven weeks unnoticed. Each alert reads the pipeline's
        current state, not the log, so it clears itself once fixed; the log only adds history."""
        timer_active = ingest_timer_status()["active"] if ingest_timer_status is not None else None
        mount = inbox_problem() if check_mount else None
        has_clip = (pc.CLIP_DIR / "visual" / "model.onnx").exists()
        has_face = (pc.FACE_DIR / "detection" / "model.onnx").exists()
        stamp = (
            db_stamp(),
            small_file_sig(backup_status),
            small_file_sig(known_unreadable),
            small_file_sig(ingest_log),
            timer_active,
            mount,
            has_clip,
            has_face,
        )
        now = time.monotonic()
        with pipeline_health_lock:
            if (HEALTH_TTL_S > 0 and pipeline_health_cache["body"] is not None
                    and stamp == pipeline_health_cache["stamp"]
                    and now - pipeline_health_cache["at"] < HEALTH_TTL_S):
                perf.note(health_cache="hit")
                return jsonify(pipeline_health_cache["body"])
            body = compute_pipeline_health(timer_active, mount, has_clip, has_face)
            pipeline_health_cache["stamp"] = stamp
            pipeline_health_cache["at"] = time.monotonic()
            pipeline_health_cache["body"] = body
            perf.note(health_cache="miss")
            return jsonify(body)

    # ---------------------------------------------------------------- routes: timing
    @bp.route("/api/perf", methods=["POST"])
    @guarded
    def api_perf():
        """Measurements from the phone pages (image load times, swipe-to-photo, ...), written
        to the timing log as kind "client". See review/perf.py."""
        items = (request.get_json(silent=True) or {}).get("items")
        if not isinstance(items, list):
            return jsonify({"error": "items must be a list"}), 400
        return jsonify({"logged": perf.client_lines(items, request.remote_addr, request.headers.get("User-Agent", ""))})

    # ---------------------------------------------------------------- routes: gallery
    # A read-only view for finding and showing photos (static/m/gallery.html). Nothing here
    # writes decisions; Save makes a JPEG for the phone's camera roll.
    def gallery_items(ids: list[int], *, best: bool, bursts: bool) -> list[dict]:
        """Details for photos in the given order. best: only photos you picked or gave 3+
        stars, in Lightroom or on the phone. bursts: one photo per stack: its merge, or else the
        first one listed."""
        if not ids:
            return []
        snapshot = refresh_days()
        # a RAW that is on disk twice is one photo, whichever copy matched
        ids = list(dict.fromkeys(snapshot["copies"].get(i, i) for i in ids))
        tiles = snapshot["stack_tiles"] if bursts else {}
        with perf.stage("details"):
            return _gallery_items(ids, best=best, tiles=tiles)

    def _gallery_items(ids: list[int], *, best: bool, tiles: dict) -> list[dict]:
        con = db_ro()
        try:
            def load(wanted):
                return {r["rowid"]: dict(r) for r in con.execute(
                    f"SELECT rowid, path, filename, size, capture_ts, camera, lens, caption, place FROM images "
                    f"WHERE rowid IN ({','.join('?' * len(wanted))})", wanted)}
            rows = load(ids)
            # A search can match only the source RAWs of a merge, whose tile shows the merge.
            merges = {t["lead"] for r in rows.values() if (t := tiles.get(r["path"])) and t["merged"]}
            if merges - rows.keys():
                rows.update(load(sorted(merges - rows.keys())))
        finally:
            con.close()
        paths = [r["path"] for r in rows.values()]
        con = anno_db()
        try:
            q = ",".join("?" * len(paths))
            lr = {r["path"]: (r["pick"], r["rating"]) for r in con.execute(
                f"SELECT path, pick, rating FROM lr_state WHERE path IN ({q})", paths)}
            phone = {r["path"]: (r["flag"], r["stars"]) for r in con.execute(
                f"SELECT path, flag, stars FROM cull_decisions WHERE path IN ({q})", paths)}
        finally:
            con.close()

        def item(rid, tile):
            """The photo as the apps get it, or None when Best leaves it out."""
            r = rows.get(rid)
            if not r:
                return None
            pick, rating = lr.get(r["path"], (0, 0))
            flag, stars = phone.get(r["path"], (None, 0))
            stars = max(rating or 0, stars or 0)
            picked = pick == 1 or flag == "pick"
            rejected = pick == -1 or flag == "reject"
            if best and (rejected or not (picked or stars >= 3)):
                return None
            day = day_of(r["path"])
            return {"id": rid, "day": day, "date": day_date(day) if day else None,
                    "ts": r["capture_ts"], "file": r["filename"], "bytes": r["size"], "camera": r["camera"],
                    "lens": r["lens"], "caption": r["caption"], "place": r["place"],
                    "stars": stars, "picked": picked, "rejected": rejected,
                    "raw": Path(r["path"]).suffix.lower() in stacks.RAW_EXTENSIONS,
                    "stack": {"count": len(tile["frames"]), "merged": tile["merged"]}
                    if tile and len(tile["frames"]) > 1 else None}

        out, seen = [], set()
        for rid in ids:
            tile = tiles.get(rows[rid]["path"]) if rid in rows else None
            if tile and tile["key"] in seen:
                continue
            photo = (item(tile["lead"], tile) if tile and tile["merged"] else None) or item(rid, tile)
            if photo is None:
                continue
            if tile:
                seen.add(tile["key"])
            out.append(photo)
        return out

    # --------------------------------------------------------------- practice
    @bp.get("/api/practice")
    def api_practice():
        configured, error = load_practice_file()
        if error:
            return jsonify(challenges=[], error=error)

        matched = []
        missing = 0
        if configured:
            con = db_ro()
            try:
                for challenge in configured:
                    row = con.execute("SELECT rowid FROM images WHERE path=? LIMIT 1", (challenge["path"],)).fetchone()
                    if row is None:
                        missing += 1
                    else:
                        matched.append((challenge, row["rowid"]))
            finally:
                con.close()

        # the very files the challenges name, so not gallery_items, which shows one of a RAW's copies
        photos = {p["id"]: p for p in _gallery_items([rowid for _, rowid in matched], best=False, tiles={})} if matched else {}
        con = anno_db()
        try:
            states = {r["id"]: dict(r) for r in con.execute("SELECT * FROM practice_state")}
        finally:
            con.close()

        out = []
        for challenge, rowid in matched:
            photo = photos.get(rowid)
            if photo is None:
                missing += 1
                continue
            item = {k: v for k, v in challenge.items() if k != "path"}
            state = states.get(challenge["id"], {})
            item.update({"photo": photo,
                         "status": state.get("status", "todo"),
                         "note": state.get("note", ""),
                         "updated_at": state.get("updated_at"),
                         "downloaded_at": state.get("downloaded_at"),
                         "done_at": state.get("done_at")})
            out.append(item)
        # A companion whose parent is missing from this answer stands alone, so null the link.
        present = {item["id"] for item in out}
        for item in out:
            item["needs_desktop"] = item.get("needs_desktop", False)
            item["desktop_reason"] = item.get("desktop_reason")
            if item.get("companion_of") not in present:
                item["companion_of"] = None
        for item in out:
            item["companions"] = [o["id"] for o in out if o["companion_of"] == item["id"]]
        return jsonify(challenges=out, missing=missing)

    # --------------------------------------------------------------- find in Lightroom
    @bp.get("/api/find-in-lightroom")
    def api_find_in_lightroom():
        """Which Lightroom Classic photo this is and whether it is on the phone. `id` (a library photo)
        or `name` + `date` (a published Highlights file). Read only; never asks the Mac."""
        raw_id, name, day = request.args.get("id"), request.args.get("name"), request.args.get("date")
        rowid = None
        if raw_id is not None:
            if not raw_id.isdigit():
                return jsonify(error="id must be a photo id"), 400
            rowid = int(raw_id)
        elif not name or len(name) > 300 or (day and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)):
            return jsonify(error="give id, or name and date"), 400
        images, con = db_ro(), anno_db()
        try:
            return jsonify(find_in_lightroom.find(images, con, inbox, time.time(), rowid=rowid, name=name, date=day))
        finally:
            images.close()
            con.close()

    @bp.get("/api/waiting")
    def api_waiting():
        """What has not reached Lightroom yet, and why, for Photo Workflow. Read only; never asks the Mac."""
        images, con = db_ro(), anno_db()
        try:
            return jsonify(waiting.report(
                images, con, inbox, time.time(), imported_sql=IMPORTED, overdue_sql=OVERDUE_QUEUED_SQL,
                cutoff=resend_cutoff(), root=LIBRARY_ROOT, inbox_ready=inbox_problem() is None))
        finally:
            images.close()
            con.close()

    @bp.post("/api/practice/<path:cid>")
    @guarded
    def api_practice_update(cid):
        configured, error = load_practice_file()
        if error or not any(c["id"] == cid for c in configured):
            return jsonify(error="unknown practice challenge"), 404
        body = request.get_json(silent=True) or {}
        if not body or set(body) - {"status", "note"}:
            return jsonify(error="body must contain status or note"), 400
        if "status" in body and (not isinstance(body["status"], str) or
                                  body["status"] not in {"todo", "downloaded", "done", "skipped"}):
            return jsonify(error="status must be todo, downloaded, done, or skipped"), 400
        if "note" in body and not bounded_text(body["note"], 2000):
            return jsonify(error="note must be a string up to 2000 characters"), 400

        con = anno_db()
        try:
            con.execute("BEGIN IMMEDIATE")
            old = con.execute("SELECT * FROM practice_state WHERE id=?", (cid,)).fetchone()
            old_state = dict(old) if old else {"status": "todo", "note": "", "updated_at": None,
                                                "downloaded_at": None, "done_at": None}
            requested = body.get("status", old_state["status"])
            status = "done" if old_state["status"] == "done" and requested == "downloaded" else requested
            note = body.get("note", old_state["note"])
            updated_at = now_iso()
            downloaded_at = old_state["downloaded_at"]
            if requested == "downloaded" and downloaded_at is None:
                downloaded_at = updated_at
            done_at = old_state["done_at"]
            if status == "done":
                done_at = done_at or updated_at
            else:
                done_at = None
            con.execute("INSERT INTO practice_state(id,status,note,updated_at,downloaded_at,done_at) "
                        "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                        "status=excluded.status,note=excluded.note,updated_at=excluded.updated_at, "
                        "downloaded_at=excluded.downloaded_at,done_at=excluded.done_at",
                        (cid, status, note, updated_at, downloaded_at, done_at))
            con.commit()
            state = {"id": cid, "status": status, "note": note, "updated_at": updated_at,
                     "downloaded_at": downloaded_at, "done_at": done_at}
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        return jsonify(ok=True, **state)

    def gallery_flags():
        return request.args.get("best") == "1", request.args.get("bursts", "1") == "1"

    @bp.route("/api/gallery/search")
    def api_gallery_search():
        q = request.args.get("q", "").strip()[:200]
        if not q:
            return jsonify({"error": "missing q"}), 400
        best, bursts = gallery_flags()
        found = finder.photos(q)
        return jsonify(dict(found, photos=gallery_items(found.pop("ids"), best=best, bursts=bursts)))

    @bp.route("/api/gallery/like/<int:rowid>")
    def api_gallery_like(rowid):
        best, bursts = gallery_flags()
        found = finder.like_photos(rowid)
        if found is None:
            return jsonify({"error": "no such photo"}), 404
        return jsonify(dict(found, photos=gallery_items(found.pop("ids"), best=best, bursts=bursts)))

    @bp.route("/api/gallery/day/<path:day>")
    def api_gallery_day(day):
        rows = day_rows(day)
        if not rows:
            return jsonify({"error": "no such day"}), 404
        best, bursts = gallery_flags()
        stack = request.args.get("stack", type=int)     # only the frames of the stack this photo is in
        copies = stacks.raw_copies(rows)
        ids, tiles = [r["rowid"] for r in rows if r["rowid"] not in copies], {}
        if stack is not None:
            stack = copies.get(stack, stack)
            path = next((r["path"] for r in rows if r["rowid"] == stack), None)
            if path is None:
                return jsonify({"error": "no such photo"}), 404
            sts = stacks.attach_merges(opened_day_stacks(day, rows), day_merges(day))
            tile = tiles_of(day, sts).get(path)
            ids = tile["frames"] if tile else [stack]
            best = False
        elif bursts:
            sts = stacks.attach_merges(opened_day_stacks(day, rows), day_merges(day))
            tiles = tiles_of(day, sts)
            # the lead first: Best shows another frame only when the lead is not one of the best
            ids = [i for s in sts for i in [s["lead"], *(f["id"] for f in s["frames"] if f["id"] != s["lead"])]]
        photos = _gallery_items(ids, best=best, tiles=tiles)
        if stack is None:   # a stack keeps its own order: the merge, then its frames as shot
            photos.sort(key=lambda p: (p["ts"] or 0, p["id"]))
        return jsonify({"day": day, "date": day_date(day), "summary": day_summaries().get(f"{LIBRARY_ROOT}/{day}"),
                        "photos": photos})

    def photo_path(rowid: int) -> str | None:
        """A photo's path, for a log line about a failure; None if it can't be read."""
        try:
            con = db_ro()
            try:
                r = con.execute("SELECT path FROM images WHERE rowid=?", (rowid,)).fetchone()
            finally:
                con.close()
            return r["path"] if r else None
        except Exception:  # noqa: BLE001 - the log line is a courtesy
            return None

    render_cond = threading.Condition()
    render_cache = collections.OrderedDict()
    render_bytes = 0
    rendering = {}
    prepare_pending = collections.deque()
    prepare_thread = None

    def expire_renders(now):
        nonlocal render_bytes
        while render_cache:
            expires, size, _ = next(iter(render_cache.values()))
            if expires > now and render_bytes <= RENDER_CACHE_BYTES:
                break
            key, _ = render_cache.popitem(last=False)
            render_bytes -= size
            memory.forget(key)

    def drop_render(key, result):
        nonlocal render_bytes
        with render_cond:
            kept = render_cache.get(key)
            if kept is not None and kept[2] is result:
                del render_cache[key]
                render_bytes -= kept[1]

    def auto_cost(path):
        """An Auto render's peak. A file whose header can't be read is counted as a 42 MP one."""
        try:
            if (cost := raw_render.merge_cost(path)) is not None:
                return cost * 2                        # 16 bits a colour, then the Auto look's own copy
            import rawpy
            with rawpy.imread(str(path)) as raw:
                size = raw_render.pixels(raw)
        except Exception:  # noqa: BLE001 - the render itself reports what is wrong
            size = 42_400_000
        return decode_memory.raw_cost(path, size) + size * AUTO_EXTRA

    def start_prepare_worker():
        nonlocal prepare_thread
        if prepare_thread is None:
            prepare_thread = threading.Thread(target=prepare_worker, daemon=True, name="export-prepare")
            prepare_thread.start()
        render_cond.notify()

    def render_faces(path):
        con = db_ro()
        try:
            return [
                (float(f["x0"]), float(f["y0"]), float(f["x1"]), float(f["y1"]), float(f["score"]))
                for f in con.execute(
                    "SELECT x0, y0, x1, y1, score FROM faces WHERE path=? AND score >= 0.65 "
                    "AND face_version <> ?",      # a pet's box is not a face for the backlit fill
                    (path, pc.PET_VERSION),
                )
            ] or None
        except sqlite3.OperationalError:
            return None
        finally:
            con.close()

    def auto_render(rowid, path, edge, *, background=False):
        """Share one render between the worker and any requests for the same photo and size."""
        nonlocal render_bytes
        key = (rowid, edge, "auto")
        cache_status = "miss"
        while True:
            with render_cond:
                expire_renders(time.monotonic())
                cached = render_cache.get(key)
                if cached is not None:
                    _, _, (im, info, encode_lock) = cached
                    perf.note(render_cache="hit" if cache_status == "miss" else cache_status,
                              gpu=info["gpu"], decode=info["decode"])
                    return im, encode_lock
                running = rendering.get(key)
                if running is None:
                    rendering[key] = done = Future()
                    break
            if background:
                return None
            cache_status = "wait"
            with perf.stage("render_wait"):
                try:
                    im, info, encode_lock = running.result()
                except Exception:
                    continue              # retry a failed speculative render on demand
            perf.note(render_cache="wait", gpu=info["gpu"], decode=info["decode"])
            return im, encode_lock
        try:
            perf.note(render_cache=cache_status)
            faces = render_faces(path)
            slots = contextlib.nullcontext() if background else decode_slots
            with slots, memory.reserve(auto_cost(path), background):
                im, info = gpu_export.render_auto(Path(path), faces=faces, edge=edge)
            # Pillow temporarily stores encoder options on the Image during save().
            encode_lock = threading.Lock()
            result = (im, info, encode_lock)
            perf.note(gpu=info["gpu"], decode=info["decode"])
            for stage in ("auto_decode", "auto_look", "resize", "auto_unpack"):
                if stage in info:
                    perf.record_stage(stage, info[stage])
            with render_cond:
                size = im.width * im.height * 4    # Pillow's in-memory RGB uses four bytes per pixel
                if size <= RENDER_CACHE_BYTES:
                    now = time.monotonic()
                    render_cache[key] = (now + RENDER_TTL_S, size, result)
                    render_bytes += size
                    memory.keep(key, size, functools.partial(drop_render, key, result))
                    expire_renders(now)
                    if render_cache:
                        start_prepare_worker()
                del rendering[key]
                done.set_result(result)
            return im, encode_lock
        except BaseException as error:
            with render_cond:
                del rendering[key]
                done.set_exception(error)
            raise

    def prepare_worker():
        while True:
            with render_cond:
                while not prepare_pending:
                    now = time.monotonic()
                    expire_renders(now)
                    delay = next(iter(render_cache.values()))[0] - now if render_cache else None
                    render_cond.wait(timeout=delay)
                rid, path, edge, auto = prepare_pending.popleft()
            try:
                if auto:
                    auto_render(rid, path, edge, background=True)
                else:
                    warm_decode(path)
            except Exception as error:
                log.warning("Export preparation failed for %r (%s)", Path(path).name, type(error).__name__)

    @bp.post("/api/export/prepare")
    def api_export_prepare():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("ids"), list):
            abort(400, description="ids must be a list")
        size = data.get("s", "full")
        if size not in ("large", "full"):
            abort(400, description="s must be large or full")
        auto = data.get("look") == "auto"
        ids = []
        for rid in data["ids"]:
            if sqlite_int(rid) and rid > 0 and rid not in ids:
                ids.append(rid)
                if len(ids) == PREPARE_ASK:
                    break
        found = {}
        if ids:
            con = db_ro()
            try:
                found = dict(con.execute(
                    f"SELECT rowid, path FROM images WHERE status='ok' AND rowid IN ({','.join('?' * len(ids))})",
                    ids).fetchall())
            finally:
                con.close()
        pending = [(rid, found[rid], EXPORT_EDGES[size], auto) for rid in ids
                   if rid in found and Path(found[rid]).suffix.lower() in stacks.RAW_EXTENSIONS]
        with render_cond:
            prepare_pending.clear()
            prepare_pending.extend(pending)
            if pending:
                start_prepare_worker()
        return jsonify(queued=len(pending)), 202

    def export_jpeg(rowid: int, edge: int | None, *, keep_gps: bool = True,
                    look: str | None = None) -> tuple[bytes, str] | None:
        """A JPEG with the capture time and optional GPS. edge: longest side, None = full size."""
        con = db_ro()
        try:
            r = con.execute("SELECT path, filename, capture_ts, gps_lat, gps_lon FROM images WHERE rowid=?",
                            (rowid,)).fetchone()
        finally:
            con.close()
        if not r:
            return None
        src = Path(r["path"])
        apply_auto = look == "auto" and src.suffix.lower() in stacks.RAW_EXTENSIONS
        if apply_auto:
            im, encode_lock = auto_render(rowid, r["path"], edge)
        else:
            encode_lock = contextlib.nullcontext()
            im = None
        exif = Image.Exif()
        if r["capture_ts"]:
            stamp = datetime.fromtimestamp(r["capture_ts"]).strftime("%Y:%m:%d %H:%M:%S")
            exif[306] = stamp                               # DateTime
            exif.get_ifd(0x8769)[36867] = stamp             # DateTimeOriginal
            exif.get_ifd(0x8769)[36868] = stamp             # DateTimeDigitized
        if keep_gps and r["gps_lat"] is not None and r["gps_lon"] is not None:
            def dms(v):
                v = abs(v)
                d = int(v)
                m = int((v - d) * 60)
                return (d, m, round(((v - d) * 60 - m) * 60, 4))
            gps = exif.get_ifd(0x8825)
            gps[1], gps[2] = ("N" if r["gps_lat"] >= 0 else "S"), dms(r["gps_lat"])
            gps[3], gps[4] = ("E" if r["gps_lon"] >= 0 else "W"), dms(r["gps_lon"])
        buf = io.BytesIO()
        options = {} if keep_gps else {"comment": b""}
        with contextlib.ExitStack() as held:
            if im is None:
                frame = full_decode(r["path"])
                held.enter_context(memory.claim(frame.size // 3 * 4))
                with perf.stage("resize"):
                    im = shrink(frame, edge or max(frame.shape))
                del frame
            with perf.stage("encode"), encode_lock:
                im.save(buf, "JPEG", quality=92, exif=exif, **options)
        return buf.getvalue(), Path(r["filename"]).stem + ".jpg"

    @bp.route("/api/export/<int:rowid>")
    def api_export(rowid):
        """?s=full (default) or large (3000 px, also the viewer's zoom image) for a JPEG; ?s=original
        for the file exactly as it is on the NAS, RAWs included, always as a download; ?dl=1 to download."""
        size = request.args.get("s", "full")
        edge = EXPORT_EDGES.get(size)
        how = "attachment" if request.args.get("dl") == "1" else "inline"
        keep_gps = request.args.get("gps") != "0"
        if edge is None:
            con = db_ro()
            try:
                r = con.execute("SELECT path, filename FROM images WHERE rowid=?", (rowid,)).fetchone()
            finally:
                con.close()
            if r and not keep_gps:
                kind = AS_IS.get(Path(r["path"]).suffix.lower())
                if kind:
                    try:
                        Path(r["path"]).stat()
                        return location_free_export(
                            r["path"], r["filename"], kind, size == "original" or how == "attachment")
                    except (OSError, ValueError, subprocess.SubprocessError) as e:
                        if storage_failure(e):
                            return decode_failed(pc, rowid, r["path"], e)
                        log.warning("location removal failed for photo %s (%s)", rowid, type(e).__name__)
                        return jsonify(error="location could not be removed"), 415
                if size == "original":
                    return jsonify(error="location removal is unavailable for this original format"), 415
            try:
                if r and size == "original":   # e.g. a RAW to edit in Lightroom or Darkroom on the phone
                    perf.note(served="original")
                    kind = AS_IS.get(Path(r["path"]).suffix.lower(), "application/octet-stream")
                    return send_file(r["path"], mimetype=kind, as_attachment=True, download_name=r["filename"],
                                     max_age=3600)
                # a phone or camera JPEG/HEIC goes as it is, with all its own metadata
                if r and Path(r["path"]).suffix.lower() in AS_IS:
                    perf.note(served="as-is")
                    return send_file(r["path"], mimetype=AS_IS[Path(r["path"]).suffix.lower()], max_age=3600,
                                     as_attachment=how == "attachment", download_name=r["filename"])
            except OSError as e:
                return decode_failed(pc, rowid, r["path"], e)
        try:
            with perf.stage("decode_wait"):
                export_slots.acquire()
            try:
                made = export_jpeg(rowid, edge, keep_gps=keep_gps, look=request.args.get("look"))
            finally:
                export_slots.release()
        except Exception as e:
            return decode_failed(pc, rowid, photo_path(rowid), e)
        if made is None:
            return jsonify({"error": "not found"}), 404
        data, name = made
        resp = Response(data, mimetype="image/jpeg")
        resp.headers["Content-Disposition"] = f'{how}; filename="{name}"'
        resp.headers["Cache-Control"] = "max-age=3600"
        return resp if keep_gps else confirm_location_removed(resp)

    info_cache: collections.OrderedDict[int, dict] = collections.OrderedDict()
    info_lock = threading.Lock()

    def read_tags(path: str) -> dict:
        """The photo's own tags, by exiftool (it reads RAWs, HEIC and JPEG alike). OSError when the
        file can't be reached, ValueError when exiftool can't read it."""
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        out = subprocess.run(["exiftool", "-j", "-q", "-q", *[f"-{t}" for t in INFO_TAGS], path],
                             capture_output=True, timeout=15, check=False)
        try:
            tags = json.loads(out.stdout or b"[]")
        except ValueError:
            tags = []
        if not tags or not isinstance(tags[0], dict):
            raise ValueError((out.stderr or b"").decode("utf-8", "replace").strip()[:120] or "no tags")
        return tags[0]

    @bp.route("/api/info/<int:rowid>")
    def api_info(rowid):
        """The usual camera details of one photo, for the app's (i) sheet: file, size, camera and
        lens, exposure, when and where. Read from the file itself when first asked (the index keeps
        none of them) and kept in memory. Values the file lacks are null."""
        if not 0 < rowid < 2 ** 63:
            return jsonify({"error": "not found"}), 404
        with info_lock:
            if rowid in info_cache:
                info_cache.move_to_end(rowid)
                perf.note(info_cache="hit")
                return jsonify(info_cache[rowid])
        con = db_ro()
        try:
            r = con.execute("SELECT path, filename, place FROM images WHERE rowid=?", (rowid,)).fetchone()
        finally:
            con.close()
        if r is None:
            return jsonify({"error": "not found"}), 404
        try:
            with perf.stage("exiftool"):
                t = read_tags(r["path"])
        except (OSError, subprocess.TimeoutExpired):
            if request.args.get("soft") == "1":
                return jsonify({"available": False})
            return jsonify({"error": "photo storage unavailable"}), 503
        except ValueError as e:
            if request.args.get("soft") == "1":
                return jsonify({"available": False})
            log.warning("info: exiftool could not read photo %s (%s): %s", rowid, r["filename"], e)
            return jsonify({"error": f"could not read this file's details: {e}"}), 415

        def num(key):
            v = t.get(key)
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        def text(key):
            v = t.get(key)
            if v is None or isinstance(v, bool):
                return None
            return str(v).strip() or None

        make, model = text("Make"), text("Model")
        # "SONY" + "ILCE-7RM3" -> "Sony ILCE-7RM3"; "Canon" + "Canon EOS R6" -> "Canon EOS R6";
        # "NIKON CORPORATION" + "NIKON D5100" -> "NIKON D5100".
        brand = make.split()[0] if make else None
        if brand and brand.isupper() and len(brand) > 3:
            brand = brand.title()
        if model and brand and model.lower().startswith(brand.lower()):
            camera = model
        else:
            camera = " ".join(x for x in (brand, model) if x) or None
        lens = text("LensModel") or (text("LensID") if text("LensID") and not text("LensID").isdigit() else None)
        taken = text("DateTimeOriginal")
        if taken and text("SubSecTimeOriginal"):
            taken = f"{taken}.{text('SubSecTimeOriginal')}"
        lat, lon = num("GPSLatitude"), num("GPSLongitude")
        info = {
            "id": rowid, "file": r["filename"], "format": text("FileType"), "bytes": num("FileSize"),
            "width": num("ImageWidth"), "height": num("ImageHeight"), "megapixels": num("Megapixels"),
            "camera": camera, "make": make, "model": model, "lens": lens,
            "iso": num("ISO"), "shutter_s": num("ExposureTime"), "aperture": num("FNumber"),
            "focal_mm": num("FocalLength"), "focal_35mm": num("FocalLengthIn35mmFormat"),
            "ev": num("ExposureCompensation"), "program": text("ExposureProgram"),
            "metering": text("MeteringMode"), "flash": text("Flash"), "white_balance": text("WhiteBalance"),
            "focus_mode": text("FocusMode"), "taken": taken, "offset": text("OffsetTimeOriginal"),
            "gps": [lat, lon] if lat is not None and lon is not None else None, "place": r["place"],
        }
        with info_lock:
            info_cache[rowid] = info
            while len(info_cache) > INFO_CACHE:
                info_cache.popitem(last=False)
        return jsonify(info)

    @bp.route("/api/ping")
    def api_ping():
        """The iPhone app's connection check: 204 and no body. It touches no database or file, so
        an answer means only that the PC can be reached."""
        return "", 204

    @bp.route("/api/warm")
    def api_warm():
        """Decode-ahead on request. A day saved on the phone (offline days) shows its cards from
        the phone's own copy, so their pictures never reach this server and nothing starts the
        RAWs' full decodes: the first 1:1 check of each card then waited ~1.4 s for one. The app
        names the photo on screen and the next one instead (`ids=12,13`, most urgent first, at
        most WARM_ASK). Each known RAW is queued for decode-ahead exactly as a picture request
        would queue it; unknown ids, other files and junk are skipped. 204, no body."""
        ids = []
        for part in request.args.get("ids", "").split(",")[:WARM_ASK]:
            try:
                rid = int(part)
            except ValueError:
                continue
            if 0 < rid < 2 ** 63 and rid not in ids:
                ids.append(rid)
        queued = 0
        if ids:
            con = db_ro()
            try:
                found = dict(con.execute(
                    f"SELECT rowid, path FROM images WHERE status='ok' AND rowid IN ({','.join('?' * len(ids))})",
                    ids).fetchall())
            finally:
                con.close()
            for rid in ids:
                if rid in found:
                    warm_decode(found[rid])
                    queued += 1
        perf.note(warm=queued)
        return "", 204

    def make_preview(rowid: int, path: str, edge: int, cached: Path):
        """Make a photo's missing preview JPEG at `edge` px. None on success, else an error response."""
        try:
            im = small_picture(path, edge)
            with perf.stage("encode"):
                previews.write_atomic(im, cached)
        except Exception as e:
            return decode_failed(pc, rowid, path, e)
        return None

    def small_picture(path: str, edge: int) -> Image.Image:
        """A photo at `edge` px: from a RAW's embedded preview, or the whole picture where it has none.

        A merge has none. A grid of new merges used to decode every one whole, all at once, at 0.8 to
        1.2 GB each. They take turns now, and share the decode with the 1:1 check that comes next."""
        src = Path(path)
        ext = src.suffix.lower()
        if ext == ".dng" and raw_decoder is None:
            whole = False
            with perf.stage("load"), contextlib.suppress(Exception):   # load_source reports a bad file
                whole = not raw_render.has_preview(src)
            if whole:
                frame = full_decode(path)
                with perf.stage("resize"):
                    return shrink(frame, edge)
        cost = 0
        if ext not in stacks.RAW_EXTENSIONS:
            with contextlib.suppress(Exception), Image.open(src) as im:   # load_source reports a bad file
                cost = im.width * im.height * decode_memory.OPENED
        with memory.reserve(cost):
            with perf.stage("load"):          # NAS read + embedded preview (or full open)
                im = pc.load_source(src)
            with perf.stage("resize"):
                return pc.to_working(im, edge)

    bp.small_picture = small_picture

    @bp.route("/api/hdr-map/<int:rowid>")
    def api_hdr_map(rowid):
        """Transparent RGBA overlay PNG for a merged HDR:
        - default (`mode=map`): soft amber (-EV highlights) and cyan (+EV shadows) contribution map.
        - `mode=clipped`: Lightroom-style hard out-of-range warning on the 0 EV base shot
          (red = blown highlights maxc>=253, blue = crushed shadows luma<=6 & minc<=2)."""
        mode = "clipped" if request.args.get("mode") == "clipped" else "map"
        if "hdr" in request.args:
            directory, role = inspection(rowid)
            if role != "hdr":
                abort(404)
            return send_from_directory(directory, mode + ".png", max_age=86400)
        out_path = cache_dir / (f"hdrclip-{rowid}.png" if mode == "clipped" else f"hdrmap-{rowid}.png")
        if not out_path.exists():
            # Find the 0 EV base RAW for this merged HDR rowid (or treat rowid itself as the base RAW)
            base_path = None
            con = db_ro()
            try:
                r = con.execute("SELECT path, filename FROM images WHERE rowid=?", (rowid,)).fetchone()
                if r is None:
                    return jsonify(error="not found"), 404
                p = r["path"]
                try:
                    m = con.execute(
                        "SELECT source_ids FROM merges WHERE (staged_path=? OR final_path=?) AND kind='hdr' AND status='ok' LIMIT 1",
                        (p, p),
                    ).fetchone()
                except sqlite3.OperationalError:
                    m = None
                if m and m["source_ids"]:
                    sids = json.loads(m["source_ids"])
                    if sids:
                        br = con.execute("SELECT path FROM images WHERE rowid=?", (sids[0],)).fetchone()
                        if br:
                            base_path = br["path"]
                if base_path is None:
                    # Fallback: pre-existing Lightroom -HDR.dng matched by stem in same folder
                    stem = re.sub(r"-hdr(?:-\d+)?$", "", Path(r["filename"]).stem, flags=re.IGNORECASE)
                    folder = str(Path(p).parent)
                    br = con.execute(
                        "SELECT path FROM images WHERE status='ok' AND path LIKE ? AND filename NOT LIKE '%-HDR.%' ORDER BY filename LIMIT 1",
                        (f"{folder}/{stem}.%",),
                    ).fetchone()
                    base_path = br["path"] if br else p
            finally:
                con.close()

            src_prev = previews.preview_path(cache_dir, base_path, IMG_EDGE["view"])
            if not src_prev.exists():
                src_prev = previews.preview_path(cache_dir, base_path, IMG_EDGE["thumb"])
            if not src_prev.exists():
                return jsonify(error="preview unavailable"), 404
            with Image.open(src_prev) as im:
                rgb = np.asarray(im.convert("RGB"), dtype=np.float32)
            luma = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
            maxc = rgb.max(axis=-1)
            h, w = luma.shape
            rgba = np.zeros((h, w, 4), dtype=np.uint8)
            if mode == "clipped":
                minc = rgb.min(axis=-1)
                blown = maxc >= 253.0
                crushed = (~blown) & (luma <= 6.0) & (minc <= 2.0)
                # Lightroom-style bright red for blown highlights, vivid blue for crushed blacks
                rgba[blown, 0] = 255
                rgba[blown, 1] = 45
                rgba[blown, 2] = 45
                rgba[blown, 3] = 215
                rgba[crushed, 0] = 37
                rgba[crushed, 1] = 99
                rgba[crushed, 2] = 235
                rgba[crushed, 3] = 215
            else:
                # Highlight recovery (-EV): clipped or near-clipped pixels in 0 EV
                hi = np.clip((np.maximum(maxc - 228.0, luma - 216.0)) / 27.0, 0.0, 1.0)
                # Shadow lift (+EV): deep crushed shadows in 0 EV
                sh = np.clip((34.0 - luma) / 28.0, 0.0, 1.0)
                # Amber/orange for -EV highlights, cyan/blue for +EV shadows
                hi_mask = hi > 0.08
                sh_mask = (sh > 0.08) & (~hi_mask)
                rgba[hi_mask, 0] = 255
                rgba[hi_mask, 1] = 107
                rgba[hi_mask, 2] = 43
                rgba[hi_mask, 3] = (hi[hi_mask] * 165.0).astype(np.uint8)
                rgba[sh_mask, 0] = 56
                rgba[sh_mask, 1] = 189
                rgba[sh_mask, 2] = 248
                rgba[sh_mask, 3] = (sh[sh_mask] * 150.0).astype(np.uint8)
            tmp = out_path.with_name(f"{out_path.name}.{uuid.uuid4().hex}.tmp")
            Image.fromarray(rgba, mode="RGBA").save(tmp, format="PNG", optimize=True)
            tmp.replace(out_path)
        resp = send_file(out_path, mimetype="image/png", max_age=86400)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @bp.route("/api/img/<int:rowid>")
    def api_img(rowid):
        if "hdr" in request.args:
            directory, role = inspection(rowid)
            ev = request.args.get("ev", 0.0, type=float)
            if ev not in hdr_render.SHIFTS:
                abort(400)
            if ev:
                suffix = hdr_render.SHIFTS[ev]
                preview = directory / f"{role}-{suffix}-view.jpg"
                if not preview.exists():
                    with Image.open(directory / f"{role}-{suffix}.jpg") as image:
                        image.draft("RGB", (1200,1200))
                        image.thumbnail((1616,1616))
                        previews.write_atomic(image, preview, quality=93)
                resp = send_from_directory(directory, preview.name, max_age=604800)
            else:
                resp = send_from_directory(directory, f"{role}-view.jpg", max_age=604800)
            resp.headers["Cache-Control"] = IMG_CACHE_CONTROL
            return resp
        edge = IMG_EDGE.get(request.args.get("s", "view"), IMG_EDGE["view"])
        con = db_ro()
        try:
            r = con.execute("SELECT path FROM images WHERE rowid=?", (rowid,)).fetchone()
        finally:
            con.close()
        if not r:
            return jsonify({"error": "not found"}), 404
        if edge == IMG_EDGE["view"] and request.args.get("warm") != "0":
            warm_decode(r["path"])                    # its 1:1 check or HD zoom is likely next
        cached = previews.preview_path(cache_dir, r["path"], edge)
        perf.note(cache="hit" if cached.exists() else "miss", size=request.args.get("s", "view"),
                  ext=Path(r["path"]).suffix.lower())
        if not cached.exists():
            failed = make_preview(rowid, r["path"], edge, cached)
            if failed:
                return failed
        resp = send_file(cached, mimetype="image/jpeg", max_age=604800)
        resp.headers["Cache-Control"] = IMG_CACHE_CONTROL
        return resp

    # ---------------------------------------------------------------- routes: people (review/people.py)
    def people_errors(fn):
        """A PeopleError becomes its JSON error and status."""
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except people.PeopleError as e:
                return jsonify(e.body), e.status
        return wrapper

    def person_or_404(st, pid):
        if pid not in st.people:
            raise people.PeopleError(404, "no such person")
        return st.people[pid]

    @bp.route("/api/people")
    def api_people():
        st = people_index.state()
        checked, ok = people_index.coverage()
        return jsonify({"people": people_index.people_json(st), "groups": st.groups[:people.GROUPS_OUT],
                        "faces_checked": checked, "photos_ok": ok})

    @bp.route("/api/people", methods=["POST"])
    @guarded
    @people_errors
    def api_people_create():
        body = request.get_json()
        pid, st = people_index.create(body.get("name"), group=body.get("group"), faces=body.get("faces"))
        return jsonify(people_index.person_json(st, pid)), 201

    @bp.route("/api/people/<int:pid>")
    @people_errors
    def api_person(pid):
        st = people_index.state()
        row = person_or_404(st, pid)
        best, bursts = gallery_flags()
        ids = people_index.photos_of(st, pid)
        return jsonify({"id": pid, "name": row["name"], "total": len(ids),
                        "photos": gallery_items(ids, best=best, bursts=bursts)})

    @bp.route("/api/people/<int:pid>", methods=["POST"])
    @guarded
    @people_errors
    def api_person_update(pid):
        body = request.get_json()
        st = people_index.update(pid, name=body.get("name"), cover=body.get("cover"), set_cover="cover" in body)
        return jsonify(people_index.person_json(st, pid))

    @bp.route("/api/people/group/<int:key>")
    @people_errors
    def api_people_group(key):
        st = people_index.state()
        if key not in st.base.group_faces:
            raise people.PeopleError(404, "no such group")
        best, bursts = gallery_flags()
        ids = people_index.group_photos(st, key)
        return jsonify({"key": key, "total": len(ids), "photos": gallery_items(ids, best=best, bursts=bursts)})

    @bp.route("/api/people/group/<int:key>/hide", methods=["POST"])
    @guarded
    @people_errors
    def api_people_group_hide(key):
        people_index.hide_group(key)
        return jsonify(ok=True)

    def page_arg(name: str, default: int, top: int | None = None) -> int:
        raw = request.args.get(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError:
            value = -1
        if value < (1 if name == "limit" else 0):
            raise people.PeopleError(400, f"{name} must be a whole number" + (" of 1 or more" if name == "limit" else ""))
        return min(value, top) if top else value

    @bp.route("/api/people/<int:pid>/faces")
    @people_errors
    def api_person_faces(pid):
        st = people_index.state()
        person_or_404(st, pid)
        return jsonify(people_index.faces_of(st, pid, page_arg("offset", 0),
                                             page_arg("limit", people.FACES_PAGE, people.FACES_PAGE_MAX)))

    @bp.route("/api/people/<int:pid>/suggestions")
    @people_errors
    def api_person_suggestions(pid):
        st = people_index.state()
        person_or_404(st, pid)
        return jsonify(people_index.suggestions_of(st, pid))

    @bp.route("/api/people/<int:pid>/doubts")
    @people_errors
    def api_person_doubts(pid):
        st = people_index.state()
        person_or_404(st, pid)
        return jsonify(people_index.doubts_of(st, pid))

    @bp.route("/api/people/<int:pid>/add", methods=["POST"])
    @guarded
    @people_errors
    def api_person_add(pid):
        body = request.get_json()
        st = people_index.add(pid, group=body.get("group"), faces=body.get("faces"))
        return jsonify(people_index.person_json(st, pid))

    @bp.route("/api/people/<int:pid>/merge", methods=["POST"])
    @guarded
    @people_errors
    def api_person_merge(pid):
        into = request.get_json().get("into")
        st = people_index.merge(pid, into)
        return jsonify(people_index.person_json(st, into))

    @bp.route("/api/people/<int:pid>/review", methods=["POST"])
    @guarded
    @people_errors
    def api_person_review(pid):
        body = request.get_json()
        st = people_index.review(pid, body.get("yes"), body.get("no"))
        return jsonify(people_index.person_json(st, pid))

    @bp.route("/api/people/<int:pid>/delete", methods=["POST"])
    @guarded
    @people_errors
    def api_person_delete(pid):
        people_index.delete(pid)
        return jsonify(ok=True)

    @bp.route("/api/faces", methods=["POST"])
    @guarded
    @people_errors
    def api_faces():
        body = request.get_json()
        action, person = body.get("action"), body.get("person")
        st = people_index.act(body.get("faces"), action, person, group=body.get("group"))
        return jsonify(people_index.person_json(st, person) if action != "ignore" else {"ok": True})

    @bp.route("/api/photo/<int:rowid>/faces")
    def api_photo_faces(rowid):
        con = db_ro()
        try:
            known = con.execute("SELECT 1 FROM images WHERE rowid=?", (rowid,)).fetchone()
        finally:
            con.close()
        if not known:
            return jsonify({"error": "not found"}), 404
        return jsonify({"faces": people_index.photo_faces(people_index.state(), rowid)})

    @bp.route("/api/face/<int:fid>")
    def api_face(fid):
        """A face's square picture, cut from the photo's `view` JPEG (made first if it isn't there; never
        the background full decode) and kept on disk, so it is cacheable like /api/img."""
        edge = FACE_EDGE.get(request.args.get("s", "small"), FACE_EDGE["small"])
        con = db_ro()
        try:
            r = con.execute("SELECT f.x0, f.y0, f.x1, f.y1, i.path, i.rowid FROM faces f JOIN images i "
                            "ON i.path = f.path WHERE f.id=? AND f.face_version IN (?, ?)",
                            (fid, pc.FACE_VERSION, pc.PET_VERSION)).fetchone()
        finally:
            con.close()
        if not r:
            return jsonify({"error": "not found"}), 404
        box = tuple(r[:4])
        key = f"f:{r['path']}:{fid}:{box[0]:.5f},{box[1]:.5f},{box[2]:.5f},{box[3]:.5f}:{edge}"
        cached = cache_dir / f"f-{hashlib.md5(key.encode()).hexdigest()}.jpg"
        perf.note(cache="hit" if cached.exists() else "miss", size=request.args.get("s", "small"))
        if not cached.exists():
            view = previews.preview_path(cache_dir, r["path"], IMG_EDGE["view"])
            if not view.exists():
                failed = make_preview(r["rowid"], r["path"], IMG_EDGE["view"], view)
                if failed:
                    return failed
            try:
                with perf.stage("crop"), Image.open(view) as im:
                    left, top, side = face_square(box, *im.size)
                    previews.write_atomic(im.convert("RGB").crop((left, top, left + side, top + side))
                                          .resize((edge, edge), Image.LANCZOS), cached)
            except Exception as e:
                return decode_failed(pc, r["rowid"], r["path"], e)
        return send_file(cached, mimetype="image/jpeg", max_age=86400)

    return bp
