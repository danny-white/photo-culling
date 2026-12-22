"""A shared camera-linear transform for the two sides of HDR inspection.

The DNG writer and the base decoder both use 1.0 for base white. Never let
LibRaw normalize a floating DNG to its own brightest pixel for comparison.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import uuid

import numpy as np
from PIL import Image

ASSETS = Path(os.environ.get("CULL_HDR_ASSETS", Path(__file__).resolve().parents[1] / "trial_out/hdr-assets"))
SHIFTS = {-2.0: "high", 0.0: "normal", 2.5: "low"}
# Six full-resolution pictures per merge. Quality 97 without chroma subsampling took about 175 MB
# a merge; this takes about a quarter of that.
FULL_SIZE = dict(quality=90, subsampling=2)


def asset_dir(key):
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
        raise ValueError("Invalid HDR revision")
    return ASSETS / key


def inspection_key(stats_json):
    """The revision a merge's stats name, or None."""
    try:
        return json.loads(stats_json)["inspection"]["key"]
    except (TypeError, ValueError, KeyError):
        return None


def drop_assets(key):
    """Delete one revision's pictures. Only ever a key the caller read from a merge."""
    if key:
        shutil.rmtree(asset_dir(key), ignore_errors=True)


def transform(base, neutral, matrix):
    # XYZ D65 to sRGB, then normalize for a white-balanced neutral.
    xyz_to_rgb = np.array([[3.24045, -1.53714, -0.49853],
                           [-0.96927, 1.87601, 0.04156],
                           [0.05564, -0.20403, 1.05722]])
    if matrix is None or not np.isfinite(matrix).all() or np.linalg.cond(matrix) > 100:
        color = np.eye(3)
    else:
        rgb_to_camera = matrix @ np.linalg.inv(xyz_to_rgb)
        color = np.linalg.solve(rgb_to_camera, np.diag(rgb_to_camera.sum(axis=1)))
    color /= np.maximum(np.asarray(neutral), 0.05)
    # A single midtone exposure for the entire bracket. Limit lift in night shots.
    sample = base[::16, ::16] @ color.T
    grey = np.percentile(sample @ [0.2126, 0.7152, 0.0722], 55)
    return (color * np.clip(0.18 / max(grey, 0.001), 0.5, 5)).astype(np.float32)


def _tone_curve():
    x = np.arange(262144, dtype=np.float32) / 16384
    x /= 1 + x
    srgb = np.where(x < .0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - .055)
    return np.rint(255 * srgb).astype(np.uint8)


_TONE = _tone_curve()


def _neutralize_clipped(strip, neutral):
    """Prevent sensor-clipped camera-linear highlights from turning pink after white balance."""
    wb = strip / neutral
    clip = np.float32(1.0 / neutral.max())
    wc = np.minimum(wb, clip)
    return (wc + (wb - wc).mean(axis=-1, keepdims=True)) * neutral


def render(linear, color, ev, *, clip_neutral=None):
    """Shared shoulder and sRGB transfer. Limit working memory to a strip."""
    out = np.empty(linear.shape, np.uint8)
    m = (color * (16384 * 2.0 ** ev)).T
    neutral = np.maximum(np.asarray(clip_neutral, dtype=np.float32), 0.05) if clip_neutral is not None else None
    for start in range(0, len(linear), 256):
        sl = slice(start, start + 256)
        chunk = _neutralize_clipped(linear[sl], neutral) if neutral is not None else linear[sl]
        rgb = chunk @ m
        out[sl] = _TONE[rgb.clip(0, len(_TONE)-1).astype(np.int32)]
    return Image.fromarray(out)


def save_pair(base, hdr, neutral, matrix):
    """Materialize inspection JPEGs from the actual blend before float16 packing.

    No NAS reads or re-demosaic when tapping an EV chip. The revision is
    published to the DB only after all assets and the DNG succeed.
    """
    color = transform(base, neutral, matrix)
    key = uuid.uuid4().hex
    directory = asset_dir(key)
    directory.mkdir(parents=True)
    try:
        for role, linear, clip_n in (("base", base, neutral), ("hdr", hdr, None)):
            for ev, suffix in SHIFTS.items():
                image = render(linear, color, ev, clip_neutral=clip_n)
                image.save(directory / f"{role}-{suffix}.jpg", **FULL_SIZE)
                if not ev:
                    image.thumbnail((1616, 1616), Image.Resampling.LANCZOS)
                    image.save(directory / f"{role}-view.jpg", quality=93)
    except BaseException:
        drop_assets(key)
        raise
    return key


def lookup(db, rowid, key):
    """Bind an immutable inspection revision to the indexed DNG or its exact base."""
    directory = asset_dir(key)
    row = db.execute("""
        SELECT i.filename, i.path, m.staged_path, m.final_path, m.stats_json,
               m.folder || '/' || m.output_file
        FROM images i JOIN merges m ON m.kind='hdr' AND m.status='ok'
        AND (i.path=m.staged_path OR i.path=m.final_path OR i.path=m.folder || '/' || m.output_file OR
             EXISTS (SELECT 1 FROM json_each(m.source_ids) WHERE value=i.rowid))
        WHERE i.rowid=? AND json_extract(m.stats_json, '$.inspection.key')=?
    """, (rowid, key)).fetchone()
    if row:
        if row[1] in (row[2], row[3], row[5]):
            return directory, "hdr"
        if row[0] == json.loads(row[4])["ref_frame"]:
            return directory, "base"
    raise ValueError("Unrelated HDR revision")
