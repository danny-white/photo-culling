import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import photo_cull as pc


def test_caption_repair_export(tmp_path):
    database = tmp_path / "photos with captions.db"
    first, second = tmp_path / "first\tshoot", tmp_path / "second"
    photos = [
        (first / "same.ARW", "ok", "A café.\nBy the\tsea.\r"),
        (first / "missing.ARW", "ok", None),
        (first / "blank.ARW", "ok", " \t"),
        (first / "error.ARW", "error", "An old caption."),
        (second / "same.ARW", "ok", "A different shoot."),
    ]
    pending = tmp_path / "pending.tsv"
    with closing(pc.connect(database)) as conn:
        conn.executemany("INSERT INTO images(path, filename, status, caption) VALUES (?, ?, ?, ?)",
                         [(str(path), path.name, status, caption) for path, status, caption in photos])
        conn.commit()
        assert pc.write_plugin_data(conn, pending) == 4
    plugin_rows = [row.split("\t") for row in pending.read_text().splitlines()]
    expected = ["\t".join((folder, file, caption)) for folder, file, _, _, caption in plugin_rows if caption.strip()]
    assert expected == ["first shoot\tsame.ARW\tA café. By the sea. ", "second\tsame.ARW\tA different shoot."]
    original_db = database.read_bytes()

    outfile = tmp_path / "caption-repair.tsv"
    script = Path(pc.__file__).resolve()
    command = [sys.executable, str(script), "export", "--db", str(database), "--caption-repair", str(outfile)]
    subprocess.run(command, check=True, cwd=tmp_path)
    assert outfile.read_text().splitlines() == ["#caption-repair v1", *expected]
    subprocess.run([*command, "--folder", str(first)], check=True, cwd=tmp_path)
    assert outfile.read_text().splitlines() == ["#caption-repair v1", expected[0]]
    subprocess.run([*command, "--folder", str(tmp_path / "absent")], check=True, cwd=tmp_path)
    assert outfile.read_text() == "#caption-repair v1\n"
    assert database.read_bytes() == original_db
    assert not (tmp_path / "cull.csv").exists()
