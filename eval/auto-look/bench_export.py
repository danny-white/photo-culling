#!/usr/bin/env python3
"""Benchmark mobile RAW export stages from a buffered NAS read."""

import argparse
import ast
import csv
import io
import json
import math
import sqlite3
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np
import rawpy
from PIL import Image

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "review"))

from autolook import AutoSettings, apply_auto_look, output_sharpen, plan_auto_look  # noqa: E402
from autolook_gpu import _apply_auto_look_torch, apply_auto_look_torch  # noqa: E402

SETTINGS = AutoSettings()
EXPORT_EDGE = 3000
COMMON = ("read", "decode_headroom", "decode_8bit", "plan", "apply_cpu", "apply_gpu", "upload", "compute", "download")
VARIANTS = ("off", "cpu", "gpu")
FINISH = ("resize", "sharpen", "encode", "write")
STAGES = COMMON + tuple(f"{stage}_{variant}" for variant in VARIANTS for stage in FINISH)


def milliseconds(start):
    return (perf_counter() - start) * 1000


def read_manifest():
    with (HERE / "photos.tsv").open(encoding="utf-8", newline="") as manifest:
        return {Path(row["source_path"]): row["why"].partition(". ")[0]
                for row in csv.DictReader(manifest, delimiter="\t")}


def pet_version():
    # Read the constant without loading the photo culling pipeline.
    tree = ast.parse((ROOT / "photo_cull.py").read_text(encoding="utf-8"))
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "PET_VERSION" for target in statement.targets
        ):
            return ast.literal_eval(statement.value)
    raise ValueError("PET_VERSION is missing from photo_cull.py")


def lookup_faces(db, path, version):
    return [tuple(map(float, row)) for row in db.execute(
        "SELECT x0,y0,x1,y1,score FROM faces WHERE path=? AND score >= 0.65 AND face_version <> ?",
        (str(path), version),
    )]


def export_exif(db, path):
    exif = Image.Exif()
    if db is None:
        return exif
    try:
        row = db.execute("SELECT capture_ts, gps_lat, gps_lon FROM images WHERE path=?", (str(path),)).fetchone()
    except sqlite3.Error:
        return exif
    if row:
        capture_ts, lat, lon = row
        if capture_ts:
            stamp = datetime.fromtimestamp(capture_ts).strftime("%Y:%m:%d %H:%M:%S")
            exif[306] = stamp
            exif.get_ifd(0x8769).update({36867: stamp, 36868: stamp})
        if lat is not None and lon is not None:
            def dms(value):
                minutes, seconds = divmod(abs(value) * 3600, 60)
                degrees, minutes = divmod(int(minutes), 60)
                return degrees, minutes, round(seconds, 4)

            exif.get_ifd(0x8825).update({1: "N" if lat >= 0 else "S", 2: dms(lat),
                                        3: "E" if lon >= 0 else "W", 4: dms(lon)})
    return exif


def camera_model(data):
    # EXIF from the already-buffered RAW is best effort for --paths overrides.
    try:
        import exifread

        tags = exifread.process_file(io.BytesIO(data), details=False, stop_tag="Model")
        return str(tags.get("Image Model") or tags.get("Image Make") or "") or None
    except (ImportError, OSError, ValueError, TypeError):
        return None


def decode_headroom(data):
    # Same postprocess options as review/raw_render.py, using the buffered file.
    with rawpy.imread(io.BytesIO(data)) as raw:
        return raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                               gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend)


def decode_8bit(data):
    with rawpy.imread(io.BytesIO(data)) as raw:
        return Image.fromarray(raw.postprocess(use_camera_wb=True))


def prepare_image(image, variant, edge, timings):
    timings[f"resize_{variant}"] = timings[f"sharpen_{variant}"] = 0.0
    if edge and max(image.size) > edge:
        start = perf_counter()
        if variant == "off":
            image = image.copy()
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        timings[f"resize_{variant}"] = milliseconds(start)
        if variant != "off":
            start = perf_counter()
            image = output_sharpen(image)
            timings[f"sharpen_{variant}"] = milliseconds(start)
    return image


def encode_jpeg(image, exif):
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=92, exif=exif)
    return buffer.getvalue()


def finish_export(image, variant, edge, exif, timings):
    image = prepare_image(image, variant, edge, timings)
    start = perf_counter()
    jpeg = encode_jpeg(image, exif)
    timings[f"encode_{variant}"] = milliseconds(start)
    start = perf_counter()
    with tempfile.TemporaryFile(dir="/tmp") as temp:
        temp.write(jpeg)
    timings[f"write_{variant}"] = milliseconds(start)
    return image, jpeg


def compare(cpu, gpu):
    max_abs = count_gt_one = squared_error = 0
    for y in range(0, len(cpu), 128):
        diff = np.subtract(cpu[y:y + 128], gpu[y:y + 128], dtype=np.int16)
        np.abs(diff, out=diff)
        max_abs = max(max_abs, int(diff.max()))
        count_gt_one += int(np.count_nonzero(diff > 1))
        squared_error += int(np.square(diff, dtype=np.int32).sum(dtype=np.int64))
    return {
        "max_abs_diff": max_abs,
        "fraction_gt_1": count_gt_one / cpu.size,
        # null represents infinite PSNR for exactly equal arrays.
        "psnr_db": 10 * math.log10(255**2 * cpu.size / squared_error) if squared_error else None,
    }


def init_gpu(disabled):
    if disabled:
        return None, {"status": "disabled by --no-gpu"}
    try:
        import torch
    except (ImportError, OSError):
        return None, {"status": "Torch is unavailable"}
    if not torch.cuda.is_available():
        return None, {"status": "CUDA is unavailable"}
    return torch, {"status": "available", "device": None, "warmup_ms": None}


def gpu_apply(torch, gpu_status, linear, plan, timings):
    if gpu_status["warmup_ms"] is None:
        start = perf_counter()
        apply_auto_look_torch(linear, plan, SETTINGS)
        torch.cuda.synchronize()
        gpu_status["warmup_ms"] = milliseconds(start)
        gpu_status["device"] = torch.cuda.get_device_name()
    torch.cuda.reset_peak_memory_stats()
    start = perf_counter()
    out = _apply_auto_look_torch(linear, plan, SETTINGS, device="cuda", timings=timings)
    torch.cuda.synchronize()
    timings["apply_gpu"] = milliseconds(start)
    return out, torch.cuda.max_memory_allocated()


def e2e(timings, variant):
    render = {
        "off": ("decode_8bit",),
        "cpu": ("decode_headroom", "plan", "apply_cpu"),
        "gpu": ("decode_headroom", "plan", "apply_gpu"),
    }
    keys = ("read",) + render[variant] + tuple(f"{stage}_{variant}" for stage in FINISH)
    return sum(timings[k] for k in keys) if all(k in timings for k in keys) else None


def save_images(target, cpu_image, gpu_image, cpu_jpeg, gpu_jpeg):
    target.with_name(target.name + "-cpu.jpg").write_bytes(cpu_jpeg)
    if gpu_image is not None:
        target.with_name(target.name + "-gpu.jpg").write_bytes(gpu_jpeg)
        diff = np.abs(np.subtract(np.asarray(cpu_image), np.asarray(gpu_image), dtype=np.int16))
        diff = (diff * 32).clip(0, 255).astype(np.uint8)
        Image.fromarray(diff).save(target.with_name(target.name + "-diff.png"))


def bench_photo(path, camera, faces, exif, args, torch, gpu_status, save_target):
    runs, totals, peaks = [], [], []
    comparisons = None
    gpu_error = None
    for run in range(args.repeat):
        timings = {}
        start = perf_counter()
        data = path.read_bytes()
        timings["read"] = milliseconds(start)
        if run == 0 and not camera:
            camera = camera_model(data)

        start = perf_counter()
        off = decode_8bit(data)
        timings["decode_8bit"] = milliseconds(start)
        finish_export(off, "off", args.edge, exif, timings)
        del off

        start = perf_counter()
        linear = decode_headroom(data)
        timings["decode_headroom"] = milliseconds(start)
        del data
        h, w = linear.shape[:2]
        start = perf_counter()
        plan = plan_auto_look(linear, SETTINGS, faces=faces)
        timings["plan"] = milliseconds(start)
        start = perf_counter()
        cpu = apply_auto_look(linear, plan, SETTINGS)
        timings["apply_cpu"] = milliseconds(start)

        gpu = None
        if torch is not None and gpu_error is None:
            try:
                gpu, peak = gpu_apply(torch, gpu_status, linear, plan, timings)
                peaks.append(peak)
            except RuntimeError as exc:
                gpu_error = str(exc)
        del linear, plan

        cpu_image, cpu_jpeg = finish_export(Image.fromarray(cpu), "cpu", args.edge, exif, timings)
        gpu_image = gpu_jpeg = None
        if gpu is not None:
            gpu_image, gpu_jpeg = finish_export(Image.fromarray(gpu), "gpu", args.edge, exif, timings)

        if run == 0:
            if gpu is not None:
                comparisons = {
                    "full_resolution": compare(cpu, gpu),
                    "export_ready": compare(np.asarray(cpu_image), np.asarray(gpu_image)),
                }
            if args.edge != EXPORT_EDGE and (gpu is not None or save_target):
                cpu_image = prepare_image(Image.fromarray(cpu), "cpu", EXPORT_EDGE, {})
                if gpu is not None:
                    gpu_image = prepare_image(Image.fromarray(gpu), "gpu", EXPORT_EDGE, {})
                    comparisons["3000px_ready"] = compare(np.asarray(cpu_image), np.asarray(gpu_image))
                if save_target:
                    cpu_jpeg = encode_jpeg(cpu_image, exif)
                    if gpu_image is not None:
                        gpu_jpeg = encode_jpeg(gpu_image, exif)
            if save_target:
                save_images(save_target, cpu_image, gpu_image, cpu_jpeg, gpu_jpeg)
        del cpu, gpu, cpu_image, gpu_image, cpu_jpeg, gpu_jpeg

        runs.append(timings)
        totals.append({variant: e2e(timings, variant) for variant in VARIANTS})

    return {
        "path": str(path), "camera": camera, "megapixels": w * h / 1e6,
        "width": w, "height": h, "face_count": len(faces),
        "median_ms": {k: median(run[k] for run in runs) if all(k in run for run in runs) else None for k in STAGES},
        "end_to_end_ms": {v: median(run[v] for run in totals) if all(run[v] is not None for run in totals)
                          else None for v in VARIANTS},
        "cuda_peak_allocated_bytes": max(peaks, default=None),
        "equivalence": comparisons, "gpu_error": gpu_error,
    }


def print_report(report):
    def ms(value):
        return "n/a" if value is None else f"{value:.1f}"

    widths = {key: max(7, len(key)) for key in STAGES}
    print("Stage medians in ms")
    print(f"{'Photo':<19} {'Camera':<22} {'MP':>5} {'Faces':>5} "
          + " ".join(f"{key:>{widths[key]}}" for key in STAGES))
    for row in report["photos"]:
        print(f"{Path(row['path']).name:<19} {row['camera'] or 'n/a':<22} {row['megapixels']:5.1f} "
              f"{row['face_count']:5d} "
              + " ".join(f"{ms(row['median_ms'][key]):>{widths[key]}}" for key in STAGES))
    print("\nEnd-to-end ms (sum of measured stages including read and temp write)")
    print(f"{'Photo':<19} {'Auto off':>12} {'Auto CPU':>12} {'Auto GPU':>12}")
    for row in report["photos"]:
        print(f"{Path(row['path']).name:<19}"
              + "".join(f" {ms(row['end_to_end_ms'][v]):>12}" for v in VARIANTS))
    print(f"{'Batch total':<19}" + "".join(f" {ms(report['total_end_to_end_ms'][v]):>12}" for v in VARIANTS))
    if report["gpu"].get("warmup_ms") is not None:
        print(f"CUDA warm-up on {report['gpu']['device']} took {report['gpu']['warmup_ms']:.1f} ms")
    print(f"CUDA peak allocated across photos (MiB)  {ms(report['cuda_peak_allocated_mib'])}")
    for row in report["photos"]:
        name = Path(row["path"]).name
        if row["gpu_error"]:
            print(f"{name} GPU error  {row['gpu_error']}")
        if row["equivalence"] is not None:
            print(f"{name} CUDA peak allocated  {row['cuda_peak_allocated_bytes'] / 2**20:.1f} MiB")
            for label, diff in row["equivalence"].items():
                psnr = "inf" if diff["psnr_db"] is None else f"{diff['psnr_db']:.2f}"
                print(f"{name} {label}  max abs {diff['max_abs_diff']}  "
                      f"fraction >1 {diff['fraction_gt_1']:.6g}  PSNR {psnr} dB")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths", nargs="+", type=Path, help="RAW files to use instead of photos.tsv")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--edge", type=int, default=EXPORT_EDGE, help="export long edge (0 for full size)")
    parser.add_argument("--no-gpu", action="store_true")
    parser.add_argument("--json", type=Path, help="write the results as JSON")
    parser.add_argument("--save-dir", type=Path, help="save 3000 px CPU/GPU JPEGs and a 32x diff PNG")
    args = parser.parse_args()
    if args.repeat < 1 or args.edge < 0 or (args.limit is not None and args.limit < 1):
        parser.error("repeat and limit must be positive, and edge must be nonnegative")

    manifest = read_manifest()
    paths = [path.expanduser().absolute() for path in args.paths] if args.paths else list(manifest)
    paths = paths[:args.limit]
    if args.save_dir:
        args.save_dir.mkdir(parents=True, exist_ok=True)

    torch, gpu_status = init_gpu(args.no_gpu)
    print(f"GPU  {gpu_status['status']}", flush=True)
    results, errors = [], []
    db_path = ROOT / "trial_out" / "trial.db"
    face_status = "using trial_out/trial.db"
    with ExitStack() as stack:
        try:
            db = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
            stack.callback(db.close)
        except sqlite3.Error as exc:
            db = None
            face_status = f"using no faces because the database is unavailable ({exc})"
        version = pet_version() if db is not None else None
        faces_available = db is not None
        for index, path in enumerate(paths, 1):
            faces = []
            if faces_available:
                try:
                    faces = lookup_faces(db, path, version)
                except sqlite3.Error as exc:
                    faces_available = False
                    face_status = f"using no faces because the lookup failed ({exc})"
            exif = export_exif(db, path)
            target = args.save_dir / f"{index:02d}-{path.stem}" if args.save_dir else None
            try:
                results.append(bench_photo(path, manifest.get(path), faces, exif, args, torch, gpu_status, target))
            except (OSError, rawpy.LibRawError) as exc:
                errors.append({"path": str(path), "error": str(exc)})
                print(f"{path}  {exc}", file=sys.stderr, flush=True)
    print(f"Faces  {face_status}")

    totals = {v: [row["end_to_end_ms"][v] for row in results] for v in VARIANTS}
    peaks = [row["cuda_peak_allocated_bytes"] for row in results if row["cuda_peak_allocated_bytes"] is not None]
    report = {
        "edge": args.edge, "repeat": args.repeat, "gpu": gpu_status, "faces": face_status,
        "photos": results, "errors": errors,
        "total_end_to_end_ms": {v: sum(times) if times and None not in times else None for v, times in totals.items()},
        "cuda_peak_allocated_mib": max(peaks) / 2**20 if peaks else None,
    }
    print_report(report)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
