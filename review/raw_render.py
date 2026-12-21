"""The full RAW decode used for exports and crops."""

from pathlib import Path

import numpy as np
from PIL import Image


def decode_raw(path: str | Path, ev: float = 0.0) -> Image.Image:
    import rawpy

    with rawpy.imread(str(path)) as raw:
        if abs(ev) < 0.05:
            return Image.fromarray(raw.postprocess(use_camera_wb=True))
        shift = max(0.25, min(8.0, float(2.0 ** ev)))
        return Image.fromarray(raw.postprocess(
            use_camera_wb=True,
            no_auto_bright=True,
            exp_shift=shift,
            exp_preserve_highlights=0.0,
        ))


def decode_raw_headroom(path: str | Path) -> np.ndarray:
    import rawpy

    with rawpy.imread(str(path)) as raw:
        return postprocess_headroom(raw)


def postprocess_headroom(raw) -> np.ndarray:
    import rawpy

    return raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                           gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend)
