#!/usr/bin/env bash
# Установщик: проверяет систему, создаёт окружение Python с зависимостями, ставит Claude CLI,
# запускает мастер настройки (./configure.sh) и по желанию устанавливает службу с автозапуском.
# Повторный запуск безопасен: готовые шаги пропускаются.
#   ./install.sh               — всё по порядку
#   ./install.sh --no-service  — без установки службы
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
WITH_SERVICE=1
[[ "${1:-}" == "--no-service" ]] && WITH_SERVICE=0

step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
ok()   { printf '  ✓ %s\n' "$*"; }
die()  { printf '  ✗ %s\n' "$*" >&2; exit 1; }
ask_yes() {  # ask_yes "вопрос" [д|н] — по умолчанию «да»
    local def="${2:-д}" hint ans
    [[ "$def" == "д" ]] && hint="Д/н" || hint="д/Н"
    read -r -p "  $1 ($hint): " ans || ans=""
    ans="${ans:-$def}"
    [[ "$ans" =~ ^(д|да|y|yes|Д|Y)$ ]]
}

case "$(uname -s)" in
    Linux)  OS=linux ;;
    Darwin) OS=mac ;;
    *)      die "поддерживаются только Linux и macOS" ;;
esac

step "Система ($OS)"
if [[ "$OS" == linux ]]; then
    command -v systemd-run >/dev/null && [[ -d /run/systemd/system ]] \
        || die "нужен systemd: бот работает в его песочнице"
    ok "systemd"
    command -v sudo >/dev/null || die "нужен sudo: песочница и служба бота — системные юниты systemd"
    if ! command -v bwrap >/dev/null; then
        echo "  Нет bubblewrap — в нём запускается Claude."
        if command -v apt-get >/dev/null && ask_yes "Установить: sudo apt-get install bubblewrap?"; then
            sudo apt-get install -y bubblewrap
        else
            die "установите bubblewrap (пакет bubblewrap) и запустите ./install.sh снова"
        fi
    fi
    ok "bubblewrap"
else
    [[ -x /usr/bin/sandbox-exec ]] || die "нет /usr/bin/sandbox-exec"
    ok "sandbox-exec"
fi

step "Python 3.10–3.14"
# В requirements.txt — хеши колёс для CPython 3.10–3.14 (3.15 пока не поддерживает aiogram).
py_ok() {  # подходит ли интерпретатор: CPython 3.10–3.14
    "$1" -c 'import sys, platform; sys.exit(not ((3, 10) <= sys.version_info[:2] <= (3, 14)
             and platform.python_implementation() == "CPython"))' 2>/dev/null || return 1
    [[ "$OS" == mac ]] || py_visible "$1"
}
py_visible() {  # linux: песочница systemd скрывает домашний каталог (кроме проекта) — Python должен быть вне его
    "$1" -c 'import os, sys
home, root = os.path.realpath(os.path.expanduser("~")), os.path.realpath(sys.argv[1])
base = os.path.realpath(sys.base_prefix)
inside = lambda p, d: p == d or p.startswith(d + os.sep)
sys.exit(inside(base, home) and not inside(base, root))' "$ROOT" 2>/dev/null
}
PY="" HIDDEN="" SEEN=" "
for cand in "${PYTHON:-}" python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    [[ -n "$cand" ]] && command -v "$cand" >/dev/null || continue
    cand="$(command -v "$cand")"
    [[ "$SEEN" == *" $cand "* ]] && continue
    SEEN+="$cand "
    if py_ok "$cand"; then PY="$cand"; break; fi
    if [[ "$OS" == linux ]] && ! py_visible "$cand"; then
        HIDDEN="$cand"
        echo "  пропущен $HIDDEN: установлен в домашнем каталоге (pyenv, conda, uv…), в песочнице бота его не видно"
    fi
done
if [[ -z "$PY" ]]; then
    echo "  Не найден Python 3.10–3.14 вне домашнего каталога."
    if [[ "$OS" == linux ]]; then
        echo "  Ubuntu/Debian: sudo apt install python3 python3-venv (или python3.12 python3.12-venv)"
    else
        echo "  macOS: brew install python@3.13"
    fi
    die "или укажите путь: PYTHON=/путь/к/python3.x ./install.sh"
fi
ok "$PY ($("$PY" -c 'import platform; print(platform.python_version())'))"

step "Окружение и зависимости"
if [[ -x .venv/bin/python ]] && ! py_ok .venv/bin/python; then
    echo "  .venv на неподходящем Python (версия или расположение) — пересоздаю."
    rm -rf .venv
fi
if [[ ! -x .venv/bin/python ]]; then
    "$PY" -m venv .venv || die "не удалось создать .venv (Ubuntu: sudo apt install python3-venv)"
fi
.venv/bin/python -m pip install --quiet --disable-pip-version-check --only-binary=:all: --require-hashes \
    -r requirements.txt \
    || die "не удалось установить зависимости (см. вывод pip выше)"
ok ".venv, зависимости по хешам из requirements.txt"

step "Claude CLI"
if [[ ! -x "$HOME/.local/bin/claude" || ! -d "$HOME/.local/share/claude/versions" ]]; then
    echo "  Бот вызывает Claude через официальный CLI в ~/.local/bin/claude."
    if ask_yes "Установить официальным установщиком (curl -fsSL https://claude.ai/install.sh | bash)?"; then
        curl -fsSL https://claude.ai/install.sh | bash
    else
        die "установите Claude Code CLI (https://docs.claude.com/en/docs/claude-code) и запустите ./install.sh снова"
    fi
    [[ -x "$HOME/.local/bin/claude" && -d "$HOME/.local/share/claude/versions" ]] \
        || die "Claude CLI не оказался в ~/.local/bin/claude (нужна нативная установка, не npm)"
fi
ok "$("$HOME/.local/bin/claude" --version 2>/dev/null | head -1)"

step "Песочница"
./deploy/check_sandbox.sh || die "без рабочей песочницы бот не запускается (см. выше); после исправления — ./install.sh"

step "Настройка"
./configure.sh || die "настройка не завершена; продолжить: ./configure.sh, затем ./install.sh"

[[ "$WITH_SERVICE" == 1 ]] || { echo; echo "Готово. Запуск вручную: ./run_dev.sh (Linux) или .venv/bin/python -m bot (macOS)."; exit 0; }

step "Служба с автозапуском"
if ask_yes "Установить бота службой и запустить?"; then
    if [[ "$OS" == linux ]]; then
        ./deploy/install_service.sh
    else
        ./deploy/mac/install.sh
    fi
else
    echo "  Позже: ./deploy/install_service.sh (Linux) или ./deploy/mac/install.sh (macOS)."
fi
echo
echo "Готово. Добавить аккаунт или сменить токен: ./configure.sh"
