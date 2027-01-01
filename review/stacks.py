"""How a day becomes stacks for Culling Bay Mobile.

Pure functions over rows from trial.db (no Flask, no DB handle), so they are unit-tested in
review/tests/test_stacks.py. The rules follow the design doc ("How a day becomes stacks"):

  1. pairs    a JPEG with the same stem as a RAW in the folder rides along with the RAW
  2. bursts   where the camera numbers its frames (Sony's SequenceNumber, read by photo_cull.py
              shotinfo), exactly one shutter press; otherwise consecutive frames from one camera
              within BURST_GAP_S, grouped after pairing
  3. kinds    'single', 'burst', 'bracket' (an exposure bracket: from the camera's drive mode where
              it says so, else dark, normal and bright frames in one burst) or 'pano' (frames that
              slide one way; confirmed from pixels)
  4. lead     the sharpest frame; in a bracket, the base exposure (the camera's first frame where
              it tags the bracket), else the sharpest normally exposed frame
  5. badges   measured only: Softer (than the sharpest frame of its burst), Blown, Dark -- never the AI's verdicts

Brackets and panoramas both suggest "Keep all": an HDR or panorama merge needs every frame.
"""
from __future__ import annotations

import math
import os
import re
from collections import Counter

import numpy as np

BURST_GAP_S = 2.0            # photo_cull.BURST_GAP_S
PRESS_GAP_S = 60.0           # frames of one press further apart than this are a counter oddity, not one press
BRACKET_PRESS_GAP_S = 10.0   # exposure-bracket presses finish within seconds; larger gaps are culled/unrelated frames
COPY_SUFFIX = re.compile(r"-\d$")      # Lightroom and Finder name a second copy "DSC_0112-2"
RAW_EXTENSIONS = {".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf", ".rw2", ".pef", ".srw"}
_DERIVED_RE = re.compile(r"-(?:hdr|pano|edit)(?:-\d+)?$", re.IGNORECASE)

BRACKET_MIN_FRAMES = 3
BRACKET_LUM_SPREAD = 60.0    # mean luminance (0-255) between darkest and brightest frame
SOFT_RELATIVE = 0.35         # soft = under 35% of the sharpest normally exposed frame in its burst
BLOWN_PCT = 15.0             # photo_cull.BLOWN_PCT_SEVERE: share of pure-white pixels
DARK_LUM = 35.0              # photo_cull.MEAN_LUM_LOW: overall very dark
KEEP_SHARE = 3               # the soft goal: a third of the day's stacks, rounded up. Danny's 14
                             # finished days kept a median of ~30% of their stacks (25 Nov 2026)
KEEP_PER_HOUR = 10          # but no more than this many per hour of shooting. His median was 12.6
                             # an hour, so 10 pushes on about half his days (15 rarely did; round two D15)
SHOOTING_GAP_CAP_S = 600     # a pause longer than 10 minutes counts as 10: lunch is not shooting
KEEP_FLOOR = 5               # the hours cap is never below five: even a five-minute shoot may keep five
PANO_MIN_FRAMES = 3
PANO_PHASH_BITS = 20         # adjacent frames differ by at least this many of 64 phash bits
PANO_MIN_SHIFT = 0.08        # and slide at least this fraction of the frame, all the same way
PANO_TIGHT_SHIFT = 0.05      # tighter overlap step still accepted when phase-correlation peak is very strong
PANO_TIGHT_PEAK = 0.15       # peak required to accept a tight overlap step (0.05..0.08)
# A panorama shot press by press (or with brief multi-frame shutter holds in continuous drive).
# Calibrated on the whole library (25 Nov 2026; tightened 20 Dec 2026 to bridge brief bursts
# and tight overlap steps without splitting a single sweep into multiple panos).
PANO_PRESS_GAP_S = 3.0       # the presses of a hand-held sweep come at most this far apart
PANO_STEP_MIN_PEAK = 0.035   # neighbours overlap: their phase-correlation peak reaches this (~0.02 unrelated)
PANO_STEP_MAX_CV = 0.45      # and the camera turns about as far each time (spread of the steps over their mean)
# A sweep inside one burst (one long press, or a camera without frame numbers shot about once a second).
# A burst that follows a runner or a plane slides too, but only for part of the burst, so nearly the
# whole burst has to sweep. Chosen on half the library's bursts and checked on the other half (Dec 2026).
PANO_BURST_PHASH_BITS = 16   # its neighbours differ by this many phash bits (median); ordinary bursts by a few
PANO_BURST_MIN_FRAMES = 4
PANO_BURST_MIN_SLIDE = 0.4   # in all, of the frame: the stitcher refuses less than 1.4 frames' worth (pano_hugin.MIN_VIEW)
PANO_BURST_MIN_SHARE = 0.8   # of the burst's frames belong to a sweep
PANO_REPEAT_SHIFT = 0.03     # a frame taken twice mid-sweep: hardly any movement...
PANO_REPEAT_PEAK = 0.15      # ...and a strong match
PANO_ROW_SHIFT = 0.10        # the camera moves at least this far up or down before sweeping back for a second row


def _stem(filename: str) -> str:
    return os.path.splitext(filename)[0].lower()


def _is_raw(filename: str) -> bool:
    return os.path.splitext(filename)[1].lower() in RAW_EXTENSIONS


def is_derived(filename: str) -> bool:
    """True for Lightroom/pipeline-merged outputs (-HDR, -Pano, -Edit) that must stand alone
    and never join raw bursts, brackets, or panorama sweeps."""
    return bool(_DERIVED_RE.search(_stem(filename)))


def raw_copy_groups(rows: list[dict]) -> list[list[dict]]:
    """The RAWs that are on disk more than once in the same folder: `DSC_0112-2.NEF` beside `DSC_0112.NEF`, with
    the same moment, size and picture. Rows without a `size` never match, nor do burst neighbours (their names
    differ) and merged files."""
    same: dict[tuple, list[dict]] = {}
    for r in rows:
        if not _is_raw(r["filename"]) or is_derived(r["filename"]):
            continue
        measured = r.get("capture_ts"), r.get("size"), r.get("phash")
        if all(measured):
            folder, ext = os.path.dirname(r["path"]), os.path.splitext(r["filename"])[1].lower()
            key = folder, COPY_SUFFIX.sub("", _stem(r["filename"])), ext, *measured, r.get("sharpness")
            same.setdefault(key, []).append(r)
    return [g for g in same.values() if len(g) > 1]


def raw_copies(rows: list[dict]) -> dict[int, int]:
    """{rowid of a RAW copy to leave out: rowid of the one shown instead}. The one Lightroom has is shown (rows
    marked `in_lr`), because that is where a decision lands; a copy Lightroom has too is never left out. With
    none in Lightroom it is the shortest name, the one lightroom_sync.files_to_add would add."""
    out = {}
    for group in raw_copy_groups(rows):
        held = [r for r in group if r.get("in_lr")]
        shown = min(held or group, key=lambda r: (len(r["filename"]), r["filename"]))
        out.update((r["rowid"], shown["rowid"]) for r in group if r is not shown and not r.get("in_lr"))
    return out


def pair_frames(rows: list[dict]) -> list[dict]:
    """Collapse RAW+JPEG pairs. Returns frames in shot order; each frame is its primary row
    (the RAW when there is one) plus 'partners': the rows that ride along with it. An identical copy of a
    RAW is no frame of its own (raw_copies); its JPEG rides along with the copy that is shown."""
    by_stem: dict[str, list[dict]] = {}
    for r in rows:
        by_stem.setdefault(_stem(r["filename"]), []).append(r)
    frames = []
    for group in by_stem.values():
        raws = [r for r in group if _is_raw(r["filename"])]
        if len(raws) == 1:
            others = [r for r in group if r is not raws[0]]
            frames.append(dict(raws[0], partners=others))
        else:  # no RAW, or several RAWs sharing a stem: no pairing, each stands alone
            frames.extend(dict(r, partners=[]) for r in group)
    copies = raw_copies(rows)
    if copies:
        by_id = {f["rowid"]: f for f in frames}
        for copy, shown in copies.items():
            by_id[shown]["partners"].extend(by_id[copy]["partners"])
        frames = [f for f in frames if f["rowid"] not in copies]
    frames.sort(key=lambda f: (f["capture_ts"] is None, f["capture_ts"] or 0, f["filename"]))
    return frames


def same_press(prev: dict, f: dict) -> bool | None:
    """Whether f continues prev's stack by the camera's own tags, or None when they can't say.
    Sony numbers the frames of each press from 1: a frame numbered 1 is a new press, however close
    in time (on 1 Oct the gap rule put a separate press into the next burst), and a press stays
    whole through a buffer stall longer than the gap. Only the 1 is reliable: a 5-frame bracket on
    1 Oct read 1, 2, 3, 3, 5. Single shots read 0. A bracket never runs into other frames."""
    if prev.get("drive") is None or f.get("drive") is None or prev.get("camera") != f.get("camera"):
        return None
    if prev.get("seq") is not None and f.get("seq") is not None:
        dt = (f["capture_ts"] - prev["capture_ts"]) if f["capture_ts"] is not None and prev["capture_ts"] is not None else None
        max_gap = BRACKET_PRESS_GAP_S if f["drive"] == "bracket" else PRESS_GAP_S
        return f["seq"] > 1 and f["drive"] == prev["drive"] and dt is not None and 0 <= dt <= max_gap
    if (f["drive"] == "bracket") != (prev["drive"] == "bracket"):
        return False
    return None


def _split_merged_brackets(group: list[dict]) -> list[list[dict]]:
    """Split consecutive untagged-seq exposure brackets (e.g. Canon AEB where seq is None and
    multiple 3-shot brackets were fired within BURST_GAP_S) back into individual 3-frame brackets."""
    if (len(group) < 6 or len(group) % 3 != 0
            or not all(f.get("drive") == "bracket" and f.get("seq") is None for f in group)):
        return [group]
    chunks = [group[i:i + 3] for i in range(0, len(group), 3)]
    # Check that each 3-frame chunk has a consistent AEB luminance signature (mid/dark/bright or monotonic)
    patterns = set()
    intra_dts = []
    for ch in chunks:
        lums = [f.get("mean_lum") for f in ch]
        if any(l is None for l in lums):
            return [group]
        a, b, c = lums
        if b < a < c:
            patterns.add("0-+")
        elif c < a < b:
            patterns.add("0+-")
        elif a < b < c:
            patterns.add("-0+")
        elif c < b < a:
            patterns.add("+0-")
        else:
            return [group]
        for x, y in zip(ch, ch[1:]):
            if x.get("capture_ts") is not None and y.get("capture_ts") is not None:
                intra_dts.append(y["capture_ts"] - x["capture_ts"])
    if len(patterns) != 1:
        return [group]
    # Inter-bracket gaps should exceed intra-bracket cadence (avoids splitting duplicate -2 exports)
    max_intra = max(intra_dts) if intra_dts else 0.0
    for ch1, ch2 in zip(chunks, chunks[1:]):
        if ch1[-1].get("capture_ts") is None or ch2[0].get("capture_ts") is None:
            return [group]
        inter = ch2[0]["capture_ts"] - ch1[-1]["capture_ts"]
        if inter < max(0.3, max_intra * 1.4):
            return [group]
    return chunks


def group_bursts(frames: list[dict], gap: float = BURST_GAP_S) -> list[list[dict]]:
    """One shutter press where the camera's tags say (same_press); otherwise consecutive frames
    from one camera within `gap` seconds. Frames without a capture time or camera (unreadable
    EXIF) stay single, as in photo_cull.cluster_bursts. Derived files (-HDR, -Pano, -Edit)
    always stand alone and never interrupt an in-progress burst or bracket if their timestamp
    sorts between source frames."""
    groups: list[list[dict]] = []
    prev = None
    last_raw_group_idx: int | None = None
    for f in frames:
        if is_derived(f["filename"]):
            groups.append([f])
            continue
        same = None if prev is None else same_press(prev, f)
        if same is None:
            same = (prev is not None and f["capture_ts"] is not None and prev["capture_ts"] is not None
                    and f.get("camera") and prev.get("camera") == f.get("camera")
                    and f["capture_ts"] - prev["capture_ts"] <= gap)
        if same and last_raw_group_idx is not None:
            groups[last_raw_group_idx].append(f)
        else:
            last_raw_group_idx = len(groups)
            groups.append([f])
        prev = f
    out: list[list[dict]] = []
    for g in groups:
        out.extend(_split_merged_brackets(g))
    return out


def is_bracket(group: list[dict]) -> bool:
    if len(group) >= 2 and all(f.get("drive") == "bracket" for f in group):
        return True                        # the camera says so
    if len(group) < BRACKET_MIN_FRAMES:
        return False
    lums = [f["mean_lum"] for f in group if f.get("mean_lum") is not None]
    flags = {f.get("exposure_flag") for f in group}
    return (len(lums) == len(group) and max(lums) - min(lums) >= BRACKET_LUM_SPREAD
            and "under" in flags and "over" in flags)


def _sharp(f: dict) -> float:
    return f["sharpness"] if f.get("sharpness") is not None else -1.0


def lead_of(group: list[dict], bracket: bool) -> dict:
    """The sharpest frame; ties go to the earlier one. In a bracket, the sharpest normally
    exposed frame, or failing that the one nearest the bracket's middle brightness."""
    if bracket and all(f.get("drive") == "bracket" for f in group):
        return group[0]   # the camera shoots the base exposure first (Sony; Canon's default AEB order)
    if bracket:
        normal = [f for f in group if f.get("exposure_flag") == "ok"]
        if normal:
            group = normal
        else:
            mid = sorted(f["mean_lum"] for f in group)[len(group) // 2]
            return min(group, key=lambda f: abs(f["mean_lum"] - mid))
    best = group[0]
    for f in group[1:]:
        if _sharp(f) > _sharp(best):
            best = f
    return best


def badges_of(f: dict, group: list[dict], bracket: bool) -> list[str]:
    """Measured hints, at the pipeline's severe thresholds (its broader over/under flag trips on
    bright skies and silhouettes). Soft only on normally exposed frames: a dark frame measures
    soft because it is dark. Nothing inside a bracket, where dark and bright frames are the point."""
    if bracket:
        return []
    if (f.get("blown_pct") or 0) > BLOWN_PCT:
        return ["Blown"]
    if f.get("mean_lum") is not None and f["mean_lum"] < DARK_LUM:
        return ["Dark"]
    if f.get("exposure_flag") != "ok":
        return []
    # Soft only by comparison within a burst. An absolute floor was tried and dropped: frames
    # under photo_cull's SHARP_FLOOR are mostly smooth, not soft -- clear sky, bokeh behind a
    # sharp portrait, night sky (checked on a contact sheet of the library, 2026-10-10).
    s = f.get("sharpness")
    if s is None or len(group) < 2:
        return []
    top = max((_sharp(g) for g in group if g.get("exposure_flag") == "ok"), default=-1.0)
    if top > 0 and s < SOFT_RELATIVE * top:
        return ["Softer"]
    return []


def phash_bits(a: str | None, b: str | None) -> int | None:
    if not a or not b:
        return None
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return None


def pano_candidate(group: list[dict]) -> bool:
    """Cheap first test from stored phashes: every adjacent pair differs a lot. Ordinary bursts
    differ by a few bits; frames of a sweep look like different pictures."""
    if len(group) < PANO_MIN_FRAMES or is_bracket(group):
        return False
    dists = [phash_bits(a.get("phash"), b.get("phash")) for a, b in zip(group, group[1:])]
    return all(d is not None and d >= PANO_PHASH_BITS for d in dists)


def phase_shift(a: np.ndarray, b: np.ndarray) -> tuple[float, float]:
    """(dy, dx) by which b's content moved relative to a, from phase correlation. Both are 2-D
    float arrays of the same shape (greyscale)."""
    h, w = a.shape
    win = np.outer(np.hanning(h), np.hanning(w))
    fa, fb = np.fft.fft2(a * win), np.fft.fft2(b * win)
    r = fa * np.conj(fb)
    r /= np.abs(r) + 1e-9
    corr = np.abs(np.fft.ifft2(r))
    py, px = np.unravel_index(int(np.argmax(corr)), corr.shape)
    dy = py if py <= h // 2 else py - h
    dx = px if px <= w // 2 else px - w
    return float(-dy), float(-dx)


def pano_confirmed(greys: list[np.ndarray]) -> bool:
    """Every adjacent shift goes the same way along one axis, by at least PANO_MIN_SHIFT of the
    frame (or PANO_TIGHT_SHIFT with a strong peak), dominates the other axis, and has a real
    phase-correlation overlap peak (>= PANO_STEP_MIN_PEAK)."""
    if len(greys) < PANO_MIN_FRAMES:
        return False
    steps = [phase_step(a, b) for a, b in zip(greys, greys[1:])]
    dirs = [_sweep_direction(st) for st in steps]
    return all(d is not None for d in dirs) and len({d[:2] for d in dirs}) == 1


def _ncc_at(aa: np.ndarray, bb: np.ndarray, dy: int, dx: int) -> float:
    ah, aw = aa.shape
    ay0, ay1 = max(0, -dy), min(ah, ah - dy)
    ax0, ax1 = max(0, -dx), min(aw, aw - dx)
    by0, by1 = max(0, dy), min(ah, ah + dy)
    bx0, bx1 = max(0, dx), min(aw, aw + dx)
    if ay1 - ay0 < 8 or ax1 - ax0 < 8:
        return 0.0
    pa = aa[ay0:ay1, ax0:ax1]
    pb = bb[by0:by1, bx0:bx1]
    pa = pa - pa.mean()
    pb = pb - pb.mean()
    den = float(np.sqrt((pa * pa).sum() * (pb * pb).sum()))
    return float((pa * pb).sum()) / den if den > 1e-6 else 0.0


def _ncc_sweep_fallback(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float] | None:
    """Coarse normalized cross-correlation fallback for low-contrast / moving-water panoramas
    where FFT phase whitening locks onto a near-zero horizontal horizon stripe instead of the
    real pan shift. Only returns a step when a large shift beats zero-shift NCC cleanly."""
    h, w = a.shape
    step = max(1, min(h, w) // 56)
    aa = a[::step, ::step].astype(np.float32)
    bb = b[::step, ::step].astype(np.float32)
    ah, aw = aa.shape
    if ah < 24 or aw < 24:
        return None
    r0 = _ncc_at(aa, bb, 0, 0)
    best_r, best_dy, best_dx = r0, 0, 0
    # Search horizontal pans (small vertical drift) and vertical pans (small horizontal drift)
    for dy in range(-ah // 6, ah // 6 + 1, 2):
        for dx in range(-aw // 2, aw // 2 + 1, 2):
            c = _ncc_at(aa, bb, dy, dx)
            if c > best_r:
                best_r, best_dy, best_dx = c, dy, dx
    for dx in range(-aw // 6, aw // 6 + 1, 2):
        for dy in range(-ah // 2, ah // 2 + 1, 2):
            c = _ncc_at(aa, bb, dy, dx)
            if c > best_r:
                best_r, best_dy, best_dx = c, dy, dx
    dy_f, dx_f = best_dy / ah, best_dx / aw
    if best_r >= 0.80 and (best_r - r0) >= 0.05 and max(abs(dy_f), abs(dx_f)) >= 0.12:
        # Map high NCC confidence (0.80..1.0) into a clean phase-equivalent peak (0.05..0.15)
        synth_peak = 0.05 + 0.5 * (best_r - 0.80)
        return float(dy_f), float(dx_f), float(synth_peak)
    return None


def phase_step(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float]:
    """(dy, dx, peak): how far b's content moved from a's, as fractions of the frame's height and
    width, and how strongly the two overlap (the phase-correlation peak: about 0.02 for unrelated
    pictures, 0.04 to 0.5 for neighbouring frames of a sweep). Same-shape greyscale arrays."""
    h, w = a.shape
    win = np.outer(np.hanning(h), np.hanning(w))
    fa, fb = np.fft.fft2(a * win), np.fft.fft2(b * win)
    r = fa * np.conj(fb)
    r /= np.abs(r) + 1e-9
    corr = np.abs(np.fft.ifft2(r))
    py, px = np.unravel_index(int(np.argmax(corr)), corr.shape)
    dy = py if py <= h // 2 else py - h
    dx = px if px <= w // 2 else px - w
    dy_f, dx_f, peak = -dy / h, -dx / w, float(corr[py, px])
    if peak < 0.06 and max(abs(dy_f), abs(dx_f)) < PANO_MIN_SHIFT:
        fb_step = _ncc_sweep_fallback(a, b)
        if fb_step is not None:
            return fb_step
    return dy_f, dx_f, peak


def _sweep_direction(step) -> tuple[str, bool, float] | None:
    """(axis, positive, along) when a step looks like one turn of a sweep, else None."""
    if step is None:
        return None
    dy, dx, peak = step
    if peak < PANO_STEP_MIN_PEAK:
        return None
    min_shift = PANO_TIGHT_SHIFT if peak >= PANO_TIGHT_PEAK else PANO_MIN_SHIFT
    for axis, along, across in (("x", dx, dy), ("y", dy, dx)):
        if abs(along) >= min_shift and abs(along) > abs(across):
            return axis, along > 0, abs(along)
    return None


def _is_repeat(step) -> bool:
    """The same frame taken again: next to no movement and a strong match."""
    return step is not None and max(abs(step[0]), abs(step[1])) <= PANO_REPEAT_SHIFT and step[2] >= PANO_REPEAT_PEAK


def sweep_segments(steps: list) -> list[tuple[int, int]]:
    """Which frames of a run sweep, as (first, last) frame indices, inclusive. steps[i] is
    phase_step from frame i to frame i + 1, or None when it can't be measured. A sweep is at least
    PANO_MIN_FRAMES frames whose every step slides at least PANO_MIN_SHIFT of the frame along one
    axis, more than across it, the same way each time, with a peak of PANO_STEP_MIN_PEAK, and with
    steps of about the same size. A step that breaks the pattern ends one sweep and may start the
    next, except that a frame taken twice between two sweeps the same way leaves them one sweep."""
    segs: list[tuple[int, int]] = []
    start, way, alongs = None, None, []

    def close(last: int) -> None:
        if start is not None and last - start + 1 >= PANO_MIN_FRAMES:
            mean = sum(alongs) / len(alongs)
            spread = (sum((a - mean) ** 2 for a in alongs) / len(alongs)) ** 0.5
            if mean >= PANO_MIN_SHIFT and spread / mean <= PANO_STEP_MAX_CV:
                segs.append((start, last))

    for i, step in enumerate(steps):
        d = _sweep_direction(step)
        if d is not None and way is not None and d[:2] == way:
            alongs.append(d[2])
            continue
        close(i)
        start, way, alongs = (i, d[:2], [d[2]]) if d is not None else (None, None, [])
    close(len(steps))
    joined: list[tuple[int, int]] = []
    for first, last in segs:
        if (joined and first == joined[-1][1] + 1 and _is_repeat(steps[first - 1])
                and _sweep_direction(steps[first])[:2] == _sweep_direction(steps[first - 2])[:2]):
            joined[-1] = (joined[-1][0], last)
        else:
            joined.append((first, last))
    return joined


def _changes_a_lot(group: list[dict]) -> bool:
    dists = sorted(d for a, b in zip(group, group[1:]) if (d := phash_bits(a.get("phash"), b.get("phash"))) is not None)
    return bool(dists) and dists[len(dists) // 2] >= PANO_BURST_PHASH_BITS


def _whole_burst_sweeps(segs, flat, steps) -> list[tuple[int, int]]:
    """Drop the segments that only carve a slice out of one burst. A segment across bursts stays; one
    inside a burst needs enough frames and slide, and nearly all of that burst has to be sweeping."""
    def slides(first, last):
        return last - first + 1 >= PANO_BURST_MIN_FRAMES and any(
            abs(sum(s[axis] for s in steps[first:last])) >= PANO_BURST_MIN_SLIDE for axis in (0, 1))

    segs = [(a, b) for a, b in segs if flat[a][0] != flat[b][0] or slides(a, b)]
    size = Counter(gi for gi, _ in flat)
    swept = Counter(flat[k][0] for k in {k for a, b in segs for k in range(a, b + 1)})
    return [(a, b) for a, b in segs if flat[a][0] != flat[b][0]
            or swept[flat[a][0]] >= PANO_BURST_MIN_SHARE * size[flat[a][0]]]


def _join_rows(segs, steps) -> list[tuple[int, int]]:
    """A sweep, a move up or down, and a sweep back are two rows of one panorama. Sweeping back
    without that move is a second try at the same row, and stays separate."""
    out: list[tuple[int, int]] = []
    for first, last in segs:
        if out and first == out[-1][1] + 1:
            turn, before, after = steps[first - 1], _sweep_direction(steps[first - 2]), _sweep_direction(steps[first])
            if (turn is not None and before and after and before[0] == after[0] and before[1] != after[1]
                    and turn[2] >= PANO_STEP_MIN_PEAK and abs(turn[0 if before[0] == "x" else 1]) >= PANO_ROW_SHIFT):
                out[-1] = (out[-1][0], last)
                continue
        out.append((first, last))
    return out


def _sweep_runs(groups: list[list[dict]]) -> list[list[int]]:
    """Runs of consecutive non-bracket, non-derived groups from one camera, each taken within
    PANO_PRESS_GAP_S of the previous group's last frame, containing at least PANO_MIN_FRAMES
    frames (so press-by-press sweeps and sweeps with brief multi-frame shutter holds in continuous
    drive stay whole). A burst on its own is a run only when its neighbours look like different
    pictures: ordinary bursts differ by a few bits, and measuring every one would be slow."""
    def long_enough(run, frames):
        return frames >= PANO_MIN_FRAMES and (len(run) >= 2 or _changes_a_lot(groups[run[0]]))

    runs, cur, cur_frames, prev = [], [], 0, None
    for i, group in enumerate(groups):
        if is_bracket(group) or any(is_derived(f["filename"]) for f in group):
            if cur and long_enough(cur, cur_frames):
                runs.append(cur)
            cur, cur_frames, prev = [], 0, None
            continue
        first_f = group[0]
        near = (prev is not None and first_f.get("capture_ts") is not None and prev.get("capture_ts") is not None
                and 0 <= first_f["capture_ts"] - prev["capture_ts"] <= PANO_PRESS_GAP_S
                and first_f.get("camera") and first_f.get("camera") == prev.get("camera"))
        if near:
            cur.append(i)
            cur_frames += len(group)
        else:
            if cur and long_enough(cur, cur_frames):
                runs.append(cur)
            cur, cur_frames = [i], len(group)
        prev = group[-1]
    if cur and long_enough(cur, cur_frames):
        runs.append(cur)
    return runs


def merge_press_sweeps(groups: list[list[dict]], measure) -> tuple[list[list[dict]], set[int]]:
    """Join consecutive groups whose frames sweep steadily one way into one panorama group each.
    Handles press-by-press sweeps, sweeps interrupted by brief multi-frame bursts, and a whole burst
    that is one sweep.
    measure(a, b) gives phase_step for two frames (or None when it can't). Returns the new groups
    and the indices (in the new list) of the joined ones, which are panoramas."""
    # Map group index -> list of replacement (frames, is_pano) entries for groups touched by a sweep
    replacements: dict[int, tuple[int, list[tuple[list[dict], bool]]]] = {}
    for run in _sweep_runs(groups):
        flat = [(gi, f) for gi in run for f in groups[gi]]
        frames = [f for _, f in flat]
        steps = [measure(a, b) for a, b in zip(frames, frames[1:])]
        segs = _join_rows(_whole_burst_sweeps(sweep_segments(steps), flat, steps), steps)
        if not segs:
            continue
        # Only replace the span of groups actually involved in at least one sweep segment
        touched_gis: set[int] = set()
        for first, last in segs:
            for k in range(first, last + 1):
                touched_gis.add(flat[k][0])
        # Build ordered output over the run's frames, preserving non-swept original groups
        seg_by_start = {first: last for first, last in segs}
        out_entries: list[tuple[list[dict], bool]] = []
        k = 0
        while k < len(flat):
            if k in seg_by_start:
                last = seg_by_start[k]
                out_entries.append(([flat[j][1] for j in range(k, last + 1)], True))
                k = last + 1
            else:
                gi = flat[k][0]
                buf = [flat[k][1]]
                k += 1
                while k < len(flat) and flat[k][0] == gi and k not in seg_by_start:
                    buf.append(flat[k][1])
                    k += 1
                out_entries.append((buf, False))
        replacements[run[0]] = (run[-1], out_entries)

    out, panos, i = [], set(), 0
    while i < len(groups):
        if i in replacements:
            last_gi, entries = replacements[i]
            for grp_frames, is_p in entries:
                if is_p:
                    panos.add(len(out))
                out.append(grp_frames)
            i = last_gi + 1
        else:
            out.append(groups[i])
            i += 1
    return out, panos


def shooting_hours(rows: list[dict]) -> float:
    """Time spent shooting: the gaps between consecutive frames, each capped at
    SHOOTING_GAP_CAP_S. First-to-last wall-clock time was tried and dropped: idle hours gave half
    the days no squeeze at all, and folders with broken timestamps spanned thousands of hours."""
    ts = sorted(r["capture_ts"] for r in rows if r.get("capture_ts") is not None)
    return sum(min(b - a, SHOOTING_GAP_CAP_S) for a, b in zip(ts, ts[1:])) / 3600


def keep_goal(rows: list[dict], stack_count: int | None = None) -> dict:
    """The soft goal of stacks to keep, and how it was worked out: a third of the day's stacks
    (KEEP_SHARE, rounded up), but no more than KEEP_PER_HOUR per hour of shooting (a cap that is
    never below KEEP_FLOOR), so at least 1 for any day with photos and 0 for none.

    Danny's choice on 25 Nov 2026. The hours rule alone asked a small day to keep every stack (the
    floor of 5 met the stack count: 3 of 3) and ignored how many moments a day held; on his 14
    finished days this one never asks for every stack of a day with 3 or more, and pushes on about
    half of them. A pano or bracket is one stack, so keeping it counts once.

    -> the `budget` of GET /m/api/day: {stacks, per_hour, hours, basis}. `basis` says which limit
    set the goal, for the bar's note: "a third of 33 stacks", "10 an hour for 1.2 h of shooting",
    "the minimum of 5, for 11 min of shooting". stack_count: the day's stacks, when the caller has
    built them already."""
    if stack_count is None:
        stack_count = len(build_stacks(rows))
    hours = shooting_hours(rows)
    by_share = math.ceil(stack_count / KEEP_SHARE)
    by_hours = max(KEEP_FLOOR, math.ceil(KEEP_PER_HOUR * hours))
    goal = min(by_share, by_hours)
    if stack_count == 0:
        basis = ""
    elif by_share <= by_hours:
        basis = "the day’s one stack" if stack_count == 1 else f"a third of {stack_count} stacks"
    else:
        spent = f"{hours:.1f} h" if hours >= 1 else f"{max(1, round(hours * 60))} min"
        basis = (f"{KEEP_PER_HOUR} an hour for {spent} of shooting" if by_hours > KEEP_FLOOR
                 else f"the minimum of {KEEP_FLOOR}, for {spent} of shooting")
    return {"stacks": goal, "per_hour": KEEP_PER_HOUR, "hours": round(hours, 2), "basis": basis}


def keep_budget(rows: list[dict], stack_count: int | None = None) -> int:
    """keep_goal's number alone."""
    return keep_goal(rows, stack_count)["stacks"]


def _format_ev_label(offset: float | None) -> str | None:
    if offset is None:
        return None
    val = round(float(offset), 1)
    if abs(val) < 0.05:
        return "0 EV"
    s = f"{val:+.1f}"
    if s.endswith(".0"):
        s = s[:-2]
    return f"{s} EV"


def build_stacks(rows: list[dict], measure=None) -> list[dict]:
    """A day's rows (any order) -> stacks in shot order. Panorama confirmation needs pixels, so
    burst candidates come back as kind 'burst' with pano_candidate=True for the caller to confirm.
    With measure(a, b) (phase_step for two frames, or None), runs of separate presses that sweep
    are joined into one stack of kind 'pano' (merge_press_sweeps)."""
    # Keep derived files (-HDR, -Pano, -Edit) out of burst/sweep grouping so a merged DNG's
    # timestamp never lands in the middle of a multi-press panorama sweep and splits it.
    raw_rows = [r for r in rows if not is_derived(r["filename"])]
    derived_rows = [r for r in rows if is_derived(r["filename"])]

    stacks = []
    groups = group_bursts(pair_frames(raw_rows))
    panos: set[int] = set()
    if measure is not None:
        groups, panos = merge_press_sweeps(groups, measure)
    if derived_rows:
        tagged = [(g, gi in panos) for gi, g in enumerate(groups)]
        for dr in derived_rows:
            ts = dr.get("capture_ts") or 0
            pos = next((k for k, (g, _) in enumerate(tagged) if (g[0].get("capture_ts") or 0) > ts), len(tagged))
            tagged.insert(pos, ([dict(dr, partners=[])], False))
        groups = [g for g, _ in tagged]
        panos = {k for k, (_, is_p) in enumerate(tagged) if is_p}
    for gi, group in enumerate(groups):
        swept = gi in panos
        bracket = not swept and is_bracket(group)
        lead = lead_of(group, bracket)
        kind = "pano" if swept else "single" if len(group) == 1 else ("bracket" if bracket else "burst")
        base_ev = lead.get("ev") if bracket else None
        out_frames = []
        for f in group:
            fev = f.get("ev")
            ev_off = round(float(fev) - float(base_ev), 1) if (bracket and fev is not None and base_ev is not None) else None
            out_frames.append({
                "id": f["rowid"],
                "file": f["filename"],
                "partners": [p["filename"] for p in f["partners"]],
                "partner_ids": [p["rowid"] for p in f["partners"]],
                "path": f["path"],
                "sharpness": f.get("sharpness"),
                "blown_pct": f.get("blown_pct"),
                "crushed_pct": f.get("crushed_pct"),
                "ev": fev,
                "ev_offset": ev_off,
                "ev_label": _format_ev_label(ev_off) if ev_off is not None else (_format_ev_label(fev) if bracket and fev is not None else None),
                "af": [f["af_u"], f["af_v"]] if f.get("af_u") is not None else None,   # AF point, upright fractions
                "badges": badges_of(f, group, bracket),
            })
        stacks.append({
            "kind": kind,
            "lead": lead["rowid"],
            "pano_candidate": kind == "burst" and pano_candidate(group),
            "frames": out_frames,
        })
    return stacks


def _derived_base_stem(filename: str) -> tuple[str, str] | None:
    """For '-HDR.*' or '-Pano.*' derived files, return (merge_kind, base_stem_lower), else None."""
    m = re.match(r"^(.+?)-(hdr|pano)(?:-\d+)?$", _stem(filename), re.IGNORECASE)
    if not m:
        return None
    return m.group(2).lower(), m.group(1).lower()


def _hdr_value_of(source_frames: list[dict], stats_json: str | None) -> dict:
    """Summarize whether an HDR merge is meaningfully helping vs. the 0 EV base RAW."""
    import json as _json
    base = next((f for f in source_frames if f.get("ev_offset") == 0.0), source_frames[0])
    try:
        stats = _json.loads(stats_json) if isinstance(stats_json, str) else stats_json
    except (TypeError, ValueError):
        stats = None
    stats = stats if isinstance(stats, dict) else {}
    base = next((f for f in source_frames if f.get("file") == stats.get("ref_frame")), base)
    info = stats.get("inspection")
    result = dict(base_id=base["id"], base_blown_pct=base.get("blown_pct"),
                  base_crushed_pct=base.get("crushed_pct"), hdr_max=stats.get("hdr_max"))
    if not isinstance(info, dict) or "recovered_pct" not in info:
        # A camera JPEG and a single peak cannot establish recovered detail.
        return dict(result, verdict="optional", summary="Preview only · recovery unknown")
    highlight = info["recovered_pct"] >= .1
    shadow = info["shadow_pct"] >= 5 and info["shadow_stops"] >= 1
    warning = (info["protected_pct"] >= 15 or info["excluded_count"] > 0
               or info["remaining_pct"] >= .1)
    worth = highlight or shadow
    # The collapsed badge communicates risk first. Exposure benefits still
    # belong in the details even when the merge needs a closer look.
    verdict = "caution" if warning else "worth" if worth else "optional"
    summary = []
    if highlight:
        summary.append(f"{info['recovered_pct']:.1f}% recovered")
    if shadow:
        summary.append(f"~{info['shadow_stops']:.1f} stops in shadows")
    if not worth:
        summary.append("Little gain over base")
    if warning:
        summary.insert(0, "Check alignment" if info["excluded_count"] else "Check merge")
    result.update(verdict=verdict, summary=" · ".join(summary), warning=warning)
    # The key goes when the merge is imported and its comparison pictures are deleted. The apps
    # read `inspection` as "those pictures exist", and use the ordinary previews without it.
    return dict(result, inspection=info) if info.get("key") else result


def attach_merges(day_stacks: list[dict], merges_by_key: dict[tuple[str, str], dict] | None = None) -> list[dict]:
    """Attach merged HDR/Pano DNGs to their source bracket/pano stacks and hide the standalone
    merged single card. Matches both recorded `merges` rows (by (kind, sorted source_key)) and
    pre-existing Lightroom -HDR/-Pano files in the same day (by stem). Mutates stacks in place
    and returns the filtered list."""
    merges_by_key = merges_by_key or {}
    # Index standalone derived single stacks by lowercase filename and by (kind, base_stem)
    standalone_by_file: dict[str, int] = {}
    standalone_by_stem: dict[tuple[str, str], list[int]] = {}
    for idx, s in enumerate(day_stacks):
        if s["kind"] == "single" and len(s["frames"]) == 1:
            fn = s["frames"][0]["file"]
            parsed = _derived_base_stem(fn)
            if parsed is not None:
                standalone_by_file[fn.lower()] = idx
                standalone_by_stem.setdefault(parsed, []).append(idx)

    consumed: set[int] = set()
    for idx, s in enumerate(day_stacks):
        if s.get("merged") is not None:
            continue
        if s["kind"] not in ("bracket", "pano"):
            continue
        mkind = "hdr" if s["kind"] == "bracket" else "pano"
        src_files = sorted(f["file"] for f in s["frames"])
        source_key = ",".join(src_files)

        target_idx = None
        staged = False
        rec = merges_by_key.get((mkind, source_key))
        if rec and rec.get("status") == "ok":
            cand = standalone_by_file.get((rec.get("output_file") or "").lower())
            if cand is not None and cand not in consumed:
                target_idx = cand
                staged = bool(rec.get("staged_path") and not rec.get("final_path"))

        if target_idx is None:
            # Fallback: match pre-existing Lightroom -HDR.dng / -Pano.dng by stem
            for f in s["frames"]:
                st_key = (mkind, _stem(f["file"]))
                for cand in standalone_by_stem.get(st_key, ()):
                    if cand not in consumed:
                        target_idx = cand
                        staged = False
                        break
                if target_idx is not None:
                    break

        if target_idx is None:
            continue

        consumed.add(target_idx)
        merged_frame = dict(day_stacks[target_idx]["frames"][0], is_merged=True)
        source_frames = [dict(f, is_merged=False) for f in s["frames"]]
        s["frames"] = [merged_frame] + source_frames
        s["lead"] = merged_frame["id"]
        merged_info = {
            "id": merged_frame["id"],
            "file": merged_frame["file"],
            "kind": mkind,
            "staged": staged,
            "status": "ok",
            "source_count": len(source_frames),
        }
        if mkind == "hdr" and source_frames:
            exact = rec and rec.get("status") == "ok" and rec.get("output_file") == merged_frame["file"]
            value = _hdr_value_of(source_frames, rec.get("stats_json") if exact else None)
            merged_info["hdr_value"] = value
            if value.get("inspection"):
                merged_frame["hdr_key"] = value["inspection"]["key"]
        s["merged"] = merged_info

    if not consumed:
        return day_stacks
    return [s for i, s in enumerate(day_stacks) if i not in consumed]
