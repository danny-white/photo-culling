"""Check finished-import records on the host and hand them to the ingest watcher."""

import argparse
import fcntl
import json
import os
import re
import sqlite3
import stat
import subprocess
import threading
import time
from concurrent.futures import Future
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


VERSION = 1
OUTCOMES = ("copied", "already_present", "renamed_conflict")
UNIT = "photo-cull-ingest.service"
STATE = "import-signal-state.json"
REQUEST = "import-signal-request.json"
LOCK = "ingest.lock"
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
SHOOT = re.compile(r"([0-9]{4})/\1-[0-9]{2}-[0-9]{2}[^/]*")
RSYNC_TEMP = re.compile(r"\..+\.[a-zA-Z0-9]{6}")
COVERAGE_SECONDS = 24 * 3600


def path_parts(value):
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\\\ud800-\udfff]", value):
        return []
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return []
    return parts


def split_destination(value):
    parts = path_parts(value)
    if len(parts) >= 3:
        folder = "/".join(parts[:2])
        if SHOOT.fullmatch(folder):
            return folder, "/".join(parts[2:])
    return None


def valid_size(size):
    return type(size) is int and size >= 0


def manifest_files(record, import_id):
    if (not isinstance(record, dict) or type(record.get("version")) is not int
            or record["version"] != VERSION or record.get("import_id") != import_id
            or record.get("state") != "complete" or not isinstance(record.get("files"), list)):
        return {}
    files = {}
    for entry in record["files"]:
        if not isinstance(entry, dict):
            return {}
        rel = entry.get("dest_rel")
        if not split_destination(rel):
            continue
        size = entry.get("size")
        if (entry.get("state") != "done" or entry.get("outcome") not in OUTCOMES
                or not valid_size(size) or (rel in files and files[rel] != size)):
            return {}
        files[rel] = size
    return files


def read_json(path):
    try:
        with path.open(encoding="utf-8") as file:
            return json.load(file)
    except (FileNotFoundError, ValueError, RecursionError):
        return None


@contextmanager
def open_dir(path, *, dir_fd=None):
    fd = os.open(path, DIR_FLAGS, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def write_json(path, data):
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix="." + path.name + ".", delete=False) as file:
            tmp = Path(file.name)
            json.dump(data, file, separators=(",", ":"))
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        tmp.replace(path)
        # The request must survive a reboot before the state records its dispatch.
        with open_dir(path.parent.resolve()) as fd:
            os.fsync(fd)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def load_state(path):
    data = read_json(path)
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return None
    records = data.get("records")
    if not isinstance(records, dict):
        return None
    for record in records.values():
        if not isinstance(record, dict):
            return None
        stamp = record.get("stamp")
        if (not isinstance(stamp, list) or len(stamp) != 4
                or not all(type(v) is int for v in stamp)):
            return None
        if "dispatched" in record and type(record["dispatched"]) is not int:
            return None
        if "files" in record:
            files = record["files"]
            when = "dispatched" if "dispatched" in record else "since"
            if (not isinstance(files, dict) or not files
                    or type(record.get(when)) is not int
                    or not all(split_destination(rel) and valid_size(size)
                               for rel, size in files.items())):
                return None
    return records


def request_folders(path):
    data = read_json(path)
    folders = {}
    if isinstance(data, dict) and data.get("version") == VERSION and isinstance(data.get("files"), dict):
        for rel, size in data["files"].items():
            parts = split_destination(rel)
            if not parts or not valid_size(size):
                return {}
            folder, name = parts
            folders.setdefault(folder, {})[name] = size
    return folders


def stamp(st):
    return [st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def without_files(record, current):
    result = {"stamp": current}
    if "dispatched" in record:
        result["dispatched"] = record["dispatched"]
    return result


def folder_files(root, folder):
    """List each directory once. Open relative to directory fds to stay inside Pictures."""
    files = {}

    def walk(fd, prefix=""):
        before = stamp(os.fstat(fd))
        with os.scandir(fd) as entries:
            for entry in entries:
                name = prefix + entry.name
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    with open_dir(entry.name, dir_fd=fd) as subdir:
                        if not walk(subdir, name + "/"):
                            return False
                else:
                    files[name] = st
        return before == stamp(os.fstat(fd))

    year, shoot = folder.split("/")
    with open_dir(root) as root_fd:
        # A missing shoot can be a partial copy. A missing Pictures root is an outage.
        try:
            with open_dir(year, dir_fd=root_fd) as year_fd:
                with open_dir(shoot, dir_fd=year_fd) as shoot_fd:
                    if walk(shoot_fd):
                        return files
        except (FileNotFoundError, NotADirectoryError):
            pass
    return None


def matches(st, size):
    return st is not None and stat.S_ISREG(st.st_mode) and st.st_size == size


def verify(files, listing):
    for rel, size in files.items():
        folder, name = split_destination(rel)
        if not matches(listing(folder).get(name), size):
            return False
    return True


def allow_early(root, folder, expected, db, extensions, window, now):
    disk = folder_files(root, folder)
    if disk is None or not all(matches(disk.get(name), size) for name, size in expected.items()):
        return False
    unknown = {}
    for name, st in disk.items():
        if name in expected:
            continue
        base = name.rsplit("/", 1)[-1]
        if (not stat.S_ISREG(st.st_mode) or now - max(st.st_mtime, st.st_ctime) < window
                or RSYNC_TEMP.fullmatch(base)):
            return False
        if not base.startswith(".") and Path(base).suffix.lower() in extensions:
            unknown[name] = (st.st_mtime, st.st_size)
    if not unknown:
        return True
    prefix = str(root / folder) + "/"
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for path, mtime, size in conn.execute(
                "SELECT path, mtime, size FROM images WHERE path >= ? AND path < ?",
                (prefix, prefix[:-1] + "0")):
            name = path[len(prefix):]
            if unknown.get(name) == (mtime, size):
                del unknown[name]
    return not unknown


def scan(args, previous):
    """Read the share without changing the local checkpoint."""
    if args.check_mount and not args.mount.is_mount():
        raise OSError("Passport is unmounted")
    with os.scandir(args.library):
        pass
    names = {}
    try:
        entries = os.scandir(args.manifests)
    except FileNotFoundError:
        # An accessible Pictures mount can predate the first import.
        if previous:
            raise
    else:
        with entries:
            for entry in entries:
                if entry.name.startswith(".") or not entry.name.endswith(".json"):
                    continue
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(st.st_mode):
                    names[entry.name] = stamp(st)

    now = int(time.time())
    records, ready = {}, {}
    listings = {}

    def listing(folder):
        if folder not in listings:
            listings[folder] = folder_files(args.library, folder) or {}
        return listings[folder]

    # Keep fingerprints when files vanish so a remount or a restored directory can't
    # replay the same imports. Only a record still present can provide file coverage.
    for name, prior in (previous or {}).items():
        if name not in names:
            records[name] = without_files(prior, prior["stamp"])

    for name, current in names.items():
        prior = previous.get(name, {}) if previous is not None else {}
        record = {"stamp": current}
        if prior.get("stamp") == current:
            record = prior
        elif "dispatched" in prior:
            record = without_files(prior, current)
        elif previous is not None:
            try:
                fd = os.open(args.manifests / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                if prior:
                    records[name] = prior
                continue
            with os.fdopen(fd, encoding="utf-8") as file:
                if stamp(os.fstat(fd)) != current:
                    # An atomic replacement raced this listing. Look at it on the next poll.
                    if prior:
                        records[name] = prior
                    continue
                try:
                    files = manifest_files(json.load(file), name[:-5])
                except (ValueError, RecursionError):
                    files = {}
            if files:
                record = dict(record, files=files, since=prior.get("since", now))

        if "dispatched" in record:
            if now - record["dispatched"] >= COVERAGE_SECONDS:
                record = without_files(record, current)
        elif "files" in record:
            if verify(record["files"], listing):
                ready[name] = record["files"]
            elif now - record["since"] >= args.verify_for:
                record = {"stamp": current}
        records[name] = record

    # The next import can finish while ingest is handling the previous one. Let its
    # request cover both sets of files in the shared shoot, even across a restart.
    targets = {split_destination(rel)[0] for files in ready.values() for rel in files}
    coverage = {}
    for record in records.values():
        if targets and "dispatched" in record and "files" in record:
            for rel, size in record["files"].items():
                folder, file = split_destination(rel)
                if folder in targets and matches(listing(folder).get(file), size):
                    coverage[rel] = size
    if args.check_mount and not args.mount.is_mount():
        raise OSError("Passport is unmounted")
    return records, ready, coverage


class Watcher:
    def __init__(self, args):
        self.args = args
        self.state_path = args.trial_out / STATE
        self.records = load_state(self.state_path)
        self.probe = None
        self.outage = False

    def checkpoint(self, records):
        if records != self.records:
            write_json(self.state_path, {"version": VERSION, "records": records})
            self.records = records

    def scan_share(self):
        if self.probe is not None and not self.probe.done():
            raise TimeoutError("waiting for the previous NAS read")
        probe = self.probe = Future()
        previous = self.records

        def read_share():
            try:
                probe.set_result(scan(self.args, previous))
            except Exception as error:
                probe.set_exception(error)

        # A stale CIFS read can stick in the kernel. Keep at most one read outstanding.
        threading.Thread(target=read_share, daemon=True).start()
        return probe.result(self.args.probe_timeout)

    def systemctl(self, *args):
        try:
            return subprocess.run([self.args.systemctl, "--user", *args], capture_output=True,
                                  text=True, timeout=4, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def dispatch(self, records, ready, coverage):
        with (self.args.trial_out / LOCK).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            status = self.systemctl("show", "--property=ActiveState", "--value", UNIT)
            if status is not None and status.returncode == 0:
                if status.stdout.strip() not in {"inactive", "failed"}:
                    return

            request = self.args.trial_out / REQUEST
            queued = {f"{folder}/{name}": size for folder, files in request_folders(request).items()
                      for name, size in files.items()}
            queued.update(coverage)
            for files in ready.values():
                queued.update(files)
            write_json(request, {"version": VERSION, "files": queued})
            # Once the attempt is recorded, the timer can use the durable request even
            # if the host dies before systemd accepts the start or the container never starts.
            now = int(time.time())
            self.checkpoint({name: dict(stamp=record["stamp"], files=ready[name], dispatched=now)
                             if name in ready else record
                             for name, record in records.items()})
            start = self.systemctl("start", "--no-block", UNIT)
            if start is None or start.returncode:
                print("Could not start ingest; leaving the request for the timer.", flush=True)

    def poll(self):
        try:
            records, ready, coverage = self.scan_share()
        except OSError as error:
            if not self.outage:
                print(f"Import signal waiting for Passport: {str(error) or 'NAS read timed out'}", flush=True)
            self.outage = True
            return False
        if self.outage:
            print("Import signal can read Passport again.", flush=True)
            self.outage = False
        self.checkpoint(records)
        if ready:
            self.dispatch(records, ready, coverage)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    watch = commands.add_parser("watch")
    watch.add_argument("--trial-out", type=Path, default=Path("/home/danny/photo-culling/trial_out"))
    watch.add_argument("--mount", type=Path, default=Path("/mnt/passport"))
    watch.add_argument("--library", type=Path)
    watch.add_argument("--manifests", type=Path)
    watch.add_argument("--no-check-mount", dest="check_mount", action="store_false")
    watch.add_argument("--systemctl", default="systemctl")
    watch.add_argument("--interval", type=float, default=30)
    # Long enough to check a card of several thousand files over a busy share.
    watch.add_argument("--probe-timeout", type=float, default=60)
    watch.add_argument("--verify-for", type=int, default=600)
    watch.add_argument("--once", action="store_true")
    folders = commands.add_parser("folders")
    folders.add_argument("request", type=Path)
    check = commands.add_parser("check")
    check.add_argument("request", type=Path)
    check.add_argument("library", type=Path)
    check.add_argument("folder")
    check.add_argument("db", type=Path)
    check.add_argument("extensions")
    check.add_argument("window", type=int)
    args = parser.parse_args()
    if args.command == "folders":
        for folder in request_folders(args.request):
            print(folder)
        return 0
    if args.command == "check":
        expected = request_folders(args.request).get(args.folder)
        try:
            return 0 if expected and allow_early(
                args.library, args.folder, expected, args.db, set(args.extensions.split()),
                args.window, time.time()) else 1
        except (OSError, sqlite3.Error):
            return 1

    args.library = args.library or args.mount / "Pictures"
    args.manifests = args.manifests or args.mount / "ImportManifests"
    args.trial_out.mkdir(parents=True, exist_ok=True)
    watcher = Watcher(args)
    delay = args.interval
    while True:
        started = time.monotonic()
        healthy = watcher.poll()
        if args.once:
            return 0
        delay = args.interval if healthy else min(delay * 2, args.interval * 4)
        time.sleep(max(0, delay - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
