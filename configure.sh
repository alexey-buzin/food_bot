#!/usr/bin/env bash
# Мастер настройки: токены Telegram и Claude, часовой пояс, аккаунты Telegram.
# Можно запускать повторно — например, чтобы добавить аккаунт или сменить токен.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$ROOT/.venv/bin/python"
[[ -x "$PY" ]] || { echo "Нет окружения $ROOT/.venv — сначала запустите ./install.sh"; exit 1; }
cd "$ROOT"
exec "$PY" -m bot.setup_wizard "$@"
