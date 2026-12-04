#!/usr/bin/env python3
"""Render the RAWs in photos.tsv with the current Auto export pipeline."""

import csv
import sys
from pathlib import Path
from time import perf_counter

from PIL import Image

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
sys.path.insert(0, str(HERE.parents[1] / "review"))

from autolook import auto_look
from raw_render import decode_raw_headroom


def photos():
    with (HERE / "photos.tsv").open(encoding="utf-8", newline="") as manifest:
        for photo in csv.DictReader(manifest, delimiter="\t"):
            yield Path(photo["lightroom_name"]).stem, photo


def write_jpeg(image: Image.Image, target) -> None:
    image.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
    image.save(target, "JPEG", quality=92)


def main() -> None:
    OUT.mkdir(exist_ok=True)
    for name, photo in photos():
        start = perf_counter()
        linear = decode_raw_headroom(photo["source_path"])
        decoded = perf_counter()
        auto = Image.fromarray(auto_look(linear))
        toned = perf_counter()
        megapixels = auto.width * auto.height / 1e6
        del linear
        write_jpeg(auto, OUT / f"{name}-auto2.jpg")
        saved = perf_counter()
        print(f"{name:13} {megapixels:4.1f} MP  "
              f"decode {decoded - start:.2f}s  auto {toned - decoded:.2f}s  "
              f"resize + JPEG {saved - toned:.2f}s  total {saved - start:.2f}s", flush=True)


if __name__ == "__main__":
    main()
