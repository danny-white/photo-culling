#!/usr/bin/env python3
"""GPU-accelerated N-frame RAW HDR merge -> losslessly compressed 16-bit float Linear Raw DNG.

Hardened pipeline:
  1. Parallel camera-native linear RAW decode via LibRaw (rawpy)
  2. Coarse-to-fine 8-DOF Homography alignment on GPU (handles handheld translation, rotation & perspective tilt),
     then smooth local offsets from optical flow for the parallax it leaves
  3. Multi-cue v1_region deghosting (log-luma + chroma + Sobel gradient) with GPU morphology + hole-filling
  4. Reject clipped, occluded and out-of-bounds donors before noise-weighted fusion. Donors are
     resampled once, with Lanczos: bilinear sampling cost a fifth of the finest detail
  5. Strip-tiled low-VRAM (< 1 GB) linear float32 irradiance merge on GPU
  6. DNG 1.7 with 16-bit float Linear Raw in lossless JPEG XL tiles, a JPEG preview and the camera's
     EXIF (linear_dng).
"""
from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import rawpy
import scipy.ndimage as ndi
import torch
import torch.nn.functional as F

import linear_dng
import pano_render
from linear_dng import calm, camera_profile, camera_rgb, green_sites, noise_model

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


def decode_camera_linear(path: Path, flip: int | None = None, iso: float = 100.) -> tuple[np.ndarray, list[float], np.ndarray | None]:
    """Decode RAW to un-white-balanced linear camera-native RGB float32, 0 = black (noise goes below), 1 = clip."""
    with rawpy.imread(str(path)) as raw:
        wb = list(raw.camera_whitebalance)
        xyz_mat = np.array(raw.rgb_xyz_matrix[:3, :3], dtype=np.float32) if raw.rgb_xyz_matrix is not None else None
        g_wb = float(wb[1]) or 1.0
        as_shot_neutral = [g_wb / max(float(wb[0]), 1e-6), 1.0, g_wb / max(float(wb[2]), 1e-6)]
        green = green_sites(raw, flip)
        rgb = camera_rgb(raw, as_shot_neutral, flip=flip)
    return calm(rgb, green, as_shot_neutral, iso), as_shot_neutral, xyz_mat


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


def noise_variance(signal, iso):
    """Expected noise variance of a linear signal, where 1 is the clip point."""
    electrons, black = noise_model(iso)
    return signal.clip(0) / electrons + black


@dataclass
class Toned:
    """The green planes of two frames at 1/bin size, on a square-root scale where noise is even."""
    ref: np.ndarray
    mov: np.ndarray
    ref_ok: np.ndarray      # float masks: not clipped
    mov_ok: np.ndarray
    noise: float            # standard deviation of the noisier one


def toned_pair(ref_np, mov_np, gain, iso_ref, iso_mov, bin_) -> Toned:
    size = (ref_np.shape[1] // bin_, ref_np.shape[0] // bin_)
    if min(size) < 1:
        raise ValueError("The frames are too small to align")
    a, b = (cv2.resize(v[..., 1], size, interpolation=cv2.INTER_AREA) for v in (ref_np, mov_np))
    (ea, va), (eb, vb) = noise_model(iso_ref), noise_model(iso_mov)
    floor = max(va * ea, gain * vb * eb)
    top = .9 * min(1.0, gain)
    tone = lambda v: np.sqrt(np.clip(v, 0, top) + floor)
    # Demosaicing spreads noise over neighbours, so averaging bin x bin pixels gains less than bin.
    noise = math.sqrt(max(1 / ea, gain / eb) / 4) * 1.5 / bin_
    return Toned(tone(a), tone(b * gain), (a < top).astype(np.float32), (b * gain < top).astype(np.float32), noise)


def solve_homography_gpu(
    ref_np: np.ndarray,
    mov_np: np.ndarray,
    dev: torch.device,
    gain_init: float = 1.0,
    iso_ref: float = 100.0,
    iso_mov: float = 100.0,
) -> tuple[np.ndarray, dict]:
    """Coarse-to-fine 8-DOF homography alignment at <=1/4 res (< 70 MB VRAM).

    Compares local contrast, so frames stops apart look alike, and noise in black shadows counts for
    nothing."""
    H, W = ref_np.shape[:2]
    pair = toned_pair(ref_np, mov_np, gain_init, iso_ref, iso_mov, 4 if min(H, W) >= 2000 else 1)
    ref_y, mov_y, ref_ok, mov_ok = (torch.from_numpy(v)[None, None].to(dev)
                                    for v in (pair.ref, pair.mov, pair.ref_ok, pair.mov_ok))

    # 8-DOF delta from identity: [h00, h01, h02, h10, h11, h12, h20, h21]
    # Stage 1 optimizes translation+rotation+affine; Stage 2 unlocks perspective (h20, h21).
    p_aff = torch.zeros(6, device=dev, requires_grad=True)
    p_persp = torch.zeros(2, device=dev, requires_grad=True)

    def build_H():
        H_mat = torch.eye(3, device=dev)
        H_mat = H_mat + torch.stack([
            torch.stack([p_aff[0], p_aff[1], p_aff[2]]),
            torch.stack([p_aff[3], p_aff[4], p_aff[5]]),
            torch.stack([p_persp[0], p_persp[1], torch.zeros((), device=dev)]),
        ])
        return H_mat

    def contrast(v, ok, noise):
        weight = blur2d(ok, 6.0).clamp_min(1e-3)
        mean = blur2d(v * ok, 6.0) / weight
        spread = blur2d((v - mean).square() * ok, 6.0) / weight
        return (v - mean) * ok / (spread + (3 * noise) ** 2).sqrt()

    schedule = [
        (16, 65, 2.0e-3, False),
        (8, 50, 7.0e-4, True),
        (4, 35, 2.0e-4, True),
    ]
    for level, (scale, steps, lr, use_persp) in enumerate(schedule):
        hs, ws = max(64, H // scale), max(64, W // scale)
        r_s, m_s, r_ok, m_ok = (F.interpolate(t, size=(hs, ws), mode="area") for t in (ref_y, mov_y, ref_ok, mov_ok))
        r_ok, m_ok = (r_ok > .99).float(), (m_ok > .99).float()
        noise = pair.noise * 4 / scale
        r_s, m_s = contrast(r_s, r_ok, noise), contrast(m_s, m_ok, noise)
        if level == 0:
            # A start within reach: the shift that lines most of the picture up.
            window = cv2.createHanningWindow((ws, hs), cv2.CV_32F)
            (dx, dy), peak = cv2.phaseCorrelate(r_s[0, 0].cpu().numpy(), m_s[0, 0].cpu().numpy(), window)
            if peak > .05 and abs(dx) < .1 * ws and abs(dy) < .1 * hs:
                with torch.no_grad():
                    p_aff[2], p_aff[5] = 2 * dx / ws, 2 * dy / hs
        edge = torch.zeros_like(r_ok)
        edge[:, :, 6:-6, 6:-6] = 1

        params = [{"params": [p_aff], "lr": lr}]
        if use_persp:
            params.append({"params": [p_persp], "lr": lr * 0.25})
        opt = torch.optim.Adam(params)
        both = torch.cat((m_s, m_ok), dim=1)
        for _ in range(steps):
            opt.zero_grad()
            H_mat = build_H()
            grid = homography_grid(H_mat, hs, ws, -1.0 + 1.0 / hs, 1.0 - 1.0 / hs)
            warped = F.grid_sample(both, grid, mode="bilinear", padding_mode="zeros", align_corners=False)
            mask = edge * r_ok * warped[:, 1:].detach()
            # Mild regularization on perspective terms to prevent runaway tilt on textureless skies
            reg = 0.02 * (p_persp ** 2).sum()
            loss = (mask * (warped[:, :1] - r_s).abs()).sum() / (mask.sum() + 1e-6) + reg
            loss.backward()
            opt.step()

    with torch.no_grad():
        H_np = build_H().cpu().numpy()
        info = {
            "dx_px": round(float(H_np[0, 2] * W * 0.5), 2),
            "dy_px": round(float(H_np[1, 2] * H * 0.5), 2),
            "persp": [round(float(H_np[2, 0]), 5), round(float(H_np[2, 1]), 5)],
        }
    if dev.type == "cuda":
        torch.cuda.empty_cache()
    return H_np, info


MIN_AGREEMENT = .4     # wrong frames reach 0.35, a selfie before a lake that merges cleanly 0.42
SOLVE_THREADS = 4
LOCAL_LIMIT = 80        # pixels: an offset larger than this is a mismatch
SMOOTH_LIMIT = .2     # of the brightness: more than that is something else
UNEVEN_CELL = 8         # samples of exposure_match (128 pixels) per cell of the uneven part
UNEVEN_LIMIT = .6       # stops


def pixel_homography(H_np: np.ndarray, w: int, h: int) -> np.ndarray:
    """A homography in normalized (-1 to 1) coordinates as one in pixels."""
    norm = np.array([[2 / w, 0, 1 / w - 1], [0, 2 / h, 1 / h - 1], [0, 0, 1]])
    return np.linalg.inv(norm) @ np.asarray(H_np, np.float64) @ norm


def source_points(H_np, flow, x, y, w, h):
    """Where in a w x h frame the reference pixels (x, y) are found, and whether that is inside it."""
    if flow is not None:
        fh, fw = flow.shape[:2]
        local = cv2.remap(flow, (x + .5) * (fw / w) - .5, (y + .5) * (fh / h) - .5, cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_REPLICATE)
        x, y = x + local[..., 0], y + local[..., 1]
    M = pixel_homography(H_np, w, h).astype(np.float32)
    z = M[2, 0] * x + M[2, 1] * y + M[2, 2]
    z = np.where(np.abs(z) < 1e-4, np.float32(1e-4), z)
    sx, sy = (M[0, 0] * x + M[0, 1] * y + M[0, 2]) / z, (M[1, 0] * x + M[1, 1] * y + M[1, 2]) / z
    return sx, sy, (sx >= -.01) & (sx <= w - .99) & (sy >= -.01) & (sy <= h - .99)


def warp_strip(mov_np: np.ndarray, H_np: np.ndarray, y0: int, y1: int, dev: torch.device,
               flow: np.ndarray | None = None) -> tuple[torch.Tensor, torch.Tensor]:
    """Rows y0 to y1 of mov_np (H, W or H, W, 3) seen through a normalized homography, and where they are inside it.

    flow: small local offsets (dx, dy) in pixels, added before the homography, at any lower resolution."""
    H, W = mov_np.shape[:2]
    x = np.arange(W, dtype=np.float32)[None].repeat(y1 - y0, 0)
    y = np.arange(y0, y1, dtype=np.float32)[:, None].repeat(W, 1)
    sx, sy, valid = source_points(H_np, flow, x, y, W, H)
    valid = torch.from_numpy(valid)[None, None].to(dev)
    r0, r1 = max(0, int(np.floor(sy.min())) - 6), min(H, int(np.ceil(sy.max())) + 7)
    if r1 - r0 < 9:
        channels = mov_np.shape[2] if mov_np.ndim == 3 else 1
        return torch.zeros((1, channels, y1 - y0, W), device=dev), valid
    warped = cv2.remap(mov_np[r0:r1], sx, sy - r0, cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)
    warped = warped.reshape(y1 - y0, W, -1)
    return torch.from_numpy(warped).permute(2, 0, 1).unsqueeze(0).to(dev), valid


def local_offsets(ref_np, mov_np, H_np, gain, iso_ref=100.0, iso_mov=100.0) -> tuple[np.ndarray, float]:
    """The offsets of offsets_at, at the finest scale where noise lets the textures agree."""
    best = None
    for bin_ in (2, 4, 8):
        found = offsets_at(ref_np, mov_np, H_np, gain, iso_ref, iso_mov, bin_)
        if best is None or math.isnan(best[1]) or found[1] > best[1] + .1:
            best = found
        if best[1] > .8:
            break
    return best


def offsets_at(ref_np, mov_np, H_np, gain, iso_ref, iso_mov, bin_) -> tuple[np.ndarray, float]:
    """What a global homography leaves behind: smooth offsets (H/bin, W/bin, 2) in full-size pixels, and
    how well the textures then agree, from -1 to 1.

    A bracket shot by hand has parallax, a few pixels to a few dozen between near and far. Offsets
    are measured with optical flow where both frames have texture and neither clips, and carried
    smoothly into the places where nothing can be measured.

    Aligned frames agree above 0.8 and wrong ones around 0. Brightness says less: a frame three stops
    darker is noisy enough to differ by a third in the shadows while lining up perfectly."""
    H, W = ref_np.shape[:2]
    pair = toned_pair(ref_np, mov_np, gain, iso_ref, iso_mov, bin_)
    size = pair.ref.shape[1::-1]
    up = np.array([[bin_, 0, (bin_ - 1) / 2], [0, bin_, (bin_ - 1) / 2], [0, 0, 1.0]])
    M = np.linalg.inv(up) @ pixel_homography(H_np, W, H) @ up
    b, ok = (cv2.warpPerspective(v, M, size, flags=how | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
             for v, how in ((pair.mov, cv2.INTER_CUBIC), (pair.mov_ok, cv2.INTER_LINEAR)))
    known = cv2.erode(((pair.ref_ok * ok) > .99).astype(np.float32), np.ones((5, 5), np.uint8))

    def local_contrast(x):
        weight = np.maximum(cv2.GaussianBlur(known, (0, 0), 8), 1e-3)
        mean = cv2.GaussianBlur(x * known, (0, 0), 8) / weight
        spread = cv2.GaussianBlur((x - mean) ** 2 * known, (0, 0), 8) / weight
        # The floor keeps noise from passing for texture.
        return (x - mean) * known / np.sqrt(spread + (3 * pair.noise) ** 2), np.sqrt(spread)

    (ta, sa), (tb, sb) = local_contrast(pair.ref), local_contrast(b)
    as8 = lambda t: np.clip(t * 40 + 128, 0, 255).astype(np.uint8)
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    dis.setFinestScale(0)
    flow = dis.calc(as8(ta), as8(tb), None)
    xx, yy = np.meshgrid(np.arange(size[0], dtype=np.float32), np.arange(size[1], dtype=np.float32))
    seen = cv2.remap(np.dstack([tb, known]), xx + flow[..., 0], yy + flow[..., 1], cv2.INTER_LINEAR)
    miss = cv2.GaussianBlur((seen[..., 0] - ta) ** 2, (0, 0), 4)
    texture = np.maximum(np.minimum(sa, sb) - pair.noise, 0)
    trust = known * seen[..., 1] * np.exp(-miss / .5) * (texture / (texture + 2 * pair.noise + .005)) ** 2
    trust *= np.hypot(flow[..., 0], flow[..., 1]) < LOCAL_LIMIT / bin_
    weighted = flow * trust[..., None]
    out = np.zeros_like(flow)
    for sigma in (384 // bin_, 96 // bin_, 24 // bin_, max(8 // bin_, 2)):      # coarse to fine: each scale takes over where it has support
        k = max(1, sigma // 4)
        small = (max(1, size[0] // k), max(1, size[1] // k))
        n, d = (cv2.GaussianBlur(cv2.resize(v, small, interpolation=cv2.INTER_AREA), (0, 0), sigma / k) for v in (weighted, trust))
        out = cv2.resize(out, small, interpolation=cv2.INTER_LINEAR)
        out = (n + .03 * out) / (d[..., None] + .03)
    # Agreement of the smoothed result, on blurred texture so that pixel noise doesn't decide it.
    seen = cv2.remap(np.dstack([tb, known]), xx + out[..., 0], yy + out[..., 1], cv2.INTER_LINEAR)
    x, y = (cv2.GaussianBlur(v, (0, 0), 2) for v in (ta, seen[..., 0]))
    where = (known > 0) & (seen[..., 1] > .99) & (np.minimum(sa, sb) > 1.5 * pair.noise)
    agree = float((x[where] * y[where]).sum() / max(np.sqrt((x[where] ** 2).sum() * (y[where] ** 2).sum()), 1e-9)) if where.sum() > 8000 / bin_ ** 2 else math.nan
    return out * bin_, agree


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
    variance: torch.Tensor | None = None,
    floor: float = .7,
) -> np.ndarray:
    """Hardened v1_region deghosting mask using GPU morphology + fast 1/4-res hole-filling.

    variance: what noise alone makes the two frames differ by, per sample. Without that, black sky
    in a night bracket passed for movement.
    floor: near clipping the reference is only a lower limit. A frame that shows less than this share
    of it shows something else, like a head that moved in front of a bright sky."""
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
        diff_lum = torch.abs(torch.log((my.clamp_min(0) + eps) / (by.clamp_min(0) + eps)))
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

        # The blurs average about 18 samples.
        sigma = 0 if variance is None else (luma(variance) / 18).sqrt()
        real = (my - by).abs() > 4 * sigma
        raw_m = (valid & (
            ((diff_lum > 0.24) & real)
            | ((diff_ch > 0.22) & (by > 0.012) & (diff_ch * (by + .015) > 6 * sigma))
            | ((rel_grad > 0.55) & (diff_grad > 0.045) & (diff_grad * (1 + 32 * by) > 32 * 6 * sigma))
        )).float()

        short = ((ref_4 > .86) & (mov_4_lin < floor * ref_4)).any(dim=1, keepdim=True) & (mov_4_max < .95)
        raw_m = torch.maximum(raw_m, short.float())

        if is_brighter:
            # A narrow moving edge may be only a couple of samples wide, or
            # cross the donor's saturation boundary. The 5x5 opening below
            # erases those edges. Keep coherent discrepancies on the usable
            # side, including where the reference is in deep shadow.
            visible = (b_max < .88) & (mov_4_max < .98) & (torch.maximum(by, my) > .004)
            different = (visible & (diff_lum > .20) & real).float()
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


def through(first, second, w, h):
    """One alignment (homography, offsets) equal to first (reference to frame A), then second (A to B)."""
    (H1, f1), (H2, f2) = first, second
    both = np.asarray(H2, np.float64) @ np.asarray(H1, np.float64)
    fh, fw = f1.shape[:2]
    x, y = np.meshgrid((np.arange(fw, dtype=np.float32) + .5) * (w / fw) - .5, (np.arange(fh, dtype=np.float32) + .5) * (h / fh) - .5)
    ax, ay, _ = source_points(H1, f1, x, y, w, h)
    more = cv2.remap(f2, (ax + .5) * (f2.shape[1] / w) - .5, (ay + .5) * (f2.shape[0] / h) - .5, cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE)
    back = np.linalg.inv(pixel_homography(H1, w, h)) @ np.stack([ax + more[..., 0], ay + more[..., 1], np.ones_like(ax)]).reshape(3, -1)
    back = (back[:2] / back[2]).reshape(2, fh, fw)
    return (both / both[2, 2]).astype(np.float32), np.dstack([back[0] - x, back[1] - y]).astype(np.float32)


def alignment_check(H, agree):
    """Why a donor's alignment can't be trusted, or None."""
    corners = np.array([[-1,-1,1],[-1,1,1],[1,-1,1],[1,1,1]]) @ H.T
    if not np.isfinite(corners).all() or np.min(corners[:,2]) < .75 or np.linalg.det(H) <= 0:
        return "invalid transform"
    if np.max(np.abs(corners[:,:2] / corners[:,2:] - np.array([[-1,-1],[-1,1],[1,-1],[1,1]]))) > .22:
        return "insufficient overlap"
    if math.isnan(agree):
        return "insufficient common tones"
    return "poor registration" if agree < MIN_AGREEMENT else None


def black_error(ref_iso, mov_iso, gain) -> float:
    """The most that black is off by between two frames: the read noise of both."""
    return math.sqrt(noise_model(ref_iso)[1]) + gain * math.sqrt(noise_model(mov_iso)[1])


def smooth_misfit(ref_4, mov_4, mov_max, moved, ref_iso, mov_iso, gain) -> np.ndarray:
    """How a frame still differs from the reference, evenly over an area, per cell of 32 pixels: the share by which
    it is brighter, and for each colour its offset in black.

    The shutter's edge, flare and a sensor close to clipping make one frame a few percent brighter. Black is off by
    up to a sigma of the read noise, and not alike all over the sensor. Neither is movement, and both are more than
    the noise of an average over a few pixels. What moved is narrower than the median's window, or differs
    by more than the limits: for brightness, that is where compute_v1_region_mask_gpu takes over.
    The share is measured where black hardly counts, and black where the share hardly does. Next to a
    bright sky, both together would be taken from the sky and be wrong for the roof.
    One share for all colours, from even patches only: the colour fringes along a roof gave a clipped sky a tint.
    The offset in black stays the same over some 300 pixels. Followed more closely, stripes of LED light would pass for it."""
    limit = black_error(ref_iso, mov_iso, gain)
    diff = mov_4 - ref_4
    # How bright it is there, from both frames by their noise at the brightness up to which black is measured. By
    # one alone, samples would count as dark because its own noise made them so, and that would pass for an offset.
    dark = torch.tensor(10 * limit)
    own, other = noise_variance(dark, ref_iso), gain ** 2 * noise_variance(dark / gain, mov_iso)
    level = F.avg_pool2d(ref_4 + own / (own + other) * diff, 5, stride=1, padding=2, count_include_pad=False)
    grey = level.mean(1, keepdim=True)
    known = (F.max_pool2d(ref_4.amax(1, keepdim=True), 3, 1, 1) < .9) & (F.max_pool2d(mov_max, 3, 1, 1) < .9) & (moved < .5)
    even = F.max_pool2d(grey, 5, 1, 2) < 1.5 * -F.max_pool2d(-grey, 5, 1, 2)

    def cells(top, bottom, use, least, most, wide, sigmas, enough=0.):
        """top / bottom, each summed over the samples in use: the median of wide x wide cells. Where it is over the limit, or
        there are none, it comes from the cells around, and fades out further away. Also how much was measured around there.
        enough: the share of the wide x wide cells that must have been measured for their median to count fully."""
        use = use.float()
        top, bottom, count = (F.avg_pool2d(t * use, 8) for t in (top, bottom, torch.ones_like(top)))
        value = F.pad(torch.where(count >= least, top / bottom.clamp_min(1e-9), torch.nan), (wide // 2,) * 4, value=torch.nan)
        value = value.unfold(2, wide, 1).unfold(3, wide, 1).flatten(4).nanmedian(-1).values[0].permute(1, 2, 0).cpu().numpy()
        part = F.avg_pool2d((count >= least).float(), wide, 1, wide // 2, count_include_pad=False)[0].permute(1, 2, 0).cpu().numpy()
        have = np.where(np.abs(value) < most, np.minimum(part / max(enough, 1e-9), 1), 0).astype(np.float32)
        value, fill, support = np.where(have > 0, value, 0).astype(np.float32), np.zeros_like(value), np.zeros_like(value)
        for sigma in sigmas:        # coarse to fine: each takes over where it has support
            n, d = (cv2.GaussianBlur(v, (0, 0), sigma, borderType=cv2.BORDER_REPLICATE).reshape(v.shape) for v in (value * have, have))
            fill = (n + .01 * fill) / (d + .01)
            support = np.maximum(support, np.minimum(d / .3, 1))
        return fill, support

    share, _ = cells(diff.mean(1, keepdim=True), ref_4.mean(1, keepdim=True), known & even & (grey > 20 * limit), .5, SMOOTH_LIMIT, 5, (8, 2, 1))
    there = F.interpolate(torch.from_numpy(share).permute(2, 0, 1)[None].to(diff), diff.shape[2:], mode="nearest")
    # What moved is wider than its mask, and has blurred edges. Dark clothes before a dark street passed for an offset, and
    # tinted a crowd purple. So black isn't measured near movement, and counts less the further away it was measured
    # and the less there was to measure: one gap in the movement gave a whole corner a purple tint.
    still = F.avg_pool2d((moved >= .5).float().reshape(1, 1, *moved.shape[-2:]), 72, 8, 32, count_include_pad=False)
    still = F.interpolate(still, moved.shape[-2:], mode="nearest") < .1
    black, support = cells(diff - there * level, torch.ones_like(diff), known & still & (level <= dark), .5, limit, 9, (16, 6), .5)
    return np.concatenate([share, black * support], axis=2)


def spread(cells, y, x, dev) -> tuple[torch.Tensor, torch.Tensor]:
    """smooth_misfit at rows y and columns x of the full-size frame. A cell's samples are its pixels 0, 4 to 28, so its centre is at 14."""
    x, y = np.meshgrid((np.asarray(x, np.float32) - 14) / 32, (np.asarray(y, np.float32) - 14) / 32)
    whole = torch.from_numpy(cv2.remap(cells, x, y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)).permute(2, 0, 1)[None].to(dev)
    return whole[:, :1], whole[:, 1:]


def agreement(base, donor, gain, base_iso, donor_iso, floor=.7, black=0., doubt=0.):
    """1 where a donor differs from the reference by no more than noise, 0 where it clearly does not.

    A donor that is a pixel out of register, or shows a leaf that moved, would blur what the
    reference already shows well. The deeper the shadow, the more noise and so the more slack.
    Where the reference clips it is only a lower limit: 0 for a donor clearly below floor times it.
    black: the offset of the donor in black, from smooth_misfit. doubt: how far off that may be."""
    low = base.amax(dim=1, keepdim=True)
    known = ((low < .9) & (donor.amax(dim=1, keepdim=True) < .97)).float()
    diff = donor * gain - base
    miss = diff.square().mean(dim=1, keepdim=True)
    own = (gain ** 2 * noise_variance(donor, donor_iso)).mean(dim=1, keepdim=True)
    noise = noise_variance(base, base_iso).mean(dim=1, keepdim=True) + own
    box = lambda t: average(t, 7)
    # A small share of the signal is allowed on top: the two gains never match exactly.
    slack = (.02 * low).square()
    expected = noise + slack
    noise, slack = box(noise * known), box(slack * known)
    # Capped, or one hot pixel would reject the donor that could hide it.
    ratio = box(torch.minimum(miss, 12 * expected) * known) / (noise + slack).clamp_min(1e-12)
    keep = ((3.5 - ratio) / 1.5).clamp(0, 1)
    support = box(known)
    # Pixel by pixel, a faint edge that moved hides in the noise, and shows in the calmer merge. Averaged over
    # the 7 x 7 it stands out: noise there is down to 4/49 (red and blue are measured at one pixel in four).
    # What exceeds three times that counts as an error of the donor, on top of its own noise. Judged over
    # 15 x 15: a single high average is a peak of the noise, and leaving the donor out there would bare it.
    count = support.clamp_min(1e-6)
    off = (box((diff - black) * known) / count).square().mean(dim=1, keepdim=True) - (3 * 4 / 49 * noise + slack) / count - doubt ** 2
    off = average(off, 15).clamp_min(0)
    calm_own = box(own * known) / count * 4 / 49
    keep = keep * calm_own / (calm_own + off).clamp_min(1e-12)
    keep = 1 - (1 - keep) * (support / .5).clamp(0, 1) * ((.92 - low) / .06).clamp(0, 1)
    near = ((base > .8) & (donor.amax(dim=1, keepdim=True) < .97)).float()
    if not near.any():
        return keep
    level = box(donor * gain * near) / box(base * near).clamp_min(1e-6)
    level = torch.where(box(near) > 0, level, 1.).amin(dim=1, keepdim=True)
    return keep * (1 - (1 - ((level - floor + .1) / .2).clamp(0, 1)) * ((low - .8) / .06).clamp(0, 1))


def uneven_exposure(miss, y, x, h, w) -> np.ndarray:
    """What a straight fit leaves of the exposure difference, in stops per cell of the frame.

    At 1/8000 s one corner was still 0.4 stops off, and highlights filled in there came out too
    bright, with a visible edge. Smoothed over an eighth and then a sixteenth of the frame: any finer
    and it would explain away an object that moved."""
    rows, cols = -(-h // UNEVEN_CELL), -(-w // UNEVEN_CELL)
    cell = y // UNEVEN_CELL * cols + x // UNEVEN_CELL
    total = lambda v: np.bincount(cell, v, rows * cols).reshape(rows, cols) / UNEVEN_CELL ** 2
    uneven = np.zeros((rows, cols))
    for _ in range(4):
        # Samples further off show something else, or something that moved.
        weight = (np.abs(miss) < .6) / np.maximum(np.abs(miss - uneven.ravel()[cell]), .05)
        num, den, fill = total(weight * miss), total(weight), np.zeros((rows, cols))
        for share in (8, 16):       # coarse to fine: the finer one takes over where it has support
            n, d = (cv2.GaussianBlur(v, (0, 0), max(max(rows, cols) / share, .6)) for v in (num, den))
            fill = (n + .5 * fill) / (d + .5)
        uneven = np.clip(fill, -UNEVEN_LIMIT, UNEVEN_LIMIT)
    return uneven


def exposure_match(ref_4, mov_4, nominal: float, ref_iso, mov_iso) -> tuple[tuple[np.ndarray, np.ndarray], int]:
    """How much brighter than its exposure says a donor must be made, and how many samples say so.
    In stops: (constant, per frame width, per frame height) from the centre, and uneven_exposure on top.

    At 1/8000 s the shutter let through 0.8 stops less than nominal, and not evenly across the
    frame. ISO 12800 was a quarter stop off."""
    pool = lambda t: F.avg_pool2d(t, 4)
    a, b = pool(luma(ref_4)), pool(luma(mov_4)) * nominal
    clear = (F.max_pool2d(ref_4.amax(1, keepdim=True), 4) < .85) & (F.max_pool2d(mov_4.amax(1, keepdim=True), 4) < .85)
    noise = lambda v, gain, iso: (gain ** 2 * noise_variance(v / gain, iso) / 8).sqrt()
    clear &= (a > 8 * noise(a, 1.0, ref_iso)) & (b > 8 * noise(b, nominal, mov_iso))
    # Even patches only: on an edge the smallest misfit changes the ratio.
    flat = lambda t: F.max_pool2d(t, 3, 1, 1) < 1.5 * -F.max_pool2d(-t, 3, 1, 1)
    clear &= flat(a) & flat(b)
    y, x = torch.nonzero(clear[0, 0], as_tuple=True)
    count, none = len(y), (np.zeros(3), np.zeros((1, 1)))
    if count < 400:
        return none, count
    h, w = a.shape[2:]
    r = torch.log2(a[0, 0, y, x] / b[0, 0, y, x]).cpu().numpy().astype(np.float64)
    M = np.stack([np.ones(count), (x.cpu().numpy() + .5) / w - .5, (y.cpu().numpy() + .5) / h - .5], axis=1)
    ridge = np.diag([0, 1, 1]) * count * .02     # no slope from a corner of the frame
    fit = np.array([np.median(r), 0, 0])
    for _ in range(12):
        miss = np.abs(r - M @ fit)
        weight = 1 / np.maximum(miss, .03)
        fit = np.linalg.solve((M * weight[:, None]).T @ M + ridge * weight.mean(), (M * weight[:, None]).T @ r)
    if abs(fit[0]) > 1.5 or np.abs(fit[1:]).max() > 1.5 or np.median(np.abs(r - M @ fit)) > .3:
        return none, count
    return (fit, uneven_exposure(r - M @ fit, y.cpu().numpy(), x.cpu().numpy(), h, w)), count


def gain_field(nominal, match, y, x, h, w, dev) -> torch.Tensor:
    """The donor's gain at rows y and columns x of an h x w frame, as (1, 1, rows, columns)."""
    fit, uneven = match
    cell = 16 * UNEVEN_CELL     # pixels: exposure_match has one sample for every 16
    across = np.stack([np.interp((np.asarray(x) + .5) / cell - .5, np.arange(uneven.shape[1]), row) for row in uneven])
    at = np.clip((np.asarray(y) + .5) / cell - .5, 0, len(uneven) - 1)
    top = np.minimum(at.astype(int), max(len(uneven) - 2, 0))
    part = torch.as_tensor(at - top, dtype=torch.float32, device=dev)[:, None]
    across = torch.as_tensor(across, dtype=torch.float32, device=dev)
    rest = across[top] * (1 - part) + across[np.minimum(top + 1, len(uneven) - 1)] * part
    v = (torch.as_tensor(y, dtype=torch.float32, device=dev) + .5) / h - .5
    u = (torch.as_tensor(x, dtype=torch.float32, device=dev) + .5) / w - .5
    return (nominal * 2 ** (fit[0] + fit[1] * u[None, :] + fit[2] * v[:, None] + rest))[None, None].float()


def steady_lamps(ref_4, mov_4_lin, mov_4_max, floor) -> np.ndarray:
    """What clips in the reference and in a darker frame too, with the glow around it.

    That bright in both frames, it is a lamp or the sun and hasn't moved. The glow is what clips in the
    reference next to it, up to 130 pixels away, unless the darker frame shows something darker there."""
    clipped = ref_4.amax(1) >= .98
    lamp = (clipped & (mov_4_max[:, 0] >= .98))[0].cpu().numpy()
    steady = (clipped & ~((ref_4 > .86) & (mov_4_lin < floor * ref_4)).any(1))[0].cpu().numpy()
    lit = cv2.morphologyEx(lamp.astype(np.uint8), cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))    # no stuck pixels
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    for _ in range(8):
        lit = cv2.dilate(lit, disk) * steady
    return lamp | (lit > 0)


def level_highlights(estimate, base, measured_4, sure) -> None:
    """Raise estimated highlights to the brightness measured around them, in place.

    An estimate knows that a sky is brighter than the clip point, but not by how much. Where a moving
    head hides that sky in the darkest frame, it would leave a dim patch in the shape of the head."""
    H, W = base.shape[:2]
    clipped = base[::4, ::4].max(axis=-1) >= pano_render.CLIP
    use = (clipped & sure).astype(np.float32)
    if use.sum() < 50:
        return
    guess = estimate[::4, ::4]
    ratio = np.log2(np.clip(measured_4 / np.maximum(guess, 1e-3), 1, 64)) * use[..., None]
    fill = np.full_like(ratio, 0)
    h, w = use.shape
    for sigma in (256, 64, 16, 4):      # coarse to fine: each scale takes over where it has support
        k = max(1, sigma // 4)
        small = (max(1, w // k), max(1, h // k))
        n, d = (cv2.GaussianBlur(cv2.resize(v, small, interpolation=cv2.INTER_AREA), (0, 0), sigma / k) for v in (ratio, use))
        fill = (n + .01 * cv2.resize(fill, small, interpolation=cv2.INTER_LINEAR)) / (d[..., None] + .01)
    ys, xs = np.nonzero(base.max(axis=-1) >= .9)
    raise_by = cv2.resize(fill, (W, H), interpolation=cv2.INTER_LINEAR)[ys, xs]
    fade = np.clip((base[ys, xs].max(axis=-1) - .9) / (pano_render.CLIP - .9), 0, 1)[:, None]
    estimate[ys, xs] *= 2 ** (raise_by * fade)


def average(x, size):
    """Mean over size x size pixels, fewer at the borders. In two passes: one pass takes size / 2 times as long."""
    x = F.avg_pool2d(x, (size, 1), stride=1, padding=(size // 2, 0), count_include_pad=False)
    return F.avg_pool2d(x, (1, size), stride=1, padding=(0, size // 2), count_include_pad=False)


def worth(level, gain, iso, ref_iso):
    """How much more a frame's sample is worth than the reference's: the inverse of its noise variance.

    level: the frame's own brightness there. gain: what makes it as bright as the reference.
    Most brackets are shot on auto ISO, which adds no light. A frame three stops brighter can hold no more light
    than the reference and only help near black, and one three stops darker can hold nearly as much."""
    return noise_variance(level * gain, ref_iso) / (gain ** 2 * noise_variance(level, iso))


def even_grain(merged, local, variance, could, clear):
    """Bring the grain down to that of the surroundings where a frame was left out because something moved.

    Only the reference shows what moved, so its noise stood out there as coloured specks in deep shadow. This
    takes away no more than the missing frames would have, and only where all there is looks like noise.
    local: merged, blurred by 2.5 pixels. variance: of the noise in the merge. could: the same if nothing had moved. clear: 0 where not to."""
    least = (could / variance.clamp_min(1e-20)).clamp(0, 1).sqrt()
    if not (least < .99).any():       # any higher, and neighbouring strips would differ
        return merged
    fine = merged - local
    busy = average((fine.square() / variance.clamp_min(1e-20)).mean(dim=1, keepdim=True), 7)
    flat = ((2 - busy) / .7).clamp(0, 1) * clear
    return torch.where(least < 1, local + fine * (1 - flat * (1 - least)), merged)


def pick_reference(frames: list[FrameInfo]) -> int:
    """The frame the others are fitted to, from darkest to brightest: the middle one, unless it is mostly
    clipped or lost in noise and another shows much more of the scene."""
    def readable(f):
        h, w = f.img.shape[:2]
        small = cv2.resize(f.img, (max(1, w // 8), max(1, h // 8)), interpolation=cv2.INTER_AREA)
        green = small[..., 1]
        return float(((small.max(axis=-1) < .95) & (green > np.sqrt(noise_variance(green, f.iso)))).mean())
    scores = [readable(f) for f in frames]
    middle, best = len(frames) // 2, int(np.argmax(scores))
    return best if scores[middle] < .5 and scores[best] > scores[middle] + .2 else middle


def merge_n_frames_gpu(frames: list[FrameInfo], dev: torch.device, *, evidence=None) -> tuple[np.ndarray, dict]:
    """Align, deghost, and merge N exposure-bracketed frames into a linear float32 HDR image."""
    frames = sorted(frames, key=lambda f: f.ev_log2)
    ref_idx = pick_reference(frames)
    ref = frames[ref_idx]
    base_np = ref.img
    H, W, _ = base_np.shape

    t0 = time.perf_counter()
    ds = 4
    ref_4 = torch.from_numpy(np.ascontiguousarray(base_np[::ds, ::ds])).permute(2, 0, 1).unsqueeze(0).to(dev)

    skipped = {}
    aligned_meta = []  # per non-ref frame: (index, (H_np, offsets), (nominal gain, exposure match, floor, smooth_misfit), ev_rel, mask_q, shift_info)

    def fit(target, fr):
        """fr fitted to another frame: (homography, offsets), measurements, problem or None."""
        nom_gain = float(2.0 ** (target.ev_log2 - fr.ev_log2))
        # The number of threads decides how sums round. Where a person and the view behind them moved
        # apart, that alone tipped the fit from one to the other, so it is the same on every machine.
        threads = torch.get_num_threads()
        torch.set_num_threads(SOLVE_THREADS)
        try:
            H_np, info = solve_homography_gpu(target.img, fr.img, dev, gain_init=nom_gain, iso_ref=target.iso, iso_mov=fr.iso)
        finally:
            torch.set_num_threads(threads)
        offsets, agree = local_offsets(target.img, fr.img, H_np, nom_gain, target.iso, fr.iso)
        info["agree"] = None if math.isnan(agree) else round(agree, 3)
        return (H_np, offsets), info, alignment_check(H_np, agree)

    # Outward from the reference, so that a frame too dark or bright to compare with it can go
    # through the last one that lined up.
    placed = {}
    highlights = None       # the darkest aligned frame at 1/4 of the size, and where it can be trusted
    for idx in sorted((i for i in range(len(frames)) if i != ref_idx), key=lambda i: abs(i - ref_idx)):
        fr = frames[idx]
        ev_rel = fr.ev_log2 - ref.ev_log2  # negative = darker, positive = brighter
        nom_gain = float(2.0 ** (-ev_rel))
        place, shift_info, issue = fit(ref, fr)
        between = [i for i in placed if (i - ref_idx) * (idx - ref_idx) > 0]
        if issue and between:
            step = max(between, key=lambda i: abs(i - ref_idx))
            onward, shift_info, issue = fit(frames[step], fr)
            place = through(placed[step], onward, W, H)
            shift_info["through"] = frames[step].path.name
        if issue:
            skipped[fr.path.name] = issue
            continue
        placed[idx] = place
        H_np, offsets = place
        shift_info["local_px"] = [round(float(v), 1) for v in np.percentile(np.hypot(*offsets[::4, ::4].reshape(-1, 2).T), (50, 95))]

        # The aligned frame at 1/4 of the size, for gain calibration and v1_region deghosting
        x4, y4 = np.meshgrid(np.arange(0, W, ds, dtype=np.float32), np.arange(0, H, ds, dtype=np.float32))
        sx, sy, inside4 = source_points(H_np, offsets, x4, y4, W, H)
        m4_al = cv2.remap(fr.img, sx, sy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        m4_al = torch.from_numpy(m4_al).permute(2, 0, 1).unsqueeze(0).to(dev)

        match, samples = exposure_match(ref_4, m4_al, nom_gain, ref.iso, fr.iso)
        shift_info["exposure"] = [round(float(v), 2) for v in match[0]]
        shift_info["uneven"] = round(float(np.abs(match[1]).max()), 2)
        gain = gain_field(nom_gain, match, np.arange(0, H, ds), np.arange(0, W, ds), H, W, dev)

        m4_max = m4_al.max(dim=1, keepdim=True).values
        variance = noise_variance(ref_4, ref.iso) + gain ** 2 * noise_variance(m4_al, fr.iso)
        # Without a measured exposure, allow for a shutter that is 0.8 stops off.
        floor = .7 if samples >= 400 else .5
        mask_q = compute_v1_region_mask_gpu(ref_4, m4_al * gain, m4_max, ev_rel > 0, variance, floor)
        misfit = smooth_misfit(ref_4, m4_al * gain, m4_max, torch.from_numpy(mask_q).to(dev), ref.iso, fr.iso, nom_gain)
        if ev_rel < 0 and all(fr.ev_log2 <= frames[i].ev_log2 for i in placed):
            # Its edges can make a lamp pass for something that moved. It would then be guessed, and end
            # up darker than its own glow.
            mask_q[steady_lamps(ref_4, m4_al * gain, m4_max, floor) & inside4] = 0
            sure = inside4 & (m4_max[0, 0].cpu().numpy() < .95) & (mask_q < .01)
            share = spread(misfit, np.arange(0, H, ds), np.arange(0, W, ds), dev)[0]
            highlights = (m4_al * gain / (1 + share))[0].permute(1, 2, 0).cpu().numpy(), sure
        del m4_al
        aligned_meta.append((idx, place, (nom_gain, match, floor, misfit), ev_rel, mask_q, shift_info))

    if not aligned_meta:
        raise ValueError("The frames don't line up: " + ", ".join(f"{k} {v}" for k, v in skipped.items()))
    del ref_4
    torch.cuda.empty_cache()
    if dev.type == "cuda": torch.cuda.synchronize()
    t_align_mask = time.perf_counter() - t0

    # Strip-tiled full-res GPU merge (< 1 GB VRAM)
    t1 = time.perf_counter()
    # Highlights come from the darkest frame that lines up. What clips there too, or where that frame
    # doesn't reach, is estimated from the channels that survived, down to a neutral white.
    darkest = min([ref_idx] + [m[0] for m in aligned_meta], key=lambda i: frames[i].ev_log2)
    burnt = (frames[darkest].img.max(axis=-1) >= .995).astype(np.float32)
    fallback = base_np.copy()
    pano_render.recover_highlights(fallback, ref.as_shot_neutral)
    if highlights is not None:
        level_highlights(fallback, base_np, *highlights)
    if darkest != ref_idx:
        pano_render.recover_highlights(frames[darkest].img, ref.as_shot_neutral)
    hdr_np = np.empty_like(base_np)
    unrecovered = 0
    # The scheduler's profile for merges allows 2 GB. A strip of 384 takes 2.4 with torch's cache, 192 takes 1.3.
    strip_h = 192 if dev.type == "cuda" else 384
    pad = 24                # agreement and even_grain look 21 pixels away
    # Black of the reference is off by up to its read noise, mostly in red. Wherever only the reference is used, that
    # tinted the deepest shadows teal. A brighter frame knows black better by as much as it is brighter.
    read = noise_model(ref.iso)[1]
    trust = {m[0]: read / (read + m[2][0] ** 2 * noise_model(frames[m[0]].iso)[1]) for m in aligned_meta}
    truest = max(trust, key=trust.get)
    black_limit = {m[0]: black_error(ref.iso, frames[m[0]].iso, m[2][0]) for m in aligned_meta}
    mask_tensors = {idx: torch.from_numpy(mq).unsqueeze(0).unsqueeze(0).to(dev) for idx, _, _, _, mq, _ in aligned_meta}

    with torch.no_grad():
        for y0 in range(0, H, strip_h):
            y1 = min(H, y0 + strip_h)
            py0, py1 = max(0, y0 - pad), min(H, y1 + pad)
            sh = py1 - py0

            smooth = {m[0]: spread(m[2][3], np.arange(py0, py1), np.arange(W), dev) for m in aligned_meta}
            base = torch.from_numpy(np.ascontiguousarray(base_np[py0:py1])).permute(2, 0, 1).unsqueeze(0).to(dev)
            shade = average(base.mean(dim=1, keepdim=True), 7)
            # Brighter than where it was measured, the offset is a guess, and hardly matters.
            smooth = {i: (share, black * (2 - shade / (10 * black_limit[i])).clamp(0, 1)) for i, (share, black) in smooth.items()}
            lift = smooth[truest][1] * trust[truest]
            base = base + lift
            base_max = base.max(dim=1, keepdim=True).values
            # Exclude saturation per sample, even when the moving frame is darker.
            # If nobody can supply a reliable pixel retain the reference unchanged.
            w_base = ((.995 - base_max) / .18).clamp(0, 1)
            highlight = ((base_max - .60) / .25).clamp(0, 1)
            num = base * w_base
            den = w_base.clone()
            measured = w_base.clone()      # the part of den that no estimate went into
            could = w_base.clone()         # what den would be if nothing had moved
            variance = w_base.square()
            dark = torch.zeros_like(den)
            bright = torch.zeros_like(den)
            protected = torch.zeros_like(den)
            for idx, (H_np, offsets), (nom_gain, match, floor, _), ev_rel, _, _ in aligned_meta:
                donor, inside = warp_strip(frames[idx].img, H_np, py0, py1, dev, offsets)
                # Resampling rings around lamps. Real values don't go below black by more than noise.
                donor.clamp_(min=-6 * math.sqrt(noise_model(frames[idx].iso)[1]))
                peak = donor.amax(dim=1, keepdim=True)
                share, black = smooth[idx]
                # The donor as bright as the reference around there.
                gain = gain_field(nom_gain, match, np.arange(py0, py1), np.arange(W), H, W, dev) / (1 + share)
                # Use a fixed upsampling scale so feathering is continuous across strips.
                mask = F.interpolate(mask_tensors[idx][:, :, py0//ds:(py1+ds-1)//ds],
                                     scale_factor=ds, mode="bilinear", align_corners=False)[:, :, :sh, :W]
                if idx == darkest:
                    eligible = inside.float()
                elif ev_rel > 0:
                    # Keep clear of the ringing and false colour around clipped spots.
                    near = F.max_pool2d(peak, 5, stride=1, padding=2)
                    eligible = inside * ((.995 - near) / .12).clamp(0, 1)
                else:
                    eligible = inside * ((.995 - peak) / .12).clamp(0, 1)
                if ev_rel <= 0:
                    # A darker frame's error in black grows by the gain. At the same ISO as the reference, that tinted the shadows
                    # of a sunset purple. It counts where the picture is too bright for that to matter, or if it knows black well.
                    knows = min(1., max(0., (trust[idx] - .1) / .1))
                    eligible = eligible * torch.maximum(highlight, (shade / (10 * black_limit[idx]) - 1).clamp(knows, 1))
                # The inspection maps show a darker frame only in the highlights it is there for.
                protected = torch.maximum(protected, eligible * mask * (1 if ev_rel > 0 else highlight))
                # From the brightness around the pixel. Its own would favour the brighter half of the noise.
                level = average(peak, 7).clamp_min(0)
                value = worth(level, nom_gain, frames[idx].iso, ref.iso)
                could.add_(eligible * value)
                w = eligible * (1 - mask) * value
                w = w * agreement(base, donor, gain, ref.iso, frames[idx].iso, floor, black - lift, black_limit[idx] / 2)
                donor = donor * gain - (black - lift)       # as bright as the reference, and with the same black
                num.addcmul_(donor, w)
                den.add_(w)
                measured.add_(w * (1 - warp_strip(burnt, H_np, py0, py1, dev, offsets)[0].clamp(0, 1)) if idx == darkest else w)
                variance.add_(w.square() / value)
                (bright if ev_rel > 0 else dark).add_(w)
                del donor, peak, level, value, mask, w, eligible, inside

            rest = torch.from_numpy(fallback[py0:py1]).permute(2, 0, 1).unsqueeze(0).to(dev)
            out = torch.where(den > 1e-6, num / den.clamp_min(1e-6), rest)
            local = blur2d(out, 2.5)
            grain = noise_variance(local, ref.iso)
            out = even_grain(out, local, grain * variance / den.square().clamp_min(1e-10), grain / could.clamp_min(1e-6), ((.8 - base_max) / .1).clamp(0, 1))
            iy0, iy1 = y0 - py0, y1 - py0
            unrecovered += int((measured[:, 0, iy0:iy1, :] <= 1e-6).sum())
            if evidence is not None:
                shadow = luma(base) < .03
                clipped = base_max >= .995
                valid = measured > 1e-6
                effective = den.square() / variance.clamp_min(1e-10)
                stops = torch.log2(effective.clamp_min(1)) * shadow * valid
                maps = torch.cat((clipped & valid, shadow * bright / den.clamp_min(1e-6),
                                  protected, clipped, luma(base) < .002, clipped & ~valid,
                                  stops, dark / den.clamp_min(1e-6) * highlight), dim=1)
                evidence.append(F.avg_pool2d(maps[:, :, iy0:iy1], ds, ceil_mode=True)[0].cpu().numpy())
            hdr_np[y0:y1] = out[:, :, iy0:iy1, :].squeeze(0).permute(1, 2, 0).cpu().numpy()
            del base, base_max, num, den, measured, rest, out
        if dev.type == "cuda": torch.cuda.synchronize()

    del mask_tensors
    torch.cuda.empty_cache()
    t_merge = time.perf_counter() - t1

    stats = {
        "n_frames": len(frames),
        "ref_frame": ref.path.name,
        "excluded": skipped,
        "align_mask_s": round(t_align_mask, 2),
        "merge_s": round(t_merge, 2),
        "motion_pct": {frames[idx].path.name: round(float(mq.mean() * 100.0), 1) for idx, _, _, _, mq, _ in aligned_meta},
        "shifts": {frames[idx].path.name: info for idx, _, _, _, _, info in aligned_meta},
        "estimated_pct": round(unrecovered / (H * W) * 100, 3),
        "hdr_max": round(float(hdr_np.max()), 3),
    }
    return hdr_np, stats


def write_hdr_dng(out_path: Path, hdr_f32: np.ndarray, ref: FrameInfo, frames: list[FrameInfo]) -> None:
    """Store the merge as 16-bit floats, bit-exact, in the layout of Lightroom's own HDR merges:
    everything fits under the white level, and BaselineExposure puts the brightness back."""
    stops = min(max(math.ceil(math.log2(max(float(hdr_f32.max()), 1e-6))), 0), 10)
    pixels = np.clip(hdr_f32 * np.float32(linear_dng.FLOAT_WHITE / 2 ** stops), -65504, 65504).astype(np.float16)
    # Noise near white comes from the darkest frame, near black from the brightest.
    dark, bright = min(frames, key=lambda f: f.ev_log2), max(frames, key=lambda f: f.ev_log2)
    noise = (2 ** (ref.ev_log2 - dark.ev_log2 - stops) / noise_model(dark.iso)[0],
             4 ** (ref.ev_log2 - bright.ev_log2 - stops) * noise_model(bright.iso)[1])
    linear_dng.write_dng(out_path, pixels, neutral=ref.as_shot_neutral, exposure=stops, noise=noise, source=ref.path,
                         profile=camera_profile(ref.make, ref.model, ref.rgb_xyz_matrix),
                         software="CullingBay HDR v5", workers=8)


def merge_bracket_to_dng(raw_paths: list[Path], out_path: Path, device: str = "cuda") -> dict:
    if len(raw_paths) < 2:
        raise ValueError("Need at least 2 bracket frames to merge")
    # The decoded frames wait on disk, half a gigabyte each. In memory, five of them and the alignment
    # passed the ingest job's 6 GB.
    with tempfile.TemporaryDirectory(prefix="hdr-") as tmp:
        return _merge_bracket(raw_paths, out_path, device, Path(tmp))


def _merge_bracket(raw_paths: list[Path], out_path: Path, device: str, work: Path) -> dict:
    dev = torch.device(device if torch.cuda.is_available() else "cpu")

    t_total = time.perf_counter()
    t0 = time.perf_counter()
    metas = pano_render.read_frames(raw_paths)
    flip = pano_render.common_flip(metas)

    def decode(job):
        i, path = job
        img, neutral, matrix = decode_camera_linear(path, flip, metas[i].iso)
        np.save(work / f"{i}.npy", img)
        del img
        # "c": changes stay in memory, and only the parts that change take any.
        return np.asarray(np.load(work / f"{i}.npy", mmap_mode="c")), neutral, matrix

    with ThreadPoolExecutor(max_workers=2) as ex:       # each takes over 1 GB while it runs
        decoded = list(ex.map(decode, enumerate(raw_paths)))
    t_decode = time.perf_counter() - t0

    frames = []
    for p, meta, (img, asn, xyz) in zip(raw_paths, metas, decoded, strict=True):
        frames.append(FrameInfo(path=p, ev_log2=float(np.log2(meta.exposure)), make=meta.make, model=meta.model,
                                as_shot_neutral=asn, rgb_xyz_matrix=xyz, iso=meta.iso, img=img))
    if len({f.img.shape for f in frames}) > 1:
        raise ValueError("The bracket's frames differ in size")

    evidence = []
    hdr_cam, stats = merge_n_frames_gpu(frames, dev, evidence=evidence)
    ref = next(f for f in frames if f.path.name == stats["ref_frame"])
    stats["base_iso"] = int(round(ref.iso))
    if ref.img is not None:
        ref_luma = ref.img[::4, ::4].mean(axis=-1)
        stats["base_dark_pct"] = round(float((ref_luma < 0.03).mean() * 100.0), 1)

    t_w = time.perf_counter()
    write_hdr_dng(out_path, hdr_cam, ref, [f for f in frames if f.path.name not in stats["excluded"]])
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
