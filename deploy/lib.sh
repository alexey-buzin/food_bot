# Общие функции скриптов deploy/ и run_dev.sh (подключается через source).
# Бот на Linux работает системной службой systemd от имени пользователя (User=): только системный
# менеджер надёжно применяет песочницу. Пользовательский (systemctl --user) на Ubuntu 23.10+ молча
# её не применяет: AppArmor запрещает ему user namespaces.

# Ограничения из deploy/sandbox.properties с подставленными путями — по строке на свойство.
sandbox_lines() {
    local root="$1" line
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ -z "$line" || "$line" == \#* ]] && continue
        line="${line//\{PROJECT_ROOT\}/\"$root\"}"
        line="${line//\{HOME\}/$HOME}"
        echo "$line"
    done < "$root/deploy/sandbox.properties"
}

# Запуск команды в песочнице разовым системным юнитом от имени текущего пользователя (нужен sudo).
#   sandbox_run <папка проекта> <имя юнита> команда [аргументы]
sandbox_run() {
    local root="$1" unit="$2" props=() line
    shift 2
    while IFS= read -r line; do props+=(-p "$line"); done < <(sandbox_lines "$root")
    sudo systemd-run --unit="$unit" --wait --pipe --quiet --collect \
        --uid="$(id -u)" --gid="$(id -g)" -E HOME="$HOME" \
        --working-directory="$root" "${props[@]}" "$@"
}
