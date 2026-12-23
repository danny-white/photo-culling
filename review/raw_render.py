"""The full RAW decode used for exports and crops."""

from pathlib import Path

import numpy as np
from PIL import Image


def develop(raw, ev: float = 0.0) -> np.ndarray:
    """An open RAW's whole frame, upright: 8-bit RGB as an array, which takes three bytes a pixel
    (Pillow takes four, and making its copy here would add to LibRaw's own peak)."""
    if abs(ev) < 0.05:
        return raw.postprocess(use_camera_wb=True)
    return raw.postprocess(use_camera_wb=True, no_auto_bright=True, exp_preserve_highlights=0.0,
                           exp_shift=max(0.25, min(8.0, float(2.0 ** ev))))


def _merge(path, read, *args):
    """Our own panoramas and HDR merges hold JPEG XL, which LibRaw can't decode. None for other files."""
    if not str(path).lower().endswith(".dng"):
        return None
    import linear_dng
    try:
        return getattr(linear_dng, read)(path, *args)
    except Exception:  # noqa: BLE001 - LibRaw is next, and reports what is wrong with the file
        return None


def merge_cost(path) -> int | None:
    """The peak of develop_merge in bytes, from the header. None when the file isn't one of our merges."""
    return _merge(path, "read_cost")


def develop_merge(path, ev: float = 0.0) -> np.ndarray:
    """A merge of ours as develop() gives a RAW. The largest come back at half size or a quarter."""
    import linear_dng
    return linear_dng.read_picture(path, ev)


def decode_raw(path: str | Path, ev: float = 0.0) -> Image.Image:
    import rawpy

    merge = _merge(path, "read_picture", ev)
    if merge is not None:
        return Image.fromarray(merge)
    with rawpy.imread(str(path)) as raw:
        frame = develop(raw, ev)
    return Image.fromarray(frame)


def pixels(raw) -> int:
    """The frame's size from the file's header, before anything is unpacked."""
    return raw.sizes.raw_width * raw.sizes.raw_height


def has_preview(path: str | Path) -> bool:
    """Whether a RAW carries a picture of its own. The merges this app made before hdr-v3 and pano-v5
    don't, so any smaller version of one needs a full decode."""
    import rawpy

    with rawpy.imread(str(path)) as raw:
        try:
            raw.extract_thumb()
        except rawpy.LibRawNoThumbnailError:
            return False
        except rawpy.LibRawError:
            pass    # there is one, in a form the caller reports on
    return True


def decode_raw_headroom(path: str | Path) -> np.ndarray:
    import rawpy

    merge = _merge(path, "read_headroom")
    if merge is not None:
        return merge
    with rawpy.imread(str(path)) as raw:
        return postprocess_headroom(raw)


def postprocess_headroom(raw) -> np.ndarray:
    import rawpy

    return raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                           gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend)
