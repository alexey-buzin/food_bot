"""Подключение фильтров доступа (bot/guard.py) к aiogram.

- InboundGuardMiddleware — внешний middleware на уровне Update: всё, что не
  прошло проверку, выбрасывается молча, до любых обработчиков.
- OutboundGuardMiddleware — middleware HTTP-сессии: через него проходит каждый
  запрос к Bot API, откуда бы он ни был сделан.
"""
import logging
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Optional

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.types import Update

from bot.guard import Inbound, OutboundBlocked, check_outbound, inbound_allowed

log = logging.getLogger("guard")


class RecentIds:
    """Ограниченное множество недавних id (для callback-запросов)."""

    def __init__(self, maxlen: int = 1000):
        self._items: "OrderedDict[str, None]" = OrderedDict()
        self._maxlen = maxlen

    def add(self, item: str) -> None:
        self._items[item] = None
        self._items.move_to_end(item)
        while len(self._items) > self._maxlen:
            self._items.popitem(last=False)

    def __contains__(self, item: object) -> bool:
        return item in self._items


def inbound_of(update: Update) -> Optional[Inbound]:
    msg = update.message or update.edited_message
    if msg is not None:
        user = msg.from_user
        return Inbound(
            user_id=user.id if user else None,
            chat_id=msg.chat.id,
            chat_type=msg.chat.type,
            has_sender_chat=msg.sender_chat is not None,
            via_bot=msg.via_bot is not None,
            is_bot=bool(user and user.is_bot),
        )
    cq = update.callback_query
    if cq is not None:
        chat = cq.message.chat if cq.message else None
        return Inbound(
            user_id=cq.from_user.id,
            chat_id=chat.id if chat else None,
            chat_type=chat.type if chat else None,
            is_bot=cq.from_user.is_bot,
        )
    return None  # прочие типы обновлений не обслуживаются


class InboundGuardMiddleware(BaseMiddleware):
    LOG_EVERY = 3600  # один и тот же отклонённый id пишем в лог не чаще раза в час

    def __init__(self, allowed: frozenset, callback_ids: RecentIds):
        self.allowed = allowed
        self.callback_ids = callback_ids
        self.rejected = 0
        self._logged: dict = {}

    async def __call__(self, handler: Callable[..., Awaitable[Any]], event: Update, data: dict) -> Any:
        info = inbound_of(event)
        if info is None or not inbound_allowed(info, self.allowed):
            self._reject(info)
            return None
        if event.callback_query is not None:
            self.callback_ids.add(event.callback_query.id)
        return await handler(event, data)

    def _reject(self, info: Optional[Inbound]) -> None:
        self.rejected += 1
        key = (info.user_id, info.chat_type) if info else None
        ts = time.monotonic()
        if ts - self._logged.get(key, -self.LOG_EVERY) >= self.LOG_EVERY:
            self._logged[key] = ts
            if info:
                log.info("отклонено обновление: user_id=%s, тип чата=%s (всего отклонено %d)",
                         info.user_id, info.chat_type, self.rejected)
            else:
                log.info("отклонено обновление неподдерживаемого типа (всего отклонено %d)", self.rejected)


class OutboundGuardMiddleware(BaseRequestMiddleware):
    FIELDS = ("chat_id", "inline_message_id", "callback_query_id", "scope")

    def __init__(self, allowed: frozenset, callback_ids: RecentIds):
        self.allowed = allowed
        self.callback_ids = callback_ids

    async def __call__(self, make_request, bot, method):
        name = method.__api_method__
        fields = {f: getattr(method, f, None) for f in self.FIELDS}
        try:
            check_outbound(name, fields, self.allowed, self.callback_ids)
        except OutboundBlocked as exc:
            log.critical("исходящий запрос заблокирован: %s", exc)
            raise
        return await make_request(bot, method)
