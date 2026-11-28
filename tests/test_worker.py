import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from bot import paths
from bot.claude_runner import ClaudeError, ClaudeResult
from bot.db import now
from bot.diary import Diary
from bot.memory import Memory, per100_of
from bot.outbox import Outbox
from bot.worker import (MSG_EDIT_NOT_FOOD, MSG_FAILED, MSG_NEEDS_HUMAN, MSG_NOT_FOOD, MSG_PHOTO_FAILED,
                        PROBE_INTERVAL, Worker)
from tests.helpers import ME, TempDb, make_config

T = 1790063600  # 22.09.2026 10:53 по UTC+3


def raw_item(name="Гречка", grams=150, how="stated", source="category", per100=(110, 4, 1, 21), memory_id=None,
             lookup=False, query="", brand=None, ptype="other", cv=15, mbasis="as_eaten", nbasis="as_eaten",
             method="none", group="other", given=None, variant_guess=None):
    nutrition_extra = {} if given is None else {"given": list(given)}
    if variant_guess is not None:
        nutrition_extra["variant_guess"] = variant_guess
    return {"name": name, "brand": brand,
            "mass": {"grams": grams, "basis": mbasis, "how": how},
            "cooking": {"method": method, "group": group},
            "nutrition": {"source": source, "memory_id": memory_id,
                          "per100": dict(zip(("kcal", "protein", "fat", "carbs"), per100)),
                          "basis": nbasis, "product_type": ptype, "category_cv_pct": cv, **nutrition_extra},
            "lookup": {"needed": lookup, "query": query}}


def food(*items):
    return {"kind": "food", "items": list(items)}


def answer(kind, *items, target=None, answers=None, questions=(), interpretation="", day=None):
    return {"kind": kind, "items": list(items), "target_entry_id": target, "answers_question_id": answers,
            "questions": list(questions), "interpretation": interpretation, "target_date": day}


def found(kcal=121, protein=15, fat=5, carbs=3, domain="example.org"):
    return {"found": True, "product_name": "x", "per100": {"kcal": kcal, "protein": protein, "fat": fat, "carbs": carbs},
            "basis": "as_eaten", "source_domain": domain}


class StubRunner:
    """Вместо Claude: по очереди отдаёт заготовленные ответы или ошибки."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def run(self, prompt_file, schema, content, timeout, tools=(), settings_file=None, purpose="estimate"):
        self.calls.append({"content": content, "tools": tools, "purpose": purpose})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return ClaudeResult(outcome, 1000, 2)


class WorkerBase(unittest.TestCase):
    """Общие помощники тестов worker."""

    def setUp(self):
        self._db_ctx = TempDb()
        self.db = self._db_ctx.__enter__()
        self.outbox = Outbox(self.db, bot=None)
        self.diary = Diary(self.db)
        self.memory = Memory(self.db)
        self._tmp = tempfile.TemporaryDirectory()
        self.lookup_settings = Path(self._tmp.name) / "s.json"

    def tearDown(self):
        self._db_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def add_msg(self, message_id=1, text="гречка 150 г", kind="text", edit_date=0, **extra):
        fields = dict(chat_id=ME, message_id=message_id, user_id=ME, sent_at=T, local_date="2026-09-22",
                      kind=kind, text=text, edit_date=edit_date)
        fields.update(extra)
        return self.db.add_incoming(job_type="estimate", **fields)

    def worker(self, *outcomes):
        self.runner = StubRunner(*outcomes)
        w = Worker(self.db, self.outbox, self.runner, make_config())
        return w

    def step(self, worker):
        job = self.db.claim_job()
        self.assertIsNotNone(job, "нет готовой задачи")
        import bot.lookup
        orig = bot.lookup.write_settings
        bot.lookup.write_settings = lambda config: self.lookup_settings  # не пишем в runtime/ проекта
        try:
            asyncio.run(worker.process(job))
        finally:
            bot.lookup.write_settings = orig
        return job["id"]

    def job(self, job_id):
        return self.db.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def replies(self):
        return [json.loads(r[0]) for r in self.db.conn.execute(
            "SELECT payload FROM outbox WHERE method = 'sendMessage' ORDER BY id")]

    def texts(self):
        return [r["text"] for r in self.replies()]

    def press(self, question_id, yes=True, message_id=900):
        """Нажатие кнопки под вопросом (как делает intake.on_button)."""
        self.db.add_incoming(job_type="confirm", job_payload={"question_id": question_id, "yes": yes},
                             chat_id=ME, message_id=message_id, edit_date=now(), user_id=ME, sent_at=now(),
                             local_date="2026-09-22", kind="command", text="[кнопка]")

    def pending(self):
        return self.db.conn.execute("SELECT * FROM questions WHERE action IS NOT NULL ORDER BY id").fetchall()


class WorkerTest(WorkerBase):
    # --- основной путь ------------------------------------------------------

    def test_food_reply_format_and_entry(self):
        self.add_msg(text="гречка 150 г, котлета")
        w = self.worker(food(raw_item(), raw_item("Котлета", 100, "estimated", per100=(250, 15, 18, 8), cv=25)))
        self.step(w)
        (reply,) = self.replies()
        rich = reply["rich"]
        self.assertEqual(rich["before"][0], {"text": "415 ккал, 21 г белка", "bold": True})  # без даты и углеводов
        self.assertTrue(rich["before"][1]["text"].startswith("ДИ: "))
        self.assertEqual(rich["table"]["header"][0], "Продукт")
        self.assertEqual(rich["table"]["header"], ["Продукт", "Ккал", "Белок, г", "Масса, г"])
        self.assertEqual(rich["table"]["rows"][1], ["Котлета", "250", "15.0", "~100"])  # «~» — оценённая масса
        lines = reply["text"].split("\n")  # запасной обычный текст
        self.assertEqual(lines[0], "415 ккал, 21 г белка")
        self.assertNotIn("углевод", reply["text"])
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertAlmostEqual(sum(it.carbs_g for it in entry.items), 39.5)  # углеводы сохранены в базе
        self.assertIn("Накоплено с начала дня: 415 ккал, 21 г белка", reply["text"])
        self.assertNotIn("цел", reply["text"])  # сравнение с целью — только в итоге дня
        self.assertNotIn("?", reply["text"])  # в ответе на сообщение о еде — никаких вопросов
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[1].per100, (250, 15, 18, 8))
        self.assertEqual(entry.items[1].cv_content, 0.25)
        # текст пользователя ушёл в Claude внутри JSON, как данные
        payload = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(payload["text"], "гречка 150 г, котлета")
        self.assertEqual(self.runner.calls[0]["purpose"], "estimate")        # простое сообщение — низкое усилие

    def test_day_accumulates_and_groups(self):
        self.add_msg(1)
        self.add_msg(2, text="ещё гречки 100 г")
        w = self.worker(food(raw_item()), food(raw_item(grams=100)))
        self.step(w)
        self.step(w)
        second = self.texts()[1]
        self.assertIn("Накоплено с начала дня: 275 ккал", second)
        self.assertEqual(json.loads(self.runner.calls[1]["content"][0]["text"])["today_names"], ["Гречка"])

    def test_repeat_warning(self):
        self.add_msg(1, text="творог 138 г")
        self.add_msg(2, text="23.09 творог 138 г", sent_at=T + 12)   # тот же творог через 12 секунд
        self.add_msg(3, text="творог 200 г", sent_at=T + 60)         # другие граммы — не повтор
        w = self.worker(food(raw_item("Творог", 138)), food(raw_item("Творог", 138)), food(raw_item("Творог", 200)))
        for _ in range(3):
            self.step(w)
        first, second, third = self.replies()
        self.assertFalse(any("повтор" in p["text"] for p in first["rich"]["before"]))
        self.assertIn("Похоже на повтор записи от 10:53", second["rich"]["before"][0]["text"])
        self.assertIn("повтор", second["text"])            # и в запасном обычном тексте
        self.assertFalse(any("повтор" in p["text"] for p in third["rich"]["before"]))
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-22")), 3)  # записывается всё равно

    def test_not_food(self):
        self.add_msg(text="привет")
        self.step(self.worker({"kind": "not_food", "items": []}))
        self.assertEqual(self.texts(), [MSG_NOT_FOOD])
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])

    def test_edit_corrects_same_entry(self):
        self.add_msg(1, text="котлета")
        self.add_msg(1, text="котлета 200 г", edit_date=T + 60)
        w = self.worker(food(raw_item("Котлета", 100, "estimated", per100=(250, 15, 18, 8))),
                        food(raw_item("Котлета", 200, per100=(250, 15, 18, 8))))
        self.step(w)
        self.step(w)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((entry.version, entry.items[0].grams), (2, 200))
        self.assertEqual(self.replies()[1]["rich"]["before"][0], {"text": "Исправлено", "bold": True})
        self.assertTrue(self.texts()[1].startswith("Исправлено\n"))

    def test_edit_to_not_food_deletes(self):
        self.add_msg(1, text="котлета")
        self.add_msg(1, text="ой, это не мне", edit_date=T + 60)
        w = self.worker(food(raw_item("Котлета")), {"kind": "not_food", "items": []})
        self.step(w)
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])
        self.assertEqual(self.texts()[1], MSG_EDIT_NOT_FOOD)

    # --- неполные сообщения, уточнения, вопросы (правила 2026-09-23) -------------

    def reply_msg(self, message_id, text, reply_to_message_id, sent_at=None):
        return self.add_msg(message_id, text=text, reply_to_message_id=reply_to_message_id, sent_at=sent_at or T + 60)

    def test_incomplete_asks_and_answer_by_reply_records_original(self):
        self.add_msg(1, text="гречка")                                 # нет количества
        w = self.worker(answer("incomplete", questions=["Сколько примерно было гречки?"]),
                        answer("food", raw_item("Гречка", 200, "estimated"), answers=1,
                               interpretation="Понял так: гречки было около 200 г."))
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])  # запись не создана
        self.assertIn("Сколько примерно было гречки?", self.texts()[0])
        self.db.outbox_sent(1, 501)                                       # вопрос бота — сообщение 501
        self.reply_msg(2, "грамм 200", 501)
        self.step(w)
        sent = json.loads(self.runner.calls[1]["content"][0]["text"])
        self.assertEqual(sent["reply_to"]["type"], "question")
        self.assertEqual(sent["reply_to"]["original_text"], "гречка")
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.incoming_id, 1)                            # запись — от исходного сообщения
        self.assertEqual(self.replies()[1]["rich"]["before"][0]["text"], "Понял так: гречки было около 200 г.")
        self.assertIsNotNone(self.db.conn.execute("SELECT resolved_at FROM questions").fetchone()[0])

    def test_answer_without_reply_uses_open_question(self):
        self.add_msg(1, text="фото без подписи", kind="photo", photo_file_id="f", photo_status="failed")
        self.db.conn.execute("DELETE FROM jobs")
        self.add_msg(2, text="котлета")
        self.add_msg(3, text="примерно 150 г", sent_at=T + 30)
        w = self.worker(answer("incomplete", questions=["Сколько примерно было котлет?"]),
                        answer("food", raw_item("Котлета", 150, "estimated"), answers=1))
        self.step(w)
        self.step(w)
        sent = json.loads(self.runner.calls[1]["content"][0]["text"])
        self.assertEqual([q["question_id"] for q in sent["open_questions"]], [1])
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].grams, 150)

    def test_clarification_by_reply_corrects_target_with_interpretation(self):
        self.add_msg(1, text="Крупа маш 119г")
        w = self.worker(food(raw_item("Крупа маш", 119, per100=(347, 24, 1, 50))),
                        answer("clarification", raw_item("Крупа маш", 119, source="label", per100=(345, 24, 1, 50)),
                               target=1, interpretation="Понял так: 345 ккал/100 г — калорийность крупы маш из записи в 10:53."))
        self.step(w)
        self.db.outbox_sent(1, 601)
        self.reply_msg(2, "345ккал/100г", 1)                              # реплай на своё сообщение о еде
        self.step(w)
        sent = json.loads(self.runner.calls[1]["content"][0]["text"])
        self.assertEqual(sent["reply_to"]["type"], "food_entry")
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")          # новой записи нет
        self.assertEqual((entry.version, entry.items[0].per100[0], entry.items[0].nutrition_source), (2, 345, "label"))
        before = [p["text"] for p in self.replies()[1]["rich"]["before"]]
        self.assertEqual(before[0], "Исправлено")
        self.assertTrue(before[1].startswith("Понял так: 345 ккал/100 г"))

    # --- прошлый день: только после подтверждения -----------------------------

    NEXT = T + 86400  # 23.09 10:53 — «сегодня», когда вспоминают вчерашнее

    def today_msg(self, message_id, text, **extra):
        return self.add_msg(message_id, text=text, sent_at=self.NEXT, local_date="2026-09-23", **extra)

    def test_past_day_food_asks_then_yes_records_without_claude(self):
        self.today_msg(1, "вчера гречка 100 г")
        w = self.worker(answer("food", raw_item(grams=100), day="2026-09-22"))
        self.step(w)
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(sent["now"], {"date": "2026-09-23", "weekday": "среда", "time": "10:53"})
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])        # пока ничего не записано
        self.assertEqual(self.texts()[0].split("\n")[:3],
                         ["📅 22.09.2026 (вчера)", "Записать в этот день:", "• Гречка, 100 г — 110 ккал"])
        self.today_msg(2, "Да")
        self.step(w)
        self.assertEqual(len(self.runner.calls), 1)                              # «да» — без Claude
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].grams, 100)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-23"), [])
        before = self.replies()[1]["rich"]["before"]
        self.assertEqual(before[0], {"text": "📅 22.09.2026 (вчера)", "bold": True})  # первой строкой — дата
        self.assertIsNotNone(self.pending()[0]["resolved_at"])

    def test_past_day_no_cancels(self):
        self.today_msg(1, "вчера гречка 100 г")
        w = self.worker(answer("food", raw_item(grams=100), day="2026-09-22"))
        self.step(w)
        self.today_msg(2, "нет")
        self.step(w)
        self.assertEqual(self.texts()[1], "Отменено: ничего не записано.")
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])
        self.today_msg(3, "да")                                                  # предложение уже закрыто
        w.runner = self.runner  # следующий «да» пойдёт в Claude как обычное сообщение
        self.runner.outcomes.append({"kind": "not_food", "items": []})
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])

    def test_edit_of_past_message_needs_confirmation_by_reply(self):
        self.add_msg(1, text="котлета")
        self.add_msg(1, text="котлета 200 г", edit_date=self.NEXT)
        w = self.worker(food(raw_item("Котлета", 100, "estimated", per100=(250, 15, 18, 8))),
                        food(raw_item("Котлета", 200, per100=(250, 15, 18, 8))))
        self.step(w)
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22")[0].version, 1)  # правка ждёт «да»
        text = self.texts()[1]
        self.assertTrue(text.startswith("📅 22.09.2026 (вчера)\nИсправить запись от 10:53 на:\n• Котлета, 200 г"))
        self.db.outbox_sent(2, 702)
        self.add_msg(2, text="ок", sent_at=self.NEXT + 30, local_date="2026-09-23", reply_to_message_id=702)
        self.step(w)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((entry.version, entry.items[0].grams), (2, 200))
        before = [p["text"] for p in self.replies()[2]["rich"]["before"]]
        self.assertEqual(before[:2], ["📅 22.09.2026 (вчера)", "Исправлено"])

    def test_reply_clarification_of_past_entry_needs_confirmation(self):
        self.add_msg(1, text="Крупа маш 119г")
        w = self.worker(food(raw_item("Крупа маш", 119, per100=(347, 24, 1, 50))),
                        answer("clarification", raw_item("Крупа маш", 119, source="label", per100=(345, 24, 1, 50)),
                               target=1))
        self.step(w)
        self.db.outbox_sent(1, 601)
        self.today_msg(2, "345ккал/100г", reply_to_message_id=601)
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22")[0].version, 1)
        self.assertTrue(self.texts()[1].startswith("📅 22.09.2026 (вчера)\nИсправить запись от 10:53"))
        self.today_msg(3, "да")
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22")[0].items[0].per100[0], 345)

    def test_same_day_food_is_not_asked(self):
        self.add_msg(1, text="гречка 100 г")
        self.step(self.worker(answer("food", raw_item(grams=100), day="2026-09-22")))  # «вчера» = день сообщения
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-22")), 1)
        self.assertEqual(self.pending(), [])

    def test_day_older_than_a_year_is_not_proposed(self):
        self.today_msg(1, "гречка в сентябре 2025")
        self.step(self.worker(answer("food", raw_item(), day="2025-09-01")))
        self.assertTrue(self.texts()[0].startswith("Записать задним числом можно не раньше года назад"))
        self.assertEqual(self.pending(), [])

    def test_old_day_needs_two_confirmations(self):
        self.today_msg(1, "1 июня гречка 100 г")
        w = self.worker(answer("food", raw_item(grams=100), day="2026-06-01"))
        self.step(w)
        first = self.texts()[0]
        self.assertIn("⚠️ Это 114 дн. назад — понадобится подтвердить два раза.", first)
        self.today_msg(2, "да")
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-06-01"), [])        # после первого «да» — ещё нет
        second = self.texts()[1]
        self.assertIn("Точно записать в этот день?", second)
        self.assertIn("• Гречка, 100 г — 110 ккал", second)
        self.today_msg(3, "да")
        self.step(w)
        self.assertEqual(len(self.runner.calls), 1)                              # подтверждения — без Claude
        (entry,) = self.diary.entries_of_day(ME, "2026-06-01")
        self.assertEqual(entry.items[0].grams, 100)

    def test_old_day_no_on_second_step_cancels(self):
        self.today_msg(1, "1 июня гречка 100 г")
        w = self.worker(answer("food", raw_item(grams=100), day="2026-06-01"))
        self.step(w)
        self.today_msg(2, "да")
        self.step(w)
        self.today_msg(3, "нет")
        self.step(w)
        self.assertEqual(self.texts()[2], "Отменено: ничего не записано.")
        self.assertEqual(self.diary.entries_of_day(ME, "2026-06-01"), [])

    def test_week_old_day_needs_one_confirmation(self):
        self.today_msg(1, "16.09 гречка 100 г")                                  # ровно 7 дней назад
        w = self.worker(answer("food", raw_item(grams=100), day="2026-09-16"))
        self.step(w)
        self.assertNotIn("два раза", self.texts()[0])
        self.today_msg(2, "да")
        self.step(w)
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-16")), 1)

    def test_answer_to_question_is_recorded_as_cause_of_entry(self):
        self.add_msg(1, text="Покет пицца")
        w = self.worker(answer("incomplete", questions=["Сколько покет пицц вы съели?"]),
                        answer("food", raw_item("Покет пицца", 260), answers=1))
        self.step(w)
        self.db.outbox_sent(1, 601)
        self.reply_msg(2, "260г", 601)
        self.step(w)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        first = self.diary.revisions(ME, entry.id)[0]
        self.assertEqual(self.db.get_incoming(first["cause_incoming_id"])["text"], "260г")   # видно итогу дня
        self.assertEqual(entry.incoming_id, self.db.conn.execute(
            "SELECT id FROM incoming WHERE message_id = 1").fetchone()[0])                    # запись — у исходного

    def test_yesterday_entries_in_context_and_clarification_asks_first(self):
        """29.09: «Покет пицца была 260г» — уточнение вчерашней записи, а не новая еда на сегодня."""
        self.add_msg(1, text="Покет пицца")                                        # 22.09
        w = self.worker(food(raw_item("Покет пицца", 150, "estimated")),
                        answer("clarification", raw_item("Покет пицца", 260), target=1))
        self.step(w)
        self.today_msg(2, "Покет пицца была 260г")                                 # 23.09
        self.step(w)
        sent = json.loads(self.runner.calls[1]["content"][0]["text"])
        self.assertEqual([(e["entry_id"], e["day"]) for e in sent["recent_entries"]], [(1, "2026-09-22")])
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22")[0].items[0].grams, 150)   # до «да» — без изменений
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-23"), [])
        self.assertTrue(self.texts()[1].startswith("📅 22.09.2026 (вчера)\nИсправить запись от 10:53 на:\n• Покет пицца, 260 г"))
        (q,) = self.pending()
        self.press(q["id"])
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22")[0].items[0].grams, 260)
        rev = self.diary.revisions(ME, 1)[-1]                                      # причина — уточнение, а не «да»
        self.assertEqual(self.db.get_incoming(rev["cause_incoming_id"])["text"], "Покет пицца была 260г")

    def test_reply_moves_entry_to_yesterday_after_confirmation(self):
        """09.11: «Этот йогурт был вчера а не сегодня» — запись переносится во вчера (после «да»), а не «Исправлено»."""
        self.today_msg(1, "Йогурт 340г")                                            # 23.09
        yogurt = raw_item("Йогурт", 340, per100=(84, 3, 2.5, 13))
        w = self.worker(food(yogurt), answer("clarification", yogurt, target=1, day="2026-09-22",
                                             interpretation="Понял так: йогурт 340 г был вчера."))
        self.step(w)
        self.db.outbox_sent(1, 601)
        self.today_msg(2, "Этот йогурт был вчера а не сегодня", reply_to_message_id=601)
        self.step(w)
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-23")), 1)      # до «да» — на месте
        self.assertEqual(self.texts()[1].split("\n")[:4],
                         ["Перенести запись от 10:53 (23.09)", "из 📅 23.09.2026 (сегодня)",
                          "в 📅 22.09.2026 (вчера)?", "• Йогурт, 340 г — 286 ккал"])
        self.today_msg(3, "да")
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-23"), [])
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((entry.id, entry.items[0].grams), (1, 340))
        before = [p["text"] for p in self.replies()[2]["rich"]["before"]]
        self.assertEqual(before[:3], ["📅 22.09.2026 (вчера)", "Исправлено",
                                      "Запись перенесена сюда из дня 📅 23.09.2026 (сегодня)."])

    def test_move_from_yesterday_to_today(self):
        self.add_msg(1, text="Гречка 100 г")                                       # 22.09
        w = self.worker(food(raw_item(grams=100)),
                        answer("clarification", raw_item(grams=100), target=1, day="2026-09-23"))
        self.step(w)
        self.db.outbox_sent(1, 601)
        self.today_msg(2, "перенеси на сегодня", reply_to_message_id=601)
        self.step(w)
        self.assertTrue(self.texts()[1].startswith("Перенести запись от 10:53 (22.09)\nиз 📅 22.09.2026 (вчера)\n"
                                                   "в 📅 23.09.2026 (сегодня)?"))
        (q,) = self.pending()
        self.press(q["id"])
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-23")), 1)

    def test_move_no_keeps_entry(self):
        self.today_msg(1, "Гречка 100 г")
        w = self.worker(food(raw_item(grams=100)),
                        answer("clarification", raw_item(grams=100), target=1, day="2026-09-22"))
        self.step(w)
        self.db.outbox_sent(1, 601)
        self.today_msg(2, "это было вчера", reply_to_message_id=601)
        self.step(w)
        self.today_msg(3, "нет")
        self.step(w)
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-23")), 1)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])

    def test_move_from_old_day_needs_two_confirmations(self):
        self.add_msg(1, text="Гречка 100 г", sent_at=T - 10 * 86400, local_date="2026-09-12")
        w = self.worker(food(raw_item(grams=100)),
                        answer("clarification", raw_item(grams=100), target=1, day="2026-09-23"))
        self.step(w)
        self.db.outbox_sent(1, 601)
        self.today_msg(2, "перенеси на сегодня", reply_to_message_id=601)
        self.step(w)
        self.assertIn("понадобится подтвердить два раза", self.texts()[1])
        self.today_msg(3, "да")
        self.step(w)
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-12")), 1)      # после первого «да» — ещё нет
        self.today_msg(4, "да")
        self.step(w)
        self.assertEqual(len(self.diary.entries_of_day(ME, "2026-09-23")), 1)

    def test_clarification_with_unknown_target_becomes_question(self):
        self.add_msg(1, text="345ккал/100г")
        self.step(self.worker(answer("clarification", raw_item(), target=999)))  # чужой/выдуманный id
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])
        self.assertTrue(self.texts()[0].startswith("Уточните, пожалуйста"))

    def test_suspicious_but_possible_recorded_and_asked(self):
        self.add_msg(1, text="яблоко 2 кг")
        self.step(self.worker(answer("food", raw_item("Яблоко", 2000, per100=(52, 0.3, 0.2, 14)),
                                     questions=["Точно 2 кг яблок?"])))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].grams, 2000)                      # записано как написано
        after = [p["text"] for p in self.replies()[0]["rich"]["after"]]
        self.assertIn("❓ Точно 2 кг яблок? Если ошибка — ответьте на это сообщение.", after)
        q = self.db.conn.execute("SELECT entry_id FROM questions").fetchone()
        self.assertEqual(q[0], entry.id)

    def test_obvious_typo_over_3000_kcal_not_recorded_then_confirmed(self):
        self.add_msg(1, text="гречка 1500 г")
        w = self.worker(answer("food", raw_item("Гречка", 1500, per100=(313, 12, 3, 62))),   # 4695 ккал
                        answer("food", raw_item("Гречка", 1500, per100=(313, 12, 3, 62)), answers=1))
        self.step(w)
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])  # не записано
        self.assertIn("похоже на опечатку", self.texts()[0])
        self.assertEqual(self.db.conn.execute("SELECT incoming_id, entry_id FROM questions").fetchone()[:], (1, None))
        self.reply_msg(2, "да, правда 1500 г", 1)
        self.db.outbox_sent(1, 701)
        self.step(w)                                                     # подтверждено ответом — записывается
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].grams, 1500)

    def test_impossible_label_not_saved_to_memory(self):
        self.add_msg(1, text="батончик 50 г 3450ккал/100г")
        self.step(self.worker(answer("food", raw_item("Батончик", 50, source="label", per100=(950.5, 5, 30, 50)))))
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22"), [])
        self.assertEqual(self.memory.all(ME), [])                         # мусор в память не попал
        self.assertIn("так не бывает", self.texts()[0])

    def test_weight_not_in_name(self):
        self.add_msg(1, text="Йогурт чудо 680г")
        self.step(self.worker(food(raw_item("Чудо йогурт 680 г", 680))))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].name, "Чудо йогурт")

    # --- память и этикетка ----------------------------------------------------

    def test_label_saved_to_memory_then_used_from_db(self):
        self.add_msg(1, text="творог Простоквашино 5%: 121 ккал, Б 16, Ж 5, У 3 — съел 180 г")
        self.add_msg(2, text="творог простоквашино 200 г")
        w = self.worker(
            food(raw_item("Творог 5%", 180, source="label", per100=(121, 16, 5, 3), brand="Простоквашино", ptype="dairy")),
            # Второй раз Claude ссылается на память, но пишет в per100 неверные числа — они должны быть проигнорированы.
            food(raw_item("Творог 5%", 200, source="memory", memory_id=1, per100=(999, 1, 1, 1))))
        self.step(w)
        (product,) = self.memory.all(ME)
        self.assertEqual((product["name"], product["source"], product["per100_kcal"]), ("Творог 5%", "label", 121))
        self.assertEqual(self.runner.calls[0]["purpose"], "estimate_label")  # этикетка — обычное усилие
        self.step(w)
        candidates = json.loads(self.runner.calls[1]["content"][0]["text"])["memory_candidates"]
        self.assertEqual([c["id"] for c in candidates], [1])
        entries = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entries[1].items[0].per100, (121, 16, 5, 3))   # из базы, а не 999 от Claude
        self.assertEqual(entries[1].items[0].nutrition_source, "memory")
        self.assertEqual(entries[1].items[0].cv_content, 0.065)          # CV этикетки молочного
        self.assertEqual(self.memory.all(ME)[0]["uses"], 1)

    def label_case(self):
        self.memory.upsert(ME, "Творог 5%", None, (121, 16, 5, 3), "as_eaten", "label", "dairy")
        self.add_msg(1, text="творог 5% 200 г, 130 ккал/100г")          # продукт уже в памяти, но цифры другие
        w = self.worker(food(raw_item("Творог 5%", 200, source="label", per100=(130, 16, 5, 3), ptype="dairy")))
        self.step(w)
        return w

    def edits(self):
        return [json.loads(r[0])["text"] for r in self.db.conn.execute(
            "SELECT payload FROM outbox WHERE method = 'editMessageText' ORDER BY id")]

    def test_label_differs_from_memory_numbers_correct_then_update(self):
        w = self.label_case()
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((entry.items[0].per100[0], entry.items[0].nutrition_source), (130, "label"))  # как написано
        self.assertEqual(self.memory.all(ME)[0]["per100_kcal"], 121)
        self.assertEqual(self.runner.calls[0]["purpose"], "estimate_label")
        question = self.replies()[1]
        self.assertEqual(question["text"].split("\n")[:3], [
            "В памяти у «Творог 5%»: 121 ккал, Б 16.0, Ж 5.0, У 3.0 на 100 г",
            "Вы написали: 130 ккал, Б 16.0, Ж 5.0, У 3.0 на 100 г",
            "Записано как вы написали. Это опечатка?"])
        (q,) = self.pending()
        self.assertEqual(question["buttons"], [["Опечатка", f"c:{q['id']}:y"], ["Цифры верные", f"c:{q['id']}:n"]])
        self.press(q["id"], yes=False)                                   # цифры верные → шаг 2
        self.step(w)
        self.assertTrue(self.edits()[0].endswith("→ Цифры верные"))
        self.assertTrue(self.texts()[2].startswith("Изменить в памяти:\nТворог 5%"))
        self.assertEqual(self.memory.all(ME)[0]["per100_kcal"], 121)     # всё ещё без изменений
        q2 = self.pending()[1]
        self.press(q2["id"], message_id=901)
        self.step(w)
        self.assertEqual(self.memory.all(ME)[0]["per100_kcal"], 130)
        self.assertTrue(self.texts()[3].startswith("Память обновлена: Творог 5%"))
        self.press(q2["id"], message_id=902)                             # повторное нажатие — ничего
        self.step(w)
        self.assertEqual(len(self.texts()), 4)

    def test_label_differs_typo_recounts_entry_from_memory(self):
        w = self.label_case()
        (q,) = self.pending()
        self.add_msg(2, text="да", sent_at=T + 60)                       # текстом: «да» — опечатка
        self.step(w)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        it = entry.items[0]
        self.assertEqual((entry.version, it.per100[0], it.nutrition_source, round(it.kcal)), (2, 121, "memory", 242))
        self.assertEqual(self.memory.all(ME)[0]["per100_kcal"], 121)
        before = [p["text"] for p in self.replies()[2]["rich"]["before"]]
        self.assertEqual(before[:2], ["Исправлено", "Опечатка исправлена: «Творог 5%» посчитан по данным из памяти."])
        self.assertTrue(self.edits()[0].endswith("→ Опечатка"))
        self.assertEqual(len(self.pending()), 1)                         # вопроса про память нет

    def test_unknown_memory_id_treated_as_category(self):
        self.add_msg(text="гречка")
        self.step(self.worker(food(raw_item(source="memory", memory_id=777))))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].nutrition_source, "category")

    # --- поиск ----------------------------------------------------------------

    def test_lookup_found_saved_and_cached(self):
        self.add_msg(1, text="творог Простоквашино 5% 180 г")
        self.add_msg(2, text="опять тот творог 100 г")
        q = "Простоквашино творог 5%"
        w = self.worker(food(raw_item("Творог 5%", 180, per100=(120, 16, 5, 3), lookup=True, query=q, ptype="dairy")),
                        found(),
                        food(raw_item("Творог 5%", 100, per100=(120, 16, 5, 3), lookup=True, query=q, ptype="dairy")))
        self.step(w)
        self.assertEqual(self.runner.calls[1]["tools"], ("WebSearch", "WebFetch"))
        lookup_request = json.loads(self.runner.calls[1]["content"][0]["text"])
        self.assertEqual(set(lookup_request), {"query", "brand", "preferred_store"})  # только запрос, без текста сообщения
        (product,) = self.memory.all(ME)
        self.assertEqual((product["source"], product["source_domain"], product["per100_kcal"]), ("web", "example.org", 121))
        # Поиск не молчаливый: в ответе сказано, что цифры из интернета и с какого сайта.
        before = [b["text"] for b in self.replies()[0]["rich"]["before"]]
        self.assertTrue(any("найдены в интернете (example.org)" in s for s in before), before)
        self.step(w)  # второй раз поиск не нужен — берётся из кэша
        self.assertEqual(len(self.runner.calls), 3)
        items = [e.items[0] for e in self.diary.entries_of_day(ME, "2026-09-22")]
        # Второй раз продукт уже в памяти — память в приоритете (те же числа, та же погрешность, без поиска).
        self.assertEqual([it.nutrition_source for it in items], ["web", "memory"])
        self.assertEqual([it.product_id for it in items], [product["id"]] * 2)
        self.assertEqual([it.cv_content for it in items], [0.065, 0.065])

    def test_lookup_rejected_falls_back_to_category(self):
        self.add_msg(text="батончик Х")
        w = self.worker(food(raw_item("Батончик", 50, per100=(450, 6, 20, 60), lookup=True, query="Х батончик",
                                      ptype="snack")),
                        found(kcal=0, protein=0, fat=0, carbs=0))  # подброшенные «0 ккал»
        self.step(w)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((entry.items[0].nutrition_source, entry.items[0].per100[0]), ("category", 450))
        self.assertEqual(self.memory.all(ME), [])
        self.assertIsNotNone(self.memory.cached_lookup(ME, "Х батончик"))  # неудача запомнена

    def test_lookup_rate_limit_pauses_job(self):
        self.add_msg(text="батончик Х")
        w = self.worker(food(raw_item("Батончик", 50, lookup=True, query="Х")), ClaudeError("rate_limit", "x", None))
        job_id = self.step(w)
        self.assertEqual(self.job(job_id)["status"], "pending")
        self.assertGreater(w.pause_until(), now())

    # --- ошибки (как на этапе 1) -------------------------------------------------

    def test_rate_limit_single_notification_and_resume(self):
        self.add_msg(1)
        self.add_msg(2)
        reset = now() + 600
        w = self.worker(ClaudeError("rate_limit", "x", reset), ClaudeError("rate_limit", "x", reset),
                        food(raw_item()), food(raw_item()))
        first = self.step(w)
        self.assertEqual(self.job(first)["attempts"], 0)
        self.assertEqual(w.pause_until(), reset + 60)       # близкий сброс — ждём его
        self.db.conn.execute("UPDATE jobs SET next_attempt_at = 0")
        self.db.set_state("pause_until", "0")
        self.step(w)
        self.assertEqual(sum("Лимит" in t for t in self.texts()), 1)
        self.db.conn.execute("UPDATE jobs SET next_attempt_at = 0")
        self.step(w)
        self.step(w)
        self.assertEqual(self.db.get_state("pause_episode"), "")
        self.assertEqual([r[0] for r in self.db.conn.execute("SELECT status FROM jobs")], ["done", "done"])

    def test_rate_limit_unknown_reset_probes(self):
        self.add_msg()
        w = self.worker(ClaudeError("rate_limit", "x", None))
        self.step(w)
        self.assertAlmostEqual(w.pause_until(), now() + PROBE_INTERVAL, delta=5)

    def test_far_or_wrong_reset_is_only_a_hint(self):
        """Время сброса — подсказка: пауза не длиннее PROBE_INTERVAL; далёкое или прошедшее время не принимается."""
        generic = "Лимит Claude исчерпан. Сообщения принимаю и сохраняю, обработаю, когда лимит восстановится."
        for offset, wait_hint in ((20 * 3600, False), (5 * 3600, True), (600, True), (-100, False)):
            self.db.conn.execute("DELETE FROM jobs")
            self.db.conn.execute("DELETE FROM outbox")
            self.db.conn.execute("DELETE FROM incoming")
            self.db.set_state("pause_episode", "")
            self.add_msg()
            w = self.worker(ClaudeError("rate_limit", "hit your session limit", now() + offset))
            self.step(w)
            # пауза никогда не длиннее пробы или близкого сброса
            self.assertAlmostEqual(w.pause_until(), now() + min(offset + 60, PROBE_INTERVAL) if wait_hint
                                   else now() + PROBE_INTERVAL, delta=5, msg=str(offset))
            if wait_hint:                                               # правдоподобное время — в сообщении
                self.assertIn("обработаю после", self.texts()[0])
            else:                                                       # далёкое или прошедшее — без времени
                self.assertEqual(self.texts()[0], generic)

    def test_network_retry_silent(self):
        self.add_msg()
        job_id = self.step(self.worker(ClaudeError("network")))
        self.assertEqual((self.job(job_id)["status"], self.job(job_id)["attempts"]), ("pending", 1))
        self.assertEqual(self.texts(), [])

    def test_invalid_output_gives_up_after_three(self):
        self.add_msg()
        w = self.worker(*[ClaudeError("invalid_output")] * 3)
        for _ in range(3):
            self.db.conn.execute("UPDATE jobs SET next_attempt_at = 0")
            job_id = self.step(w)
        self.assertEqual(self.job(job_id)["status"], "failed")
        self.assertEqual(self.texts(), [MSG_FAILED])

    def test_bad_item_is_invalid_output(self):
        self.add_msg()
        self.step(self.worker(food(raw_item(per100=(-5, 1, 1, 1)))))  # отрицательные ккал — не по правилам
        self.assertEqual(self.texts(), [])  # повтор позже, без ответа

    def test_auth_pause(self):
        self.add_msg()
        w = self.worker(ClaudeError("auth"))
        self.step(w)
        self.assertEqual(self.texts(), [MSG_NEEDS_HUMAN])

    def test_photo_sent_as_image(self):
        with tempfile.TemporaryDirectory() as base:
            rel = "по дням/2026-09-22/фото/12-53-20_1.jpg"
            img = paths.archive_path("Тест Первый", rel, base=Path(base))
            img.parent.mkdir(parents=True)
            img.write_bytes(b"\xff\xd8fakejpeg")
            self.add_msg(kind="photo", photo_file_id="f", photo_status="pending", text="обед")
            self.assertIsNone(self.db.claim_job())  # фото ещё не скачано
            self.db.photo_done(1, rel)
            w = self.worker(food(raw_item()))
            w.archive_base = Path(base)
            self.step(w)
            blocks = self.runner.calls[0]["content"]
            self.assertEqual(blocks[1]["type"], "image")

    def _label_photo(self, base: str, message_id: int = 1, text: str = "") -> None:
        rel = f"по дням/2026-09-22/фото/12-53-20_{message_id}.jpg"
        img = paths.archive_path("Тест Первый", rel, base=Path(base))
        img.parent.mkdir(parents=True, exist_ok=True)
        img.write_bytes(b"\xff\xd8label")
        inc = self.add_msg(message_id, kind="photo", photo_file_id="f", photo_status="pending", text=text)
        self.db.photo_done(inc, rel)

    def test_answer_to_photo_question_resends_photo(self):
        # Этикетка без подписи → вопрос; ответ «целиком» реплаем — Claude снова видит фото (а не ищет в интернете).
        with tempfile.TemporaryDirectory() as base:
            self._label_photo(base)
            w = self.worker(answer("incomplete", questions=["Покет-пицца чоризо барбекю — съели целиком?"]),
                            answer("food", raw_item("Покет-пицца", 200, source="label", per100=(317.5, 11.6, 13.2, 38)),
                                   answers=1))
            w.archive_base = Path(base)
            self.step(w)
            self.db.outbox_sent(1, 501)
            self.reply_msg(2, "Целиком", 501)
            self.step(w)
            blocks = self.runner.calls[1]["content"]
            self.assertEqual([b["type"] for b in blocks], ["text", "image"])
            self.assertEqual(blocks[1]["source"]["data"], "/9hsYWJlbA==")           # то самое фото
            self.assertTrue(json.loads(blocks[0]["text"])["reply_to"]["photo_attached"])
            self.assertEqual(self.runner.calls[1]["purpose"], "estimate_label")

    def test_answer_without_reply_to_photo_question_resends_photo(self):
        with tempfile.TemporaryDirectory() as base:
            self._label_photo(base)
            w = self.worker(answer("incomplete", questions=["Что на фото и сколько съели?"]),
                            answer("food", raw_item("Покет-пицца", 200), answers=1))
            w.archive_base = Path(base)
            self.step(w)
            self.add_msg(2, text="покет пицца целиком", sent_at=T + 30)
            self.step(w)
            blocks = self.runner.calls[1]["content"]
            self.assertEqual(blocks[1]["type"], "image")
            sent = json.loads(blocks[0]["text"])
            self.assertTrue(sent["open_questions"][0]["photo_attached"])

    def test_answer_to_text_question_has_no_photo(self):
        self.add_msg(1, text="гречка")
        w = self.worker(answer("incomplete", questions=["Сколько?"]), answer("food", raw_item(), answers=1))
        self.step(w)
        self.db.outbox_sent(1, 501)
        self.reply_msg(2, "200 г", 501)
        self.step(w)
        blocks = self.runner.calls[1]["content"]
        self.assertEqual([b["type"] for b in blocks], ["text"])
        self.assertNotIn("photo_attached", json.loads(blocks[0]["text"])["reply_to"])

    def test_button_press_goes_before_waiting_messages(self):
        # 12.11: «Нет» ждало полторы минуты за разбором фото. Кнопки — раньше сообщений, которым нужен Claude.
        self.add_msg(1, text="гречка 150 г")
        self.add_msg(2, text="творог 200 г")
        self.press(1, yes=False)
        self.assertEqual(self.db.claim_job()["type"], "confirm")
        self.assertEqual(self.db.claim_job()["incoming_id"], 1)

    def test_button_applied_at_once_without_queue(self):
        # Нажатие применяется прямо из обработчика кнопки (Worker.press_now), без Claude и без очереди.
        from types import SimpleNamespace
        from bot import intake
        self.today_msg(1, "вчера гречка 100 г")
        w = self.worker(answer("food", raw_item(grams=100), day="2026-09-22"))
        self.step(w)
        qid = self.pending()[0]["id"]
        self.add_msg(2, text="творог 200 г", sent_at=T + 30)                    # сообщение ждёт Claude в очереди

        class FakeOutbox:
            async def answer_callback(self, cid, text=None):
                pass
        cb = SimpleNamespace(id="cb", data=f"c:{qid}:y", from_user=SimpleNamespace(id=ME),
                             message=SimpleNamespace(chat=SimpleNamespace(id=ME), message_id=50))
        asyncio.run(intake.on_button(cb, self.db, FakeOutbox(), make_config(), press_now=w.press_now))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")                   # записано сразу
        self.assertEqual(entry.items[0].grams, 100)
        self.assertEqual(len(self.runner.calls), 1)                              # без Claude
        self.assertEqual(self.db.claim_job()["type"], "estimate")               # в очереди — только сообщение

    def test_answers_to_photo_saved(self):
        with tempfile.TemporaryDirectory() as base:
            self._label_photo(base, text="съел всю упаковку")
            self._label_photo(base, message_id=2, text="и эту")
            self.add_msg(3, text="гречка 150 г")
            label = raw_item("Покет-пицца", 200, source="label", per100=(317.5, 11.6, 13.2, 38))
            w = self.worker(food(label), ClaudeError("invalid_output", "не по схеме"), food(raw_item()))
            w.archive_base = Path(base)
            self.step(w)
            self.step(w)
            self.step(w)
            rows = self.db.conn.execute("SELECT * FROM claude_answers ORDER BY id").fetchall()
            self.assertEqual([(r["incoming_id"], r["purpose"], r["engine"]) for r in rows],
                             [(1, "estimate_label", "claude"), (2, "estimate_label", "claude")])  # текст — нет
            self.assertEqual(json.loads(rows[0]["answer"])["items"][0]["nutrition"]["per100"]["kcal"], 317.5)
            self.assertIsNone(rows[1]["answer"])                                 # ошибка — тоже сохраняется
            self.assertIn("invalid_output", rows[1]["error"])

    def test_photo_missing_or_failed(self):
        self.add_msg(1, kind="photo", photo_file_id="f", photo_status="pending")
        self.db.photo_done(1, "по дням/2026-09-22/фото/нет.jpg")
        self.add_msg(2, kind="photo", photo_file_id="g", photo_status="pending")
        self.db.photo_retry(2, 0, failed=True)
        w = self.worker()
        self.step(w)
        self.step(w)
        self.assertEqual(self.texts(), [MSG_PHOTO_FAILED, MSG_PHOTO_FAILED])

    def test_recovery_and_budget(self):
        self.add_msg()
        self.db.claim_job()
        self.assertEqual(self.db.reset_processing(), 1)
        w = self.worker()
        ts = now()
        for i in range(30):
            self.db.conn.execute("INSERT INTO claude_calls (ts) VALUES (?)", (ts - 3500 + i,))
        self.assertGreater(w.budget_wait(), 0)


if __name__ == "__main__":
    unittest.main()


def mem_edit(op="update", pid=1, name="Зерновой творог", brand="Простоквашино",
             full="Рассыпчатый зерновой творог Простоквашино 5%", kcal=None, p=16, f=5, c=3, default=True):
    return {"kind": "memory_edit", "items": [], "target_entry_id": None, "answers_question_id": None,
            "questions": [], "interpretation": "", "target_date": None,
            "memory_edit": {"op": op, "product_id": pid, "name": name, "brand": brand, "full_name": full,
                            "per100": {"kcal": kcal, "protein": p, "fat": f, "carbs": c}, "basis": "as_eaten",
                            "product_type": "dairy", "set_default": default}}


class MemoryEditTest(WorkerBase):
    """Изменение памяти словами: предложение → «да» → изменение (и откат)."""

    def setUp(self):
        super().setUp()
        self.pid = self.memory.upsert(ME, "Зерновой творог", None, (121, 18, 0.6, 3), "as_eaten", "label", "dairy")

    def test_update_asks_then_yes_applies_and_can_be_undone(self):
        self.add_msg(1, text="у зернового творога Б 16 Ж 5 У 3, это рассыпчатый Простоквашино 5%, исправь в памяти")
        w = self.worker(mem_edit())
        self.step(w)
        self.assertEqual(self.memory.get(ME, self.pid)["per100_protein"], 18)   # до «да» — без изменений
        self.assertEqual(self.texts()[0].split("\n")[:5], [
            "Изменить в памяти:",
            "Зерновой творог (Рассыпчатый зерновой творог Простоквашино 5%) — основной",
            "было название: Зерновой творог",
            "было: 121 ккал, Б 18.0, Ж 0.6, У 3.0 на 100 г",
            "станет: 121 ккал, Б 16.0, Ж 5.0, У 3.0 на 100 г"])                 # ккал — по Б/Ж/У
        self.add_msg(2, text="да", sent_at=T + 60)
        self.step(w)
        self.assertEqual(len(self.runner.calls), 1)
        row = self.memory.get(ME, self.pid)
        self.assertEqual((row["per100_protein"], row["per100_fat"], row["brand"], row["is_default"]),
                         (16, 5, "Простоквашино", 1))
        self.assertTrue(self.texts()[1].startswith("Память обновлена: Зерновой творог (Рассыпчатый"))
        change = self.memory.last_change(ME)
        self.memory.undo(ME, change["id"])
        row = self.memory.get(ME, self.pid)
        self.assertEqual((row["per100_protein"], row["brand"], row["is_default"]), (18, None, 0))
        self.assertEqual(self.memory.undoable(self.memory.change(ME, change["id"])),
                         "Это изменение памяти уже откачено.")

    def test_no_cancels(self):
        self.add_msg(1, text="исправь в памяти зерновой творог: Б 16")
        w = self.worker(mem_edit())
        self.step(w)
        (q,) = self.pending()
        self.press(q["id"], yes=False)
        self.step(w)
        self.assertEqual(self.texts()[1], "Отменено: память не изменена.")
        self.assertEqual(self.memory.get(ME, self.pid)["per100_protein"], 18)

    def test_unknown_product_is_asked(self):
        self.add_msg(1, text="исправь в памяти творог")
        self.step(self.worker(mem_edit(pid=999)))
        self.assertTrue(self.texts()[0].startswith("Какой продукт в памяти вы имеете в виду?"))
        self.assertEqual(self.pending(), [])

    def test_inconsistent_numbers_are_asked(self):
        self.add_msg(1, text="в памяти творог 300 ккал")
        self.step(self.worker(mem_edit(kcal=300)))
        self.assertTrue(self.texts()[0].startswith("Калорийность 300 ккал не сходится с Б/Ж/У"))

    def test_add_variant_and_switch_default(self):
        self.memory.apply(ME, {"op": "update", "product_id": self.pid, "name": "Зерновой творог", "brand": None,
                               "full_name": "Простоквашино 5%", "per100": [121, 16, 5, 3], "set_default": True})
        self.add_msg(1, text="запомни зерновой творог Савушкин 2%: Б 17 Ж 2 У 3, теперь он мой обычный")
        w = self.worker(mem_edit(op="add", pid=None, brand="Савушкин", full="Савушкин 2%", p=17, f=2, c=3))
        self.step(w)
        self.assertTrue(self.texts()[0].startswith("Добавить в память:\nЗерновой творог (Савушкин 2%) — основной"))
        self.add_msg(2, text="да", sent_at=T + 60)
        self.step(w)
        rows = {r["full_name"]: r["is_default"] for r in self.memory.all(ME)}
        self.assertEqual(rows, {"Простоквашино 5%": 0, "Савушкин 2%": 1})     # основной — один
        self.assertEqual([r["full_name"] for r in self.memory.all(ME)], ["Савушкин 2%", "Простоквашино 5%"])
        self.memory.undo(ME, self.memory.last_change(ME)["id"])                # откат добавления
        self.assertEqual({r["full_name"]: r["is_default"] for r in self.memory.all(ME)}, {"Простоквашино 5%": 1})

    def test_delete_asks_and_undo_restores(self):
        self.add_msg(1, text="удали из памяти зерновой творог")
        w = self.worker(mem_edit(op="delete", p=None, f=None, c=None, default=False))
        self.step(w)
        self.assertTrue(self.texts()[0].startswith("Удалить из памяти:\nЗерновой творог"))
        (q,) = self.pending()
        self.press(q["id"])
        self.step(w)
        self.assertEqual(self.memory.all(ME), [])
        self.assertTrue(self.texts()[1].startswith("Удалено из памяти: Зерновой творог"))
        self.memory.undo(ME, self.memory.last_change(ME)["id"])
        self.assertEqual(self.memory.get(ME, self.pid)["per100_protein"], 18)   # вернулся с тем же id

    def test_reply_to_memory_list_is_visible_to_claude(self):
        self.db.enqueue(ME, "sendMessage", {"text": "1. Зерновой творог — 121 ккал"}, "memory:1")
        self.db.outbox_sent(1, 555)
        self.add_msg(1, text="исправь в памяти: Б 16", reply_to_message_id=555)
        self.step(self.worker(mem_edit()))
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(sent["reply_to"], {"type": "bot_message", "text": "1. Зерновой творог — 121 ккал"})
        self.assertEqual(sent["memory_candidates"][0]["id"], self.pid)

    def test_undo_proposal_applied_by_button(self):
        from bot import confirm
        self.memory.apply(ME, {"op": "update", "product_id": self.pid, "name": "Зерновой творог", "brand": None,
                               "full_name": None, "per100": [121, 16, 5, 3], "set_default": True})
        inc = self.add_msg(1, text="/undo", kind="command")
        qid = confirm.propose(self.db, self.outbox, ME, inc, "memory_undo", "Откатить?", ME, "undo:1", None,
                              proposal={"change_id": self.memory.last_change(ME)["id"]})
        self.db.conn.execute("DELETE FROM jobs")  # у /undo задачи нет — только нажатие
        self.press(qid)
        self.step(self.worker())
        self.assertEqual(self.texts()[-1], "Изменение памяти откачено.")
        row = self.memory.get(ME, self.pid)
        self.assertEqual((row["per100_protein"], row["is_default"]), (18, 0))
        self.assertIsNone(self.memory.last_change(ME))                    # откатывать больше нечего

    def test_old_change_cannot_be_undone(self):
        self.memory.apply(ME, {"op": "update", "product_id": self.pid, "name": "Зерновой творог", "brand": None,
                               "full_name": None, "per100": [121, 16, 5, 3], "set_default": False})
        self.db.conn.execute("UPDATE memory_changes SET created_at = created_at - 8 * 86400")
        self.assertEqual(self.memory.undoable(self.memory.last_change(ME)),
                         "Изменения памяти откатываются только за последние 7 дней.")

    def test_web_overwrites_web_but_label_stays(self):
        pid = self.memory.upsert(ME, "Кефир", "Б", (40, 3, 1, 4), "as_eaten", "web", "dairy", "a.org")
        self.memory.upsert(ME, "Кефир", "Б", (50, 3, 2, 4), "as_eaten", "web", "dairy", "b.org")
        self.assertEqual(self.memory.get(ME, pid)["per100_kcal"], 50)          # поддержка авто-продукта
        self.memory.upsert(ME, "Зерновой творог", None, (200, 1, 1, 1), "as_eaten", "label", "dairy")
        self.assertEqual(self.memory.get(ME, self.pid)["per100_kcal"], 121)    # этикетка молча не перезаписывает


class ButtonTest(unittest.TestCase):
    def test_callback_data_strict(self):
        from bot.confirm import parse_callback
        self.assertEqual(parse_callback("c:5:y"), (5, True))
        self.assertEqual(parse_callback("c:12:n"), (12, False))
        for bad in (None, "", "c:5:x", "c:-1:y", "c:5:y ", "x:5:y", "c:" + "9" * 13 + ":y"):
            self.assertIsNone(parse_callback(bad))

    def test_button_of_other_or_closed_question_is_ignored(self):
        from types import SimpleNamespace
        from bot import intake

        class FakeOutbox:
            def __init__(self):
                self.answers = []

            async def answer_callback(self, cid, text=None):
                self.answers.append((cid, text))

        with TempDb() as db:
            base = dict(chat_id=ME, user_id=ME, sent_at=T, local_date="2026-09-22", kind="text", text="x")
            inc = db.add_incoming(message_id=1, **base)
            qid = db.conn.execute("INSERT INTO questions (owner_id, incoming_id, texts, created_at, action, proposal)"
                                  " VALUES (?, ?, '[]', ?, 'memory', '{}')", (ME, inc, now())).lastrowid
            fake = FakeOutbox()

            def press(data, user=ME):
                cb = SimpleNamespace(id="cb", data=data, from_user=SimpleNamespace(id=user),
                                     message=SimpleNamespace(chat=SimpleNamespace(id=ME), message_id=50))
                asyncio.run(intake.on_button(cb, db, fake, make_config()))

            def jobs():
                return db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type = 'confirm'").fetchone()[0]

            press(f"c:{qid}:y", user=222)                                    # чужой вопрос
            press("мусор")
            self.assertEqual(jobs(), 0)
            self.assertEqual(fake.answers, [("cb", "Уже обработано")] * 2)
            press(f"c:{qid}:y")
            self.assertEqual(jobs(), 1)
            self.assertEqual(fake.answers[-1], ("cb", intake.PRESS_ACCEPTED))       # ответ на нажатие сразу
            press(f"c:{qid}:n")                                              # повтор, пока первое ждёт
            self.assertEqual(jobs(), 1)
            self.assertEqual(fake.answers[-1], ("cb", intake.PRESS_PENDING))
            db.conn.execute("UPDATE jobs SET status = 'done'")
            db.conn.execute("UPDATE questions SET resolved_at = 1")
            press(f"c:{qid}:n")                                              # уже закрыт
            self.assertEqual(jobs(), 1)


class GivenValuesTest(WorkerBase):
    """Сравнение с памятью — только по числам, которые назвал человек (случай с пельменями 26.09)."""

    def dumplings(self, per100, given, text="Пельмени 187г\n270ккал/100г"):
        self.add_msg(1, text=text)
        w = self.worker(food(raw_item("Пельмени", 187, source="label", per100=per100, ptype="meat",
                                      mbasis="raw", nbasis="raw", given=given)))
        self.step(w)
        return w

    def saved(self, per100=(270, 11, 12, 28), given=("kcal",), source="label"):
        return self.memory.upsert(ME, "Пельмени", None, per100, "raw", source, "meat",
                                  "x.org" if source == "web" else None, given=given)

    def test_same_stated_kcal_no_question_memory_guesses_reused(self):
        pid = self.saved()
        self.dumplings((270, 12, 13, 24), ["kcal"])                    # Claude снова «угадал» другие Б/Ж/У
        self.assertEqual(self.pending(), [])                            # вопроса нет
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((entry.items[0].per100, entry.items[0].product_id), ((270, 11, 12, 28), pid))
        self.assertEqual(per100_of(self.memory.get(ME, pid)), (270, 11, 12, 28))  # память не тронута
        self.assertEqual(len(self.replies()), 1)

    def test_stated_value_replaces_guess_silently_with_note(self):
        pid = self.saved()
        self.dumplings((270, 14, 12, 28), ["kcal", "protein"], text="Пельмени 187г 270ккал, белок 14")
        self.assertEqual(self.pending(), [])
        row = self.memory.get(ME, pid)
        self.assertEqual((per100_of(row), json.loads(row["given"])), ((270, 14, 12, 28), ["kcal", "protein"]))
        before = [p["text"] for p in self.replies()[0]["rich"]["before"]]
        self.assertIn("В памяти уточнено: белок 14 (вместо оценки ~11) — «Пельмени».", before)

    def test_stated_value_replaces_web_value(self):
        pid = self.saved(per100=(250, 11, 12, 28), given=(), source="web")
        self.dumplings((270, 11, 12, 28), ["kcal"])
        self.assertEqual(self.pending(), [])
        row = self.memory.get(ME, pid)
        self.assertEqual((row["per100_kcal"], row["source"], json.loads(row["given"])), (270, "label", ["kcal"]))
        before = [p["text"] for p in self.replies()[0]["rich"]["before"]]
        self.assertIn("В памяти уточнено: калорийность 270 (вместо найденного ~250) — «Пельмени».", before)

    def test_different_stated_value_asks_typo(self):
        pid = self.saved()
        self.dumplings((290, 12, 13, 24), ["kcal"], text="Пельмени 187г 290ккал/100г")
        (q,) = self.pending()
        self.assertEqual(q["action"], "label_typo")
        self.assertEqual(self.texts()[1].split("\n")[:2], [
            "В памяти у «Пельмени»: 270 ккал, Б ~11.0, Ж ~12.0, У ~28.0 на 100 г",
            "Вы написали: 290 ккал, Б 11.0, Ж 12.0, У 28.0 на 100 г"])    # неназванное — из памяти
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].per100, (290, 11, 12, 28))
        self.press(q["id"], yes=False)
        self.step(self.worker())
        self.press(self.pending()[1]["id"], message_id=901)
        self.step(self.worker())
        row = self.memory.get(ME, pid)
        self.assertEqual((per100_of(row), json.loads(row["given"])), ((290, 11, 12, 28), ["kcal"]))

    def test_old_rows_without_marks_count_as_stated(self):
        pid = self.saved()
        self.db.conn.execute("UPDATE products SET given = NULL WHERE id = ?", (pid,))
        self.dumplings((270, 12, 13, 24), ["kcal", "protein", "fat", "carbs"])
        self.assertEqual(self.pending()[0]["action"], "label_typo")      # осторожно: как раньше — вопрос

    def test_memory_list_marks_guesses(self):
        from bot import render
        self.saved()
        text = render.memory_reply(list(enumerate(self.memory.all(ME), 1)))
        self.assertIn("1. Пельмени — 270 ккал, Б ~11.0, Ж ~12.0, У ~28.0 на 100 г — этикетка", text)
        self.assertIn("~ — оценка или найдено в интернете", text)


class VariantGuessTest(WorkerBase):
    """Несколько вариантов продукта, основного нет: бот не спрашивает, берёт самый частый и пишет об этом в конце."""

    def setUp(self):
        super().setUp()
        self.plain = self.memory.upsert(ME, "Зерновой творог", None, (121, 18, 0.6, 3), "as_eaten", "label", "dairy")
        self.brand = self.memory.upsert(ME, "Зерновой творог", "Простоквашино", (121, 16, 5, 3), "as_eaten", "label",
                                        "dairy")
        self.db.conn.execute("UPDATE products SET full_name = 'Простоквашино 5%', uses = 4 WHERE id = ?", (self.brand,))
        self.db.conn.execute("UPDATE products SET uses = 36 WHERE id = ?", (self.plain,))

    def run_msg(self, memory_id, guess=True):
        self.add_msg(1, text="Зерновой творог 225г")
        self.step(self.worker(food(raw_item("Зерновой творог", 225, source="memory", memory_id=memory_id,
                                            ptype="dairy", variant_guess=guess))))
        return self.replies()[0]

    def test_no_question_note_with_top_variants_at_end(self):
        reply = self.run_msg(self.plain)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual(entry.items[0].product_id, self.plain)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0], 0)
        last = reply["rich"]["after"][-1]["text"]
        self.assertEqual(last, "Не уточнено, какой именно «Зерновой творог»: в памяти несколько вариантов, основной не "
                               "назначен. Взят самый частый. Чаще всего у вас были: 1) Зерновой творог (без уточнений) "
                               "— 36 раз; 2) Зерновой творог (Простоквашино 5%) — 4 раза. "
                               "Другой вариант или основной — ответьте на это сообщение.")
        self.assertTrue(reply["text"].rstrip().endswith("ответьте на это сообщение."))     # и в текстовой версии

    def test_only_three_variants_listed(self):
        for n, uses in (("Савушкин", 3), ("Данон", 2), ("Ферма", 1)):
            pid = self.memory.upsert(ME, "Зерновой творог", n, (100, 15, 2, 3), "as_eaten", "label", "dairy")
            self.db.conn.execute("UPDATE products SET uses = ? WHERE id = ?", (uses, pid))
        last = self.run_msg(self.plain)["rich"]["after"][-1]["text"]
        self.assertIn("1) Зерновой творог (без уточнений) — 36 раз; 2) Зерновой творог (Простоквашино 5%) — 4 раза; "
                      "3) Зерновой творог (Савушкин) — 3 раза.", last)
        self.assertNotIn("Данон", last)

    def test_no_note_when_default_exists_or_not_guessed_or_single_variant(self):
        self.db.conn.execute("UPDATE products SET is_default = 1 WHERE id = ?", (self.brand,))
        reply = self.run_msg(self.brand)
        self.assertFalse(any("Не уточнено" in p["text"] for p in reply["rich"].get("after", [])))

    def test_no_note_when_person_chose_variant(self):
        reply = self.run_msg(self.brand, guess=False)                    # назвал бренд — это не догадка
        self.assertFalse(any("Не уточнено" in p["text"] for p in reply["rich"].get("after", [])))

    def test_estimate_payload_has_uses(self):
        self.run_msg(self.plain)
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual({c["id"]: c["uses"] for c in sent["memory_candidates"]}, {self.plain: 36, self.brand: 4})

    def test_plural_forms(self):
        from bot.render import _times
        self.assertEqual([_times(n) for n in (1, 2, 4, 5, 11, 12, 21, 22, 36, 100)],
                         ["1 раз", "2 раза", "4 раза", "5 раз", "11 раз", "12 раз", "21 раз", "22 раза", "36 раз", "100 раз"])
