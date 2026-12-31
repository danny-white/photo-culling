"""Which photos Lightroom doesn't have, and asking the plug-in to add them (DAN-571).

Lightroom should hold every photo on the NAS. A day with one missing is marked in the app until the photo is
in Lightroom or its file is gone from the NAS. This module has the parts that need no server: what counts as
one photo, which files are still on the disk, and the request file the plug-in reads.
"""
import os
import re
import threading
import time
from pathlib import Path

import stacks

ADD_FILE = "lightroom-add.tsv"          # in the inbox: photos to add, whatever their flag
ADD_HEADER = "#cull-add v1"
SAME_SHOT_S = 2.0                       # a RAW and its JPEG can disagree about the fraction of a second
_COPY_SUFFIX = re.compile(r"-\d$")      # Lightroom and Finder name a second copy "DSC_0112-2"


def _stem(path: str) -> str:
    return Path(path).stem.lower()


def photo_groups(rows, root: str) -> dict[str, list[list[str]]]:
    """{day: [[path, ...], ...]}: the files of each day that are one photo. Lightroom having any of them is
    enough. `rows` are (path, capture_ts, size, phash).

    One photo is a RAW and its JPEG (same name), a renamed half or copy (`DSC_0112-2.NEF` beside
    `DSC_0112.jpg`, taken at the same moment), and an exact copy in another folder (same name, moment, size
    and picture). A neighbour in a burst never matches: its name differs."""
    days: dict[str, dict[str, list]] = {}
    copies: dict[tuple, list[str]] = {}
    for path, ts, size, phash in rows:
        if not path.startswith(root + "/") or path.count("/") < root.count("/") + 2:
            continue
        name = _COPY_SUFFIX.sub("", _stem(path))
        days.setdefault(path[len(root) + 1:].rsplit("/", 1)[0], {}).setdefault(name, []).append((path, ts))
        if ts and size and phash:
            copies.setdefault((name, ts, size, phash), []).append(path)
    elsewhere = {p: paths for paths in copies.values() if len(paths) > 1 for p in paths}
    out = {}
    for day, names in days.items():
        out[day] = groups = []
        for files in names.values():
            found: list[list[tuple]] = []
            for path, ts in sorted(files, key=lambda f: (f[1] is None, f[1] or 0, f[0])):
                same = next((g for g in found if any(
                    _stem(p) == _stem(path) or (ts and t and abs(ts - t) <= SAME_SHOT_S) for p, t in g)), None)
                if same is None:
                    found.append([(path, ts)])
                else:
                    same.append((path, ts))
            for g in found:
                paths = [p for p, _ in g]
                groups.append(paths + sorted({c for p in paths for c in elsewhere.get(p, ())} - set(paths)))
    return out


def files_to_add(group: list[str], day_dir: str) -> list[str]:
    """The files that bring one photo into Lightroom: the RAW and what shares its name, never a second copy."""
    here = [p for p in group if p.rsplit("/", 1)[0] == day_dir]
    if not here:
        return []
    lead = min(here, key=lambda p: (Path(p).suffix.lower() not in stacks.RAW_EXTENSIONS, len(p), p))
    return [p for p in here if _stem(p) == _stem(lead)]


class Folders:
    """The files in the library's day folders, listed in the background so a sleeping NAS never holds up the
    days list. An answer is only used when the library itself could be read."""

    def __init__(self, root: str, ttl_s: float = 60.0):
        self.root, self.ttl_s = Path(root), ttl_s
        self._names: dict[str, tuple[float, frozenset]] = {}
        self._lock = threading.Lock()
        self._busy = False

    def refresh(self, days) -> None:
        for day in days:
            folder, asked = self.root / day, time.monotonic()
            try:
                names = frozenset(os.listdir(folder))
            except FileNotFoundError:
                # Gone, or the share is not mounted? Its parent tells: with no share there is none either.
                if not folder.parent.is_dir():
                    continue
                names = frozenset()
            except OSError:
                continue
            with self._lock:
                # Two listings can overlap: the one that began later is the newer one.
                if day not in self._names or self._names[day][0] <= asked:
                    self._names[day] = (asked, names)

    def refresh_soon(self, days) -> None:
        now = time.monotonic()
        with self._lock:
            stale = [d for d in days if d not in self._names or now - self._names[d][0] > self.ttl_s]
            if self._busy or not stale:
                return
            self._busy = True

        def run():
            try:
                self.refresh(stale)
            finally:
                with self._lock:
                    self._busy = False
        threading.Thread(target=run, daemon=True, name="library-folders").start()

    def gone(self, day: str, path: str) -> bool:
        """Whether the last listing of this day shows the file deleted. False when it was never listed."""
        with self._lock:
            known = self._names.get(day)
        return known is not None and path.rsplit("/", 1)[-1] not in known[1]


def missing(groups: list[list[str]], day: str, root: str, in_lightroom: set[str], folders=None) -> list[list[str]]:
    """The files of each photo of a day that Lightroom doesn't have, without the files deleted from the NAS."""
    out = []
    for group in groups:
        if in_lightroom.isdisjoint(group):
            here = [p for p in group if p.startswith(f"{root}/{day}/")
                    and not (folders and folders.gone(day, p))]
            if here:
                out.append(here)
    return out


def write_requests(inbox: Path, paths) -> None:
    """Replace the request file. A rename, because overwriting pads files with zero bytes on this share."""
    target = inbox / ADD_FILE
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as fh:
            fh.write(ADD_HEADER + "\n")
            for p in paths:
                fh.write("\t".join(Path(p).parts[-2:]) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
