#!/usr/bin/env bash
# Запуск бота вручную (для разработки) в той же песочнице, что и сервис.
# Аргументы передаются боту: ./run_dev.sh [аргументы]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

props=()
while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "$line" || "$line" == \#* ]] && continue
    line="${line//\{PROJECT_ROOT\}/\"$ROOT\"}"
    line="${line//\{HOME\}/$HOME}"
    props+=(-p "$line")
done < "$ROOT/deploy/sandbox.properties"

# Остановить: systemctl --user stop caloriebot-dev
# Разовые проверки параллельно с работающим ботом: UNIT=caloriebot-check ./run_dev.sh --claude-check
exec systemd-run --user --unit="${UNIT:-caloriebot-dev}" --wait --pipe --quiet --collect \
    --working-directory="$ROOT" "${props[@]}" \
    "${PYTHON:-$ROOT/.venv/bin/python}" -m bot "$@"
