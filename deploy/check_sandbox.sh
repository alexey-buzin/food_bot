#!/usr/bin/env bash
# Проверка песочницы без настроек и токенов (её вызывает install.sh; можно запускать отдельно).
#   ./deploy/check_sandbox.sh           — проверить; при известной проблеме предложить исправление
#   ./deploy/check_sandbox.sh --no-fix  — только проверить
# linux: в той же песочнице systemd, что и служба, запускается python -m bot.sandbox_probe — он проверяет
# ограничения и запускает bwrap так же, как для Claude. На Ubuntu 23.10+ AppArmor по умолчанию запрещает
# непривилегированные user namespaces (kernel.apparmor_restrict_unprivileged_userns = 1) — тогда bwrap
# не стартует; лечится профилем AppArmor, разрешающим их только bwrap.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
FIX=1
[[ "${1:-}" == "--no-fix" ]] && FIX=0
PROFILE=/etc/apparmor.d/caloriebot-bwrap

[[ -x "$PY" ]] || { echo "  ✗ нет $ROOT/.venv — сначала ./install.sh"; exit 1; }

if [[ "$(uname -s)" == Darwin ]]; then
    if out="$(cd "$ROOT" && "$PY" -m bot.sandbox_probe 2>&1)"; then
        echo "  ✓ песочница sandbox-exec"; exit 0
    fi
    echo "  ✗ песочница sandbox-exec не работает:"; echo "$out" | sed 's/^/    /'; exit 1
fi

probe() {  # проба в песочнице systemd; вывод — в $out
    local props=() line
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ -z "$line" || "$line" == \#* ]] && continue
        line="${line//\{PROJECT_ROOT\}/\"$ROOT\"}"
        line="${line//\{HOME\}/$HOME}"
        props+=(-p "$line")
    done < "$ROOT/deploy/sandbox.properties"
    out="$(systemd-run --user --wait --pipe --quiet --collect --unit="caloriebot-probe-$$" \
        --working-directory="$ROOT" "${props[@]}" "$PY" -m bot.sandbox_probe 2>&1)"
}

plain_bwrap_ok() {
    bwrap --unshare-all --ro-bind / / /usr/bin/true >/dev/null 2>&1
}

if probe; then
    echo "  ✓ песочница systemd и bubblewrap"; exit 0
fi
rc=$?
echo "  ✗ песочница не работает (код $rc):"
[[ -n "$out" ]] && echo "$out" | sed 's/^/    /'
if [[ ! -d "$HOME/.local/share/claude/versions" ]]; then
    echo "  Нет ~/.local/share/claude/versions — песочница монтирует его для Claude. Установите Claude CLI (./install.sh)."
    exit 1
fi
if [[ $rc == 203 ]]; then
    echo "  systemd не смог запустить $PY в песочнице: интерпретатор, скорее всего, лежит в домашнем каталоге."
    echo "  Пересоздайте окружение на системном Python: rm -rf .venv && ./install.sh"
    exit 1
fi

restrict="$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)"
if [[ "$restrict" == 1 ]] && ! plain_bwrap_ok; then
    echo
    echo "  Причина: AppArmor запрещает непривилегированные user namespaces"
    echo "  (kernel.apparmor_restrict_unprivileged_userns = 1, по умолчанию в Ubuntu 23.10+), а на них работает bubblewrap."
    echo "  Исправление: профиль AppArmor $PROFILE, разрешающий их только программе /usr/bin/bwrap."
    ans=н
    if [[ $FIX == 1 ]]; then
        read -r -p "  Установить профиль (нужен sudo)? (Д/н): " ans || ans=н
        ans="${ans:-д}"
    fi
    if [[ "$ans" =~ ^(д|да|y|yes|Д|Y)$ ]]; then
        sudo tee "$PROFILE" >/dev/null <<'PROF'
# caloriebot: разрешить bubblewrap создавать user namespaces (песочница для Claude)
abi <abi/4.0>,
include <tunables/global>

profile caloriebot-bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,

  include if exists <local/caloriebot-bwrap>
}
PROF
        sudo apparmor_parser -r "$PROFILE" || { echo "  ✗ apparmor_parser не принял профиль"; exit 1; }
        if probe; then
            echo "  ✓ песочница systemd и bubblewrap (после установки профиля)"; exit 0
        fi
        echo "  ✗ всё ещё не работает:"; echo "$out" | sed 's/^/    /'
    else
        echo "  Вручную: создайте $PROFILE с таким содержимым и выполните sudo apparmor_parser -r $PROFILE"
        echo "    abi <abi/4.0>,"
        echo "    include <tunables/global>"
        echo "    profile caloriebot-bwrap /usr/bin/bwrap flags=(unconfined) { userns, }"
    fi
fi
echo "  Сообщите об ошибке: https://github.com/alexey-buzin/food_bot/issues (приложите вывод выше)."
exit 1
