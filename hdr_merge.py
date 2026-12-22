#!/usr/bin/env python3
"""GPU-accelerated N-frame RAW HDR merge -> compressed 16-bit float Linear Raw DNG.

Hardened pipeline:
  1. Parallel camera-native linear RAW decode via LibRaw (rawpy)
  2. Coarse-to-fine 8-DOF Homography alignment on GPU (handles handheld translation, rotation & perspective tilt)
  3. Multi-cue v1_region deghosting (log-luma + chroma + Sobel gradient) with GPU morphology + hole-filling
  4. Reject clipped, occluded and out-of-bounds donors before noise-weighted fusion
  5. Strip-tiled low-VRAM (< 350 MB) linear float32 irradiance merge on GPU
  6. DNG 1.4 tiled 16-bit IEEE float Linear Raw writer with Adobe Deflate (Compression=8) +
     Floating-Point Predictor (Predictor=3, stride=3) + EXIF/lens metadata copy.
"""
from __future__ import annotations

import argparse
import json
import struct
import subprocess
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import rawpy
import scipy.ndimage as ndi
import torch
import torch.nn.functional as F

from review.local_dng import built_locally

# Adobe DNG dual-illuminant matrices for known bodies; other cameras fall back to LibRaw's rgb_xyz_matrix.
KNOWN_CAMERA_PROFILES: dict[str, dict] = {
    "SONY ILCE-7RM3": {
        "unique_model": "Sony ILCE-7RM3",
        "cm1": [0.7683, -0.3276, 0.0299, -0.3630, 1.0892, 0.3161, -0.0162, 0.0671, 0.7133],
        "cm2": [0.6640, -0.1847, -0.0503, -0.5238, 1.3010, 0.2474, -0.0993, 0.1673, 0.6527],
        "cal": [0.9778, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0326],
    },
}


@dataclass
class FrameInfo:
    path: Path
    ev_log2: float
    make: str
    model: str
    as_shot_neutral: list[float]
    rgb_xyz_matrix: np.ndarray | None
    iso: float = 100.0
    img: np.ndarray | None = None


def read_exif_meta(path: Path) -> tuple[float, str, str, float]:
    out = subprocess.check_output(
        ["exiftool", "-j", "-n", "-ExposureTime", "-FNumber", "-ISO", "-Make", "-Model", str(path)],
        text=True,
    )
    d = json.loads(out)[0]
    t = float(d.get("ExposureTime", 1.0))
    f = float(d.get("FNumber", 1.0))
    iso = float(d.get("ISO", 100.0))
    ev_log2 = float(np.log2(max(t * iso / max(f * f, 1e-6), 1e-12)))
    return ev_log2, str(d.get("Make", "UNKNOWN")).strip(), str(d.get("Model", "UNKNOWN")).strip(), iso


def decode_camera_linear(path: Path) -> tuple[np.ndarray, list[float], np.ndarray | None]:
    """Decode RAW to un-white-balanced linear camera-native RGB float32 in [0, 1]."""
    with rawpy.imread(str(path)) as raw:
        wb = list(raw.camera_whitebalance)
        xyz_mat = np.array(raw.rgb_xyz_matrix[:3, :3], dtype=np.float32) if raw.rgb_xyz_matrix is not None else None
        rgb16 = raw.postprocess(
            gamma=(1, 1),
            no_auto_bright=True,
            output_bps=16,
            user_wb=[1.0, 1.0, 1.0, 1.0],
            output_color=rawpy.ColorSpace.raw,
            highlight_mode=rawpy.HighlightMode.Clip,
            demosaic_algorithm=rawpy.DemosaicAlgorithm.AHD,
        )
    r_wb, g_wb, b_wb = float(wb[0]), float(wb[1]), float(wb[2])
    as_shot_neutral = [g_wb / max(r_wb, 1e-6), 1.0, g_wb / max(b_wb, 1e-6)]
    return rgb16.astype(np.float32) / 65535.0, as_shot_neutral, xyz_mat


def luma(t: torch.Tensor) -> torch.Tensor:
    return 0.2126 * t[:, 0:1] + 0.7152 * t[:, 1:2] + 0.0722 * t[:, 2:3]


def grad_mag(y: torch.Tensor) -> torch.Tensor:
    gx = F.pad(y[:, :, :, 2:] - y[:, :, :, :-2], (1, 1, 0, 0))
    gy = F.pad(y[:, :, 2:, :] - y[:, :, :-2, :], (0, 0, 1, 1))
    return torch.sqrt(gx * gx + gy * gy + 1e-8)


def blur2d(x: torch.Tensor, sigma: float) -> torch.Tensor:
    if sigma <= 0.2:
        return x
    r = max(1, int(round(3.0 * sigma)))
    coords = torch.arange(-r, r + 1, device=x.device, dtype=x.dtype)
    k = torch.exp(-0.5 * (coords / sigma) ** 2)
    k = k / k.sum()
    c = x.shape[1]
    x = F.conv2d(F.pad(x, (r, r, 0, 0), mode="reflect"), k.view(1, 1, 1, -1).expand(c, 1, 1, -1), groups=c)
    x = F.conv2d(F.pad(x, (0, 0, r, r), mode="reflect"), k.view(1, 1, -1, 1).expand(c, 1, -1, 1), groups=c)
    return x


def homography_grid(H_mat: torch.Tensor, h: int, w: int, y_start: float = -1.0, y_end: float = 1.0) -> torch.Tensor:
    """Build normalized grid_sample coordinates for an 8-DOF projective homography H_mat [3, 3]."""
    dev = H_mat.device
    xs = torch.linspace(-1.0 + 1.0 / w, 1.0 - 1.0 / w, w, device=dev)
    ys = torch.linspace(y_start, y_end, h, device=dev)
    gy, gx = torch.meshgrid(ys, xs, indexing="ij")
    denom = H_mat[2, 0] * gx + H_mat[2, 1] * gy + 1.0
    denom = torch.where(denom.abs() < 1e-4, torch.full_like(denom, 1e-4), denom)
    sx = (H_mat[0, 0] * gx + H_mat[0, 1] * gy + H_mat[0, 2]) / denom
    sy = (H_mat[1, 0] * gx + H_mat[1, 1] * gy + H_mat[1, 2]) / denom
    return torch.stack([sx, sy], dim=-1).unsqueeze(0)


def solve_homography_gpu(
    ref_np: np.ndarray,
    mov_np: np.ndarray,
    dev: torch.device,
    gain_init: float = 1.0,
) -> tuple[np.ndarray, dict]:
    """Coarse-to-fine 8-DOF homography alignment on GPU at <=1/4 res (< 70 MB VRAM)."""
    H, W = ref_np.shape[:2]
    ds = 4 if min(H, W) >= 2000 else 1
    ref_4 = torch.from_numpy(np.ascontiguousarray(ref_np[::ds, ::ds])).permute(2, 0, 1).unsqueeze(0).to(dev)
    mov_4 = torch.from_numpy(np.ascontiguousarray(mov_np[::ds, ::ds])).permute(2, 0, 1).unsqueeze(0).to(dev)

    # 8-DOF delta from identity: [h00, h01, h02, h10, h11, h12, h20, h21]
    # Stage 1 optimizes translation+rotation+affine; Stage 2 unlocks perspective (h20, h21).
    p_aff = torch.zeros(6, device=dev, requires_grad=True)
    p_persp = torch.zeros(2, device=dev, requires_grad=True)

    ref_y = torch.log1p(torch.clamp(luma(ref_4), 0.0, 2.0) * 16.0)
    mov_y = torch.log1p(torch.clamp(luma(mov_4) * gain_init, 0.0, 2.0) * 16.0)

    def build_H():
        H_mat = torch.eye(3, device=dev)
        H_mat = H_mat + torch.stack([
            torch.stack([p_aff[0], p_aff[1], p_aff[2]]),
            torch.stack([p_aff[3], p_aff[4], p_aff[5]]),
            torch.stack([p_persp[0], p_persp[1], torch.zeros((), device=dev)]),
        ])
        return H_mat

    schedule = [
        (16, 65, 2.0e-3, False),
        (8, 50, 7.0e-4, True),
        (4, 35, 2.0e-4, True),
    ]
    for scale, steps, lr, use_persp in schedule:
        hs, ws = max(64, H // scale), max(64, W // scale)
        r_s = F.interpolate(ref_y, size=(hs, ws), mode="area")
        m_s = F.interpolate(mov_y, size=(hs, ws), mode="area")
        r_raw = F.interpolate(luma(ref_4), size=(hs, ws), mode="area")
        m_raw = F.interpolate(luma(mov_4), size=(hs, ws), mode="area")
        mask = ((r_raw > 0.004) & (r_raw < 0.92) & (m_raw > 0.004) & (m_raw < 0.92)).float()
        if mask.sum() < 100:
            mask = torch.ones_like(r_s)
        mask[:, :, :6, :] = 0
        mask[:, :, -6:, :] = 0
        mask[:, :, :, :6] = 0
        mask[:, :, :, -6:] = 0
        r_g = grad_mag(r_s)

        params = [{"params": [p_aff], "lr": lr}]
        if use_persp:
            params.append({"params": [p_persp], "lr": lr * 0.25})
        opt = torch.optim.Adam(params)
        for _ in range(steps):
            opt.zero_grad()
            H_mat = build_H()
            grid = homography_grid(H_mat, hs, ws, -1.0 + 1.0 / hs, 1.0 - 1.0 / hs)
            warped = F.grid_sample(m_s, grid, mode="bilinear", padding_mode="border", align_corners=False)
            w_g = grad_mag(warped)
            # Mild regularization on perspective terms to prevent runaway tilt on textureless skies
            reg = 0.02 * (p_persp ** 2).sum()
            loss = (mask * (w_g - r_g).abs()).sum() / (mask.sum() + 1e-6) + reg
            loss.backward()
            opt.step()

    with torch.no_grad():
        H_np = build_H().cpu().numpy()
        info = {
            "dx_px": round(float(H_np[0, 2] * W * 0.5), 2),
            "dy_px": round(float(H_np[1, 2] * H * 0.5), 2),
            "persp": [round(float(H_np[2, 0]), 5), round(float(H_np[2, 1]), 5)],
        }
    del ref_4, mov_4, ref_y, mov_y
    torch.cuda.empty_cache()
    return H_np, info


def warp_strip_homography_gpu(mov_np: np.ndarray, H_np: np.ndarray, y0: int, y1: int, dev: torch.device) -> tuple[torch.Tensor, torch.Tensor]:
    """Warp rows [y0:y1] of mov_np using 8-DOF homography H_np, uploading only needed source rows."""
    H, W = mov_np.shape[:2]
    sh = y1 - y0
    H_t = torch.from_numpy(H_np).to(dev)
    y_start = -1.0 + (2.0 * y0 + 1.0) / H
    y_end = -1.0 + (2.0 * y1 - 1.0) / H
    grid = homography_grid(H_t, sh, W, y_start, y_end)  # [1, sh, W, 2]

    sy = grid[0, :, :, 1]
    r0 = max(0, int(np.floor((float(sy.min().item()) + 1.0) * 0.5 * H)) - 4)
    r1 = min(H, int(np.ceil((float(sy.max().item()) + 1.0) * 0.5 * H)) + 4)
    if r1 - r0 < 2:
        return (torch.zeros((1, 3, sh, W), device=dev),
                torch.zeros((1, 1, sh, W), device=dev, dtype=torch.bool))
    src_h = r1 - r0
    sy_pix = (sy + 1.0) * 0.5 * H - 0.5
    sy_local = (sy_pix - r0 + 0.5) * (2.0 / src_h) - 1.0
    local_grid = torch.stack([grid[0, :, :, 0], sy_local], dim=-1).unsqueeze(0)

    sub = torch.from_numpy(np.ascontiguousarray(mov_np[r0:r1])).permute(2, 0, 1).unsqueeze(0).to(dev)
    warped = F.grid_sample(sub, local_grid, mode="bilinear", padding_mode="border", align_corners=False)
    del sub, local_grid, sy, sy_pix, sy_local
    valid = (grid.abs() <= grid.new_tensor([1 - 1 / W, 1 - 1 / H]) + 1e-6).all(dim=-1)
    return warped, valid.unsqueeze(1)


def gpu_disk_dilate(mask: torch.Tensor, radius: int) -> torch.Tensor:
    """Fast separable-approx/exact GPU dilation via max_pool2d."""
    if radius <= 0:
        return mask
    # Two-pass box dilation approximates an octagon/disk cleanly and runs in < 2 ms on GPU!
    k = 2 * radius + 1
    return F.max_pool2d(mask, kernel_size=k, stride=1, padding=radius)


def gpu_disk_erode(mask: torch.Tensor, radius: int) -> torch.Tensor:
    if radius <= 0:
        return mask
    k = 2 * radius + 1
    return -F.max_pool2d(-mask, kernel_size=k, stride=1, padding=radius)


def compute_v1_region_mask_gpu(
    ref_4: torch.Tensor,
    mov_4_lin: torch.Tensor,
    mov_4_max: torch.Tensor,
    is_brighter: bool,
) -> np.ndarray:
    """Hardened v1_region deghosting mask using GPU morphology + fast 1/4-res hole-filling."""
    with torch.no_grad():
        by = blur2d(luma(ref_4), 1.2)
        my = blur2d(luma(mov_4_lin), 1.2)
        b_max = ref_4.max(dim=1, keepdim=True).values

        if is_brighter:
            valid = (by > 0.004) & (b_max < 0.88) & (mov_4_max < 0.88)
            eps = 0.004
        else:
            valid = (by > 0.018) & (b_max < 0.88) & (my > 0.014)
            eps = 0.015

        # Cue 1: Log-luminance ratio
        diff_lum = torch.abs(torch.log((my + eps) / (by + eps)))
        # Cue 2: Normalized chroma difference
        b_ch = blur2d(ref_4, 1.5) / (by + 0.015)
        m_ch = blur2d(mov_4_lin, 1.5) / (my + 0.015)
        diff_ch = torch.sqrt(((b_ch - m_ch) ** 2).sum(dim=1, keepdim=True) + 1e-8)
        # Cue 3: Log-luminance Sobel gradient structure difference
        bl = torch.log1p(by * 32.0)
        ml = torch.log1p(my * 32.0)
        bgx = F.pad(bl[:, :, :, 2:] - bl[:, :, :, :-2], (1, 1, 0, 0))
        bgy = F.pad(bl[:, :, 2:, :] - bl[:, :, :-2, :], (0, 0, 1, 1))
        mgx = F.pad(ml[:, :, :, 2:] - ml[:, :, :, :-2], (1, 1, 0, 0))
        mgy = F.pad(ml[:, :, 2:, :] - ml[:, :, :-2, :], (0, 0, 1, 1))
        diff_grad = torch.sqrt((bgx - mgx) ** 2 + (bgy - mgy) ** 2 + 1e-8)
        g_norm = torch.sqrt(bgx ** 2 + bgy ** 2 + mgx ** 2 + mgy ** 2 + 0.015)
        rel_grad = diff_grad / g_norm

        raw_m = (valid & (
            (diff_lum > 0.24)
            | ((diff_ch > 0.22) & (by > 0.012))
            | ((rel_grad > 0.55) & (diff_grad > 0.045))
        )).float()

        if is_brighter:
            # A narrow moving edge may be only a couple of samples wide, or
            # cross the donor's saturation boundary. The 5x5 opening below
            # erases those edges. Keep coherent discrepancies on the usable
            # side, including where the reference is in deep shadow.
            visible = (b_max < .88) & (mov_4_max < .98) & (torch.maximum(by, my) > .004)
            different = (visible & (diff_lum > .20)).float()
            support = F.avg_pool2d(different, 3, stride=1, padding=1)
            thin = different * (support >= 4/9)
            raw_m = torch.maximum(raw_m, thin)

        if raw_m.sum() < 16:
            return np.zeros(raw_m.shape[2:], dtype=np.float32)

        # GPU morphological opening (kill specks) + closing (bridge object edges)
        opened = gpu_disk_dilate(gpu_disk_erode(raw_m, 2), 2)
        if is_brighter:
            opened = torch.maximum(opened, thin)
        if opened.sum() < 16:
            return np.zeros(raw_m.shape[2:], dtype=np.float32)
        closed = gpu_disk_erode(gpu_disk_dilate(opened, 14), 14)

        # Fast CPU binary_fill_holes on 1/4-res boolean array (~15 ms) -> back to GPU
        filled_np = ndi.binary_fill_holes(closed.squeeze().cpu().numpy() > 0.5)
        filled = torch.from_numpy(filled_np.astype(np.float32)).unsqueeze(0).unsqueeze(0).to(ref_4.device)

        # GPU dilation + smooth Gaussian feather
        dilated = gpu_disk_dilate(filled, 10)
        soft = blur2d(dilated, sigma=8.0)
        if is_brighter:
            # A +3 EV sample can still dominate after 80% suppression. Keep
            # a base-only margin, then feather outside it in static texture.
            core = gpu_disk_dilate(filled, 5)
            soft = torch.maximum(core, 1 - (1 - soft).square())
        mask = torch.clamp(torch.maximum(filled, soft), 0.0, 1.0)
        return mask.squeeze().cpu().numpy()


def alignment_check(H, ref, aligned, original, valid, gain):
    """Reject unsupported warps and large photometric disagreements on static detail."""
    corners = np.array([[-1,-1,1],[-1,1,1],[1,-1,1],[1,1,1]]) @ H.T
    if not np.isfinite(corners).all() or np.min(corners[:,2]) < .75 or np.linalg.det(H) <= 0:
        return "invalid transform"
    if np.max(np.abs(corners[:,:2] / corners[:,2:] - np.array([[-1,-1],[-1,1],[1,-1],[1,1]]))) > .22:
        return "insufficient overlap"
    if valid.sum() < max(64, .001 * ref.numel()):
        return "insufficient common tones"
    r = torch.log1p(ref * 32)
    residual = (r - torch.log1p(aligned * gain * 32)).abs()
    baseline = (r - torch.log1p(original * gain * 32)).abs()
    detail = valid & (grad_mag(r) > .035)
    if detail.sum() < 64:
        return "insufficient texture"
    after = residual[detail].median().item()
    before = baseline[detail].median().item()
    if after > .23 or after > before * 1.2 + .035:
        return "poor registration"
    return None


def light_ratio(frame, ref):
    # Effective brightness includes ISO. Shot noise depends on captured light.
    return 2 ** (frame.ev_log2 - ref.ev_log2) * ref.iso / max(frame.iso, 1)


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


def merge_n_frames_gpu(frames: list[FrameInfo], dev: torch.device, *, evidence=None) -> tuple[np.ndarray, dict]:
    """Align, deghost, and merge N exposure-bracketed frames into a linear float32 HDR image."""
    # Sort darkest -> brightest; choose middle frame as motion reference
    frames = sorted(frames, key=lambda f: f.ev_log2)
    ref_idx = len(frames) // 2
    ref = frames[ref_idx]
    base_np = ref.img
    H, W, _ = base_np.shape

    t0 = time.perf_counter()
    ds = 4
    ref_4 = torch.from_numpy(np.ascontiguousarray(base_np[::ds, ::ds])).permute(2, 0, 1).unsqueeze(0).to(dev)

    skipped = {}
    aligned_meta = []  # per non-ref frame: (frame_idx, H_np, gain, ev_rel, mask_q, shift_info)
    for idx, fr in enumerate(frames):
        if idx == ref_idx:
            continue
        ev_rel = fr.ev_log2 - ref.ev_log2  # negative = darker, positive = brighter
        nom_gain = float(2.0 ** (-ev_rel))
        H_np, shift_info = solve_homography_gpu(base_np, fr.img, dev, gain_init=nom_gain)

        # Warp 1/4-res frame via homography for gain calibration + v1_region deghosting
        m4 = torch.from_numpy(np.ascontiguousarray(fr.img[::ds, ::ds])).permute(2, 0, 1).unsqueeze(0).to(dev)
        h4, w4 = ref_4.shape[2:]
        grid4 = homography_grid(torch.from_numpy(H_np).to(dev), h4, w4, -1.0 + 1.0 / h4, 1.0 - 1.0 / h4)
        m4_al = F.grid_sample(m4, grid4, mode="bilinear", padding_mode="border", align_corners=False)

        # Calibrate exposure gain on well-exposed midtones
        r_y, m_y = luma(ref_4), luma(m4_al)
        valid_g = (r_y > 0.03) & (r_y < 0.75) & (m_y > 0.03) & (m_y < 0.75)
        if valid_g.sum() >= 500:
            med = float(torch.median(r_y[valid_g] / m_y[valid_g]).item())
            gain = med if (0.65 * nom_gain < med < 1.5 * nom_gain) else nom_gain
        else:
            gain = nom_gain

        overlap = (grid4.abs() < .999).all(dim=-1).unsqueeze(1)
        usable = overlap & (r_y > .006) & (r_y < .85) & (m_y > .002) & (m_y < .85)
        issue = alignment_check(H_np, r_y, m_y, luma(m4), usable, gain)
        if issue:
            skipped[fr.path.name] = issue
            continue
        m4_max = m4_al.max(dim=1, keepdim=True).values
        mask_q = compute_v1_region_mask_gpu(ref_4, m4_al * gain, m4_max, is_brighter=(ev_rel > 0))
        del m4, m4_al, grid4
        aligned_meta.append((idx, H_np, gain, ev_rel, mask_q, shift_info))

    del ref_4
    torch.cuda.empty_cache()
    if dev.type == "cuda": torch.cuda.synchronize()
    t_align_mask = time.perf_counter() - t0

    # Strip-tiled full-res GPU merge (< 350 MB VRAM)
    t1 = time.perf_counter()
    hdr_np = np.empty_like(base_np)
    unrecovered = np.zeros((H, W), dtype=bool)
    strip_h = 384
    pad = 8
    mask_tensors = {idx: torch.from_numpy(mq).unsqueeze(0).unsqueeze(0).to(dev) for idx, _, _, _, mq, _ in aligned_meta}

    with torch.no_grad():
        for y0 in range(0, H, strip_h):
            y1 = min(H, y0 + strip_h)
            py0, py1 = max(0, y0 - pad), min(H, y1 + pad)
            sh = py1 - py0

            base = torch.from_numpy(np.ascontiguousarray(base_np[py0:py1])).permute(2, 0, 1).unsqueeze(0).to(dev)
            base_max = base.max(dim=1, keepdim=True).values
            # Exclude saturation per sample, even when the moving frame is darker.
            # If nobody can supply a reliable pixel retain the reference unchanged.
            w_base = ((.995 - base_max) / .18).clamp(0, 1)
            num = base * w_base
            den = w_base.clone()
            variance = w_base.square()
            dark = torch.zeros_like(den)
            bright = torch.zeros_like(den)
            protected = torch.zeros_like(den)
            for idx, H_np, gain, ev_rel, _, _ in aligned_meta:
                donor, inside = warp_strip_homography_gpu(frames[idx].img, H_np, py0, py1, dev)
                peak = donor.amax(dim=1, keepdim=True)
                # Use a fixed upsampling scale so feathering is continuous across strips.
                mask = F.interpolate(mask_tensors[idx][:, :, py0//ds:(py1+ds-1)//ds],
                                     scale_factor=ds, mode="bilinear", align_corners=False)[:, :, :sh, :W]
                light = max(.001, light_ratio(frames[idx], ref))
                eligible = inside * ((.995 - peak) / .12).clamp(0, 1)
                if ev_rel <= 0:
                    eligible *= ((base_max - .60) / .25).clamp(0, 1)
                protected = torch.maximum(protected, eligible * mask)
                # Inverse shot variance approximation, with a dark read-noise floor.
                reliability = peak / (peak + .002)
                w = eligible * (1 - mask) * reliability * min(16., light)
                donor.mul_(gain)
                num.addcmul_(donor, w)
                den.add_(w)
                variance.add_(w.square() / light)
                (bright if ev_rel > 0 else dark).add_(w)
                del donor, peak, mask, w, eligible, inside

            out = torch.where(den > 1e-6, num / den.clamp_min(1e-6), base)
            iy0, iy1 = y0 - py0, y1 - py0
            unrecovered[y0:y1] = (den[:, 0, iy0:iy1, :] <= 1e-6).squeeze(0).cpu().numpy()
            if evidence is not None:
                shadow = luma(base) < .03
                clipped = base_max >= .995
                valid = den > 1e-6
                effective = den.square() / variance.clamp_min(1e-10)
                stops = torch.log2(effective.clamp_min(1)) * shadow * valid
                maps = torch.cat((clipped & valid, shadow * bright / den.clamp_min(1e-6),
                                  protected, clipped, luma(base) < .002, clipped & ~valid,
                                  stops, dark / den.clamp_min(1e-6)), dim=1)
                evidence.append(F.avg_pool2d(maps[:, :, iy0:iy1], ds, ceil_mode=True)[0].cpu().numpy())
            hdr_np[y0:y1] = out[:, :, iy0:iy1, :].squeeze(0).permute(1, 2, 0).cpu().numpy()
            del base, base_max, num, den, out
        if dev.type == "cuda": torch.cuda.synchronize()

    del mask_tensors
    torch.cuda.empty_cache()
    if unrecovered.any():
        max_gain = max([1.0] + [float(g) for _, _, g, _, _, _ in aligned_meta])
        n_min = max(float(min(ref.as_shot_neutral)), 0.05)
        fill_clipped_highlights(hdr_np, unrecovered, ref.as_shot_neutral, floor_l=max_gain / n_min)
    t_merge = time.perf_counter() - t1

    stats = {
        "n_frames": len(frames),
        "ref_frame": ref.path.name,
        "excluded": skipped,
        "align_mask_s": round(t_align_mask, 2),
        "merge_s": round(t_merge, 2),
        "motion_pct": {frames[idx].path.name: round(float(mq.mean() * 100.0), 1) for idx, _, _, _, mq, _ in aligned_meta},
        "shifts": {frames[idx].path.name: info for idx, _, _, _, _, info in aligned_meta},
        "hdr_max": round(float(hdr_np.max()), 3),
    }
    return hdr_np, stats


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

    cam_key = f"{ref.make.upper()} {ref.model.upper()}"
    prof = KNOWN_CAMERA_PROFILES.get(cam_key)
    if prof:
        unique_model = prof["unique_model"]
        cm1, cm2, cal = prof["cm1"], prof["cm2"], prof["cal"]
    else:
        unique_model = f"{ref.make} {ref.model}".strip()
        if ref.rgb_xyz_matrix is not None and np.isfinite(ref.rgb_xyz_matrix).all():
            cm = ref.rgb_xyz_matrix.reshape(-1).tolist()
        else:
            cm = [0.7, -0.2, 0.0, -0.4, 1.2, 0.2, -0.05, 0.15, 0.7]
        cm1, cm2 = cm, cm
        cal = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]

    # Convert to big-endian float16 (required by TIFF Tech Note 3 Predictor=3) and pad to tile grid
    tw = th = tile_size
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
    add_srational(50730, [0.0])                 # BaselineExposure = 0.0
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


def merge_bracket_to_dng(raw_paths: list[Path], out_path: Path, device: str = "cuda") -> dict:
    if len(raw_paths) < 2:
        raise ValueError("Need at least 2 bracket frames to merge")
    dev = torch.device(device if torch.cuda.is_available() else "cpu")

    t_total = time.perf_counter()
    t0 = time.perf_counter()
    metas = [read_exif_meta(p) for p in raw_paths]
    with ThreadPoolExecutor(max_workers=min(4, len(raw_paths))) as ex:
        decoded = list(ex.map(decode_camera_linear, raw_paths))
    t_decode = time.perf_counter() - t0

    frames = []
    for p, (ev_log2, make, model, iso), (img, asn, xyz) in zip(raw_paths, metas, decoded):
        frames.append(FrameInfo(path=p, ev_log2=ev_log2, make=make, model=model,
                                as_shot_neutral=asn, rgb_xyz_matrix=xyz, iso=iso, img=img))

    evidence = []
    hdr_cam, stats = merge_n_frames_gpu(frames, dev, evidence=evidence)
    ref = sorted(frames, key=lambda f: f.ev_log2)[len(frames) // 2]
    stats["base_iso"] = int(round(ref.iso))
    if ref.img is not None:
        ref_luma = ref.img[::4, ::4].mean(axis=-1)
        stats["base_dark_pct"] = round(float((ref_luma < 0.03).mean() * 100.0), 1)

    t_w = time.perf_counter()
    write_compressed_float16_dng(out_path, hdr_cam, ref)
    t_write = time.perf_counter() - t_w

    from review.hdr_render import drop_assets, save_pair
    from review.hdr_evidence import summarize
    key = save_pair(ref.img, hdr_cam, ref.as_shot_neutral, ref.rgb_xyz_matrix)
    try:
        stats["inspection"] = summarize(evidence, key, stats["excluded"])
    except BaseException:
        drop_assets(key)
        raise
    stats["decode_s"] = round(t_decode, 2)
    stats["write_dng_s"] = round(t_write, 2)
    stats["total_s"] = round(time.perf_counter() - t_total, 2)
    stats["output_mb"] = round(out_path.stat().st_size / (1024 * 1024), 1)
    return stats


def main():
    ap = argparse.ArgumentParser(description="Merge RAW exposure bracket into compressed 16-bit float Linear DNG")
    ap.add_argument("inputs", nargs="+", type=Path, help="Input RAW bracket files")
    ap.add_argument("-o", "--output", required=True, type=Path, help="Output -HDR.dng path")
    ap.add_argument("--device", default="cuda", help="Torch device (cuda or cpu)")
    args = ap.parse_args()
    stats = merge_bracket_to_dng(args.inputs, args.output, device=args.device)
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
