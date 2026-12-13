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
sys.path.insert(0, str(ROOT))

from review.autolook import AutoSettings, apply_auto_look, output_sharpen, plan_auto_look  # noqa: E402
from review.autolook_gpu import _apply_auto_look_torch, apply_auto_look_torch  # noqa: E402

SETTINGS = AutoSettings()
EXPORT_EDGE = 3000
COMMON = (
    "read", "decode_headroom", "unpack", "postprocess", "decode_8bit", "plan", "apply_cpu",
    "apply_gpu", "upload", "compute", "download", "decode_half", "plan_half", "apply_half",
    "export_gpu", "export_gpu_upload", "export_gpu_compute", "export_gpu_download", "export_gpu_pil_fallback",
    "export_half_gpu", "export_half_gpu_upload", "export_half_gpu_compute",
    "export_half_gpu_download", "export_half_gpu_pil_fallback",
)
VARIANTS = ("off", "off_gpu", "cpu", "gpu", "auto_gpu", "half", "half_gpu")
FINISH = ("resize", "sharpen", "encode", "write")
VARIANT_LABELS = ("Auto off", "Off GPU resize", "Auto CPU", "GPU look", "GPU export", "Half CPU", "Half GPU")


def finish_key(stage, variant):
    if stage in ("resize", "sharpen"):
        variant = {"gpu": "gpu_look", "off_gpu": "gpu_off", "auto_gpu": "gpu"}.get(variant, variant)
    return f"{stage}_{variant}"


STAGES = COMMON + tuple(finish_key(stage, variant) for variant in VARIANTS for stage in FINISH)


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


def decode_headroom(data, timings, *, half_size=False):
    # Same postprocess options as review/raw_render.py, using the buffered file.
    start = perf_counter()
    with rawpy.imread(io.BytesIO(data)) as raw:
        _ = raw.raw_image_visible
        del _
        unpacked = perf_counter()
        rgb = raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                              gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend,
                              half_size=half_size)
        if not half_size:
            timings["unpack"] = (unpacked - start) * 1000
            timings["postprocess"] = milliseconds(unpacked)
    timings["decode_half" if half_size else "decode_headroom"] = milliseconds(start)
    return rgb


def decode_8bit(data):
    with rawpy.imread(io.BytesIO(data)) as raw:
        return raw.postprocess(use_camera_wb=True)


def prepare_image(image, variant, edge, timings):
    resize_key = finish_key("resize", variant)
    sharpen_key = finish_key("sharpen", variant)
    timings[resize_key] = timings[sharpen_key] = 0.0
    if edge and max(image.size) > edge:
        start = perf_counter()
        if variant == "off":
            image = image.copy()
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        timings[resize_key] = milliseconds(start)
        if variant != "off":
            start = perf_counter()
            image = output_sharpen(image)
            timings[sharpen_key] = milliseconds(start)
    return image


def encode_jpeg(image, exif):
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=92, exif=exif)
    return buffer.getvalue()


def finish_export(image, variant, edge, exif, timings):
    image = prepare_image(image, variant, edge, timings)
    return image, encode_and_write(image, variant, exif, timings)


def encode_and_write(image, variant, exif, timings):
    start = perf_counter()
    jpeg = encode_jpeg(image, exif)
    timings[f"encode_{variant}"] = milliseconds(start)
    start = perf_counter()
    with tempfile.TemporaryFile(dir="/tmp") as temp:
        temp.write(jpeg)
    timings[f"write_{variant}"] = milliseconds(start)
    return jpeg


def compare(cpu, gpu):
    sizes = {}
    if cpu.shape != gpu.shape:
        # A half decode can round the short edge differently. Compare the
        # common center area while keeping both exports at their original size.
        sizes = {"reference_size": cpu.shape[:2][::-1], "comparison_size": gpu.shape[:2][::-1]}
        height, width = min(cpu.shape[0], gpu.shape[0]), min(cpu.shape[1], gpu.shape[1])

        def center(arr):
            y, x = (arr.shape[0] - height) // 2, (arr.shape[1] - width) // 2
            return arr[y:y + height, x:x + width]

        cpu, gpu = center(cpu), center(gpu)
    max_abs = count_different = count_gt_one = count_gt_two = squared_error = 0
    luma_error = 0.0
    for y in range(0, len(cpu), 128):
        diff = np.subtract(cpu[y:y + 128], gpu[y:y + 128], dtype=np.int16)
        luma_error += np.abs(0.2126 * diff[..., 0] + 0.7152 * diff[..., 1] + 0.0722 * diff[..., 2]).sum()
        np.abs(diff, out=diff)
        max_abs = max(max_abs, int(diff.max()))
        count_different += int(np.count_nonzero(diff))
        count_gt_one += int(np.count_nonzero(diff > 1))
        count_gt_two += int(np.count_nonzero(diff > 2))
        squared_error += int(np.square(diff, dtype=np.int32).sum(dtype=np.int64))
    return {
        "max_abs_diff": max_abs,
        "fraction_different": count_different / cpu.size,
        "fraction_gt_1": count_gt_one / cpu.size,
        "fraction_gt_2": count_gt_two / cpu.size,
        "mean_abs_luma_diff": luma_error / (cpu.size // 3),
        # null represents infinite PSNR for exactly equal arrays.
        "psnr_db": 10 * math.log10(255**2 * cpu.size / squared_error) if squared_error else None,
        **sizes,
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
        "off": ("decode_8bit", "resize_off"),
        "off_gpu": ("decode_8bit", "resize_gpu_off"),
        "cpu": ("decode_headroom", "plan", "apply_cpu", "resize_cpu", "sharpen_cpu"),
        "gpu": ("decode_headroom", "plan", "apply_gpu", "resize_gpu_look", "sharpen_gpu_look"),
        "auto_gpu": ("decode_headroom", "plan", "export_gpu"),
        "half": ("decode_half", "plan_half", "apply_half", "resize_half", "sharpen_half"),
        "half_gpu": ("decode_half", "plan_half", "export_half_gpu"),
    }
    keys = render[variant] + (f"encode_{variant}", f"write_{variant}")
    return sum(timings[k] for k in keys) if all(k in timings for k in keys) else None


def save_images(target, cpu_image, gpu_image, cpu_jpeg, gpu_jpeg):
    target.with_name(target.name + "-cpu.jpg").write_bytes(cpu_jpeg)
    if gpu_image is not None:
        target.with_name(target.name + "-gpu.jpg").write_bytes(gpu_jpeg)
        diff = np.abs(np.subtract(np.asarray(cpu_image), np.asarray(gpu_image), dtype=np.int16))
        diff = (diff * 32).clip(0, 255).astype(np.uint8)
        Image.fromarray(diff).save(target.with_name(target.name + "-diff.png"))


def save_half_comparison(target, full_image, half_image, half_jpeg):
    target.with_name(target.name + "-half.jpg").write_bytes(half_jpeg)
    pair = Image.new("RGB", (1600, 800))
    for index, image in enumerate((full_image, half_image)):
        x, y = (image.width - 800) // 2, (image.height - 800) // 2
        pair.paste(image.crop((x, y, x + 800, y + 800)), (800 * index, 0))
    pair.save(target.with_name(target.name + "-full-vs-half-crop.png"))


def gpu_off_export(rgb, edge, exif, timings):
    from review.export_gpu import thumbnail_8bit_torch

    start = perf_counter()
    out = thumbnail_8bit_torch(rgb, edge, device="cuda")
    timings["resize_gpu_off"] = milliseconds(start)
    timings["sharpen_gpu_off"] = 0.0
    image = Image.fromarray(out)
    encode_and_write(image, "off_gpu", exif, timings)
    return image


def gpu_auto_export(linear, plan, edge, exif, timings, *, half=False):
    from review.export_gpu import _export_auto_torch

    variant, key = ("half_gpu", "export_half_gpu") if half else ("auto_gpu", "export_gpu")
    stages = {}
    start = perf_counter()
    out = _export_auto_torch(linear, plan, SETTINGS, edge=edge, device="cuda", timings=stages)
    timings[key] = milliseconds(start)
    for stage in ("upload", "compute", "download", "pil_fallback"):
        timings[f"{key}_{stage}"] = stages[stage]
    for stage in ("resize", "sharpen"):
        if not stages["pil_fallback"]:
            timings[finish_key(stage, variant)] = stages[stage]
    image = Image.fromarray(out)
    encode_and_write(image, variant, exif, timings)
    return image


def bench_photo(path, camera, faces, exif, args, torch, gpu_status, save_target):
    runs, totals, peaks = [], [], []
    comparisons = {}
    gpu_error = None
    for run in range(args.repeat):
        timings = {}
        first_run = run == 0
        start = perf_counter()
        data = path.read_bytes()
        timings["read"] = milliseconds(start)
        if first_run and not camera:
            camera = camera_model(data)

        start = perf_counter()
        off = decode_8bit(data)
        timings["decode_8bit"] = milliseconds(start)
        start = perf_counter()
        off_pil = Image.fromarray(off)
        wrap_ms = milliseconds(start)
        off_image, _ = finish_export(off_pil, "off", args.edge, exif, timings)
        timings["resize_off"] += wrap_ms
        if torch is not None and gpu_error is None:
            try:
                torch.cuda.reset_peak_memory_stats()
                off_gpu_image = gpu_off_export(off, args.edge, exif, timings)
                peaks.append(torch.cuda.max_memory_allocated())
                if first_run:
                    if args.edge != EXPORT_EDGE:
                        from review.export_gpu import thumbnail_8bit_torch

                        off_image = prepare_image(off_pil, "off", EXPORT_EDGE, {})
                        off_gpu_image = Image.fromarray(thumbnail_8bit_torch(off, EXPORT_EDGE, "cuda"))
                    comparisons["off_gpu_3000px_ready"] = compare(np.asarray(off_image), np.asarray(off_gpu_image))
                del off_gpu_image
            except RuntimeError as exc:
                gpu_error = str(exc)
        del off, off_pil, off_image

        linear = decode_headroom(data, timings)
        h, w = linear.shape[:2]
        start = perf_counter()
        plan = plan_auto_look(linear, SETTINGS, faces=faces)
        timings["plan"] = milliseconds(start)
        start = perf_counter()
        cpu = apply_auto_look(linear, plan, SETTINGS)
        timings["apply_cpu"] = milliseconds(start)
        cpu_at_edge, cpu_jpeg = finish_export(Image.fromarray(cpu), "cpu", args.edge, exif, timings)
        cpu_image = cpu_at_edge
        eligible = (max(h, w) + 1) // 2 >= EXPORT_EDGE
        if first_run and args.edge != EXPORT_EDGE and (eligible or torch is not None or save_target):
            cpu_image = prepare_image(Image.fromarray(cpu), "cpu", EXPORT_EDGE, {})
            if save_target:
                cpu_jpeg = encode_jpeg(cpu_image, exif)

        gpu_image = gpu_jpeg = None
        if torch is not None and gpu_error is None:
            try:
                gpu, peak = gpu_apply(torch, gpu_status, linear, plan, timings)
                peaks.append(peak)
                gpu_image, gpu_jpeg = finish_export(Image.fromarray(gpu), "gpu", args.edge, exif, timings)
                if first_run:
                    comparisons["full_resolution"] = compare(cpu, gpu)
                    comparisons["export_ready"] = compare(np.asarray(cpu_at_edge), np.asarray(gpu_image))
                    if args.edge != EXPORT_EDGE:
                        gpu_image = prepare_image(Image.fromarray(gpu), "gpu", EXPORT_EDGE, {})
                        comparisons["3000px_ready"] = compare(np.asarray(cpu_image), np.asarray(gpu_image))
                        if save_target:
                            gpu_jpeg = encode_jpeg(gpu_image, exif)
                del gpu

                auto_gpu_image = gpu_auto_export(linear, plan, args.edge, exif, timings)
                peaks.append(torch.cuda.max_memory_allocated())
                if first_run:
                    if args.edge != EXPORT_EDGE:
                        from review.export_gpu import export_auto_torch

                        auto_gpu_image = Image.fromarray(export_auto_torch(linear, plan, SETTINGS, edge=EXPORT_EDGE))
                    comparisons["auto_gpu_3000px_ready"] = compare(np.asarray(cpu_image), np.asarray(auto_gpu_image))
                del auto_gpu_image
            except RuntimeError as exc:
                gpu_error = str(exc)
        del linear, plan, cpu

        if first_run and save_target:
            save_images(save_target, cpu_image, gpu_image, cpu_jpeg, gpu_jpeg)
        del gpu_image, cpu_jpeg, gpu_jpeg

        if eligible:
            half = decode_headroom(data, timings, half_size=True)
            if max(half.shape[:2]) >= EXPORT_EDGE:
                start = perf_counter()
                half_plan = plan_auto_look(half, SETTINGS, faces=faces)
                timings["plan_half"] = milliseconds(start)
                start = perf_counter()
                half_rgb = apply_auto_look(half, half_plan, SETTINGS)
                timings["apply_half"] = milliseconds(start)
                half_image, half_jpeg = finish_export(Image.fromarray(half_rgb), "half", EXPORT_EDGE, exif, timings)
                del half_rgb
                if first_run:
                    comparisons["half_3000px_ready"] = compare(np.asarray(cpu_image), np.asarray(half_image))
                    if save_target:
                        save_half_comparison(save_target, cpu_image, half_image, half_jpeg)
                if torch is not None and gpu_error is None:
                    try:
                        half_gpu_image = gpu_auto_export(half, half_plan, EXPORT_EDGE, exif, timings, half=True)
                        peaks.append(torch.cuda.max_memory_allocated())
                        if first_run:
                            comparisons["half_gpu_3000px_ready"] = compare(np.asarray(half_image), np.asarray(half_gpu_image))
                            comparisons["half_gpu_vs_full_cpu_3000px"] = compare(np.asarray(cpu_image), np.asarray(half_gpu_image))
                        del half_gpu_image
                    except RuntimeError as exc:
                        gpu_error = str(exc)
                del half_plan, half_image, half_jpeg
            del half
        del data, cpu_image, cpu_at_edge

        runs.append(timings)
        totals.append({variant: e2e(timings, variant) for variant in VARIANTS})

    return {
        "path": str(path), "camera": camera, "megapixels": w * h / 1e6,
        "width": w, "height": h, "face_count": len(faces),
        "median_ms": {k: median(run[k] for run in runs) if all(k in run for run in runs) else None for k in STAGES},
        "end_to_end_ms": {
            v: median(total[v] + run["read"] for total, run in zip(totals, runs, strict=True))
            if all(run[v] is not None for run in totals) else None for v in VARIANTS
        },
        "end_to_end_no_read_ms": {v: median(run[v] for run in totals) if all(run[v] is not None for run in totals)
                                 else None for v in VARIANTS},
        "cuda_peak_allocated_bytes": max(peaks, default=None),
        "equivalence": comparisons or None, "gpu_error": gpu_error,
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
    for key, label in (("end_to_end_ms", "including NAS read"), ("end_to_end_no_read_ms", "excluding NAS read")):
        print(f"\nEnd-to-end ms ({label}, including encode and temp write)")
        print(f"{'Photo':<19}" + "".join(f" {label:>15}" for label in VARIANT_LABELS))
        for row in report["photos"]:
            print(f"{Path(row['path']).name:<19}" + "".join(f" {ms(row[key][v]):>15}" for v in VARIANTS))
        print(f"{'Batch total':<19}" + "".join(f" {ms(report[f'total_{key}'][v]):>15}" for v in VARIANTS))
    if report["gpu"].get("warmup_ms") is not None:
        print(f"CUDA warm-up on {report['gpu']['device']} took {report['gpu']['warmup_ms']:.1f} ms")
    print(f"CUDA peak allocated across photos (MiB)  {ms(report['cuda_peak_allocated_mib'])}")
    for row in report["photos"]:
        name = Path(row["path"]).name
        if row["gpu_error"]:
            print(f"{name} GPU error  {row['gpu_error']}")
        if row["cuda_peak_allocated_bytes"] is not None:
            print(f"{name} CUDA peak allocated  {row['cuda_peak_allocated_bytes'] / 2**20:.1f} MiB")
        if row["equivalence"] is not None:
            for label, diff in row["equivalence"].items():
                psnr = "inf" if diff["psnr_db"] is None else f"{diff['psnr_db']:.2f}"
                sizes = (f"  center overlap of {diff['reference_size']} and {diff['comparison_size']}"
                         if "reference_size" in diff else "")
                print(f"{name} {label}  max abs {diff['max_abs_diff']}  "
                      f"fraction different {diff['fraction_different']:.6g}  "
                      f"fraction >1 {diff['fraction_gt_1']:.6g}  fraction >2 {diff['fraction_gt_2']:.6g}  "
                      f"PSNR {psnr} dB  mean absolute luma difference {diff['mean_abs_luma_diff']:.4f}{sizes}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths", nargs="+", type=Path, help="RAW files to use instead of photos.tsv")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--edge", type=int, default=EXPORT_EDGE, help="export long edge (0 for full size)")
    parser.add_argument("--no-gpu", action="store_true")
    parser.add_argument("--json", type=Path, help="write the results as JSON")
    parser.add_argument("--save-dir", type=Path, help="save 3000 px JPEGs, a 32x CPU/GPU diff PNG, and a full/half crop pair")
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

    peaks = [row["cuda_peak_allocated_bytes"] for row in results if row["cuda_peak_allocated_bytes"] is not None]
    report = {
        "edge": args.edge, "repeat": args.repeat, "gpu": gpu_status, "faces": face_status,
        "photos": results, "errors": errors,
        "cuda_peak_allocated_mib": max(peaks) / 2**20 if peaks else None,
    }
    for key in ("end_to_end_ms", "end_to_end_no_read_ms"):
        totals = {v: [row[key][v] for row in results] for v in VARIANTS}
        report[f"total_{key}"] = {
            v: sum(available) if (available := [t for t in times if t is not None])
            and (v in ("half", "half_gpu") or len(available) == len(times)) else None
            for v, times in totals.items()
        }
    print_report(report)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
