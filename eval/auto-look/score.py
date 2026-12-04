#!/usr/bin/env python3
"""Compare the 2000 px JPEGs with Lightroom. Use --loo to refit on nine RAWs at a time."""

import argparse
import io

import numpy as np
from PIL import Image

from render import HERE, OUT, photos, write_jpeg

from autolook import AutoSettings, apply_auto_color, auto_look, color_features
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
        print(f"Sampled {name}", flush=True)
    return cases


def fit_color(cases, settings):
    features, targets, weights = [], [], []
    for sample, reference in cases:
        rgb = auto_look(sample, settings).reshape(-1, 3).astype(np.float32) / 255
        residual = reference.reshape(-1, 3) - rgb
        # Fit chroma only. The shared RGB residual belongs to the tone curve.
        luma = residual @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
        targets.append(residual[:, [0, 2]] - luma[:, None])
        features.append(color_features(rgb))
        weights.append(np.full(len(rgb), 1 / (len(rgb) * len(cases))))

    design = np.concatenate(features)
    targets = np.concatenate(targets)
    weights = np.concatenate(weights)
    ridge = 0.0004 * np.eye(design.shape[1])
    coefficients = []
    for target in targets.T:
        robust_weights = weights
        # Pseudo-Huber reweighting limits the influence of unmatched detail.
        for _ in range(5):
            weighted = design.T * robust_weights
            fit_values = np.linalg.solve(weighted @ design + ridge, weighted @ target)
            robust_weights = weights / np.hypot(1, (target - design @ fit_values) / 0.04)
        coefficients.append(fit_values)
    return tuple(tuple(round(float(value), 4) for value in row) for row in zip(*coefficients))


def print_fit(cases, settings):
    print(f"Tone fit on all {len(cases)} photos: {settings}", flush=True)
    coefficients = fit_color(cases, settings)
    print("Colour fit (red, blue deltas per unit chroma):", flush=True)
    print(f"{'Hue':9} {'Darker':>20} {'Brighter':>20}", flush=True)
    for hue, dark, bright in zip(("Red", "Yellow", "Green", "Cyan", "Blue", "Magenta"),
                                 coefficients[:6], coefficients[6:]):
        print(f"{hue:9} {str(dark):>20} {str(bright):>20}", flush=True)


def jpeg_distance(image, reference):
    jpeg = io.BytesIO()
    write_jpeg(image, jpeg)
    with Image.open(jpeg) as saved:
        return distance(pixels(saved, reference.shape[:2][::-1]), reference)


def leave_one_out(manifest, references, cases):
    scores = []
    for index, (name, photo) in enumerate(manifest):
        training = cases[:index] + cases[index + 1:]
        settings = fit(training)
        coefficients = fit_color(training, settings)
        linear = decode_raw_headroom(photo["source_path"])
        v2 = Image.fromarray(auto_look(linear, settings))
        del linear
        v3 = apply_auto_color(v2, coefficients)
        reference = references[index]
        row = (jpeg_distance(v2, reference), jpeg_distance(v3, reference))
        scores.append(row)
        print(f"{name:13} {row[0]:8.4f} {row[1]:8.4f}", flush=True)
    return scores


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--loo", action="store_true", help="fit and score held-out RAWs")
    mode.add_argument("--fit", action="store_true", help="print the all-photo fit without scoring JPEGs")
    args = parser.parse_args()

    manifest = list(photos())
    if args.fit:
        cases = fit_samples(manifest)
        print_fit(cases, fit(cases))
        return
    references, scores = [], []
    print("Mean absolute RGB channel error vs Lightroom (0–1, quarter size).")
    print(f"{'Photo':13} {'Plain':>7} {'Auto v1':>8} {'Auto v2':>8} {'Auto v3':>8}", flush=True)
    for name, photo in manifest:
        with Image.open(HERE / "lr" / photo["lightroom_name"]) as lr:
            size = tuple(round(side / 4) for side in lr.size)
            reference = pixels(lr, size)
        references.append(reference)
        row = []
        for suffix in ("plain", "auto", "auto2", "auto3"):
            with Image.open(OUT / f"{name}-{suffix}.jpg") as image:
                row.append(distance(pixels(image, size), reference))
        scores.append(row)
        print(f"{name:13} {row[0]:7.4f} {row[1]:8.4f} {row[2]:8.4f} {row[3]:8.4f}")
    plain, v1, v2, v3 = np.mean(scores, axis=0)
    print(f"{'Mean':13} {plain:7.4f} {v1:8.4f} {v2:8.4f} {v3:8.4f}")
    if args.loo:
        cases = fit_samples(manifest)
        print_fit(cases, fit(cases))
        print("\nLeave one out (refit tone and colour on the other photos):", flush=True)
        print(f"{'Photo':13} {'Auto v2':>8} {'Auto v3':>8}", flush=True)
        v2, v3 = np.mean(leave_one_out(manifest, references, cases), axis=0)
        print(f"{'Mean':13} {v2:8.4f} {v3:8.4f}", flush=True)


if __name__ == "__main__":
    main()
