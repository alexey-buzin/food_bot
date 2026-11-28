import asyncio
import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from aiogram.types import Update

from bot import app
from bot.archive import TOTALS_CSV, ArchiveWriter
from bot.diary import Diary, Item
from bot.outbox import Outbox
from bot.weight import Weights, parse, resolve_day
from bot.worker import Worker
from tests.helpers import ALT, ME, TempDb, make_config, message
from tests.test_worker import StubRunner


def ts(day, hour=8, minute=0):
    """Момент по UTC+3 → unix."""
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hour - 3, minute, tzinfo=timezone.utc).timestamp())


class ParseTest(unittest.TestCase):
    def test_weight_messages(self):
        for text, kg, back in (("вес 82,4", 82.4, 0), ("Вешу 82.4 кг", 82.4, 0), ("утром вес 82,4 кг", 82.4, 0),
                               ("вес: 82,4", 82.4, 0), ("вчера вес 83", 83, 1), ("позавчера вес 80", 80, 2),
                               ("Взвесился, 81.75", 81.75, 0), ("вес тела натощак 79", 79, 0)):
            with self.subTest(text=text):
                p = parse(text)
                self.assertIsNotNone(p)
                self.assertEqual((p.kg, p.days_back), (kg, back))

    def test_not_weight(self):
        for text in ("курица вес 150 г", "вес 82, творог 200", "гречка 150 г", "вес 5", "82,4", "вес",
                     "вес 82 и 83", "вчера и сегодня вес 82", "вес 82 кг 🍕", "сыр вес 82", None, ""):
            with self.subTest(text=text):
                self.assertIsNone(parse(text))


    def test_explicit_date(self):
        for text, kg, on in (("Вес 6 ноября 84.7", 84.7, (6, 11, None)), ("вес за 6 ноября 84,7", 84.7, (6, 11, None)),
                             ("06.11 вес 84.7", 84.7, (6, 11, None)), ("вес 6.11.2026 84,7 кг", 84.7, (6, 11, 2026)),
                             ("6-го ноября вес 95", 95, (6, 11, None)), ("вес 1 января 2026 года 90", 90, (1, 1, 2026))):
            with self.subTest(text=text):
                p = parse(text)
                self.assertIsNotNone(p)
                self.assertEqual((p.kg, p.on), (kg, on))
        p = parse("вес 30.5")                                   # вес, а не дата 30 мая
        self.assertEqual((p.kg, p.on), (30.5, None))
        for text in ("вчера вес 6 ноября 94", "вес 6 ноября", "вес 6 ноября 94 и 95", "вес 32 ноября 94"):
            with self.subTest(text=text):
                self.assertIsNone(parse(text))

    def test_resolve_day(self):
        self.assertEqual(resolve_day(parse("вес 6 ноября 84.7"), "2026-11-08"), "2026-11-06")
        self.assertEqual(resolve_day(parse("вес 30 декабря 84.7"), "2026-01-02"), "2025-12-30")   # прошлый год
        self.assertEqual(resolve_day(parse("вчера вес 94"), "2026-11-08"), "2026-11-07")
        self.assertIsNone(resolve_day(parse("вес 6.11.2027 94"), "2026-11-08"))                  # будущее
        self.assertIsNone(resolve_day(parse("вес 6.11.2024 94"), "2026-11-08"))                  # старше года
        self.assertIsNone(resolve_day(parse("вес 31.02 94"), "2026-11-08"))                      # нет такого дня


class WeightsTest(unittest.TestCase):
    def test_average_of_first_weighings_before_day(self):
        with TempDb() as db:
            w = Weights(db)
            w.add(ME, 1, "2026-10-05", ts("2026-10-05"), 90)        # 8 дней назад — вне окна
            w.add(ME, 2, "2026-10-10", ts("2026-10-10", 8), 83)
            w.add(ME, 3, "2026-10-10", ts("2026-10-10", 20), 84)    # не первое за день — не считается
            w.add(ME, 4, "2026-10-12", ts("2026-10-12"), 82)
            w.add(ALT, 5, "2026-10-12", ts("2026-10-12"), 60)       # чужой аккаунт
            w.add(ME, 6, "2026-10-13", ts("2026-10-13", 7), 81)     # сегодня — не считается
            avg, n = w.average_before(ME, "2026-10-13")
            self.assertEqual((avg, n), (82.5, 2))
            wid = w.add(ME, 7, "2026-10-13", ts("2026-10-13", 9), 82)
            text = w.result_text(ME, wid)
            self.assertIn("Вес 82,0 кг записан.", text)
            self.assertIn("Среднее за 7 дней до этого: 82,5 кг (дней с весом: 2). Разница: −0,5 кг.", text)
            self.assertNotIn("опечатка", text)

    def test_no_history_and_typo_hint(self):
        with TempDb() as db:
            w = Weights(db)
            first = w.add(ME, 1, "2026-10-12", ts("2026-10-12"), 82)
            self.assertIn("записей веса нет", w.result_text(ME, first))
            wid = w.add(ME, 2, "2026-10-13", ts("2026-10-13"), 28.0 + 60)
            self.assertIn("Сильно отличается от прошлого взвешивания (82,0 кг, 12.10)", w.result_text(ME, wid))


class IntakeWeightTest(unittest.TestCase):
    """Вес — без Claude: запись и ответ прямо при приёме."""

    def setUp(self):
        self._ctx = TempDb()
        self.db = self._ctx.__enter__()
        self.config = make_config()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def feed(self, *updates):
        async def go():
            bot, dp, outbox, _ = app.build(self.config, self.db)
            for i, upd in enumerate(updates):
                await dp.feed_update(bot, Update.model_validate({"update_id": i + 1, **upd}))
            await bot.session.close()
        asyncio.run(go())

    def texts(self):
        return [json.loads(r[0]).get("text") for r in self.db.conn.execute("SELECT payload FROM outbox ORDER BY id")]

    def weights(self, owner=ME):
        return [(r["local_date"], r["kg"]) for r in Weights(self.db).all(owner)]

    def jobs(self):
        return self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    def test_today_weight_recorded_without_claude(self):
        upd = {"message": message(ME, text="вес 82,4", message_id=10, date=ts("2026-10-13"))}
        self.feed(upd, upd)                                          # повторная доставка — одна запись
        self.assertEqual(self.weights(), [("2026-10-13", 82.4)])
        self.assertEqual(self.jobs(), 0)
        (text,) = self.texts()
        self.assertTrue(text.startswith("Вес 82,4 кг записан."))
        self.assertEqual(self.weights(ALT), [])                      # у другого аккаунта — ничего

    def test_food_with_word_weight_goes_to_claude(self):
        self.feed({"message": message(ME, text="курица вес 150 г", date=ts("2026-10-13"))})
        self.assertEqual((self.weights(), self.jobs()), ([], 1))

    def test_yesterday_needs_confirmation(self):
        self.feed({"message": message(ME, text="вчера вес 83", message_id=11, date=ts("2026-10-13"))})
        self.assertEqual(self.weights(), [])
        q = self.db.conn.execute("SELECT * FROM questions WHERE action = 'weight'").fetchone()
        self.assertIn("Записать вес 83,0 кг в этот день?", self.texts()[0])
        self.assertIn("(вчера)", self.texts()[0])
        # «Да» — кнопка → задача воркера (Claude не вызывается)
        self.db.add_incoming(job_type="confirm", job_payload={"question_id": q["id"], "yes": True}, chat_id=ME,
                             message_id=900, edit_date=ts("2026-10-13", 9), user_id=ME, sent_at=ts("2026-10-13", 9),
                             local_date="2026-10-13", kind="command", text="[кнопка]")
        runner = StubRunner()
        worker = Worker(self.db, Outbox(self.db, bot=None), runner, self.config)
        asyncio.run(worker.process(self.db.claim_job()))
        self.assertEqual(self.weights(), [("2026-10-12", 83.0)])
        self.assertEqual(runner.calls, [])
        self.assertIn("Вес 83,0 кг записан — 📅 12.10.2026 (вчера).", self.texts()[-1])

    def test_explicit_date_needs_confirmation(self):
        """08.11: «Вес 6 ноября 84.7» ушло в Claude как еда — «Не нашёл здесь еды»."""
        self.feed({"message": message(ME, text="Вес 6 ноября 84.7", message_id=11, date=ts("2026-11-08"))})
        self.assertEqual((self.weights(), self.jobs()), ([], 0))
        self.assertIn("📅 06.11.2026 (позавчера)", self.texts()[0])
        self.assertIn("Записать вес 84,7 кг в этот день?", self.texts()[0])

    def test_future_date_asks_day(self):
        self.feed({"message": message(ME, text="вес 6.11.2027 94", message_id=11, date=ts("2026-11-08"))})
        self.assertEqual((self.weights(), self.jobs()), ([], 0))
        self.assertTrue(self.texts()[0].startswith("Не понял день"))

    def test_edit_updates_then_removes(self):
        self.feed({"message": message(ME, text="вес 82,4", message_id=12, date=ts("2026-10-13"))},
                  {"edited_message": message(ME, text="вес 81,4", message_id=12, date=ts("2026-10-13"),
                                             edit_date=ts("2026-10-13", 8, 5))})
        self.assertEqual(self.weights(), [("2026-10-13", 81.4)])
        self.assertIn("Вес 81,4 кг исправлен.", self.texts()[-1])
        self.feed({"edited_message": message(ME, text="пока не взвешивался", message_id=12, date=ts("2026-10-13"),
                                             edit_date=ts("2026-10-13", 8, 10))})
        self.assertEqual(self.weights(), [])
        self.assertIn("запись веса удалена", self.texts()[-1])
        self.assertEqual(self.jobs(), 0)

    def test_food_message_edited_into_weight(self):
        self.feed({"message": message(ME, text="творог 200", message_id=13, date=ts("2026-10-13"))})
        inc = self.db.conn.execute("SELECT id FROM incoming").fetchone()[0]
        Diary(self.db).create_entry(ME, "2026-10-13", ts("2026-10-13"), [Item("Творог", 200, False, 240, 34, 10, 6)],
                                    incoming_id=inc)
        self.feed({"edited_message": message(ME, text="вес 80", message_id=13, date=ts("2026-10-13"),
                                             edit_date=ts("2026-10-13", 8, 1))})
        self.assertEqual(self.weights(), [("2026-10-13", 80.0)])
        self.assertIsNone(Diary(self.db).last_active_entry(ME))
        self.assertIn("Запись еды из этого сообщения удалена.", self.texts()[-1])

    def test_undo_reply_and_last(self):
        self.feed({"message": message(ME, text="вес 82", message_id=14, date=ts("2026-10-13"))})
        self.db.conn.execute("UPDATE outbox SET status = 'sent', sent_message_id = 500")
        self.feed({"message": message(ME, text="/undo", message_id=15, date=ts("2026-10-13", 9),
                                      reply_to_message=message(ME, text="Вес 82,0 кг записан.", message_id=500))})
        self.assertEqual(self.weights(), [])
        self.assertIn("Удалена запись веса (2026-10-13): 82,0 кг", self.texts()[-1])
        self.feed({"message": message(ME, text="вес 81", message_id=16, date=ts("2026-10-13", 10))},
                  {"message": message(ME, text="/undo", message_id=17, date=ts("2026-10-13", 11))})
        self.assertEqual(self.weights(), [])                         # последнее действие — вес: удалён он


class ArchiveWeightTest(unittest.TestCase):
    def test_files_in_own_folder_and_totals_column(self):
        with TempDb() as db, tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            w = Weights(db)
            w.add(ME, 1, "2026-10-12", ts("2026-10-12", 7, 40), 82.4)
            w.add(ME, 2, "2026-10-12", ts("2026-10-12", 21), 83.1)
            w.add(ALT, 3, "2026-10-12", ts("2026-10-12"), 61)
            Diary(db).create_entry(ME, "2026-10-11", ts("2026-10-11"), [Item("Гречка", 150, False, 165, 6, 2, 30)])
            ArchiveWriter(db, Diary(db), make_config(), base=base).flush()
            rows = list(csv.reader((base / "Тест Первый" / TOTALS_CSV).read_text(encoding="utf-8").splitlines()))
            self.assertEqual(rows[1], ["2026-10-11", "165", "6.0", "2.0", "30.0", "1", ""])
            self.assertEqual(rows[2], ["2026-10-12", "", "", "", "", "0", "82.4"])       # вес дня — первый
            mine = (base / "Тест Первый" / "вес.csv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(mine, ["date,time,weight_kg,day_weight", "2026-10-12,07:40,82.4,1",
                                    "2026-10-12,21:00,83.1,0"])
            self.assertIn("| 2026-10-12 | 07:40 | 82.4 | да |", (base / "Тест Первый" / "вес.md").read_text(
                encoding="utf-8"))
            self.assertIn("61", (base / "Тест Второй" / "вес.csv").read_text(encoding="utf-8"))
            self.assertNotIn("61", "\n".join(mine))


if __name__ == "__main__":
    unittest.main()
