#!/bin/bash
# mac: установка бота как служб launchd (аналог deploy/install_service.sh для linux).
#   ./deploy/mac/install.sh             — собрать plist, установить и запустить бота
#   ./deploy/mac/install.sh --uninstall — остановить и удалить службу
# Служба — системная (/Library/LaunchDaemons) с UserName текущего пользователя: стартует при включении
# мака, без входа в систему. Нужен sudo.
#   local.caloriebot — сам бот (.venv/bin/python -m bot), перезапуск при любом выходе через 10 с.
# Песочница: на mac в ней работает только Claude (bot/macos_claude.sb) — вложенные песочницы macOS
# не поддерживает. Бот проверяет её при старте (bot/selfcheck.py).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
USER_NAME="$(id -un)"
DAEMONS=/Library/LaunchDaemons
BOT=local.caloriebot

stop() {
    sudo launchctl bootout "system/$BOT" 2>/dev/null || true
}

if [[ "${1:-}" == "--uninstall" ]]; then
    stop
    sudo rm -f "$DAEMONS/$BOT.plist"
    echo "Служба удалена."
    exit 0
fi

[[ -x "$ROOT/.venv/bin/python" ]] || { echo "Нет $ROOT/.venv — сначала создайте окружение и поставьте зависимости."; exit 1; }
[[ -f "$ROOT/.env" ]] || { echo "Нет $ROOT/.env"; exit 1; }
mkdir -p -m 700 "$ROOT/logs" "$ROOT/runtime"

# Проверка конфигурации и песочницы тем же путём, что и при запуске службы
(cd "$ROOT" && .venv/bin/python -m bot --check) || { echo "Проверка не пройдена (см. logs/bot.log)."; exit 1; }

xml() { local s=$1; s=${s//&/&amp;}; s=${s//</&lt;}; s=${s//>/&gt;}; printf '%s' "$s"; }
R="$(xml "$ROOT")"
H="$(xml "$HOME")"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

cat > "$tmp/$BOT.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$BOT</string>
    <key>UserName</key><string>$USER_NAME</string>
    <key>WorkingDirectory</key><string>$R</string>
    <key>ProgramArguments</key>
    <array><string>$R/.venv/bin/python</string><string>-m</string><string>bot</string></array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>HOME</key><string>$H</string>
        <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>LANG</key><string>en_US.UTF-8</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <!-- как Restart=always: сеть может пропадать надолго. Коды 2 (.env) и 3 (песочница) тоже
         перезапускаются, раз в 10 с — смотреть logs/bot.log -->
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>10</integer>
    <key>ExitTimeOut</key><integer>30</integer>
    <key>ProcessType</key><string>Standard</string>
    <key>Umask</key><integer>63</integer>
    <key>StandardErrorPath</key><string>$R/logs/launchd-stderr.log</string>
</dict>
</plist>
EOF

plutil -lint -s "$tmp/$BOT.plist"
stop
sudo install -m 644 -o root -g wheel "$tmp/$BOT.plist" "$DAEMONS/$BOT.plist"
sudo launchctl bootstrap system "$DAEMONS/$BOT.plist"
echo "Служба установлена: $BOT"
sleep 3
sudo launchctl print "system/$BOT" | grep -E '^\s*(state|pid|last exit code)' || true
