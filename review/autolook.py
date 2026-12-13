"""Scene-aware computational photography tone, local contrast, detail, and color for linear RAW RGB."""

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from PIL import Image, ImageFilter
from scipy.ndimage import uniform_filter


# Bump when the rendered Auto look changes. The frame cache keys on this version.
AUTO_LOOK_VERSION = 3


@dataclass(frozen=True)
class AutoSettings:
    exposure_floor: float = 0.353
    low_key_floor: float = 0.480
    shadow_lift: float = 0.481
    contrast: float = 0.185
    color_boost: float = 0.630
    snow_damp: float = 0.450
    local_shadow: float = 0.120
    local_highlight: float = 0.140
    clarity: float = 0.280
    shadow_clarity: float = 0.450
    shadow_texture: float = 0.350
    shadow_toe: float = 0.300
    sharpen: float = 0.350
    shadow_chroma_denoise: float = 0.500


ColorCoefficients = tuple[tuple[float, float], ...]
FaceBox = Sequence[float]


@dataclass(frozen=True)
class AutoPlan:
    """Scene-dependent inputs to the full-resolution Auto render."""

    curve: np.ndarray
    flat: float
    shadow_str: float
    hi_str: float
    clarity_str: float
    shd_clarity_str: float
    shd_tex_str: float
    sharpen_str: float
    do_local: bool
    do_med_tex: bool
    do_sharpen: bool
    do_chroma_dn: bool
    dn_scale: float
    sharp_passes: int
    sharp_thresh: float
    sharp_l_floor: float
    pad: int
    mean_a_s: np.ndarray | None
    mean_b_s: np.ndarray | None
    mean_a_m: np.ndarray | None
    mean_b_m: np.ndarray | None


# Red and blue corrections per unit of chroma; green balances their luminance.
# Red, yellow, green, cyan, blue, magenta in darker tones, then in brighter tones.
AUTO_V3_COLOR: ColorCoefficients = (
    (0.0440, 0.0198), (0.0311, 0.0662), (0.0406, 0.0565),
    (-0.0953, 0.1723), (-0.3265, 0.0588), (-0.0403, -0.0586),
    (-0.0082, -0.0218), (0.0272, 0.1010), (0.0129, 0.0081),
    (0.0228, -0.0068), (0.0599, -0.2457), (-0.0170, -0.0068),
)
_COLOR_GRID_SIZE = 33


def _srgb(linear: np.ndarray) -> np.ndarray:
    return np.where(linear <= 0.0031308, 12.92 * linear, 1.055 * linear ** (1 / 2.4) - 0.055)


_SRGB = _srgb(np.arange(65536, dtype=np.float32) / 65535)
_TONE_INPUT = np.linspace(0, 1, 65536, dtype=np.float32)


def _luma(rgb: np.ndarray) -> np.ndarray:
    r, g, b = rgb
    return g + 0.2126 * (r - g) + 0.0722 * (b - g)


def _scene_metrics(sample: np.ndarray, settings: AutoSettings) -> dict[str, float]:
    low, shadow, middle, upper, high = np.percentile(sample, [0.5, 20, 50, 75, 98])
    high = max(float(high), 1e-4)
    flat = float(np.clip((shadow / high - 0.28) / 0.38, 0.0, 1.0))
    low_key = float(np.clip((0.24 - upper) / 0.16, 0.0, 1.0) * np.clip((0.58 - high) / 0.24, 0.0, 1.0))
    snow_like = float(
        np.clip((upper - 0.36) / 0.18, 0.0, 1.0)
        * np.clip((high - 0.55) / 0.15, 0.0, 1.0)
        * (1.0 - flat)
        * (1.0 - np.clip((high - upper - 0.25) / 0.20, 0.0, 1.0))
    )
    backlit = float(
        (1.0 - flat)
        * np.clip((high - upper - 0.08) / 0.27, 0.0, 1.0)
        * np.clip((0.42 - middle / high) / 0.33, 0.0, 1.0)
    )
    daylight = float((1.0 - flat) * np.clip((upper - 0.25) / 0.18, 0.0, 1.0))
    dr = float(np.clip((high - shadow - 0.30) / 0.42, 0.0, 1.0))
    lift = max(backlit, 0.72 * daylight * (1.0 - settings.snow_damp * snow_like)) * (1.0 - low_key)
    white_target = max(high, 1.04 - 0.16 * flat - 0.20 * low_key)
    exposure_floor = settings.exposure_floor + low_key * (settings.low_key_floor - settings.exposure_floor)
    white = max(high / white_target, exposure_floor)
    black = min(float(low) * 0.82, 0.075) * (1.0 - 0.55 * flat)
    return {
        "low": float(low),
        "high": high,
        "flat": flat,
        "low_key": low_key,
        "snow_like": snow_like,
        "backlit": backlit,
        "dr": dr,
        "lift": lift,
        "white": white,
        "black": black,
    }


def _build_curve(
    metrics: dict[str, float],
    settings: AutoSettings,
    *,
    white: float | None = None,
    lift: float | None = None,
) -> np.ndarray:
    w = metrics["white"] if white is None else white
    b = metrics["black"]
    l_val = metrics["lift"] if lift is None else lift
    flat = metrics["flat"]
    low_key = metrics["low_key"]
    snow_like = metrics["snow_like"]
    high = metrics["high"]

    x = np.maximum(_TONE_INPUT - b, 0.0) / max(w - b, 1e-4)
    x = np.power(x, 1.0 - settings.shadow_lift * l_val)

    # A smooth shoulder keeps detail above the chosen white point.
    knee = 0.76 + 0.10 * flat - 0.20 * low_key
    above_knee = np.maximum(x - knee, 0.0)
    tone = np.minimum(x, knee) - (1.0 - knee) * np.expm1(-above_knee / (1.0 - knee))
    c_amt = settings.contrast * (1.0 - flat) * (1.0 - 0.50 * low_key) + 0.04 * snow_like
    tone += c_amt * tone * (1.0 - tone) * (2.0 * tone - 1.0)
    preserve_brights = flat * float(np.clip((high - 0.74) / 0.10, 0.0, 1.0))
    tone += preserve_brights * (_TONE_INPUT - tone)
    return np.clip(tone, 0.0, 1.0)


def _tone_curve(sample: np.ndarray, settings: AutoSettings) -> np.ndarray:
    return _build_curve(_scene_metrics(sample, settings), settings)


def _backlit_face_fill(
    sample_toned: np.ndarray,
    faces: Sequence[FaceBox] | None,
    raw_high: float,
    high_toned: float,
    backlit: float,
) -> float:
    """Bounded fill factor [0..0.55] triggered ONLY when significant faces are backlit.

    Avoids lifting evenly lit or moody portraits to an absolute skin-brightness target:
    requires genuinely bright raw highlights (>= 0.60) and strong backlight separation
    between bright background and shadowed faces.
    """
    if not faces or raw_high < 0.48 or high_toned < 0.80:
        return 0.0
    raw_gate = float(np.clip((raw_high - 0.48) / 0.12, 0.0, 1.0))
    hi_gate = float(np.clip((high_toned - 0.80) / 0.10, 0.0, 1.0))

    sh, sw = sample_toned.shape
    vals: list[float] = []
    weights: list[float] = []
    for box in faces:
        if len(box) < 4:
            continue
        x0, y0, x1, y1 = float(box[0]), float(box[1]), float(box[2]), float(box[3])
        score = float(box[4]) if len(box) > 4 else 1.0
        area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        if score < 0.65 or area < 0.004:
            continue
        # Central 60% of each box avoids hair and bright rim edges.
        dx, dy = (x1 - x0) * 0.20, (y1 - y0) * 0.20
        fx0, fx1 = max(0, int((x0 + dx) * sw)), min(sw, int((x1 - dx) * sw))
        fy0, fy1 = max(0, int((y0 + dy) * sh)), min(sh, int((y1 - dy) * sh))
        if fx1 > fx0 + 2 and fy1 > fy0 + 2:
            vals.append(float(np.median(sample_toned[fy0:fy1, fx0:fx1])))
            weights.append(area * score)
    if not vals:
        return 0.0
    face_med = float(np.average(vals, weights=weights))
    # Require strong contrast between bright background highlights and the shadowed face.
    contrast_gap = high_toned - face_med
    if face_med >= 0.48 or contrast_gap < 0.35:
        return 0.0
    gap_gate = float(np.clip((contrast_gap - 0.35) / 0.20, 0.0, 1.0))
    scene_gate = raw_gate * hi_gate * max(gap_gate, float(np.clip(backlit / 0.50, 0.0, 1.0)))
    return float(np.clip((0.48 - face_med) / 0.48, 0.0, 0.55)) * scene_gate


def auto_look_regions(shape):
    """Return the stride and center-crop slices needed to plan Auto for a frame."""
    h, w = shape[:2]
    step = max(1, int((h * w / 65_536) ** 0.5))
    if h < 16 or w < 16:
        return step, None
    cy, cx = h // 2, w // 2
    rh, rw = min(h, 512) // 2, min(w, 512) // 2
    return step, (slice(cy - rh, cy + rh), slice(cx - rw, cx + rw))


def _estimate_noise(crop: np.ndarray) -> float:
    """Immerkaer 3x3 robust high-frequency noise sigma on a native center crop."""
    patch_rgb = _SRGB[np.ascontiguousarray(crop.transpose(2, 0, 1))]
    patch = _luma(patch_rgb)
    k = (
        patch[:-2, :-2] - 2.0 * patch[:-2, 1:-1] + patch[:-2, 2:]
        - 2.0 * patch[1:-1, :-2] + 4.0 * patch[1:-1, 1:-1] - 2.0 * patch[1:-1, 2:]
        + patch[2:, :-2] - 2.0 * patch[2:, 1:-1] + patch[2:, 2:]
    ) / 6.0
    return float(np.median(np.abs(k)) * 1.4826)


def _fast_guided_coeffs(
    guide: np.ndarray,
    radius_frac: float = 0.05,
    eps: float = 0.022,
    work_max: int = 384,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute low-res (mean_a, mean_b) self-guided filter coefficients (He et al. 2015)."""
    h, w = guide.shape
    scale = min(1.0, work_max / max(h, w))
    sh, sw = max(16, round(h * scale)), max(16, round(w * scale))
    if scale < 1.0:
        g_s = np.asarray(
            Image.fromarray(guide.astype(np.float32), mode="F").resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
    else:
        g_s = guide.astype(np.float32, copy=False)
    r = max(2, int(round(max(sh, sw) * radius_frac)))
    win = 2 * r + 1
    mean_g = uniform_filter(g_s, size=win, mode="reflect")
    mean_gg = uniform_filter(g_s * g_s, size=win, mode="reflect")
    var_g = np.maximum(mean_gg - mean_g * mean_g, 0.0)
    a = var_g / (var_g + eps)
    b = mean_g * (1.0 - a)
    return uniform_filter(a, size=win, mode="reflect"), uniform_filter(b, size=win, mode="reflect")


def _fast_blur(plane: np.ndarray, passes: int = 1) -> np.ndarray:
    """Fast separable 5-tap binomial [1,4,6,4,1]/16 blur (~5x faster than scipy gaussian_filter)."""
    out = plane
    for _ in range(passes):
        p = np.pad(out, ((0, 0), (2, 2)), mode="edge")
        tmp = (p[:, :-4] + 4.0 * p[:, 1:-3] + 6.0 * p[:, 2:-2] + 4.0 * p[:, 3:-1] + p[:, 4:]) * (1.0 / 16.0)
        q = np.pad(tmp, ((2, 2), (0, 0)), mode="edge")
        out = (q[:-4, :] + 4.0 * q[1:-3, :] + 6.0 * q[2:-2, :] + 4.0 * q[3:-1, :] + q[4:, :]) * (1.0 / 16.0)
    return out


def output_sharpen(image: Image.Image, *, radius: float = 1.0, percent: int = 42, threshold: int = 3) -> Image.Image:
    """Light post-resize output sharpening to restore micro-detail after Lanczos downscaling."""
    return image.filter(ImageFilter.UnsharpMask(radius=radius, percent=percent, threshold=threshold))


def auto_look(
    rgb: np.ndarray,
    settings: AutoSettings = AutoSettings(),
    *,
    faces: Sequence[FaceBox] | None = None,
) -> np.ndarray:
    """Render a non-empty uint16 linear sRGB frame to uint8 sRGB."""
    return apply_auto_look(rgb, plan_auto_look(rgb, settings, faces=faces), settings)


def plan_auto_look(
    rgb: np.ndarray,
    settings: AutoSettings,
    faces: Sequence[FaceBox] | None = None,
) -> AutoPlan:
    """Analyze a linear RGB frame and prepare its tone and detail controls."""
    if rgb.dtype != np.uint16 or rgb.ndim != 3 or rgb.shape[2] != 3 or not rgb.size:
        raise ValueError("Auto look needs a non-empty uint16 linear RGB image")

    step, center = auto_look_regions(rgb.shape)
    sample = _luma(_SRGB[rgb[::step, ::step].transpose(2, 0, 1)])
    crop = rgb[center] if center is not None else None
    return plan_auto_look_from(sample, crop, rgb.shape, settings, faces=faces)


def plan_auto_look_from(
    sample: np.ndarray,
    crop: np.ndarray | None,
    shape: tuple[int, ...],
    settings: AutoSettings,
    faces: Sequence[FaceBox] | None = None,
) -> AutoPlan:
    """Plan from strided sRGB luma, the linear uint16 center crop, and the full shape."""
    h, w = shape[:2]
    metrics = _scene_metrics(sample, settings)
    curve = _build_curve(metrics, settings)

    # Anchor deep blacks on strongly backlit scenes with true blacks so shadowed overhangs stay crisp.
    deep_backlit = (
        float(np.clip((metrics["backlit"] - 0.65) / 0.30, 0.0, 1.0))
        * float(np.clip((0.015 - metrics["low"]) / 0.010, 0.0, 1.0))
        * (1.0 - metrics["low_key"])
    )
    if deep_backlit > 1e-4 and settings.shadow_toe > 0.0:
        curve = np.clip(curve * (1.0 - settings.shadow_toe * deep_backlit * np.exp(-curve / 0.055)), 0.0, 1.0)

    # Backlit-only face fill evaluated on the already-toned sample (no double-counted exposure).
    sample_toned = curve[np.uint16(np.clip(sample, 0.0, 1.0) * 65535)]
    high_toned = float(np.percentile(sample_toned, 98))
    face_fill = _backlit_face_fill(sample_toned, faces, metrics["high"], high_toned, metrics["backlit"])
    if face_fill > 0.0:
        white2 = max(metrics["white"] * (1.0 - 0.38 * face_fill), 0.24)
        lift2 = min(metrics["lift"] + 0.58 * face_fill, 1.18)
        curve = _build_curve(metrics, settings, white=white2, lift=lift2)
        sample_toned = curve[np.uint16(np.clip(sample, 0.0, 1.0) * 65535)]
        high_toned = float(np.percentile(sample_toned, 98))

    spatial_ok = h >= 16 and w >= 16
    noise_est = _estimate_noise(crop) if crop is not None else 0.0
    noise_atten = float(np.clip(1.0 - (noise_est - 0.007) / 0.022, 0.15, 1.0))

    flat = metrics["flat"]
    low_key = metrics["low_key"]
    snow_like = metrics["snow_like"]
    backlit = metrics["backlit"]
    dr = metrics["dr"]

    shadow_str = (
        settings.local_shadow
        * max(0.50 * backlit * (1.0 - 0.75 * snow_like) * (1.0 - 0.75 * low_key), face_fill * 1.15)
        if spatial_ok
        else 0.0
    )
    hi_str = (
        settings.local_highlight
        * max(
            dr * float(np.clip((high_toned - 0.85) / 0.10, 0.0, 1.0)) * (1.0 - 0.75 * flat) * (1.0 - 0.75 * snow_like),
            1.40 * face_fill,
        )
        if spatial_ok
        else 0.0
    )
    clarity_str = settings.clarity * noise_atten * (1.0 - 0.40 * flat) if spatial_ok else 0.0
    clean_shd_gate = noise_atten * (1.0 - 0.65 * low_key) * (1.0 - 0.50 * flat) if spatial_ok else 0.0
    shd_clarity_str = settings.shadow_clarity * backlit * clean_shd_gate if spatial_ok else 0.0
    shd_tex_str = settings.shadow_texture * clean_shd_gate if spatial_ok else 0.0
    sharpen_str = settings.sharpen * noise_atten if spatial_ok else 0.0
    do_local = spatial_ok and (
        shadow_str > 1e-4 or hi_str > 1e-4 or clarity_str > 1e-4 or shd_clarity_str > 1e-4 or shd_tex_str > 1e-4
    )
    do_med_tex = spatial_ok and shd_tex_str > 1e-4
    do_sharpen = spatial_ok and sharpen_str > 1e-4
    do_chroma_dn = spatial_ok and settings.shadow_chroma_denoise > 0.0 and noise_est > 0.010
    dn_scale = (
        float(np.clip((noise_est - 0.010) / 0.018, 0.0, 1.0)) * settings.shadow_chroma_denoise
        if do_chroma_dn
        else 0.0
    )

    # 1 pass (~sigma 1.0) on <= 12 MP; 2 passes (~sigma 1.4) on 18-48 MP RAWs.
    sharp_passes = 2 if max(h, w) >= 4000 else 1
    sharp_thresh = 0.003 + 0.9 * noise_est
    sharp_l_floor = 0.03 if noise_atten > 0.8 else 0.08

    mean_a_s = mean_b_s = mean_a_m = mean_b_m = None
    if do_local:
        mean_a_s, mean_b_s = _fast_guided_coeffs(sample_toned, radius_frac=0.05, eps=0.022, work_max=384)
    if do_med_tex:
        mean_a_m, mean_b_m = _fast_guided_coeffs(sample_toned, radius_frac=0.014, eps=0.005, work_max=512)
    pad = (2 * max(sharp_passes, 2 if do_chroma_dn else 1)) if (do_sharpen or do_chroma_dn) else 0
    return AutoPlan(
        curve=curve, flat=flat,
        shadow_str=shadow_str, hi_str=hi_str, clarity_str=clarity_str,
        shd_clarity_str=shd_clarity_str, shd_tex_str=shd_tex_str, sharpen_str=sharpen_str,
        do_local=do_local, do_med_tex=do_med_tex, do_sharpen=do_sharpen, do_chroma_dn=do_chroma_dn,
        dn_scale=dn_scale, sharp_passes=sharp_passes, sharp_thresh=sharp_thresh, sharp_l_floor=sharp_l_floor,
        pad=pad, mean_a_s=mean_a_s, mean_b_s=mean_b_s, mean_a_m=mean_a_m, mean_b_m=mean_b_m,
    )


def apply_auto_look(rgb: np.ndarray, plan: AutoPlan, settings: AutoSettings) -> np.ndarray:
    """Apply the planned look to the frame used to create it."""
    h, w = rgb.shape[:2]
    curve, flat = plan.curve, plan.flat
    shadow_str, hi_str, clarity_str = plan.shadow_str, plan.hi_str, plan.clarity_str
    shd_clarity_str, shd_tex_str, sharpen_str = plan.shd_clarity_str, plan.shd_tex_str, plan.sharpen_str
    do_local, do_med_tex = plan.do_local, plan.do_med_tex
    do_sharpen, do_chroma_dn = plan.do_sharpen, plan.do_chroma_dn
    dn_scale = plan.dn_scale
    sharp_passes, sharp_thresh, sharp_l_floor = plan.sharp_passes, plan.sharp_thresh, plan.sharp_l_floor
    a_img = b_img = a_med_img = b_med_img = None
    if do_local:
        a_img = Image.fromarray(plan.mean_a_s, mode="F")
        b_img = Image.fromarray(plan.mean_b_s, mode="F")
    if do_med_tex:
        a_med_img = Image.fromarray(plan.mean_a_m, mode="F")
        b_med_img = Image.fromarray(plan.mean_b_m, mode="F")
    out = np.empty(rgb.shape, dtype=np.uint8)
    tile_rows = 128 if (do_local or do_sharpen or do_chroma_dn) else 16
    pad = plan.pad

    for y0 in range(0, h, tile_rows):
        y1 = min(h, y0 + tile_rows)
        py0 = max(0, y0 - pad)
        py1 = min(h, y1 + pad)
        keep0 = y0 - py0
        keep1 = keep0 + (y1 - y0)

        tile = _SRGB[np.ascontiguousarray(rgb[py0:py1].transpose(2, 0, 1))]
        r, g, b = tile
        luma = g + 0.2126 * (r - g) + 0.0722 * (b - g)
        tone = curve[np.uint16(np.clip(luma, 0.0, 1.0) * 65535)]

        if do_local:
            # Resize only this tile's slice of the low-res guided-filter maps to save RAM on 42 MP RAWs.
            sy0 = py0 * a_img.height / h
            sy1 = py1 * a_img.height / h
            tile_h = py1 - py0
            a_tile = np.asarray(
                a_img.resize((w, tile_h), Image.Resampling.BILINEAR, box=(0.0, sy0, float(a_img.width), sy1)),
                dtype=np.float32,
            )
            b_tile = np.asarray(
                b_img.resize((w, tile_h), Image.Resampling.BILINEAR, box=(0.0, sy0, float(b_img.width), sy1)),
                dtype=np.float32,
            )
            base = np.clip(a_tile * tone + b_tile, 0.0, 1.0)
            detail = tone - base
            tone0 = tone
            if shadow_str > 1e-4:
                shadow_zone = np.clip((0.40 - base) / 0.40, 0.0, 1.0) * np.clip((base - 0.05) / 0.10, 0.0, 1.0)
                tone = tone + shadow_str * shadow_zone * (0.42 - base)
            if hi_str > 1e-4:
                hi_zone = np.clip((base - 0.82) / 0.18, 0.0, 1.0)
                tone = tone - hi_str * hi_zone * (base - 0.80)
            if clarity_str > 1e-4:
                mid_zone = np.clip((base - 0.04) / 0.12, 0.0, 1.0) * np.clip((0.96 - base) / 0.14, 0.0, 1.0)
                tone = tone + clarity_str * mid_zone * detail
            if shd_clarity_str > 1e-4:
                shd_c_zone = np.clip((0.40 - base) / 0.35, 0.0, 1.0) * np.clip((base - 0.015) / 0.04, 0.0, 1.0)
                tone = tone + shd_clarity_str * shd_c_zone * detail
            if do_med_tex:
                msy0 = py0 * a_med_img.height / h
                msy1 = py1 * a_med_img.height / h
                a_m = np.asarray(
                    a_med_img.resize((w, tile_h), Image.Resampling.BILINEAR, box=(0.0, msy0, float(a_med_img.width), msy1)),
                    dtype=np.float32,
                )
                b_m = np.asarray(
                    b_med_img.resize((w, tile_h), Image.Resampling.BILINEAR, box=(0.0, msy0, float(b_med_img.width), msy1)),
                    dtype=np.float32,
                )
                base_m = np.clip(a_m * tone0 + b_m, 0.0, 1.0)
                detail_m = tone0 - base_m
                shd_m_zone = np.clip((base - 0.015) / 0.04, 0.0, 1.0) * np.clip((0.55 - base) / 0.25, 0.25, 1.0)
                tone = tone + shd_tex_str * shd_m_zone * detail_m
            np.clip(tone, 0.0, 1.0, out=tone)

        if do_sharpen:
            blur = _fast_blur(tone, passes=sharp_passes)
            hf = tone - blur
            coring = np.clip((np.abs(hf) - sharp_thresh) / max(sharp_thresh, 0.003), 0.0, 1.0)
            l_mask = np.clip((tone - sharp_l_floor) / 0.12, 0.25, 1.0) * np.clip((0.98 - tone) / 0.08, 0.2, 1.0)
            tone = np.clip(tone + sharpen_str * coring * l_mask * hf, 0.0, 1.0)

        high_c = np.maximum(np.maximum(r, g), b)
        low_c = np.minimum(np.minimum(r, g), b)
        muted = 1.0 - (high_c - low_c) / np.maximum(high_c, 1e-6)

        # Cap shadow noise, boost muted colors (gently protecting skin hues), and soft-compress near gamut edges.
        gain = np.minimum(tone / np.maximum(luma, 1e-6), 4.0)
        is_skin = (
            np.clip((r - g) / 0.12, 0.0, 1.0)
            * np.clip((g - b) / 0.10, 0.0, 1.0)
            * np.clip((tone - 0.30) / 0.20, 0.0, 1.0)
            * np.clip((0.85 - tone) / 0.20, 0.0, 1.0)
        )
        effective_boost = settings.color_boost * (1.0 - 0.20 * flat)
        gain *= 1.0 + effective_boost * (0.45 + 0.55 * muted**2) * (1.0 - 0.25 * is_skin)
        max_gain = np.minimum(
            (1.0 - tone) / np.maximum(high_c - luma, 1e-6),
            tone / np.maximum(luma - low_c, 1e-6),
        )
        knee_g = 0.85 * max_gain
        above_g = np.maximum(gain - knee_g, 0.0)
        span_g = np.maximum(max_gain - knee_g, 1e-6)
        gain = np.minimum(gain, knee_g) + span_g * (1.0 - np.exp(-above_g / span_g))

        tile -= luma
        tile *= gain

        if do_chroma_dn:
            dn_mask = np.clip((0.30 - tone) / 0.30, 0.0, 1.0) * dn_scale
            cr = tile[0]
            cb = tile[2]
            cr += dn_mask * (_fast_blur(cr, passes=2) - cr)
            cb += dn_mask * (_fast_blur(cb, passes=2) - cb)
            tile[1] = -(0.2126 * cr + 0.0722 * cb) / 0.7152

        tile += tone
        np.clip(tile, 0.0, 1.0, out=tile)
        tile *= 255.0
        out[y0:y1] = np.rint(tile[:, keep0:keep1], out=tile[:, keep0:keep1]).transpose(1, 2, 0)
    return out


def color_features(rgb: np.ndarray) -> np.ndarray:
    """Weight each hue anchor by its share of sRGB chroma and by brightness."""
    channels = np.moveaxis(rgb, -1, 0)
    r, g, b = channels
    anchors = np.stack((
        r - np.maximum(g, b), np.minimum(r, g) - b,
        g - np.maximum(r, b), np.minimum(g, b) - r,
        b - np.maximum(r, g), np.minimum(b, r) - g,
    ), axis=-1)
    np.maximum(anchors, 0, out=anchors)
    chroma = anchors.sum(axis=-1)
    # A grey interpolates only between identity entries in the colour cube.
    anchors *= np.clip(chroma * (_COLOR_GRID_SIZE - 1) - 1, 0, 1)[..., None]
    bright = np.clip((_luma(channels) - 0.2) / 0.6, 0, 1)[..., None]
    return np.concatenate((anchors * (1 - bright), anchors * bright), axis=-1)


@lru_cache(maxsize=1)
def _color_lut(coefficients: ColorCoefficients) -> ImageFilter.Color3DLUT:
    axis = np.linspace(0, 1, _COLOR_GRID_SIZE, dtype=np.float32)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    rgb = np.stack((r, g, b), axis=-1)
    red, blue = np.moveaxis(color_features(rgb) @ np.asarray(coefficients, dtype=np.float32), -1, 0)
    green = -(0.2126 * red + 0.0722 * blue) / 0.7152
    corrected = rgb + np.stack((red, green, blue), axis=-1)

    # Reduce chroma just enough to fit sRGB without clipping individual channels.
    luma = _luma(np.moveaxis(rgb, -1, 0))
    scale = np.minimum((1 - luma) / np.maximum(corrected.max(axis=-1) - luma, 1e-6),
                       luma / np.maximum(luma - corrected.min(axis=-1), 1e-6))
    corrected += (np.minimum(scale, 1) - 1)[..., None] * (corrected - luma[..., None])
    return ImageFilter.Color3DLUT(_COLOR_GRID_SIZE, corrected.reshape(-1, 3))


def apply_auto_color(image: Image.Image, coefficients: ColorCoefficients = AUTO_V3_COLOR) -> Image.Image:
    """Apply v3 colour to an RGB image already rendered with the v2 tone and colour boost."""
    return image.filter(_color_lut(coefficients))
