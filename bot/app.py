"""Сборка и запуск: блокировка от второго экземпляра, база, бот, фоновые циклы, polling."""
import asyncio
import fcntl
import logging
import os
import time

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import BotCommand

from bot import day_total, intake, lookup, paths
from bot.archive import ArchiveWriter
from bot.claude_runner import ClaudeRunner
from bot.config import Config
from bot.db import Database
from bot.diary import Diary
from bot.outbox import Outbox
from bot.photos import PhotoFetcher
from bot.retry import FAST, backoff_delay
from bot.telegram_guard import InboundGuardMiddleware, OutboundGuardMiddleware, RecentIds
from bot.worker import Worker

log = logging.getLogger("app")

ALLOWED_UPDATES = ["message", "edited_message", "callback_query"]


class AlreadyRunning(Exception):
    pass


def acquire_lock() -> int:
    """Эксклюзивная блокировка на runtime/bot.lock. Держится до завершения процесса."""
    fd = os.open(paths.safe_path("runtime", "bot.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise AlreadyRunning() from None
    return fd


class NetworkResetMiddleware(BaseRequestMiddleware):
    """Каждые RESET_AFTER неудачных запросов подряд — сбросить соединение с Telegram.

    Библиотека запоминает адрес api.telegram.org на час. 29.09 роутер на время отдал вместо него
    свой адрес, и бот полтора часа стучался в роутер (сертификат не проходил проверку — токен не
    ушёл). Закрытие сессии сбрасывает и соединения, и запомненный адрес: следующий запрос найдёт
    адрес заново. Так же делает resume_watchdog после сна."""
    RESET_AFTER = 3

    def __init__(self):
        self.failures = 0

    async def __call__(self, make_request, bot, method):
        try:
            result = await make_request(bot, method)
        except TelegramNetworkError as exc:
            self.failures += 1
            if self.failures % self.RESET_AFTER == 0:
                if self.failures == self.RESET_AFTER:  # в логе — один раз за эпизод
                    if "CERTIFICATE_VERIFY_FAILED" in str(exc) or "Certificate" in str(exc):
                        log.warning("сертификат Telegram не прошёл проверку — возможно, подключение "
                                    "перехватывает роутер или сеть; сбрасываю соединение")
                    else:
                        log.warning("нет связи с Telegram (%d попытки подряд), сбрасываю соединение",
                                    self.failures)
                await bot.session.close()
            raise
        if self.failures:
            log.info("связь с Telegram восстановлена (неудачных попыток подряд было: %d)", self.failures)
            self.failures = 0
        return result


def build(config: Config, db: Database) -> "tuple[Bot, Dispatcher, Outbox, PhotoFetcher]":
    callback_ids = RecentIds()
    bot = Bot(
        token=config.bot_token.get(),
        default=DefaultBotProperties(parse_mode=None, link_preview_is_disabled=True),
    )
    bot.session.middleware(OutboundGuardMiddleware(config.allowed_user_ids, callback_ids))
    bot.session.middleware(NetworkResetMiddleware())

    dp = Dispatcher()
    dp.update.outer_middleware(InboundGuardMiddleware(config.allowed_user_ids, callback_ids))
    dp.include_router(intake.make_router())

    outbox = Outbox(db, bot)
    photos = PhotoFetcher(db, bot, config)
    dp["db"], dp["outbox"], dp["config"] = db, outbox, config
    return bot, dp, outbox, photos


async def supervised(name: str, factory) -> None:
    """Перезапускает фоновый цикл, если он упал."""
    attempt = 0
    while True:
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            delay = backoff_delay(attempt, FAST)
            log.exception("фоновый цикл %s упал, перезапуск через %d с", name, delay)
            attempt += 1
            await asyncio.sleep(delay)


def slept_for(prev: "tuple[float, float]", cur: "tuple[float, float]") -> float:
    """Сколько секунд компьютер спал между двумя замерами (реальное время, монотонное время).

    Монотонные часы Linux во сне стоят, а реальное время идёт: разница — длительность сна.
    """
    return (cur[0] - prev[0]) - (cur[1] - prev[1])


async def resume_watchdog(bot: Bot, interval: float = 5, threshold: float = 20,
                          clock=lambda: (time.time(), time.monotonic())) -> None:
    """После сна HTTP-соединение, открытое до него, «мертво», и long polling ждёт таймаута
    около минуты (так было 2026-09-23). Замечаем пробуждение и сразу закрываем сессию:
    текущий запрос падает, aiogram повторяет его через новое соединение."""
    prev = clock()
    while True:
        await asyncio.sleep(interval)
        cur = clock()
        slept = slept_for(prev, cur)
        prev = cur
        if slept > threshold:
            log.info("компьютер проснулся после сна (~%d с), переподключаюсь к Telegram", slept)
            await bot.session.close()


async def register_commands(bot: Bot) -> None:
    """Меню команд в Telegram (область по умолчанию; не критично, если не удалось)."""
    try:
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in intake.COMMANDS])
    except Exception as exc:
        log.warning("не удалось зарегистрировать команды: %s", type(exc).__name__)


async def wait_for_telegram(bot: Bot) -> None:
    """При старте ждём сеть: без неё polling не запустится."""
    attempt = 0
    while True:
        try:
            me = await bot.get_me()
            log.info("подключено к Telegram как @%s", me.username)
            return
        except Exception as exc:
            delay = backoff_delay(attempt, FAST)
            log.warning("Telegram недоступен (%s), повтор через %d с", type(exc).__name__, delay)
            attempt += 1
            await asyncio.sleep(delay)


async def run(config: Config) -> None:
    lock_fd = acquire_lock()
    paths.DATA_DIR.mkdir(mode=0o700, exist_ok=True)
    db = Database(paths.safe_path("data", "bot.sqlite3"))
    stuck = db.reset_processing()
    if stuck:
        log.info("возвращено в очередь задач, прерванных сбоем: %d", stuck)
    bot, dp, outbox, photos = build(config, db)
    worker = Worker(db, outbox, ClaudeRunner(config, usage_sink=db.record_usage), config)
    dp["press_now"] = worker.press_now     # нажатия кнопок — сразу, без очереди (Claude им не нужен)
    archive = ArchiveWriter(db, Diary(db), config)
    tasks = []
    try:
        await wait_for_telegram(bot)
        await register_commands(bot)
        lookup.write_settings(config)  # файл разрешений поиска — из белого списка config.ini
        tasks = [
            asyncio.create_task(supervised("outbox", outbox.run)),
            asyncio.create_task(supervised("photos", photos.run)),
            asyncio.create_task(supervised("worker", worker.run)),
            asyncio.create_task(supervised("archive", archive.run)),
            asyncio.create_task(supervised("auto_totals", lambda: day_total.auto_totals_loop(db, config))),
            asyncio.create_task(supervised("resume_watchdog", lambda: resume_watchdog(bot))),
        ]
        await dp.start_polling(bot, handle_as_tasks=False, allowed_updates=ALLOWED_UPDATES)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close()
        db.close()
        os.close(lock_fd)
