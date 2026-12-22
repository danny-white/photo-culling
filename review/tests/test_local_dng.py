import tempfile
import unittest
from pathlib import Path

from review.local_dng import built_locally


class BuiltLocally(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "a-HDR.dng.tmp.dng"

    def test_finished_file_arrives_once_and_the_local_copy_goes(self):
        with built_locally(self.out) as local:
            self.assertNotEqual(local.parent, self.out.parent)
            local.write_bytes(b"dng")
            self.assertFalse(self.out.exists())
        self.assertEqual(self.out.read_bytes(), b"dng")
        self.assertFalse(local.parent.exists())

    def test_failure_sends_nothing(self):
        with self.assertRaisesRegex(RuntimeError, "exiftool"):
            with built_locally(self.out) as local:
                local.write_bytes(b"partial")
                raise RuntimeError("exiftool failed")
        self.assertFalse(self.out.exists())
        self.assertFalse(local.parent.exists())


if __name__ == "__main__":
    unittest.main()
