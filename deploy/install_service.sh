#!/usr/bin/env bash
# Собирает и устанавливает пользовательский сервис caloriebot (без sudo).
#   ./deploy/install_service.sh            — собрать, установить, включить автозапуск и запустить
#   ./deploy/install_service.sh --uninstall — остановить и удалить сервис
# Для запуска при включении компьютера (до входа в систему) один раз нужно:
#   sudo loginctl enable-linger "$USER"
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/caloriebot.service"

if [[ "${1:-}" == "--uninstall" ]]; then
    systemctl --user disable --now caloriebot.service 2>/dev/null || true
    rm -f "$UNIT"
    systemctl --user daemon-reload
    echo "Сервис удалён."
    exit 0
fi

tmp="$(mktemp --suffix=.service)"
trap 'rm -f "$tmp"' EXIT
{
    sed -e "s|{PROJECT_UNQUOTED}|$ROOT|g" -e "s|{PROJECT}|\"$ROOT\"|g" "$ROOT/deploy/caloriebot.service.in"
    echo
    echo "# --- Песочница (из deploy/sandbox.properties) ---"
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ -z "$line" || "$line" == \#* ]] && continue
        line="${line//\{PROJECT_ROOT\}/\"$ROOT\"}"
        line="${line//\{HOME\}/$HOME}"
        echo "$line"
    done < "$ROOT/deploy/sandbox.properties"
    echo
    echo "[Install]"
    echo "WantedBy=default.target"
} > "$tmp"

systemd-analyze --user verify "$tmp" 2>&1 | grep -v "^$" || true
mkdir -p "$UNIT_DIR"
install -m 600 "$tmp" "$UNIT"

# Ручной экземпляр держит блокировку — останавливаем его, чтобы не было двух ботов.
systemctl --user stop caloriebot-dev.service 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable --now caloriebot.service
echo "Сервис установлен: $UNIT"
echo "Состояние: $(systemctl --user is-active caloriebot.service)"
if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]]; then
    echo "Внимание: linger выключен — бот стартует только после входа в систему."
    echo "Чтобы запускался при включении компьютера: sudo loginctl enable-linger $USER"
fi
