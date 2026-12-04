#!/usr/bin/env python3
"""Compare the 2000 px JPEGs with Lightroom. Use --loo to refit on nine RAWs at a time."""

import argparse
import io

import numpy as np
from PIL import Image

from render import HERE, OUT, photos, write_jpeg

from autolook import AutoSettings, auto_look
from raw_render import decode_raw_headroom


def pixels(image, size):
    return np.asarray(image.convert("RGB").resize(size, Image.Resampling.BOX), dtype=np.float32) / 255


def distance(rgb, reference):
    return float(np.abs(rgb - reference).mean())


def fit(cases):
    from scipy.optimize import minimize

    def loss(values):
        settings = AutoSettings(*values)
        return np.mean([distance(auto_look(sample, settings) / 255, reference)
                        for sample, reference in cases])

    result = minimize(loss, (0.30, 0.50, 0.40, 0.16, 0.23), method="Powell",
                      bounds=((0.24, 0.39), (0.40, 0.70), (0.15, 0.65), (0, 0.40), (0, 0.60)),
                      options={"ftol": 0.001, "xtol": 0.002})
    if not result.success:
        raise RuntimeError(result.message)
    return AutoSettings(*(round(float(value), 3) for value in result.x))


def fit_samples(manifest):
    cases = []
    for name, photo in manifest:
        linear = decode_raw_headroom(photo["source_path"])
        # Small, evenly spaced samples keep the fits cheap and use the same frame coordinates.
        stride = max(1, round((linear.shape[0] * linear.shape[1] / 16_384) ** 0.5))
        sample = linear[stride // 2::stride, stride // 2::stride].copy()
        del linear
        with Image.open(HERE / "lr" / photo["lightroom_name"]) as lr:
            reference = np.asarray(lr.resize(sample.shape[:2][::-1], Image.Resampling.BILINEAR),
                                   dtype=np.float32) / 255
        cases.append((sample, reference))
    return cases


def leave_one_out(manifest, references):
    cases = fit_samples(manifest)
    print(f"Fit on all {len(cases)} photos: {fit(cases)}", flush=True)
    scores = []
    for index, (name, photo) in enumerate(manifest):
        settings = fit(cases[:index] + cases[index + 1:])
        linear = decode_raw_headroom(photo["source_path"])
        image = Image.fromarray(auto_look(linear, settings))
        del linear
        jpeg = io.BytesIO()
        write_jpeg(image, jpeg)
        reference = references[index]
        with Image.open(jpeg) as held_out:
            score = distance(pixels(held_out, reference.shape[:2][::-1]), reference)
        scores.append(score)
        print(f"{name:13} {score:.4f}  {settings}", flush=True)
    return scores


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loo", action="store_true", help="fit and score held-out RAWs")
    args = parser.parse_args()

    manifest = list(photos())
    references, scores = [], []
    print("Mean absolute RGB channel error vs Lightroom (0–1, quarter size).")
    print(f"{'Photo':13} {'Plain':>7} {'Auto v1':>8} {'Auto v2':>8}", flush=True)
    for name, photo in manifest:
        with Image.open(HERE / "lr" / photo["lightroom_name"]) as lr:
            size = tuple(round(side / 4) for side in lr.size)
            reference = pixels(lr, size)
        references.append(reference)
        row = []
        for suffix in ("plain", "auto", "auto2"):
            with Image.open(OUT / f"{name}-{suffix}.jpg") as image:
                row.append(distance(pixels(image, size), reference))
        scores.append(row)
        print(f"{name:13} {row[0]:7.4f} {row[1]:8.4f} {row[2]:8.4f}")
    plain, v1, v2 = np.mean(scores, axis=0)
    print(f"{'Mean':13} {plain:7.4f} {v1:8.4f} {v2:8.4f}")
    if args.loo:
        print("\nLeave one out (fit on the other photos, score the held-out JPEG):", flush=True)
        held_out = leave_one_out(manifest, references)
        print(f"{'Mean':13} {np.mean(held_out):.4f}")


if __name__ == "__main__":
    main()
