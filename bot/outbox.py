"""Очередь исходящих. Единственное место, где бот отправляет что-либо в Telegram.

Сообщение сначала записывается в таблицу outbox (с ключом дедупликации),
затем фоновый цикл отправляет его с повторами. Перед каждой отправкой
запрос проходит выходной фильтр (OutboundGuardMiddleware).
"""
import asyncio
import json
import logging
import time

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichBlockParagraph,
    InputRichBlockTable,
    InputRichMessage,
    ReactionTypeEmoji,
    ReplyParameters,
    RichBlockTableCell,
    RichTextBold,
    RichTextItalic,
)

from bot.db import Database, now
from bot.guard import OutboundBlocked
from bot.retry import FAST, backoff_delay

log = logging.getLogger("outbox")

MAX_TEXT = 4000  # лимит Telegram — 4096 символов
SILENT = True    # все сообщения бота приходят без звука (решение пользователя 2026-09-29)


class Outbox:
    def __init__(self, db: Database, bot: Bot):
        self.db = db
        self.bot = bot
        self._wakeup = asyncio.Event()

    # --- постановка в очередь (вызывается из обработчиков) ---------------

    def send_text(self, chat_id: int, text: str, dedup_key: str, reply_to: "int | None" = None,
                  parse_mode: "str | None" = None, buttons: "list | None" = None) -> None:
        """parse_mode="HTML" — только для шаблонов bot/render.py, где всё переменное экранировано.
        buttons — [(надпись, данные)] в один ряд под сообщением (данные — только из кода бота)."""
        if parse_mode not in (None, "HTML"):
            raise ValueError("parse_mode: только None или HTML")
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 1] + "…"
        payload = {"text": text, "reply_to": reply_to, "parse_mode": parse_mode}
        if buttons:
            payload["buttons"] = [[str(t), str(d)] for t, d in buttons]
        self.db.enqueue(chat_id, "sendMessage", payload, dedup_key)
        self._wakeup.set()

    def edit_text(self, chat_id: int, of_key: str, text: str, dedup_key: str) -> None:
        """Заменить текст ранее отправленного сообщения (по его ключу в очереди) и убрать кнопки."""
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 1] + "…"
        self.db.enqueue(chat_id, "editMessageText", {"of_key": of_key, "text": text}, dedup_key)
        self._wakeup.set()

    def send_rich(self, chat_id: int, reply, dedup_key: str, reply_to: "int | None" = None) -> None:
        """Rich-сообщение с таблицей (bot/render.Reply); если Telegram его не примет — reply.text."""
        text = reply.text if len(reply.text) <= MAX_TEXT else reply.text[: MAX_TEXT - 1] + "…"
        self.db.enqueue(chat_id, "sendMessage",
                        {"rich": reply.rich, "text": text, "reply_to": reply_to}, dedup_key)
        self._wakeup.set()

    async def answer_callback(self, callback_query_id: str, text: "str | None" = None) -> None:
        """Ответ на нажатие кнопки (убирает «часики»). Не через очередь: через несколько секунд он уже не нужен.
        Guard пропускает только id недавних нажатий разрешённых пользователей."""
        try:
            await self.bot.answer_callback_query(callback_query_id=callback_query_id, text=text)
        except Exception as exc:  # сеть, устаревший запрос — не страшно
            log.info("ответ на нажатие кнопки не отправлен (%s)", type(exc).__name__)

    def react(self, chat_id: int, message_id: int, emoji: str, dedup_key: str) -> None:
        self.db.enqueue(chat_id, "setMessageReaction", {"message_id": message_id, "emoji": emoji}, dedup_key)
        self._wakeup.set()

    # --- фоновая отправка ------------------------------------------------

    async def run(self) -> None:
        while True:
            self._wakeup.clear()
            for row in self.db.due_outbox():
                if not await self._send(row):
                    break  # сеть недоступна — остальные подождут
            nxt = self.db.next_outbox_time()
            timeout = None if nxt is None else max(0.5, nxt - time.time())
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    async def _send_rich(self, chat_id: int, payload: dict, reply_params):
        try:
            return await self.bot.send_rich_message(chat_id=chat_id, rich_message=build_rich(payload["rich"]),
                                                    reply_parameters=reply_params,
                                                    disable_notification=SILENT)
        except TelegramBadRequest as exc:
            # Rich-сообщение не принято (например, старая версия API) — тот же ответ обычным текстом.
            log.warning("rich-сообщение не принято (%s), отправляю обычным текстом", type(exc).__name__)
            return await self.bot.send_message(chat_id=chat_id, text=payload["text"], parse_mode=None,
                                               reply_parameters=reply_params,
                                               disable_notification=SILENT)

    async def _send(self, row) -> bool:
        """True — запись обработана (отправлена или окончательно отклонена); False — повторить позже."""
        payload = json.loads(row["payload"])
        try:
            message_id = None
            reply = payload.get("reply_to")
            reply_params = ReplyParameters(message_id=reply, allow_sending_without_reply=True) if reply else None
            if row["method"] == "sendMessage" and payload.get("rich"):
                msg = await self._send_rich(row["chat_id"], payload, reply_params)
                message_id = msg.message_id
            elif row["method"] == "sendMessage":
                markup = None
                if payload.get("buttons"):
                    markup = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text=t, callback_data=d) for t, d in payload["buttons"]]])
                msg = await self.bot.send_message(
                    chat_id=row["chat_id"],
                    text=payload["text"],
                    parse_mode=payload.get("parse_mode"),
                    reply_parameters=reply_params,
                    reply_markup=markup,
                    disable_notification=SILENT,
                )
                message_id = msg.message_id
            elif row["method"] == "editMessageText":
                target = self.db.outbox_by_key(payload["of_key"])
                if target is None or target["status"] == "failed":
                    self.db.outbox_failed(row["id"], "нет исходного сообщения")
                    return True
                if target["status"] != "sent":
                    self.db.outbox_retry(row["id"], now() + 5, "исходное ещё не отправлено")
                    return True
                try:
                    await self.bot.edit_message_text(chat_id=row["chat_id"], message_id=target["sent_message_id"],
                                                     text=payload["text"], parse_mode=payload.get("parse_mode"),
                                                     reply_markup=None)
                except TelegramBadRequest as exc:
                    # «message is not modified» / сообщение удалено — править нечего.
                    log.info("правка сообщения не выполнена (%s)", type(exc).__name__)
            elif row["method"] == "setMessageReaction":
                await self.bot.set_message_reaction(
                    chat_id=row["chat_id"],
                    message_id=payload["message_id"],
                    reaction=[ReactionTypeEmoji(emoji=payload["emoji"])],
                )
            self.db.outbox_sent(row["id"], message_id)
            return True
        except TelegramRetryAfter as exc:
            self.db.outbox_retry(row["id"], now() + exc.retry_after, "retry_after")
            return False
        except OutboundBlocked as exc:
            self.db.outbox_failed(row["id"], f"blocked: {exc}")
            return True
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            # Бот заблокирован пользователем или некорректный запрос: повтор не поможет.
            log.warning("исходящее %d отклонено Telegram: %s", row["id"], type(exc).__name__)
            self.db.outbox_failed(row["id"], type(exc).__name__)
            return True
        except TelegramUnauthorizedError:
            log.critical("Telegram не принимает токен бота: проверьте BOT_TOKEN")
            self.db.outbox_retry(row["id"], now() + 300, "unauthorized")
            return False
        except Exception as exc:  # сеть, 5xx, таймауты
            delay = backoff_delay(row["attempts"], FAST)
            log.warning("исходящее %d не отправлено (%s), повтор через %d с", row["id"], type(exc).__name__, delay)
            self.db.outbox_retry(row["id"], now() + delay, type(exc).__name__)
            return False


def build_rich(rich: dict) -> InputRichMessage:
    """Структура из bot/render → блоки Rich Message. Все тексты — простые строки (не разметка)."""
    def para(p):
        text = RichTextBold(text=p["text"]) if p.get("bold") else p["text"]
        return InputRichBlockParagraph(text=RichTextItalic(text=text) if p.get("italic") else text)

    table = rich["table"]
    header = [RichBlockTableCell(text=h, is_header=True, align=a, valign="middle")
              for h, a in zip(table["header"], table["align"])]
    rows = [[RichBlockTableCell(text=c, align=a, valign="middle") for c, a in zip(row, table["align"])]
            for row in table["rows"]]
    blocks = [para(p) for p in rich["before"]]
    blocks.append(InputRichBlockTable(cells=[header, *rows], is_bordered=True, is_striped=True, is_compact=True))
    blocks += [para(p) for p in rich["after"]]
    # skip_entity_detection: названия от модели не превратятся в ссылки/упоминания.
    return InputRichMessage(blocks=blocks, skip_entity_detection=True)
