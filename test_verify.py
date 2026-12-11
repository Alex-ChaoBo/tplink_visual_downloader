import shutil
import tempfile
import unittest
from pathlib import Path

from verify import inspect_video


class VerifyTests(unittest.TestCase):
    def test_empty_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "empty.mp4"
            path.touch()
            self.assertFalse(inspect_video(path)["valid"])

    @unittest.skipUnless(shutil.which("ffprobe"), "requires ffprobe")
    def test_non_video_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.mp4"
            path.write_bytes(b"not a video")
            self.assertFalse(inspect_video(path)["valid"])
