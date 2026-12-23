"""One memory budget for the review server's full-size pictures.

A full decode briefly needs far more than the picture it produces. Measured peaks (DAN-484):

    42 MP ARW          13 bytes a pixel, 0.53 GB    kept as an array: 3 bytes a pixel, 0.12 GB
    42 MP merged HDR   18 bytes a pixel, 0.73 GB
    53 MP panorama     19 bytes a pixel, 0.97 GB

Counting pictures or decodes does not bound that, so the server used to run past its container's
4 GB and be killed. Here the pictures kept and the decodes in progress share one budget in bytes.
A decode reserves its peak first: the least recently used pictures are dropped to make room, and
if that is not enough it waits for another decode to finish.

A holder of a reservation must not ask for a second one: two of them could wait for each other.
Nor may a request wait for one while it holds a picture, which is memory nothing here can count.
Work on a picture already in hand uses claim(), which never waits.
"""
from __future__ import annotations

import contextlib
import ctypes
import os
import threading
from collections import OrderedDict

MB = 1024**2
# What is left of the container's 4 GB after the server itself (about 1.1 GB with the search and
# People indexes loaded), with room for the pictures being cropped and encoded.
BUDGET = int(os.environ.get("CULLING_DECODE_MB", "2300")) * MB

LINEAR_DNG = 20          # bytes a pixel at the peak of a LibRaw decode: three colours a pixel...
BAYER = 14               # ...or one
OPENED = 12              # a JPEG or HEIC opened, turned upright and converted


M_MMAP_THRESHOLD = -3     # mallopt's number for it, from malloc.h
OWN_MAPPING = 8 * MB


def return_freed_pictures() -> bool:
    """Have glibc hand each big block back to the system as soon as it is freed.

    Pillow stores a picture in 16 MB blocks. By default glibc raises its own limit once it has seen
    a few, then keeps the freed ones in its heaps: after a run of full-size saves that was 1.6 GB
    nothing was using. Fixing the limit at 1 MB instead would make those saves slower."""
    try:
        return bool(ctypes.CDLL(None).mallopt(M_MMAP_THRESHOLD, OWN_MAPPING))
    except (AttributeError, OSError):    # not glibc
        return False


def raw_cost(path, pixels: int) -> int:
    """The peak of one full RAW decode. A DNG is counted as three colours a pixel, as the merges
    are: telling a Bayer DNG apart means unpacking it, which is most of the memory."""
    return pixels * (LINEAR_DNG if str(path).lower().endswith(".dng") else BAYER)


class DecodeMemory:
    def __init__(self, budget: int | None = None):
        self.budget = BUDGET if budget is None else budget
        self._cond = threading.Condition()
        self._kept: OrderedDict = OrderedDict()      # key -> (bytes, drop), least recently used first
        self._kept_bytes = 0
        self._reserved = 0
        self._waiting = 0                            # requests someone is waiting for, not decode-ahead

    def keep(self, key, size: int, drop) -> None:
        """Count a picture that stays in memory. drop() must let go of it; it is called without
        this object's lock, by whichever thread needs the room."""
        with self._cond:
            self._forget(key)
            self._kept[key] = (size, drop)
            self._kept_bytes += size

    def touch(self, key) -> None:
        with self._cond:
            if key in self._kept:
                self._kept.move_to_end(key)

    def forget(self, key) -> None:
        """A cache let go of a picture by itself."""
        with self._cond:
            self._forget(key)
            self._cond.notify_all()

    def _forget(self, key) -> None:
        size, _ = self._kept.pop(key, (0, None))
        self._kept_bytes -= size

    @contextlib.contextmanager
    def reserve(self, size: int, background: bool = False):
        """Hold `size` bytes for a decode. One bigger than the whole budget runs on its own.
        background: decode-ahead, which lets the requests someone is waiting for go first."""
        size = min(size, self.budget)
        waiting = not background
        with self._cond:
            self._waiting += waiting
        try:
            while True:
                with self._cond:
                    if self._reserved + size <= self.budget and not (background and self._waiting):
                        drops = self._make_room(size)
                        self._reserved += size
                        self._waiting -= waiting
                        waiting = False
                        self._cond.notify_all()
                        break
                    self._cond.wait()
        except BaseException:
            with self._cond:
                self._waiting -= waiting
                self._cond.notify_all()
            raise
        try:
            # Popped as they go: a drop left in this frame would keep its picture alive until the
            # decode it made room for had finished.
            while drops:
                drops.pop()()
            yield
        finally:
            with self._cond:
                self._reserved -= size
                self._cond.notify_all()

    @contextlib.contextmanager
    def claim(self, size: int):
        """Count `size` bytes for work on a picture already decoded, without waiting. This can pass
        the budget for a moment, so callers limit how many do it at once; new decodes wait for it."""
        with self._cond:
            drops = self._make_room(size)
            self._reserved += size
        try:
            while drops:
                drops.pop()()
            yield
        finally:
            with self._cond:
                self._reserved -= size
                self._cond.notify_all()

    def _make_room(self, size: int) -> list:
        """Stop counting the least recently used pictures until `size` more bytes fit. Returns their
        drops, to be called without the lock."""
        drops = []
        while self._kept and self._reserved + size + self._kept_bytes > self.budget:
            key = next(iter(self._kept))
            drops.append(self._kept[key][1])
            self._forget(key)
        return drops

    def usage(self) -> dict:
        with self._cond:
            return dict(kept=self._kept_bytes, pictures=len(self._kept), reserved=self._reserved)
