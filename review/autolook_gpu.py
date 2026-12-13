"""Standalone Torch prototype for the full-resolution Auto look."""

from collections.abc import Sequence
from time import perf_counter

import numpy as np

if __package__:
    from .autolook import _SRGB, AutoPlan, AutoSettings, FaceBox, plan_auto_look
else:
    from autolook import _SRGB, AutoPlan, AutoSettings, FaceBox, plan_auto_look


def _fast_blur(plane, kernel, passes):
    from torch.nn.functional import conv2d, pad

    out = plane[None, None]
    horizontal = kernel.reshape(1, 1, 1, 5)
    vertical = kernel.reshape(1, 1, 5, 1)
    for _ in range(passes):
        out = conv2d(pad(out, (2, 2, 0, 0), mode="replicate"), horizontal)
        out = conv2d(pad(out, (0, 0, 2, 2), mode="replicate"), vertical)
    return out[0, 0]


def _render_tile(tile, curve, plan, effective_boost, small, medium, kernel):
    import torch

    r, g, b = tile
    luma = g + 0.2126 * (r - g) + 0.0722 * (b - g)
    tone = curve[(luma.clamp(0.0, 1.0) * 65535).to(torch.int32)]

    if plan.do_local:
        a_tile, b_tile = small
        base = (a_tile * tone + b_tile).clamp(0.0, 1.0)
        detail = tone - base
        tone0 = tone
        if plan.shadow_str > 1e-4:
            shadow_zone = ((0.40 - base) / 0.40).clamp(0.0, 1.0) * ((base - 0.05) / 0.10).clamp(0.0, 1.0)
            tone = tone + plan.shadow_str * shadow_zone * (0.42 - base)
        if plan.hi_str > 1e-4:
            hi_zone = ((base - 0.82) / 0.18).clamp(0.0, 1.0)
            tone = tone - plan.hi_str * hi_zone * (base - 0.80)
        if plan.clarity_str > 1e-4:
            mid_zone = ((base - 0.04) / 0.12).clamp(0.0, 1.0) * ((0.96 - base) / 0.14).clamp(0.0, 1.0)
            tone = tone + plan.clarity_str * mid_zone * detail
        if plan.shd_clarity_str > 1e-4:
            shd_c_zone = ((0.40 - base) / 0.35).clamp(0.0, 1.0) * ((base - 0.015) / 0.04).clamp(0.0, 1.0)
            tone = tone + plan.shd_clarity_str * shd_c_zone * detail
        if plan.do_med_tex:
            a_m, b_m = medium
            base_m = (a_m * tone0 + b_m).clamp(0.0, 1.0)
            detail_m = tone0 - base_m
            shd_m_zone = ((base - 0.015) / 0.04).clamp(0.0, 1.0) * ((0.55 - base) / 0.25).clamp(0.25, 1.0)
            tone = tone + plan.shd_tex_str * shd_m_zone * detail_m
        tone.clamp_(0.0, 1.0)

    if plan.do_sharpen:
        hf = tone - _fast_blur(tone, kernel, plan.sharp_passes)
        thresh = plan.sharp_thresh
        coring = ((hf.abs() - thresh) / max(thresh, 0.003)).clamp(0.0, 1.0)
        l_mask = ((tone - plan.sharp_l_floor) / 0.12).clamp(0.25, 1.0) * ((0.98 - tone) / 0.08).clamp(0.2, 1.0)
        tone = (tone + plan.sharpen_str * coring * l_mask * hf).clamp(0.0, 1.0)

    high_c = torch.maximum(torch.maximum(r, g), b)
    low_c = torch.minimum(torch.minimum(r, g), b)
    muted = 1.0 - (high_c - low_c) / high_c.clamp_min(1e-6)
    gain = (tone / luma.clamp_min(1e-6)).clamp_max(4.0)
    is_skin = (
        ((r - g) / 0.12).clamp(0.0, 1.0)
        * ((g - b) / 0.10).clamp(0.0, 1.0)
        * ((tone - 0.30) / 0.20).clamp(0.0, 1.0)
        * ((0.85 - tone) / 0.20).clamp(0.0, 1.0)
    )
    gain *= 1.0 + effective_boost * (0.45 + 0.55 * muted.square()) * (1.0 - 0.25 * is_skin)
    max_gain = torch.minimum(
        (1.0 - tone) / (high_c - luma).clamp_min(1e-6),
        tone / (luma - low_c).clamp_min(1e-6),
    )
    knee_g = 0.85 * max_gain
    above_g = (gain - knee_g).clamp_min(0.0)
    span_g = (max_gain - knee_g).clamp_min(1e-6)
    gain = torch.minimum(gain, knee_g) + span_g * (1.0 - torch.exp(-above_g / span_g))

    tile.sub_(luma).mul_(gain)
    if plan.do_chroma_dn:
        dn_mask = ((0.30 - tone) / 0.30).clamp(0.0, 1.0) * plan.dn_scale
        r += dn_mask * (_fast_blur(r, kernel, 2) - r)
        b += dn_mask * (_fast_blur(b, kernel, 2) - b)
        g.copy_(-(0.2126 * r + 0.0722 * b) / 0.7152)

    return tile.add_(tone).clamp_(0.0, 1.0).mul_(255.0)


def apply_auto_look_torch(
    rgb: np.ndarray, plan: AutoPlan, settings: AutoSettings, *, device="cuda", tile_rows=None,
) -> np.ndarray:
    """Apply the look in float32 on the given Torch device and return host RGB."""
    return _apply_auto_look_torch(rgb, plan, settings, device=device, tile_rows=tile_rows)


def _apply_auto_look_torch(rgb, plan, settings, *, device, tile_rows=None, timings=None,
                           return_tensor=False):
    """Render to host RGB or a device tensor, with optional stage timings in milliseconds."""
    import torch
    from torch.nn.functional import interpolate

    device = torch.device(device)
    h, w = rgb.shape[:2]
    if tile_rows is None:
        tile_rows = 128
    if tile_rows < 1:
        raise ValueError("tile_rows must be positive")

    def timestamp():
        if device.type == "cuda":
            torch.cuda.synchronize(device)
        return perf_counter()

    if timings is not None:
        start = timestamp()

    if isinstance(rgb, np.ndarray):
        if any(stride < 0 for stride in rgb.strides) or not rgb.flags.writeable:
            rgb = rgb.copy()
        rgb = torch.from_numpy(rgb)
    frame = rgb.to(device, non_blocking=True)
    srgb = torch.from_numpy(_SRGB).to(device, non_blocking=True)
    curve = torch.from_numpy(plan.curve).to(device, dtype=torch.float32, non_blocking=True)
    maps = [
        torch.from_numpy(np.stack((a, b))).to(device, non_blocking=True) if a is not None else None
        for a, b in ((plan.mean_a_s, plan.mean_b_s), (plan.mean_a_m, plan.mean_b_m))
    ]
    if timings is not None:
        uploaded = timestamp()

    # Four full-size float32 maps plus uint16 input and uint8 output use about
    # 1.05 GB at 42 MP. Remaining float32 work is limited to one padded tile.
    small, medium = [
        interpolate(pair[None], size=(h, w), mode="bilinear", align_corners=False)[0]
        if pair is not None else None
        for pair in maps
    ]
    kernel = torch.tensor([1, 4, 6, 4, 1], dtype=torch.float32, device=device) / 16
    out = torch.empty((h, w, 3), dtype=torch.uint8, device=device)
    effective_boost = settings.color_boost * (1.0 - 0.20 * plan.flat)
    for y0 in range(0, h, tile_rows):
        y1 = min(h, y0 + tile_rows)
        py0, py1 = max(0, y0 - plan.pad), min(h, y1 + plan.pad)
        raw_tile = frame[py0:py1].permute(2, 0, 1)
        tile = _render_tile(
            srgb[raw_tile.to(torch.int32)], curve, plan, effective_boost,
            small[:, py0:py1] if small is not None else None,
            medium[:, py0:py1] if medium is not None else None,
            kernel,
        )
        out[y0:y1].copy_(tile[:, y0 - py0:y1 - py0].round_().permute(1, 2, 0))
        del tile

    if timings is not None:
        computed = timestamp()
        timings.update(upload=(uploaded - start) * 1000, compute=(computed - uploaded) * 1000)
    if return_tensor:
        return out
    result = out.cpu().numpy()
    if timings is not None:
        timings["download"] = (timestamp() - computed) * 1000
    return result


def auto_look_gpu(
    rgb: np.ndarray, settings: AutoSettings = AutoSettings(), *,
    faces: Sequence[FaceBox] | None = None, device="cuda",
) -> np.ndarray:
    """Plan on the CPU and render on the selected Torch device."""
    return apply_auto_look_torch(rgb, plan_auto_look(rgb, settings, faces=faces), settings, device=device)
