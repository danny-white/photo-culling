"""Build a DNG on local disk, then send the finished file to its destination once."""
from __future__ import annotations

import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def built_locally(out_path):
    """Yield a local path to write to. If the block succeeds, copy the result to out_path.

    exiftool rewrites the whole file to add its tags. Merges are staged on the NAS, so writing there
    directly sent each DNG over the network, read it back and sent it again."""
    with tempfile.TemporaryDirectory(prefix="dng-") as tmp:
        local = Path(tmp) / Path(out_path).name
        yield local
        shutil.copyfile(local, out_path)
