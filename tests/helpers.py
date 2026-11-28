import tempfile
from pathlib import Path
from types import MappingProxyType

from bot.config import Config, Goals, Secret, parse_timezone
from bot.db import Database

FAKE_BOT_TOKEN = "1234567890:AAFakeTokenForTests_abcdefghijklmno-12"
ME, ALT, STRANGER = 111, 222, 333


NAMES = {ME: "Тест Первый", ALT: "Тест Второй"}


def make_config(allowed=frozenset({ME, ALT})) -> Config:
    return Config(
        bot_token=Secret(FAKE_BOT_TOKEN),
        claude_token=Secret("sk-ant-oat01-" + "x" * 90),
        allowed_user_ids=frozenset(allowed),
        timezone=parse_timezone("UTC+3"),
        claude_model="sonnet",
        claude_timeout_text=90,
        claude_timeout_photo=150,
        claude_max_calls_per_hour=30,
        accounts=MappingProxyType({uid: NAMES[uid] for uid in allowed}),
        day_start_hour=4,
        goals=MappingProxyType({ME: Goals((2000, 2750), (100, 200))}),
    )


class TempDb:
    def __enter__(self) -> Database:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.sqlite3")
        return self.db

    def __exit__(self, *exc):
        self.db.close()
        self._tmp.cleanup()


def message(user=ME, chat=None, chat_type="private", text="гречка 150 г", message_id=10,
            date=1790150000, **extra) -> dict:
    msg = {
        "message_id": message_id,
        "date": date,
        "chat": {"id": chat if chat is not None else user, "type": chat_type},
        "from": {"id": user, "is_bot": False, "first_name": "T"},
    }
    if text is not None:
        msg["text"] = text
    msg.update(extra)
    return msg
