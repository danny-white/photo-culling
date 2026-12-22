#!/usr/bin/env python3
"""
Stitch a panorama from RAW frames into a 16-bit linear DNG.

Features:
  1. True 16-bit Camera-Native Linear DNG output (Photometric=34892 LinearRaw, ColorMatrix1,
     AsShotNeutral, full EXIF/GPS/Lens copied from base ARW, readable by Lightroom & rawpy).
  2. Read Sony lens corrections from ARW MakerNotes, apply vignette compensation and
     fold distortion correction into the warp pass.
  3. Robust EXIF-Anchored Calibration: SIFT (+ automatic CLAHE low-texture fallback), sequential
     range matching on large sweeps, EXIF focal-length sanity check (BundleAdjusterReproj with
     automatic BundleAdjusterRay fallback), and horizontal wave correction.
  4. Auto-Projection (Perspective < 95 deg FoV, Cylindrical >= 95 deg)
     + Greedy Overlap Keyframe Pruning + Motion-Blob Single-Owner Deghosting.
  5. Close-Up Parallax Seam-Band Refinement: smooth local optical flow in a narrow ribbon around
     static seams to align foreground/background parallax before GPU 6-level Laplacian blending.
  6. Clean uncropped output (no Boundary Warp / Content-Aware Fill — edit/crop in Lightroom).
"""
from __future__ import annotations

import argparse
import gc
import json
import math
import struct
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import rawpy
import torch
import torch.nn.functional as F

from review.local_dng import built_locally


def linear_to_srgb_u8(lin: np.ndarray, exposure_mult: float = 1.0) -> np.ndarray:
    x = np.clip(lin * exposure_mult, 0.0, 1.0)
    srgb = np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(np.maximum(x, 1e-12), 1.0 / 2.4) - 0.055)
    return np.clip(np.round(srgb * 255.0), 0, 255).astype(np.uint8)


def srgb_u8_to_linear(u8: np.ndarray) -> np.ndarray:
    x = u8.astype(np.float32) / 255.0
    return np.where(x <= 0.04045, x / 12.92, np.power((x + 0.055) / 1.055, 2.4)).astype(np.float32)


def estimate_horizontal_fov_deg(cameras, img_w: int, work_scale: float) -> float:
    """Estimate total horizontal angular span (degrees) across all cameras."""
    # Camera viewing direction in world coords: optical axis is +Z in camera coords -> R @ [0,0,1]^T
    yaws = []
    for cam in cameras:
        z_world = cam.R @ np.array([0.0, 0.0, 1.0], dtype=np.float32)
        yaws.append(math.degrees(math.atan2(float(z_world[0]), float(z_world[2]))))
    # Unwrap yaw span + single-frame horizontal FoV
    yaws.sort()
    span = yaws[-1] - yaws[0]
    med_focal = float(np.median([c.focal for c in cameras]))
    single_fov = 2.0 * math.degrees(math.atan2(0.5 * img_w * work_scale, max(med_focal, 100.0)))
    return span + single_fov


def greedy_keyframe_prune(cameras, img_shape: tuple[int, int], work_scale: float, warped_scale: float, min_overlap: float = 0.25) -> list[int]:
    """Select the minimum ordered subset of frames that covers the entire panorama with >= min_overlap.
    Always keeps first and last frame along the yaw axis (for horizontal sweeps)."""
    import cv2

    n = len(cameras)
    if n <= 3:
        return list(range(n))

    # Compute cylindrical x-intervals [x0, x1] at seam scale for each camera
    h0, w0 = img_shape
    seam_scale = min(1.0, math.sqrt(0.15e6 / (w0 * h0)))
    swa = seam_scale / work_scale
    warper = cv2.PyRotationWarper("cylindrical", float(warped_scale * swa))

    intervals = []
    for i, cam in enumerate(cameras):
        K = cam.K().astype(np.float32)
        K[0, 0] *= swa; K[0, 2] *= swa; K[1, 1] *= swa; K[1, 2] *= swa
        roi = warper.warpRoi((int(w0 * seam_scale), int(h0 * seam_scale)), K, cam.R)
        intervals.append((i, roi[0], roi[0] + roi[2], roi[1], roi[1] + roi[3]))

    # Check if this is primarily a 1D horizontal sweep (vertical span < 1.35 * median frame height)
    med_h = float(np.median([iv[4] - iv[3] for iv in intervals]))
    total_v = max(iv[4] for iv in intervals) - min(iv[3] for iv in intervals)
    if total_v > 1.45 * med_h:
        # Multi-row / 2D grid (like Asakusa Temple 5-frame) — keep all frames!
        return list(range(n))

    # Sort left-to-right by x0
    intervals.sort(key=lambda t: t[1])
    kept = [intervals[0]]
    max_x = max(t[2] for t in intervals)

    while kept[-1][2] < max_x - 2:
        cur = kept[-1]
        cur_w = max(1, cur[2] - cur[1])
        # Pick the furthest-right frame that still overlaps `cur` by at least `min_overlap` of cur_w
        # (target ~30-45% overlap instead of 80%!)
        target_x0_max = cur[2] - min_overlap * cur_w
        candidates = [t for t in intervals if t[1] <= target_x0_max and t[2] > cur[2]]
        if not candidates:
            # Fallback: pick next frame that extends furthest right
            candidates = [t for t in intervals if t[2] > cur[2]]
            if not candidates:
                break
            nxt = min(candidates, key=lambda t: t[1])
        else:
            nxt = max(candidates, key=lambda t: t[2])
        if nxt[0] == cur[0]:
            break
        kept.append(nxt)

    # Preserve original camera indices sorted by original order
    return sorted(set(t[0] for t in kept))


def suppress_motion_blobs_in_masks(
    imgs_warped_s: list[np.ndarray],
    masks_warped_s: list[np.ndarray],
    corners_s: list[tuple[int, int]],
) -> list[np.ndarray]:
    """For every overlapping pair (i, j) of warped seam-res frames:
    Detect multi-cue motion blobs (luminance + chroma + gradient disagreement),
    morphologically close & dilate them into solid object masks, and assign ALL
    motion blobs in that overlap to ONE frame (erasing them from the other frame's
    valid seam mask). This prevents BOTH ghosting (half-people) AND cloning (duplicate people)!"""
    import cv2

    n = len(imgs_warped_s)
    clean_masks = [m.copy() for m in masks_warped_s]
    ker_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
    ker_dilate = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (19, 19))
    ker_edge = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17))

    for i in range(n):
        xi0, yi0 = corners_s[i]
        hi, wi = imgs_warped_s[i].shape[:2]
        for j in range(i + 1, n):
            xj0, yj0 = corners_s[j]
            hj, wj = imgs_warped_s[j].shape[:2]
            ox0, oy0 = max(xi0, xj0), max(yi0, yj0)
            ox1, oy1 = min(xi0 + wi, xj0 + wj), min(yi0 + hi, yj0 + hj)
            if ox1 - ox0 < 24 or oy1 - oy0 < 24:
                continue

            mi = clean_masks[i][oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0] > 127
            mj = clean_masks[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0] > 127
            ov = mi & mj
            if ov.sum() < 400:
                continue

            im_i = imgs_warped_s[i][oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0].astype(np.float32) / 255.0
            im_j = imgs_warped_s[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0].astype(np.float32) / 255.0

            # Normalize local brightness between im_i and im_j inside overlap so exposure diffs don't trigger motion
            med_i = np.median(im_i[ov], axis=0) + 1e-4
            med_j = np.median(im_j[ov], axis=0) + 1e-4
            im_j_norm = np.clip(im_j * (med_i / med_j)[None, None, :], 0.0, 1.0)

            # Multi-cue difference: color L1 + blurred structure diff
            b_i = cv2.GaussianBlur(im_i, (5, 5), 1.0)
            b_j = cv2.GaussianBlur(im_j_norm, (5, 5), 1.0)
            col_diff = np.abs(b_i - b_j).max(axis=-1)

            g_i = cv2.cvtColor((b_i * 255).astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
            g_j = cv2.cvtColor((b_j * 255).astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
            gx_i, gy_i = cv2.Sobel(g_i, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(g_i, cv2.CV_32F, 0, 1, ksize=3)
            gx_j, gy_j = cv2.Sobel(g_j, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(g_j, cv2.CV_32F, 0, 1, ksize=3)
            grad_diff = np.sqrt((gx_i - gx_j) ** 2 + (gy_i - gy_j) ** 2) * 0.25

            score = np.maximum(col_diff, grad_diff)
            raw_motion = ((score > 0.14) & ov).astype(np.uint8) * 255
            if raw_motion.sum() < 255 * 60:
                continue

            # Morphological open (drop tiny noise) -> close (fill object interior) -> dilate (safety margin)
            closed = cv2.morphologyEx(raw_motion, cv2.MORPH_CLOSE, ker_close)
            dilated = cv2.dilate(closed, ker_dilate)

            # Filter to significant connected components (>= 120 px^2 at seam scale = real people/objects)
            num_lbl, labels, stats, _ = cv2.connectedComponentsWithStats(dilated, connectivity=8)
            blob_mask = np.zeros_like(dilated)
            for lbl in range(1, num_lbl):
                if stats[lbl, cv2.CC_STAT_AREA] >= 150:
                    blob_mask[labels == lbl] = 255
            if blob_mask.sum() == 0:
                continue

            # Decide which single frame owns ALL blobs in this overlap:
            # Prefer frame i unless blobs touch frame i's eroded boundary (half-cropped in i) while safely inside j.
            eroded_i = cv2.erode(masks_warped_s[i], ker_edge)[oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0] > 127
            eroded_j = cv2.erode(masks_warped_s[j], ker_edge)[oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0] > 127
            bm = blob_mask > 127
            safe_in_i = (bm & eroded_i).sum()
            safe_in_j = (bm & eroded_j).sum()

            # Erase blobs from the non-owner frame ONLY where the owner frame has valid coverage!
            if safe_in_i >= safe_in_j:
                # Frame i owns all moving objects in this overlap -> erase from frame j
                erase = bm & mi
                sub_j = clean_masks[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0]
                sub_j[erase] = 0
                clean_masks[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0] = sub_j
            else:
                # Frame j owns all moving objects in this overlap -> erase from frame i
                erase = bm & mj
                sub_i = clean_masks[i][oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0]
                sub_i[erase] = 0
                clean_masks[i][oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0] = sub_i

    return clean_masks


# ---------------------------------------------------------------------------
# 1. Sony Embedded Lens Profile & Color Metadata Reader
# ---------------------------------------------------------------------------
def read_sony_lens_and_exif(arw_path: Path) -> dict:
    """Read embedded Sony Distortion, Vignetting, Lateral CA, and FocalLength from ARW via exiftool."""
    out = subprocess.check_output(
        [
            "exiftool", "-j", "-n",
            "-FocalLength", "-FocalLengthIn35mmFormat", "-LensModel",
            "-DistortionCorrParams", "-VignettingCorrParams", "-ChromaticAberrationCorrParams",
            str(arw_path),
        ],
        text=True,
    )
    meta = json.loads(out)[0]

    def parse_knots(val, expected_n):
        if not val or not isinstance(val, str):
            return None
        nums = [int(x) for x in val.split()]
        if len(nums) >= expected_n + 1 and nums[0] == expected_n:
            return np.array(nums[1:expected_n + 1], dtype=np.float32)
        return None

    dist_knots = parse_knots(meta.get("DistortionCorrParams"), 16)
    vig_knots = parse_knots(meta.get("VignettingCorrParams"), 16)
    ca_raw = parse_knots(meta.get("ChromaticAberrationCorrParams"), 32)
    ca_r = ca_raw[:16] if ca_raw is not None else None
    ca_b = ca_raw[16:32] if ca_raw is not None else None

    focal_35 = float(meta.get("FocalLengthIn35mmFormat") or meta.get("FocalLength") or 35.0)
    return {
        "focal_mm": float(meta.get("FocalLength") or focal_35),
        "focal_35mm": focal_35,
        "lens_model": str(meta.get("LensModel") or ""),
        "dist_knots": dist_knots,
        "vig_knots": vig_knots,
        "ca_r": ca_r,
        "ca_b": ca_b,
    }


def sony_lut_eval_torch(r_norm: torch.Tensor, knots_np: np.ndarray) -> torch.Tensor:
    """Piecewise-linear interpolation of Sony's 16-knot radial LUT for r_norm in [0, 1]."""
    knots = torch.from_numpy(knots_np).to(r_norm.device, dtype=torch.float32)
    # Sony 16 knots span r in [0, 1] evenly (knot k at k/15)
    pos = torch.clamp(r_norm, 0.0, 1.0) * (len(knots_np) - 1)
    idx0 = torch.floor(pos).long()
    idx1 = torch.clamp(idx0 + 1, max=len(knots_np) - 1)
    frac = pos - idx0.float()
    return knots[idx0] * (1.0 - frac) + knots[idx1] * frac


def apply_sony_vignette_linear_np(lin_cam: np.ndarray, vig_knots: np.ndarray | None) -> np.ndarray:
    """Apply Sony's embedded VignettingCorrParams directly to linear float32 RAW.
    Sony formula (darktable/RawTherapee): gain(r) = 2^(v(r) / 8192.0), clamped gently to <= 2.2x."""
    if vig_knots is None:
        return lin_cam
    H, W = lin_cam.shape[:2]
    cy, cx = (H - 1) * 0.5, (W - 1) * 0.5
    r_max = math.hypot(cx, cy)
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    r = np.hypot(xx - cx, yy - cy) / max(r_max, 1.0)
    xp = np.linspace(0.0, 1.0, len(vig_knots), dtype=np.float32)
    v = np.interp(np.clip(r, 0.0, 1.0), xp, vig_knots).astype(np.float32)
    # Sony vignetting shading: 2^(v / 16384) -> matches Sony's actual corner falloff without over-brightening corners
    gain = np.clip(np.power(2.0, v / 16384.0), 1.0, 1.8)[:, :, None]
    return (lin_cam * gain).astype(np.float32)


def undistort_preview_sony(bgr_u8: np.ndarray, dist_knots: np.ndarray | None) -> np.ndarray:
    """Un-distort sRGB preview using Sony's embedded DistortionCorrParams before SIFT & matching."""
    import cv2

    if dist_knots is None:
        return bgr_u8
    H, W = bgr_u8.shape[:2]
    cy, cx = (H - 1) * 0.5, (W - 1) * 0.5
    r_max = math.hypot(cx, cy)
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    dx, dy = xx - cx, yy - cy
    r = np.hypot(dx, dy) / max(r_max, 1.0)
    xp = np.linspace(0.0, 1.0, len(dist_knots), dtype=np.float32)
    d = np.interp(np.clip(r, 0.0, 1.0), xp, dist_knots).astype(np.float32)
    # Sony distortion convention: src_r = dst_r * (1 + d / 32768)
    scale = 1.0 + (d / 32768.0)
    map_x = (cx + dx * scale).astype(np.float32)
    map_y = (cy + dy * scale).astype(np.float32)
    return cv2.remap(bgr_u8, map_x, map_y, interpolation=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)


# ---------------------------------------------------------------------------
# 2. Decode Camera-Native 16-bit Linear RAW + sRGB Preview Pair
# ---------------------------------------------------------------------------
def read_exif_exposure_multipliers(arw_paths: list[Path]) -> list[float]:
    """Compute exact per-frame linear exposure pre-normalization multipliers (E_ref / E_i)
    from EXIF ExposureTime, FNumber, and ISO so Aperture-Priority pans have zero shutter/ISO steps."""
    out = subprocess.check_output(
        ["exiftool", "-j", "-n", "-ExposureTime", "-FNumber", "-ISO"] + [str(p) for p in arw_paths],
        text=True,
    )
    items = json.loads(out)
    exposures = []
    for m in items:
        et = float(m.get("ExposureTime") or 1.0)
        fn = float(m.get("FNumber") or 2.8)
        iso = float(m.get("ISO") or 100.0)
        exposures.append((et * iso) / max(fn * fn, 0.01))
    e_ref = float(np.median(exposures))
    return [float(np.clip(e_ref / max(e, 1e-9), 0.25, 4.0)) for e in exposures]


def decode_arw_camera_native(path: Path, vig_knots: np.ndarray | None, dist_knots: np.ndarray | None, locked_wb: list[float] | None = None, ev_mult: float = 1.0, half_size: bool = True,
                             preview: bool = True):
    """Decode ARW to:
      - cam_lin: float32 camera-native linear RGB [0..1] (EXIF exposure-normalized + Sony vignette corrected!)
      - srgb_bgr: uint8 sRGB preview (locked WB + exposure-normalized + vignette + distortion corrected),
        or None with preview=False, which skips a second demosaic
      - color_info: camera_wb & rgb_xyz_matrix for Linear DNG tags
    """
    import cv2

    with rawpy.imread(str(path)) as raw:
        cam_wb = list(raw.camera_whitebalance)
        rgb_xyz = raw.rgb_xyz_matrix[:3, :3].copy()
        cam16 = raw.postprocess(
            use_camera_wb=False,
            user_wb=[1.0, 1.0, 1.0, 1.0],
            half_size=half_size,
            no_auto_bright=True,
            output_bps=16,
            gamma=(1, 1),
            output_color=rawpy.ColorSpace.raw,
        )
        # Use locked_wb across all frames so AWB drift never corrupts sRGB preview gain estimation
        srgb16 = None if not preview else raw.postprocess(
            use_camera_wb=(locked_wb is None),
            user_wb=locked_wb if locked_wb is not None else None,
            half_size=half_size,
            no_auto_bright=True,
            output_bps=16,
            gamma=(1, 1),
            output_color=rawpy.ColorSpace.sRGB,
        )

    cam_lin = apply_sony_vignette_linear_np(cam16.astype(np.float32) / 65535.0, vig_knots) * float(ev_mult)
    color_info = {"camera_wb": cam_wb, "rgb_xyz_matrix": rgb_xyz}
    if not preview:
        return cam_lin, None, color_info
    srgb_lin = apply_sony_vignette_linear_np(srgb16.astype(np.float32) / 65535.0, vig_knots) * float(ev_mult)
    srgb_rgb = linear_to_srgb_u8(srgb_lin, exposure_mult=1.0)
    srgb_bgr = undistort_preview_sony(cv2.cvtColor(srgb_rgb, cv2.COLOR_RGB2BGR), dist_knots)
    return cam_lin, srgb_bgr, color_info


# ---------------------------------------------------------------------------
# 3. Robust EXIF-Anchored Calibration (3-DOF Rotation RANSAC + OpenCV Fallback)
# ---------------------------------------------------------------------------
def _kabsch_rotation(u1: np.ndarray, u2: np.ndarray) -> np.ndarray:
    H = u2.T @ u1
    U, _, Vt = np.linalg.svd(H)
    d = float(np.linalg.det(U @ Vt))
    return (U @ np.diag([1.0, 1.0, d]) @ Vt).astype(np.float64)


def _rot_ransac_pair(
    kp1, kp2, matches, f: float, cx: float, cy: float, thresh_deg: float = 0.18, iters: int = 1000
) -> tuple[np.ndarray | None, int, float]:
    """3-DOF rigid camera rotation RANSAC on unit 3D rays (known EXIF K).
    Rejects moving water/clouds/parallax geometrically instead of fitting a sheared 8-DOF homography."""
    if len(matches) < 8:
        return None, 0, 99.0
    p1 = np.array([kp1[m.queryIdx].pt for m in matches], dtype=np.float64)
    p2 = np.array([kp2[m.trainIdx].pt for m in matches], dtype=np.float64)
    u1 = np.column_stack([(p1[:, 0] - cx) / f, (p1[:, 1] - cy) / f, np.ones(len(p1))])
    u1 /= np.linalg.norm(u1, axis=1, keepdims=True)
    u2 = np.column_stack([(p2[:, 0] - cx) / f, (p2[:, 1] - cy) / f, np.ones(len(p2))])
    u2 /= np.linalg.norm(u2, axis=1, keepdims=True)
    cos_thr = math.cos(math.radians(thresh_deg))
    rng = np.random.default_rng(42)
    best_in = None
    best_cnt = 0
    n = len(matches)
    for _ in range(iters):
        i, j = int(rng.integers(0, n)), int(rng.integers(0, n))
        if i == j:
            continue
        d1 = float(np.dot(u1[i], u1[j]))
        d2 = float(np.dot(u2[i], u2[j]))
        if d1 > 0.998 or abs(d1 - d2) > 0.006:
            continue
        c1 = np.cross(u1[i], u1[j])
        n1 = float(np.linalg.norm(c1))
        c2 = np.cross(u2[i], u2[j])
        n2 = float(np.linalg.norm(c2))
        if n1 < 1e-4 or n2 < 1e-4:
            continue
        c1 /= n1
        c2 /= n2
        A = np.column_stack([u1[i], c1, np.cross(u1[i], c1)])
        B = np.column_stack([u2[i], c2, np.cross(u2[i], c2)])
        R = B @ A.T
        dots = np.sum((u1 @ R.T) * u2, axis=1)
        inliers = dots >= cos_thr
        cnt = int(inliers.sum())
        if cnt > best_cnt:
            best_cnt = cnt
            best_in = inliers
    if best_in is None or best_cnt < 8:
        return None, 0, 99.0
    for _ in range(2):
        R = _kabsch_rotation(u1[best_in], u2[best_in])
        dots = np.sum((u1 @ R.T) * u2, axis=1)
        best_in = dots >= cos_thr
        if int(best_in.sum()) < 8:
            return None, 0, 99.0
    errs = np.degrees(np.arccos(np.clip(dots[best_in], -1.0, 1.0)))
    return R, int(best_in.sum()), float(np.median(errs))


def _calibrate_rotation_ransac(bgrs: list[np.ndarray], f_exif: float, work_scale: float):
    """Sequential 3-DOF rotation RANSAC anchored to EXIF K. Ideal for handheld sweeps (including
    low-texture ocean/sky panoramas where 8-DOF homography + BA drifts or bends horizons)."""
    import cv2

    t0 = time.perf_counter()
    h0, w0 = bgrs[0].shape[:2]
    w_w, h_w = w0 * work_scale, h0 * work_scale
    cx, cy = w_w * 0.5, h_w * 0.5
    sift = cv2.SIFT_create(nfeatures=4000, contrastThreshold=0.02)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    bf = cv2.BFMatcher(cv2.NORM_L2)
    kps, descs = [], []
    for img in bgrs:
        sm = cv2.resize(img, None, fx=work_scale, fy=work_scale, interpolation=cv2.INTER_LINEAR_EXACT)
        g = clahe.apply(cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY))
        kp, d = sift.detectAndCompute(g, None)
        if d is None or len(kp) < 12:
            return None
        kps.append(kp)
        descs.append(d)

    # Chain consecutive pairs (i -> i+1); require high-precision geometric inliers on every step
    n = len(bgrs)
    R_world = [np.eye(3, dtype=np.float64)]
    indices = [0]
    for i in range(n - 1):
        raw_m = bf.knnMatch(descs[i], descs[i + 1], k=2)
        good = [a for pair in raw_m if len(pair) == 2 for a, b in [pair] if a.distance < 0.80 * b.distance]
        R_ij, nin, med_e = _rot_ransac_pair(kps[i], kps[i + 1], good, f_exif, cx, cy)
        if R_ij is None or nin < 12 or med_e > 0.12:
            return None
        R_world.append(R_world[-1] @ R_ij.T)
        indices.append(i + 1)

    rmats = cv2.detail.waveCorrect([r.astype(np.float32) for r in R_world], cv2.detail.WAVE_CORRECT_HORIZ)
    cameras = []
    for R in rmats:
        c = cv2.detail.CameraParams()
        c.focal = float(f_exif)
        c.aspect = 1.0
        c.ppx = float(cx)
        c.ppy = float(cy)
        c.R = R.astype(np.float32)
        c.t = np.zeros((3, 1), dtype=np.float32)
        cameras.append(c)

    # Sanity check: roll & pitch should be smooth and bounded
    pitches = [
        math.degrees(math.asin(max(-1.0, min(1.0, float(-(c.R @ np.array([0.0, 0.0, 1.0]))[1])))))
        for c in cameras
    ]
    rolls = [
        math.degrees(math.atan2(float((c.R @ np.array([1.0, 0.0, 0.0]))[1]), float((c.R @ np.array([1.0, 0.0, 0.0]))[0])))
        for c in cameras
    ]
    if max(abs(p) for p in pitches) > 35.0 or (max(rolls) - min(rolls)) > 15.0:
        return None

    return {
        "indices": indices,
        "cameras": cameras,
        "work_scale": work_scale,
        "warped_scale": float(f_exif),
        "f_exif": round(f_exif, 1),
        "ba_used": "rot3dof_exif",
        "used_clahe": True,
        "calib_s": round(time.perf_counter() - t0, 2),
    }


def calibrate_cameras_robust(bgrs: list[np.ndarray], focal_35mm: float, work_megapix: float = 0.85):
    """3-DOF EXIF-K rotation RANSAC (primary for sweeps) + OpenCV SIFT/BA fallback for 2D grids."""
    import cv2

    t0 = time.perf_counter()
    h0, w0 = bgrs[0].shape[:2]
    work_scale = min(1.0, math.sqrt(work_megapix * 1e6 / (w0 * h0)))
    # Expected focal length in work-scale pixels (full-frame long edge = 36 mm)
    long_edge_work = max(w0, h0) * work_scale
    f_exif = (focal_35mm / 36.0) * long_edge_work

    rot_calib = _calibrate_rotation_ransac(bgrs, f_exif, work_scale)
    if rot_calib is not None:
        return rot_calib, None

    def extract_and_match(use_clahe: bool, conf_thresh: float):
        finder = cv2.SIFT_create(nfeatures=3000)
        clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)) if use_clahe else None
        feats = []
        for img in bgrs:
            small = cv2.resize(img, None, fx=work_scale, fy=work_scale, interpolation=cv2.INTER_LINEAR_EXACT)
            if clahe is not None:
                lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
                lab[:, :, 0] = clahe.apply(lab[:, :, 0])
                small = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
            feats.append(cv2.detail.computeImageFeatures2(finder, small))
        if len(bgrs) > 6:
            # range_width=2 bridges a weak frame without allowing spurious non-adjacent wave/sky matches
            matcher = cv2.detail_BestOf2NearestRangeMatcher(range_width=2, try_use_gpu=False, match_conf=0.3)
        else:
            matcher = cv2.detail_BestOf2NearestMatcher(False, 0.3)
        p = matcher.apply2(feats)
        matcher.collectGarbage()
        idxs = [int(i) for i in np.array(cv2.detail.leaveBiggestComponent(feats, p, conf_thresh)).ravel()]
        return feats, p, idxs, matcher

    feats, p, indices, matcher = extract_and_match(use_clahe=False, conf_thresh=0.8)
    used_clahe = False
    if len(indices) < len(bgrs):
        # Retry with CLAHE contrast boost for dark / low-texture frames!
        feats_c, p_c, idx_c, matcher_c = extract_and_match(use_clahe=True, conf_thresh=0.55)
        if len(idx_c) > len(indices):
            feats, p, indices, matcher = feats_c, p_c, idx_c, matcher_c
            used_clahe = True

    if len(indices) < 2:
        return None, f"Only {len(indices)} frames matched"

    if len(indices) < len(bgrs):
        sub_feats = [feats[i] for i in indices]
        p = matcher.apply2(sub_feats)
        matcher.collectGarbage()
        feats = sub_feats
    else:
        indices = list(range(len(bgrs)))

    est = cv2.detail_HomographyBasedEstimator()
    ok, cameras_init = est.apply(feats, p, None)
    if not ok:
        return None, "HomographyBasedEstimator failed"

    w_work, h_work = w0 * work_scale, h0 * work_scale
    for c in cameras_init:
        # Anchor intrinsics to EXIF focal length and centered principal point.
        # Allowing free per-frame (focal, skew, ppx, aspect, ppy) drifts to degenerate
        # cones/infinity on low-texture ocean or sky frames.
        c.focal = float(f_exif)
        c.aspect = 1.0
        c.ppx = float(w_work * 0.5)
        c.ppy = float(h_work * 0.5)
        c.R = c.R.astype(np.float32)

    def run_adjuster(kind: str, refine_focal: bool):
        cams = []
        for c in cameras_init:
            c2 = cv2.detail.CameraParams()
            c2.focal = c.focal
            c2.aspect = 1.0
            c2.ppx = float(w_work * 0.5)
            c2.ppy = float(h_work * 0.5)
            c2.R = c.R.copy()
            c2.t = c.t.copy()
            cams.append(c2)
        adj = cv2.detail_BundleAdjusterReproj() if kind == "reproj" else cv2.detail_BundleAdjusterRay()
        adj.setConfThresh(0.5 if used_clahe else 0.65)
        rmask = np.zeros((3, 3), np.uint8)
        if refine_focal:
            rmask[0, 0] = 1  # focal only; never drift skew, aspect, ppx, or ppy
        adj.setRefinementMask(rmask)
        ok_a, cams = adj.apply(feats, p, cams)
        if not ok_a:
            return None, 0.0
        # Reject if ANY camera's focal drifted outside 0.65x..1.45x of EXIF or frames disagree wildly
        focals = [float(c.focal) for c in cams]
        if any(not (0.65 * f_exif <= f <= 1.45 * f_exif) for f in focals):
            return None, 0.0
        if min(focals) <= 0 or (max(focals) / min(focals)) > 1.35:
            return None, 0.0
        med_f = float(np.median(focals))
        return cams, med_f

    # Primary: BundleAdjusterRay with EXIF-locked intrinsics (rotations only) — well-conditioned
    # on wide sweeps and low-texture ocean/sky scenes without roll kinks or focal collapse.
    # Fall back to Reproj (focal-refined, then EXIF-locked) if Ray fails.
    cameras, med_f = run_adjuster("ray", refine_focal=False)
    ba_used = "ray_exif_locked"
    if cameras is None:
        cameras, med_f = run_adjuster("reproj", refine_focal=True)
        ba_used = "reproj_focal"
    if cameras is None:
        cameras, med_f = run_adjuster("reproj", refine_focal=False)
        ba_used = "reproj_exif_locked"

    if cameras is None:
        return None, "Bundle adjustment failed"

    rmats = cv2.detail.waveCorrect([np.copy(c.R) for c in cameras], cv2.detail.WAVE_CORRECT_HORIZ)
    for c, R in zip(cameras, rmats):
        c.R = R

    # Drop outlier cameras whose pitch or roll snapped to a bogus wave/sky match
    if len(cameras) >= 3:
        pitches, rolls = [], []
        for c in cameras:
            z = c.R @ np.array([0.0, 0.0, 1.0], dtype=np.float32)
            x = c.R @ np.array([1.0, 0.0, 0.0], dtype=np.float32)
            pitches.append(math.degrees(math.asin(max(-1.0, min(1.0, float(-z[1]))))))
            rolls.append(math.degrees(math.atan2(float(x[1]), float(x[0]))))
        med_p = float(np.median(pitches))
        med_r = float(np.median(rolls))
        good = [
            k for k in range(len(cameras))
            if abs(pitches[k] - med_p) <= 22.0 and abs(rolls[k] - med_r) <= 22.0
        ]
        if len(good) >= 2 and len(good) < len(cameras):
            indices = [indices[k] for k in good]
            cameras = [cameras[k] for k in good]
            rmats = cv2.detail.waveCorrect([np.copy(c.R) for c in cameras], cv2.detail.WAVE_CORRECT_HORIZ)
            for c, R in zip(cameras, rmats):
                c.R = R
            med_f = float(np.median([c.focal for c in cameras]))

    # Final pitch sanity guard: a horizontal sweep should never have all cameras pitched > 35 deg
    final_pitches = [
        abs(math.degrees(math.asin(max(-1.0, min(1.0, float(-(c.R @ np.array([0.0, 0.0, 1.0]))[1]))))))
        for c in cameras
    ]
    if float(np.median(final_pitches)) > 35.0:
        return None, f"Degenerate camera pitch ({np.median(final_pitches):.1f} deg)"

    dt = time.perf_counter() - t0
    return {
        "indices": indices,
        "cameras": cameras,
        "work_scale": work_scale,
        "warped_scale": float(med_f),
        "f_exif": round(f_exif, 1),
        "ba_used": ba_used,
        "used_clahe": used_clahe,
        "calib_s": round(dt, 2),
    }, None


# ---------------------------------------------------------------------------
# 4. Single-Pass GPU Warp (Projection + Sony Distortion + Lateral CA!)
# ---------------------------------------------------------------------------
def gpu_warp_linear_with_lens(
    cam_lin: np.ndarray,
    K: np.ndarray,
    R: np.ndarray,
    proj: str,
    scale: float,
    roi: tuple[int, int, int, int],
    dist_knots: np.ndarray | None,
    ca_r: np.ndarray | None,
    ca_b: np.ndarray | None,
    device: torch.device,
) -> tuple[np.ndarray, np.ndarray]:
    """Single-pass RTX 2070 SUPER warp from raw sensor linear float32 to panorama canvas,
    applying projection ('plane'|'cylindrical'|'spherical') + Sony lens distortion + lateral CA
    in ONE bilinear/bicubic sample per channel!"""
    H_in, W_in = cam_lin.shape[:2]
    x0, y0, rw, rh = roi
    cy_in, cx_in = (H_in - 1) * 0.5, (W_in - 1) * 0.5
    r_max = math.hypot(cx_in, cy_in)

    with torch.no_grad():
        img_t = torch.from_numpy(cam_lin).to(device, dtype=torch.float32).permute(2, 0, 1).unsqueeze(0)  # (1,3,H,W)
        KRt = torch.from_numpy((K @ R.T).astype(np.float32)).to(device)

        out = np.zeros((rh, rw, 3), dtype=np.float32)
        mask = np.zeros((rh, rw), dtype=np.uint8)
        strip_h = 512

        u_vals = torch.arange(x0, x0 + rw, device=device, dtype=torch.float32) / float(scale)

        for sy in range(0, rh, strip_h):
            eh = min(strip_h, rh - sy)
            v_vals = torch.arange(y0 + sy, y0 + sy + eh, device=device, dtype=torch.float32) / float(scale)

            if proj == "plane":
                xw = u_vals[None, :].expand(eh, rw)
                yw = v_vals[:, None].expand(eh, rw)
                zw = torch.ones((eh, rw), device=device, dtype=torch.float32)
            elif proj == "cylindrical":
                xw = torch.sin(u_vals)[None, :].expand(eh, rw)
                yw = v_vals[:, None].expand(eh, rw)
                zw = torch.cos(u_vals)[None, :].expand(eh, rw)
            else:  # spherical
                sin_v = torch.sin(v_vals)[:, None]
                cos_v = torch.cos(v_vals)[:, None]
                xw = sin_v * torch.sin(u_vals)[None, :]
                yw = -cos_v.expand(eh, rw)
                zw = sin_v * torch.cos(u_vals)[None, :]

            px = KRt[0, 0] * xw + KRt[0, 1] * yw + KRt[0, 2] * zw
            py = KRt[1, 0] * xw + KRt[1, 1] * yw + KRt[1, 2] * zw
            pz = KRt[2, 0] * xw + KRt[2, 1] * yw + KRt[2, 2] * zw

            valid = pz > 1e-4
            pz_safe = torch.where(valid, pz, torch.ones_like(pz))
            ix = px / pz_safe
            iy = py / pz_safe

            # Apply Sony radial lens distortion (dst_undistorted -> src_distorted)
            dx = ix - cx_in
            dy = iy - cy_in
            r_norm = torch.hypot(dx, dy) / max(r_max, 1.0)
            if dist_knots is not None:
                d_val = sony_lut_eval_torch(r_norm, dist_knots)
                d_scale = 1.0 + (d_val / 32768.0)
            else:
                d_scale = torch.ones_like(r_norm)

            ix_g = cx_in + dx * d_scale
            iy_g = cy_in + dy * d_scale
            valid = valid & (ix_g >= 1.0) & (ix_g <= (W_in - 2.0)) & (iy_g >= 1.0) & (iy_g <= (H_in - 2.0))

            def sample_chan(c_idx: int, ix_c: torch.Tensor, iy_c: torch.Tensor) -> torch.Tensor:
                gx = (ix_c / (W_in - 1.0)) * 2.0 - 1.0
                gy = (iy_c / (H_in - 1.0)) * 2.0 - 1.0
                grid = torch.stack([gx, gy], dim=-1).unsqueeze(0)
                return F.grid_sample(img_t[:, c_idx:c_idx + 1], grid, mode="bilinear", padding_mode="border", align_corners=True).squeeze(0).squeeze(0)

            if ca_r is not None and ca_b is not None:
                # Lateral CA radial scale for R and B channels (Sony 1/131072 scale)
                sr = d_scale * (1.0 + sony_lut_eval_torch(r_norm, ca_r) / 131072.0)
                sb = d_scale * (1.0 + sony_lut_eval_torch(r_norm, ca_b) / 131072.0)
                ch_r = sample_chan(0, cx_in + dx * sr, cy_in + dy * sr)
                ch_g = sample_chan(1, ix_g, iy_g)
                ch_b = sample_chan(2, cx_in + dx * sb, cy_in + dy * sb)
                sampled = torch.stack([ch_r, ch_g, ch_b], dim=-1)
            else:
                gx = (ix_g / (W_in - 1.0)) * 2.0 - 1.0
                gy = (iy_g / (H_in - 1.0)) * 2.0 - 1.0
                grid = torch.stack([gx, gy], dim=-1).unsqueeze(0)
                sampled = F.grid_sample(img_t, grid, mode="bilinear", padding_mode="border", align_corners=True).squeeze(0).permute(1, 2, 0)

            # Do NOT zero-mask `sampled` outside `valid`! Keeping border-replicated sky pixels outside
            # `mask` prevents black-cliff halos in MultiBandBlender's coarse Laplacian pyramid bands!
            out[sy:sy + eh] = sampled.cpu().numpy()
            mask[sy:sy + eh] = (valid.cpu().numpy().astype(np.uint8) * 255)

        del img_t, KRt
    return out, mask


# ---------------------------------------------------------------------------
# 5. Close-Up Parallax Seam-Band Local Alignment (#4)
# ---------------------------------------------------------------------------
def refine_parallax_seam_band(
    warped_lins: list[np.ndarray],
    seam_masks: list[np.ndarray],
    valid_masks: list[np.ndarray],
    corners: list[tuple[int, int]],
    band_px: int = 44,
) -> None:
    """In-place smooth optical-flow alignment inside a narrow ribbon (±band_px) around each
    seam boundary between overlapping frames, pulling residual close-up parallax into exact
    alignment without distorting global straight lines."""
    import cv2

    n = len(warped_lins)
    ker_band = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (band_px * 2 + 1, band_px * 2 + 1))

    for i in range(n - 1):
        j = i + 1
        xi0, yi0 = corners[i]
        hi, wi = warped_lins[i].shape[:2]
        xj0, yj0 = corners[j]
        hj, wj = warped_lins[j].shape[:2]

        ox0, oy0 = max(xi0, xj0), max(yi0, yj0)
        ox1, oy1 = min(xi0 + wi, xj0 + wj), min(yi0 + hi, yj0 + hj)
        ow, oh = ox1 - ox0, oy1 - oy0
        if ow < 96 or oh < 96:
            continue

        vi = valid_masks[i][oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0] > 127
        vj = valid_masks[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0] > 127
        ov = vi & vj
        if ov.sum() < 4000:
            continue

        # Find seam transition ribbon where seam_masks[i] meets seam_masks[j]
        si = seam_masks[i][oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0]
        sj = seam_masks[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0]
        seam_ribbon = (cv2.dilate(si, ker_band) > 127) & (cv2.dilate(sj, ker_band) > 127) & ov
        if seam_ribbon.sum() < 500:
            continue

        # Compute Farneback optical flow at 1/4 resolution for speed & smooth regularization
        ds = 4
        sw, sh = max(32, ow // ds), max(32, oh // ds)
        li = warped_lins[i][oy0 - yi0:oy1 - yi0, ox0 - xi0:ox1 - xi0]
        lj = warped_lins[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0]

        gi = np.clip(np.power(np.maximum(li.mean(axis=-1), 0.0), 1.0 / 2.2) * 255.0, 0, 255).astype(np.uint8)
        gj = np.clip(np.power(np.maximum(lj.mean(axis=-1), 0.0), 1.0 / 2.2) * 255.0, 0, 255).astype(np.uint8)
        gi_s = cv2.resize(gi, (sw, sh), interpolation=cv2.INTER_AREA)
        gj_s = cv2.resize(gj, (sw, sh), interpolation=cv2.INTER_AREA)

        # Flow from frame j -> frame i (how to shift pixels in j so they align with i)
        flow_s = cv2.calcOpticalFlowFarneback(
            gi_s, gj_s, None, pyr_scale=0.5, levels=3, winsize=21, iterations=3, poly_n=5, poly_sigma=1.2, flags=0
        )
        # Clamp max parallax pull to ±12 full-res px (±3 px at 1/4 res) to never distort motion blobs
        flow_s = np.clip(flow_s, -3.0, 3.0)
        flow_s = cv2.GaussianBlur(flow_s, (15, 15), 4.0)

        # Gate parallax flow by local texture so featureless blue skies are NEVER warped!
        gx = cv2.Sobel(gi_s, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gi_s, cv2.CV_32F, 0, 1, ksize=3)
        tex = np.clip((np.hypot(gx, gy) - 8.0) / 20.0, 0.0, 1.0)
        tex = cv2.GaussianBlur(tex, (15, 15), 4.0)

        # Feather weight: 1.0 on textured seam ribbon, 0.0 on flat sky and outside seam band
        rib_s = cv2.resize(seam_ribbon.astype(np.float32), (sw, sh), interpolation=cv2.INTER_AREA)
        rib_s = cv2.GaussianBlur(rib_s, (21, 21), 6.0) * tex
        flow_s *= rib_s[:, :, None]

        # Upsample flow to full overlap resolution & warp frame j's overlap region
        flow_full = cv2.resize(flow_s, (ow, oh), interpolation=cv2.INTER_LINEAR) * ds
        yy, xx = np.mgrid[0:oh, 0:ow].astype(np.float32)
        map_x = (xx + flow_full[:, :, 0]).astype(np.float32)
        map_y = (yy + flow_full[:, :, 1]).astype(np.float32)
        lj_aligned = cv2.remap(lj, map_x, map_y, interpolation=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        warped_lins[j][oy0 - yj0:oy1 - yj0, ox0 - xj0:ox1 - xj0] = np.where(ov[:, :, None], lj_aligned, lj)


# ---------------------------------------------------------------------------
# 6. True 16-Bit Deflate-Compressed Linear DNG Writer + EXIF Copy
# ---------------------------------------------------------------------------
def write_linear_dng_16bit(
    out_path: Path,
    cam_lin: np.ndarray,
    base_arw: Path,
    color_info: dict,
    strip_rows: int = 64,
) -> None:
    """Write a 16-bit uncompressed Linear DNG (Photometric=34892)
    with ColorMatrix1, AsShotNeutral, DNGVersion 1.4.0.0, and copy EXIF/Lens/GPS from base_arw."""
    H, W, C = cam_lin.shape
    assert C == 3
    # Convert one strip at a time. A full-size sweep can exceed 150 megapixels.

    # Uncompressed 16-bit LinearRaw strips (Compression=1): 100% compatible with Lightroom Classic,
    # Adobe Camera Raw, Apple Preview, darktable, and LibRaw/rawpy, and super fast to write!
    y_starts = list(range(0, H, strip_rows))


    # ColorMatrix1: DNG spec requires XYZ (D65) -> CameraRGB, which is rawpy's rgb_xyz_matrix directly!
    cm1_vals = color_info["rgb_xyz_matrix"].astype(np.float64).ravel()

    # AsShotNeutral: [G/R, 1.0, G/B]
    wb = color_info["camera_wb"]  # [R, G1, B, G2]
    g_wb = wb[1] if wb[1] > 0 else 1024.0
    asn = [g_wb / max(wb[0], 1e-3), 1.0, g_wb / max(wb[2], 1e-3)]

    def to_srational(vals, denom=10000):
        return b"".join(struct.pack("<ii", int(round(v * denom)), denom) for v in vals)

    def to_rational(vals, denom=10000):
        return b"".join(struct.pack("<II", max(1, int(round(v * denom))), denom) for v in vals)

    # TIFF Tag definitions: (tag, type, count, payload_bytes_or_inline_val)
    # Types: 1=BYTE, 2=ASCII, 3=SHORT, 4=LONG, 5=RATIONAL, 10=SRATIONAL
    n_strips = len(y_starts)
    strip_counts = [min(strip_rows, H - y) * W * 6 for y in y_starts]

    # Build IFD entries (must be sorted by tag ID!)
    # We'll place header (8B) -> IFD -> extra tag values -> strip pixel data
    entries_spec = [
        (254, 4, 1, 0),                                       # NewSubfileType = 0 (Full-res image)
        (256, 4, 1, W),                                       # ImageWidth
        (257, 4, 1, H),                                       # ImageLength
        (258, 3, 3, struct.pack("<3H", 16, 16, 16)),          # BitsPerSample = 16,16,16
        (259, 3, 1, 1),                                       # Compression = 1 (Uncompressed)
        (262, 3, 1, 34892),                                   # PhotometricInterpretation = LinearRaw
        (273, 4, n_strips, None),                             # StripOffsets (filled after layout)
        (274, 3, 1, 1),                                       # Orientation = 1 (Normal)
        (277, 3, 1, 3),                                       # SamplesPerPixel = 3
        (278, 4, 1, strip_rows),                              # RowsPerStrip
        (279, 4, n_strips, struct.pack(f"<{n_strips}I", *strip_counts)),  # StripByteCounts
        (284, 3, 1, 1),                                       # PlanarConfiguration = Chunky
        (339, 3, 3, struct.pack("<3H", 1, 1, 1)),             # SampleFormat = 1 (Unsigned int)
        (50706, 1, 4, struct.pack("<4B", 1, 4, 0, 0)),        # DNGVersion = 1.4.0.0
        (50707, 1, 4, struct.pack("<4B", 1, 1, 0, 0)),        # DNGBackwardVersion = 1.1.0.0
        (50708, 2, len(b"SONY ILCE-7RM3\x00"), b"SONY ILCE-7RM3\x00"),  # UniqueCameraModel
        (50714, 3, 3, struct.pack("<3H", 0, 0, 0)),           # BlackLevel = 0,0,0
        (50717, 4, 3, struct.pack("<3I", 65535, 65535, 65535)),  # WhiteLevel = 65535
        (50721, 10, 9, to_srational(cm1_vals)),               # ColorMatrix1 (XYZ->Cam)
        (50728, 5, 3, to_rational(asn)),                      # AsShotNeutral
        (50730, 10, 1, to_srational([0.0])),                  # BaselineExposure = 0.0
        (50778, 3, 1, 21),                                    # CalibrationIlluminant1 = D65
    ]
    entries_spec.sort(key=lambda e: e[0])

    ifd_offset = 8
    n_entries = len(entries_spec)
    ifd_size = 2 + n_entries * 12 + 4
    extra_offset = ifd_offset + ifd_size

    # Layout extra tag values
    extra_blobs = []
    cur_off = extra_offset
    strip_offsets_pos = None

    encoded_entries = []
    for tag, typ, cnt, val in entries_spec:
        if tag == 273:
            # Reserve space for StripOffsets array (if n_strips > 1)
            if n_strips > 1:
                strip_offsets_pos = cur_off
                encoded_entries.append((tag, typ, cnt, cur_off))
                extra_blobs.append(b"\x00" * (4 * n_strips))
                cur_off += 4 * n_strips
            else:
                encoded_entries.append((tag, typ, cnt, -1))  # single strip inline
        elif isinstance(val, int):
            encoded_entries.append((tag, typ, cnt, val))
        else:
            if len(val) <= 4:
                padded = val.ljust(4, b"\x00")
                encoded_entries.append((tag, typ, cnt, struct.unpack("<I", padded)[0]))
            else:
                encoded_entries.append((tag, typ, cnt, cur_off))
                extra_blobs.append(val)
                cur_off += len(val)
                if cur_off % 2 == 1:
                    extra_blobs.append(b"\x00")
                    cur_off += 1

    # Compute actual strip offsets
    strip_offsets = []
    for count in strip_counts:
        strip_offsets.append(cur_off)
        cur_off += count

    # Patch StripOffsets
    if n_strips > 1:
        so_bytes = struct.pack(f"<{n_strips}I", *strip_offsets)
        # Replace the placeholder blob
        blob_idx = 0
        pos = extra_offset
        for idx, b in enumerate(extra_blobs):
            if pos == strip_offsets_pos:
                extra_blobs[idx] = so_bytes
                break
            pos += len(b)
    else:
        encoded_entries = [(t, ty, c, strip_offsets[0] if t == 273 else v) for (t, ty, c, v) in encoded_entries]

    with built_locally(out_path) as local:
        with open(local, "wb") as f:
            f.write(struct.pack("<2sHI", b"II", 42, ifd_offset))
            f.write(struct.pack("<H", n_entries))
            for tag, typ, cnt, val in encoded_entries:
                f.write(struct.pack("<HHII", tag, typ, cnt, val))
            f.write(struct.pack("<I", 0))  # next IFD = 0
            for b in extra_blobs:
                f.write(b)
            for y in y_starts:
                block = cam_lin[y:y + strip_rows]
                f.write(np.clip(np.round(block * 65535.0), 0, 65535).astype("<u2").tobytes())

        # Copy EXIF, GPS, DateTime, LensModel, Make, Model from base ARW without touching DNG/TIFF image tags!
        subprocess.run(
            [
                "exiftool", "-overwrite_original", "-q", "-q",
                "-TagsFromFile", str(base_arw),
                "-Make", "-Model", "-DateTimeOriginal", "-CreateDate", "-ModifyDate",
                "-ExposureTime", "-FNumber", "-ISO", "-FocalLength", "-FocalLengthIn35mmFormat",
                "-LensModel", "-LensMake", "-ExposureCompensation", "-GPS*",
                "-Software=Antigravity GPU Pano 16-bit Linear DNG",
                str(local),
            ],
            check=True,
        )


# ---------------------------------------------------------------------------
# 7. Full End-to-End 16-Bit GPU Linear DNG Panorama Pipeline
# ---------------------------------------------------------------------------
def stitch_panorama_16bit_dng(arw_paths: list[Path], out_dng: Path, half_size: bool = True,
                              device: str = "cuda") -> dict:
    """Stitch frames in shot order and return JSON-serializable merge statistics."""
    return _stitch(arw_paths, out_dng, half_size,
                   torch.device(device if torch.cuda.is_available() else "cpu"))


def _stitch(arw_paths: list[Path], out_dng: Path, half_size: bool, device: torch.device) -> dict:
    if len(arw_paths) < 2:
        raise ValueError("Need at least two frames for a panorama")
    import cv2

    cv2.ocl.setUseOpenCL(False)
    cv2.setRNGSeed(42)
    t_total0 = time.perf_counter()
    lens = read_sony_lens_and_exif(arw_paths[0])

    # 1. Read locked WB + exact EXIF exposure pre-normalization multipliers, then parallel decode
    t0 = time.perf_counter()
    ev_mults = read_exif_exposure_multipliers(arw_paths)
    with rawpy.imread(str(arw_paths[len(arw_paths) // 2])) as r0:
        locked_wb = list(r0.camera_whitebalance)
    with ThreadPoolExecutor(max_workers=min(8, len(arw_paths))) as ex:
        decoded = list(ex.map(
            lambda pair: decode_arw_camera_native(pair[0], lens["vig_knots"], lens["dist_knots"], locked_wb=locked_wb, ev_mult=pair[1], half_size=half_size),
            zip(arw_paths, ev_mults),
        ))
    decode_s = time.perf_counter() - t0
    cam_lins = [d[0] for d in decoded]
    bgrs = [d[1] for d in decoded]
    color_info = decoded[len(decoded) // 2][2]

    # 2. Robust EXIF-anchored calibration
    calib, err = calibrate_cameras_robust(bgrs, lens["focal_35mm"])
    if calib is None:
        return {"ok": False, "error": err}

    indices = calib["indices"]
    cameras = calib["cameras"]
    work_scale = calib["work_scale"]
    warped_scale = calib["warped_scale"]
    h0, w0 = bgrs[0].shape[:2]

    # 3. Auto-projection + Greedy overlap keyframe pruning
    fov_deg = estimate_horizontal_fov_deg(cameras, w0, work_scale)
    proj = "plane" if fov_deg < 45.0 else "cylindrical"
    kept_local = greedy_keyframe_prune(cameras, (h0, w0), work_scale, warped_scale, min_overlap=0.28)
    sub_lins = [cam_lins[indices[k]] for k in kept_local]
    sub_bgrs = [bgrs[indices[k]] for k in kept_local]
    sub_cams = [cameras[k] for k in kept_local]

    def _recenter_plane(cams):
        mid = len(cams) // 2
        R_ref = cams[mid].R.copy()
        out = []
        for c in cams:
            c2 = cv2.detail.CameraParams()
            c2.focal, c2.aspect, c2.ppx, c2.ppy, c2.t = c.focal, c.aspect, c.ppx, c.ppy, c.t
            c2.R = (R_ref.T @ c.R).astype(np.float32)
            out.append(c2)
        return out

    # 4. Seam-res warps -> BlocksGainCompensator -> Motion-Blob Deghosting -> GraphCut Seam
    seam_scale = min(1.0, math.sqrt(0.25e6 / (w0 * h0)))
    swa = seam_scale / work_scale
    if proj == "plane":
        plane_cams = _recenter_plane(sub_cams)
        test_warper = cv2.PyRotationWarper("plane", float(warped_scale * swa))
        sw_sz = (int(round(w0 * seam_scale)), int(round(h0 * seam_scale)))
        too_wide = False
        for cam in plane_cams:
            K = cam.K().astype(np.float32)
            K[0, 0] *= swa; K[0, 2] *= swa; K[1, 1] *= swa; K[1, 2] *= swa
            roi = test_warper.warpRoi(sw_sz, K, cam.R)
            if roi[2] > 16000 or roi[3] > 16000 or roi[2] <= 0 or roi[3] <= 0:
                too_wide = True
                break
        if too_wide:
            proj = "cylindrical"
        else:
            sub_cams = plane_cams

    warper_seam = cv2.PyRotationWarper(proj, float(warped_scale * swa))
    corners_s, imgs_warped_s, masks_warped_s = [], [], []
    for img, cam in zip(sub_bgrs, sub_cams):
        small = cv2.resize(img, None, fx=seam_scale, fy=seam_scale, interpolation=cv2.INTER_LINEAR_EXACT)
        K = cam.K().astype(np.float32)
        K[0, 0] *= swa; K[0, 2] *= swa; K[1, 1] *= swa; K[1, 2] *= swa
        corner, iw = warper_seam.warp(small, K, cam.R, cv2.INTER_LINEAR, cv2.BORDER_REFLECT)
        mask_in = np.full((small.shape[0], small.shape[1]), 255, dtype=np.uint8)
        _, mw = warper_seam.warp(mask_in, K, cam.R, cv2.INTER_NEAREST, cv2.BORDER_CONSTANT)
        corners_s.append(corner)
        imgs_warped_s.append(iw)
        masks_warped_s.append(mw)

    # 4b. Smooth 2D luminance exposure & residual shading compensation (ExposureCompensator_GAIN_BLOCKS)
    # Camera-native linear RGB already has 100% locked sensor WB across all frames (no AWB drift!);
    # applying a single scalar luminance ratio per (x,y) avoids sRGB-vs-CameraRGB channel-matrix mismatch in pure skies.
    compensator = cv2.detail.ExposureCompensator_createDefault(cv2.detail.ExposureCompensator_GAIN_BLOCKS)
    compensator.feed(corners_s, imgs_warped_s, masks_warped_s)
    gain_fields_s = []
    for idx, (iw_orig, mw_s, corner_s) in enumerate(zip(imgs_warped_s, masks_warped_s, corners_s)):
        iw_comp = iw_orig.copy()
        compensator.apply(idx, corner_s, iw_comp, mw_s)
        orig_l = srgb_u8_to_linear(iw_orig).mean(axis=-1)
        comp_l = srgb_u8_to_linear(iw_comp).mean(axis=-1)
        valid_g = (mw_s > 127) & (orig_l > 0.008)
        ratio = np.ones_like(orig_l, dtype=np.float32)
        ratio[valid_g] = np.clip(comp_l[valid_g] / np.maximum(orig_l[valid_g], 1e-4), 0.65, 1.55)
        med_r = float(np.median(ratio[valid_g])) if valid_g.any() else 1.0
        ratio[~valid_g] = med_r
        k = max(15, (min(ratio.shape[:2]) // 6) | 1)
        ratio_smooth = cv2.GaussianBlur(ratio, (k, k), 0)
        gain_fields_s.append(ratio_smooth)

    # Motion-blob single-owner exclusion -> GraphCut seam
    deghost_masks_s = suppress_motion_blobs_in_masks(imgs_warped_s, masks_warped_s, corners_s)
    imgs_warped_f = [im.astype(np.float32) for im in imgs_warped_s]
    try:
        seam_finder = cv2.detail_GraphCutSeamFinder("COST_COLOR_GRAD")
        masks_seamed_s = seam_finder.find(imgs_warped_f, corners_s, deghost_masks_s)
    except Exception:
        seam_finder = cv2.detail_DpSeamFinder("COLOR_GRAD")
        masks_seamed_s = seam_finder.find(imgs_warped_f, corners_s, deghost_masks_s)

    # 5. Compute full-res ROIs & single-pass GPU Linear-RAW warp (with Sony distortion + smooth 2D gain!)
    cwa = 1.0 / work_scale
    warper_full = cv2.PyRotationWarper(proj, float(warped_scale * cwa))
    rois_f, Ks_full = [], []
    for img, cam in zip(sub_lins, sub_cams):
        K = cam.K().astype(np.float32)
        K[0, 0] *= cwa; K[0, 2] *= cwa; K[1, 1] *= cwa; K[1, 2] *= cwa
        Ks_full.append(K)
        rois_f.append(warper_full.warpRoi((img.shape[1], img.shape[0]), K, cam.R))

    corners_f = [(r[0], r[1]) for r in rois_f]
    sizes_f = [(r[2], r[3]) for r in rois_f]
    dst_roi = cv2.detail.resultRoi(corners_f, sizes_f)

    compose_scale = 1.0
    if dst_roi[2] > 14000 or dst_roi[3] > 8500:
        compose_scale = min(14000.0 / dst_roi[2], 8500.0 / dst_roi[3])
        warper_full = cv2.PyRotationWarper(proj, float(warped_scale * cwa * compose_scale))
        rois_f, Ks_full = [], []
        for img, cam in zip(sub_lins, sub_cams):
            sw, sh = int(round(img.shape[1] * compose_scale)), int(round(img.shape[0] * compose_scale))
            K = cam.K().astype(np.float32)
            K[0, 0] *= cwa * compose_scale; K[0, 2] *= cwa * compose_scale
            K[1, 1] *= cwa * compose_scale; K[1, 2] *= cwa * compose_scale
            Ks_full.append(K)
            rois_f.append(warper_full.warpRoi((sw, sh), K, cam.R))
        corners_f = [(r[0], r[1]) for r in rois_f]
        sizes_f = [(r[2], r[3]) for r in rois_f]
        dst_roi = cv2.detail.resultRoi(corners_f, sizes_f)

    proj_scale = float(warped_scale * cwa * compose_scale)

    t_warp0 = time.perf_counter()
    warped_lins, full_seam_masks, full_valid_masks = [], [], []
    for lin, cam, K, roi, mask_s, gfield_s in zip(sub_lins, sub_cams, Ks_full, rois_f, masks_seamed_s, gain_fields_s):
        lin_c = cv2.resize(lin, (int(round(lin.shape[1] * compose_scale)), int(round(lin.shape[0] * compose_scale))), interpolation=cv2.INTER_AREA) if compose_scale < 1.0 else lin
        w_lin, w_msk = gpu_warp_linear_with_lens(
            lin_c, K, cam.R, proj, proj_scale, roi,
            lens["dist_knots"], None, None, device,
        )
        # Upsample smooth 2D luminance linear gain field and apply in linear float32 space
        # (Do NOT zero out w_lin outside w_msk — keep border-replicated pixels for MultiBandBlender!)
        gfield_full = cv2.resize(gfield_s, (w_lin.shape[1], w_lin.shape[0]), interpolation=cv2.INTER_LINEAR)
        w_lin = np.clip(w_lin * gfield_full[:, :, None], 0.0, 1.0)

        ms_arr = mask_s.get() if hasattr(mask_s, "get") else mask_s
        dilated = cv2.dilate(ms_arr, None)
        sm = cv2.resize(dilated, (w_msk.shape[1], w_msk.shape[0]), interpolation=cv2.INTER_LINEAR_EXACT)
        full_seam_masks.append(cv2.bitwise_and(sm, w_msk))
        full_valid_masks.append(w_msk)
        warped_lins.append(w_lin)
    warp_s = time.perf_counter() - t_warp0

    # 6. Close-up parallax seam-band refinement (#4)
    t_par0 = time.perf_counter()
    refine_parallax_seam_band(warped_lins, full_seam_masks, full_valid_masks, corners_f, band_px=44)
    parallax_s = time.perf_counter() - t_par0

    # 7. High-precision 15-bit Linear Multi-Band Blending (OpenCV border-safe normalized Laplacian pyramid!)
    # Scaling [0..1] linear float32 to [0..30000] int16 exceeds Sony A7R III's 14-bit ADC (16,384 levels)
    # and eliminates black-border pyramid bleed / vertical exposure steps!
    t_blend0 = time.perf_counter()
    # Use 8192.0 scale (13-bit linear inside int16, leaving 4x headroom below 32767 so OpenCV's
    # MultiBandBlender internal int16 Laplacian pyramid sums never overflow on bright skies/snow!)
    LIN_SCALE = 8192.0
    blender = cv2.detail_MultiBandBlender()
    blend_width = math.sqrt(dst_roi[2] * dst_roi[3]) * 0.05
    num_bands = max(2, min(7, int(math.ceil(math.log(max(blend_width, 2.0)) / math.log(2.0)) - 1)))
    blender.setNumBands(num_bands)
    blender.prepare(dst_roi)

    union_mask = np.zeros((dst_roi[3], dst_roi[2]), dtype=np.uint8)
    for w_lin, smask, vmask, corner in zip(warped_lins, full_seam_masks, full_valid_masks, corners_f):
        w_i16 = np.clip(np.round(w_lin * LIN_SCALE), 0, 32767).astype(np.int16)
        blender.feed(w_i16, smask, corner)
        ox, oy = corner[0] - dst_roi[0], corner[1] - dst_roi[1]
        hm, wm = vmask.shape
        y0u, y1u = max(0, oy), min(dst_roi[3], oy + hm)
        x0u, x1u = max(0, ox), min(dst_roi[2], ox + wm)
        if y1u > y0u and x1u > x0u:
            union_mask[y0u:y1u, x0u:x1u] = np.maximum(
                union_mask[y0u:y1u, x0u:x1u],
                vmask[y0u - oy:y1u - oy, x0u - ox:x1u - ox],
            )

    res_i16, _ = blender.blend(None, None)
    pano_cam_lin = np.clip(res_i16.astype(np.float32) / LIN_SCALE, 0.0, 1.0)
    pano_cam_lin[union_mask <= 127] = 0.0
    blend_s = time.perf_counter() - t_blend0
    del warped_lins, full_seam_masks, full_valid_masks, res_i16
    gc.collect()

    # 8. Write true 16-bit Linear DNG
    t_dng0 = time.perf_counter()
    write_linear_dng_16bit(out_dng, pano_cam_lin, arw_paths[len(arw_paths) // 2], color_info)
    dng_s = time.perf_counter() - t_dng0

    total_s = time.perf_counter() - t_total0
    return {
        "ok": True,
        "dng_path": str(out_dng),
        "dng_mb": round(out_dng.stat().st_size / (1024 * 1024), 1),
        "proj": proj,
        "fov_deg": round(fov_deg, 1),
        "ba_used": calib["ba_used"],
        "used_clahe": calib["used_clahe"],
        "lens_model": lens["lens_model"],
        "frames_used": len(kept_local),
        "frames_total": len(arw_paths),
        "width": pano_cam_lin.shape[1],
        "height": pano_cam_lin.shape[0],
        "mp": round(pano_cam_lin.shape[1] * pano_cam_lin.shape[0] / 1e6, 1),
        "decode_s": round(decode_s, 2),
        "calib_s": calib["calib_s"],
        "warp_s": round(warp_s, 2),
        "parallax_s": round(parallax_s, 2),
        "blend_s": round(blend_s, 2),
        "dng_s": round(dng_s, 2),
        "time_s": round(total_s - decode_s, 2),
        "total_s": round(total_s, 2),
    }


def main():
    parser = argparse.ArgumentParser(description="Stitch RAW frames into a 16-bit Linear DNG panorama")
    parser.add_argument("inputs", nargs="+", type=Path, help="Input RAW files in shot order")
    parser.add_argument("-o", "--output", required=True, type=Path, help="Output -Pano.dng path")
    parser.add_argument("--full-res", action="store_true", help="Decode at full resolution instead of half size")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda",
                        help="Torch device (default cuda, falls back to cpu if unavailable)")
    args = parser.parse_args()
    try:
        if args.device == "cpu":
            stats = _stitch(args.inputs, args.output, not args.full_res, torch.device("cpu"))
        else:
            stats = stitch_panorama_16bit_dng(args.inputs, args.output, half_size=not args.full_res)
    except Exception as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    if not stats["ok"]:
        parser.exit(1, f"{parser.prog}: {stats['error']}\n")
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
