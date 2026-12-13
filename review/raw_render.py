"""The full RAW decode used for exports and crops."""

from pathlib import Path

import numpy as np
from PIL import Image


def decode_raw(path: str | Path) -> Image.Image:
    import rawpy

    with rawpy.imread(str(path)) as raw:
        return Image.fromarray(raw.postprocess(use_camera_wb=True))


def decode_raw_headroom(path: str | Path) -> np.ndarray:
    import rawpy

    with rawpy.imread(str(path)) as raw:
        return postprocess_headroom(raw)


def postprocess_headroom(raw) -> np.ndarray:
    import rawpy

    return raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                           gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend)
