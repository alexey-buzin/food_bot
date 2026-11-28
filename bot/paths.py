"""Пути проекта.

Два разрешённых корня:
- ROOT — папка проекта: код, база, логи. Пути строятся через safe_path();
- папки архивов аккаунтов в ARCHIVE_ROOT (archive/<Имя Фамилия>, в git не попадает). Пути строятся
  через archive_path() и не могут выйти за папку своего аккаунта.
Итоговый путь проверяется после раскрытия '..' и символических ссылок.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_ROOT = ROOT / "archive"


class PathEscapeError(ValueError):
    """Попытка обратиться к пути за пределами разрешённого корня."""


class ArchiveNameError(ValueError):
    """Недопустимое имя папки архива."""


def safe_path(*parts: "str | Path") -> Path:
    path = ROOT.joinpath(*parts).resolve()
    if not path.is_relative_to(ROOT):
        raise PathEscapeError("путь выходит за пределы проекта")
    return path


# Имя папки архива — только имя и фамилия: буквы, пробел, дефис.
_ARCHIVE_NAME_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+(?:[ -][A-Za-zА-Яа-яЁё]+)*")


def validate_archive_name(name: str) -> str:
    if not isinstance(name, str) or len(name) > 60 or not _ARCHIVE_NAME_RE.fullmatch(name):
        raise ArchiveNameError("имя папки архива: только буквы, пробел и дефис, до 60 символов")
    return name


def archive_path(folder: str, *parts: "str | Path", base: "Path | None" = None) -> Path:
    """Путь внутри папки архива аккаунта. base — только для тестов."""
    base = (base or ARCHIVE_ROOT).resolve()
    validate_archive_name(folder)
    root = (base / folder).resolve()
    if not root.is_relative_to(base) or root == base:
        raise PathEscapeError("папка архива вне проекта")
    path = root.joinpath(*parts).resolve()
    if not path.is_relative_to(root):
        raise PathEscapeError("путь выходит за пределы папки архива")
    return path


ENV_FILE = safe_path(".env")
CONFIG_FILE = safe_path("config.ini")
MASS_FILE = safe_path("reference_mass.ini")
QUESTIONS_FILE = safe_path("reference_questions.ini")
REFERENCE_DIR = safe_path("reference")
DATA_DIR = safe_path("data")
LOGS_DIR = safe_path("logs")
RUNTIME_DIR = safe_path("runtime")
