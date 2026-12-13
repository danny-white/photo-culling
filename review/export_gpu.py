"""Torch finishing operations for the mobile RGB export prototype."""

from functools import lru_cache
from math import ceil, floor, pi, sin, sqrt
from time import perf_counter

import numpy as np
import torch
from PIL import Image

from .autolook import output_sharpen
from .autolook_gpu import _apply_auto_look_torch

# Pillow's 8-bit Lanczos resampler uses 22 fractional bits.
_LANCZOS_BITS = 22
_BOX_BITS = 24


def _thumbnail_size(width, height, edge):
    aspect = width / height
    if aspect <= 1:
        size = edge * aspect
        width = max(1, min(floor(size), ceil(size), key=lambda n: abs(aspect - n / edge)))
        return width, edge
    size = edge / aspect
    height = max(1, min(floor(size), ceil(size), key=lambda n: abs(aspect - edge / n) if n else 0))
    return edge, height


def _sinc(x):
    return sin(pi * x) / (pi * x) if x else 1.0


@lru_cache(maxsize=32)
def _lanczos_coefficients(source, target, extent):
    scale = extent / target
    filter_scale = max(scale, 1)
    support = 3 * filter_scale
    rows = []
    for out in range(target):
        center = (out + 0.5) * scale
        first = max(0, int(center - support + 0.5))
        stop = min(source, int(center + support + 0.5))
        positions = [(i - center + 0.5) * (1 / filter_scale) for i in range(first, stop)]
        weights = [_sinc(x) * _sinc(x / 3) if -3 <= x < 3 else 0.0 for x in positions]
        total = sum(weights)
        fixed = [w / total * (1 << _LANCZOS_BITS) for w in weights]
        rows.append((first, [int(w + (0.5 if w >= 0 else -0.5)) for w in fixed]))

    taps = max(len(weights) for _, weights in rows)
    indices = np.zeros((taps, target), dtype=np.int64)
    coeffs = np.zeros((taps, target), dtype=np.int32)
    for out, (first, weights) in enumerate(rows):
        indices[:len(weights), out] = np.arange(first, first + len(weights))
        coeffs[:len(weights), out] = weights
    return torch.from_numpy(indices), torch.from_numpy(coeffs)


def _lanczos_pass(img, target, axis, extent):
    source = img.shape[axis]
    if source == target == extent:
        return img

    indices, coeffs = _lanczos_coefficients(source, target, extent)
    indices, coeffs = indices.to(img.device), coeffs.to(img.device)
    shape = [1, 1, 1]
    shape[axis] = target
    out_shape = list(img.shape)
    out_shape[axis] = target
    accumulator = torch.full(out_shape, 1 << (_LANCZOS_BITS - 1),
                             device=img.device, dtype=torch.int32)
    for index, weight in zip(indices, coeffs):
        samples = img.index_select(axis, index).to(torch.int32)
        accumulator.addcmul_(samples, weight.view(shape))
    return accumulator.bitwise_right_shift_(_LANCZOS_BITS).clamp_(0, 255).to(torch.uint8)


def _reduce_rgb(img, factor_x, factor_y):
    """Match Pillow's uint8 integer reduction, including partial blocks at the edges."""
    height, width = img.shape[:2]
    full_h, full_w = height // factor_y * factor_y, width // factor_x * factor_x
    reduced = torch.empty((ceil(height / factor_y), ceil(width / factor_x), 3),
                          dtype=img.dtype, device=img.device)
    for top, bottom in ((0, full_h), (full_h, height)):
        for left, right in ((0, full_w), (full_w, width)):
            if top == bottom or left == right:
                continue
            block_h, block_w = min(factor_y, bottom - top), min(factor_x, right - left)
            blocks = img[top:bottom, left:right].unflatten(0, (-1, block_h)).unflatten(2, (-1, block_w))
            sums = blocks.sum(dim=(1, 3), dtype=torch.int32)
            area = block_h * block_w
            # Pillow Reduce.c uses a 24-bit reciprocal and adds half the divisor before multiplying.
            multiplier = int(np.float32(1 << 24) / np.float32(area))
            pixels = sums.add_(area // 2).mul_(multiplier).bitwise_right_shift_(24).to(torch.uint8)
            y, x = top // factor_y, left // factor_x
            reduced[y:y + pixels.shape[0], x:x + pixels.shape[1]] = pixels
    return reduced


def thumbnail_lanczos_torch(img, edge, *, allow_reduce=False):
    """Return Pillow's RGB thumbnail, or None if integer reduction is disabled and needed."""
    height, width = img.shape[:2]
    if max(height, width) <= edge:
        return img
    if edge <= 0:
        raise ValueError("edge must be positive")
    out_width, out_height = _thumbnail_size(width, height, edge)
    factor_x = max(1, width // (2 * out_width))
    factor_y = max(1, height // (2 * out_height))
    if factor_x > 1 or factor_y > 1:
        if not allow_reduce:
            return None
        img = _reduce_rgb(img, factor_x, factor_y)
    # Pillow passes the fractional extent of the reduced image as a float to the resampler.
    width_pass = (out_width, 1, float(np.float32(width / factor_x)))
    height_pass = (out_height, 0, float(np.float32(height / factor_y)))
    # Image.resize uses vertical-first for extremely tall images.
    first, second = ((height_pass, width_pass) if img.shape[0] > img.shape[1] * 100
                     else (width_pass, height_pass))
    return _lanczos_pass(_lanczos_pass(img, *first), *second)


def _box_weights(radius):
    # Pillow derives one extended box from a third of the Gaussian variance.
    variance = np.float32(radius)
    variance = variance * variance / np.float32(3)
    length = np.float32(sqrt(12 * float(variance) + 1))
    inner = np.float32(floor((float(length) - 1) / 2))
    fraction = ((2 * inner + 1) * (inner * (inner + 1) - 3 * variance)
                / (6 * (variance - (inner + 1) * (inner + 1))))
    box_radius = inner + fraction
    center_weight = int(np.float32(1 << _BOX_BITS) / (2 * box_radius + 1))
    inner = int(inner)
    edge_weight = ((1 << _BOX_BITS) - (2 * inner + 1) * center_weight) // 2
    return inner, center_weight, edge_weight


def _box_blur_axis(img, axis, inner, center_weight, edge_weight):
    length = img.shape[axis]
    if length == 1:
        return img
    pos = torch.arange(length, device=img.device)
    lo = (pos - inner - 1).clamp_min(0)
    hi = (pos + inner + 1).clamp_max(length - 1)
    shape = [1, 1, 1]
    shape[axis] = length
    for _ in range(3):
        if inner == 0:
            center = img.to(torch.int32)
        else:
            # Sum the full-weight taps using prefix sums and replicate the edge pixels.
            prefix = img.cumsum(axis, dtype=torch.int32)
            start, stop = pos - inner, pos + inner
            center = prefix.index_select(axis, stop.clamp_max(length - 1))
            before = prefix.index_select(axis, (start - 1).clamp_min(0))
            center -= before * (start > 0).view(shape)
            center += img.narrow(axis, 0, 1) * (-start).clamp_min(0).view(shape)
            center += img.narrow(axis, length - 1, 1) * (stop - length + 1).clamp_min(0).view(shape)
        center.mul_(center_weight)
        if edge_weight:
            outer = img.index_select(axis, lo).to(torch.int32)
            outer += img.index_select(axis, hi)
            center.add_(outer, alpha=edge_weight)
        # The unsigned Pillow accumulator wraps in int32. Casting the shifted
        # result to uint8 retains the same low byte even when its sign bit is set.
        img = center.add_(1 << (_BOX_BITS - 1)).bitwise_right_shift_(_BOX_BITS).to(torch.uint8)
    return img


def unsharp_mask_torch(img, radius=1.0, percent=42, threshold=3):
    """Apply Pillow's RGB UnsharpMask on the input device."""
    if not radius or not percent:
        return img
    weights = _box_weights(radius)
    blurred = _box_blur_axis(img, 1, *weights)
    blurred = _box_blur_axis(blurred, 0, *weights)
    original = img.to(torch.int32)
    diff = original - blurred
    adjustment = torch.div(diff * percent, 100, rounding_mode="trunc")
    return (original + torch.where(diff.abs() > threshold, adjustment, 0)).clamp_(0, 255).to(torch.uint8)


def _thumbnail_pil(arr, edge, *, sharpen=False):
    image = Image.fromarray(arr)
    image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    return np.asarray(output_sharpen(image) if sharpen else image)


def _timestamp(device):
    if device.type == "cuda":
        torch.cuda.synchronize(device)
    return perf_counter()


def export_auto_torch(rgb16: np.ndarray, plan, settings, *, edge: int | None, device="cuda") -> np.ndarray:
    """Run the Auto look and finish the export, downloading only the final RGB when possible."""
    return _export_auto_torch(rgb16, plan, settings, edge=edge, device=device)


def _export_auto_torch(rgb16, plan, settings, *, edge, device, timings=None, allow_reduce=False):
    device = torch.device(device)
    img = _apply_auto_look_torch(rgb16, plan, settings, device=device, timings=timings, return_tensor=True)
    if timings is not None:
        finish_start = transfer_start = perf_counter()
        timings.update(resize=0.0, sharpen=0.0, pil_fallback=0.0)
    resized = img
    if edge and max(img.shape[:2]) > edge:
        resized = thumbnail_lanczos_torch(img, edge, allow_reduce=allow_reduce)
        if timings is not None:
            resized_at = transfer_start = _timestamp(device)
            timings["resize"] = (resized_at - finish_start) * 1000
        if resized is not None:
            resized = unsharp_mask_torch(resized)
            if timings is not None:
                transfer_start = _timestamp(device)
                timings["sharpen"] = (transfer_start - resized_at) * 1000
    if timings is not None:
        timings["compute"] += (transfer_start - finish_start) * 1000
    out = (img if resized is None else resized).cpu().numpy()
    if timings is not None:
        downloaded = _timestamp(device)
        timings["download"] = (downloaded - transfer_start) * 1000
    if resized is None:
        out = _thumbnail_pil(out, edge, sharpen=True)
        if timings is not None:
            timings["pil_fallback"] = (perf_counter() - downloaded) * 1000
    return out


def thumbnail_8bit_torch(arr_uint8, edge, device):
    """Resize an Auto-off RGB decode, delegating integer reduction to Pillow."""
    if not edge or max(arr_uint8.shape[:2]) <= edge:
        return arr_uint8
    img = torch.from_numpy(np.require(arr_uint8, requirements=["C", "W"])).to(device)
    resized = thumbnail_lanczos_torch(img, edge)
    return _thumbnail_pil(arr_uint8, edge) if resized is None else resized.cpu().numpy()
