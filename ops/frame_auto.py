"""Render the Lightroom Frame Auto list and mirror it to its dedicated gallery."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

from review import gpu_export
from review.autolook import AUTO_LOOK_VERSION

INPUT = Path("/mnt/Passport_AICullInbox/frame-auto.tsv")
SOURCE = Path("/mnt/passport")
CACHE = Path.home() / ".local/share/photo-culling/frame-auto"
SHARE = "//mycloud/Passport"
GALLERY = "Galleries/frame-auto"
HEADER = "#frame-auto v1"
RENDER_VERSION = f"auto-{AUTO_LOOK_VERSION}/frame-1"
EDGE = 1600
QUALITY = 90
SMB_BATCH_SIZE = 50
DIGEST = re.compile(r"[0-9a-f]{64}")
REMOTE_TEMP = re.compile(r"\.frame-auto-[0-9a-f]{64}\.tmp")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
SMB_NAME = re.compile(r'[^/\\:*?"<>|\x00-\x1f\x7f]+')
LIST_ENTRY = re.compile(
    r"^  (.*?) +([A-Z]*) +(\d+)  (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) .+$"
)
LIST_FOOTER = re.compile(r"\s*\d+ blocks of size \d+\. \d+ blocks available\s*")


@dataclass(frozen=True)
class Photo:
    relpath: str
    capture: datetime


@dataclass(frozen=True)
class RenderInput:
    source_size: int
    source_mtime_ns: int
    capture: str
    version: str


@dataclass(frozen=True)
class Render:
    output_name: str
    source: RenderInput
    jpeg_sha256: str
    jpeg_size: int

    @property
    def blob_name(self) -> str:
        return self.jpeg_sha256 + ".jpg"


@dataclass
class Summary:
    listed: int = 0
    in_window: int = 0
    rendered: int = 0
    on_gpu: int = 0
    unchanged: int = 0
    uploaded: int = 0
    deleted: int = 0
    failed: int = 0

    def print(self):
        counts = ", ".join(f"{key.replace('_', ' ')} {value}" for key, value in asdict(self).items())
        print(f"Frame Auto: {counts}", flush=True)


def parse_tsv(lines) -> list[Photo]:
    lines = iter(lines)
    if next(lines, "").rstrip("\r\n") != HEADER:
        raise ValueError(f"expected {HEADER!r} on the first line")
    photos = []
    seen = set()
    for number, line in enumerate(lines, start=2):
        fields = line.rstrip("\r\n").split("\t")
        if len(fields) != 2:
            raise ValueError(f"TSV line {number}: expected two tab-separated fields")
        relpath, capture = fields
        if (any(part in ("", ".", "..") for part in relpath.split("/"))
                or "\\" in relpath or CONTROL.search(relpath)):
            raise ValueError(f"TSV line {number}: invalid Passport-relative path")
        if relpath in seen:
            raise ValueError(f"TSV line {number}: duplicate relative path")
        try:
            taken = datetime.fromisoformat(capture)
            if taken.isoformat(timespec="seconds") != capture:
                raise ValueError
        except ValueError:
            raise ValueError(f"TSV line {number}: expected YYYY-MM-DDTHH:MM:SS") from None
        photos.append(Photo(relpath, taken))
        seen.add(relpath)
    return photos


def within_window(photos: list[Photo], now: datetime) -> list[Photo]:
    oldest = now - timedelta(days=730)
    return [photo for photo in photos if oldest <= photo.capture <= now]


def output_names(photos: list[Photo]) -> dict[str, str]:
    names = {}
    used = set()
    collisions = []
    for photo in sorted(photos, key=lambda photo: photo.relpath):
        base = f"{photo.capture:%Y%m%d}-{Path(photo.relpath).stem}"
        name = base + ".jpg"
        if name.casefold() in used:
            collisions.append((photo.relpath, base))
        else:
            names[photo.relpath] = name
            used.add(name.casefold())
    for relpath, base in collisions:
        suffix = hashlib.sha1(relpath.encode("utf-8")).hexdigest()[:6]
        name = f"{base}-{suffix}.jpg"
        if name.casefold() in used:
            raise ValueError(f"six-character output name collision for {relpath!r}")
        names[relpath] = name
        used.add(name.casefold())
    return names


def load_manifest(path: Path) -> tuple[dict[str, Render], dict[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, {}
    try:
        if data["schema"] != 1:
            raise ValueError("unknown schema")
        renders = {}
        for relpath, row in data["renders"].items():
            entry = Render(**{**row, "source": RenderInput(**row["source"])})
            if not DIGEST.fullmatch(entry.jpeg_sha256):
                raise ValueError("invalid JPEG digest")
            renders[relpath] = entry
        mirrored = data["mirrored"]
        if not isinstance(mirrored, dict):
            raise ValueError("invalid mirror state")
        return renders, mirrored
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError(f"invalid manifest: {error}") from error


def save_manifest(path: Path, renders: dict[str, Render], mirrored: dict[str, str]):
    data = {"schema": 1, "renders": {key: asdict(value) for key, value in renders.items()},
            "mirrored": mirrored}
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def needs_render(entry: Render | None, source: RenderInput, blobs: Path) -> bool:
    if entry is None or entry.source != source:
        return True
    try:
        return (blobs / entry.blob_name).stat().st_size != entry.jpeg_size
    except FileNotFoundError:
        return True


def source_input(path: Path, photo: Photo) -> RenderInput:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("source is not a regular file")
    return RenderInput(info.st_size, info.st_mtime_ns, photo.capture.isoformat(timespec="seconds"), RENDER_VERSION)


def indexed_paths(db, paths: set[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
    """Use the same parent-folder and filename identity as the Lightroom sync."""
    matches = defaultdict(list)
    for path, filename in db.execute("SELECT path, filename FROM images"):
        key = (Path(path).parent.name, filename)
        if key in paths:
            matches[key].append(path)
    return matches


def face_boxes(db, matches: dict, path: Path):
    candidates = matches.get((path.parent.name, path.name), ())
    if str(path) in candidates:
        match = str(path)
    elif len(candidates) == 1:
        match = candidates[0]
    else:
        return None
    from photo_cull import PET_VERSION

    return db.execute(
        "SELECT x0, y0, x1, y1, score FROM faces "
        "WHERE path=? AND score>=0.65 AND face_version<>?", (match, PET_VERSION),
    ).fetchall() or None


def render_jpeg(path: Path, photo: Photo, faces, target: Path) -> bool:
    """Render through the app's Auto export; return True when the GPU did the work."""
    # render_auto leases the GPU when there is room and otherwise renders on the CPU.
    image, info = gpu_export.render_auto(path, faces=faces, edge=EDGE)
    exif = Image.Exif()
    # LibRaw has already applied the camera orientation to the pixels.
    exif[274] = 1
    stamp = photo.capture.strftime("%Y:%m:%d %H:%M:%S")
    exif[306] = stamp
    exif.get_ifd(0x8769).update({36867: stamp, 36868: stamp})
    image.save(target, "JPEG", quality=QUALITY, exif=exif)
    return info.get("gpu") == "yes"


def cache_render(path: Path, photo: Photo, source: RenderInput, name: str, blobs: Path,
                 faces) -> tuple[Render, bool]:
    temp = blobs / ".render.tmp"
    try:
        on_gpu = render_jpeg(path, photo, faces, temp)
        if source_input(path, photo) != source:
            raise ValueError("source changed during render")
        with temp.open("rb") as jpeg:
            digest = hashlib.file_digest(jpeg, "sha256").hexdigest()
        entry = Render(name, source, digest, temp.stat().st_size)
        temp.replace(blobs / entry.blob_name)
        return entry, on_gpu
    finally:
        temp.unlink(missing_ok=True)


def smb_name(name: str) -> str:
    if (not SMB_NAME.fullmatch(name) or name in (".", "..")
            or len(name.encode("utf-16-le")) > 510):
        raise ValueError(f"invalid SMB filename {name!r}")
    return f'"{name}"'


class SmbError(RuntimeError):
    pass


class SmbClient:
    def __init__(self, blobs: Path):
        self.blobs = blobs

    def run(self, commands: list[str], directory: str = GALLERY, *, batch: bool = False) -> str:
        args = ["smbclient", SHARE, "-U", "guest%", "-m", "SMB3",
                "-d", "0", "-q", "-t", "30", "-D", directory]
        # -c splits even quoted semicolons. Send filename-bearing commands one per line instead.
        if not batch:
            args.extend(["-c", commands[0]])
        result = subprocess.run(
            args, cwd=self.blobs, input="\n".join(commands + ["quit", ""]) if batch else "",
            capture_output=True, text=True, encoding="utf-8", timeout=180,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
        location = "\\" + directory.replace("/", "\\") + "\\"
        output = result.stdout.replace(f"smb: {location}> ", "")
        if result.returncode or result.stderr.strip() or (batch and output.strip()):
            detail = "\n".join(part for part in (output.strip(), result.stderr.strip()) if part)
            raise SmbError(f"smbclient exited {result.returncode}\n{detail}")
        return output

    def listing(self, *, create: bool = False) -> dict[str, int]:
        try:
            return parse_listing(self.run(["ls"]))
        except SmbError as error:
            if not create or not re.search(
                r"(?im)^cd .+: NT_STATUS_OBJECT_(?:NAME|PATH)_NOT_FOUND\s*$", str(error)
            ):
                raise
        self.run(["mkdir frame-auto"], "Galleries", batch=True)
        return parse_listing(self.run(["ls"]))


def parse_listing(output: str) -> dict[str, int]:
    files = {}
    footer = False
    for line in output.splitlines():
        if LIST_FOOTER.fullmatch(line):
            footer = True
        elif line.strip():
            entry = LIST_ENTRY.fullmatch(line)
            if not entry:
                raise SmbError(f"unrecognized smbclient listing line: {line!r}")
            name, attributes, size = entry.groups()
            if "D" not in attributes:
                files[name] = int(size)
    if not footer:
        raise SmbError("incomplete smbclient directory listing")
    return files


def mirror_plan(ready: list[Render], wanted: set[str], remote: dict[str, int],
                mirrored: dict[str, str], *, allow_delete: bool) -> tuple[list[Render], list[str]]:
    upload = [entry for entry in ready if (remote.get(entry.output_name) != entry.jpeg_size
                                         or mirrored.get(entry.output_name) != entry.jpeg_sha256)]
    wanted_folded = {name.casefold() for name in wanted}
    delete = sorted(name for name in remote if name.lower().endswith(".jpg")
                    and name.casefold() not in wanted_folded) if allow_delete else []
    return upload, delete


def mirror(client: SmbClient, ready: list[Render], wanted: set[str], mirrored: dict[str, str],
           *, save, summary: Summary, allow_delete: bool):
    remote = client.listing(create=True)
    upload, delete = mirror_plan(ready, wanted, remote, mirrored, allow_delete=allow_delete)
    for start in range(0, len(upload), SMB_BATCH_SIZE):
        batch = upload[start:start + SMB_BATCH_SIZE]
        transfers = []
        for entry in batch:
            identity = f"{entry.output_name}\0{entry.jpeg_sha256}".encode("utf-8")
            temp = f".frame-auto-{hashlib.sha256(identity).hexdigest()}.tmp"
            transfers.append((entry, temp))
        puts = [f"put {smb_name(entry.blob_name)} {smb_name(temp)}" for entry, temp in transfers]
        renames = [f"rename {smb_name(temp)} {smb_name(entry.output_name)} -f" for entry, temp in transfers]
        for entry in batch:
            mirrored.pop(entry.output_name, None)
        save()  # A partially successful rename batch must be retried.
        client.run(puts, batch=True)
        staged = client.listing()
        if any(staged.get(temp) != entry.jpeg_size for entry, temp in transfers):
            raise SmbError("temporary uploads failed size verification")
        client.run(renames, batch=True)
        remote = client.listing()
        if any(remote.get(entry.output_name) != entry.jpeg_size or temp in remote for entry, temp in transfers):
            raise SmbError("renamed uploads failed verification")
        mirrored.update((entry.output_name, entry.jpeg_sha256) for entry in batch)
        summary.uploaded += len(batch)
        save()

    if allow_delete:
        # Restrict temp cleanup to the renderer's own staging names.
        stale_temps = sorted(name for name in remote if REMOTE_TEMP.fullmatch(name))
        obsolete = delete + stale_temps
        for start in range(0, len(obsolete), SMB_BATCH_SIZE):
            batch = obsolete[start:start + SMB_BATCH_SIZE]
            client.run([f"del {smb_name(name)}" for name in batch], batch=True)
            remote = client.listing()
            if any(name in remote for name in batch):
                raise SmbError("delete batch failed verification")
            summary.deleted += sum(name.lower().endswith(".jpg") for name in batch)
        for name in mirrored.keys() - remote.keys():
            del mirrored[name]
        save()


def report_failure(summary: Summary, message: str):
    summary.failed += 1
    print(message, file=sys.stderr, flush=True)


def run(input_path: Path, db_path: Path, source_root: Path, cache: Path,
        *, summary: Summary, now: datetime, dry_run: bool, limit: int | None):
    manifest = cache / "manifest.json"
    blobs = cache / "renders"
    with ExitStack() as resources:
        if not dry_run:
            cache.mkdir(parents=True, exist_ok=True)
            lock = resources.enter_context((cache / "run.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Frame Auto is already running.", flush=True)
                return

        with input_path.open(encoding="utf-8") as stream:
            listed = parse_tsv(stream)
        photos = within_window(listed, now)
        summary.listed, summary.in_window = len(listed), len(photos)
        names = output_names(photos)
        wanted = set(names.values())
        if not dry_run:
            blobs.mkdir(exist_ok=True)
        renders, mirrored = load_manifest(manifest)

        def save():
            save_manifest(manifest, renders, mirrored)

        ready, pending = [], []
        root = source_root.resolve()
        for photo in photos[:limit]:
            name = names[photo.relpath]
            entry = renders.get(photo.relpath)
            try:
                smb_name(name)
                path = root / photo.relpath
                if not path.resolve().is_relative_to(root):
                    raise ValueError("source escapes the Passport mount")
                source = source_input(path, photo)
                if needs_render(entry, source, blobs):
                    pending.append((photo, path, source, name))
                else:
                    entry = replace(entry, output_name=name)
                    renders[photo.relpath] = entry
                    ready.append(entry)
                    summary.unchanged += 1
            except (ValueError, OSError, RuntimeError) as error:
                report_failure(summary, f"{photo.relpath!r}: {error}")
                if entry:
                    wanted.add(entry.output_name)

        if dry_run:
            for photo, _, _, name in pending:
                print(f"Would render {photo.relpath!r} as {name!r}")
            print(f"Dry run: {len(pending)} would render. NAS operations skipped.")
            return

        db, matches = None, {}
        if pending and db_path.is_file():
            db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
            resources.callback(db.close)
            matches = indexed_paths(db, {(path.parent.name, path.name) for _, path, _, _ in pending})
        for photo, path, source, name in pending:
            try:
                faces = face_boxes(db, matches, path) if db else None
                entry, on_gpu = cache_render(path, photo, source, name, blobs, faces)
            except Exception as error:
                report_failure(summary, f"{photo.relpath!r}: {error}")
                if previous := renders.get(photo.relpath):
                    wanted.add(previous.output_name)
                continue
            renders[photo.relpath] = entry
            ready.append(entry)
            summary.rendered += 1
            summary.on_gpu += on_gpu
            save()

        if limit is None:
            for relpath in renders.keys() - names.keys():
                del renders[relpath]
        save()
        mirror(SmbClient(blobs), ready, wanted, mirrored, save=save, summary=summary,
               allow_delete=limit is None)
        if limit is None:
            keep = {entry.blob_name for entry in renders.values()}
            for blob in blobs.glob("*.jpg"):
                if DIGEST.fullmatch(blob.stem) and blob.name not in keep:
                    blob.unlink()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=INPUT, help="Frame Auto TSV (default: %(default)s)")
    parser.add_argument("--db", type=Path, default=Path("trial_out/trial.db"), help="read-only face data")
    parser.add_argument("--dry-run", action="store_true", help="check inputs and cache without rendering or using SMB")
    parser.add_argument("--limit", type=int, metavar="N", help="process at most N in-window rows and skip deletions")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    summary = Summary()
    try:
        run(args.input, args.db, SOURCE, CACHE, summary=summary, now=datetime.now(),
            dry_run=args.dry_run, limit=args.limit)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        report_failure(summary, str(error))
    summary.print()
    return int(summary.failed > 0)


if __name__ == "__main__":
    sys.exit(main())
