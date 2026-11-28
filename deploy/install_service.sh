#!/usr/bin/env bash
# Собирает и устанавливает системную службу caloriebot: работает от вашего имени (User=),
# стартует при включении компьютера. Нужен sudo.
#   ./deploy/install_service.sh             — собрать, установить, включить автозапуск и запустить
#   ./deploy/install_service.sh --uninstall — остановить и удалить службу
# Почему системная, а не systemctl --user: см. deploy/lib.sh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/deploy/lib.sh"
UNIT=/etc/systemd/system/caloriebot.service
OLD_UNIT="$HOME/.config/systemd/user/caloriebot.service"   # прежние версии ставили пользовательскую службу

remove_old_user_unit() {
    [[ -f "$OLD_UNIT" ]] && grep -qF "$ROOT" "$OLD_UNIT" || return 0
    systemctl --user disable --now caloriebot.service 2>/dev/null || true
    rm -f "$OLD_UNIT"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "Удалена прежняя пользовательская служба: $OLD_UNIT"
}

if [[ "${1:-}" == "--uninstall" ]]; then
    sudo systemctl disable --now caloriebot.service 2>/dev/null || true
    sudo rm -f "$UNIT"
    sudo systemctl daemon-reload
    remove_old_user_unit
    echo "Служба удалена."
    exit 0
fi

tmp="$(mktemp --suffix=.service)"
trap 'rm -f "$tmp"' EXIT
{
    sed -e "s|{PROJECT_UNQUOTED}|$ROOT|g" -e "s|{PROJECT}|\"$ROOT\"|g" "$ROOT/deploy/caloriebot.service.in"
    echo "User=$(id -un)"
    echo "Group=$(id -gn)"
    echo
    echo "# --- Песочница (из deploy/sandbox.properties) ---"
    sandbox_lines "$ROOT"
    echo
    echo "[Install]"
    echo "WantedBy=multi-user.target"
} > "$tmp"

systemd-analyze verify "$tmp" 2>&1 | grep -v "^$" || true
remove_old_user_unit
# Ручной экземпляр держит блокировку — останавливаем его, чтобы не было двух ботов.
sudo systemctl stop caloriebot-dev.service 2>/dev/null || true
sudo install -m 644 -o root -g root "$tmp" "$UNIT"
sudo systemctl daemon-reload
sudo systemctl enable caloriebot.service
sudo systemctl restart caloriebot.service
echo "Служба установлена: $UNIT"
sleep 2
echo "Состояние: $(systemctl is-active caloriebot.service || true)"
