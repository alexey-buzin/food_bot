"""Точка входа: python -m bot (запускать через run_dev.sh или systemd-сервис)."""
import asyncio
import logging
import os
import sys

from bot.config import ConfigError, load_config
from bot.logging_setup import setup_logging
from bot.selfcheck import sandbox_problems


def main() -> int:
    os.umask(0o077)  # все создаваемые файлы — только для владельца
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    setup_logging(config.secrets())
    log = logging.getLogger("bot")

    problems = sandbox_problems()
    if problems:
        log.critical("запуск без песочницы запрещён: %s", "; ".join(problems))
        return 3

    log.info(
        "проверки пройдены: разрешённых пользователей %d%s",
        len(config.allowed_user_ids),
        " (режим обнаружения id: всем отказ, id отправителей пишутся в лог)" if config.discovery_mode else "",
    )
    if "--check" in sys.argv[1:]:
        return 0
    if "--claude-check" in sys.argv[1:]:
        return claude_check(config, log)

    from bot import app  # aiogram импортируется только для реального запуска

    try:
        asyncio.run(app.run(config))
    except app.AlreadyRunning:
        log.critical("бот уже запущен (занят runtime/bot.lock)")
        return 4
    except KeyboardInterrupt:
        pass
    log.info("бот остановлен")
    return 0


def claude_check(config, log) -> int:
    """Один настоящий вызов Claude через песочницу (расходует немного лимита)."""
    import json
    import secrets

    from bot import paths
    from bot.claude_runner import ClaudeError, ClaudeRunner

    probe = secrets.token_hex(4)
    schema = {"type": "object", "additionalProperties": False,
              "properties": {"ok": {"type": "boolean"}, "echo": {"type": "string"}},
              "required": ["ok", "echo"]}
    try:
        result = asyncio.run(ClaudeRunner(config).run(
            paths.safe_path("bot", "prompts", "selfcheck.txt"), schema,
            json.dumps({"probe": probe}), config.claude_timeout_text))
    except ClaudeError as exc:
        log.error("проверка Claude не пройдена: %s", exc)
        print(f"Claude: ОШИБКА ({exc.kind})")
        return 5
    ok = result.data == {"ok": True, "echo": probe}
    log.info("проверка Claude: %s, %s мс", "ок" if ok else "неверный ответ", result.duration_ms)
    print(f"Claude: {'ок' if ok else 'неверный ответ'}, {result.duration_ms} мс, шагов {result.num_turns}")
    return 0 if ok else 5


if __name__ == "__main__":
    sys.exit(main())
