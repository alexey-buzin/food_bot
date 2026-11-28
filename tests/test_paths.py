import os
import tempfile
import unittest
from pathlib import Path

from bot import paths
from bot.paths import PathEscapeError, safe_path


class SafePathTest(unittest.TestCase):
    def test_inside_project(self):
        self.assertEqual(safe_path("data", "photos"), paths.ROOT / "data" / "photos")

    def test_dotdot_escape(self):
        with self.assertRaises(PathEscapeError):
            safe_path("data", "..", "..", "etc")

    def test_absolute_part_escape(self):
        with self.assertRaises(PathEscapeError):
            safe_path("/etc/passwd")

    def test_symlink_escape(self):
        with tempfile.TemporaryDirectory(dir=paths.ROOT) as tmp:
            link = Path(tmp) / "link"
            os.symlink("/etc", link)
            with self.assertRaises(PathEscapeError):
                safe_path(Path(tmp).name, "link", "passwd")

    def test_root_itself_allowed(self):
        self.assertEqual(safe_path(), paths.ROOT)


if __name__ == "__main__":
    unittest.main()
