"""Логирование с вырезанием секретов.

Фильтр применяется к итоговой строке записи, включая текст трейсбека:
например, исключение aiohttp может содержать URL с токеном бота.
Необработанные исключения тоже проходят через этот фильтр.
"""
import logging
import logging.handlers
import re
import sys
import threading

from bot import paths

SECRET_PATTERNS = (
    re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}"),  # токен Telegram-бота
    re.compile(r"sk-ant-[A-Za-z0-9_-]+"),  # токены Anthropic
)
MASK = "***"


def redact(text: str, secrets: tuple = ()) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, MASK)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(MASK, text)
    return text


class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str, secrets: tuple = ()):
        super().__init__(fmt)
        self._secrets = tuple(s for s in secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record), self._secrets)


FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(secrets: tuple = (), level: int = logging.INFO) -> None:
    paths.LOGS_DIR.mkdir(mode=0o700, exist_ok=True)
    formatter = RedactingFormatter(FORMAT, secrets)

    file_handler = logging.handlers.RotatingFileHandler(
        paths.safe_path("logs", "bot.log"), maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    # В журнал systemd — только предупреждения и ошибки, тоже через фильтр.
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers[:] = [file_handler, stderr_handler]
    root.setLevel(level)

    def excepthook(exc_type, exc, tb):
        logging.getLogger("crash").critical("необработанное исключение", exc_info=(exc_type, exc, tb))

    def thread_excepthook(args):
        excepthook(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook
