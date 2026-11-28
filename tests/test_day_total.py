import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiogram.types import Update

from bot import app
from bot.archive import ArchiveWriter
from bot.day_total import schedule_auto_totals
from bot.db import now
from bot.days import diary_date
from bot.diary import Diary, Item
from bot.outbox import Outbox
from bot.worker import Worker
from tests.helpers import ALT, ME, TempDb, make_config, message
from tests.test_worker import StubRunner, raw_item

D = "2026-09-22"


def item(name="Гречка", grams=150, how="stated", kcal=110, cv=0.15, source="category"):
    return Item(name, grams, how == "estimated", grams * kcal / 100, grams * 0.04, grams * 0.01, grams * 0.2,
                mass_how=how, per100=(kcal, 4, 1, 20), cv_content=cv, nutrition_source=source)


class DayTotalBase(unittest.TestCase):
    """Общие помощники тестов итога дня."""

    def setUp(self):
        self._ctx = TempDb()
        self.db = self._ctx.__enter__()
        self.diary = Diary(self.db)
        self.outbox = Outbox(self.db, bot=None)

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def food_msg(self, message_id, text, items, owner=ME, edit_text=None):
        inc = self.db.add_incoming(chat_id=owner, message_id=message_id, user_id=owner, sent_at=1790100000 + message_id,
                                   local_date=D, kind="text", text=text)
        if edit_text:
            self.db.add_incoming(chat_id=owner, message_id=message_id, edit_date=1790100500, user_id=owner,
                                 sent_at=1790100000 + message_id, local_date=D, kind="text", text=edit_text)
        return self.diary.create_entry(owner, D, 1790100000 + message_id, items, incoming_id=inc)

    def total_job(self, trigger="manual", owner=ME, message_id=900):
        self.db.add_incoming(job_type="day_total", job_payload={"date": D, "trigger": trigger}, chat_id=owner,
                             message_id=message_id, user_id=owner, sent_at=now(), local_date=D, kind="command",
                             text="/total")

    def run_job(self, *outcomes):
        self.runner = StubRunner(*outcomes)
        w = Worker(self.db, self.outbox, self.runner, make_config())
        job = self.db.claim_job()
        asyncio.run(w.process(job))
        return job

    def replies(self):
        return [(r["dedup_key"], json.loads(r["payload"])) for r in
                self.db.conn.execute("SELECT dedup_key, payload FROM outbox ORDER BY id")]


class DayTotalTest(DayTotalBase):
    def test_recompute_replaces_entries_with_context(self):
        e1 = self.food_msg(1, "котлета", [item("Котлета", 100, "estimated", 250, 0.25)])
        e2 = self.food_msg(2, "ещё половину того же", [item("Что-то", 100, "estimated", 200, 0.3)])
        e3 = self.food_msg(3, "гречка", [item()], edit_text="гречка 200 г")
        e4 = self.food_msg(4, "удалённое", [item("Торт", 100)])
        self.diary.delete_entry(ME, e4)  # /undo — в итог не входит
        self.total_job()
        # Claude видит весь день: «половина того же» — это полкотлеты; единое название.
        self.run_job({"messages": [
            {"id": e1, "items": [raw_item("Котлета", 100, "estimated", per100=(250, 15, 18, 8), cv=25)]},
            {"id": e2, "items": [raw_item("Котлета", 50, "estimated", per100=(250, 15, 18, 8), cv=25)]},
            {"id": e3, "items": [raw_item("Гречка", 200)]},
            {"id": 99999, "items": [raw_item("Чужое", 100)]},   # неизвестный id — игнорируется
        ]})
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual([m["id"] for m in sent["messages"]], [e1, e2, e3])      # без удалённой записи
        self.assertEqual(sent["messages"][2]["text"], "гречка 200 г")          # последняя версия после правки
        entries = self.diary.entries_of_day(ME, D)
        self.assertEqual([e.items[0].name for e in entries], ["Котлета", "Котлета", "Гречка"])
        self.assertEqual([e.version for e in entries], [2, 2, 2])              # заменены, история сохранена
        (key, payload), = self.replies()
        self.assertTrue(key.startswith("total:"))
        rich = payload["rich"]
        self.assertEqual(rich["before"][0]["text"], f"Итог дня {D}")
        self.assertEqual(rich["table"]["header"], ["Продукт", "Ккал", "ДИ ккал", "Белок, г", "ДИ белка", "Масса, г"])
        self.assertEqual(rich["table"]["rows"][0][0], "Котлета")               # сгруппировано: 150 г котлеты
        self.assertEqual(rich["table"]["rows"][0][5], "~150")
        texts = [p["text"] for p in rich["after"]]
        self.assertTrue(any(t.startswith("Цель по калориям 2000–2750 ккал: не хватает") for t in texts))
        self.assertTrue(any(t.startswith("До пересчёта:") for t in texts))
        self.assertTrue(any("Сколько весил(а) «Котлета»" in t for t in texts))  # главный источник неопределённости

    def test_followups_of_entry_are_sent_to_claude(self):
        """29.09: «260г» (ответ на вопрос бота) и уточнение реплаем итог дня не видел — и заменил массу оценкой."""
        e1 = self.food_msg(1, "Покет пицца", [item("Покет пицца", 260, "stated", 260)])
        e2 = self.food_msg(2, "гречка", [item()])
        answer = self.db.add_incoming(chat_id=ME, message_id=11, user_id=ME, sent_at=1790100100, local_date=D,
                                      kind="text", text="260г")
        reply = self.db.add_incoming(chat_id=ME, message_id=12, user_id=ME, sent_at=1790100200, local_date=D,
                                     kind="text", text="было 200 г")
        self.db.add_incoming(chat_id=ME, message_id=12, edit_date=1790100300, user_id=ME, sent_at=1790100200,
                             local_date=D, kind="text", text="было 210 г")          # правка уточнения — берётся последняя
        edit = self.db.add_incoming(chat_id=ME, message_id=1, edit_date=1790100400, user_id=ME, sent_at=1790100001,
                                    local_date=D, kind="text", text="Покет пицца")  # правка самого сообщения — не follow-up
        self.diary.correct_entry(ME, e1, [item("Покет пицца", 260, "stated", 260)], cause_incoming_id=answer)
        self.diary.correct_entry(ME, e1, [item("Покет пицца", 210, "stated", 260)], cause_incoming_id=reply)
        self.diary.correct_entry(ME, e1, [item("Покет пицца", 210, "stated", 260)], cause_incoming_id=edit)
        self.total_job()
        self.run_job({"messages": [{"id": e1, "items": [raw_item("Покет пицца", 210)]},
                                   {"id": e2, "items": [raw_item()]}]})
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual([(m["id"], m["followups"]) for m in sent["messages"]],
                         [(e1, ["260г", "было 210 г"]), (e2, [])])
        # Итог, замещающий записи, не считается «уточнением» для следующего пересчёта.
        self.total_job(message_id=901)
        self.run_job({"messages": [{"id": e1, "items": [raw_item("Покет пицца", 210)]},
                                   {"id": e2, "items": [raw_item()]}]})
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(sent["messages"][0]["followups"], ["260г", "было 210 г"])

    def test_empty_items_leave_entry_unchanged(self):
        e1 = self.food_msg(1, "котлета", [item("Котлета")])
        self.total_job()
        self.run_job({"messages": [{"id": e1, "items": []}]})
        self.assertEqual(self.diary.get_entry(ME, e1).version, 1)

    def test_no_entries(self):
        self.total_job()
        self.run_job()
        (_, payload), = self.replies()
        self.assertIn("записей нет", payload["text"])

    def test_no_questions_when_precise(self):
        e1 = self.food_msg(1, "гречка 150 г", [item()])
        self.total_job()
        self.run_job({"messages": [{"id": e1, "items": [raw_item(source="label", ptype="other")]}]})
        texts = [p["text"] for p in self.replies()[0][1]["rich"]["after"]]
        self.assertFalse(any("Уточните" in t for t in texts))

    def test_clarification_reply_and_archive_section(self):
        e1 = self.food_msg(1, "котлета", [item("Котлета", 100, "estimated", 250, 0.25)])
        self.total_job()
        self.run_job({"messages": [{"id": e1, "items": [raw_item("Котлета", 100, "estimated", per100=(250, 15, 18, 8))]}]})
        self.db.outbox_sent(1, 777)  # итог отправлен как сообщение 777
        reply = message(ME, text="котлета весила 120 г", message_id=901, reply_to_message=message(ME, text="x", message_id=777))

        async def go():
            bot, dp, _, _ = app.build(make_config(), self.db)
            await dp.feed_update(bot, Update.model_validate({"update_id": 1, "message": reply}))
            await bot.session.close()
        asyncio.run(go())
        jobs = self.db.conn.execute("SELECT type, payload FROM jobs WHERE status = 'pending'").fetchall()
        self.assertEqual([(j["type"], json.loads(j["payload"])) for j in jobs],
                         [("day_total", {"date": D, "trigger": "clarification"})])  # не новая еда
        self.run_job({"messages": [{"id": e1, "items": [raw_item("Котлета", 120, per100=(250, 15, 18, 8))]}]})
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(sent["clarifications"], ["котлета весила 120 г"])
        last = self.replies()[-1][1]["rich"]
        self.assertEqual(last["before"][0]["text"], f"Итог дня {D} — обновлено по уточнению")
        with tempfile.TemporaryDirectory() as tmp:
            ArchiveWriter(self.db, self.diary, make_config(), base=Path(tmp)).flush()
            summary = (Path(tmp) / "Тест Первый" / "по дням" / D / f"{D} итог.md").read_text(encoding="utf-8")
            self.assertIn(f"## Итог дня {D} — обновлено по уточнению", summary)
            self.assertIn("| Котлета | 300 |", summary)


class AutoTotalTest(unittest.TestCase):
    def test_schedule(self):
        cfg = make_config()
        with TempDb() as db:
            d = Diary(db)
            today = diary_date(now(), cfg.timezone, cfg.day_start_hour)
            from datetime import date, timedelta
            yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
            d.create_entry(ME, today, now(), [item()])          # сегодняшний день ещё не закончился
            self.assertEqual(schedule_auto_totals(db, cfg, at=self.after_auto_hour(today)), 0)
            e = d.create_entry(ME, yesterday, now(), [item()])
            d.create_entry(ALT, yesterday, now(), [item()])
            at = self.after_auto_hour(today)                     # сегодня после 05:00 — вчерашний день закончился
            self.assertEqual(schedule_auto_totals(db, cfg, at=at), 2)  # по задаче на каждый аккаунт
            self.assertEqual(schedule_auto_totals(db, cfg, at=at), 0)  # без изменений — не дублируется
            job = db.conn.execute("SELECT j.payload, i.chat_id, i.message_id FROM jobs j JOIN incoming i ON i.id = j.incoming_id"
                                  " WHERE i.user_id = ?", (ME,)).fetchone()
            self.assertEqual(json.loads(job["payload"]), {"date": yesterday, "trigger": "auto"})
            self.assertEqual(job["chat_id"], ME)
            self.assertLess(job["message_id"], 0)
            # Итог сделан — актуален; потом запись изменили — нужен новый итог.
            db.conn.execute("UPDATE jobs SET status = 'done'")
            db.conn.execute("INSERT INTO day_totals (owner_id, local_date, created_at, trigger, after_kcal, after_protein,"
                            " report, questions) VALUES (?, ?, ?, 'auto', 0, 0, '{}', '[]')", (ME, yesterday, now() + 5))
            db.conn.execute("DELETE FROM jobs")
            db.conn.execute("INSERT INTO day_totals (owner_id, local_date, created_at, trigger, after_kcal, after_protein,"
                            " report, questions) VALUES (?, ?, ?, 'auto', 0, 0, '{}', '[]')", (ALT, yesterday, now() + 5))
            self.assertEqual(schedule_auto_totals(db, cfg, at=at), 0)
            db.conn.execute("UPDATE entries SET updated_at = ? WHERE id = ?", (now() + 60, e))
            self.assertEqual(schedule_auto_totals(db, cfg, at=at), 1)

    @staticmethod
    def after_auto_hour(day: str) -> int:
        """Сегодняшний день дневника `day`, 05:00 по UTC+3 — уже можно считать итог вчерашнего."""
        from datetime import datetime, timedelta, timezone
        return int(datetime.fromisoformat(day).replace(hour=5, tzinfo=timezone(timedelta(hours=3))).timestamp())

    def test_auto_total_waits_until_auto_hour(self):
        """Граница дня — 04:00, но автоитог — только с 05:00."""
        from datetime import datetime, timedelta, timezone
        cfg = make_config()
        self.assertEqual((cfg.day_start_hour, cfg.auto_total_hour), (4, 5))
        tz = timezone(timedelta(hours=3))
        at = lambda h, m: int(datetime(2026, 9, 24, h, m, tzinfo=tz).timestamp())  # noqa: E731
        with TempDb() as db:
            Diary(db).create_entry(ME, "2026-09-23", at(20, 0) - 86400, [item()])   # день 23-го (кончился 24-го в 04:00)
            for h, m, expected in ((3, 59, 0), (4, 0, 0), (4, 59, 0), (5, 0, 1)):
                self.assertEqual(schedule_auto_totals(db, cfg, at=at(h, m)), expected, f"{h:02d}:{m:02d}")
                if expected:
                    self.assertEqual(schedule_auto_totals(db, cfg, at=at(5, 30)), 0)     # повтор — не дублируется

    def test_auto_total_is_sent_without_reply_and_with_marker(self):
        with TempDb() as db:
            d = Diary(db)
            inc = db.add_incoming(chat_id=ME, message_id=1, user_id=ME, sent_at=1, local_date=D, kind="text", text="гречка")
            e1 = d.create_entry(ME, D, 1, [item()], incoming_id=inc)
            db.add_incoming(job_type="day_total", job_payload={"date": D, "trigger": "auto"}, chat_id=ME,
                            message_id=-20260922, edit_date=5, user_id=ME, sent_at=now(), local_date=D, kind="command",
                            text="/total")
            w = Worker(db, Outbox(db, bot=None), StubRunner({"messages": [{"id": e1, "items": [raw_item()]}]}), make_config())
            asyncio.run(w.process(db.claim_job()))
            payload = json.loads(db.conn.execute("SELECT payload FROM outbox").fetchone()[0])
            self.assertIsNone(payload["reply_to"])
            self.assertIn("(автоматически)", payload["rich"]["before"][0]["text"])


class TotalCommandTest(unittest.TestCase):
    def test_total_command_queues_job_and_validates_date(self):
        with TempDb() as db:
            msgs = [message(ME, text=t, message_id=i, entities=[{"type": "bot_command", "offset": 0, "length": 6}])
                    for i, t in enumerate(["/total", "/total 2026-09-20", "/total завтра", "/total 2999-01-01"], 1)]

            async def go():
                bot, dp, _, _ = app.build(make_config(), db)
                for i, m in enumerate(msgs):
                    await dp.feed_update(bot, Update.model_validate({"update_id": i + 1, "message": m}))
                await bot.session.close()
            asyncio.run(go())
            payloads = [json.loads(r[0]) for r in db.conn.execute("SELECT payload FROM jobs ORDER BY id")]
            self.assertEqual(len(payloads), 2)
            self.assertEqual(payloads[1], {"date": "2026-09-20", "trigger": "manual"})
            errors = [json.loads(r[0])["text"] for r in db.conn.execute("SELECT payload FROM outbox")]
            self.assertEqual(len(errors), 2)
            self.assertTrue(all(e.startswith("Формат: /total") for e in errors))


if __name__ == "__main__":
    unittest.main()


class PhotoEntriesTest(DayTotalBase):
    """Итог дня не отправляет фото и не повторяет их распознавание: используются записанные продукты."""

    def photo_item(self, grams=280):
        return Item("Плов", grams, True, grams * 2, 10, 5, 30, mass_how="estimated", per100=(200, 5, 3, 25),
                    cv_content=0.2, mass_cv=0.22, mass_method="mound", mass_note="Плов ~280 г — горка")

    def photo_msg(self, message_id=1):
        inc = self.db.add_incoming(chat_id=ME, message_id=message_id, user_id=ME, sent_at=1790100000 + message_id,
                                   local_date=D, kind="photo", text="плов", photo_path="по дням/x/фото/1.jpg",
                                   photo_status="done")
        return self.diary.create_entry(ME, D, 1790100000 + message_id, [self.photo_item()], incoming_id=inc)

    def clarify_day(self, text="соуса не было"):
        self.db.conn.execute("INSERT INTO day_clarifications (owner_id, local_date, text, created_at) "
                             "VALUES (?, ?, ?, ?)", (ME, D, text, now()))

    def sent(self):
        return json.loads(self.runner.calls[0]["content"][0]["text"]), self.runner.calls[0]["content"]

    def test_untouched_photo_entry_is_frozen_and_photo_not_sent(self):
        self.photo_msg()
        self.food_msg(2, "гречка 100 г", [item()])
        self.total_job()
        self.run_job({"messages": [{"id": 1, "items": []},
                                   {"id": 2, "items": [raw_item("Гречка", 100, how="stated")]}]})
        payload, content = self.sent()
        self.assertEqual([b["type"] for b in content], ["text"])            # ни одной картинки
        m = payload["messages"][0]
        self.assertTrue(m["photo_already_analyzed"] and m["keep_recorded"])
        self.assertEqual((m["recorded"][0]["name"], m["recorded"][0]["grams"], m["recorded"][0]["measured_from_photo"]),
                         ("Плов", 280, True))
        self.assertNotIn("keep_recorded", payload["messages"][1])
        it = self.diary.entries_of_day(ME, D)[0].items[0]
        self.assertEqual((it.grams, it.mass_method), (280.0, "mound"))     # запись не менялась

    def test_frozen_even_if_model_returns_other_items(self):
        self.photo_msg()
        self.total_job()
        self.run_job({"messages": [{"id": 1, "items": [raw_item("Что-то другое", 999, how="estimated")]}]})
        (entry,) = self.diary.entries_of_day(ME, D)
        self.assertEqual((entry.items[0].name, entry.version), ("Плов", 1))

    def test_clarified_photo_entry_is_reviewed_and_measurement_kept(self):
        self.photo_msg()
        self.clarify_day()
        self.total_job()
        self.run_job({"messages": [{"id": 1, "items": [raw_item("Плов", 290, how="estimated")]}]})
        payload, _ = self.sent()
        self.assertNotIn("keep_recorded", payload["messages"][0])
        it = self.diary.entries_of_day(ME, D)[0].items[0]
        self.assertEqual((it.grams, it.mass_cv, it.mass_method), (280.0, 0.22, "mound"))

    def test_clarified_mass_change_is_not_overwritten(self):
        self.photo_msg()
        self.clarify_day("плова было 400 г")
        self.total_job()
        self.run_job({"messages": [{"id": 1, "items": [raw_item("Плов", 400, how="stated")]}]})
        it = self.diary.entries_of_day(ME, D)[0].items[0]
        self.assertEqual((it.grams, it.mass_how, it.mass_method), (400.0, "stated", None))
