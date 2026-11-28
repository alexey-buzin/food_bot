#!/usr/bin/env bash
# Запуск бота вручную (для разработки) в той же песочнице, что и служба: разовый системный юнит
# от вашего имени (нужен sudo). Аргументы передаются боту: ./run_dev.sh [аргументы]
#   Остановить: Ctrl+C или sudo systemctl stop caloriebot-dev
#   Разовые проверки параллельно с работающим ботом: UNIT=caloriebot-check ./run_dev.sh --claude-check
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$ROOT/deploy/lib.sh"
sandbox_run "$ROOT" "${UNIT:-caloriebot-dev}" "${PYTHON:-$ROOT/.venv/bin/python}" -m bot "$@"
