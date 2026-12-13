"""Experimental torch equivalent of raw_render.decode_raw_headroom for Bayer RAWs.

Pass a freshly unpacked RawPy. LibRaw's own postprocess can change the CFA
labels. No half-size, separate green interpolation, median passes, auto
brightness or output transfer curve are involved in this preset.
"""

import numpy as np
import rawpy
import torch
from torch.nn.functional import pad

# LibRaw 0.22 sRGB primaries and reference white.
_XYZ_RGB = np.array([[.4124564, .3575761, .1804375],
                     [.2126729, .7151522, .0721750],
                     [.0193339, .1191920, .9503041]])
_D65 = np.array([.95047, 1, 1.08883], np.float32)
_STRIP = 512


def supports(raw: rawpy.RawPy) -> bool:
    """Conservative subset with ordinary geometry and a usable camera profile."""
    try:
        if raw.raw_type != rawpy.RawType.Flat or raw.num_colors != 3:
            return False
        pattern = raw.raw_pattern
        if pattern is None or pattern.shape != (2, 2) or raw.color_desc[:3] != b"RGB":
            return False
        if pattern.min() < 0 or pattern.max() >= min(len(raw.color_desc), 4):
            return False
        colors = bytes(raw.color_desc[i] for i in pattern.flat)
        if 3 in pattern and raw.color_desc[3] != ord("G"):
            return False
        if colors not in (b"RGGB", b"BGGR", b"GRBG", b"GBRG"):
            return False
        s = raw.sizes
        if (s.pixel_aspect != 1 or s.flip not in range(8) or
                (s.width, s.height) != (s.iwidth, s.iheight) or
                min(s.width, s.height) < 12):
            return False
        mosaic = raw.raw_image_visible
        if mosaic.dtype != np.uint16 or mosaic.shape != (s.height, s.width):
            return False
        # Missing camera WB can trigger LibRaw's block auto-WB or white
        # sample handling. Leave that, and embedded camera profiles, to it.
        wb = np.asarray(raw.camera_whitebalance)
        if wb.shape != (4,) or not np.isfinite(wb).all() or min(wb[:3]) <= 0 or wb[3] < 0:
            return False
        if raw.white_level <= max(raw.black_level_per_channel) or raw.color_matrix.any():
            return False
        xyz = raw.rgb_xyz_matrix
        return bool(not xyz[3].any() and np.isfinite(xyz).all()
                    and abs(np.linalg.det(xyz[:3])) > 1e-6
                    and np.all((xyz[:3] @ _XYZ_RGB).sum(axis=1) > 0))
    except (NotImplementedError, rawpy.LibRawError):
        return False


def _matrices(raw):
    # cam_xyz is XYZ -> sensor. LibRaw normalizes the rows of cam_rgb
    # before inverting. Its public cmatrix can be entirely zero here.
    camera = raw.rgb_xyz_matrix[:3] @ _XYZ_RGB
    rgb = np.linalg.inv(camera / camera.sum(axis=1, keepdims=True)).astype(np.float32)
    # cielab accumulates three separately rounded terms.
    lab = (_XYZ_RGB[:, :, None] * rgb / _D65[:, None, None]).astype(np.float32).sum(axis=1)
    return rgb.tolist(), lab.tolist()


def _scale(mosaic, pattern, black, white, wb):
    # rawpy's adjust_bl_ includes the common black and any 1x1 / 2x2
    # cblack pattern. Larger spatial corrections aren't exposed by RawPy.
    plane = mosaic.to(dtype=torch.float32, copy=True)
    for y, x in np.ndindex(2, 2):
        plane[y::2, x::2].sub_(float(black[pattern[y, x]]))
    plane.clamp_min_(0)
    maximum = white - min(black)
    observed = plane.amax()
    # rawpy.Params.adjust_maximum_thr defaults to 0.75.
    maximum = torch.where((observed > maximum * .75) & (observed < maximum), observed, float(maximum))
    mul = np.array(wb, dtype=np.float32)
    if not mul[3]:
        mul[3] = mul[1]
    mul /= mul.max()  # highlight mode Blend preserves headroom
    gains = torch.as_tensor(mul * 65535, device=plane.device) / maximum
    for y, x in np.ndindex(2, 2):
        plane[y::2, x::2].mul_(gains[int(pattern[y, x])])
    return plane.clamp_max_(65535).trunc_(), int(mul[:3].min() * 65535)


def _reflect(plane):
    return pad(plane[None, None], (1, 1, 1, 1), mode="reflect")[0, 0]


def _red_blue(mosaic, green, src, site, *, directional):
    """Interpolate a red or blue plane, optionally relative to local green."""
    y, x = site
    h, w = mosaic.shape
    out = torch.empty_like(mosaic)
    out[y::2, x::2] = mosaic[y::2, x::2]
    for dy, dx in ((0, 1), (1, 0), (1, 1)):
        i, j = y ^ dy, x ^ dx

        def neighbor(a, b):
            return src[1+i+a:h+1+a:2, 1+j+b:w+1+b:2]

        value = neighbor(-dy, -dx) + neighbor(dy, dx)
        if dy and dx:
            value += neighbor(1, -1) + neighbor(-1, 1)
            if directional:
                value += 1
            value *= .25
        else:
            value *= .5
        value.floor_()
        if directional:
            value.add_(green[i::2, j::2]).clamp_(0, 65535)
        out[i::2, j::2] = value
    return out


def _bilinear(mosaic, sites):
    # At the perimeter border_interpolate averages only existing neighbors.
    src = pad(mosaic, (1, 1, 1, 1))
    green = mosaic.clone()
    for y, x in sites:
        total = (src[y:-2:2, x+1:-1:2] + src[y+2::2, x+1:-1:2]
                 + src[y+1:-1:2, x:-2:2] + src[y+1:-1:2, x+2::2])
        count = torch.full_like(total, 4)
        if y == 0:
            count[0] -= 1
        if x == 0:
            count[:, 0] -= 1
        if y == (mosaic.shape[0] - 1) % 2:
            count[-1] -= 1
        if x == (mosaic.shape[1] - 1) % 2:
            count[:, -1] -= 1
        green[y::2, x::2] = total.div_(count).floor_()
    src = _reflect(mosaic)
    red, blue = (_red_blue(mosaic, green, src, s, directional=False) for s in sites)
    return red, green, blue


def _candidate(mosaic, sites, vertical):
    # Hamilton-Adams green, clamped between the immediate green neighbors.
    src = mosaic.T if vertical else mosaic
    green = src.clone()
    for row, col in sites:
        y, x = (col, row) if vertical else (row, col)
        line = src[y::2]
        left, right = line[:, 1+x:-3:2], line[:, 3+x:-1:2]
        value = ((left + line[:, 2+x:-2:2] + right) * 2
                 - line[:, x:-4:2] - line[:, 4+x::2])
        green[y::2, 2+x:-2:2] = (value * .25).floor_().clamp_(
            torch.minimum(left, right), torch.maximum(left, right))
    if vertical:
        green = green.T
    src = _reflect(mosaic - green)
    red, blue = (_red_blue(mosaic, green, src, s, directional=True) for s in sites)
    return red, green, blue


def _transform(rgb, row, bias=0.0):
    # Preserve float operation order at integer boundaries.
    r, g, b = rgb
    return (r * row[0] + bias).add_(g * row[1]).add_(b * row[2])


def _lab_table(device):
    t = torch.arange(65536, device=device, dtype=torch.float32) / 65535
    # Match powf's rounded exponent and minimize one-ULP differences that
    # can change an integer Lab coordinate and break a homogeneity tie.
    root = t.double().pow(float(np.float32(1/3))).float()
    return torch.where(t > .008856, root, 7.787 * t + 16/116)


def _lab(rgb, matrix, table):
    x, y, z = (table[_transform(rgb, row, .5).clamp_(0, 65535).int()] for row in matrix)
    return ((116 * y - 16).mul_(64).trunc_(), (x - y).mul_(32000).trunc_(),
            (y - z).mul_(12800).trunc_())


def _distances(lab, vertical):
    # Store each edge once. Return opposing neighbors on the common interior.
    def delta(channel):
        if vertical:
            return channel[1:, 1:-1] - channel[:-1, 1:-1]
        return channel[1:-1, 1:] - channel[1:-1, :-1]

    def pair(values):
        if vertical:
            return values[:-1], values[1:]
        return values[:, :-1], values[:, 1:]

    l, a, b = lab
    return pair(delta(l).abs_()), pair(delta(a).square_().add_(delta(b).square_()))


def _homogeneity(horizontal, vertical):
    # For each metric use the smaller of the two along-direction maxima.
    hd = _distances(horizontal, False)
    vd = _distances(vertical, True)
    light, chroma = (torch.minimum(torch.maximum(*h), torch.maximum(*v)) for h, v in zip(hd, vd))

    def count(edges):
        return sum(((l <= light) & (ab <= chroma)).to(torch.int8) for l, ab in zip(*edges))

    votes = count(hd) - count(vd)
    del hd, vd
    votes += count(_distances(horizontal, True))
    votes -= count(_distances(vertical, False))
    # Sum the signed score over a 3x3 neighborhood. A tie averages H and V.
    rows = votes[:-2] + votes[1:-1] + votes[2:]
    return rows[:, :-2] + rows[:, 1:-1] + rows[:, 2:]


def _ahd(mosaic, sites, matrix, table):
    h = _candidate(mosaic, sites, False)
    v = _candidate(mosaic, sites, True)
    votes = _homogeneity(_lab(h, matrix, table), _lab(v, matrix, table))[3:-3, 3:-3]
    result = _bilinear(mosaic, sites)
    for out, a, b in zip(result, h, v):
        a, b = a[5:-5, 5:-5], b[5:-5, 5:-5]
        out[5:-5, 5:-5] = torch.where(votes > 0, a, torch.where(votes < 0, b, ((a + b) * .5).floor_()))
    return result


def _blend(rgb, clip):
    """dcraw blend_highlights preserves the sum and scales chroma to that of clipped RGB."""
    r, g, b = rgb
    root3 = 3 ** .5

    def chroma(r, g, b):
        # LibRaw truncates each forward transform product before summing.
        return (r * root3).trunc_() - (g * root3).trunc_(), 2 * b - (r + g)

    u, v = chroma(r, g, b)
    uc, vc = chroma(*(c.clamp_max(clip) for c in rgb))
    power = (uc.square_() + vc.square_()) / (u.square() + v.square()).clamp_min_(1)
    # Torch's vectorized float sqrt can be an ulp off. Round the root
    # back to float before the inverse transform, as in LibRaw.
    ratio = power.double().sqrt_().float()
    u.mul_(ratio)
    v.mul_(ratio)
    total = r + g + b
    mask = (r > clip) | (g > clip) | (b > clip)
    return tuple(torch.where(mask, (value / 3).trunc_(), src) for value, src in zip(
        (total + u * (root3/2) - v * .5, total - u * (root3/2) - v * .5, total + v), rgb))


def _orient(image, flip):
    if flip & 4:
        image = image.transpose(0, 1)
    # dcraw tests horizontal/vertical bits in sensor coordinates.
    dims = [axis ^ int(bool(flip & 4)) for axis, bit in ((0, 2), (1, 1)) if flip & bit]
    return (image.flip(dims) if dims else image).contiguous()


def _upload(raw, device):
    if not supports(raw):
        raise ValueError("Unsupported RAW, use rawpy.postprocess")
    return torch.from_numpy(raw.raw_image_visible).to(device)


def _compute(raw, mosaic, demosaic):
    if demosaic not in ("ahd", "fast"):
        raise ValueError("demosaic must be ahd or fast")
    # raw_pattern is relative to the full sensor, including masked margins.
    pattern = np.roll(raw.raw_pattern, (-raw.sizes.top_margin, -raw.sizes.left_margin), axis=(0, 1))
    sites = [tuple(np.argwhere(pattern == c)[0].tolist()) for c in (0, 2)]
    plane, clip = _scale(mosaic, pattern, raw.black_level_per_channel, raw.white_level,
                         raw.camera_whitebalance)
    rgb_matrix, lab_matrix = _matrices(raw)
    table = _lab_table(plane.device) if demosaic == "ahd" else None
    height, width = plane.shape
    result = torch.empty((height, width, 3), dtype=torch.uint16, device=plane.device)
    # Five pixels of AHD context, rounded to even to preserve the CFA phase.
    for top in range(0, height, _STRIP):
        bottom = min(top + _STRIP, height)
        start = max(0, top - 6)
        tile = plane[start:bottom+6]
        rgb = _ahd(tile, sites, lab_matrix, table) if table is not None else _bilinear(tile, sites)
        rgb = _blend(rgb, clip)
        for c, row in enumerate(rgb_matrix):
            result[top:bottom, :, c] = _transform(rgb, row)[top-start:bottom-start].clamp_(0, 65535)
        del rgb, tile
    del plane
    # Some torch backends don't implement flip for uint16.
    return _orient(result.view(torch.int16), raw.sizes.flip).view(torch.uint16)


@torch.inference_mode()
def postprocess_torch(raw, *, device="cuda", demosaic="ahd", return_tensor=False):
    """Return an oriented HWC uint16 linear sRGB frame, on the host by default."""
    frame = _compute(raw, _upload(raw, device), demosaic)
    return frame if return_tensor else frame.cpu().numpy()
