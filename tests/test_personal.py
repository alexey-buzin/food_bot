import dataclasses
import json
import tempfile
from pathlib import Path

from bot import intake, mass, paths, questions, render
from bot.personal import Personal, normalize_answer, personalize
from tests.helpers import ALT, ME, make_config
from tests.test_mass import obs
from tests.test_worker import T, WorkerBase, answer, food, raw_item

TABLES = mass.load_tables(paths.MASS_FILE)
DAY = 86400


def edit(op, default_id=None, tableware=()):
    return {"kind": "memory_edit", "items": [], "target_entry_id": None, "answers_question_id": None,
            "questions": [], "interpretation": "", "target_date": None,
            "memory_edit": {"op": op, "product_id": None, "name": None, "brand": None, "full_name": None,
                            "per100": {"kcal": None, "protein": None, "fat": None, "carbs": None},
                            "basis": "as_eaten", "product_type": "other", "set_default": False,
                            "default_id": default_id, "tableware": list(tableware)}}


def buckwheat(unknowns=("raw_or_cooked",), nbasis="raw", kcal=313):
    r = raw_item("Гречка", 100, how="stated", per100=(kcal, 12, 3, 62), nbasis=nbasis, cv=10)
    r["fat_id"], r["fat_count"], r["unknowns"] = "none", None, list(unknowns)
    return r


class Base(WorkerBase):
    def worker(self, *outcomes):
        w = super().worker(*outcomes)
        w.config = dataclasses.replace(make_config(), mass=TABLES,
                                       questions=questions.load_questions(paths.QUESTIONS_FILE))
        w.estimator.config = w.config
        return w

    def msg(self, message_id, text, day, **extra):
        return self.add_msg(message_id, text=text, sent_at=T + day * DAY,
                            local_date=f"2026-09-{22 + day:02d}", **extra)

    def ask_and_answer(self, day, reply="готовый"):
        """Сообщение «гречка 100 г» в день day → вопрос → ответ «готовый»."""
        self.msg(10 * day + 1, "гречка 100 г", day)
        self.step(self.worker(food(buckwheat())))
        q = self.db.conn.execute("SELECT * FROM questions WHERE question_kind = 'raw_or_cooked'"
                                 " ORDER BY id DESC").fetchone()
        self.msg(10 * day + 2, reply, day)
        self.step(self.worker(answer("clarification", buckwheat((), "as_eaten", 92), target=q["entry_id"],
                                     answers=q["id"])))
        return q


class DefaultsTest(Base):
    def test_normalize(self):
        self.assertEqual(normalize_answer("  Готовый!  "), "готовый")
        self.assertEqual(normalize_answer("Всё, съел"), "все съел")
        self.assertIsNone(normalize_answer("x" * 41))
        self.assertIsNone(normalize_answer("!!!"))

    def test_third_same_answer_proposes_then_yes_stops_question(self):
        self.ask_and_answer(0)
        self.ask_and_answer(1)
        self.assertEqual(self.pending(), [])                                       # два ответа — рано
        self.ask_and_answer(2)
        (q,) = self.pending()
        text = self.texts()[-1]
        self.assertTrue(text.startswith("Вы 3 раза ответили одинаково. Запомнить?"))
        self.assertIn("«Гречка»: 100 г «Гречка» — это вес сухой (сырой) или готовый? → готовый", text)
        self.press(q["id"])
        self.step(self.worker())
        self.assertTrue(self.texts()[-1].startswith("Запомнено: «Гречка»"))
        (d,) = Personal(self.db).active_defaults(ME)
        self.assertEqual((d["question_kind"], d["subject"], d["answer"]), ("raw_or_cooked", "гречка", "готовый"))
        # на следующий день вопроса нет, а умолчание уходит в запрос
        self.msg(41, "гречка 100 г", 3)
        self.step(self.worker(food(buckwheat())))
        self.assertNotIn("❓", self.texts()[-1])
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(sent["personal_defaults"][0]["answer"], "готовый")
        # в других сообщениях ключа нет
        self.msg(42, "банан 120 г", 3)
        self.step(self.worker(food(raw_item("Банан", 120))))
        self.assertNotIn("personal_defaults", json.loads(self.runner.calls[0]["content"][0]["text"]))
        # /memory показывает умолчание; другой аккаунт его не видит
        self.assertIn("Ваши умолчания:", render.memory_reply([], None, Personal(self.db).active_defaults(ME)))
        self.assertEqual(Personal(self.db).active_defaults(ALT), [])

    def test_no_declines_forever(self):
        for day in range(3):
            self.ask_and_answer(day)
        (q,) = self.pending()
        self.press(q["id"], yes=False)
        self.step(self.worker())
        self.assertEqual(self.texts()[-1], "Отменено: память не изменена.")
        self.assertEqual(Personal(self.db).active_defaults(ME), [])
        self.ask_and_answer(3)                                                     # 4-й такой же ответ
        self.assertEqual([q for q in self.pending() if q["resolved_at"] is None], [])

    def test_different_or_long_answers_do_not_count(self):
        self.ask_and_answer(0, "готовый")
        self.ask_and_answer(1, "сухой")
        self.ask_and_answer(2, "готовый, но вообще-то это была гречка с котлетой и подливой")
        self.assertEqual(self.pending(), [])

    def test_forget_default_and_undo(self):
        personal = Personal(self.db)
        personal.apply(ME, {"op": "default", "question_kind": "raw_or_cooked", "subject": "гречка",
                            "subject_name": "Гречка", "question": "сухой или готовый?", "answer": "готовый"})
        (d,) = personal.active_defaults(ME)
        self.msg(1, "забудь, что гречка готовая", 0)
        w = self.worker(edit("forget_default", d["id"]))
        self.step(w)
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(sent["personal_defaults"][0]["id"], d["id"])
        self.assertTrue(self.texts()[0].startswith("Забыть умолчание:\n«Гречка»: сухой или готовый? → готовый"))
        (q,) = self.pending()
        self.press(q["id"])
        self.step(w)
        self.assertEqual(personal.active_defaults(ME), [])
        self.memory.undo(ME, self.memory.last_change(ME)["id"])
        self.assertEqual([r["answer"] for r in personal.active_defaults(ME)], ["готовый"])

    def test_forget_unknown_default_asks(self):
        self.msg(1, "забудь умолчание", 0)
        self.step(self.worker(edit("forget_default", 999)))
        self.assertTrue(self.texts()[0].startswith("Какое умолчание забыть? Список — /memory."))


class TablewareTest(Base):
    def test_propose_apply_measure_and_undo(self):
        self.msg(1, "моя тарелка 24 см", 0)
        w = self.worker(edit("tableware", tableware=[{"kind": "support", "ref_id": "plate", "value": 24}]))
        self.step(w)
        self.assertEqual(self.texts()[0].split("\n")[:2], ["Запомнить вашу посуду (для массы по фото):",
                                                          "• обычная тарелка — 24 см (стандартный 26 см)"])
        (q,) = self.pending()
        self.press(q["id"])
        self.step(w)
        self.assertEqual(Personal(self.db).tableware(ME), {"support:plate": 24.0})
        self.assertEqual(Personal(self.db).tableware(ALT), {})
        tables = personalize(TABLES, Personal(self.db).tableware(ME))
        self.assertEqual(tables.supports["plate"], (24.0, "обычная тарелка (ваш размер)"))
        self.assertEqual(tables.vessels["mug"], TABLES.vessels["mug"])        # у посуды свой ключ
        m = mass.compute(obs(method="mound", support_id="plate", length_frac=0.5, width_frac=0.4, height_cm=3,
                             shape="mound", density_id="porridge"), "angle", "Гречка", tables,
                         w.config.algorithm)
        self.assertIn("обычная тарелка (ваш размер) ~24 см", m.note)
        self.assertLess(m.grams, 135)
        # откат — стандартный размер
        self.memory.undo(ME, self.memory.last_change(ME)["id"])
        self.assertEqual(Personal(self.db).tableware(ME), {})

    def test_photo_measurement_uses_your_plate(self):
        Personal(self.db).apply(ME, {"op": "tableware", "tableware": [{"ref_id": "support:plate", "value": 20}]})
        with tempfile.TemporaryDirectory() as base:
            rel = "по дням/2026-09-22/фото/1.jpg"
            img = paths.archive_path("Тест Первый", rel, base=Path(base))
            img.parent.mkdir(parents=True)
            img.write_bytes(b"\xff\xd8x")
            self.msg(1, "гречка", 0, kind="photo", photo_file_id="f", photo_status="pending")
            self.db.photo_done(1, rel)
            r = buckwheat(())
            r["mass"]["how"] = "estimated"
            w = self.worker(food(r), {"view": "angle", "measurements": [
                obs(method="mound", support_id="plate", length_frac=0.5, width_frac=0.4, height_cm=3, shape="mound",
                    density_id="porridge")]})
            w.archive_base = Path(base)
            self.step(w)
            ref = json.loads(self.runner.calls[1]["content"][0]["text"])["reference"]["supports"]
            self.assertIn({"id": "plate", "name": "обычная тарелка (ваш размер)", "size_cm": 20.0}, ref)
            self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22")[0].items[0].grams, 80.0)

    def test_bad_tableware_rejected(self):
        for n, (te, expected) in enumerate((([{"kind": "support", "ref_id": "cauldron", "value": 40}], "Не понял, какая это посуда"),
                             ([{"kind": "vessel", "ref_id": "mug", "value": 5}], "Размер «кружка» 5 мл — так не бывает"),
                             ([], "Не понял, какая посуда и какого размера."))):
            self.db.conn.execute("DELETE FROM outbox")
            self.msg(n + 1, "моя посуда", 0)
            self.step(self.worker(edit("tableware", tableware=te)))
            self.assertTrue(self.texts()[0].startswith(expected), self.texts()[0])

    def test_memory_lists_tableware(self):
        Personal(self.db).apply(ME, {"op": "tableware", "tableware": [{"ref_id": "vessel:mug", "value": 350}]})
        rows = intake._tableware_lines(dataclasses.replace(make_config(), mass=TABLES),
                                       Personal(self.db).tableware_rows(ME))
        text = render.memory_reply([], None, [], rows)
        self.assertIn("Ваша посуда (для массы по фото):\n• кружка — 350 мл (стандартный 300 мл)", text)


class UndoTextTest(Base):
    def test_undo_preview_texts(self):
        personal = Personal(self.db)
        personal.apply(ME, {"op": "tableware", "tableware": [{"ref_id": "support:plate", "value": 24}]})
        change = self.memory.last_change(ME)
        current, before = self.memory.preview_undo(ME, change)
        titles = intake._tableware_titles(dataclasses.replace(make_config(), mass=TABLES))
        self.assertIn("• обычная тарелка — вернуть стандартный размер",
                      render.confirm_personal_undo("29.09 10:00", "tableware", current, before, titles))
        personal.apply(ME, {"op": "default", "question_kind": "origin", "subject": "плов", "subject_name": "Плов",
                            "question": "домашнее?", "answer": "домашнее"})
        change = self.memory.last_change(ME)
        current, before = self.memory.preview_undo(ME, change)
        self.assertIn("• забыть: «Плов»: домашнее? → домашнее",
                      render.confirm_personal_undo("29.09 10:00", "default", current, before, titles))
        self.assertEqual(self.memory.preview_undo(ALT, change)[0], [])          # чужое не видно
