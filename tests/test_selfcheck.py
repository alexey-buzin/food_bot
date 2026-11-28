import tempfile
import unittest
from pathlib import Path

import sys

from bot import paths
from bot.claude_runner import seatbelt_argv
from bot.selfcheck import linux_sandbox_problems as sandbox_problems, macos_sandbox_problems


class SelfcheckTest(unittest.TestCase):
    def test_detects_extra_home_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            project = home / "здоровье" / "бот"
            project.mkdir(parents=True)
            (home / ".local").mkdir()
            problems = [p for p in sandbox_problems(home, project) if "домашнем" in p]
            self.assertEqual(problems, [])
            (home / ".ssh").mkdir()
            problems = [p for p in sandbox_problems(home, project) if "домашнем" in p]
            self.assertEqual(len(problems), 1)

    def test_unix_socket_detected_outside_sandbox(self):
        # Тесты запускаются без песочницы, поэтому Unix-сокет доступен и должен быть замечен.
        self.assertTrue(any("Unix-сокет" in p for p in sandbox_problems(Path("/nonexistent"))))


@unittest.skipUnless(sys.platform == "darwin", "песочница macOS")
class MacSeatbeltTest(unittest.TestCase):
    """Профиль bot/macos_claude.sb по-настоящему: вместо Claude под ним запускается /bin/cat."""

    def run_cat(self, *args, binary="/bin/cat"):
        import subprocess
        argv = seatbelt_argv(Path(binary), Path("/dev/null"), Path("/dev/null")) + [binary, *args]
        return subprocess.run(argv, capture_output=True, text=True, timeout=30)

    def test_selfcheck_passes(self):
        self.assertEqual(macos_sandbox_problems(), [])

    def test_project_files_and_home_closed(self):
        with tempfile.NamedTemporaryFile(dir=paths.ROOT, suffix=".secret") as secret:
            secret.write(b"x")
            secret.flush()
            self.assertNotEqual(self.run_cat(secret.name).returncode, 0)
        self.assertNotEqual(self.run_cat(str(Path.home() / ".ssh" / "known_hosts")).returncode, 0)
        self.assertNotEqual(self.run_cat(str(paths.safe_path("bot", "app.py"))).returncode, 0)

    def test_system_files_readable(self):
        self.assertEqual(self.run_cat("/etc/hosts").returncode, 0)

    def test_other_programs_not_runnable(self):
        import subprocess
        argv = seatbelt_argv(Path("/bin/cat"), Path("/dev/null"), Path("/dev/null")) + ["/bin/ls", "/"]
        self.assertNotEqual(subprocess.run(argv, capture_output=True, timeout=30).returncode, 0)


if __name__ == "__main__":
    unittest.main()
