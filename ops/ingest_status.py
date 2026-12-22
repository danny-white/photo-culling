"""Write the watcher's status and keep it current while a step runs."""

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


UPDATE_EVERY = 10
PHOTO_STEPS = {"tagging", "embeddings", "picture embeddings", "faces", "places", "shot info", "previews", "scores"}
PHOTO_PROGRESS = re.compile(rb"^(?:\[(\d+)/(\d+)\] |(\d+)/(\d+)  )")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_status(path):
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
        return status if isinstance(status, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(path, status):
    status["updated_at"] = now()
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as file:
            tmp = Path(file.name)
            json.dump(status, file)
            file.write("\n")
        tmp.replace(path)
    except OSError as error:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        print(f"Could not write ingest status: {error}", file=sys.stderr)


def update_progress(log, status):
    if log is None:
        return
    while line := log.readline():
        if not line.endswith(b"\n"):
            log.seek(-len(line), os.SEEK_CUR)
            break
        if match := PHOTO_PROGRESS.match(line):
            done, total = (int(value) for value in match.groups() if value is not None)
            status.update(done=done, total=total)


def run_step(path, status, log_path, command):
    log = None
    if status["step"] in PHOTO_STEPS:
        try:
            log = open(log_path, "rb")
            log.seek(0, os.SEEK_END)
        except OSError:
            if log is not None:
                log.close()
            log = None
    watcher_pid = os.getppid()
    write_status(path, status)
    try:
        with subprocess.Popen(command, env={**os.environ, "PYTHONUNBUFFERED": "1"}) as child:
            while True:
                try:
                    rc = child.wait(timeout=UPDATE_EVERY)
                    return rc if rc >= 0 else 128 - rc
                except subprocess.TimeoutExpired:
                    if os.getppid() != watcher_pid:
                        return child.wait()
                    try:
                        update_progress(log, status)
                    except OSError:
                        log.close()
                        log = None
                    write_status(path, status)
    finally:
        if log is not None:
            log.close()


def main():
    target, state, folder, *args = sys.argv[1:]
    path = Path(target)
    previous = read_status(path)
    status = dict(state=state, folder=folder or None, step=None, step_number=None, step_total=None,
                  done=None, total=None, started_at=None, last=previous.get("last"))
    if state == "running":
        started, step, number, steps, log_path, *command = args
        status.update(started_at=started, step=step, step_number=int(number), step_total=int(steps))
        return run_step(path, status, log_path, command)
    if state == "finished":
        # Keep polling clients connected between folders in the same pass.
        status.update(state="idle", folder=None)
        if previous.get("state") == "running":
            status.update(previous)
        status["last"] = dict(folder=folder, finished_at=now(), photo_count=int(args[0]))
    write_status(path, status)
    return 0


if __name__ == "__main__":
    sys.exit(main())
