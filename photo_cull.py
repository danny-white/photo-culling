#!/usr/bin/env python3
"""
Batch photo culling for a Lightroom / Sony-ARW library, backed by local Qwen3.5
vision models via Ollama.

Designed to run unattended over several nights across a large library and be
fully resumable. Every image's result — and every failure — is persisted to a
SQLite database (the source of truth), so you can:

  * stop/resume at any time (already-done images are skipped),
  * see "N ok / M pending / K errors" and grep failure classes,
  * re-drive only the failures,
  * regenerate the CSV report and XMP sidecars from the DB at any time.

Design notes (why it's built this way — validated on an 8 GB RTX 2070 S):
  * Inputs are DOWNSCALED to ~1536 px before inference. Feeding a full 42 MP
    frame OOMs the 9B model on 8 GB; at 1536 px it runs comfortably (~2.6 s warm).
  * Technical quality (sharpness, exposure) is measured with deterministic CV
    (variance-of-Laplacian + luminance histogram), NOT the VLM — the VLM
    confabulates technical flaws (it "saw" overexposure a histogram disproved).
    The VLM is used only for semantics: caption, subject, tags, aesthetics,
    eyes-closed.
  * Ollama's structured output still wraps JSON in ```fences and returns loose
    types, so responses are fence-stripped and type-coerced.

Workflow:
    python photo_cull.py run  /path/to/ARW/library        # process (resumable)
    python photo_cull.py status                           # totals + error breakdown
    python photo_cull.py export --xmp                     # write trial_out/report.csv + .xmp sidecars
    python photo_cull.py run  /path/to/library --redrive  # retry failed images

Then in Lightroom Classic: select the photos -> Metadata > Read Metadata from File.
"""

import argparse
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from xml.sax.saxutils import escape as xml_escape

import numpy as np
from PIL import Image, ImageOps
import pillow_heif

import gpu_queue

pillow_heif.register_heif_opener()

# exifread logs "File format not recognized." for ISO-BMFF raws (e.g. CR3); we fall back to
# exiftool for those, so silence that noisy per-file warning.
logging.getLogger("exifread").setLevel(logging.CRITICAL)

# ----------------------------------------------------------------------------
# Configuration (tunable)
# ----------------------------------------------------------------------------

DB_DEFAULT = "trial_out/trial.db"   # the one canonical cull DB (review/server.py, dbshell.sh, ops/ use it too)
CSV_DEFAULT = "trial_out/report.csv"   # beside the DB; ops/watch_ingest.sh writes the same file

MODEL_PRIMARY = "qwen3.5:9b"      # best quality; fits 8 GB once the image is downscaled
MODEL_FALLBACK = MODEL_PRIMARY    # 4B was removed (DAN-489); --fast and OOM downshift image size on 9B

EMBED_MODEL = "nomic-embed-text"  # text embedding model for semantic search (see `embed` subcommand)

MAX_EDGE = 1536                   # long-edge px sent to the VLM (controls VRAM + speed)
MAX_EDGE_OOM = 1024               # smaller retry if the primary size OOMs (also used by --fast)
MAX_EDGE_OOM_MIN = 768            # final smaller retry when the fallback model is the same as primary
JPEG_QUALITY = 85
NUM_CTX = 4096
KEEP_ALIVE = "60m"               # keep the model resident between images
CALL_TIMEOUT = 120               # seconds; a hung inference errors out instead of stalling the night
MAX_ATTEMPTS = 4                 # total tries per photo (the first run plus retries) before it counts as unreadable
TRANSIENT_WAIT_S = 10            # pause before the one in-run retry of a timeout / dropped connection / HTTP 5xx
PREFLIGHT_TIMEOUT = 5            # seconds Ollama gets to answer before a run starts
EXIT_OLLAMA_DOWN = 3             # `run` exit code: Ollama isn't answering or the GPU is too busy, nothing was lost, try again later
MAX_LOST_TURNS = 3               # lost GPU turns in a row before a run stops and leaves the rest for later

# Technical-quality thresholds. Sharpness (variance of Laplacian) is scene-dependent,
# so SHARP_FLOOR is deliberately low — it only catches clearly soft/blurred frames;
# fine ranking between similar frames is done relatively within a burst.
SHARP_FLOOR = 30.0
BLOWN_PCT_MAX = 5.0              # % of pixels at/near pure white before "overexposed"
BLOWN_PCT_SEVERE = 15.0
CRUSHED_PCT_MAX = 30.0          # % of pixels at/near pure black before "underexposed"
MEAN_LUM_LOW = 35              # overall very dark
MEAN_LUM_HIGH = 225           # overall very bright
MONOCHROME_SAT_MAX = 12.0    # mean HSV saturation (0-255) below which a frame reads as B&W

BURST_GAP_S = 2.0               # frames within this many seconds are grouped as a burst
PHASH_NEAR = 6                  # perceptual-hash Hamming distance treated as a near-duplicate

RAW_EXTENSIONS = {".arw", ".cr2", ".cr3", ".nef", ".raf", ".rw2", ".dng", ".orf", ".pef", ".srw"}
IMG_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff"}
ALL_EXTENSIONS = RAW_EXTENSIONS | IMG_EXTENSIONS
RAW_PATH_PATTERNS = tuple(f"*[^/]{ext}" for ext in sorted(RAW_EXTENSIONS))
RAW_PATH_SQL = "(" + " OR ".join("lower(path) GLOB ?" for _ in RAW_PATH_PATTERNS) + ")"

LABEL_FOR_VERDICT = {"keep": "Green", "review": "Yellow", "reject": "Red"}
# The verdict's colour label stays in trial.db (the review app shows it) but never leaves for
# Lightroom: Danny stripped every colour label there on 2026-10-11 and wants none back. The plugin
# TSV carries an empty label column, and sidecars no label.
EXPORT_COLOR_LABELS = False

# ----------------------------------------------------------------------------
# SQLite state store (the source of truth)
# ----------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    path            TEXT PRIMARY KEY,
    filename        TEXT,
    mtime           REAL,
    size            INTEGER,
    status          TEXT DEFAULT 'pending',   -- pending | ok | error
    attempts        INTEGER DEFAULT 0,
    error_class     TEXT,                     -- oom|timeout|json_parse|no_thumbnail|io|model
    error_msg       TEXT,
    model_used      TEXT,
    processed_at    TEXT,
    raw_check       TEXT,                      -- NULL | ok | damaged | unsupported
    raw_check_msg   TEXT,
    raw_checked_at  TEXT,                      -- UTC ISO time of the latest conclusive RAW check
    prompt_version  TEXT,                      -- sha256(VLM_PROMPT)[:12]; joins to prompts table
    harness_version TEXT,                      -- git short SHA (+ -dirty) of the code that ran

    capture_ts      REAL,                      -- epoch seconds, for burst grouping
    camera          TEXT,
    lens            TEXT,

    sharpness       REAL,
    blown_pct       REAL,
    crushed_pct     REAL,
    mean_lum        REAL,
    exposure_flag   TEXT,                      -- ok | over | under

    caption         TEXT,
    subject         TEXT,
    scene           TEXT,
    people_count    INTEGER,
    eyes_closed     INTEGER,
    aesthetic       INTEGER,
    keep_hint       INTEGER,                   -- qwen's boolean "worth keeping?"; a derive() input
    tags            TEXT,                      -- JSON array
    issues          TEXT,                      -- JSON array
    activity        TEXT,
    indoor_outdoor  TEXT,                      -- indoor | outdoor | unknown
    time_of_day     TEXT,                      -- day | golden_hour | blue_hour | night | unknown
    animals         TEXT,                      -- JSON array
    content_type    TEXT,                      -- photo | screenshot | document | graphic
    visible_text    TEXT,                      -- OCR of legible signage/text only, never guessed
    monochrome      INTEGER,                   -- CV-measured (mean HSV saturation), not VLM

    phash           TEXT,
    burst_id        INTEGER,
    burst_size      INTEGER DEFAULT 1,
    is_best_in_burst INTEGER DEFAULT 1,

    base_verdict    TEXT,                      -- per-image judgment before burst logic
    quality_stars   INTEGER,
    verdict         TEXT,                      -- effective (after burst demotion)
    color_label     TEXT,
    reason          TEXT,
    user_rating     INTEGER,                   -- your final LR star rating, read back from XMP (feedback)
    user_label      TEXT,                      -- your final LR color label, read back from XMP (feedback)
    last_attempt_at TEXT                       -- UTC ISO time of the latest tagging try, ok or not (cmd_run)
);
CREATE INDEX IF NOT EXISTS idx_status ON images(status);
CREATE INDEX IF NOT EXISTS idx_capture ON images(capture_ts);

-- Reconstructable registry: map a prompt_version hash back to the exact prompt text.
CREATE TABLE IF NOT EXISTS prompts (
    prompt_version  TEXT PRIMARY KEY,   -- sha256(prompt text)[:12], = images.prompt_version
    prompt          TEXT NOT NULL,      -- the exact VLM_PROMPT string, for reconstruction
    first_seen      TEXT                -- ISO-8601 UTC when this prompt was first registered
);

-- Per-(photo x model x prompt) VLM outputs + derived verdict, for A/B model comparison. The
-- model-INDEPENDENT facts (CV metrics, EXIF, bursts, your ratings) stay in `images`; `analyses`
-- reuses that shared CV via a path join, so only the model's judgment varies.
CREATE TABLE IF NOT EXISTS analyses (
    path            TEXT NOT NULL,
    model           TEXT NOT NULL,
    prompt_version  TEXT NOT NULL,
    harness_version TEXT,
    processed_at    TEXT,
    status          TEXT DEFAULT 'ok',        -- ok | error
    error_class     TEXT,
    error_msg       TEXT,
    caption         TEXT,
    subject         TEXT,
    scene           TEXT,
    people_count    INTEGER,
    eyes_closed     INTEGER,
    aesthetic       INTEGER,
    keep_hint       INTEGER,
    tags            TEXT,
    issues          TEXT,
    base_verdict    TEXT,
    quality_stars   INTEGER,
    verdict         TEXT,
    color_label     TEXT,
    reason          TEXT,
    duration_s      REAL,                      -- wall time of the infer_openai() call itself, for A/B speed comparisons
    PRIMARY KEY (path, model, prompt_version)
);

-- Semantic-search vectors, one row per (photo x embed_version) -- versioned the same way prompts
-- are, so changing the embed model or the text recipe (build_embed_text) just means a fresh
-- embed_version and a re-embed, never a migration. vector is float32 packed bytes (array('f')).
CREATE TABLE IF NOT EXISTS embeddings (
    path            TEXT NOT NULL,
    embed_version   TEXT NOT NULL,
    model           TEXT,
    dims            INTEGER,
    vector          BLOB,
    created_at      TEXT,
    PRIMARY KEY (path, embed_version)
);

-- Two-line summaries of each shoot folder, written by a local text model from the annotations
-- above (see cmd_daysum). input_hash covers the facts the model saw plus the prompt version, so a
-- folder that gains photos, or a new prompt, gets summarised again.
CREATE TABLE IF NOT EXISTS day_summaries (
    folder          TEXT PRIMARY KEY,          -- the shoot folder's path
    summary         TEXT,                      -- line 1: what the day was; line 2: highlights
    model           TEXT,
    version         TEXT,
    frames          INTEGER,
    input_hash      TEXT,
    created_at      TEXT
);

-- What the ingest watcher has already queued for Lightroom (export --plugin-data-append): a hash of
-- each photo's row. Visiting a shoot again then queues only the photos that are new or changed.
CREATE TABLE IF NOT EXISTS plugin_exports (
    folder          TEXT NOT NULL,             -- shoot folder and file name, the plug-in's key
    filename        TEXT NOT NULL,
    row_hash        TEXT NOT NULL,
    exported_at     TEXT,
    PRIMARY KEY (folder, filename)
);

-- Faces found in each photo (cmd_faces). id is stable once written: people/labels in
-- annotations.db point at it, so never delete-and-reinsert a photo's faces on a re-run.
CREATE TABLE IF NOT EXISTS faces (
    id            INTEGER PRIMARY KEY,
    path          TEXT NOT NULL,
    face_version  TEXT NOT NULL,
    x0 REAL, y0 REAL, x1 REAL, y1 REAL,   -- box as fractions (0..1) of the upright image, so any rendition can be cropped
    kps           TEXT,                   -- JSON [[x,y]*5] as fractions, same frame
    score         REAL,                   -- detector confidence
    sharp         REAL,                   -- Laplacian variance of the aligned 112 px face
    eye_px        REAL,                   -- eye distance in source pixels
    box_px        REAL,                   -- box width in source pixels (a pet: its crop's longer side at PET_DET_LONG)
    vector        BLOB,                   -- 512 float32, pack_vector()
    created_at    TEXT
);
CREATE INDEX IF NOT EXISTS faces_path ON faces(path);
-- One row per photo checked for faces, including photos with none, so runs are resumable.
CREATE TABLE IF NOT EXISTS faces_checked (
    path          TEXT NOT NULL,
    face_version  TEXT NOT NULL,
    faces         INTEGER,
    checked_at    TEXT,
    PRIMARY KEY (path, face_version)
);
-- Which group each face is in (cmd_faces_group). Label-blind: it never reads what Danny named, so
-- regrouping can't undo a correction. grp is the group's smallest face id; NULL = in no group.
-- One row per face at FACE_VERSION, so the table is also the set of faces the grouping saw.
CREATE TABLE IF NOT EXISTS face_groups (
    face_id       INTEGER PRIMARY KEY,
    grp           INTEGER
);
-- faces_count, faces_max_id, version (FACE_GROUP_VERSION) and computed_at of the last grouping run.
CREATE TABLE IF NOT EXISTS face_groups_meta (
    k             TEXT PRIMARY KEY,
    v             TEXT
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # readers (status/export/sqlite3) never block the running writer
    conn.execute("PRAGMA busy_timeout=5000")  # wait, don't error, on the rare commit collision
    conn.executescript(SCHEMA)
    # Upgrade DBs created before these columns were added: SCHEMA's CREATE TABLE IF NOT EXISTS
    # defines them for fresh DBs, but won't add them to an already-existing images table.
    for col, decl in (("prompt_version", "TEXT"), ("harness_version", "TEXT"),
                      ("keep_hint", "INTEGER"), ("user_rating", "INTEGER"), ("user_label", "TEXT"),
                      ("activity", "TEXT"), ("indoor_outdoor", "TEXT"), ("time_of_day", "TEXT"),
                      ("animals", "TEXT"), ("content_type", "TEXT"), ("visible_text", "TEXT"),
                      ("monochrome", "INTEGER"),
                      ("gps_lat", "REAL"), ("gps_lon", "REAL"), ("gps_checked", "INTEGER"),
                      ("place", "TEXT"),
                      # how the shot was taken, from the camera's own tags (cmd_shotinfo)
                      ("drive", "TEXT"), ("seq", "INTEGER"), ("ev", "REAL"),
                      ("af_u", "REAL"), ("af_v", "REAL"), ("shot_checked", "INTEGER"),
                      # when cmd_run last tried this photo; the watcher's retry backoff reads attempts
                      ("last_attempt_at", "TEXT"),
                      ("raw_check", "TEXT"), ("raw_check_msg", "TEXT"), ("raw_checked_at", "TEXT")):
        try:
            conn.execute(f"ALTER TABLE images ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):   # e.g. "database is locked": fail now, not on first use
                raise
    for col, decl in (("duration_s", "REAL"),):
        try:
            conn.execute(f"ALTER TABLE analyses ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    conn.commit()
    return conn


# Error rows another try can still help: not an empty file (size 0, or class 'empty') and not out
# of tries. COALESCE keeps a NULL from turning the whole test NULL, i.e. false. The rest of the
# error rows (empty, or MAX_ATTEMPTS used) are "unreadable". review/mobile.py repeats this test.
RETRYABLE_SQL = (f"status='error' AND COALESCE(size, 1) > 0 AND COALESCE(error_class, '') != 'empty' "
                 f"AND COALESCE(attempts, 0) < {MAX_ATTEMPTS}")


def under_folders_sql(folders) -> "tuple[str, list]":
    """SQL for `path` is a file somewhere under one of `folders`, and its parameters. A prefix test
    on substr, not LIKE, because folder names hold `_` and `%`."""
    parts, params = [], []
    for f in folders:
        prefix = str(f).rstrip("/") + "/"
        parts.append("substr(path, 1, ?) = ?")
        params += [len(prefix), prefix]
    return "(" + " OR ".join(parts) + ")", params


def iter_targets(folder: Path, recursive: bool, exts=ALL_EXTENSIONS):
    """The files `register_targets` would register under `folder`: supported extensions, no
    dotfiles. `folder-state` counts with this too, so its numbers match what a run queues."""
    walker = folder.rglob("*") if recursive else folder.glob("*")
    for p in walker:
        if p.name.startswith("."):        # skip dotfiles: macOS AppleDouble (._*), .DS_Store, etc.
            continue
        if not p.is_file() or p.suffix.lower() not in exts:
            continue
        yield p


def register_targets(conn: sqlite3.Connection, folder: Path, recursive: bool, exts=ALL_EXTENSIONS) -> int:
    """Insert any new/changed files as 'pending'. Returns count of newly-queued files.

    `exts` restricts which file extensions are queued (default: all supported raw/image types)."""
    queued = 0
    for p in iter_targets(folder, recursive, exts):
        st = p.stat()
        row = conn.execute("SELECT mtime, size, status FROM images WHERE path=?", (str(p),)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO images(path, filename, mtime, size, status) VALUES(?,?,?,?, 'pending')",
                (str(p), p.name, st.st_mtime, st.st_size),
            )
            queued += 1
        elif row["mtime"] != st.st_mtime or row["size"] != st.st_size:
            # file changed on disk -> reprocess, with a fresh set of tries: a restored original must
            # not inherit the attempts its empty or truncated predecessor used up
            conn.execute(
                "UPDATE images SET mtime=?, size=?, status='pending', error_class=NULL, error_msg=NULL, "
                "attempts=0, last_attempt_at=NULL, raw_check=NULL, raw_check_msg=NULL, raw_checked_at=NULL "
                "WHERE path=?",
                (st.st_mtime, st.st_size, str(p)),
            )
            queued += 1
    conn.commit()
    return queued


def upsert_result(conn: sqlite3.Connection, path: str, fields: dict):
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE images SET {cols} WHERE path=?", (*fields.values(), path))
    conn.commit()


def register_prompt(conn: sqlite3.Connection, version: str, text: str):
    """Persist the (prompt_version -> exact prompt text) pair once, so any row's prompt_version is
    reconstructable later. No-op if this version is already recorded."""
    conn.execute(
        "INSERT OR IGNORE INTO prompts(prompt_version, prompt, first_seen) VALUES(?,?,?)",
        (version, text, datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    conn.commit()


def harness_version() -> str:
    """Identity of the *code* that produced a row — derive(), the CV thresholds and the model
    params all affect outputs, not just the prompt. Short git SHA of HEAD, plus '-dirty' if
    photo_cull.py has uncommitted changes (a '-dirty' row isn't reproducible from the SHA alone).
    Falls back to a hash of this file's bytes when not in a git checkout."""
    here = Path(__file__).resolve().parent
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=here, text=True, stderr=subprocess.DEVNULL).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--", str(Path(__file__).resolve())],
            cwd=here, text=True).strip()
        return sha + ("-dirty" if dirty else "")
    except Exception:  # noqa: BLE001 - provenance must never crash a run
        try:
            return "nogit-" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
        except Exception:  # noqa: BLE001
            return "unknown"


# ----------------------------------------------------------------------------
# Image loading: ARW embedded-preview extraction / direct decode
# ----------------------------------------------------------------------------

class LoadError(Exception):
    """Raised when an image can't be read/decoded."""


def _exc_text(e: Exception) -> str:
    """Readable exception text. LibRaw raises errors whose arg is raw bytes."""
    if e.args and isinstance(e.args[0], (bytes, bytearray)):
        return e.args[0].decode(errors="replace")
    return str(e)


def _larger_preview(path: Path) -> Image.Image | None:
    """The better preview in a Lightroom merge, which LibRaw can't see. None if there isn't one."""
    try:
        import linear_dng
        pixels = linear_dng.larger_preview(path)
    except Exception:  # noqa: BLE001 - the small one still does
        return None
    return None if pixels is None else Image.fromarray(pixels)


def load_source(path: Path) -> Image.Image:
    """Return an upright RGB PIL image for `path`.

    For RAW files, extract the camera's embedded JPEG preview (near-instant, no
    demosaic). For everything else, decode directly. Orientation is normalized.
    """
    ext = path.suffix.lower()
    try:
        if ext in RAW_EXTENSIONS:
            import rawpy
            with rawpy.imread(str(path)) as raw:
                try:
                    thumb = raw.extract_thumb()
                except rawpy.LibRawNoThumbnailError:
                    rgb = raw.postprocess(half_size=True, use_camera_wb=True, no_auto_bright=False)
                    return Image.fromarray(rgb)
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    im = Image.open(io.BytesIO(thumb.data))
                else:  # BITMAP -> numpy RGB
                    im = Image.fromarray(thumb.data)
            if ext == ".dng" and max(im.size) <= 256:
                im = _larger_preview(path) or im
        else:
            im = Image.open(path)
        im = ImageOps.exif_transpose(im)   # honor orientation, then drop the tag
        return im.convert("RGB")
    except Exception as e:  # noqa: BLE001 - normalize to one error type for the pipeline
        raise LoadError(_exc_text(e)) from e


def _unpack_raw(path: Path) -> None:
    import rawpy

    # Pass an open file so OS failures during open/read surface as OSError, before LibRaw
    # parses the bytes. LibRaw can otherwise report both storage failures and damage as IO errors.
    with path.open("rb") as source, rawpy.imread(source) as raw:
        raw.unpack()
        _ = raw.raw_image_visible.shape


def check_raw(path: Path) -> tuple[str, str | None] | None:
    """Return ok, damaged, or unsupported for RAW sensor data, independent of its preview.

    Return None for non-RAW paths or OS failures.
    """
    if path.suffix.lower() not in RAW_EXTENSIONS:
        return None

    import rawpy

    try:
        _unpack_raw(path)
    except rawpy.LibRawFileUnsupportedError as e:
        return "unsupported", _exc_text(e)
    except rawpy.LibRawError as e:
        return "damaged", _exc_text(e)
    except OSError:
        return None
    return "ok", None


_EXIFTOOL_PATH = None


def _exiftool_available() -> str:
    """Cached path to the exiftool binary ('' if not installed)."""
    global _EXIFTOOL_PATH
    if _EXIFTOOL_PATH is None:
        _EXIFTOOL_PATH = shutil.which("exiftool") or ""
    return _EXIFTOOL_PATH


def _exif_via_exiftool(path: Path) -> dict:
    """Capture time / camera / lens via exiftool — the one parser that reads CR3 (ISO-BMFF) as
    well as CR2/NEF/JPEG/ARW. Returns {} if exiftool is unavailable or fails. Used only as a
    fallback for files our TIFF/JPEG parsers can't read, so it costs nothing on the common path."""
    exe = _exiftool_available()
    if not exe:
        return {}
    try:
        proc = subprocess.run(
            [exe, "-j", "-m",
             "-SubSecDateTimeOriginal", "-DateTimeOriginal", "-CreateDate",
             "-Make", "-Model", "-LensModel", "-LensType", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        data = json.loads(proc.stdout or "[]")
    except Exception:  # noqa: BLE001 - metadata is best-effort
        return {}
    if not data:
        return {}
    d = data[0]
    res = {"capture_ts": None, "camera": None, "lens": None}
    dt = d.get("SubSecDateTimeOriginal") or d.get("DateTimeOriginal") or d.get("CreateDate")
    if dt:
        m = re.match(r"\s*(\d{4}):(\d\d):(\d\d)[ T](\d\d):(\d\d):(\d\d)(\.\d+)?", str(dt))
        if m:
            y, mo, da, h, mi, s = (int(m.group(i)) for i in range(1, 7))
            frac = float(m.group(7)) if m.group(7) else 0.0
            try:
                res["capture_ts"] = datetime(y, mo, da, h, mi, s).timestamp() + frac
            except ValueError:
                pass
    make = str(d.get("Make") or "").strip()
    model = str(d.get("Model") or "").strip()
    res["camera"] = f"{make} {model}".strip() or None
    lens = d.get("LensModel") or d.get("LensType")
    res["lens"] = str(lens).strip() if lens else None
    return res


def read_exif(path: Path) -> dict:
    """Best-effort capture time + camera/lens. Falls back to file mtime for ordering.

    RAW files are read with exifread straight from the file (authoritative
    DateTimeOriginal + lens, which the embedded preview often strips); everything
    else is read from its own EXIF with PIL.
    """
    out = {"capture_ts": None, "camera": None, "lens": None}
    dto = sub = None
    try:
        if path.suffix.lower() in RAW_EXTENSIONS:
            import exifread
            with open(path, "rb") as f:
                tags = exifread.process_file(f, details=False)
            dto = tags.get("EXIF DateTimeOriginal") or tags.get("Image DateTime")
            sub = tags.get("EXIF SubSecTimeOriginal")
            make = str(tags.get("Image Make") or "").strip()
            model = str(tags.get("Image Model") or "").strip()
            out["camera"] = (f"{make} {model}".strip() or None)
            lens = tags.get("EXIF LensModel") or tags.get("MakerNote LensType")
            out["lens"] = str(lens).strip() if lens else None
        else:
            with Image.open(path) as im:
                exif = im.getexif()
                make = str(exif.get(271) or "").strip()
                model = str(exif.get(272) or "").strip()
                out["camera"] = (f"{make} {model}".strip() or None)
                ifd = exif.get_ifd(0x8769)               # Exif sub-IFD
                dto = ifd.get(36867) or exif.get(306)    # DateTimeOriginal, else DateTime
                sub = ifd.get(37521)                     # SubSecTimeOriginal
                lens = ifd.get(42036)                    # LensModel
                out["lens"] = str(lens).strip() if lens else None
        if dto:
            ts = datetime.strptime(str(dto).strip(), "%Y:%m:%d %H:%M:%S")
            sub = str(sub or "").strip()
            frac = float(f"0.{sub}") if sub.isdigit() else 0.0
            out["capture_ts"] = ts.timestamp() + frac
    except Exception:
        pass
    # For files our TIFF/JPEG parsers can't read (notably CR3), fill any gaps with exiftool.
    if out["capture_ts"] is None or out["camera"] is None:
        alt = _exif_via_exiftool(path)
        for k in ("capture_ts", "camera", "lens"):
            if out.get(k) is None and alt.get(k) is not None:
                out[k] = alt[k]
    # Normalize camera/lens: drop empties and Sony's "----" manual-lens placeholder.
    for k in ("camera", "lens"):
        v = str(out[k]).strip() if out[k] is not None else ""
        out[k] = v if v.strip("- ") else None
    if out["capture_ts"] is None:
        try:
            out["capture_ts"] = path.stat().st_mtime
        except OSError:
            out["capture_ts"] = None
    return out


def to_working(im: Image.Image, max_edge: int) -> Image.Image:
    work = im.copy()
    work.thumbnail((max_edge, max_edge), Image.LANCZOS)
    return work


def jpeg_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=JPEG_QUALITY)
    return buf.getvalue()


# ----------------------------------------------------------------------------
# Deterministic CV metrics (technical quality) + perceptual hash
# ----------------------------------------------------------------------------

def cv_metrics(im: Image.Image) -> dict:
    """Sharpness (variance of a 4-neighbour Laplacian) + exposure from the histogram +
    monochrome (mean HSV saturation) — all deterministic, no VLM confabulation risk."""
    g = np.asarray(im.convert("L"), dtype=np.float64)
    lap = (-4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:])
    sharp = float(lap.var())

    lum = np.asarray(im.convert("L"))
    blown = float((lum >= 250).mean() * 100)
    crushed = float((lum <= 5).mean() * 100)
    mean_lum = float(lum.mean())

    if blown > BLOWN_PCT_MAX or mean_lum > MEAN_LUM_HIGH:
        flag = "over"
    elif crushed > CRUSHED_PCT_MAX or mean_lum < MEAN_LUM_LOW:
        flag = "under"
    else:
        flag = "ok"

    sat = np.asarray(im.convert("HSV"))[:, :, 1]
    monochrome = bool(sat.mean() < MONOCHROME_SAT_MAX)

    return {
        "sharpness": round(sharp, 1),
        "blown_pct": round(blown, 2),
        "crushed_pct": round(crushed, 2),
        "mean_lum": round(mean_lum, 1),
        "exposure_flag": flag,
        "monochrome": int(monochrome),
    }


def compute_phash(im: Image.Image) -> str:
    import imagehash
    return str(imagehash.phash(im))


# ----------------------------------------------------------------------------
# VLM semantic analysis (Qwen3.5 via Ollama)
# ----------------------------------------------------------------------------

VLM_SCHEMA = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"},
        "subject": {"type": "string"},
        "scene": {"type": "string"},
        "people_count": {"type": "integer"},
        "eyes_closed": {"type": "boolean"},
        "aesthetic": {"type": "integer"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "issues": {"type": "array", "items": {"type": "string"}},
        "keep_hint": {"type": "boolean"},
        "activity": {"type": "string"},
        "indoor_outdoor": {"type": "string"},
        "time_of_day": {"type": "string"},
        "animals": {"type": "array", "items": {"type": "string"}},
        "content_type": {"type": "string"},
        "visible_text": {"type": "string"},
    },
    "required": ["caption", "subject", "scene", "people_count", "eyes_closed",
                 "aesthetic", "tags", "issues", "keep_hint",
                 "activity", "indoor_outdoor", "time_of_day", "animals",
                 "content_type", "visible_text"],
}

VLM_PROMPT = (
    "You are a photo-culling editor doing a first pass. Return JSON.\n"
    "Do NOT judge exposure, focus or sharpness — those are measured separately.\n"
    "Judge only what you can clearly see:\n"
    "- caption: one sentence describing ONLY what is visibly present. Do NOT name a specific "
    "city, landmark, brand, or art style unless text/signage in the image states it — stay "
    "generic (say 'an old European town', not 'Granada').\n"
    "- subject: the single main subject (a few words).\n"
    "- scene: one genre word (portrait, landscape, wildlife, street, macro, architecture, "
    "food, event, sports, night, other).\n"
    "- people_count: number of people whose faces are visible.\n"
    "- eyes_closed: true ONLY if the main subject's eyelids are clearly shut mid-blink. A "
    "downward gaze, squinting from a smile or laugh, singing, or a face turned away is NOT "
    "eyes_closed; do not set true just because someone in the background might be blinking.\n"
    "- aesthetic: 1-10, and use the whole range: 1-3 throwaway, 4-6 competent but ordinary, "
    "7-8 strong, 9-10 exceptional. Most frames are 4-6; reserve 8+ for genuinely strong "
    "images. Weak composition scores low even if the subject is appealing.\n"
    "- tags: 4-8 short lowercase keywords (subject, setting, activity, mood); no filler like "
    "'photo', 'image', 'picture'.\n"
    "- issues: every distracting element you can find, including easily-missed ones — cable or "
    "power lines across the frame, poles, cranes, signs, a stray limb, a merge (a pole growing "
    "out of a head), or a horizon line through a person. Empty list only if truly clean.\n"
    "- keep_hint: true if this looks worth keeping as a photograph.\n"
    "- activity: what the subject is doing, a few words (e.g. 'hiking a ridge trail', 'blowing "
    "out birthday candles'). Empty string if nothing identifiable is happening.\n"
    "- indoor_outdoor: one of indoor, outdoor, unknown.\n"
    "- time_of_day: one of day, golden_hour, blue_hour, night, unknown. Only golden_hour/blue_hour "
    "if the warm/cool cast is unmistakable; default to day or night otherwise.\n"
    "- animals: any animals clearly visible (e.g. ['dog']); empty list if none.\n"
    "- content_type: one of photo, screenshot, document, graphic. 'photo' unless this is "
    "obviously a screen capture, a scanned/photographed document or receipt, or a graphic/meme.\n"
    "- visible_text: transcribe short legible text ONLY if you can actually read it clearly — a "
    "sign, menu, plaque, license plate, or similar. Do NOT guess, complete, or infer text you "
    "can't read cleanly, and do NOT name a location from it beyond what's literally written. "
    "Empty string if there's no legible text.\n"
    "Return only JSON."
)

# Auto-derived prompt identity: changes exactly when the prompt text changes, so a row's
# prompt_version can never silently drift from the text that produced it. The full text is also
# saved to the `prompts` table (register_prompt) so any version is reconstructable.
VLM_PROMPT_VERSION = hashlib.sha256(VLM_PROMPT.encode("utf-8")).hexdigest()[:12]


def extract_json(raw: str) -> dict:
    if not raw or not raw.strip():
        raise ValueError("empty model response")
    match = re.search(r"\{.*\}", raw, re.DOTALL)   # tolerate ```json fences / stray prose
    if not match:
        raise ValueError(f"no JSON object in response: {raw[:200]}")
    cleaned = re.sub(r",\s*([\]}])", r"\1", match.group(0))   # trailing commas
    return json.loads(cleaned)


def _as_str(x, limit):
    if isinstance(x, list):
        x = ", ".join(str(t) for t in x)
    return ("" if x is None else str(x)).strip()[:limit]


def _as_int(x, lo, hi, default):
    try:
        v = int(round(float(x)))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _as_bool(x):
    if isinstance(x, bool):
        return x
    return str(x).strip().lower() in ("true", "yes", "1")


def _as_taglist(x, limit):
    if isinstance(x, list):
        items = x
    elif isinstance(x, str):
        items = re.split(r"[,;]", x)
    else:
        items = []
    seen, out = set(), []
    for t in items:
        t = str(t).strip().lower()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:limit]


def _as_enum(x, choices, default):
    v = str(x or "").strip().lower().replace(" ", "_")
    return v if v in choices else default


def coerce_vlm(d: dict) -> dict:
    return {
        "caption": _as_str(d.get("caption"), 300),
        "subject": _as_str(d.get("subject"), 120),
        "scene": _as_str(d.get("scene"), 40).lower(),
        "people_count": _as_int(d.get("people_count"), 0, 100, 0),
        "eyes_closed": _as_bool(d.get("eyes_closed")),
        "aesthetic": _as_int(d.get("aesthetic"), 1, 10, 5),
        "tags": _as_taglist(d.get("tags"), 8),
        "issues": _as_taglist(d.get("issues"), 6),
        "keep_hint": _as_bool(d.get("keep_hint")),
        "activity": _as_str(d.get("activity"), 80),
        "indoor_outdoor": _as_enum(d.get("indoor_outdoor"), {"indoor", "outdoor"}, "unknown"),
        "time_of_day": _as_enum(d.get("time_of_day"), {"day", "golden_hour", "blue_hour", "night"}, "unknown"),
        "animals": _as_taglist(d.get("animals"), 5),
        "content_type": _as_enum(d.get("content_type"), {"photo", "screenshot", "document", "graphic"}, "photo"),
        "visible_text": _as_str(d.get("visible_text"), 200),
    }


def is_oom(err: Exception) -> bool:
    m = str(err).lower()
    return any(k in m for k in ("out of memory", "cudamalloc", "cuda error", "vram", "oom"))


def _caption_profile(model: str) -> str:
    return "photo-caption4.v1" if ":4b" in model or model.endswith("4b") else "photo-caption9.v1"


def analyze_vlm(client, work: Image.Image, fast: bool, prompt: "str | None" = None,
                model: "str | None" = None, parent_workflow: "str | None" = None) -> tuple[dict, str]:
    """Run the VLM with an OOM ladder: primary@1536 -> primary@1024 (and fallback@1024 if distinct).
    Returns (coerced_fields, model_used). `prompt` and `model` (the primary) default to VLM_PROMPT
    and MODEL_PRIMARY; only eval/run_qwen.py passes them."""
    prompt = VLM_PROMPT if prompt is None else prompt
    primary = model or MODEL_PRIMARY
    if fast:
        ladder = [(MODEL_FALLBACK, MAX_EDGE_OOM), (MODEL_FALLBACK, MAX_EDGE_OOM_MIN)]
    elif MODEL_FALLBACK != primary:
        ladder = [(primary, MAX_EDGE), (primary, MAX_EDGE_OOM), (MODEL_FALLBACK, MAX_EDGE_OOM)]
    else:
        ladder = [(primary, MAX_EDGE), (primary, MAX_EDGE_OOM)]

    last_err = None
    for model, edge in ladder:
        img = jpeg_bytes(work if edge == MAX_EDGE else to_working(work, edge))
        profile = _caption_profile(model)
        keep_alive = gpu_queue.ollama_keep_alive(KEEP_ALIVE)
        with gpu_queue.lease(
            "photo-ingest",
            profile,
            priority="background",
            parent=parent_workflow,
            timeout=gpu_queue.INGEST_ACQUIRE_TIMEOUT,
        ) as lease:
            lease.check_active()
            lease.progress("run", 0)
            try:
                resp = client.chat(
                    model=model,
                    messages=[{"role": "user", "content": prompt, "images": [img]}],
                    think=False,
                    format=VLM_SCHEMA,
                    options={"num_ctx": NUM_CTX, "temperature": 0},
                    keep_alive=keep_alive,
                )
            except Exception as e:  # noqa: BLE001
                last_err = e
                if is_oom(e):
                    lease.finish("oom", "response_end", 0)
                    continue          # shrink / downshift and retry under a fresh lease
                lease.finish("error", "unknown", 0)
                raise
            lease.finish("ok", "response_end", 1)
            return coerce_vlm(extract_json(resp["message"]["content"])), model
    raise last_err


def infer_openai(base_url: str, api_key: "str | None", model: str, jpeg: bytes,
                 timeout: float = CALL_TIMEOUT, think: "bool | None" = None) -> str:
    """One OpenAI-compatible /chat/completions call with an inline image — the pluggable backend.
    Works against vLLM, LM Studio, or Ollama's OpenAI endpoint (base_url like http://host:port/v1).
    Returns the raw assistant text (JSON per VLM_PROMPT); caller runs it through coerce_vlm."""
    import base64
    import urllib.error
    import urllib.request
    b64 = base64.b64encode(jpeg).decode()
    body = {
        "model": model,
        "temperature": 0,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": VLM_PROMPT},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]}],
        "response_format": {"type": "json_object"},
    }
    if think is not None:
        body["think"] = think  # Ollama extension: skip chain-of-thought on thinking-capable models
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:                       # surface the server's real message
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None
    return data["choices"][0]["message"]["content"]


# ----------------------------------------------------------------------------
# Semantic search: text embeddings over the VLM's own caption/tags/scene output
# ----------------------------------------------------------------------------

EMBED_RECIPE_VERSION = "v1"  # bump when build_embed_text()'s field selection changes
EMBED_VERSION = f"{EMBED_MODEL}:{EMBED_RECIPE_VERSION}"  # composite key for the embeddings table


def build_embed_text(row: dict) -> str:
    """Flatten a photo's already-generated VLM fields into one text blob to embed. Reuses the
    caption/subject/scene/tags/etc already produced during `run` -- no extra model call needed
    beyond the embedding itself, and search recall tracks whatever the VLM prompt actually asks for."""
    tags = []
    try:
        tags = json.loads(row.get("tags") or "[]")
    except (TypeError, ValueError):
        pass
    bits = [row.get("caption") or ""]
    for label, key in (("Subject", "subject"), ("Scene", "scene"), ("Activity", "activity"),
                        ("Setting", "indoor_outdoor"), ("Time", "time_of_day"),
                        ("Animals", "animals"), ("Contains", "content_type")):
        val = (row.get(key) or "").strip()
        if val and val.lower() not in ("none", "n/a", "unknown", "no"):
            bits.append(f"{label}: {val}.")
    if tags:
        bits.append("Tags: " + ", ".join(str(t) for t in tags) + ".")
    return " ".join(b for b in bits if b).strip()


def infer_embed(base_url: str, api_key: "str | None", model: str, text: str,
                timeout: float = 30) -> list:
    """One OpenAI-compatible /embeddings call -- same base_url convention as infer_openai
    (Ollama's /v1 endpoint by default)."""
    import urllib.error
    import urllib.request
    body = {"model": model, "input": text}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base_url.rstrip("/") + "/embeddings",
                                 data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None
    return data["data"][0]["embedding"]


def pack_vector(vec) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def unpack_vector(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


# ----------------------------------------------------------------------------
# Picture search: CLIP embeddings of the images themselves, next to the caption vectors above.
# Captions answer "what is it"; pictures answer "what does it look like" (framing, colour, light),
# and a typed query lands in the same space, so the two can be ranked together.
# ----------------------------------------------------------------------------

CLIP_MODEL = "ViT-B-32__openai"   # Immich's ONNX export of OpenAI CLIP: huggingface.co/immich-app/ViT-B-32__openai
CLIP_DIR = Path(__file__).resolve().parent / "models" / CLIP_MODEL   # visual/ and textual/, ~600 MB, not in git
CLIP_VERSION = f"clip:{CLIP_MODEL}:v1"   # embed_version of its rows in `embeddings`


class Clip:
    """Both halves of CLIP on the CPU via onnxruntime: image() for a picture, text() for a typed
    query, each a unit 512-d vector. A half loads on first use (~1 s); runs are thread-safe."""

    def __init__(self, model_dir: Path = CLIP_DIR, threads: int = 0):
        self.dir, self.threads = Path(model_dir), threads
        self._vis = self._txt = None
        self._lock = threading.Lock()

    def _session(self, part: str):
        import onnxruntime as ort
        so = ort.SessionOptions()
        if self.threads:
            so.intra_op_num_threads = self.threads
        return ort.InferenceSession(str(self.dir / part / "model.onnx"), so, providers=["CPUExecutionProvider"])

    def _visual(self):
        with self._lock:
            if self._vis is None:
                cfg = json.loads((self.dir / "visual" / "preprocess_cfg.json").read_text())
                size = cfg["size"][0] if isinstance(cfg["size"], list) else cfg["size"]
                self._vis = (self._session("visual"), size,
                             np.array(cfg["mean"], np.float32), np.array(cfg["std"], np.float32))
        return self._vis

    def _textual(self):
        with self._lock:
            if self._txt is None:
                from tokenizers import Tokenizer
                cfg = json.loads((self.dir / "textual" / "tokenizer_config.json").read_text())
                tok = Tokenizer.from_file(str(self.dir / "textual" / "tokenizer.json"))
                n = cfg.get("model_max_length", 77)
                tok.enable_truncation(max_length=n)
                tok.enable_padding(length=n, pad_token=cfg["pad_token"], pad_id=tok.token_to_id(cfg["pad_token"]))
                self._txt = (self._session("textual"), tok)
        return self._txt

    @staticmethod
    def _unit(v) -> np.ndarray:
        v = np.asarray(v, np.float32).reshape(-1)
        return v / (np.linalg.norm(v) or 1)

    def image(self, im: Image.Image) -> np.ndarray:
        """CLIP's own preprocessing: shortest side to the model size, bicubic, centre crop."""
        sess, size, mean, std = self._visual()
        im = im.convert("RGB")
        w, h = im.size
        s = size / min(w, h)
        im = im.resize((max(size, round(w * s)), max(size, round(h * s))), Image.BICUBIC)
        w, h = im.size
        left, top = (w - size) // 2, (h - size) // 2
        a = (np.asarray(im.crop((left, top, left + size, top + size)), np.float32) / 255 - mean) / std
        return self._unit(sess.run(None, {sess.get_inputs()[0].name: a.transpose(2, 0, 1)[None]})[0])

    def text(self, query: str) -> np.ndarray:
        sess, tok = self._textual()
        ids = np.array([tok.encode(query).ids], np.int32)
        return self._unit(sess.run(None, {sess.get_inputs()[0].name: ids})[0])


# ----------------------------------------------------------------------------
# Faces: every face in a photo, with an ArcFace vector so a later phase can group them into people.
# SCRFD finds the faces, each is aligned to ArcFace's 112 px template from its five landmarks, and
# ArcFace turns it into a unit 512-d vector. Measured on real photos before it was ported: ~0.3 s
# detecting and ~0.2 s embedding per photo on the CPU.
# ----------------------------------------------------------------------------

FACE_MODEL = "buffalo_l"   # Immich's mirror of InsightFace buffalo_l: huggingface.co/immich-app/buffalo_l
FACE_DIR = Path(__file__).resolve().parent / "models" / FACE_MODEL   # detection/ and recognition/, ~185 MB, not in git
FACE_VERSION = "buffalo_l-v1"   # face_version of its rows in `faces` and `faces_checked`
FACE_DET_LONG = 1600     # detect on the picture at up to this long side ...
FACE_DET_SMALL = 640     # ... plus a 640 pass for very large faces; the two are merged with NMS
FACE_DET_THRESH = 0.5
FACE_NMS_IOU = 0.4
# Face groups (`faces-group`): how the faces of the whole library are clustered into people-to-be.
# Measured on a 300-photo spike (review/PEOPLE.md): the same person across days sat 0.55-0.88 alike,
# different people at most 0.24, and sisters photographed together 0.48-0.50.
FACE_GROUP_VERSION = "g2"   # g2: pets (PET_VERSION) are grouped too, apart from people
FACE_GOOD_SCORE = 0.7    # a good face: detector score at least this ...
FACE_GOOD_SHARP = 40.0   # ... and aligned-face sharpness at least this. Only good faces are clustered.
FACE_DAY_CUT = 0.6       # within one folder, good faces join at cosine distance up to this (average linkage)
FACE_ACROSS_CUT = 0.55   # across folders, day-clusters' mean vectors join at cosine distance up to this
FACE_ATTACH_SIM = 0.45   # a loose face joins the nearest group's mean at cosine similarity of at least this
ARC_DST = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
                    [41.5493, 92.3655], [70.7299, 92.2041]], np.float32)   # ArcFace's 112x112 landmark template


class Faces:
    """Faces on the CPU via onnxruntime: find() takes an upright RGB picture and returns one dict per
    face, with the columns of a `faces` row. A session loads on first use (~1 s); runs are thread-safe.
    encode() is the second half on its own (landmarks -> vector), so a later pass can re-embed one
    face row from a better rendition of the photo."""

    def __init__(self, model_dir: Path = FACE_DIR, threads: int = 0):
        self.dir, self.threads = Path(model_dir), threads
        self._det = self._rec = None
        self._lock = threading.Lock()

    def _session(self, part: str):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.log_severity_level = 3   # the detector's outputs are declared for 640x640, so every other size warns on stderr
        if self.threads:
            so.intra_op_num_threads = self.threads
        return ort.InferenceSession(str(self.dir / part / "model.onnx"), so, providers=["CPUExecutionProvider"])

    def _detector(self):
        with self._lock:
            if self._det is None:
                self._det = self._session("detection")
        return self._det

    def _recognizer(self):
        with self._lock:
            if self._rec is None:
                self._rec = self._session("recognition")
        return self._rec

    # ------------------------------------------------------------ detection (SCRFD)
    def _detect_once(self, im: Image.Image, long_side: int):
        """Faces in `im` as (boxes Nx4, kps Nx5x2, scores N) in `im` pixel coordinates."""
        det = self._detector()
        w, h = im.size
        scale = min(1.0, long_side / max(w, h))
        nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
        small = im.resize((nw, nh), Image.BILINEAR) if scale < 1 else im
        W, H = (nw + 31) // 32 * 32, (nh + 31) // 32 * 32
        canvas = np.zeros((H, W, 3), np.uint8)
        canvas[:nh, :nw] = np.asarray(small)
        blob = ((canvas.astype(np.float32) - 127.5) / 128.0).transpose(2, 0, 1)[None]
        outs = det.run(None, {det.get_inputs()[0].name: blob})
        boxes, kps, scores = [], [], []
        for i, stride in enumerate((8, 16, 32)):
            sc = outs[i].ravel()
            bb = outs[i + 3] * stride
            kp = outs[i + 6] * stride
            gh, gw = H // stride, W // stride
            centers = np.stack(np.mgrid[:gh, :gw][::-1], axis=-1).astype(np.float32).reshape(-1, 2) * stride
            centers = np.repeat(centers, 2, axis=0)          # 2 anchors per cell
            keep = sc >= FACE_DET_THRESH
            if not keep.any():
                continue
            c, b, k = centers[keep], bb[keep], kp[keep]
            boxes.append(np.stack([c[:, 0] - b[:, 0], c[:, 1] - b[:, 1], c[:, 0] + b[:, 2], c[:, 1] + b[:, 3]], 1))
            kps.append(np.stack([c[:, 0:1] + k[:, 0::2], c[:, 1:2] + k[:, 1::2]], -1))
            scores.append(sc[keep])
        if not boxes:
            return np.zeros((0, 4)), np.zeros((0, 5, 2)), np.zeros(0)
        return np.concatenate(boxes) / scale, np.concatenate(kps) / scale, np.concatenate(scores)

    @staticmethod
    def _nms(boxes, scores, iou=FACE_NMS_IOU):
        """Indices of the boxes kept: highest score first, dropping any that overlap a kept one by more than `iou`."""
        order = scores.argsort()[::-1]
        keep = []
        area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
        while order.size:
            i = order[0]
            keep.append(i)
            xx1 = np.maximum(boxes[i, 0], boxes[order[1:], 0]); yy1 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
            xx2 = np.minimum(boxes[i, 2], boxes[order[1:], 2]); yy2 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
            inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
            o = inter / (area[i] + area[order[1:]] - inter)
            order = order[1:][o <= iou]
        return np.array(keep, int)

    def detect(self, im: Image.Image, scales=(FACE_DET_LONG, FACE_DET_SMALL)):
        """(boxes, kps, scores, per-scale counts) in `im` pixels, the scales' finds merged with NMS."""
        parts = [self._detect_once(im, s) for s in scales]
        boxes = np.concatenate([p[0] for p in parts]); kps = np.concatenate([p[1] for p in parts])
        scores = np.concatenate([p[2] for p in parts])
        if not len(scores):
            return boxes, kps, scores, [0 for _ in scales]
        keep = self._nms(boxes, scores)
        return boxes[keep], kps[keep], scores[keep], [len(p[2]) for p in parts]

    # ------------------------------------------------------------ alignment + recognition (ArcFace)
    @staticmethod
    def similarity(src, dst):
        """2x3 similarity transform mapping src points onto dst (Umeyama, no reflection)."""
        mu_s, mu_d = src.mean(0), dst.mean(0)
        sc, dc = src - mu_s, dst - mu_d
        cov = dc.T @ sc / len(src)
        U, S, Vt = np.linalg.svd(cov)
        d = np.array([1.0, -1.0 if np.linalg.det(U) * np.linalg.det(Vt) < 0 else 1.0])
        R = U @ np.diag(d) @ Vt
        scale = (S * d).sum() / ((sc ** 2).sum() / len(src))
        t = mu_d - scale * R @ mu_s
        return np.hstack([scale * R, t[:, None]])

    @staticmethod
    def align(im: Image.Image, kps) -> Image.Image:
        """The face whose five landmarks are `kps` (pixels in `im`), warped to ArcFace's 112x112 template."""
        M = Faces.similarity(np.asarray(kps, np.float64), ARC_DST.astype(np.float64))
        Ai = np.linalg.inv(M[:, :2])
        c = -Ai @ M[:, 2]
        return im.transform((112, 112), Image.AFFINE, (Ai[0, 0], Ai[0, 1], c[0], Ai[1, 0], Ai[1, 1], c[1]),
                            resample=Image.BILINEAR)

    def embed(self, faces) -> np.ndarray:
        """Unit 512-d vectors, one row per aligned 112 px face, in one batch."""
        if not faces:
            return np.zeros((0, 512), np.float32)
        rec = self._recognizer()
        x = np.stack([np.asarray(f, np.float32) for f in faces])
        x = ((x - 127.5) / 127.5).transpose(0, 3, 1, 2)
        v = rec.run(None, {rec.get_inputs()[0].name: x})[0]
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    @staticmethod
    def sharpness(face: Image.Image) -> float:
        """Variance of the Laplacian on the aligned 112 px face: low = out of focus or motion-blurred."""
        g = np.asarray(face.convert("L"), np.float32)
        lap = g[1:-1, :-2] + g[1:-1, 2:] + g[:-2, 1:-1] + g[2:, 1:-1] - 4 * g[1:-1, 1:-1]
        return float(lap.var())

    @staticmethod
    def eye_px(kps) -> float:
        """Distance between the two eyes (landmarks 0 and 1), in the pixels `kps` is in."""
        return float(np.linalg.norm(kps[1] - kps[0]))

    def encode(self, im: Image.Image, kps_list):
        """(vectors Nx512, sharpness list) for the faces whose landmarks are `kps_list` (each 5x2, in
        `im` pixels). Alignment and the vector come from `im` alone, so passing a bigger decode of
        the photo and the landmarks scaled to it re-embeds a face at better detail."""
        aligned = [self.align(im, k) for k in kps_list]
        return self.embed(aligned), [self.sharpness(a) for a in aligned]

    def find(self, im: Image.Image) -> "list[dict]":
        """Every face in `im` (upright RGB): box and landmarks as fractions of the picture, so any
        rendition of the photo can be cropped, plus the detector's score, the aligned face's
        sharpness, the eye distance and box width in `im` pixels, and the vector."""
        boxes, kps, scores, _ = self.detect(im)
        vecs, sharps = self.encode(im, kps)
        w, h = im.size
        out = []
        for i in range(len(scores)):
            x0, y0, x1, y1 = (float(v) for v in boxes[i])
            out.append({
                # the detector can put a box edge outside the picture: clip it, but box_px stays the face's own width
                "box": [min(1.0, max(0.0, x0 / w)), min(1.0, max(0.0, y0 / h)),
                        min(1.0, max(0.0, x1 / w)), min(1.0, max(0.0, y1 / h))],
                "kps": [[float(x) / w, float(y) / h] for x, y in kps[i]],
                "score": float(scores[i]), "sharp": sharps[i], "eye_px": self.eye_px(kps[i]),
                "box_px": x1 - x0, "vector": vecs[i]})
        return out


# ----------------------------------------------------------------------------
# Pets: dogs and cats are "faces" of another kind, so the same People screens name and file them.
# YOLO11m-seg finds the animals (COCO cat 15, dog 16; the masks are not used) on the upright preview
# shrunk to 1280 px, at confidence 0.25 or more. Each box, padded 8 % each side, is cropped, padded to a
# square with the ImageNet mean colour and resized to 224 px; DINOv2 ViT-L/14 (fp32: fp16 drifts the
# vectors) turns the crop into a CLS vector, which the stored projection (mean, 512 PCA components)
# centres and reduces to a unit 512-d vector, the same BLOB format as a face's. The centring is what lets
# People's thresholds (AUTO_SIM 0.55 and the rest) and faces-group's cuts work for pets unchanged:
# measured on a labelled sample, 1.4 % of sightings landed in a group of another pet. A good sighting
# (for grouping and covers) has score >= PET_GOOD_SCORE and box >= PET_GOOD_PX. The GPU gives the same
# output as the CPU, 13x faster, in 1.86 GiB at most. Needs torch, ultralytics and timm: venv-pets only.
# ----------------------------------------------------------------------------

PET_VERSION = "pets-yolo11m-dinov2l-v1"   # face_version of its rows in `faces` and `faces_checked`
PET_DIR = Path(__file__).resolve().parent / "models" / "pets"   # yolo11m-seg.pt and projection.npz, not in git
PET_DET_FILE = "yolo11m-seg.pt"
PET_EMBED_MODEL = "vit_large_patch14_dinov2.lvd142m"   # timm; its weights come from the Hugging Face cache
PET_DET_LONG = 1280      # detect on the picture shrunk to this long side
PET_DET_CONF = 0.25
PET_PAD = 0.08           # the crop is the box plus this share of its size on each side
PET_MIN_PX = 24          # a crop with a side under this is dropped
PET_SIZE = 224           # the embedder's input
PET_FILL = (124, 116, 104)   # ImageNet mean x 255, rounded: the square's padding
PET_GOOD_SCORE = 0.5     # a good pet sighting: detector confidence at least this ...
PET_GOOD_PX = 96         # ... and box_px at least this. A pet's box_px is the padded crop's longer side in the
                         # PET_DET_LONG detection picture, the detail the embedder had (as measured on the sample);
                         # a face's is the box width in source pixels
PET_CLASSES = {15: "cat", 16: "dog"}
PET_MEM_FREE = 2.5 * 2 ** 30   # "auto" picks the GPU only with this much of it free


def pet_project(v, mean, components) -> np.ndarray:
    """The stored pet vector: normalise((v - mean) @ components.T), unit float32 rows. `v` holds DINOv2's
    L2-normalised CLS vectors (n x 1024), `mean` is (1024,) and `components` (512, 1024)."""
    p = (np.asarray(v, np.float32) - mean) @ components.T
    return (p / np.maximum(np.linalg.norm(p, axis=-1, keepdims=True), 1e-12)).astype(np.float32)


def pet_square(im: Image.Image) -> Image.Image:
    """`im` centred on a PET_FILL square (its longer side) and resized to the embedder's PET_SIZE."""
    w, h = im.size
    side = max(w, h)
    sq = Image.new("RGB", (side, side), PET_FILL)
    sq.paste(im, ((side - w) // 2, (side - h) // 2))
    return sq.resize((PET_SIZE, PET_SIZE), Image.BICUBIC)


class Pets:
    """Dogs and cats in a picture: find() takes an upright RGB picture and returns one dict per animal, with
    the columns of a `faces` row. The models load on first use (load()), and torch, ultralytics and timm
    are imported only then, so photo_cull still runs without them. `device`: "auto" (the GPU when it has
    PET_MEM_FREE free, else the CPU), "cuda" or "cpu". Runs are thread-safe (one at a time)."""

    def __init__(self, device: str = "auto", model_dir: Path = PET_DIR):
        self.dir, self.want, self.device = Path(model_dir), device, None
        self._det = self._emb = self._proj = self._torch = None
        self._lock = threading.Lock()      # loading
        self._run = threading.Lock()       # the models themselves

    def load(self) -> str:
        """Load the models if they are not (ImportError if torch, ultralytics or timm is missing) and
        return the device they run on."""
        with self._lock:
            if self._det is None:
                import timm
                import torch
                from ultralytics import YOLO
                dev = self.want
                if dev == "auto":
                    dev = "cuda" if torch.cuda.is_available() and torch.cuda.mem_get_info()[0] >= PET_MEM_FREE else "cpu"
                emb = timm.create_model(PET_EMBED_MODEL, pretrained=True, num_classes=0, img_size=PET_SIZE)
                z = np.load(self.dir / "projection.npz")
                self._proj = (z["mean"].astype(np.float32), z["components"].astype(np.float32))
                self._emb = emb.eval().to(dev, torch.float32)
                self._torch, self.device = torch, dev
                self._det = YOLO(str(self.dir / PET_DET_FILE))
        return self.device

    def embed(self, crops) -> np.ndarray:
        """Unit 512-d vectors (n x 512) for the 224 px square crops, in one forward pass."""
        if not crops:
            return np.zeros((0, 512), np.float32)
        mean, std = np.array([0.485, 0.456, 0.406], np.float32), np.array([0.229, 0.224, 0.225], np.float32)
        a = (np.stack([np.asarray(c, np.float32) / 255.0 for c in crops]) - mean) / std
        torch = self._torch
        with self._run, torch.inference_mode():
            x = torch.from_numpy(a.transpose(0, 3, 1, 2).copy()).to(self.device, torch.float32)
            cls = self._emb.forward_features(x)[:, 0].float().cpu().numpy()
        cls /= np.linalg.norm(cls, axis=1, keepdims=True)
        return pet_project(cls, *self._proj)

    def find(self, im: Image.Image) -> "list[dict]":
        """Every cat and dog in `im` (upright RGB): box as fractions of the picture (the detector's own, not
        the padded crop's), the detector's confidence as score, the crop's sharpness, box_px (the padded crop's
        longer side in the detection picture: see PET_GOOD_PX), the vector, and `species` ("cat" or "dog").
        kps and eye_px are None."""
        self.load()
        small = im.copy()
        small.thumbnail((PET_DET_LONG, PET_DET_LONG))
        W, H = small.size
        with self._run:
            res = self._det.predict(small, imgsz=PET_DET_LONG, conf=PET_DET_CONF, classes=list(PET_CLASSES),
                                    verbose=False, device=self.device)[0]
            boxes, conf, cls = (t.cpu().numpy() for t in (res.boxes.xyxy, res.boxes.conf, res.boxes.cls))
        found, crops = [], []
        for (x0, y0, x1, y1), c, k in zip(boxes, conf, cls):
            px, py = (x1 - x0) * PET_PAD, (y1 - y0) * PET_PAD
            crop_box = (int(max(0, x0 - px)), int(max(0, y0 - py)), int(min(W, x1 + px)), int(min(H, y1 + py)))
            if min(crop_box[2] - crop_box[0], crop_box[3] - crop_box[1]) < PET_MIN_PX:
                continue
            sq = pet_square(small.crop(crop_box))
            crops.append(sq)
            found.append({"box": [min(1.0, max(0.0, float(v))) for v in (x0 / W, y0 / H, x1 / W, y1 / H)],
                          "kps": None, "score": float(c), "sharp": Faces.sharpness(sq), "eye_px": None,
                          "box_px": float(max(crop_box[2] - crop_box[0], crop_box[3] - crop_box[1])),
                          "species": PET_CLASSES[int(k)]})
        for f, v in zip(found, self.embed(crops)):
            f["vector"] = v
        return found



# ----------------------------------------------------------------------------
# Verdict / rating derivation
# ----------------------------------------------------------------------------

def derive(cv: dict, vlm: dict) -> dict:
    blurry = cv["sharpness"] < SHARP_FLOOR
    bad_exp = cv["exposure_flag"] != "ok"
    severe_exp = cv["blown_pct"] > BLOWN_PCT_SEVERE
    portrait = vlm["people_count"] > 0
    closed = portrait and vlm["eyes_closed"]

    # A frame qwen rates a keeper (aesthetic >= 7) OR any night frame is "trusted" over the CV
    # gate: its soft/over/under flags are usually SCENE ARTIFACTS, not defects — a bright sky or
    # snow field reads as "over", a flash-lit night portrait as "under", an intentionally
    # shallow-DoF macro as "soft". A trusted frame is never hard-rejected on CV, and only a
    # *severe* blowout docks a star (mild over/under is too noisy to score). Eyes-closed and
    # genuinely weak (aes<=3) frames still reject.
    trusted = vlm["aesthetic"] >= 7 or vlm.get("scene") == "night"

    stars = (vlm["aesthetic"] + 1) // 2   # 9-10->5, 7-8->4, 5-6->3, 3-4->2, 1-2->1
    stars -= 1 if (blurry and not trusted) else 0
    stars -= 1 if severe_exp else 0
    stars -= 1 if closed else 0
    stars = max(1, min(5, stars))

    if closed or vlm["aesthetic"] <= 3:
        verdict = "reject"
    elif (blurry or severe_exp) and not trusted:
        verdict = "reject"
    elif vlm["keep_hint"] and vlm["aesthetic"] >= 7 and not blurry:
        verdict = "keep"
    else:
        verdict = "review"

    bits = []
    if blurry:
        bits.append("soft/blurred")
    if bad_exp:
        bits.append(f"{cv['exposure_flag']}exposed")
    if closed:
        bits.append("eyes closed")
    if vlm["issues"]:
        bits.append(vlm["issues"][0])
    if not bits:
        bits.append(vlm["subject"] or "clean frame")
    reason = f"{verdict}: " + ", ".join(bits)

    return {
        "base_verdict": verdict,
        "quality_stars": stars,
        "verdict": verdict,
        "color_label": LABEL_FOR_VERDICT[verdict],
        "reason": reason[:300],
    }


# ----------------------------------------------------------------------------
# Per-image processing
# ----------------------------------------------------------------------------

class OllamaDown(Exception):
    """Ollama isn't answering at all (refused or couldn't connect). Unlike a timeout or a server
    error this says nothing about the photo, so the run records no attempt and stops."""


class GpuTurnLost(Exception):
    """The photo didn't get enough time on the GPU. That says nothing about the photo, so it isn't a
    failed attempt: it stays as it was and a later run tries it again."""


def is_connect_error(e: Exception) -> bool:
    """True when nothing is listening: ollama-python turns httpx.ConnectError into the builtin
    ConnectionError. A reset or aborted connection is a dropped one, not a missing server, and a
    timeout (httpx.ConnectTimeout is not a ConnectError) is a slow one, so neither counts."""
    import httpx
    if isinstance(e, httpx.ConnectError):
        return True
    return isinstance(e, ConnectionError) and not isinstance(
        e, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))


def is_timeout_error(e: Exception) -> bool:
    return "time" in type(e).__name__.lower() or "timeout" in str(e).lower()


def is_transient_model_error(e: Exception) -> bool:
    """Worth one more try after a short wait: a timeout, a dropped connection ("Server
    disconnected without sending a response") or an HTTP 5xx from Ollama. Not an OOM, which
    analyze_vlm already tried to shrink its way out of."""
    if is_oom(e):
        return False
    status = getattr(e, "status_code", None)
    if isinstance(status, int) and status >= 500:
        return True
    return is_timeout_error(e) or "disconnected" in str(e).lower()


def process_one(client, path: Path, fast: bool, parent_workflow: "str | None" = None) -> dict:
    """Full pipeline for one image. Returns a dict of DB columns to write.
    On failure returns status='error' with an error_class. A timeout, dropped connection or 5xx
    gets one more try after TRANSIENT_WAIT_S. Raises OllamaDown if Ollama can't be reached, and
    GpuTurnLost if the GPU turn was lost or ran out."""
    try:
        if path.stat().st_size == 0:
            # Nothing to read, and nothing a retry could change: say so without loading the file.
            return {"status": "error", "error_class": "empty",
                    "error_msg": "The file on the NAS is empty (0 bytes)"}
    except OSError:
        pass                              # load_source reports it as an io error, as before
    try:
        source = load_source(path)
    except LoadError as e:
        cls = "no_thumbnail" if "thumbnail" in str(e).lower() else "io"
        return {"status": "error", "error_class": cls, "error_msg": str(e)[:500]}

    raw_fields = {}
    if path.suffix.lower() in RAW_EXTENSIONS:
        raw_result = check_raw(path)
        if raw_result is not None:
            raw_fields = dict(raw_check=raw_result[0], raw_check_msg=raw_result[1],
                              raw_checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    work = to_working(source, MAX_EDGE)
    cv = cv_metrics(work)
    meta = read_exif(path)
    try:
        phash = compute_phash(work)
    except Exception:  # noqa: BLE001 - hashing is non-critical
        phash = None

    for try_no in (1, 2):
        try:
            if parent_workflow is not None:
                vlm, model_used = analyze_vlm(client, work, fast, parent_workflow=parent_workflow)
            else:
                vlm, model_used = analyze_vlm(client, work, fast)
            break
        except gpu_queue.QueueCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            if is_connect_error(e):
                raise OllamaDown(_exc_text(e)) from e
            # A scheduled turn is no longer than CALL_TIMEOUT, so a timeout means the turn ran out:
            # another app's model fills the GPU and this one is running on the CPU.
            if gpu_queue.is_scheduler_error(e) or (gpu_queue.is_enabled() and is_timeout_error(e)):
                raise GpuTurnLost(_exc_text(e)) from e
            if try_no == 1 and is_transient_model_error(e):
                time.sleep(TRANSIENT_WAIT_S)
                continue
            if is_oom(e):
                cls = "oom"
            elif isinstance(e, (json.JSONDecodeError, ValueError)):
                cls = "json_parse"
            elif is_timeout_error(e):
                cls = "timeout"
            else:
                cls = "model"
            return {"status": "error", "error_class": cls, "error_msg": _exc_text(e)[:500]}

    verdict = derive(cv, vlm)
    return {
        "status": "ok",
        "error_class": None,
        "error_msg": None,
        "model_used": model_used,
        "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **raw_fields,
        "capture_ts": meta["capture_ts"],
        "camera": meta["camera"],
        "lens": meta["lens"],
        **cv,
        "caption": vlm["caption"],
        "subject": vlm["subject"],
        "scene": vlm["scene"],
        "people_count": vlm["people_count"],
        "eyes_closed": int(vlm["eyes_closed"]),
        "aesthetic": vlm["aesthetic"],
        "keep_hint": int(vlm["keep_hint"]),
        "tags": json.dumps(vlm["tags"]),
        "issues": json.dumps(vlm["issues"]),
        "activity": vlm["activity"],
        "indoor_outdoor": vlm["indoor_outdoor"],
        "time_of_day": vlm["time_of_day"],
        "animals": json.dumps(vlm["animals"]),
        "content_type": vlm["content_type"],
        "visible_text": vlm["visible_text"],
        "phash": phash,
        **verdict,
    }


# ----------------------------------------------------------------------------
# Burst clustering (pick best of a series) — recomputed on export
# ----------------------------------------------------------------------------

def cluster_bursts(conn: sqlite3.Connection, burst_gap: float):
    rows = conn.execute(
        "SELECT path, capture_ts, sharpness, aesthetic, phash, base_verdict, camera "
        # A staged merge is ok but was never judged. It has no verdict to label, and must not
        # join or split the burst its own source frames form.
        "FROM images WHERE status='ok' AND base_verdict IS NOT NULL ORDER BY capture_ts, filename"
    ).fetchall()

    burst_id = 0
    prev_ts = None
    prev_cam = None
    members: list[dict] = []

    def flush(group):
        if not group:
            return
        # best = the top *keeper* (so a burst with any keeper always retains exactly one keep);
        # fall back to overall best only when no frame in the burst was judged keep.
        keepers = [r for r in group if r["base_verdict"] == "keep"]
        best = max(keepers or group, key=lambda r: (r["aesthetic"] or 0, r["sharpness"] or 0))
        size = len(group)
        for r in group:
            is_best = 1 if r["path"] == best["path"] else 0
            verdict = r["base_verdict"]
            # A keeper that isn't the best of a multi-frame burst -> demote to review.
            if size > 1 and not is_best and verdict == "keep":
                verdict = "review"
            conn.execute(
                "UPDATE images SET burst_id=?, burst_size=?, is_best_in_burst=?, verdict=?, color_label=? WHERE path=?",
                (r["_bid"], size, is_best, verdict, LABEL_FOR_VERDICT[verdict], r["path"]),
            )

    group: list = []
    for r in rows:
        r = dict(r)
        ts = r["capture_ts"]
        # Only cluster frames with reliable EXIF (a known camera + capture time). Formats whose
        # EXIF we can't read (e.g. CR3 -> camera is NULL, capture_ts fell back to file mtime) are
        # left as singletons rather than falsely grouped by copy-time.
        same_burst = (
            prev_ts is not None and ts is not None
            and r["camera"] is not None and prev_cam is not None
            and (ts - prev_ts) <= burst_gap
            and r["camera"] == prev_cam
        )
        if not same_burst:
            flush(group)
            group = []
            burst_id += 1
        r["_bid"] = burst_id
        group.append(r)
        prev_ts, prev_cam = ts, r["camera"]
    flush(group)
    conn.commit()


# ----------------------------------------------------------------------------
# Outputs: CSV report + XMP sidecars
# ----------------------------------------------------------------------------

CSV_COLUMNS = [
    "filename", "verdict", "quality_stars", "color_label", "aesthetic",
    "sharpness", "exposure_flag", "blown_pct", "crushed_pct", "monochrome",
    "subject", "scene", "caption", "tags", "issues",
    "activity", "indoor_outdoor", "time_of_day", "animals", "content_type", "visible_text",
    "people_count", "eyes_closed", "keep_hint", "is_best_in_burst", "burst_id",
    "reason", "user_rating", "user_label", "status", "error_class", "error_msg", "model_used",
    "prompt_version", "harness_version", "path",
]


def export_csv(conn: sqlite3.Connection, csv_path: Path):
    import csv
    rows = conn.execute("SELECT * FROM images ORDER BY capture_ts, filename").fetchall()
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            d = dict(r)
            for jcol in ("tags", "issues", "animals"):
                if d.get(jcol):
                    try:
                        d[jcol] = ", ".join(json.loads(d[jcol]))
                    except (json.JSONDecodeError, TypeError):
                        pass
            w.writerow(d)
    return len(rows)


XMP_TEMPLATE = """<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:dc="http://purl.org/dc/elements/1.1/"
    xmlns:lr="http://ns.adobe.com/lightroom/1.0/"
    xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"
{rating_attr}{label_attr}    photoshop:Instructions="{instructions}">
   <dc:description><rdf:Alt><rdf:li xml:lang="x-default">{caption}</rdf:li></rdf:Alt></dc:description>
   <dc:subject><rdf:Bag>
{subjects}   </rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag>
{hier}   </rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>
"""


def build_keywords(row: dict) -> tuple[list, list]:
    """Flat keywords for BOTH dc:subject and lr:hierarchicalSubject. Everything must be flat and in
    dc:subject: Lightroom Classic's "Read Metadata from File" builds its keyword list from dc:subject
    and ignores hierarchical-only keywords, so the AI facets go in as flat, searchable tags
    (Stars-3, Cull-review, Scene-sports) instead of a Cull|review hierarchy LrC would silently drop."""
    tags = json.loads(row["tags"]) if row["tags"] else []
    kws = list(tags)
    if row["subject"]:
        kws.append(row["subject"].lower())
    if row["verdict"]:
        kws.append(f"Cull-{row['verdict']}")            # e.g. Cull-review  (search "Cull" or "review")
    if row["scene"]:
        kws.append(f"Scene-{row['scene']}")             # e.g. Scene-sports
    if row.get("quality_stars"):
        kws.append(f"Stars-{row['quality_stars']}")     # e.g. Stars-3  (search "Stars")
    if row["is_best_in_burst"] and (row["burst_size"] or 1) > 1:
        kws.append("pick-best")
    if row.get("activity"):
        kws.append(row["activity"].lower())
    if row.get("indoor_outdoor") in ("indoor", "outdoor"):
        kws.append(row["indoor_outdoor"].capitalize())  # Indoor / Outdoor
    if row.get("time_of_day") and row["time_of_day"] != "unknown":
        kws.append(f"Time-{row['time_of_day'].replace('_', '')}")  # e.g. Time-goldenhour
    if row.get("animals"):
        kws += [a.lower() for a in json.loads(row["animals"])]
    if row.get("content_type") and row["content_type"] != "photo":
        kws.append(f"Type-{row['content_type']}")       # e.g. Type-screenshot (photos stay untagged)
    if row.get("visible_text"):
        kws.append(row["visible_text"][:80])
    if row.get("monochrome"):
        kws.append("Monochrome")
    seen, out = set(), []                               # de-dup, preserve order
    for t in kws:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out, out


def _ai_note(row: dict) -> str:
    """One-line AI readout for the Instructions field — a channel LR shows but you don't cull by:
    'AI 3* review - soft/blurred'. Keeps the model's suggestion visible without touching Rating."""
    stars = row.get("quality_stars") or 0
    parts = [f"AI {stars}★", row.get("verdict") or "?"]
    reason = row.get("reason") or ""
    tail = reason.split(":", 1)[1].strip() if ":" in reason else ""
    if tail:
        parts.append(tail)
    return " · ".join(parts)


def _read_xmp_fields(path: Path) -> dict:
    """Read Rating/Label/Description already present in a sidecar (via exiftool)."""
    exe = _exiftool_available()
    if not exe:
        return {}
    try:
        proc = subprocess.run([exe, "-j", "-XMP:Rating", "-XMP:Label", "-XMP-dc:Description",
                               "-XMP-dc:Subject", "-XMP-lr:HierarchicalSubject",
                               "-XMP-photoshop:Instructions", str(path)],
                              capture_output=True, text=True, timeout=30)
        data = json.loads(proc.stdout or "[]")
    except Exception:  # noqa: BLE001 - best effort
        return {}
    return data[0] if data else {}


def _read_xmp_ratings(sidecars: "list[Path]") -> dict:
    """Batch-read {sidecar-path-str -> exiftool dict (Rating/Label)} in one exiftool call per chunk."""
    exe = _exiftool_available()
    if not exe or not sidecars:
        return {}
    out = {}
    for i in range(0, len(sidecars), 500):
        chunk = [str(p) for p in sidecars[i:i + 500]]
        try:
            proc = subprocess.run([exe, "-j", "-XMP:Rating", "-XMP:Label", *chunk],
                                  capture_output=True, text=True, timeout=300)
            for d in json.loads(proc.stdout or "[]"):
                out[d.get("SourceFile", "")] = d
        except Exception:  # noqa: BLE001 - best effort
            pass
    return out


def _merge_ai_into_sidecar(target: Path, row: dict, ai_rating: bool = False) -> bool:
    """Add AI caption/keywords/label/Cull-verdict + a Stars|N keyword + an Instructions note to an
    existing sidecar WITHOUT overwriting anything you set. xmp:Rating is written only when
    ai_rating=True (and even then only into a blank), so your star distribution stays yours. Needs
    exiftool."""
    exe = _exiftool_available()
    if not exe:
        return False
    have = _read_xmp_fields(target)
    flat, hier = build_keywords(row)

    def _have_set(v):        # exiftool returns a str for one value, a list for many
        return set() if v in (None, "") else ({v} if isinstance(v, str) else set(v))
    have_subj, have_hier = _have_set(have.get("Subject")), _have_set(have.get("HierarchicalSubject"))

    args = [exe, "-overwrite_original", "-m", "-P"]
    args += [f"-XMP-dc:Subject+={k}" for k in flat if k not in have_subj]            # add only new
    args += [f"-XMP-lr:HierarchicalSubject+={k}" for k in hier if k not in have_hier]
    if row.get("caption") and not have.get("Description"):
        args.append(f"-XMP-dc:Description={row['caption']}")
    if ai_rating and have.get("Rating") in (None, ""):
        args.append(f"-XMP-xmp:Rating={row['quality_stars'] or 0}")
    if EXPORT_COLOR_LABELS and have.get("Label") in (None, "") and row.get("color_label"):
        args.append(f"-XMP-xmp:Label={row['color_label']}")
    note, cur = _ai_note(row), (have.get("Instructions") or "")
    if note != cur and (cur == "" or cur.startswith("AI ")):    # AI-owned note; never clobber yours
        args.append(f"-XMP-photoshop:Instructions={note}")
    if len(args) == 4:       # nothing new to add (all present) -> idempotent no-op
        return True
    args.append(str(target))
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=60).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _is_under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def write_xmp_sidecars(conn: sqlite3.Connection, force: bool, xmp_dir: "Path | None" = None,
                       merge: bool = False, folders: "list[Path] | None" = None,
                       ai_rating: bool = False) -> dict:
    stats = {"written": 0, "merged": 0, "merge_failed": 0, "skipped_exists": 0, "skipped_notok": 0}
    if merge and not _exiftool_available():
        print("  (exiftool not found -> falling back to non-merge: existing sidecars are left "
              "untouched; only missing ones are written, so nothing you set is clobbered.)")
        merge = False
    rows = [dict(r) for r in conn.execute("SELECT * FROM images").fetchall()]
    if xmp_dir is not None:
        xmp_dir = Path(xmp_dir)
    folders = [Path(f).resolve() for f in folders] if folders else None

    for row in rows:
        if row["status"] != "ok":
            stats["skipped_notok"] += 1
            continue
        src = Path(row["path"])
        if folders and not any(_is_under(src, f) for f in folders):
            continue
        if xmp_dir is not None:
            # Mirror the full source path (minus the leading '/') under xmp_dir, so every
            # sidecar maps 1:1 to its RAW and can later be rsync'd back next to it.
            rel = Path(*src.parts[1:]) if src.is_absolute() else src
            sidecar = xmp_dir / rel.with_suffix(".xmp")
            sidecar.parent.mkdir(parents=True, exist_ok=True)
        else:
            sidecar = src.with_suffix(".xmp")

        # --merge: start from the user's existing sidecar (their rating/label/develop) and only
        # ADD the AI fields, so nothing set by hand is lost.
        existing = src.with_suffix(".xmp")
        if merge and existing.exists():
            if sidecar != existing and sidecar.exists() and not force:
                stats["skipped_exists"] += 1
                continue
            try:
                if sidecar != existing:
                    shutil.copy2(existing, sidecar)
            except OSError:
                stats["merge_failed"] += 1
                continue
            stats["merged" if _merge_ai_into_sidecar(sidecar, row, ai_rating) else "merge_failed"] += 1
            continue

        if sidecar.exists() and not force:
            stats["skipped_exists"] += 1
            continue
        flat, hier = build_keywords(row)
        subjects = "".join(f"    <rdf:li>{xml_escape(k)}</rdf:li>\n" for k in flat)
        hiers = "".join(f"    <rdf:li>{xml_escape(k)}</rdf:li>\n" for k in hier)
        rating_attr = f'    xmp:Rating="{row["quality_stars"] or 0}"\n' if ai_rating else ""
        xml = XMP_TEMPLATE.format(
            rating_attr=rating_attr,
            label_attr=f'    xmp:Label="{xml_escape(row["color_label"])}"\n' if EXPORT_COLOR_LABELS and row["color_label"] else "",
            instructions=xml_escape(_ai_note(row)),
            caption=xml_escape(row["caption"] or ""),
            subjects=subjects,
            hier=hiers,
        )
        sidecar.write_text(xml, encoding="utf-8")
        stats["written"] += 1
    return stats


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------

def _fmt_eta(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


def cmd_run(args):
    folders = [Path(f) for f in args.folder]
    for folder in folders:
        if not folder.is_dir():
            sys.exit(f"Not a folder: {folder}")
    import ollama

    # Emit our PID so the run can be stopped even if you forgot to capture $! at launch.
    pidfile = args.pidfile or Path(str(args.db) + ".pid")
    try:
        pidfile.write_text(str(os.getpid()))
    except OSError:
        pidfile = None

    try:
        conn = connect(args.db)
        exts = {"." + e.lower().lstrip(".") for e in args.ext} if args.ext else ALL_EXTENSIONS
        newly = 0
        for folder in folders:
            newly += register_targets(conn, folder, recursive=not args.no_recursive, exts=exts)

        if args.reprocess:
            ph = ",".join("?" * len(args.reprocess))
            n = conn.execute(
                f"UPDATE images SET status='pending' WHERE status='ok' AND base_verdict IN ({ph})",
                args.reprocess).rowcount
            conn.commit()
            print(f"Reprocess: reset {n} row(s) with verdict {args.reprocess} back to pending.")

        if not args.reprocess_stale:
            # Stale rows stay visible in the review app until the new prompt gets to them, so a plain
            # run never picks them up; just say they're there. (Harness version is not part of this:
            # it changes on every commit.)
            under, uparams = under_folders_sql(folders)
            n = conn.execute(
                f"SELECT COUNT(*) c FROM images WHERE status='ok' "
                f"AND (prompt_version IS NULL OR prompt_version != ?) AND {under}",
                [VLM_PROMPT_VERSION] + uparams).fetchone()["c"]
            if n:
                print(f"{n} photo(s) here were analysed with an older prompt; "
                      f"--reprocess-stale re-runs them.")

        statuses = ["pending"] + (["error"] if args.redrive else [])
        if args.force:
            statuses.append("ok")
        placeholders = ",".join("?" * len(statuses))
        where, params = f"status IN ({placeholders})", list(statuses)
        if args.retry_failed and not args.redrive:
            # Besides pending rows: the failed rows under the folders named here that another try can
            # still help (--redrive, every error row in the DB, already includes them).
            under, uparams = under_folders_sql(folders)
            where += f" OR ({RETRYABLE_SQL} AND {under})"
            params += uparams
        if args.reprocess_stale:
            # Stale ok rows are re-run in place: their old results stay readable until a new result
            # succeeds, so no status flip up front. Harness version is deliberately not tested —
            # it changes on every commit and says nothing about prompt drift. OR, not UNION: a row
            # must not appear twice even when --force already includes status='ok'.
            under, uparams = under_folders_sql(folders)
            where += f" OR (status='ok' AND (prompt_version IS NULL OR prompt_version != ?) AND {under})"
            params += [VLM_PROMPT_VERSION] + uparams
        todo = conn.execute(
            f"SELECT path FROM images WHERE {where} ORDER BY filename", params,
        ).fetchall()
        todo = [Path(r["path"]) for r in todo]
        if args.limit:
            todo = todo[: args.limit]

        total_all = conn.execute("SELECT COUNT(*) c FROM images").fetchone()["c"]
        print(f"Library: {total_all} images tracked ({newly} newly queued). "
              f"Processing {len(todo)} now with {MODEL_FALLBACK if args.fast else MODEL_PRIMARY} "
              f"at {MAX_EDGE_OOM if args.fast else MAX_EDGE}px{' (fast)' if args.fast else ''}.")
        if pidfile:
            print(f"PID {os.getpid()} written to {pidfile}  (stop with: kill -INT $(cat {pidfile}))")
        print()
        if not todo:
            print("Nothing to do. (Use --redrive to retry errors, --force to reprocess.)")
            return

        # Is Ollama up? If not, stop before touching any row: every photo would fail the same way
        # and burn one of its MAX_ATTEMPTS.
        try:
            ollama.Client(timeout=PREFLIGHT_TIMEOUT).list()
        except Exception as e:  # noqa: BLE001
            print(f"Ollama isn't answering ({_exc_text(e)[:120]}); nothing was processed, "
                  f"{len(todo)} photo(s) are still waiting.", file=sys.stderr)
            sys.exit(EXIT_OLLAMA_DOWN)

        harness_ver = harness_version()
        register_prompt(conn, VLM_PROMPT_VERSION, VLM_PROMPT)
        print(f"Prompt {VLM_PROMPT_VERSION} · harness {harness_ver}  "
              f"(stamped on every row; prompt text saved to the `prompts` table)")

        client = ollama.Client(timeout=CALL_TIMEOUT)
        done = 0
        left_pending = 0
        lost_turns = lost_in_a_row = 0
        gpu_taken = False
        t_start = time.time()
        try:
            with gpu_queue.Workflow("photo-ingest", priority="background", total=len(todo)) as wf:
                for i, path in enumerate(todo, 1):
                    wf.wait_if_paused()
                    prev = conn.execute(
                        "SELECT status, attempts FROM images WHERE path=?", (str(path),)).fetchone()
                    was_ok = prev is not None and prev["status"] == "ok"
                    attempts = ((prev["attempts"] if prev else 0) or 0) + 1
                    t0 = time.time()
                    try:
                        if wf.id is not None:
                            result = process_one(client, path, args.fast, parent_workflow=wf.id)
                        else:
                            result = process_one(client, path, args.fast)
                    except OllamaDown:
                        # Ollama went away mid-run: this photo and the rest keep their rows as they were
                        # (no attempt recorded), so the next run starts where this one stopped.
                        left_pending = len(todo) - i + 1
                        wf.mark_failed()
                        break
                    except GpuTurnLost as e:
                        # Same for this photo. The next one may have better luck, but several in a
                        # row mean the GPU is taken, and each can cost minutes.
                        lost_turns += 1
                        lost_in_a_row += 1
                        wf.mark_failed()
                        print(f"[{i}/{len(todo)}] {path.name:24s} -> LEFT PENDING, no GPU time: "
                              f"{str(e)[:60]}  ({time.time() - t0:.1f}s)")
                        if lost_in_a_row == MAX_LOST_TURNS:
                            lost_turns += len(todo) - i
                            gpu_taken = True
                            break
                        continue
                    lost_in_a_row = 0
                    if was_ok and result["status"] != "ok":
                        # A stale re-run (or --force) must never replace a good result with an error:
                        # leave the old row untouched, attempts and prompt_version included, and move on.
                        dt = time.time() - t0
                        done += 1
                        wf.advance(done)
                        print(f"[{i}/{len(todo)}] {path.name:24s} -> "
                              f"KEPT previous result: {result.get('error_class') or 'unknown'}  ({dt:.1f}s)")
                        continue
                    result["attempts"] = attempts
                    result["last_attempt_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    result["prompt_version"] = VLM_PROMPT_VERSION
                    result["harness_version"] = harness_ver
                    upsert_result(conn, str(path), result)
                    done += 1
                    wf.advance(done)
                    dt = time.time() - t0
                    avg = (time.time() - t_start) / done
                    eta = avg * (len(todo) - i)
                    if result["status"] == "ok":
                        msg = (f"{result['verdict'].upper():6s} {result['quality_stars']}* "
                               f"sharp={result['sharpness']:.0f} exp={result['exposure_flag']:5s} "
                               f"{result['subject'][:32]}")
                    else:
                        msg = f"ERROR [{result['error_class']}] {result['error_msg'][:60]}"
                    print(f"[{i}/{len(todo)}] {path.name:24s} -> {msg}  ({dt:.1f}s, ETA {_fmt_eta(eta)})")
        except (KeyboardInterrupt, gpu_queue.QueueCancelled):
            print("\nInterrupted — progress saved. Re-run to resume.")

        print(f"\nProcessed {done} image(s) in {_fmt_eta(time.time() - t_start)}.")
        _print_summary(conn)
        if left_pending:
            print(f"Ollama stopped answering; {left_pending} photos left pending", file=sys.stderr)
            sys.exit(EXIT_OLLAMA_DOWN)
        if lost_turns:
            print(f"The GPU was too busy; {lost_turns} photo(s) left for the next run", file=sys.stderr)
            # Only a run that gave up is "try again later". After a stray lost turn the rest of the
            # folder is done, and one photo that always runs out must not hold up every other folder.
            if gpu_taken:
                sys.exit(EXIT_OLLAMA_DOWN)
        print("\nNext: `photo_cull.py export --xmp` to write trial_out/report.csv + XMP sidecars.")
    finally:
        if pidfile:
            try:
                pidfile.unlink()
            except OSError:
                pass


def _print_summary(conn: sqlite3.Connection):
    total = conn.execute("SELECT COUNT(*) c FROM images").fetchone()["c"]
    by_status = {r["status"]: r["c"] for r in
                 conn.execute("SELECT status, COUNT(*) c FROM images GROUP BY status")}
    ok = by_status.get("ok", 0)
    pending = by_status.get("pending", 0)
    errors = by_status.get("error", 0)
    print(f"State: {ok} ok / {pending} pending / {errors} error  (of {total} tracked)")
    if errors:
        print("  Errors by class:")
        for r in conn.execute(
            "SELECT error_class, COUNT(*) c FROM images WHERE status='error' "
            "GROUP BY error_class ORDER BY c DESC"):
            print(f"    {r['error_class'] or 'unknown':12s} {r['c']}")
    if ok:
        print("  Verdicts:")
        for r in conn.execute(
            "SELECT verdict, COUNT(*) c FROM images WHERE status='ok' "
            "GROUP BY verdict ORDER BY c DESC"):
            print(f"    {r['verdict'] or '-':8s} {r['c']}")


def _state_folder_key(path: str, roots: "list[str]") -> "str | None":
    """The folder `--retryable-only` reports for a file. Under a root it is the shoot folder, the
    first two levels below the root (root/YYYY/YYYY-MM-DD), whatever subfolders sit under it, so
    it matches what the watcher globs. With no roots it is the folder that holds the file."""
    if not roots:
        return os.path.dirname(path)
    for root in roots:
        prefix = root.rstrip("/") + "/"
        if path.startswith(prefix):
            rel = path[len(prefix):].split("/")
            return "/".join([root.rstrip("/")] + rel[:min(2, len(rel) - 1)])
    return None


def cmd_folder_state(args):
    """One line per folder: folder, files_on_disk, db_rows, pending, retryable, unreadable (tab
    separated). The watcher reads it to decide whether a folder is finished: files_on_disk equals
    db_rows, and nothing is pending or retryable. Reads the DB read-only, in one query."""
    if args.print_extensions:
        for ext in sorted(ALL_EXTENSIONS):
            print(ext)
        return
    if not args.db.exists():
        sys.exit(f"No database at {args.db}.")
    roots = [str(Path(f)) for f in args.folder]
    if not roots and not args.retryable_only:
        sys.exit("folder-state needs at least one FOLDER (or --retryable-only).")
    conn = sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        if args.retryable_only:
            rows = conn.execute(f"SELECT path FROM images WHERE {RETRYABLE_SQL}").fetchall()
            keys = {_state_folder_key(r[0], roots) for r in rows}
            for key in sorted(k for k in keys if k):
                print(key)
            return
        counts = {f: [0, 0, 0, 0] for f in roots}          # db_rows, pending, retryable, unreadable
        for path, pending, retryable, unreadable in conn.execute(
                f"SELECT path, status='pending', {RETRYABLE_SQL}, "
                f"(status='error' AND NOT ({RETRYABLE_SQL})) FROM images"):
            parent = os.path.dirname(path)
            while True:                                    # every named folder this file sits under
                c = counts.get(parent)
                if c is not None:
                    c[0] += 1
                    c[1] += pending
                    c[2] += retryable
                    c[3] += unreadable
                up = os.path.dirname(parent)
                if up == parent:
                    break
                parent = up
    finally:
        conn.close()
    for f in roots:
        on_disk = sum(1 for _ in iter_targets(Path(f), recursive=True))
        print("\t".join([f, str(on_disk), *map(str, counts[f])]))


def cmd_status(args):
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)
    _print_summary(conn)
    raw_counts = dict(conn.execute(
        f"SELECT raw_check, COUNT(*) FROM images WHERE status='ok' AND {RAW_PATH_SQL} GROUP BY raw_check",
        RAW_PATH_PATTERNS))
    print(f"RAW checks: {raw_counts.get('ok', 0)} ok / {raw_counts.get('damaged', 0)} damaged / "
          f"{raw_counts.get('unsupported', 0)} unsupported / {raw_counts.get(None, 0)} not checked")
    if args.errors:
        print("\nError rows:")
        for r in conn.execute(
            "SELECT filename, error_class, error_msg FROM images WHERE status='error' "
            "ORDER BY error_class"):
            print(f"  {r['filename']:24s} [{r['error_class']}] {r['error_msg'][:80]}")


def cmd_raw_check(args):
    """Backfill RAW checks for indexed originals without changing their culling status."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    if args.limit is not None and args.limit < 0:
        sys.exit("--limit must be non-negative.")

    where = f"status='ok' AND {RAW_PATH_SQL}"
    params = list(RAW_PATH_PATTERNS)
    unchecked = "" if args.force else " AND raw_check IS NULL"
    where += unchecked
    if args.folders:
        under, folder_params = under_folders_sql([folder.resolve() for folder in args.folders])
        where += f" AND {under}"
        params.extend(folder_params)

    conn = connect(args.db)
    ok = damaged = unsupported = skipped = 0
    try:
        rows = conn.execute(f"SELECT path, mtime, size FROM images WHERE {where} ORDER BY path LIMIT ?",
                            (*params, args.limit if args.limit is not None else -1)).fetchall()
        print(f"Checking {len(rows)} RAW original(s).", flush=True)
        for start in range(0, len(rows), 50):
            updates = []
            batch = rows[start:start + 50]
            for path, mtime, size in batch:
                result = check_raw(Path(path))
                if result is None:
                    skipped += 1
                    continue
                state, message = result
                checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                updates.append((state, message, checked_at, path, mtime, size))
                if state == "damaged":
                    damaged += 1
                    print(f"  {path}: {message}", flush=True)
                elif state == "unsupported":
                    unsupported += 1
                    print(f"unsupported: {path}: {message}", flush=True)
                else:
                    ok += 1
            conn.executemany(
                "UPDATE images SET raw_check=?, raw_check_msg=?, raw_checked_at=? "
                "WHERE path=? AND mtime IS ? AND size IS ? AND status='ok'" + unchecked, updates)
            conn.commit()
            print(f"[{start + len(batch)}/{len(rows)}] {ok} ok, {damaged} damaged, "
                  f"{unsupported} unsupported, {skipped} skipped", flush=True)
    finally:
        conn.close()
    print(f"checked {ok + damaged + unsupported}, ok {ok}, damaged {damaged}, "
          f"unsupported {unsupported}, skipped {skipped}")


def _plugin_photo_rows(conn: sqlite3.Connection, folders):
    roots = [Path(folder).resolve() for folder in folders or []]
    for row in conn.execute("SELECT * FROM images WHERE status='ok'"):
        path = Path(row["path"])
        if roots and not any(_is_under(path, root) for root in roots):
            continue
        folder = path.parent.name.replace("\t", " ")
        caption = (row["caption"] or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")
        yield (folder, row["filename"]), caption, row


def write_caption_repair(conn: sqlite3.Connection, out_path: Path,
                         folders: "list[Path] | None" = None) -> int:
    captions = {key: caption for key, caption, _ in _plugin_photo_rows(conn, folders) if caption.strip()}
    with out_path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("#caption-repair v1\n")
        for (folder, filename), caption in captions.items():
            out.write(f"{folder}\t{filename}\t{caption}\n")
    return len(captions)


def _replace_text(path: Path, text: str) -> None:
    """Write a file whole, under a temporary name, then rename it into place. The inbox is on the NAS,
    and overwriting a file there with something shorter leaves zero bytes at its end; the plug-in then
    skips the file as broken (seen 23 Dec 2026). A reader never meets half a file either."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def plugin_line(key, caption: str, row) -> str:
    """One photo's row for the plug-in. A tab or line break inside a keyword (text read off a sign can
    have one) would break the row."""
    flat, _ = build_keywords(dict(row))
    kws = "|".join(re.sub(r"[\t\r\n]+", " ", k).replace("|", "/") for k in flat)
    label = (row["color_label"] or "").replace("\t", " ") if EXPORT_COLOR_LABELS else ""
    return f"{key[0]}\t{key[1]}\t{label}\t{kws}\t{caption}"


def write_plugin_data(conn: sqlite3.Connection, out_path: Path,
                      folders: "list[Path] | None" = None, append: bool = False,
                      resend: bool = False) -> int:
    """Write a TSV for the Lightroom 'AI Cull Sync' plugin — one ok photo per line:
        <shootFolder>\\t<filename>\\t<colorLabel>\\t<kw1|kw2|...>\\t<caption>
    colorLabel stays empty unless EXPORT_COLOR_LABELS (off: you want no colour labels in
    Lightroom), also on rows carried over by append. The plugin applies ONLY keywords + caption
    from this file to the catalog, never rating/flags, so nothing you set is overwritten. Uses the flat keywords from build_keywords
    (Stars-N, Cull-*, …). Caption goes into LrC's Caption field, IPTC-safe and independent of
    your ratings/flags. Matched by (shootFolder, filename) -- not filename alone -- since Sony
    resets its file counter across shoots, so this TSV can safely cover the WHOLE library in one
    sync (select All Photographs), not just one shoot at a time.

    append=True merges into an existing out_path instead of overwriting it -- keyed by
    (shootFolder, filename), so re-running the same shoot just refreshes its rows in place. Lets
    the ingest watcher accumulate many shoots into one pending TSV between Lightroom syncs,
    instead of leaving one file per shoot for you to click through.

    Appending also skips photos whose row was queued before and hasn't changed since (plugin_exports):
    one merged panorama landing in a shoot used to queue the whole shoot again. resend=True queues
    them anyway. Returns how many rows are in the file."""
    fresh: "dict[tuple, str]" = {}
    for key, caption, row in _plugin_photo_rows(conn, folders):
        fresh[key] = plugin_line(key, caption, row)
    out_path = Path(out_path)
    if not append:
        _replace_text(out_path, "\n".join(fresh.values()) + "\n")
        return len(fresh)

    rows: "dict[tuple, str]" = {}
    before = out_path.read_text(encoding="utf-8") if out_path.exists() else ""
    for line in before.split("\n"):
        parts = line.split("\t")
        if len(parts) != 5:            # blank, or broken: one bad line makes the plug-in skip the file
            continue
        if not EXPORT_COLOR_LABELS:
            parts[2] = ""              # an older row's label never reaches Lightroom either
        rows[parts[0], parts[1]] = "\t".join(parts)

    sent = {(r["folder"], r["filename"]): r["row_hash"] for r in conn.execute("SELECT * FROM plugin_exports")}
    hashes = {key: hashlib.sha256(line.encode()).hexdigest() for key, line in fresh.items()}
    for key, line in fresh.items():
        if resend or key in rows or sent.get(key) != hashes[key]:
            rows[key] = line
    after = "\n".join(rows.values()) + "\n" if rows else ""
    if after != before:                # an untouched file can't trip a sync that is reading it
        _replace_text(out_path, after)
    # After the file, so a failed write is queued again next time.
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.executemany("INSERT OR REPLACE INTO plugin_exports VALUES (?, ?, ?, ?)",
                     [(*key, h, now) for key, h in hashes.items() if sent.get(key) != h])
    conn.commit()
    return len(rows)


def cmd_export(args):
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    if args.caption_repair:
        conn = sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            n = write_caption_repair(conn, args.caption_repair, args.folder)
        finally:
            conn.close()
        print(f"Wrote {n} caption repair row(s) to {args.caption_repair}.")
        if not (args.csv or args.plugin_data or args.xmp or args.xmp_dir):
            return
    conn = connect(args.db)
    cluster_bursts(conn, args.burst_gap)
    csv_path = args.csv or Path(CSV_DEFAULT)
    n = export_csv(conn, csv_path)
    print(f"Wrote {n} rows to {csv_path}")
    if args.plugin_data:
        m = write_plugin_data(conn, args.plugin_data, args.folder, append=args.plugin_data_append,
                              resend=args.plugin_data_resend)
        verb = "row(s) now in" if args.plugin_data_append else "row(s) to"
        print(f"{'Merged' if args.plugin_data_append else 'Wrote'} {m} {verb} {args.plugin_data}  (for the Lightroom AI-Cull plugin).")
    if args.xmp or args.xmp_dir:
        stats = write_xmp_sidecars(conn, force=args.force_xmp, xmp_dir=args.xmp_dir,
                                   merge=args.merge, folders=args.folder, ai_rating=args.ai_rating)
        dest = f" into {args.xmp_dir}/ (mirroring the source tree)" if args.xmp_dir else " next to each photo"
        parts = [f"{stats['written']} written"]
        if stats["merged"]:
            parts.append(f"{stats['merged']} merged into existing")
        if stats["merge_failed"]:
            parts.append(f"{stats['merge_failed']} merge failed")
        parts += [f"{stats['skipped_exists']} skipped (exist; use --force-xmp)",
                  f"{stats['skipped_notok']} skipped (not ok)"]
        print(f"XMP sidecars{dest}: " + ", ".join(parts) + ".")
        if not args.xmp_dir:
            print("In Lightroom Classic: select photos -> Metadata > Read Metadata from File.")


def cmd_rederive(args):
    """Recompute each ok row's judgment (base_verdict / quality_stars / verdict / color_label /
    reason) from already-stored CV + VLM columns — no model calls. Use after a derive()/threshold
    change to re-judge the whole library in seconds instead of reprocessing. Idempotent. Leaves
    verdict == base_verdict (un-clustered), mirroring `run`; run `export` to re-cluster bursts."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)

    def base_dist():
        return {r["base_verdict"]: r["c"] for r in conn.execute(
            "SELECT base_verdict, COUNT(*) c FROM images WHERE status='ok' GROUP BY base_verdict")}

    before = base_dist()
    rows = conn.execute(
        "SELECT path, base_verdict, sharpness, exposure_flag, blown_pct, aesthetic, scene, "
        "people_count, eyes_closed, keep_hint, issues, subject FROM images "
        "WHERE status='ok' AND base_verdict IS NOT NULL"     # staged merges were never judged
    ).fetchall()
    for r in rows:
        # keep_hint wasn't persisted before P1. If unknown, INFER it from the existing verdict:
        # a row already judged `keep` must have had keep_hint=True (old logic required it), and the
        # new keep rule is strictly more permissive — so preserving those is always safe. Unknowns
        # on non-keep rows stay False, so nothing is newly promoted without real data.
        keep_hint = bool(r["keep_hint"]) if r["keep_hint"] is not None else (r["base_verdict"] == "keep")
        cv = {"sharpness": r["sharpness"], "exposure_flag": r["exposure_flag"],
              "blown_pct": r["blown_pct"]}
        vlm = {"aesthetic": r["aesthetic"], "scene": r["scene"],
               "people_count": r["people_count"] or 0,
               "eyes_closed": bool(r["eyes_closed"]),
               "keep_hint": keep_hint,
               "issues": json.loads(r["issues"]) if r["issues"] else [],
               "subject": r["subject"] or ""}
        d = derive(cv, vlm)
        conn.execute(
            "UPDATE images SET base_verdict=?, quality_stars=?, verdict=?, color_label=?, reason=? "
            "WHERE path=?",
            (d["base_verdict"], d["quality_stars"], d["verdict"], d["color_label"], d["reason"], r["path"]))
    conn.commit()

    after = base_dist()
    print(f"Re-derived {len(rows)} ok row(s) from stored columns — no model calls, "
          f"harness {harness_version()}. pending/error rows untouched.")
    n_keephint = conn.execute(
        "SELECT COUNT(*) c FROM images WHERE status='ok' AND keep_hint IS NULL").fetchone()["c"]
    print("  base_verdict:")
    for v in ("keep", "review", "reject"):
        b, a = before.get(v, 0), after.get(v, 0)
        delta = f"  ({a - b:+d})" if a != b else ""
        print(f"    {v:7s} {b:6d} -> {a:6d}{delta}")
    if n_keephint:
        print(f"  note: {n_keephint} ok row(s) predate keep_hint -> existing keeps are preserved, "
              f"but review->keep promotions need a reprocess to capture keep_hint.")
    print("Next: `photo_cull.py export --xmp` to re-cluster bursts + regenerate CSV/sidecars.")


def _pearson(xs: list, ys: list):
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = sum((x - mx) ** 2 for x in xs)
    sy = sum((y - my) ** 2 for y in ys)
    if sx == 0 or sy == 0:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / (sx ** 0.5 * sy ** 0.5)


def _print_agreement(rows: list):
    """rows: dicts with quality_stars, verdict, user_rating (>=1). Print AI-vs-you agreement."""
    n = len(rows)
    print(f"\nAI suggestion vs your ratings (n={n} rated):")
    if not n:
        return
    ai = [r["quality_stars"] or 0 for r in rows]
    us = [r["user_rating"] for r in rows]
    exact = sum(1 for a, u in zip(ai, us) if a == u)
    within1 = sum(1 for a, u in zip(ai, us) if abs(a - u) <= 1)
    corr = _pearson(ai, us)
    print(f"  stars exact match : {exact}/{n} ({100 * exact // n}%)")
    print(f"  stars within +/-1 : {within1}/{n} ({100 * within1 // n}%)")
    if corr is not None:
        print(f"  star correlation  : {corr:+.2f}  (1.0 = perfect, 0 = none)")
    # The costly error: AI rejected a frame you actually rated a keeper. Cheap error: the reverse.
    false_reject = [r for r in rows if r["verdict"] == "reject" and r["user_rating"] >= 4]
    false_keep = [r for r in rows if r["verdict"] == "keep" and r["user_rating"] <= 2]
    print(f"  false REJECTS (AI reject, you rated >=4*): {len(false_reject)}   <- the costly misses")
    for r in false_reject[:10]:
        print(f"      {Path(r['path']).name:24s} you={r['user_rating']}*  ai={r['quality_stars']}*")
    print(f"  false keeps   (AI keep,   you rated <=2*): {len(false_keep)}")


def cmd_feedback(args):
    """Read your final Lightroom star rating (+ color label) back from each photo's XMP sidecar into
    the DB (user_rating/user_label), then report how well the AI's suggestion agreed with your call —
    the objective signal for tuning derive()/the prompt."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    if not _exiftool_available():
        sys.exit("feedback needs exiftool to read ratings from the .xmp sidecars.")
    conn = connect(args.db)
    folders = [Path(f).resolve() for f in args.folder] if args.folder else None

    want = []
    for r in conn.execute("SELECT path FROM images WHERE status='ok'"):
        src = Path(r["path"])
        if folders and not any(_is_under(src, f) for f in folders):
            continue
        side = src.with_suffix(".xmp")
        if side.exists():
            want.append((r["path"], side))
    read = _read_xmp_ratings([side for _, side in want])

    def _int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    n_rated = 0
    for path, side in want:
        d = read.get(str(side), {})
        ur = _int(d.get("Rating"))
        ul = d.get("Label") or None
        conn.execute("UPDATE images SET user_rating=?, user_label=? WHERE path=?", (ur, ul, path))
        if ur and ur >= 1:
            n_rated += 1
    conn.commit()

    print(f"Read {len(want)} sidecar(s) next to your RAWs; {n_rated} carry a star rating you set.")
    if not n_rated:
        print("No ratings found yet. In Lightroom: rate photos, then Metadata > Save Metadata to Files "
              "(or enable auto-write to XMP), and re-run feedback.")
        return
    rows = [dict(r) for r in conn.execute(
        "SELECT path, quality_stars, verdict, user_rating FROM images "
        "WHERE status='ok' AND user_rating >= 1")]
    if folders:
        rows = [r for r in rows if any(_is_under(Path(r["path"]), f) for f in folders)]
    _print_agreement(rows)


def cmd_analyze(args):
    """Run a model over a folder's `ok` images via an OpenAI-compatible endpoint and store its
    outputs in `analyses` (path, model, prompt_version) for A/B comparison. Reuses the CV metrics
    already in `images` and the same VLM_PROMPT, so only the model's judgment varies. Resumable:
    skips paths already analyzed by this model+prompt_version unless --force."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)
    api_key = args.api_key or os.environ.get("VLM_API_KEY")
    register_prompt(conn, VLM_PROMPT_VERSION, VLM_PROMPT)
    hv = harness_version()
    folders = [Path(f).resolve() for f in args.folder] if args.folder else None

    done_paths = set()
    if not args.force:
        done_paths = {r["path"] for r in conn.execute(
            "SELECT path FROM analyses WHERE model=? AND prompt_version=? AND status='ok'",
            (args.model, VLM_PROMPT_VERSION))}

    rows = [dict(r) for r in conn.execute(
        "SELECT path, sharpness, exposure_flag, blown_pct FROM images WHERE status='ok'")
        if r["path"] not in done_paths]
    if folders:
        rows = [r for r in rows if any(_is_under(Path(r["path"]), f) for f in folders)]
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        sys.exit("No matching ok images (need `run` to have populated `images` first).")
    print(f"Analyzing {len(rows)} image(s) with '{args.model}' via {args.base_url}  "
          f"(prompt {VLM_PROMPT_VERSION}, harness {hv}) -> analyses.")

    done = errs = 0
    t0 = time.time()
    for i, r in enumerate(rows, 1):
        path = r["path"]
        rec = {"path": path, "model": args.model, "prompt_version": VLM_PROMPT_VERSION,
               "harness_version": hv,
               "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        t_call = time.time()
        try:
            work = to_working(load_source(Path(path)), MAX_EDGE)
            raw = infer_openai(args.base_url, api_key, args.model, jpeg_bytes(work), CALL_TIMEOUT,
                               think=(False if args.no_think else None))
            rec["duration_s"] = round(time.time() - t_call, 2)
            vlm = coerce_vlm(extract_json(raw))
            cv = {"sharpness": r["sharpness"], "exposure_flag": r["exposure_flag"],
                  "blown_pct": r["blown_pct"]}
            d = derive(cv, vlm)
            rec.update({"status": "ok", "caption": vlm["caption"], "subject": vlm["subject"],
                        "scene": vlm["scene"], "people_count": vlm["people_count"],
                        "eyes_closed": int(vlm["eyes_closed"]), "aesthetic": vlm["aesthetic"],
                        "keep_hint": int(vlm["keep_hint"]), "tags": json.dumps(vlm["tags"]),
                        "issues": json.dumps(vlm["issues"]), **d})
            done += 1
            tag = f"{d['verdict']:6s} {d['quality_stars']}* aes={vlm['aesthetic']} {vlm['subject'][:24]} ({rec['duration_s']}s)"
        except Exception as e:  # noqa: BLE001
            rec["duration_s"] = round(time.time() - t_call, 2)
            rec.update({"status": "error", "error_class": "model", "error_msg": _exc_text(e)[:500]})
            errs += 1
            tag = f"ERROR {_exc_text(e)[:70]}"
        cols = ", ".join(rec)
        conn.execute(f"INSERT OR REPLACE INTO analyses({cols}) VALUES({', '.join('?' * len(rec))})",
                     tuple(rec.values()))
        conn.commit()
        print(f"[{i}/{len(rows)}] {Path(path).name:24s} -> {tag}")
    fol = (" --folder " + " ".join(str(f) for f in args.folder)) if args.folder else ""
    print(f"\nDone: {done} ok / {errs} error in {_fmt_eta(time.time() - t0)}.  "
          f"Next: photo_cull.py compare --model '{args.model}'{fol}")


def cmd_embed(args):
    """Embed each `ok` image's caption/tags/etc (build_embed_text) into `embeddings`, for semantic
    search (see review/server.py's /api/semantic_search). Resumable: skips paths already embedded
    at the current EMBED_VERSION unless --force. Cheap/fast (~60-80ms/image, text-only) compared to
    the VLM pass -- fine to run inline right after `run`, e.g. from the ingest watcher."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)
    folders = [Path(f).resolve() for f in args.folder] if args.folder else None
    api_key = args.api_key or os.environ.get("VLM_API_KEY")

    done_paths = set()
    if not args.force:
        done_paths = {r["path"] for r in conn.execute(
            "SELECT path FROM embeddings WHERE embed_version=?", (EMBED_VERSION,))}

    rows = [dict(r) for r in conn.execute(
        "SELECT path, caption, subject, scene, activity, indoor_outdoor, time_of_day, "
        "animals, content_type, tags FROM images WHERE status='ok'")
        if r["path"] not in done_paths]
    if folders:
        rows = [r for r in rows if any(_is_under(Path(r["path"]), f) for f in folders)]
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        print(f"Nothing to embed (all ok images already at embed_version={EMBED_VERSION}).")
        return
    print(f"Embedding {len(rows)} image(s) with '{EMBED_MODEL}' via {args.base_url}  "
          f"(embed_version {EMBED_VERSION}) -> embeddings.")

    done = errs = skipped = 0
    t0 = time.time()
    embed_chunk = 16
    processed = 0
    try:
        with gpu_queue.Workflow("photo-ingest", priority="background", total=len(rows)) as wf:
            for start in range(0, len(rows), embed_chunk):
                batch = rows[start:start + embed_chunk]
                # Reuse one step key across mid-batch checkpoints so the scheduler resumes the
                # existing queued/paused step instead of leaving an orphan step behind (DAN-489).
                step_key = str(uuid4())
                batch_done = 0
                while batch_done < len(batch):
                    wf.wait_if_paused()
                    try:
                        with gpu_queue.lease(
                            "photo-ingest",
                            "photo-embed.v1",
                            priority="background",
                            parent=wf.id,
                            timeout=gpu_queue.INGEST_ACQUIRE_TIMEOUT,
                            total=len(batch),
                            key=step_key,
                        ) as lease:
                            lease.check_active()
                            lease.progress("run", batch_done)
                            yielded = False
                            cancelled = False
                            while batch_done < len(batch):
                                r = batch[batch_done]
                                processed += 1
                                path = r["path"]
                                text = build_embed_text(r)
                                if not text:
                                    skipped += 1
                                else:
                                    try:
                                        vec = infer_embed(args.base_url, api_key, EMBED_MODEL, text)
                                        conn.execute(
                                            "INSERT OR REPLACE INTO embeddings(path, embed_version, model, dims, vector, created_at) "
                                            "VALUES(?,?,?,?,?,?)",
                                            (path, EMBED_VERSION, EMBED_MODEL, len(vec), pack_vector(vec),
                                             datetime.now(timezone.utc).isoformat(timespec="seconds")))
                                        conn.commit()
                                        done += 1
                                    except Exception as e:  # noqa: BLE001
                                        errs += 1
                                        print(f"[{processed}/{len(rows)}] {Path(path).name:24s} -> ERROR {_exc_text(e)[:70]}")
                                batch_done += 1
                                lease.progress("run", batch_done)
                                if processed % 200 == 0 or processed == len(rows):
                                    elapsed = time.time() - t0
                                    eta = (elapsed / processed) * (len(rows) - processed)
                                    print(f"[{processed}/{len(rows)}] embedded  ({elapsed/processed*1000:.0f}ms/img, ETA {_fmt_eta(eta)})")
                                if lease.should_yield and batch_done < len(batch):
                                    if lease.cancelled:
                                        cancelled = True
                                    else:
                                        yielded = True
                                    break
                            if cancelled:
                                lease.finish("cancelled", "response_end", batch_done)
                            elif yielded:
                                lease.finish("checkpoint", "response_end", batch_done)
                            else:
                                lease.finish("ok", "response_end", batch_done)
                            wf.advance(processed)
                            if cancelled:
                                raise gpu_queue.QueueCancelled("step_cancelled")
                    except Exception as err:
                        if gpu_queue.is_paused_error(err):
                            gpu_queue.wait_while_paused("photo-ingest", err.job["id"])
                            continue
                        raise
            if errs:
                wf.mark_failed()
    except (KeyboardInterrupt, gpu_queue.QueueCancelled):
        print("\nInterrupted — progress saved. Re-run to resume.")
    print(f"\nDone: {done} ok / {skipped} skipped (no text) / {errs} error in {_fmt_eta(time.time() - t0)}.")
    if errs:   # non-zero, so the ingest watcher logs "embed FAILED" instead of carrying on silently
        sys.exit(1)


def cmd_embed_images(args):
    """CLIP picture embeddings for each `ok` image into `embeddings` (embed_version CLIP_VERSION),
    for Culling Bay's More like this and typed searches matched against the pictures. Reads each
    photo's embedded preview as `run` does, a few at a time (the NAS read is the slow part, ~0.1 s a
    photo); the model takes ~30 ms on the CPU. Resumable: skips photos already embedded. Newest first."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    if not (CLIP_DIR / "visual" / "model.onnx").exists():
        sys.exit(f"No CLIP model at {CLIP_DIR}. Download visual/ and textual/ from "
                 f"https://huggingface.co/immich-app/{CLIP_MODEL}")
    from concurrent.futures import ThreadPoolExecutor
    conn = connect(args.db)
    folders = [Path(f).resolve() for f in args.folder] if args.folder else None
    done_paths = {r["path"] for r in conn.execute(
        "SELECT path FROM embeddings WHERE embed_version=?", (CLIP_VERSION,))}
    paths = [r["path"] for r in conn.execute("SELECT path FROM images WHERE status='ok' ORDER BY path DESC")
             if r["path"] not in done_paths]
    if folders:
        paths = [p for p in paths if any(_is_under(Path(p), f) for f in folders)]
    if args.limit:
        paths = paths[: args.limit]
    if not paths:
        print(f"Nothing to embed (all ok images already at {CLIP_VERSION}).")
        return
    print(f"Embedding {len(paths)} picture(s) with CLIP {CLIP_MODEL} ({args.workers} readers) -> embeddings.")
    clip = Clip(threads=args.threads)

    def load(p):
        try:
            im = load_source(Path(p))
            im.thumbnail((448, 448))   # CLIP sees 224 px; keep a margin for the centre crop
            return p, im, None
        except Exception as e:  # noqa: BLE001
            return p, None, e

    done = errs = 0
    t0 = time.time()
    chunk = 64   # read ahead a chunk at a time, so loaded previews never pile up in memory
    with ThreadPoolExecutor(args.workers) as ex:
        for start in range(0, len(paths), chunk):
            rows = []
            for p, im, err in ex.map(load, paths[start:start + chunk]):
                if err is None:
                    try:
                        vec = clip.image(im)
                    except Exception as e:  # noqa: BLE001
                        err = e
                if err is not None:
                    errs += 1
                    print(f"{Path(p).name:24s} -> ERROR {_exc_text(err)[:70]}")
                    continue
                rows.append((p, CLIP_VERSION, CLIP_MODEL, len(vec), pack_vector(vec),
                             datetime.now(timezone.utc).isoformat(timespec="seconds")))
            # one short write per chunk: the ingest watcher writes to this database too
            conn.executemany("INSERT OR REPLACE INTO embeddings(path, embed_version, model, dims, vector, created_at) "
                             "VALUES(?,?,?,?,?,?)", rows)
            conn.commit()
            done += len(rows)
            n = min(start + chunk, len(paths))
            if n % 1024 == 0 or n == len(paths):
                elapsed = time.time() - t0
                print(f"[{n}/{len(paths)}] embedded  ({elapsed / n * 1000:.0f}ms/img, "
                      f"ETA {_fmt_eta(elapsed / n * (len(paths) - n))})", flush=True)
    print(f"\nDone: {done} ok / {errs} error in {_fmt_eta(time.time() - t0)}.")
    if errs:   # non-zero, so the ingest watcher logs "embed-images FAILED"
        sys.exit(1)


def cmd_faces(args):
    """Every face in each `ok` image into `faces` (face_version FACE_VERSION): its box and landmarks
    as fractions of the picture, quality numbers, and a 512-d ArcFace vector, for grouping faces into
    people. Reads each photo's embedded preview as `run` does, a few at a time; detection and
    recognition take ~0.5 s a photo on the CPU. A photo checked with no faces still gets a
    `faces_checked` row, so the run is resumable. A photo that errors gets none, so a later run
    retries it. Newest first."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    if not all((FACE_DIR / part / "model.onnx").exists() for part in ("detection", "recognition")):
        sys.exit(f"No face model at {FACE_DIR}. Download detection/ and recognition/ from "
                 f"https://huggingface.co/immich-app/{FACE_MODEL}")
    from concurrent.futures import ThreadPoolExecutor
    conn = connect(args.db)
    folders = [Path(f).resolve() for f in args.folder] if args.folder else None
    done_paths = set() if args.force else {r["path"] for r in conn.execute(
        "SELECT path FROM faces_checked WHERE face_version=?", (FACE_VERSION,))}
    paths = [r["path"] for r in conn.execute("SELECT path FROM images WHERE status='ok' ORDER BY path DESC")
             if r["path"] not in done_paths]
    if folders:
        paths = [p for p in paths if any(_is_under(Path(p), f) for f in folders)]
    if args.limit:
        paths = paths[: args.limit]
    if not paths:
        print(f"Nothing to check (all ok images already at {FACE_VERSION}).")
        return
    print(f"Finding faces in {len(paths)} picture(s) with {FACE_MODEL} ({args.workers} readers) -> faces.")
    fc = Faces(threads=args.threads)

    def load(p):
        try:
            return p, load_source(Path(p)), None
        except Exception as e:  # noqa: BLE001
            return p, None, e

    done = errs = nfaces = 0
    t0 = time.time()
    chunk = 16   # read ahead a chunk at a time, so loaded pictures (a JPEG can be 50 MB decoded) never pile up in memory
    with ThreadPoolExecutor(args.workers) as ex:
        for start in range(0, len(paths), chunk):
            found = []   # (path, its faces) for the photos that read and ran well this chunk
            for p, im, err in ex.map(load, paths[start:start + chunk]):
                if err is None:
                    try:
                        found.append((p, fc.find(im)))
                    except Exception as e:  # noqa: BLE001
                        err = e
                if err is not None:
                    errs += 1
                    print(f"{Path(p).name:24s} -> ERROR {_exc_text(err)[:70]}")
                    continue
            # one short write per chunk, faces and checked rows together: the ingest watcher writes to
            # this database too, and a photo is never checked without its faces being there
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with conn:
                for p, found_faces in found:
                    if args.force:   # the one case that changes face ids: the photo's old rows go, new ones come
                        conn.execute("DELETE FROM faces WHERE path=? AND face_version=?", (p, FACE_VERSION))
                    elif conn.execute("SELECT 1 FROM faces_checked WHERE path=? AND face_version=?",
                                      (p, FACE_VERSION)).fetchone():
                        continue   # another run (the watcher's) checked it meanwhile: keep its face ids
                    conn.executemany(
                        "INSERT INTO faces(path, face_version, x0, y0, x1, y1, kps, score, sharp, eye_px, box_px, "
                        "vector, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        [(p, FACE_VERSION, *f["box"], json.dumps([[round(x, 5), round(y, 5)] for x, y in f["kps"]]),
                          f["score"], f["sharp"], f["eye_px"], f["box_px"], pack_vector(f["vector"]), now)
                         for f in found_faces])
                    conn.execute("INSERT OR REPLACE INTO faces_checked(path, face_version, faces, checked_at) "
                                 "VALUES(?,?,?,?)", (p, FACE_VERSION, len(found_faces), now))
                    done += 1
                    nfaces += len(found_faces)
            n = min(start + chunk, len(paths))
            if n % 128 == 0 or n == len(paths):
                elapsed = time.time() - t0
                print(f"[{n}/{len(paths)}] checked  ({elapsed / n * 1000:.0f}ms/photo, {nfaces} faces so far, "
                      f"ETA {_fmt_eta(elapsed / n * (len(paths) - n))})", flush=True)
    print(f"\nDone: {done} ok / {errs} error, {nfaces} faces, in {_fmt_eta(time.time() - t0)}.")
    if errs:   # non-zero, so the ingest watcher logs "faces FAILED"
        sys.exit(1)


def cmd_pets(args):
    """Every dog and cat in each `ok` image into `faces` (face_version PET_VERSION), as the `faces` step
    does for people: box, quality numbers and a 512-d vector, for Culling Bay's People. Reads each photo's
    embedded preview as `faces` does; needs torch, ultralytics and timm (venv-pets/bin/python). A photo
    checked with no animals still gets a `faces_checked` row, so the run is resumable. A photo that errors
    gets none, so a later run retries it. Newest first."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    missing = [f for f in (PET_DET_FILE, "projection.npz") if not (PET_DIR / f).exists()]
    if missing:
        sys.exit(f"No pet model files in {PET_DIR}: missing {', '.join(missing)}.")
    conn = connect(args.db)
    folders = [Path(f).resolve() for f in args.folder] if args.folder else None
    chunk_paths_file = getattr(args, "_chunk_paths", None)
    if chunk_paths_file:
        paths = [line for line in Path(chunk_paths_file).read_text(encoding="utf-8").splitlines() if line]
    else:
        done_paths = set() if args.force else {r["path"] for r in conn.execute(
            "SELECT path FROM faces_checked WHERE face_version=?", (PET_VERSION,))}
        paths = [r["path"] for r in conn.execute("SELECT path FROM images WHERE status='ok' ORDER BY path DESC")
                 if r["path"] not in done_paths]
        if folders:
            paths = [p for p in paths if any(_is_under(Path(p), f) for f in folders)]
        if args.limit:
            paths = paths[: args.limit]
    if not paths:
        print(f"Nothing to check (all ok images already at {PET_VERSION}).")
        return

    chunk = 16   # read ahead a chunk at a time, so loaded pictures never pile up in memory
    if gpu_queue.is_enabled() and not chunk_paths_file and args.device != "cpu":
        # Run each bounded chunk in a short-lived child process inside a `photo-pets.v1` lease
        # so process exit frees 100% of CUDA memory before yielding to other apps.
        print(f"Finding pets in {len(paths)} picture(s) with {PET_VERSION} via GPU scheduler "
              f"(bounded {chunk}-photo chunks, {args.workers} readers) -> faces.")
        t0 = time.time()
        errs = 0
        try:
            with gpu_queue.Workflow("photo-ingest", priority="background", total=len(paths)) as wf:
                for start in range(0, len(paths), chunk):
                    wf.wait_if_paused()
                    batch = paths[start:start + chunk]
                    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
                        tf.write("\n".join(batch) + "\n")
                        tmp_path = tf.name
                    try:
                        with gpu_queue.lease(
                            "photo-ingest",
                            "photo-pets.v1",
                            priority="background",
                            parent=wf.id,
                            timeout=gpu_queue.INGEST_ACQUIRE_TIMEOUT,
                        ) as lease:
                            lease.check_active()
                            lease.progress("run", 0)
                            cmd = [
                                sys.executable, str(Path(__file__).resolve()), "pets",
                                "--db", str(args.db),
                                "--workers", str(args.workers),
                                "--device", args.device,
                                "--_chunk-paths", tmp_path,
                            ]
                            if args.force:
                                cmd.append("--force")
                            child_env = {**os.environ, "PHOTO_CULL_GPU_QUEUE": "off"}
                            rc = subprocess.run(cmd, env=child_env, check=False).returncode
                            if rc == 0:
                                lease.finish("ok", "child_exit", 1)
                            else:
                                errs += 1
                                lease.finish("error", "child_exit", 0)
                        wf.advance(min(start + chunk, len(paths)))
                    finally:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                if errs:
                    wf.mark_failed()
        except (KeyboardInterrupt, gpu_queue.QueueCancelled):
            print("\nInterrupted — progress saved. Re-run to resume.")
        print(f"\nDone: {len(paths)} checked in {_fmt_eta(time.time() - t0)} ({errs} chunk error(s)).")
        if errs:
            sys.exit(1)
        return

    from concurrent.futures import ThreadPoolExecutor
    pets = Pets(device=args.device)
    try:
        device = pets.load()
    except ImportError as e:
        sys.exit(f"Pets need torch, ultralytics and timm ({e}). Run it with venv-pets/bin/python "
                 f"(how to build it: requirements-pets.txt).")
    print(f"Finding pets in {len(paths)} picture(s) with {PET_VERSION} on {device} ({args.workers} readers) -> faces.")

    def load(p):
        try:
            return p, load_source(Path(p)), None
        except Exception as e:  # noqa: BLE001
            return p, None, e

    done = errs = nfound = 0
    t0 = time.time()
    chunk = 16   # read ahead a chunk at a time, so loaded pictures never pile up in memory
    with ThreadPoolExecutor(args.workers) as ex:
        for start in range(0, len(paths), chunk):
            found = []   # (path, its animals) for the photos that read and ran well this chunk
            for p, im, err in ex.map(load, paths[start:start + chunk]):
                if err is None:
                    try:
                        found.append((p, pets.find(im)))
                    except Exception as e:  # noqa: BLE001
                        err = e
                if err is not None:
                    errs += 1
                    print(f"{Path(p).name:24s} -> ERROR {_exc_text(err)[:70]}")
                    continue
            # one short write per chunk, rows and checked rows together, as in cmd_faces
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with conn:
                for p, animals in found:
                    if args.force:   # the one case that changes face ids: the photo's old rows go, new ones come
                        conn.execute("DELETE FROM faces WHERE path=? AND face_version=?", (p, PET_VERSION))
                    elif conn.execute("SELECT 1 FROM faces_checked WHERE path=? AND face_version=?",
                                      (p, PET_VERSION)).fetchone():
                        continue   # another run checked it meanwhile: keep its face ids
                    conn.executemany(
                        "INSERT INTO faces(path, face_version, x0, y0, x1, y1, kps, score, sharp, eye_px, box_px, "
                        "vector, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        [(p, PET_VERSION, *a["box"], None, a["score"], a["sharp"], None, a["box_px"],
                          pack_vector(a["vector"]), now) for a in animals])
                    conn.execute("INSERT OR REPLACE INTO faces_checked(path, face_version, faces, checked_at) "
                                 "VALUES(?,?,?,?)", (p, PET_VERSION, len(animals), now))
                    done += 1
                    nfound += len(animals)
            n = min(start + chunk, len(paths))
            if n % 128 == 0 or n == len(paths):
                elapsed = time.time() - t0
                print(f"[{n}/{len(paths)}] checked  ({elapsed / n * 1000:.0f}ms/photo, {nfound} animals so far, "
                      f"ETA {_fmt_eta(elapsed / n * (len(paths) - n))})", flush=True)
    print(f"\nDone: {done} ok / {errs} error, {nfound} animals, in {_fmt_eta(time.time() - t0)}.")
    if errs:   # non-zero, so the ingest watcher logs "pets FAILED"
        sys.exit(1)


def group_faces(vecs: np.ndarray, folders: np.ndarray, good: np.ndarray, ids: np.ndarray, say=lambda msg: None):
    """Cluster faces into groups: (grp, stats). `vecs` are the faces' unit vectors (n x 512), `folders`
    an int per face for the folder (day) it was shot in, `good` which faces are clustered at all and
    `ids` the face ids. grp[i] is the group's smallest face id, or -1 for a face in no group.

      1. per folder, the good faces cluster by average linkage on cosine distance, cut at FACE_DAY_CUT;
      2. across folders, each day-cluster of 2+ faces is its normalised mean, and those means cluster the
         same way, cut at FACE_ACROSS_CUT. Two day-clusters from one folder are 2.0 apart, so people
         photographed together never join (stage 1 already kept them apart);
      3. the rest (faces alone in their day-cluster, and weak faces) join the nearest group's mean at
         FACE_ATTACH_SIM or more, else stay out.
    `say` gets a progress line per stage."""
    from scipy.cluster.hierarchy import fcluster, linkage
    from scipy.spatial.distance import squareform
    n = len(ids)
    gi = np.full(n, -1, np.int64)               # group number (0..G-1) per face, -1 for none
    stats = {"good": int(good.sum()), "folders": 0, "day_clusters": 0, "multi": 0, "groups": 0, "attached": 0}

    # 1. per folder
    good_idx = np.flatnonzero(good)
    order = good_idx[np.argsort(folders[good_idx], kind="stable")]
    runs = np.split(order, np.flatnonzero(np.diff(folders[order])) + 1) if len(order) else []
    multi: list[tuple[int, np.ndarray]] = []    # (folder, member indices) of the day-clusters with 2+ faces
    day_clusters = 0
    for r, run in enumerate(runs, 1):
        if len(run) == 1:
            labels = np.ones(1, int)
        else:
            labels = fcluster(linkage(vecs[run], method="average", metric="cosine"), t=FACE_DAY_CUT, criterion="distance")
        by_label = np.argsort(labels, kind="stable")
        for part in np.split(by_label, np.flatnonzero(np.diff(labels[by_label])) + 1):
            day_clusters += 1
            if len(part) >= 2:
                multi.append((int(folders[run[0]]), run[part]))
        if r % 200 == 0 and r != len(runs):
            say(f"[1/3] per day: {r}/{len(runs)} folders")
    stats.update(folders=len(runs), day_clusters=day_clusters, multi=len(multi))
    say(f"[1/3] per day: {len(runs)} folders -> {day_clusters} day-clusters, {len(multi)} with 2 or more faces")

    # 2. across folders
    k = len(multi)
    if k:
        means = np.stack([vecs[m].mean(axis=0) for _, m in multi])
        means /= np.maximum(np.linalg.norm(means, axis=1, keepdims=True), 1e-12)
        if k == 1:
            across = np.ones(1, int)
        else:
            fol = np.array([f for f, _ in multi])
            dist = np.clip(1.0 - means @ means.T, 0.0, 2.0)
            dist[fol[:, None] == fol[None, :]] = 2.0
            np.fill_diagonal(dist, 0.0)
            across = fcluster(linkage(squareform(dist, checks=False), method="average"), t=FACE_ACROSS_CUT,
                              criterion="distance")
            del dist
        for (_, members), g in zip(multi, across):
            gi[members] = g - 1
    G = int(gi.max()) + 1 if k else 0
    stats["groups"] = G
    say(f"[2/3] across days: {k} day-clusters -> {G} groups")

    # 3. the rest join the nearest group
    if G:
        sel = np.flatnonzero(gi >= 0)
        o = sel[np.argsort(gi[sel], kind="stable")]
        sums = np.add.reduceat(vecs[o], np.flatnonzero(np.r_[True, np.diff(gi[o]) != 0]), axis=0)
        sums /= np.maximum(np.linalg.norm(sums, axis=1, keepdims=True), 1e-12)
        loose = np.flatnonzero(gi < 0)
        for start in range(0, len(loose), 4096):
            part = loose[start:start + 4096]
            sims = vecs[part] @ sums.T
            best = sims.argmax(axis=1)
            near = sims[np.arange(len(part)), best] >= FACE_ATTACH_SIM
            gi[part[near]] = best[near]
            stats["attached"] += int(near.sum())
    say(f"[3/3] attach: {stats['attached']} loose faces joined a group, {int((gi < 0).sum())} are in none")

    grp = np.full(n, -1, np.int64)
    if G:
        key = np.full(G, np.iinfo(np.int64).max, np.int64)
        member = gi >= 0
        np.minimum.at(key, gi[member], ids[member])
        grp[member] = key[gi[member]]
    return grp, stats


def cmd_faces_group(args):
    """Group every face at FACE_VERSION, and every pet at PET_VERSION, by who it looks like (see group_faces)
    into `face_groups`, which the review server's People index reads. People and pets are grouped apart
    (each version on its own, with its own idea of a good sighting) and written in one transaction. It never
    reads what Danny named, so a rerun can't undo a correction. It looks at the whole library, not a folder,
    because a new shoot can join an old group. Skipped when the faces and pets are the same as at the last
    run (same counts and highest ids), unless --force."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)
    try:
        _faces_group(conn, args)
    finally:
        conn.close()


def _group_version(conn, version: str, pet: bool, count: int, noun: str):
    """(ids, grp) for the `count` faces at `version`: loaded, judged good (a person's face by detector score
    and sharpness, a pet by score and box_px) and grouped with group_faces. `noun` names them in the
    progress lines (the pets' stage lines start with it)."""
    print(f"Loading {count} {noun} ...", flush=True)
    ids, scores, quality, folder_of = [], [], [], []   # quality: a pet's box_px, a face's sharpness
    vecs = np.zeros((count + 4096, 512), np.float32)   # the backfill may add rows while we read: room for a few
    folders: dict[str, int] = {}
    n = 0
    for r in conn.execute("SELECT id, path, score, sharp, box_px, vector FROM faces WHERE face_version=? ORDER BY id",
                          (version,)):
        if n == len(vecs):
            vecs = np.concatenate([vecs, np.zeros_like(vecs)])
        blob, usable = r["vector"], r["vector"] is not None and len(r["vector"]) == 512 * 4
        if usable:
            vecs[n] = unpack_vector(blob)
        ids.append(r["id"])
        scores.append(r["score"] if usable and r["score"] is not None else -1.0)   # no vector, or no score: never "good"
        q = r["box_px"] if pet else r["sharp"]
        quality.append(q if q is not None else -1.0)
        folder_of.append(folders.setdefault(os.path.dirname(r["path"]), len(folders)))
        n += 1
    vecs = vecs[:n]
    ids, scores, quality, folder_of = (np.array(a) for a in (ids, scores, quality, folder_of))
    norms = np.linalg.norm(vecs, axis=1)
    vecs /= np.maximum(norms, 1e-12)[:, None]
    if pet:
        good = (scores >= PET_GOOD_SCORE) & (quality >= PET_GOOD_PX) & (norms > 0)
    else:
        good = (scores >= FACE_GOOD_SCORE) & (quality >= FACE_GOOD_SHARP) & (norms > 0)
    print(f"Grouping {n} {noun} ({int(good.sum())} good) from {len(folders)} folders.", flush=True)
    say = (lambda m: print(f"pets {m}", flush=True)) if pet else (lambda m: print(m, flush=True))
    grp, _ = group_faces(vecs, folder_of, good, ids, say=say)
    return ids, grp


def _faces_group(conn, args):
    t0 = time.time()
    count, top = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM faces WHERE face_version=?",
                              (FACE_VERSION,)).fetchone()
    pcount, ptop = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM faces WHERE face_version=?",
                                (PET_VERSION,)).fetchone()
    if not count and not pcount:
        print(f"No faces at {FACE_VERSION} yet. Run `faces` first.")
        return
    meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM face_groups_meta")}
    if (not args.force and meta.get("version") == FACE_GROUP_VERSION and meta.get("faces_count") == str(count)
            and meta.get("faces_max_id") == str(top) and meta.get("pets_count") == str(pcount)
            and meta.get("pets_max_id") == str(ptop)):
        what = f"{count} faces" + (f" and {pcount} pets" if pcount else "")
        print(f"Nothing to do: the {what} are as they were at the last grouping ({meta.get('computed_at')}).")
        return

    groups = []   # (ids, grp, noun) per version that has any faces
    if count:
        groups.append((*_group_version(conn, FACE_VERSION, False, count, "faces"), "faces"))
    if pcount:
        groups.append((*_group_version(conn, PET_VERSION, True, pcount, "pets"), "pets"))
    ids_of = {noun: ids for ids, _, noun in groups}
    n, pn = len(ids_of.get("faces", ())), len(ids_of.get("pets", ()))

    computed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")   # a rerun in the same second still differs
    with conn:   # one transaction: the server sees the old grouping or the new one, never half
        conn.execute("DELETE FROM face_groups")
        conn.executemany("INSERT INTO face_groups(face_id, grp) VALUES(?,?)",
                         [(int(i), int(g) if g >= 0 else None) for ids, grp, _ in groups for i, g in zip(ids, grp)])
        conn.execute("DELETE FROM face_groups_meta")
        conn.executemany("INSERT INTO face_groups_meta(k, v) VALUES(?,?)",
                         [("faces_count", str(n)), ("faces_max_id", str(int(ids_of["faces"].max()) if n else 0)),
                          ("pets_count", str(pn)), ("pets_max_id", str(int(ids_of["pets"].max()) if pn else 0)),
                          ("version", FACE_GROUP_VERSION), ("computed_at", computed_at)])
    for ids, grp, noun in groups:
        sizes = np.unique(grp[grp >= 0], return_counts=True)[1]
        print(f"\nDone: {len(sizes)} {'' if noun == 'faces' else 'pet '}groups ({int((sizes >= 3).sum())} with 3 or more faces), "
              f"{int(sizes.sum())} of {len(ids)} {noun} grouped, in {_fmt_eta(time.time() - t0)}.")


# ----------------------------------------------------------------------------
# Geotags: GPS from EXIF, and an offline place name from GeoNames
# ----------------------------------------------------------------------------
GEO_DIR_DEFAULT = "trial_out/geo"   # cities1000.txt, admin1CodesASCII.txt, countryInfo.txt
GEO_URL = "https://download.geonames.org/export/dump/"   # free, CC BY 4.0


def read_gps(paths: "list[str]") -> "dict[str, tuple | None]":
    """{path: (lat, lon), or None when the file has no GPS}. exiftool reads every format in the
    library (CR3 and HEIC included) and signs the coordinates. Four exiftool processes run at once
    on 500 files each: over the NAS each file costs about 0.1 s of waiting, not CPU."""
    from concurrent.futures import ThreadPoolExecutor

    def run(batch):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("\n".join(batch) + "\n")
            argfile = fh.name
        try:
            return subprocess.run(["exiftool", "-n", "-T", "-fast2", "-FilePath", "-Composite:GPSLatitude",
                                   "-Composite:GPSLongitude", "-@", argfile],
                                  capture_output=True, text=True, timeout=900).stdout
        finally:
            os.unlink(argfile)

    out = {}
    with ThreadPoolExecutor(4) as pool:
        outputs = list(pool.map(run, [paths[i:i + 500] for i in range(0, len(paths), 500)]))
    for stdout in outputs:
        for line in stdout.splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            try:
                lat, lon = float(parts[1]), float(parts[2])
            except ValueError:
                out[parts[0]] = None
                continue
            out[parts[0]] = None if (lat == 0 and lon == 0) else (lat, lon)
    return out


class Places:
    """Nearest GeoNames town (population 1000+) to a point, offline: 'Lanai City, Hawaii, United
    States'. A town, not an address -- out in the wilds it names the nearest one."""

    def __init__(self, geo_dir: Path):
        from scipy.spatial import cKDTree
        geo_dir = Path(geo_dir)
        if not (geo_dir / "cities1000.txt").exists():
            sys.exit(f"No GeoNames data in {geo_dir}. Download cities1000.zip (unzip it), "
                     f"admin1CodesASCII.txt and countryInfo.txt from {GEO_URL}")
        regions = {}
        for line in (geo_dir / "admin1CodesASCII.txt").read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                regions[parts[0]] = parts[1]
        countries = {}
        for line in (geo_dir / "countryInfo.txt").read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if line and not line.startswith("#") and len(parts) > 4:
                countries[parts[0]] = parts[4]
        self.labels, pts = [], []
        for line in (geo_dir / "cities1000.txt").read_text(encoding="utf-8").splitlines():
            f = line.split("\t")
            lat, lon = float(f[4]), float(f[5])
            cc = f[8]
            region = regions.get(f"{cc}.{f[10]}", "")
            self.labels.append(", ".join(x for x in (f[1], region, countries.get(cc, cc)) if x))
            pts.append(self._xyz(lat, lon))
        self.tree = cKDTree(np.array(pts))

    @staticmethod
    def _xyz(lat, lon):
        la, lo = np.radians(lat), np.radians(lon)
        return (np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la))

    def name(self, lat: float, lon: float) -> str:
        return self.labels[int(self.tree.query(self._xyz(lat, lon))[1])]


def cmd_geotag(args):
    """Read GPS from each ok image not yet checked (or all with --force) into gps_lat/gps_lon, and
    name the nearest town in `place`. Resumable; the ingest watcher runs it for each new shoot."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)
    places = Places(args.geo_dir)
    q = "SELECT path FROM images WHERE status='ok'" + ("" if args.force else " AND gps_checked IS NULL")
    paths = [r["path"] for r in conn.execute(q)]
    if args.folder:
        folders = [Path(f).resolve() for f in args.folder]
        paths = [p for p in paths if any(_is_under(Path(p), f) for f in folders)]
    if not paths:
        print("Nothing to geotag.")
        return
    t0, found = time.time(), 0
    for i in range(0, len(paths), 2000):
        chunk = paths[i:i + 2000]
        gps = read_gps(chunk)
        rows = []
        for p in chunk:
            g = gps.get(p)
            rows.append((g[0] if g else None, g[1] if g else None, places.name(*g) if g else None, p))
            found += bool(g)
        conn.executemany("UPDATE images SET gps_lat=?, gps_lon=?, place=?, gps_checked=1 WHERE path=?", rows)
        conn.commit()
        print(f"[{min(i + 2000, len(paths))}/{len(paths)}] {found} with GPS so far "
              f"({_fmt_eta(time.time() - t0)})", flush=True)
    print(f"Done: {found} of {len(paths)} image(s) have GPS.")


# ----------------------------------------------------------------------------
# Shot info: drive mode, sequence and AF point, from the camera's own tags
# ----------------------------------------------------------------------------
# For Culling Bay: exact bursts and brackets where the camera says so (Sony counts frames within
# each press of the shutter; Canon marks AEB brackets), and the AF point, for the focus check.
# Checked on the library's cameras on 2026-10-11: the A7R III writes FocusLocation, ReleaseMode
# and SequenceNumber; Canon bodies write AF points relative to the centre, a drive and a bracket
# mode (their SequenceNumber stays 0); the Nikon D40 and D60 name their AF point.

SHOT_TAGS = ["-Make", "-Orientation#", "-FocusLocation", "-AFPointsInFocus", "-AFAreaXPositions",
             "-AFAreaYPositions", "-AFImageWidth", "-AFImageHeight", "-AFPoint", "-ReleaseMode",
             "-SequenceNumber", "-ExposureCompensation#", "-ContinuousDrive", "-BracketMode", "-ShootingMode"]
NIKON_AF = {"center": (.5, .5), "left": (.3, .5), "right": (.7, .5), "top": (.5, .3), "upper": (.5, .3),
            "bottom": (.5, .7), "lower": (.5, .7)}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def upright(u: float, v: float, orientation) -> tuple[float, float]:
    """A point as fractions of the sensor frame -> fractions of the upright photo."""
    o = int(_num(orientation) or 1)
    if o == 6:       # rotated 90 clockwise to view
        return 1 - v, u
    if o == 8:       # rotated 90 anticlockwise
        return v, 1 - u
    if o == 3:
        return 1 - u, 1 - v
    return u, v


def parse_shot(t: dict) -> dict:
    """One file's tags (name -> text, '-' when absent) -> {drive, seq, ev, af_u, af_v}."""
    make = (t.get("Make") or "").lower()
    val = lambda k: "" if t.get(k) in (None, "-") else str(t[k])
    drive = None
    if "sony" in make and val("ReleaseMode"):
        rm = val("ReleaseMode").lower()
        drive = "bracket" if "bracket" in rm else "continuous" if "continuous" in rm else "single"
    elif "canon" in make and (val("ContinuousDrive") or val("BracketMode")):
        bm, cd = val("BracketMode").lower(), val("ContinuousDrive").lower()
        drive = "bracket" if bm and bm != "off" else "continuous" if cd.startswith("continuous") else "single"
    elif "nikon" in make and val("ShootingMode"):
        sm = val("ShootingMode").lower()
        drive = "bracket" if "bracket" in sm else "continuous" if "continuous" in sm else "single"
    seq = _num(val("SequenceNumber")) if "sony" in make else None
    af = None
    fl = [_num(x) for x in val("FocusLocation").split()]
    if len(fl) == 4 and None not in fl and fl[0] and fl[1] and (fl[2] or fl[3]):
        af = (fl[2] / fl[0], fl[3] / fl[1])
    elif val("AFAreaXPositions") and val("AFPointsInFocus"):
        xs = [_num(x) for x in val("AFAreaXPositions").split()]
        ys = [_num(y) for y in val("AFAreaYPositions").split()]
        w, h = _num(val("AFImageWidth")), _num(val("AFImageHeight"))
        idx = [int(i) for i in re.findall(r"\d+", val("AFPointsInFocus")) if int(i) < min(len(xs), len(ys))]
        if idx and w and h:   # Canon: offsets from the centre, y pointing up
            af = (sum(w / 2 + xs[i] for i in idx) / len(idx) / w, sum(h / 2 - ys[i] for i in idx) / len(idx) / h)
    elif val("AFPoint"):
        u, v = .5, .5
        for word, (wu, wv) in NIKON_AF.items():
            if word in val("AFPoint").lower():
                u, v = (wu if wu != .5 else u), (wv if wv != .5 else v)
        af = (u, v) if val("AFPoint").lower() not in ("none", "(none)", "") else None
    if af and not (0 <= af[0] <= 1 and 0 <= af[1] <= 1):
        af = None
    if af:
        af = upright(af[0], af[1], t.get("Orientation"))
    return {"drive": drive, "seq": int(seq) if seq is not None else None, "ev": _num(val("ExposureCompensation")),
            "af_u": round(af[0], 4) if af else None, "af_v": round(af[1], 4) if af else None}


def read_shot_info(paths: "list[str]") -> "dict[str, dict]":
    """{path: parse_shot(...)} for every file exiftool could read; same batching as read_gps."""
    from concurrent.futures import ThreadPoolExecutor
    names = [t.lstrip("-").rstrip("#") for t in SHOT_TAGS]

    def run(batch):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("\n".join(batch) + "\n")
            argfile = fh.name
        try:
            return subprocess.run(["exiftool", "-T", "-fast", "-FilePath"] + SHOT_TAGS + ["-@", argfile],
                                  capture_output=True, text=True, timeout=900).stdout
        finally:
            os.unlink(argfile)

    out = {}
    with ThreadPoolExecutor(4) as pool:
        outputs = list(pool.map(run, [paths[i:i + 500] for i in range(0, len(paths), 500)]))
    for stdout in outputs:
        for line in stdout.splitlines():
            parts = line.split("\t")
            if len(parts) != len(names) + 1:
                continue
            out[parts[0]] = parse_shot(dict(zip(names, parts[1:])))
    return out


def cmd_shotinfo(args):
    """Read drive mode, sequence number, exposure compensation and AF point for each ok image not
    yet checked (or all with --force). Resumable; the ingest watcher runs it for each new shoot."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)
    q = "SELECT path FROM images WHERE status='ok'" + ("" if args.force else " AND shot_checked IS NULL")
    paths = [r["path"] for r in conn.execute(q + " ORDER BY path DESC")]
    if args.folder:
        folders = [Path(f).resolve() for f in args.folder]
        paths = [p for p in paths if any(_is_under(Path(p), f) for f in folders)]
    if not paths:
        print("Nothing to read.")
        return
    t0, drives, afs = time.time(), 0, 0
    for i in range(0, len(paths), 2000):
        chunk = paths[i:i + 2000]
        info = read_shot_info(chunk)
        rows = []
        for p in chunk:
            s = info.get(p, {})
            rows.append((s.get("drive"), s.get("seq"), s.get("ev"), s.get("af_u"), s.get("af_v"), p))
            drives += s.get("drive") is not None
            afs += s.get("af_u") is not None
        conn.executemany("UPDATE images SET drive=?, seq=?, ev=?, af_u=?, af_v=?, shot_checked=1 WHERE path=?", rows)
        conn.commit()
        print(f"[{min(i + 2000, len(paths))}/{len(paths)}] {drives} with a drive mode, {afs} with an AF point "
              f"({_fmt_eta(time.time() - t0)})", flush=True)
    print(f"Done: {drives} of {len(paths)} image(s) have a drive mode, {afs} an AF point.")


# ----------------------------------------------------------------------------
# Day summaries: two lines per shoot folder, from the annotations, by a local text model
# ----------------------------------------------------------------------------
DAYSUM_MODEL = "qwen3.5:9b"
DAYSUM_VERSION = "v1"          # bump when the prompt or the facts change, to regenerate every day
DAYSUM_MAX_LINES = 80          # photo lines per day; busier days are sampled evenly across the day
DAYSUM_PROMPT = """You write two-line summaries of a day of photos for a photographer's personal archive.
Below are facts about the day and short AI descriptions of its photos, one line per group of near-identical shots, in the order they were taken.

Return JSON with two fields:
- "day": what the day was, in under 14 words. Name a place only if it appears in "Places"; otherwise describe the setting (coast, forest, city streets). Never guess a country, region or city.
- "highlights": the notable subjects or moments, in under 20 words, roughly in the order they happened.

Plain and factual. Do not mention the date, weekday or number of photos. No emoji, no hype, no names of people.

{facts}"""
DAYSUM_SCHEMA = {"type": "object", "properties": {"day": {"type": "string"}, "highlights": {"type": "string"}},
                 "required": ["day", "highlights"]}
_WEEKDAY_LEAD = re.compile(r"^(?:on )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b[,\s]*(?:in |at |of |featuring )?",
                           re.IGNORECASE)


def day_facts(rows: "list[dict]") -> str:
    """What the model sees for one shoot folder: when, where (GPS towns), the commonest subjects,
    then one line per burst (time, caption, first tags) in shot order. rows: the folder's ok
    images, in capture order."""
    from collections import Counter
    seen, lines = set(), []
    for r in rows:
        key = r.get("burst_id") or r["path"]
        if key in seen:
            continue
        seen.add(key)
        t = datetime.fromtimestamp(r["capture_ts"]).strftime("%H:%M") if r.get("capture_ts") else "--:--"
        try:
            tags = ", ".join(json.loads(r.get("tags") or "[]")[:4])
        except (ValueError, TypeError):
            tags = ""
        lines.append(f"{t} {(r.get('caption') or '').strip()}" + (f" [{tags}]" if tags else ""))
    if len(lines) > DAYSUM_MAX_LINES:
        lines = [lines[round(i * (len(lines) - 1) / (DAYSUM_MAX_LINES - 1))] for i in range(DAYSUM_MAX_LINES)]
    ts = [r["capture_ts"] for r in rows if r.get("capture_ts")]
    places = Counter(r["place"] for r in rows if r.get("place"))
    subjects = Counter((r.get("subject") or "").lower() for r in rows if r.get("subject"))
    when = (f"Shooting {datetime.fromtimestamp(min(ts)).strftime('%H:%M')} to "
            f"{datetime.fromtimestamp(max(ts)).strftime('%H:%M')}; " if ts else "")
    return "\n".join([
        f"{when}{len(rows)} photos in {len(seen)} groups.",
        "Places (from GPS): " + ("; ".join(f"{p} ({n} photos)" for p, n in places.most_common(4))
                                 if places else "none recorded") + ".",
        "Most common subjects: " + ", ".join(f"{s} ({n})" for s, n in subjects.most_common(8)) + ".",
        "Photos in order:",
    ] + lines)


def infer_daysum(base_url: str, model: str, facts: str, timeout: float = 300,
                 parent_workflow: "str | None" = None) -> str:
    """One call to Ollama's native /api/chat (it takes num_ctx and think, which the OpenAI endpoint
    doesn't). Returns the two lines joined by a newline."""
    import urllib.request
    body = {"model": model, "think": False, "stream": False, "format": DAYSUM_SCHEMA,
            "options": {"num_ctx": 8192, "temperature": 0.3},
            "messages": [{"role": "user", "content": DAYSUM_PROMPT.format(facts=facts)}]}
    if gpu_queue.is_enabled():
        body["keep_alive"] = gpu_queue.ollama_keep_alive("5m")
    req = urllib.request.Request(base_url.rstrip("/") + "/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with gpu_queue.lease(
        "photo-ingest",
        "photo-summary9.v1",
        priority="background",
        parent=parent_workflow,
        timeout=gpu_queue.INGEST_ACQUIRE_TIMEOUT,
    ) as lease:
        lease.check_active()
        lease.progress("run", 0)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(json.loads(resp.read().decode())["message"]["content"])
        lease.finish("ok", "response_end", 1)
    day = _WEEKDAY_LEAD.sub("", out["day"].strip()).strip()
    day = day[:1].upper() + day[1:]
    return day.rstrip(".") + ".\n" + out["highlights"].strip().rstrip(".") + "."


def cmd_daysum(args):
    """Summarise each shoot folder in two lines from its annotations, newest first. Skips folders
    whose facts haven't changed since their summary (unless --force)."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run `photo_cull.py run <folder>` first.")
    conn = connect(args.db)
    by_folder: "dict[str, list]" = {}
    for r in conn.execute("SELECT path, capture_ts, caption, subject, tags, place, burst_id FROM images "
                          "WHERE status='ok' ORDER BY capture_ts, filename"):
        r = dict(r)
        by_folder.setdefault(str(Path(r["path"]).parent), []).append(r)
    if args.folder:
        wanted = {str(Path(f).resolve()) for f in args.folder}
        by_folder = {k: v for k, v in by_folder.items() if k in wanted}
    known = {r["folder"]: r["input_hash"] for r in conn.execute("SELECT folder, input_hash FROM day_summaries")}
    todo = []
    for folder, rows in sorted(by_folder.items(), key=lambda kv: kv[0], reverse=True):
        facts = day_facts(rows)
        h = hashlib.sha1(f"{DAYSUM_VERSION}|{args.model}|{facts}".encode()).hexdigest()
        if args.force or known.get(folder) != h:
            todo.append((folder, rows, facts, h))
    if not todo:
        print("Every folder's summary is up to date.")
        return
    print(f"Summarising {len(todo)} folder(s) with {args.model} via {args.ollama} ...", flush=True)
    t0, errs = time.time(), 0
    try:
        with gpu_queue.Workflow("photo-ingest", priority="background", total=len(todo)) as wf:
            for i, (folder, rows, facts, h) in enumerate(todo, 1):
                wf.wait_if_paused()
                try:
                    if wf.id is not None:
                        summary = infer_daysum(args.ollama, args.model, facts, parent_workflow=wf.id)
                    else:
                        summary = infer_daysum(args.ollama, args.model, facts)
                except gpu_queue.QueueCancelled:
                    raise
                except Exception as e:  # noqa: BLE001 -- one bad day never stops the rest
                    errs += 1
                    print(f"[{i}/{len(todo)}] {folder}: ERROR {_exc_text(e)[:100]}", flush=True)
                    wf.advance(i)
                    continue
                conn.execute("INSERT OR REPLACE INTO day_summaries(folder, summary, model, version, frames, input_hash, created_at) "
                             "VALUES (?,?,?,?,?,?,?)",
                             (folder, summary, args.model, DAYSUM_VERSION, len(rows), h,
                              datetime.now(timezone.utc).isoformat(timespec="seconds")))
                conn.commit()
                wf.advance(i)
                if i % 25 == 0 or i == len(todo):
                    print(f"[{i}/{len(todo)}] {Path(folder).name}: {summary.splitlines()[0]}  ({_fmt_eta(time.time() - t0)})", flush=True)
            if errs:
                wf.mark_failed()
    except (KeyboardInterrupt, gpu_queue.QueueCancelled):
        print("\nInterrupted — progress saved. Re-run to resume.")
    print(f"Done: {len(todo) - errs} summarised, {errs} error(s).")
    if errs:   # non-zero, so the ingest watcher logs "daysum FAILED"
        sys.exit(1)


def cmd_compare(args):
    """Compare a model in `analyses` against the images baseline — and, if you've culled in LR,
    against your own ratings (the objective 'which model matches my taste' read)."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}.")
    conn = connect(args.db)
    folders = [Path(f).resolve() for f in args.folder] if args.folder else None
    rows = [dict(r) for r in conn.execute(
        "SELECT i.path, i.model_used base_model, i.verdict qv, i.quality_stars qs, i.aesthetic qa, "
        "i.user_rating ur, a.verdict av, a.quality_stars as_, a.aesthetic aa "
        "FROM images i JOIN analyses a USING(path) "
        "WHERE i.status='ok' AND a.status='ok' AND a.model=? AND a.prompt_version=?",
        (args.model, VLM_PROMPT_VERSION))]
    if folders:
        rows = [r for r in rows if any(_is_under(Path(r["path"]), f) for f in folders)]
    n = len(rows)
    if not n:
        sys.exit(f"No overlapping analyses for '{args.model}'. Run `analyze --model {args.model}` first.")
    base = rows[0]["base_model"] or "baseline"
    print(f"Comparing {n} photo(s):  {base} (images)  vs  {args.model} (analyses)\n")

    agree = sum(1 for r in rows if r["qv"] == r["av"])
    print(f"Verdict agreement: {agree}/{n} ({100 * agree // n}%)")
    from collections import Counter
    for (qv, av), c in Counter((r["qv"], r["av"]) for r in rows if r["qv"] != r["av"]).most_common(6):
        print(f"    {base}={qv:6s} -> {args.model}={av:6s}: {c}")

    qa, aa = [r["qa"] or 0 for r in rows], [r["aa"] or 0 for r in rows]
    corr = _pearson(qa, aa)
    cstr = f"   (corr {corr:+.2f})" if corr is not None else ""
    print(f"\nAesthetic mean: {base} {sum(qa) / n:.1f}  vs  {args.model} {sum(aa) / n:.1f}{cstr}")

    rated = [r for r in rows if r["ur"] and r["ur"] >= 1]
    if rated:
        print(f"\nvs YOUR ratings (n={len(rated)} rated) — fewer false-rejects is better:")
        for label, vk, sk in ((base, "qv", "qs"), (args.model, "av", "as_")):
            fr = sum(1 for r in rated if r[vk] == "reject" and r["ur"] >= 4)
            ex = sum(1 for r in rated if (r[sk] or 0) == r["ur"])
            w1 = sum(1 for r in rated if abs((r[sk] or 0) - r["ur"]) <= 1)
            c = _pearson([r[sk] or 0 for r in rated], [r["ur"] for r in rated])
            print(f"    {label:18s} false-rejects={fr:<3d} stars_exact={ex}/{len(rated)} "
                  f"within1={w1}/{len(rated)} corr={'%+.2f' % c if c is not None else 'n/a'}")
    else:
        print("\n(no LR ratings yet — cull this shoot + run `feedback` to score each model vs your taste)")


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="Process one or more folders (resumable).")
    r.add_argument("folder", type=Path, nargs="+", help="One or more folders to scan recursively.")
    r.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    r.add_argument("--fast", action="store_true",
                   help=f"Run {MODEL_FALLBACK} at {MAX_EDGE_OOM}px instead of {MAX_EDGE}px for faster captioning.")
    r.add_argument("--limit", type=int, help="Process at most N images this run.")
    r.add_argument("--ext", nargs="+", metavar="EXT",
                   help="Only queue these file extensions (e.g. --ext arw). Default: all supported types.")
    r.add_argument("--redrive", action="store_true", help="Also retry rows that previously errored.")
    r.add_argument("--retry-failed", action="store_true",
                   help=f"Also retry failed photos under the folders named here that another try can "
                        f"still help: not empty files, fewer than {MAX_ATTEMPTS} tries so far.")
    r.add_argument("--force", action="store_true", help="Reprocess even images already marked ok.")
    r.add_argument("--reprocess", nargs="+", metavar="VERDICT", choices=["keep", "review", "reject"],
                   help="Reset already-done rows with these base verdicts back to pending and re-run them "
                        "(e.g. --reprocess reject after a prompt/threshold change).")
    r.add_argument("--reprocess-stale", action="store_true",
                   help="Re-run photos under the named folders whose stored prompt_version differs from "
                        "the current prompt; old results stay in place until a new result succeeds. "
                        "Harness version is deliberately not part of stale (it changes every commit).")
    r.add_argument("--no-recursive", action="store_true", help="Do not descend into subfolders.")
    r.add_argument("--pidfile", type=Path, default=None,
                   help="Write this process's PID here at start (default: <db>.pid) so you can stop it later.")
    r.set_defaults(func=cmd_run)

    fs = sub.add_parser("folder-state", help="Per folder: files on disk, rows in the DB, and how many "
                        "are pending, retryable or unreadable (tab separated; the watcher reads it).")
    fs.add_argument("folder", type=Path, nargs="*",
                    help="Folders to report on. With --retryable-only: roots to look under (optional).")
    fs.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    fs.add_argument("--retryable-only", action="store_true",
                    help="Print only the folders that have retryable rows, one per line (a shoot folder "
                         "under each root given, else the folder holding the file). Reads the DB only.")
    fs.add_argument("--print-extensions", action="store_true",
                    help="Print the file extensions a run registers (ALL_EXTENSIONS, lower case, one per "
                         "line) and exit. The watcher's folder signature counts exactly these files.")
    fs.set_defaults(func=cmd_folder_state)

    s = sub.add_parser("status", help="Show counts and error breakdown.")
    s.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    s.add_argument("--errors", action="store_true", help="List every error row.")
    s.set_defaults(func=cmd_status)

    e = sub.add_parser("export", help="Cluster bursts, write CSV (+ optional XMP sidecars).")
    e.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    e.add_argument("--csv", type=Path)
    e.add_argument("--xmp", action="store_true", help="Also write .xmp sidecars next to each photo.")
    e.add_argument("--xmp-dir", type=Path, default=None,
                   help="Write .xmp sidecars into this local directory (mirroring the source tree) instead "
                        "of next to each RAW — e.g. when the RAWs live on a read-only network share.")
    e.add_argument("--no-merge", dest="merge", action="store_false",
                   help="Write fresh sidecars and skip any that already exist (unless --force-xmp). "
                        "Default MERGES: preserves your rating/label/description, adds only the AI "
                        "fields, and never duplicates keywords. Merge needs exiftool.")
    e.add_argument("--force-xmp", action="store_true",
                   help="With --no-merge, overwrite existing sidecars. (Ignored in the default merge "
                        "mode, which never clobbers your fields.)")
    e.add_argument("--folder", type=Path, nargs="+", metavar="DIR",
                   help="Limit sidecars and Lightroom TSVs to photos under these folders. "
                        "Burst clustering + CSV still use the whole library.")
    e.add_argument("--plugin-data", type=Path, default=None, metavar="TSV",
                   help="Also write a TSV (filename, color label, keywords) for the Lightroom "
                        "AI-Cull plugin, which merges those into your catalog WITHOUT touching your "
                        "ratings/flags. Respects --folder.")
    e.add_argument("--plugin-data-append", action="store_true",
                   help="If --plugin-data's file already exists, merge new rows into it (keyed by "
                        "shoot folder + filename) instead of overwriting -- lets several runs pile "
                        "up into one TSV for a single Lightroom sync. Photos queued before and "
                        "unchanged since are left out.")
    e.add_argument("--plugin-data-resend", action="store_true",
                   help="With --plugin-data-append, also queue photos that were queued before.")
    e.add_argument("--caption-repair", type=Path, metavar="TSV",
                   help="Write captions for the 29 Nov Lightroom repair. Respects --folder and "
                        "reads the database without updating it when used on its own.")
    e.add_argument("--ai-rating", action="store_true",
                   help="Also write the AI's star suggestion to xmp:Rating (fills blanks only; merge "
                        "still preserves any rating you set). OFF by default so your star distribution "
                        "stays yours — the AI star always lands as a Stars|N keyword + Instructions note.")
    e.add_argument("--burst-gap", type=float, default=BURST_GAP_S, help="Seconds between frames to group as a burst.")
    e.set_defaults(func=cmd_export)

    rd = sub.add_parser("rederive",
                        help="Recompute verdict/stars/reason for ok rows from stored columns (no "
                             "model calls). Use after a derive()/threshold change.")
    rd.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    rd.set_defaults(func=cmd_rederive)

    fb = sub.add_parser("feedback",
                        help="Read your final LR ratings back from XMP and report AI-vs-you agreement.")
    fb.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    fb.add_argument("--folder", type=Path, nargs="+", metavar="DIR",
                    help="Only read/report photos under these folders.")
    fb.set_defaults(func=cmd_feedback)

    an = sub.add_parser("analyze", help="Run a model via an OpenAI-compatible endpoint into the "
                        "`analyses` table (for A/B model comparison).")
    an.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    an.add_argument("--model", required=True, help="Model id the server expects, e.g. glm-4.6v-flash.")
    an.add_argument("--base-url", default="http://localhost:11434/v1",
                    help="OpenAI-compatible base URL (default: local Ollama). vLLM/LM Studio: their /v1.")
    an.add_argument("--api-key", default=None, help="Bearer key if the endpoint needs one (else env VLM_API_KEY).")
    an.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    an.add_argument("--limit", type=int, help="Analyze at most N images (handy for a quick trial).")
    an.add_argument("--force", action="store_true",
                    help="Reprocess paths already analyzed by this model+prompt_version too "
                         "(default: skip them, so a killed run resumes for free).")
    an.add_argument("--no-think", action="store_true",
                    help="Skip chain-of-thought on thinking-capable models (Ollama 'think:false' "
                         "extension) — much faster, e.g. qwen3.6:35b-a3b.")
    an.set_defaults(func=cmd_analyze)

    em = sub.add_parser("embed", help="Embed each ok image's caption/tags/etc into `embeddings`, "
                        "for semantic search (review/server.py's /api/semantic_search).")
    em.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    em.add_argument("--base-url", default="http://localhost:11434/v1",
                    help="OpenAI-compatible base URL for the embedding model (default: local Ollama).")
    em.add_argument("--api-key", default=None, help="Bearer key if the endpoint needs one (else env VLM_API_KEY).")
    em.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    em.add_argument("--limit", type=int, help="Embed at most N images (handy for a quick trial).")
    em.add_argument("--force", action="store_true",
                    help="Re-embed paths already at the current EMBED_VERSION too (default: skip them).")
    em.set_defaults(func=cmd_embed)

    ei = sub.add_parser("embed-images", help="CLIP-embed each ok image's picture into `embeddings`, for "
                        "Culling Bay's More like this and searches matched against the pictures.")
    ei.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    ei.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    ei.add_argument("--limit", type=int, help="Embed at most N images.")
    ei.add_argument("--workers", type=int, default=4, help="Photos read from disk at once (default 4).")
    ei.add_argument("--threads", type=int, default=4, help="CPU threads for the model (default 4).")
    ei.set_defaults(func=cmd_embed_images)

    fa = sub.add_parser("faces", help="Find every face in each ok image and store its ArcFace vector into "
                        "`faces`, for grouping faces into people.")
    fa.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    fa.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    fa.add_argument("--limit", type=int, help="Check at most N images.")
    fa.add_argument("--workers", type=int, default=4, help="Photos read from disk at once (default 4).")
    fa.add_argument("--threads", type=int, default=4, help="CPU threads for the models (default 4).")
    fa.add_argument("--force", action="store_true",
                    help="Check photos already done too: their old face rows are deleted and fresh ones "
                         "inserted, which CHANGES THEIR FACE IDS (people and labels in annotations.db point "
                         "at them). Default: skip them, so a killed run resumes for free.")
    fa.set_defaults(func=cmd_faces)

    pe = sub.add_parser("pets", help="Find every dog and cat in each ok image and store its vector into "
                        "`faces` (face_version PET_VERSION), for People. Needs venv-pets/bin/python.")
    pe.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    pe.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    pe.add_argument("--limit", type=int, help="Check at most N images.")
    pe.add_argument("--workers", type=int, default=4, help="Photos read from disk at once (default 4).")
    pe.add_argument("--device", choices=("auto", "cuda", "cpu"), default="auto",
                    help="Where the models run: auto = the GPU if it has 2.5 GiB free, else the CPU (default).")
    pe.add_argument("--force", action="store_true",
                    help="Check photos already done too: their old pet rows are deleted and fresh ones "
                         "inserted, which CHANGES THEIR FACE IDS (labels in annotations.db point at them). "
                         "Default: skip them, so a killed run resumes for free.")
    pe.add_argument("--_chunk-paths", dest="_chunk_paths", help=argparse.SUPPRESS)
    pe.set_defaults(func=cmd_pets)

    fg = sub.add_parser("faces-group", help="Group every face (from `faces`) by who it looks like into "
                        "`face_groups`, for Culling Bay's People. Skipped when no face was added.")
    fg.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    fg.add_argument("--force", action="store_true",
                    help="Group again even if the faces are the same as at the last run.")
    fg.set_defaults(func=cmd_faces_group)

    si = sub.add_parser("shotinfo", help="Read drive mode, sequence and AF point from the camera's tags, "
                        "for Culling Bay's exact bursts and brackets and its focus check.")
    si.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    si.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    si.add_argument("--force", action="store_true", help="Read images already checked too.")
    si.set_defaults(func=cmd_shotinfo)

    gt = sub.add_parser("geotag", help="Read GPS from EXIF and name the nearest town (offline, "
                        "GeoNames) into gps_lat/gps_lon/place, for Culling Bay's places.")
    gt.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    gt.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    gt.add_argument("--geo-dir", type=Path, default=Path(GEO_DIR_DEFAULT),
                    help=f"GeoNames files (default: {GEO_DIR_DEFAULT}; from {GEO_URL}).")
    gt.add_argument("--force", action="store_true", help="Re-read images already checked.")
    gt.set_defaults(func=cmd_geotag)

    rc = sub.add_parser("raw-check", help="Check the sensor data of indexed RAW originals.")
    rc.add_argument("folders", type=Path, nargs="*", metavar="FOLDER", help="Limit to these folders.")
    rc.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    rc.add_argument("--force", action="store_true", help="Check originals that already have a result.")
    rc.add_argument("--limit", type=int, metavar="N", help="Check at most N originals.")
    rc.set_defaults(func=cmd_raw_check)

    ds = sub.add_parser("daysum", help="Two-line summary of each shoot folder from its annotations, "
                        "by a local text model, for Culling Bay's day list.")
    ds.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    ds.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    ds.add_argument("--model", default=DAYSUM_MODEL, help=f"Ollama text model (default {DAYSUM_MODEL}).")
    ds.add_argument("--ollama", default="http://localhost:11434", help="Ollama base URL (native API).")
    ds.add_argument("--force", action="store_true", help="Summarise again even if nothing changed.")
    ds.set_defaults(func=cmd_daysum)

    cp = sub.add_parser("compare", help="Compare a model in `analyses` vs the images baseline (and "
                        "vs your LR ratings).")
    cp.add_argument("--db", type=Path, default=Path(DB_DEFAULT))
    cp.add_argument("--model", required=True, help="The analyses model to compare against the baseline.")
    cp.add_argument("--folder", type=Path, nargs="+", metavar="DIR", help="Limit to these folders.")
    cp.set_defaults(func=cmd_compare)
    return p


def main():
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
