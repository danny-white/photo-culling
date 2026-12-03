#!/usr/bin/env python3
"""Render the RAWs in photos.tsv at 2000 px using the PC export pipeline."""

import csv
import sys
from pathlib import Path
from time import perf_counter

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "review"))

from autolook import auto_look
from raw_render import decode_raw


def write_jpeg(image: Image.Image, path: Path) -> None:
    image = image.copy()
    image.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
    image.save(path, quality=92)


def main() -> None:
    out = HERE / "out"
    out.mkdir(exist_ok=True)
    (HERE / "lr").mkdir(exist_ok=True)
    with (HERE / "photos.tsv").open(encoding="utf-8", newline="") as manifest:
        for photo in csv.DictReader(manifest, delimiter="\t"):
            name = Path(photo["lightroom_name"]).stem
            start = perf_counter()
            plain = decode_raw(photo["source_path"])
            decoded = perf_counter()
            auto = Image.fromarray(auto_look(np.asarray(plain)))
            toned = perf_counter()
            write_jpeg(plain, out / f"{name}-plain.jpg")
            write_jpeg(auto, out / f"{name}-auto.jpg")
            saved = perf_counter()
            print(f"{name:13} {plain.width * plain.height / 1e6:4.1f} MP  "
                  f"decode {decoded - start:.2f}s  auto {toned - decoded:.2f}s  "
                  f"resize + save both {saved - toned:.2f}s", flush=True)


if __name__ == "__main__":
    main()
