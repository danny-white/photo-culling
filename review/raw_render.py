"""The full RAW decode used for exports and crops."""

from pathlib import Path

from PIL import Image


def decode_raw(path: str | Path) -> Image.Image:
    import rawpy

    with rawpy.imread(str(path)) as raw:
        return Image.fromarray(raw.postprocess(use_camera_wb=True))
