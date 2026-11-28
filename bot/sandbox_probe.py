"""Проба песочницы без настроек и токенов: python -m bot.sandbox_probe (запускает deploy/check_sandbox.sh).

linux — запускать внутри песочницы systemd (как служба): проверяет её ограничения (bot/selfcheck.py)
и запускает bwrap с теми же аргументами, что и для Claude, только вместо Claude — /usr/bin/true.
Так проверяется и вложенный user namespace (bwrap внутри PrivateUsers), который на Ubuntu 23.10+
может запретить AppArmor.
mac — профиль sandbox-exec загружается и закрывает файлы бота (bot/selfcheck.py).
Код выхода 0 — всё в порядке; иначе причины печатаются по строке.
"""
import subprocess
import sys
from pathlib import Path

from bot import paths
from bot.selfcheck import linux_sandbox_problems, macos_sandbox_problems


def bwrap_problem() -> "str | None":
    from bot.claude_runner import bwrap_argv
    for d in ("claude_home", "claude_cwd"):
        paths.safe_path("runtime", d).mkdir(mode=0o700, parents=True, exist_ok=True)
    true = Path("/usr/bin/true")
    argv = bwrap_argv(true, Path("/dev/null"), Path("/dev/null")) + ["/opt/claude/claude"]
    try:
        res = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return "bwrap не найден"
    except subprocess.TimeoutExpired:
        return "bwrap не завершился за 30 с"
    if res.returncode != 0:
        return f"bwrap не запустился (код {res.returncode}): {res.stderr.strip()[:300]}"
    return None


def main() -> int:
    if sys.platform == "darwin":
        problems = macos_sandbox_problems()
    else:
        problems = linux_sandbox_problems()
        p = bwrap_problem()
        if p:
            problems.append(p)
    for p in problems:
        print(p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
