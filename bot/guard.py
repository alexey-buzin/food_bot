"""Проверки доступа на входе и выходе и очистка текста от модели.

Здесь только чистая логика без зависимости от aiogram: её легко тестировать.
Подключение к aiogram (фильтр входящих, middleware HTTP-сессии) — в модулях Telegram.
"""
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping, Optional

# Методы Bot API, которые боту вообще разрешено вызывать.
ALLOWED_METHODS = frozenset({
    "getUpdates", "getMe", "getFile", "deleteWebhook", "setMyCommands",
    "sendMessage", "sendRichMessage", "editMessageText", "setMessageReaction", "answerCallbackQuery",
})
# Методы, адресованные конкретному чату: chat_id обязан быть из списка разрешённых.
CHAT_METHODS = frozenset({"sendMessage", "sendRichMessage", "editMessageText", "setMessageReaction"})


@dataclass(frozen=True)
class Inbound:
    user_id: Optional[int]
    chat_id: Optional[int]
    chat_type: Optional[str]
    has_sender_chat: bool = False
    via_bot: bool = False
    is_bot: bool = False


def inbound_allowed(msg: Inbound, allowed: frozenset) -> bool:
    return (
        msg.user_id is not None
        and msg.user_id in allowed
        and not msg.is_bot
        and msg.chat_type == "private"
        and msg.chat_id == msg.user_id
        and not msg.has_sender_chat
        and not msg.via_bot
    )


class OutboundBlocked(Exception):
    """Исходящий запрос к Telegram заблокирован выходным фильтром."""


def check_outbound(method: str, fields: Mapping[str, Any], allowed: frozenset,
                   callback_ids: "frozenset | set" = frozenset()) -> None:
    """Бросает OutboundBlocked, если запрос нарушает правила. Иначе ничего не делает."""
    if method not in ALLOWED_METHODS:
        raise OutboundBlocked(f"метод {method} не в белом списке")
    if fields.get("inline_message_id") is not None:
        raise OutboundBlocked("inline-сообщения запрещены")
    if method in CHAT_METHODS:
        chat_id = fields.get("chat_id")
        # bool — подкласс int, его отсекаем явно; строковые chat_id (@канал) запрещены.
        if not isinstance(chat_id, int) or isinstance(chat_id, bool) or chat_id not in allowed:
            raise OutboundBlocked(f"{method}: получатель не из списка разрешённых")
    if method == "answerCallbackQuery" and fields.get("callback_query_id") not in callback_ids:
        raise OutboundBlocked("answerCallbackQuery: неизвестный callback")
    if method == "setMyCommands" and fields.get("scope") is not None:
        raise OutboundBlocked("setMyCommands: разрешена только область по умолчанию")


# Всё, что Telegram превращает в кликабельную ссылку даже в простом тексте.
_LINK_PATTERNS = (
    re.compile(r"(?i)\b(?:https?|ftp|tg)://\S+"),
    re.compile(r"(?i)\bwww\.\S+"),
    re.compile(r"(?i)\b(?:t|telegram)\.(?:me|dog)/\S*"),
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),  # e-mail
    re.compile(r"(?i)\b[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b(?:/\S*)?"),  # домен.tld
    re.compile(r"@\w{3,}"),  # @упоминание
)


def sanitize_model_text(text: str, max_len: int = 150) -> str:
    """Готовит строку от модели к показу: без ссылок, упоминаний и управляющих символов."""
    # Управляющие и форматирующие символы (включая переворот текста U+202E) — убираем.
    text = "".join(
        ch if ch == "\n" or unicodedata.category(ch) not in ("Cc", "Cf") else " "
        for ch in text
    )
    for pattern in _LINK_PATTERNS:
        text = pattern.sub("[ссылка удалена]", text)
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text
