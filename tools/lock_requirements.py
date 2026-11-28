"""Пересобирает хеши в requirements.txt по PyPI.

    python3 tools/lock_requirements.py            — переписать requirements.txt
    python3 tools/lock_requirements.py --check    — только проверить, что файл актуален

Версии (и маркеры python_version) задаются вручную в строках `пакет==версия ; маркер` файла
requirements.txt; утилита подставляет к каждой sha256 всех колёс этой версии для поддерживаемых
платформ и версий Python (SUPPORTED_PY, PLATFORMS). Исходники (sdist) не берутся: установка
только из готовых колёс, без компиляции. Релизы моложе MIN_AGE_DAYS дней отвергаются.
"""
import json
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQ = ROOT / "requirements.txt"
SUPPORTED_PY = ("310", "311", "312", "313", "314")
PLATFORMS = re.compile(r"(manylinux|musllinux)\w*_(x86_64|aarch64)$|macosx_\d+_\d+_(x86_64|arm64|universal2)$|^any$")
MIN_AGE_DAYS = 14

HEADER = f"""\
# Зависимости с фиксированными версиями и хешами (sha256), сверены с PyPI.
# Правило: только релизы старше {MIN_AGE_DAYS} дней (защита от заражённых свежих версий).
# Установка: .venv/bin/pip install --only-binary=:all: --require-hashes -r requirements.txt
# Python 3.10–3.14 (CPython), Linux x86_64/aarch64 и macOS Intel/Apple Silicon — только готовые колёса.
# Python 3.15 пока нельзя: aiogram 3.31 объявляет поддержку до 3.14.
# numpy, scipy, pandas (+ python-dateutil, pytz, six, tzdata) — оценка расхода энергии для целей (bot/energy);
# numpy и scipy для Python 3.10 — последние версии с его поддержкой.
# Версии меняются вручную в строках «пакет==версия», хеши — командой: python3 tools/lock_requirements.py
"""

REQ_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)\s*(?:;\s*([^\\]+?))?\s*\\?$")


def wheel_ok(filename: str) -> bool:
    """Колесо для поддерживаемого Python и платформы (free-threaded сборки «t» не нужны)."""
    m = re.fullmatch(r".+-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+)\.whl", filename)
    if not m:
        return False
    py, abi, plats = m.group("py"), m.group("abi"), m.group("plat").split(".")
    if not any(PLATFORMS.search(p) for p in plats):
        return False
    if abi == "none":
        return any(t in ("py3", "py2") or t.startswith("py3") for t in py.split("."))
    if abi == "abi3":
        return py.startswith("cp3") and int(py[3:]) <= int(SUPPORTED_PY[-1])
    return abi in {f"cp{v}" for v in SUPPORTED_PY}


def hashes(name: str, version: str) -> list:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as resp:
        files = json.load(resp)["urls"]
    cut = datetime.now(timezone.utc) - timedelta(days=MIN_AGE_DAYS)
    out = []
    for f in files:
        if f["packagetype"] != "bdist_wheel" or not wheel_ok(f["filename"]) or f.get("yanked"):
            continue
        uploaded = datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00"))
        if uploaded > cut:
            raise SystemExit(f"{name}=={version}: колесо {f['filename']} моложе {MIN_AGE_DAYS} дней")
        out.append(f["digests"]["sha256"])
    if not out:
        raise SystemExit(f"{name}=={version}: нет подходящих колёс")
    return sorted(set(out))


def requirements(text: str) -> list:
    reqs = []
    for line in text.splitlines():
        m = REQ_RE.match(line.strip())
        if m:
            reqs.append(m.groups())
    return reqs


def render(reqs: list) -> str:
    parts = [HEADER]
    for name, version, marker in reqs:
        head = f"{name}=={version}" + (f" ; {marker.strip()}" if marker else "")
        lines = [head] + [f"    --hash=sha256:{h}" for h in hashes(name, version)]
        parts.append(" \\\n".join(lines) + "\n")
    return "\n".join(parts)


def main() -> int:
    text = REQ.read_text(encoding="utf-8")
    new = render(requirements(text))
    if "--check" in sys.argv[1:]:
        if new != text:
            print("requirements.txt не совпадает с PyPI — запустите tools/lock_requirements.py")
            return 1
        print("requirements.txt актуален")
        return 0
    REQ.write_text(new, encoding="utf-8")
    print(f"записано: {len(requirements(new))} пакетов, {new.count('--hash=')} хешей")
    return 0


if __name__ == "__main__":
    sys.exit(main())
