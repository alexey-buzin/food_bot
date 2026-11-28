"""Фоновое скачивание фото в архив аккаунта: <Имя Фамилия>/по дням/<день>/фото/.

При приёме сообщения сохраняется только file_id (это не требует сети), а сам
файл скачивается здесь, с повторами. Так приём не зависит от сети, и фото не
теряется, даже если в момент прихода связь пропала.
"""
import asyncio
import logging
import os
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest

from bot import paths
from bot.archive import photo_rel_path
from bot.config import Config
from bot.days import local_time
from bot.db import Database, now
from bot.retry import SLOW, backoff_delay

log = logging.getLogger("photos")

MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_ATTEMPTS = 30  # при интервалах до часа — больше суток попыток


class PhotoFetcher:
    def __init__(self, db: Database, bot: Bot, config: Config, base: "Path | None" = None):
        self.db = db
        self.bot = bot
        self.config = config
        self.base = base  # None — папка проекта; другое — только для тестов

    async def run(self) -> None:
        while True:
            for row in self.db.due_photos():
                await self._fetch(row)
            await asyncio.sleep(2)

    async def _fetch(self, row) -> None:
        folder = self.config.accounts.get(row["user_id"])
        if not folder:
            log.warning("фото %d: у аккаунта нет папки архива в config.ini", row["id"])
            self.db.photo_retry(row["id"], 0, failed=True)
            return
        rel = photo_rel_path(row["local_date"], local_time(row["sent_at"], self.config.timezone, "%H-%M-%S"),
                             row["message_id"])
        dest = paths.archive_path(folder, rel, base=self.base)
        tmp = dest.with_name(f".{dest.name}.part")
        try:
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            file = await self.bot.get_file(row["photo_file_id"])
            if (file.file_size or 0) > MAX_PHOTO_BYTES:
                raise ValueError("фото больше лимита")
            await self.bot.download_file(file.file_path, destination=tmp, timeout=60)
            if tmp.stat().st_size > MAX_PHOTO_BYTES:
                raise ValueError("фото больше лимита")
            os.replace(tmp, dest)
            self.db.photo_done(row["id"], rel)
        except (TelegramBadRequest, ValueError) as exc:
            log.warning("фото %d не будет скачано: %s", row["id"], type(exc).__name__)
            self.db.photo_retry(row["id"], 0, failed=True)
            tmp.unlink(missing_ok=True)
        except Exception as exc:
            failed = row["photo_attempts"] + 1 >= MAX_ATTEMPTS
            delay = backoff_delay(row["photo_attempts"], SLOW)
            log.warning("фото %d: ошибка %s, %s", row["id"], type(exc).__name__,
                        "попытки исчерпаны" if failed else f"повтор через {delay} с")
            self.db.photo_retry(row["id"], now() + delay, failed=failed)
            tmp.unlink(missing_ok=True)
