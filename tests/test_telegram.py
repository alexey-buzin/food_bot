import asyncio
import re
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import ForwardMessage, SendMessage
from aiogram.types import Update

from bot import app, paths
from bot.guard import OutboundBlocked
from bot.outbox import Outbox
from bot.telegram_guard import OutboundGuardMiddleware, RecentIds
from tests.helpers import ALT, ME, STRANGER, TempDb, make_config, message


def run(coro):
    return asyncio.run(coro)


class OutboundMiddlewareTest(unittest.TestCase):
    def setUp(self):
        self.mw = OutboundGuardMiddleware(frozenset({ME, ALT}), RecentIds())
        self.called = []

    async def make_request(self, bot, method):
        self.called.append(method)
        return "ok"

    def test_allowed_passes(self):
        self.assertEqual(run(self.mw(self.make_request, None, SendMessage(chat_id=ME, text="x"))), "ok")

    def test_stranger_blocked_before_network(self):
        for method in (SendMessage(chat_id=STRANGER, text="x"),
                       ForwardMessage(chat_id=ME, from_chat_id=ME, message_id=1)):
            with self.subTest(method=type(method).__name__):
                with self.assertRaises(OutboundBlocked):
                    run(self.mw(self.make_request, None, method))
        self.assertEqual(self.called, [])


class IntakeTest(unittest.TestCase):
    """Полный путь входящего обновления через Dispatcher без сети."""

    def feed(self, db, config, *updates):
        async def go():
            bot, dp, outbox, _ = app.build(config, db)
            for i, upd in enumerate(updates):
                await dp.feed_update(bot, Update.model_validate({"update_id": i + 1, **upd}))
            await bot.session.close()
        run(go())

    def counts(self, db):
        return (db.conn.execute("SELECT COUNT(*) FROM incoming").fetchone()[0],
                db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])

    def test_allowed_text_saved_once_without_ack(self):
        with TempDb() as db:
            # 22.09.2026 22:30 UTC = 23.09.2026 01:30 по UTC+3 — до 04:00, значит, день дневника — 22-е.
            sent = int(datetime(2026, 9, 22, 22, 30, tzinfo=timezone.utc).timestamp())
            upd = {"message": message(ME, text="гречка 150 г", date=sent)}
            self.feed(db, make_config(), upd, upd)  # повторная доставка того же сообщения
            self.assertEqual(self.counts(db), (1, 0))  # «принято» не отправляется — первым ответом будет расчёт
            row = db.conn.execute("SELECT * FROM incoming").fetchone()
            self.assertEqual((row["user_id"], row["kind"], row["text"]), (ME, "text", "гречка 150 г"))
            self.assertEqual(row["local_date"], "2026-09-22")
            dirty = db.conn.execute("SELECT owner_id, local_date FROM archive_dirty").fetchall()
            self.assertEqual([tuple(r) for r in dirty], [(ME, "2026-09-22")])  # архив дня будет пересобран
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

    def test_command_creates_no_job(self):
        with TempDb() as db:
            self.feed(db, make_config(), {"message": message(ME, text="/start",
                                                             entities=[{"type": "bot_command", "offset": 0, "length": 6}])})
            self.assertEqual(self.counts(db), (1, 1))
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            out = db.conn.execute("SELECT chat_id, method FROM outbox").fetchone()
            self.assertEqual(tuple(out), (ME, "sendMessage"))

    def test_help_command_is_gone(self):
        from bot import intake
        self.assertNotIn("help", [c for c, _ in intake.COMMANDS])
        with TempDb() as db:
            self.feed(db, make_config(), {"message": message(ME, text="/help",
                                                             entities=[{"type": "bot_command", "offset": 0, "length": 5}])})
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)      # в Claude не уходит
            text = json.loads(db.conn.execute("SELECT payload FROM outbox").fetchone()[0])["text"]
            self.assertTrue(text.startswith("Такой команды нет."))

    def test_both_accounts_same_message_id(self):
        with TempDb() as db:
            self.feed(db, make_config(), {"message": message(ME)}, {"message": message(ALT)})
            self.assertEqual(self.counts(db), (2, 0))
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)

    def test_rejected_silently(self):
        cases = [
            {"message": message(STRANGER)},
            {"message": message(ME, chat=-100500, chat_type="group")},
            {"message": message(ME, chat=-100500, chat_type="supergroup")},
            {"channel_post": {"message_id": 1, "date": 1, "chat": {"id": -1007, "type": "channel"}, "text": "x"}},
            {"message": message(ME, via_bot={"id": 999, "is_bot": True, "first_name": "b"})},
        ]
        with TempDb() as db:
            self.feed(db, make_config(), *cases)
            self.assertEqual(self.counts(db), (0, 0))

    def test_discovery_mode_rejects_everyone(self):
        with TempDb() as db:
            self.feed(db, make_config(allowed=frozenset()), {"message": message(ME)})
            self.assertEqual(self.counts(db), (0, 0))

    def test_photo_saved_for_background_download(self):
        photo = [{"file_id": "small", "file_unique_id": "s", "width": 90, "height": 90, "file_size": 1000},
                 {"file_id": "big", "file_unique_id": "b", "width": 800, "height": 800, "file_size": 90000}]
        with TempDb() as db:
            self.feed(db, make_config(), {"message": message(ME, text=None, photo=photo, caption="обед")})
            row = db.conn.execute("SELECT kind, text, photo_file_id, photo_status FROM incoming").fetchone()
            self.assertEqual(tuple(row), ("photo", "обед", "big", "pending"))

    def test_document_not_stored(self):
        doc = {"file_id": "d", "file_unique_id": "d", "file_name": "IMG.jpg", "mime_type": "image/jpeg"}
        with TempDb() as db:
            self.feed(db, make_config(), {"message": message(ME, text=None, document=doc)})
            self.assertEqual(self.counts(db), (0, 1))  # только подсказка «пришлите как фото»

    def test_edit_stored_separately(self):
        with TempDb() as db:
            self.feed(db, make_config(), {"message": message(ME, text="котлета")},
                      {"edited_message": message(ME, text="котлета 200 г", edit_date=1790150100)})
            self.assertEqual(self.counts(db), (2, 0))
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)


class OutboxRetryTest(unittest.TestCase):
    class StubBot:
        def __init__(self, exc):
            self.exc = exc

        async def send_message(self, **kw):
            raise self.exc

    def send_once(self, exc):
        with TempDb() as db:
            outbox = Outbox(db, self.StubBot(exc))
            outbox.send_text(ME, "x", "k")
            (row,) = db.due_outbox()
            handled = run(outbox._send(row))
            status = db.conn.execute("SELECT status, attempts, next_attempt_at FROM outbox").fetchone()
            return handled, tuple(status)

    def test_network_error_retried(self):
        handled, (status, attempts, _) = self.send_once(
            TelegramNetworkError(method=SendMessage(chat_id=ME, text="x"), message="down"))
        self.assertEqual((handled, status, attempts), (False, "pending", 1))

    def test_retry_after_respected(self):
        import time
        handled, (status, _, next_at) = self.send_once(
            TelegramRetryAfter(method=SendMessage(chat_id=ME, text="x"), message="flood", retry_after=77))
        self.assertEqual((handled, status), (False, "pending"))
        self.assertGreaterEqual(next_at, time.time() + 70)

    def test_forbidden_not_retried(self):
        handled, (status, _, _) = self.send_once(
            TelegramForbiddenError(method=SendMessage(chat_id=ME, text="x"), message="blocked"))
        self.assertEqual((handled, status), (True, "failed"))

    def test_rich_falls_back_to_plain_text(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendRichMessage
        from bot import render
        from bot.nutrition import Params, Portion, summarize
        sent = []

        class Bot:
            async def send_rich_message(self, **kw):
                raise TelegramBadRequest(method=SendRichMessage(chat_id=ME, rich_message={"blocks": []}), message="bad")

            async def send_message(self, **kw):
                sent.append(kw)
                class M:
                    message_id = 5
                return M()

        p = Portion("Гречка", 150, "stated", "as_eaten", {"kcal": 110, "protein": 4, "fat": 1, "carbs": 21}, "as_eaten", 0.15)
        s = summarize([p], Params())
        with TempDb() as db:
            outbox = Outbox(db, Bot())
            outbox.send_rich(ME, render.food_reply(s, s, None), "k")
            (row,) = db.due_outbox()
            self.assertTrue(run(outbox._send(row)))
            self.assertEqual(db.conn.execute("SELECT status FROM outbox").fetchone()[0], "sent")
        self.assertIn("• Гречка, 150 г — 165 ккал, Б 6.0", sent[0]["text"])
        self.assertIsNone(sent[0]["parse_mode"])

    def test_every_message_is_sent_without_sound(self):
        """Решение пользователя 2026-09-29: все сообщения бота — без звука (обычные, с кнопками, rich и его запасной вариант)."""
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendRichMessage
        from bot import render
        from bot.nutrition import Params, Portion, summarize
        sent = []

        class M:
            message_id = 5

        class Bot:
            def __init__(self, rich_fails):
                self.rich_fails = rich_fails

            async def send_rich_message(self, **kw):
                if self.rich_fails:
                    raise TelegramBadRequest(method=SendRichMessage(chat_id=ME, rich_message={"blocks": []}), message="bad")
                sent.append(("rich", kw))
                return M()

            async def send_message(self, **kw):
                sent.append(("plain", kw))
                return M()

        p = Portion("Гречка", 150, "stated", "as_eaten", {"kcal": 110, "protein": 4, "fat": 1, "carbs": 21}, "as_eaten", 0.15)
        s = summarize([p], Params())
        for rich_fails in (False, True):
            with TempDb() as db:
                outbox = Outbox(db, Bot(rich_fails))
                outbox.send_text(ME, "обычное", "a")
                outbox.send_text(ME, "с кнопками", "b", buttons=[("Да", "c:1:y")])
                outbox.send_rich(ME, render.food_reply(s, s, None), "c")
                for row in db.due_outbox():
                    self.assertTrue(run(outbox._send(row)))
        self.assertEqual([kind for kind, _ in sent], ["plain", "plain", "rich", "plain", "plain", "plain"])
        self.assertTrue(all(kw["disable_notification"] is True for _, kw in sent))

    def test_blocked_not_retried(self):
        handled, (status, _, _) = self.send_once(OutboundBlocked("x"))
        self.assertEqual((handled, status), (True, "failed"))


class NoDirectSendsTest(unittest.TestCase):
    """Отправлять в Telegram можно только из bot/outbox.py (плюс служебные вызовы app и photos)."""

    # Методы aiogram, которые что-то отправляют. Вызовы собственного API очереди (outbox.…) разрешены.
    FORBIDDEN = re.compile(r"(?<!outbox)\.(send_\w+|edit_message\w*|set_message_reaction|forward_\w+|"
                           r"copy_\w+|answer\w*|reply\w*|leave_chat)\(")

    def test_only_outbox_sends(self):
        offenders = []
        for path in sorted(Path(paths.ROOT, "bot").glob("*.py")):
            if path.name == "outbox.py":
                continue
            for num, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if self.FORBIDDEN.search(line):
                    offenders.append(f"{path.name}:{num}: {line.strip()}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
