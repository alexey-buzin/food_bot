"""Самопроверка при старте: без рабочей песочницы бот не запускается.

linux — бот сам работает внутри песочницы systemd (см. deploy/sandbox.properties):
- нельзя создать Unix-сокет (RestrictAddressFamilies) — значит, нет доступа к X11 и D-Bus;
- в домашнем каталоге видна только ветка с проектом и .local (ProtectHome=tmpfs + BindPaths).

mac — вложенные песочницы macOS не поддерживает, поэтому в песочнице только Claude
(bot/macos_claude.sb). Проверяем, что профиль загружается и действительно закрывает файлы бота:
под ним /bin/cat (подставлен вместо бинарника Claude) не читает .env, а свою папку claude_home читает.
"""
import os
import socket
import subprocess
import sys
from pathlib import Path

from bot import paths


def sandbox_problems(home: "Path | None" = None, project: Path = paths.ROOT) -> list:
    if sys.platform == "darwin":
        return macos_sandbox_problems()
    return linux_sandbox_problems(home, project)


def linux_sandbox_problems(home: "Path | None" = None, project: Path = paths.ROOT) -> list:
    home = home or Path.home()
    problems = []
    try:
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).close()
        problems.append("можно создать Unix-сокет (нет RestrictAddressFamilies)")
    except OSError:
        pass

    allowed = {".local"}
    if project.is_relative_to(home):
        allowed.add(project.relative_to(home).parts[0])
    try:
        extra = [p for p in home.iterdir() if p.name not in allowed]
    except OSError:
        extra = []
    if extra:
        problems.append(f"в домашнем каталоге видны посторонние объекты ({len(extra)} шт.)")
    return problems


def _cat_in_seatbelt(target: Path) -> int:
    from bot.claude_runner import seatbelt_argv
    argv = seatbelt_argv(Path("/bin/cat"), Path("/dev/null"), Path("/dev/null")) + ["/bin/cat", str(target)]
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=30).returncode
    except (OSError, subprocess.TimeoutExpired):
        return -1


def macos_sandbox_problems() -> list:
    from bot.claude_runner import SANDBOX_EXEC, SEATBELT_PROFILE, seatbelt_dirs
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return [f"нет {SANDBOX_EXEC}"]
    if not SEATBELT_PROFILE.is_file():
        return ["нет профиля песочницы bot/macos_claude.sb"]
    problems = []
    probe = seatbelt_dirs()["HOME_DIR"] / ".sandbox-probe"
    probe.write_text("ok\n")
    try:
        if _cat_in_seatbelt(probe) != 0:
            problems.append("песочница Claude не запускается или не даёт читать свою папку")
    finally:
        probe.unlink(missing_ok=True)
    if paths.ENV_FILE.exists() and _cat_in_seatbelt(paths.ENV_FILE) == 0:
        problems.append("песочница Claude не закрывает .env")
    return problems
