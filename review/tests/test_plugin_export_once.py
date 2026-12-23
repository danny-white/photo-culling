"""The ingest watcher's export queues a photo for Lightroom once, until its caption or keywords change."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import photo_cull as pc  # noqa: E402


class PluginExportOnce(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.shoot, self.other = self.dir / "2024-09-28", self.dir / "2025-10-07"
        self.out = self.dir / "pending.tsv"
        self.conn = pc.connect(self.dir / "t.db")
        self.addCleanup(self.conn.close)

    def add(self, folder, name, caption="A lake.", keywords='["lake"]'):
        self.conn.execute("INSERT OR REPLACE INTO images(path, filename, status, caption, tags) "
                          "VALUES (?, ?, 'ok', ?, ?)", (str(folder / name), name, caption, keywords))
        self.conn.commit()

    def export(self, *folders, **kw):
        return pc.write_plugin_data(self.conn, self.out, list(folders) or None, append=True, **kw)

    def queued(self):
        if not self.out.exists():
            return []
        return [line.split("\t")[1] for line in self.out.read_text(encoding="utf-8").split("\n") if line]

    def test_a_merge_landing_in_an_old_shoot_queues_only_itself(self):
        self.add(self.shoot, "1.ARW")
        self.add(self.shoot, "2.ARW")
        self.assertEqual(self.export(self.shoot), 2)
        self.out.unlink()                                  # the plug-in moved it to applied/
        self.add(self.shoot, "1-Pano.dng")
        self.assertEqual(self.export(self.shoot), 1)
        self.assertEqual(self.queued(), ["1-Pano.dng"])

    def test_a_changed_caption_or_keyword_is_queued_again(self):
        for name in ("1.ARW", "2.ARW", "3.ARW"):
            self.add(self.shoot, name)
        self.export(self.shoot)
        self.out.unlink()
        self.add(self.shoot, "1.ARW", caption="A mountain lake.")
        self.add(self.shoot, "3.ARW", keywords='["lake", "snow"]')
        self.export(self.shoot)
        self.assertEqual(sorted(self.queued()), ["1.ARW", "3.ARW"])

    def test_nothing_new_leaves_the_queue_alone(self):
        self.add(self.shoot, "1.ARW")
        self.export(self.shoot)
        stamp = self.out.stat().st_mtime_ns
        self.assertEqual(self.export(self.shoot), 1)       # still waiting, and still there
        self.assertEqual(self.out.stat().st_mtime_ns, stamp)
        self.out.unlink()
        self.assertEqual(self.export(self.shoot), 0)
        self.assertFalse(self.out.exists())

    def test_waiting_rows_stay_and_are_refreshed(self):
        self.add(self.other, "9.ARW")
        self.export(self.other)
        self.add(self.shoot, "1.ARW")
        self.export(self.shoot)
        self.add(self.other, "9.ARW", caption="A sign.")
        self.export(self.other)
        self.assertEqual(self.queued(), ["9.ARW", "1.ARW"])
        self.assertIn("A sign.", self.out.read_text(encoding="utf-8"))

    def test_resend_queues_everything_in_the_folder(self):
        self.add(self.shoot, "1.ARW")
        self.export(self.shoot)
        self.out.unlink()
        self.assertEqual(self.export(self.shoot, resend=True), 1)

    def test_a_failed_write_is_queued_next_time(self):
        self.add(self.shoot, "1.ARW")
        real, self.out = self.out, self.dir / "absent" / "pending.tsv"
        with self.assertRaises(OSError):
            self.export(self.shoot)
        self.out = real
        self.assertEqual(self.export(self.shoot), 1)

    def test_the_queue_is_replaced_not_overwritten(self):
        self.add(self.shoot, "1.ARW", caption="A long sentence about a lake.")
        self.export(self.shoot)
        reader = self.out.open(encoding="utf-8")           # a sync that is part-way through the file
        self.addCleanup(reader.close)
        self.add(self.shoot, "1.ARW", caption="A lake.")
        self.export(self.shoot)
        self.assertIn("A long sentence about a lake.", reader.read())
        self.assertTrue(self.out.read_text(encoding="utf-8").endswith("\tA lake.\n"))
        self.assertEqual([p.name for p in self.dir.glob("pending*")], ["pending.tsv"])

    def test_line_breaks_in_keywords_cannot_break_a_row(self):
        self.add(self.shoot, "1.ARW", keywords='["島田\\n島長商店", "a\\tb", "x|y"]')
        self.out.write_text("島長商店\tA sign.\n" + "2020-01-01\told.ARW\t\tk\tc\n", encoding="utf-8")
        self.export(self.shoot)
        lines = self.out.read_text(encoding="utf-8").rstrip("\n").split("\n")
        self.assertEqual([len(line.split("\t")) for line in lines], [5, 5])
        self.assertIn("島田 島長商店|a b|x/y", lines[1])


if __name__ == "__main__":
    unittest.main()
