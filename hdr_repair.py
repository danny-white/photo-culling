#!/usr/bin/env python3
"""Find and repair existing HDR DNGs with magenta clipped-highlight fallbacks, without RAWs.

By default this runs in dry-run (report-only) mode and does not modify any files.
Pass --apply to rewrite affected DNGs in-place (atomically, preserving EXIF/DNG metadata),
or --out PATH to write a single repaired DNG to a separate file.

Examples:
    ./venv/bin/python hdr_repair.py /mnt/Passport_AICullInbox/merges
    ./venv/bin/python hdr_repair.py /path/to/DSC04856-HDR.dng --out /tmp/repaired.dng
    ./venv/bin/python hdr_repair.py /mnt/Passport_AICullInbox/merges --apply
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import struct
import subprocess
import uuid
import zlib

import numpy as np
import scipy.ndimage as ndi

from linear_dng import camera_profile
from review.local_dng import built_locally

_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}


@dataclass
class DngMeta:
    width: int
    height: int
    tile_width: int
    tile_length: int
    tile_offsets: tuple[int, ...]
    tile_counts: tuple[int, ...]
    as_shot_neutral: list[float]
    make: str
    model: str
    unique_model: str
    cm1: list[float]
    cm2: list[float]
    cal1: list[float]
    cal2: list[float]
    calib1: int
    calib2: int
    software: str


def _parse_ifd0(data: bytes) -> dict[int, tuple[int, int, bytes]]:
    if len(data) < 8 or data[:2] not in (b"II", b"MM"):
        raise ValueError("Not a TIFF/DNG file")
    endian = "<" if data[:2] == b"II" else ">"
    magic, ifd0 = struct.unpack(endian + "HI", data[2:8])
    if magic != 42:
        raise ValueError(f"Unsupported TIFF magic {magic}")
    n_entries, = struct.unpack(endian + "H", data[ifd0:ifd0 + 2])
    tags: dict[int, tuple[int, int, bytes]] = {}
    for i in range(n_entries):
        off = ifd0 + 2 + i * 12
        tag, ttype, count, val_off = struct.unpack(endian + "HHII", data[off:off + 12])
        size = _TYPE_SIZES.get(ttype, 1) * count
        raw = data[off + 8:off + 8 + size] if size <= 4 else data[val_off:val_off + size]
        tags[tag] = (ttype, count, raw)
    return tags, endian


def _tag_vals(tags, endian: str, tag: int, default=None):
    if tag not in tags:
        return default
    ttype, count, raw = tags[tag]
    if ttype == 2:
        return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")
    if ttype == 3:
        return struct.unpack(f"{endian}{count}H", raw)
    if ttype == 4:
        return struct.unpack(f"{endian}{count}I", raw)
    if ttype == 5:
        v = struct.unpack(f"{endian}{2 * count}I", raw)
        return [v[2 * i] / max(v[2 * i + 1], 1) for i in range(count)]
    if ttype == 10:
        v = struct.unpack(f"{endian}{2 * count}i", raw)
        return [v[2 * i] / (v[2 * i + 1] or 1) for i in range(count)]
    return raw


def fill_clipped_highlights(
    hdr_cam: np.ndarray,
    unrecovered: np.ndarray,
    neutral: list[float] | np.ndarray,
    *,
    floor_l: float = 1.0,
    feather: float = 8.0,
) -> int:
    """Replace pixels clipped in every frame with neutral white matched to their surroundings.

    Modifies hdr_cam in-place only where unrecovered is True, leaving all pixels with real
    donor data untouched. Returns the number of pixels updated.
    """
    if not unrecovered.any():
        return 0
    n = np.maximum(np.asarray(neutral, dtype=np.float32), 0.05)
    H, W = unrecovered.shape
    min_l = float(max(1.0 / n.min(), 1.0))

    if unrecovered.all():
        hdr_cam[:] = float(max(floor_l, min_l)) * n
        return int(H * W)

    labels, _ = ndi.label(unrecovered)
    slices = ndi.find_objects(labels)
    pad = max(12, int(np.ceil(feather)) + 4)
    updated = 0

    for comp_id, sl in enumerate(slices, start=1):
        if sl is None:
            continue
        sy, sx = sl
        y0, y1 = max(0, sy.start - pad), min(H, sy.stop + pad)
        x0, x1 = max(0, sx.start - pad), min(W, sx.stop + pad)

        comp = labels[y0:y1, x0:x1] == comp_id
        unrec_sub = unrecovered[y0:y1, x0:x1]
        patch = hdr_cam[y0:y1, x0:x1]

        ring = ndi.binary_dilation(comp, iterations=3) & ~unrec_sub
        if ring.any():
            ring_wb = patch[ring] / n
            level = max(float(np.percentile(ring_wb.max(axis=-1), 99)), min_l)
        else:
            level = float(max(floor_l, min_l))

        neutral_fill = (level * n).astype(np.float32)
        if feather > 0 and (~unrec_sub).any():
            dist, inds = ndi.distance_transform_edt(unrec_sub, return_indices=True)
            nearest = patch[inds[0], inds[1]]
            nearest_wb_max = (nearest / n).max(axis=-1)
            # Feather inward only from bright highlight neighbors; keep a crisp white edge
            # next to dark silhouettes (roofs, branches, horizons) or tiny specular glints.
            sky_frac = np.clip((nearest_wb_max / max(level, 1e-6) - 0.35) / 0.35, 0.0, 1.0)
            eff_feather = min(float(feather), max(1.0, float(dist[comp].max()) * 0.5))
            t = np.clip(dist / eff_feather, 0.0, 1.0)
            t = t * t * (3.0 - 2.0 * t)
            eff_t = (1.0 - (1.0 - t) * sky_frac).astype(np.float32)
            blended = nearest * (1.0 - eff_t[..., None]) + neutral_fill * eff_t[..., None]
            patch[comp] = blended[comp]
        else:
            patch[comp] = neutral_fill
        updated += int(comp.sum())

    return updated


def _encode_deflate_pred3_tile(tile_f16_be: np.ndarray) -> bytes:
    """Encode a tile [th, tw, 3] big-endian float16 with Adobe Tech Note 3 Predictor=3 (stride=3) + Deflate."""
    th, tw, c = tile_f16_be.shape
    b_u8 = tile_f16_be.view(np.uint8).reshape(th, tw * c, 2)
    shuf = np.concatenate([b_u8[:, :, 0], b_u8[:, :, 1]], axis=1)  # MSB plane then LSB plane per row
    diff = shuf.copy()
    diff[:, c:] = (shuf[:, c:].astype(np.int16) - shuf[:, :-c].astype(np.int16)) & 0xFF
    return zlib.compress(diff.tobytes(), level=5)


def write_compressed_float16_dng(
    out_path: Path,
    hdr_f32: np.ndarray,
    ref: FrameInfo,
    tile_size: int = 512,
):
    """Write a DNG 1.4 tiled 16-bit IEEE float Linear Raw DNG (Deflate + Predictor=3, lossless)."""
    H, W, C = hdr_f32.shape
    assert C == 3

    prof = camera_profile(ref.make, ref.model, ref.rgb_xyz_matrix)
    unique_model = prof["unique_model"]
    cm1, cm2, cal = prof["cm1"], prof["cm2"], prof["cal"]

    # Convert to big-endian float16 (required by TIFF Tech Note 3 Predictor=3) and pad to tile grid
    tw = th = tile_size
    nx = (W + tw - 1) // tw
    ny = (H + th - 1) // th
    pad_w = nx * tw - W
    pad_h = ny * th - H
    f16_be = np.clip(hdr_f32, -1.0, 65000.0).astype(">f2")
    if pad_h or pad_w:
        f16_be = np.pad(f16_be, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")

    tiles_in = [
        f16_be[ty * th:(ty + 1) * th, tx * tw:(tx + 1) * tw]
        for ty in range(ny)
        for tx in range(nx)
    ]
    with ThreadPoolExecutor(max_workers=8) as ex:
        tiles_cmp = list(ex.map(_encode_deflate_pred3_tile, tiles_in))
    n_tiles = len(tiles_cmp)

    entries = []
    def add_short(tag, vals):
        vals = [vals] if isinstance(vals, int) else list(vals)
        entries.append((tag, 3, len(vals), struct.pack(f"<{len(vals)}H", *vals)))
    def add_long(tag, vals):
        vals = [vals] if isinstance(vals, int) else list(vals)
        entries.append((tag, 4, len(vals), struct.pack(f"<{len(vals)}I", *vals)))
    def add_byte(tag, vals):
        entries.append((tag, 1, len(vals), bytes(vals)))
    def add_ascii(tag, s: str):
        b = s.encode("ascii", errors="replace") + b"\x00"
        entries.append((tag, 2, len(b), b))
    def add_rational(tag, vals):
        b = b"".join(struct.pack("<II", int(round(v * 1000000)), 1000000) for v in vals)
        entries.append((tag, 5, len(vals), b))
    def add_srational(tag, vals):
        b = b"".join(struct.pack("<ii", int(round(v * 10000)), 10000) for v in vals)
        entries.append((tag, 10, len(vals), b))

    add_long(254, 0)                            # NewSubfileType = full-res
    add_long(256, W)                            # ImageWidth
    add_long(257, H)                            # ImageLength
    add_short(258, [16, 16, 16])                # BitsPerSample
    add_short(259, 8)                           # Compression = Adobe Deflate
    add_short(262, 34892)                       # PhotometricInterpretation = Linear Raw
    add_ascii(271, ref.make)                    # Make
    add_ascii(272, ref.model)                   # Model
    add_short(274, 1)                           # Orientation = Horizontal (normal)
    add_short(277, 3)                           # SamplesPerPixel = 3
    add_short(284, 1)                           # PlanarConfiguration = Chunky
    add_short(317, 3)                           # Predictor = Floating Point Horizontal Differencing
    add_long(322, tw)                           # TileWidth
    add_long(323, th)                           # TileLength
    add_long(324, [0] * n_tiles)                # TileOffsets (patched below)
    add_long(325, [len(t) for t in tiles_cmp])  # TileByteCounts
    add_short(339, [3, 3, 3])                   # SampleFormat = IEEE Floating Point
    add_byte(50706, [1, 4, 0, 0])               # DNGVersion = 1.4.0.0
    add_byte(50707, [1, 4, 0, 0])               # DNGBackwardVersion = 1.4.0.0
    add_ascii(50708, unique_model)              # UniqueCameraModel
    add_rational(50714, [0.0, 0.0, 0.0])        # BlackLevel = 0 0 0
    add_long(50717, [1, 1, 1])                  # WhiteLevel = 1 1 1 (float nominal white)
    add_srational(50721, cm1)                   # ColorMatrix1 (StdA)
    add_srational(50722, cm2)                   # ColorMatrix2 (D65)
    add_srational(50723, cal)                   # CameraCalibration1
    add_srational(50724, cal)                   # CameraCalibration2
    add_rational(50728, ref.as_shot_neutral)    # AsShotNeutral
    add_srational(50730, [prof["exposure"]])    # BaselineExposure: what the camera's RAWs get
    add_rational(50734, [1.0])                  # LinearResponseLimit
    add_short(50778, 17)                        # CalibrationIlluminant1 = StdA
    add_short(50779, 21)                        # CalibrationIlluminant2 = D65

    entries.sort(key=lambda x: x[0])

    ifd_offset = 8
    ifd_size = 2 + 12 * len(entries) + 4
    data_cursor = ifd_offset + ifd_size
    if data_cursor % 2:
        data_cursor += 1

    ext_offsets = {}
    for tag, ttype, count, payload in entries:
        if len(payload) > 4:
            ext_offsets[tag] = data_cursor
            data_cursor += len(payload)
            if data_cursor % 2:
                data_cursor += 1

    if data_cursor % 4:
        data_cursor += 4 - (data_cursor % 4)
    tile_offsets = []
    cur = data_cursor
    for t in tiles_cmp:
        tile_offsets.append(cur)
        cur += len(t)

    entries = [
        (tag, ttype, count, struct.pack(f"<{n_tiles}I", *tile_offsets) if tag == 324 else payload)
        for (tag, ttype, count, payload) in entries
    ]

    with built_locally(out_path) as local:
        with open(local, "wb") as f:
            f.write(struct.pack("<2sHI", b"II", 42, ifd_offset))
            f.write(struct.pack("<H", len(entries)))
            for tag, ttype, count, payload in entries:
                if len(payload) <= 4:
                    f.write(struct.pack("<HHI", tag, ttype, count) + payload + b"\x00" * (4 - len(payload)))
                else:
                    f.write(struct.pack("<HHII", tag, ttype, count, ext_offsets[tag]))
            f.write(struct.pack("<I", 0))
            if f.tell() % 2:
                f.write(b"\x00")
            for tag, ttype, count, payload in entries:
                if len(payload) > 4:
                    assert f.tell() == ext_offsets[tag]
                    f.write(payload)
                    if f.tell() % 2:
                        f.write(b"\x00")
            while f.tell() < data_cursor:
                f.write(b"\x00")
            for t in tiles_cmp:
                f.write(t)

        # Copy camera/lens/exposure/GPS EXIF from reference RAW, preserving Orientation=1
        subprocess.run([
            "exiftool", "-overwrite_original",
            "-TagsFromFile", str(ref.path),
            "-EXIF:all", "-GPS:all",
            "-Orientation#=1",
            "-Software=CullingBay GPU HDR v2",
            str(local),
        ], check=True, stdout=subprocess.DEVNULL)


def read_dng_meta(data: bytes) -> DngMeta:
    tags, endian = _parse_ifd0(data)
    comp = (_tag_vals(tags, endian, 259, (0,)) or (0,))[0]
    pred = (_tag_vals(tags, endian, 317, (1,)) or (1,))[0]
    spp = (_tag_vals(tags, endian, 277, (0,)) or (0,))[0]
    sf = _tag_vals(tags, endian, 339, ())
    bps = _tag_vals(tags, endian, 258, ())
    if comp != 8 or pred != 3 or spp != 3 or sf != (3, 3, 3) or bps != (16, 16, 16):
        raise ValueError(
            f"Unsupported DNG layout (comp={comp}, pred={pred}, spp={spp}, bps={bps}, sf={sf})"
        )
    identity = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    cm1 = list(_tag_vals(tags, endian, 50721, identity))
    return DngMeta(
        width=int(_tag_vals(tags, endian, 256)[0]),
        height=int(_tag_vals(tags, endian, 257)[0]),
        tile_width=int(_tag_vals(tags, endian, 322)[0]),
        tile_length=int(_tag_vals(tags, endian, 323)[0]),
        tile_offsets=tuple(_tag_vals(tags, endian, 324)),
        tile_counts=tuple(_tag_vals(tags, endian, 325)),
        as_shot_neutral=list(_tag_vals(tags, endian, 50728, [1.0, 1.0, 1.0])),
        make=str(_tag_vals(tags, endian, 271, "UNKNOWN")),
        model=str(_tag_vals(tags, endian, 272, "UNKNOWN")),
        unique_model=str(_tag_vals(tags, endian, 50708, "UNKNOWN")),
        cm1=cm1,
        cm2=list(_tag_vals(tags, endian, 50722, cm1)),
        cal1=list(_tag_vals(tags, endian, 50723, identity)),
        cal2=list(_tag_vals(tags, endian, 50724, identity)),
        calib1=int((_tag_vals(tags, endian, 50778, (17,)) or (17,))[0]),
        calib2=int((_tag_vals(tags, endian, 50779, (21,)) or (21,))[0]),
        software=str(_tag_vals(tags, endian, 305, "CullingBay GPU HDR v2")),
    )


def _decode_deflate_pred3_tile(blob: bytes, th: int, tw: int, c: int = 3) -> np.ndarray:
    """Decode a tile [th, tw, 3] from Adobe Deflate + Floating-Point Predictor=3 (float16 BE)."""
    raw = np.frombuffer(zlib.decompress(blob), dtype=np.uint8).reshape(th, tw * 2, c)
    shuf = np.cumsum(raw, axis=1, dtype=np.uint16).astype(np.uint8).reshape(th, tw * c * 2)
    half = tw * c
    be = np.empty((th, half, 2), dtype=np.uint8)
    be[:, :, 0] = shuf[:, :half]
    be[:, :, 1] = shuf[:, half:]
    return be.view(">f2").reshape(th, tw, c).astype(np.float32)


def read_float16_dng(path: Path, *, workers: int = 8) -> tuple[np.ndarray, DngMeta]:
    """Decode a float16 Linear Raw DNG into an (H, W, 3) float32 array and DngMeta."""
    data = path.read_bytes()
    meta = read_dng_meta(data)
    tw, th = meta.tile_width, meta.tile_length
    nx = (meta.width + tw - 1) // tw
    ny = (meta.height + th - 1) // th
    blobs = [data[off:off + cnt] for off, cnt in zip(meta.tile_offsets, meta.tile_counts)]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        tiles = list(ex.map(lambda b: _decode_deflate_pred3_tile(b, th, tw), blobs))
    img = np.empty((ny * th, nx * tw, 3), dtype=np.float32)
    for idx, tile in enumerate(tiles):
        ty, tx = divmod(idx, nx)
        img[ty * th:(ty + 1) * th, tx * tw:(tx + 1) * tw] = tile
    return img[:meta.height, :meta.width], meta


def detect_clipped_fallback(
    img: np.ndarray,
    neutral: list[float] | np.ndarray,
    *,
    lo: float = 0.994,
    hi: float = 1.001,
    min_pixels: int = 4,
) -> tuple[np.ndarray, list[dict]]:
    """Find base-fallback clipped-highlight regions in an HDR DNG without the source RAWs.

    Returns (mask, regions) where mask is a boolean (H, W) array of pixels to repair and
    regions lists per-component diagnostics.
    """
    n = np.maximum(np.asarray(neutral, dtype=np.float32), 0.05)
    H, W = img.shape[:2]
    # Seed: all 3 channels pegged at ~1.0 (camera-space clip from base fallback).
    in_clip = (img >= lo) & (img <= hi)
    flat3 = in_clip.all(axis=-1)
    if not flat3.any():
        return np.zeros((H, W), dtype=bool), []

    # Grow into directly adjacent 2-channel-pegged collar pixels (e.g. R & G clipped in base).
    clip2 = (in_clip.sum(axis=-1) >= 2) & (img.max(axis=-1) <= hi)
    grown = ndi.binary_propagation(flat3, mask=clip2)

    labels, _ = ndi.label(grown)
    slices = ndi.find_objects(labels)
    out_mask = np.zeros((H, W), dtype=bool)
    regions: list[dict] = []

    for comp_id, sl in enumerate(slices, start=1):
        if sl is None:
            continue
        sy, sx = sl
        y0, y1 = max(0, sy.start - 4), min(H, sy.stop + 4)
        x0, x1 = max(0, sx.start - 4), min(W, sx.stop + 4)
        comp = labels[y0:y1, x0:x1] == comp_id
        area = int(comp.sum())
        patch = img[y0:y1, x0:x1]
        ring = ndi.binary_dilation(comp, iterations=3) & ~(grown[y0:y1, x0:x1])
        ring_cam_max = float(patch[ring].max()) if ring.any() else 0.0
        # Keep any component of >= min_pixels, or smaller holes surrounded by recovered HDR (>1.05).
        if area < min_pixels and ring_cam_max <= 1.05:
            continue
        ring_wb_p99 = (
            float(np.percentile((patch[ring] / n).max(axis=-1), 99))
            if ring.any()
            else float(1.0 / n.min())
        )
        out_mask[y0:y1, x0:x1] |= comp
        regions.append({
            "pixels": area,
            "flat3_pixels": int((flat3[y0:y1, x0:x1] & comp).sum()),
            "bbox": [int(sx.start), int(sy.start), int(sx.stop - sx.start), int(sy.stop - sy.start)],
            "ring_cam_max": round(ring_cam_max, 3),
            "target_wb_level": round(max(ring_wb_p99, float(1.0 / n.min())), 3),
        })

    regions.sort(key=lambda r: r["pixels"], reverse=True)
    return out_mask, regions


def _quick_has_flat3(data: bytes, meta: DngMeta, *, workers: int = 8) -> bool:
    """Fast tile-level precheck: return False immediately if no tile has any ~(1,1,1) pixel."""
    tw, th = meta.tile_width, meta.tile_length
    nx = (meta.width + tw - 1) // tw

    def check_tile(idx: int) -> bool:
        off, cnt = meta.tile_offsets[idx], meta.tile_counts[idx]
        tile = _decode_deflate_pred3_tile(data[off:off + cnt], th, tw)
        ty, tx = divmod(idx, nx)
        vh = min(th, meta.height - ty * th)
        vw = min(tw, meta.width - tx * tw)
        t = tile[:vh, :vw]
        return bool(((t >= 0.994) & (t <= 1.001)).all(axis=-1).any())

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for hit in ex.map(check_tile, range(len(meta.tile_offsets))):
            if hit:
                return True
    return False


def write_repaired_dng(out_path: Path, hdr_f32: np.ndarray, meta: DngMeta, orig_path: Path) -> None:
    """Write repaired float16 Linear Raw DNG preserving original DNG matrices and EXIF/GPS."""
    H, W, C = hdr_f32.shape
    assert C == 3 and H == meta.height and W == meta.width

    tw, th = meta.tile_width, meta.tile_length
    nx = (W + tw - 1) // tw
    ny = (H + th - 1) // th
    pad_w = nx * tw - W
    pad_h = ny * th - H
    f16_be = np.clip(hdr_f32, 0.0, 65000.0).astype(">f2")
    if pad_h or pad_w:
        f16_be = np.pad(f16_be, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")

    tiles_in = [
        f16_be[ty * th:(ty + 1) * th, tx * tw:(tx + 1) * tw]
        for ty in range(ny)
        for tx in range(nx)
    ]
    with ThreadPoolExecutor(max_workers=8) as ex:
        tiles_cmp = list(ex.map(_encode_deflate_pred3_tile, tiles_in))
    n_tiles = len(tiles_cmp)

    entries = []
    def add_short(tag, vals):
        vals = [vals] if isinstance(vals, int) else list(vals)
        entries.append((tag, 3, len(vals), struct.pack(f"<{len(vals)}H", *vals)))
    def add_long(tag, vals):
        vals = [vals] if isinstance(vals, int) else list(vals)
        entries.append((tag, 4, len(vals), struct.pack(f"<{len(vals)}I", *vals)))
    def add_byte(tag, vals):
        entries.append((tag, 1, len(vals), bytes(vals)))
    def add_ascii(tag, s: str):
        b = s.encode("ascii", errors="replace") + b"\x00"
        entries.append((tag, 2, len(b), b))
    def add_rational(tag, vals):
        b = b"".join(struct.pack("<II", int(round(v * 1000000)), 1000000) for v in vals)
        entries.append((tag, 5, len(vals), b))
    def add_srational(tag, vals):
        b = b"".join(struct.pack("<ii", int(round(v * 10000)), 10000) for v in vals)
        entries.append((tag, 10, len(vals), b))

    add_long(254, 0)
    add_long(256, W)
    add_long(257, H)
    add_short(258, [16, 16, 16])
    add_short(259, 8)
    add_short(262, 34892)
    add_ascii(271, meta.make)
    add_ascii(272, meta.model)
    add_short(274, 1)
    add_short(277, 3)
    add_short(284, 1)
    add_short(317, 3)
    add_long(322, tw)
    add_long(323, th)
    add_long(324, [0] * n_tiles)
    add_long(325, [len(t) for t in tiles_cmp])
    add_short(339, [3, 3, 3])
    add_byte(50706, [1, 4, 0, 0])
    add_byte(50707, [1, 4, 0, 0])
    add_ascii(50708, meta.unique_model)
    add_rational(50714, [0.0, 0.0, 0.0])
    add_long(50717, [1, 1, 1])
    add_srational(50721, meta.cm1)
    add_srational(50722, meta.cm2)
    add_srational(50723, meta.cal1)
    add_srational(50724, meta.cal2)
    add_rational(50728, meta.as_shot_neutral)
    add_srational(50730, [0.0])
    add_rational(50734, [1.0])
    add_short(50778, meta.calib1)
    add_short(50779, meta.calib2)

    entries.sort(key=lambda x: x[0])

    ifd_offset = 8
    ifd_size = 2 + 12 * len(entries) + 4
    data_cursor = ifd_offset + ifd_size
    if data_cursor % 2:
        data_cursor += 1

    ext_offsets = {}
    for tag, ttype, count, payload in entries:
        if len(payload) > 4:
            ext_offsets[tag] = data_cursor
            data_cursor += len(payload)
            if data_cursor % 2:
                data_cursor += 1

    if data_cursor % 4:
        data_cursor += 4 - (data_cursor % 4)
    tile_offsets = []
    cur = data_cursor
    for t in tiles_cmp:
        tile_offsets.append(cur)
        cur += len(t)

    entries = [
        (tag, ttype, count, struct.pack(f"<{n_tiles}I", *tile_offsets) if tag == 324 else payload)
        for (tag, ttype, count, payload) in entries
    ]

    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(struct.pack("<2sHI", b"II", 42, ifd_offset))
            f.write(struct.pack("<H", len(entries)))
            for tag, ttype, count, payload in entries:
                if len(payload) <= 4:
                    f.write(struct.pack("<HHI", tag, ttype, count) + payload + b"\x00" * (4 - len(payload)))
                else:
                    f.write(struct.pack("<HHII", tag, ttype, count, ext_offsets[tag]))
            f.write(struct.pack("<I", 0))
            if f.tell() % 2:
                f.write(b"\x00")
            for tag, ttype, count, payload in entries:
                if len(payload) > 4:
                    assert f.tell() == ext_offsets[tag]
                    f.write(payload)
                    if f.tell() % 2:
                        f.write(b"\x00")
            while f.tell() < data_cursor:
                f.write(b"\x00")
            for t in tiles_cmp:
                f.write(t)

        subprocess.run([
            "exiftool", "-overwrite_original",
            "-TagsFromFile", str(orig_path),
            "-EXIF:all", "-GPS:all",
            "-Orientation#=1",
            f"-Software={meta.software}",
            str(tmp),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp.replace(out_path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def inspect_or_repair_dng(
    path: Path,
    *,
    apply: bool = False,
    out_path: Path | None = None,
    workers: int = 8,
) -> dict:
    """Inspect a single HDR DNG and optionally repair it. Returns a structured report dict."""
    try:
        data = path.read_bytes()
        meta = read_dng_meta(data)
    except Exception as exc:
        return {"path": str(path), "status": "skipped", "reason": str(exc)}

    if not _quick_has_flat3(data, meta, workers=workers):
        return {"path": str(path), "status": "clean", "affected_pixels": 0, "regions": []}

    img, meta = read_float16_dng(path, workers=workers)
    mask, regions = detect_clipped_fallback(img, meta.as_shot_neutral)
    affected = int(mask.sum())
    if affected == 0:
        return {"path": str(path), "status": "clean", "affected_pixels": 0, "regions": []}

    total_px = meta.width * meta.height
    report = {
        "path": str(path),
        "status": "affected",
        "affected_pixels": affected,
        "affected_pct": round(affected / total_px * 100.0, 4),
        "region_count": len(regions),
        "largest_bbox": regions[0]["bbox"],
        "target_wb_level": regions[0]["target_wb_level"],
        "as_shot_neutral": [round(x, 4) for x in meta.as_shot_neutral],
        "regions": regions[:10],
    }

    if apply or out_path is not None:
        dest = out_path if out_path is not None else path
        fill_clipped_highlights(img, mask, meta.as_shot_neutral)
        write_repaired_dng(dest, img, meta, path)
        report["status"] = "repaired"
        report["written_to"] = str(dest)

    return report


def collect_dngs(targets: list[Path]) -> list[Path]:
    out: list[Path] = []
    for t in targets:
        if t.is_dir():
            out.extend(sorted(t.rglob("*-HDR.dng")))
        elif t.is_file():
            out.append(t)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("targets", nargs="+", type=Path, help="HDR DNG files or directories to scan")
    ap.add_argument("--apply", action="store_true", help="Rewrite affected DNGs in-place (default: report only)")
    ap.add_argument("--out", type=Path, default=None, help="Write single repaired DNG to a separate path")
    ap.add_argument("--workers", type=int, default=8, help="Tile decode/encode threads")
    ap.add_argument("--json", action="store_true", help="Emit JSON report")
    args = ap.parse_args()

    dngs = collect_dngs(args.targets)
    if args.out is not None and len(dngs) != 1:
        ap.error("--out requires exactly one input DNG")

    results = []
    for p in dngs:
        res = inspect_or_repair_dng(p, apply=args.apply, out_path=args.out, workers=args.workers)
        results.append(res)
        if not args.json and res["status"] in ("affected", "repaired"):
            bx, by, bw, bh = res["largest_bbox"]
            tag = "REPAIRED" if res["status"] == "repaired" else "WOULD REPAIR"
            print(
                f"{tag:12s}  {res['affected_pixels']:7d} px ({res['affected_pct']:6.3f}%)  "
                f"{res['region_count']:3d} region(s)  largest {bw}x{bh}  "
                f"WB-> {res['target_wb_level']:5.2f}  {res['path']}",
                flush=True,
            )

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        n_aff = sum(1 for r in results if r["status"] in ("affected", "repaired"))
        n_clean = sum(1 for r in results if r["status"] == "clean")
        n_skip = sum(1 for r in results if r["status"] == "skipped")
        mode = "repaired" if (args.apply or args.out) else "affected (dry-run, no files written)"
        print(f"\nScanned {len(results)} DNG(s): {n_aff} {mode}, {n_clean} clean, {n_skip} skipped.")


if __name__ == "__main__":
    main()
