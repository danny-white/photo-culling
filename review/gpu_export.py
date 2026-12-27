"""Server-side Auto export with optional Torch acceleration."""

import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter
from traceback import clear_frames

from PIL import Image

import gpu_queue
from . import autolook, raw_render

log = logging.getLogger(__name__)
_SETTINGS = autolook.AutoSettings()


def _has_room(torch, device):
    free, _ = torch.cuda.mem_get_info(device)
    return free >= int(os.environ.get("CULLING_GPU_MIN_FREE_MB", "2048")) * 1024**2


class GpuGate:
    """Lease a device for one export, yielding None when the caller should use the CPU.

    A process-wide lock serializes jobs. The admission check and lock can be replaced
    by a DAN-362 scheduler lease without changing the callers or the lease lifetime.
    """

    _lock = threading.Lock()

    def __init__(self, timeout: float = 3.0):
        self.timeout = timeout

    @contextmanager
    def acquire(self, info):
        mode = os.environ.get("CULLING_GPU_EXPORT", "auto").lower()
        if mode == "off":
            info["gpu"] = "off"
            yield None
            return
        try:
            import torch
        except ImportError:
            info["gpu"] = "no-torch"
            yield None
            return

        if not self._lock.acquire(timeout=self.timeout):
            info["gpu"] = "busy"
            yield None
            return
        try:
            device = None
            if mode == "cpu":
                device = torch.device("cpu")
            elif torch.cuda.is_available():
                device = torch.device("cuda")
                # Behind the scheduler, memory is checked under the lease: starting it unloads what others left.
                if not gpu_queue.is_enabled() and not _has_room(torch, device):
                    info["gpu"] = "busy"
                    device = None
            if device is not None and device.type == "cuda" and gpu_queue.is_enabled():
                with gpu_queue.lease(
                    "photo-review",
                    "photo-export.v1",
                    priority="interactive",
                    timeout=self.timeout,
                    on_unavailable="skip",
                ) as lease:
                    if lease.skipped:
                        info["gpu"] = "busy"
                        yield None
                        return
                    lease.check_active()
                    if not _has_room(torch, device):
                        lease.finish("cancelled", "no_submit", 0)
                        info["gpu"] = "busy"
                        yield None
                        return
                    lease.progress("run", 0)
                    info["gpu"] = "yes"
                    yield device
                    lease.finish("ok", "unknown", 1)
                return
            if device is not None:
                info["gpu"] = "yes"
            yield device
        except Exception as error:
            # Drop failed jobs' tensor references before releasing cached CUDA allocations.
            clear_frames(error.__traceback__)
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass
            raise
        finally:
            self._lock.release()


_GATE = GpuGate()


def _ms(start):
    return (perf_counter() - start) * 1000


def _render_cpu(path, faces, edge, info):
    start = perf_counter()
    linear = raw_render.decode_raw_headroom(path)
    info["auto_decode"] = _ms(start)
    start = perf_counter()
    image = Image.fromarray(autolook.auto_look(linear, faces=faces))
    info["auto_look"] = _ms(start)
    del linear
    if edge and max(image.size) > edge:
        start = perf_counter()
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        image = autolook.output_sharpen(image)
        info["resize"] = _ms(start)
    return image


def _plan_torch(frame, faces):
    import torch

    step, center = autolook.auto_look_regions(frame.shape)
    lut = torch.from_numpy(autolook._SRGB).to(frame.device)
    r, g, b = lut[frame[::step, ::step].permute(2, 0, 1).to(torch.int32)]
    sample = (g + 0.2126 * (r - g) + 0.0722 * (b - g)).cpu().numpy()
    crop = frame[center].contiguous().cpu().numpy() if center is not None else None
    return autolook.plan_auto_look_from(sample, crop, frame.shape, _SETTINGS, faces=faces)


def _render_torch(path, faces, edge, device, info):
    import rawpy
    import torch

    from . import export_gpu, raw_gpu

    with torch.inference_mode():
        start = perf_counter()
        with rawpy.imread(str(path)) as raw:
            raw.unpack()
            unpacked = perf_counter()
            if raw_gpu.supports(raw):
                frame = raw_gpu.postprocess_torch(raw, device=device, return_tensor=True)
                info["decode"] = "gpu"
            else:
                frame = torch.from_numpy(raw_render.postprocess_headroom(raw)).to(device)
        info["auto_unpack"] = (unpacked - start) * 1000
        info["auto_decode"] = (export_gpu._timestamp(device) - unpacked) * 1000
        start = perf_counter()
        plan = _plan_torch(frame, faces)
        plan_ms = _ms(start)
        timings = {}
        pixels = export_gpu._export_auto_torch(
            frame, plan, _SETTINGS, edge=edge, device=device, timings=timings, allow_reduce=True)
        start = perf_counter()
        image = Image.fromarray(pixels)
        finish_ms = timings["resize"] + timings["sharpen"]
        info["auto_look"] = (plan_ms + timings["upload"] + timings["compute"] - finish_ms
                             + timings["download"] + _ms(start))
        info["resize"] = finish_ms
        return image


def render_auto(path, *, faces, edge) -> tuple[Image.Image, dict]:
    """Return an export-ready RGB image and stage timings in milliseconds."""
    info = dict(gpu="off", decode="cpu", resize=0.0)
    try:
        with _GATE.acquire(info) as device:
            if device is not None:
                image = _render_torch(path, faces, edge, device, info)
                return image, info
    except Exception as error:
        name = type(error).__name__
        log.warning("GPU Auto export failed for %r (%s)", Path(path).name, name)
        info = dict(gpu=f"error:{name}", decode="cpu", resize=0.0)
    return _render_cpu(path, faces, edge, info), info
