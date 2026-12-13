#!/usr/bin/env python3
"""Compare torch Bayer postprocessing with the current rawpy Auto export decode.

Timings exclude opening the file and rendering the two Auto exports. Metrics
use individual RGB samples before JPEG compression. JSON null PSNR means
the images were identical.
"""

import argparse
import csv
import json
import math
from pathlib import Path
from statistics import median
import sys
from time import perf_counter

import numpy as np
from PIL import Image
import rawpy
import torch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from review import autolook, raw_gpu  # noqa: E402

_SRGB8 = np.rint(autolook._SRGB * 255).astype(np.uint8)


def compare(a, b, *, srgb=False):
    """Exact percentiles via an absolute-error histogram, bounded scratch RAM."""
    if a.shape != b.shape or a.dtype != b.dtype:
        raise ValueError(f"decode mismatch {a.shape} {a.dtype} vs {b.shape} {b.dtype}")
    peak = 255 if srgb else np.iinfo(a.dtype).max
    hist = np.zeros(peak + 1, dtype=np.int64)
    for y in range(0, len(a), 128):
        x1, x2 = a[y:y+128], b[y:y+128]
        if srgb:
            x1, x2 = _SRGB8[x1], _SRGB8[x2]
        diff = np.subtract(x1, x2, dtype=np.int32)
        np.abs(diff, out=diff)
        hist += np.bincount(diff.ravel(), minlength=len(hist))
    mse = float((hist * np.arange(len(hist), dtype=np.float64)**2).sum() / a.size)
    rank = .999 * (a.size - 1)
    lo, hi = hist.cumsum().searchsorted([math.floor(rank), math.ceil(rank)], side="right")
    return {
        "max_abs_diff": int(np.flatnonzero(hist)[-1]),
        "p99_9_abs_diff": float(lo + (hi - lo) * (rank % 1)),
        "fraction_gt_2": float(hist[3:].sum() / a.size),
        "psnr_db": 10 * math.log10(peak**2 / mse) if mse else None,
    }


def export(rgb):
    image = Image.fromarray(autolook.auto_look(rgb))
    image.thumbnail((3000, 3000), Image.Resampling.LANCZOS)
    return autolook.output_sharpen(image)


def save_images(directory, stem, reference, candidate):
    reference.save(directory / f"{stem}-rawpy.jpg", quality=92)
    candidate.save(directory / f"{stem}-torch.jpg", quality=92)
    # Choose a window with strong local contrast in the reference alone.
    gray = np.asarray(reference.convert("L"), dtype=np.int16)
    detail = np.abs(np.diff(gray, axis=0, prepend=gray[:1]))
    detail += np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    size = min(800, *reference.size)

    def origins(length):
        return [*range(0, length - size, 200), length - size]

    _, x, y = max((detail[y:y+size, x:x+size].sum(), x, y)
                  for y in origins(reference.height) for x in origins(reference.width))
    pair = Image.new("RGB", (2 * size, size))
    for i, image in enumerate((reference, candidate)):
        pair.paste(image.crop((x, y, x + size, y + size)), (i * size, 0))
    pair.save(directory / f"{stem}-rawpy-left-torch-right.png")


def timestamp(device):
    if device == "cuda":
        torch.cuda.synchronize()
    return perf_counter()


@torch.inference_mode()
def timed_decode(raw, args):
    start = timestamp(args.device)
    mosaic = raw_gpu._upload(raw, args.device)
    uploaded = timestamp(args.device)
    rgb = raw_gpu._compute(raw, mosaic, args.demosaic)
    computed = timestamp(args.device)
    result = rgb.cpu().numpy()
    end = timestamp(args.device)
    return result, {"upload": (uploaded - start) * 1000, "compute": (computed - uploaded) * 1000,
                    "download": (end - computed) * 1000}


def bench_photo(row, args, report):
    path = row["source_path"]
    timings, peaks = [], []
    for run in range(args.repeat):
        with rawpy.imread(path) as raw:
            # imread opens the file. rawpy 0.27 defers decompression until
            # unpack() or the first property that requires pixel data.
            start = perf_counter()
            raw.unpack()
            ms = {"unpack": (perf_counter() - start) * 1000}
            supported = raw_gpu.supports(raw)
            if supported:
                if report["warmup_ms"] is None:
                    start = perf_counter()
                    raw_gpu.postprocess_torch(raw, device=args.device, demosaic=args.demosaic)
                    report["warmup_ms"] = (timestamp(args.device) - start) * 1000
                    report["warmup_photo"] = path
                    print(f"Warm-up on {Path(path).name}  {report['warmup_ms']:.1f} ms", flush=True)
                if args.device == "cuda":
                    torch.cuda.reset_peak_memory_stats()
                candidate, stages = timed_decode(raw, args)
                ms.update(stages)
                if args.device == "cuda":
                    peaks.append(torch.cuda.max_memory_allocated())
            # Run LibRaw second because postprocess may merge CFA labels.
            start = perf_counter()
            reference = raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                                        gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend)
            ms["postprocess"] = (perf_counter() - start) * 1000
            timings.append(ms)
            if run + 1 < args.repeat:
                del reference
                if supported:
                    del candidate

    result = {
        "path": path, "camera": row["why"].partition(". ")[0], "megapixels": reference.size / 3e6,
        "supports": supported, "median_ms": {k: median(t[k] for t in timings) for k in timings[0]},
        "cuda_peak_allocated_bytes": max(peaks, default=None),
    }
    if supported:
        metrics = {"linear16": compare(reference, candidate), "srgb8": compare(reference, candidate, srgb=True)}
        left, right = export(reference), export(candidate)
        metrics["export"] = compare(np.asarray(left), np.asarray(right))
        result["equivalence"] = metrics
        if args.save_dir:
            save_images(args.save_dir, Path(path).stem, left, right)
    return result


def show(result):
    print(f"{Path(result['path']).name}  {result['camera']}  {result['megapixels']:.1f} MP  "
          f"supports={result['supports']}")
    print("  median ms  " + "  ".join(f"{k} {v:.2f}" for k, v in result["median_ms"].items()))
    if result["cuda_peak_allocated_bytes"] is not None:
        print(f"  CUDA peak allocated  {result['cuda_peak_allocated_bytes']/2**20:.1f} MiB")
    for label, diff in result.get("equivalence", {}).items():
        psnr = diff["psnr_db"]
        print(f"  {label:9} PSNR {psnr if psnr is not None else math.inf:.2f} dB  "
              f"max {diff['max_abs_diff']}  p99.9 {diff['p99_9_abs_diff']:.2f}  "
              f"fraction >2 {diff['fraction_gt_2']:.6g}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--json", type=Path, help="write results to this file")
    parser.add_argument("--save-dir", type=Path, help="write JPEGs and paired 1:1 PNG crops")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--demosaic", choices=("ahd", "fast"), default="ahd")
    args = parser.parse_args()
    if args.repeat < 1 or (args.limit is not None and args.limit < 1):
        parser.error("repeat and limit must be positive")
    if args.device == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA unavailable, use --device cpu")
    if args.save_dir:
        args.save_dir.mkdir(parents=True, exist_ok=True)
    report = {"device": args.device, "demosaic": args.demosaic, "repeat": args.repeat,
              "warmup_ms": None, "photos": [], "errors": []}
    print(f"{args.device}  {args.demosaic}  {args.repeat} run(s) per photo")
    with (HERE / "photos.tsv").open(encoding="utf-8", newline="") as manifest:
        rows = list(csv.DictReader(manifest, delimiter="\t"))
    for row in rows[:args.limit]:
        try:
            result = bench_photo(row, args, report)
        except (OSError, rawpy.LibRawError) as exc:
            report["errors"].append({"path": row["source_path"], "error": str(exc)})
            print(f"{row['file_name']}  {exc}", file=sys.stderr, flush=True)
            continue
        report["photos"].append(result)
        show(result)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
