import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

from bot import mass, paths, questions
from bot.diary import Item
from bot.nutrition import Params
from tests.helpers import ME, make_config
from tests.test_worker import WorkerBase, answer, food, raw_item

TABLE = questions.load_questions(paths.QUESTIONS_FILE)
PRM = Params()


def it(name="Плов", grams=300, kcal100=200, cv=0.3, how="estimated", source="category", unknowns=("meat_type",),
       method=None, mass_cv=None):
    return Item(name, grams, how == "estimated", grams * kcal100 / 100, 10, 5, 30, mass_how=how,
                per100=(kcal100, 5, 3, 25), cv_content=cv, nutrition_source=source, unknowns=unknowns,
                mass_method=method, mass_cv=mass_cv)


def fat_line(grams=13, cv=0.35):
    return Item("Масло (заправка)", grams, True, grams * 8.99, 0, grams, 0, mass_how="estimated",
                per100=(899, 0, 99.9, 0), cv_content=0.03, nutrition_source="category", mass_method="fat", mass_cv=cv)


def pick(items, asked=()):
    return questions.pick_question(items, PRM, TABLE, set(asked))


class TableTest(unittest.TestCase):
    def write(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name) / "q.ini"
        p.write_text(text, encoding="utf-8")
        return p

    def test_project_table(self):
        self.assertEqual(set(TABLE), set(questions.QUESTION_IDS))
        self.assertEqual((TABLE["raw_or_cooked"].mode, TABLE["raw_or_cooked"].share), ("diff", 1.0))
        self.assertEqual(TABLE["dressing"].mode, "sigma+fat")

    def test_broken_rejected(self):
        good = paths.QUESTIONS_FILE.read_text(encoding="utf-8")
        for bad in (good.replace("meat_type = sigma", "meat_kind = sigma"),
                    good.replace("filling = sigma | С какой начинкой «{name}»?", "filling = sigma | С какой начинкой?"),
                    good.replace("bone = diff 0.3", "bone = diff много"),
                    good.replace("origin = sigma", "origin = often"),
                    good.replace("cooking = sigma | «{name}»: жареное, запечённое или варёное?\n", ""),
                    "мусор"):
            with self.assertRaises(questions.QuestionTablesError):
                questions.load_questions(self.write(bad))

    def test_clean_unknowns(self):
        self.assertEqual(questions.clean_unknowns(["origin", "всё ли съели", "origin", "bone", "sauce", "pieces"]),
                         ("origin", "bone", "sauce"))
        self.assertEqual(questions.clean_unknowns("origin"), ())


class PickTest(unittest.TestCase):
    def test_asks_about_big_uncertain_dish(self):
        name, qid, text = pick([it()])
        self.assertEqual((name, qid), ("Плов", "meat_type"))
        self.assertEqual(text, "Какое мясо в «Плов»: курица, свинина, говядина, баранина?")

    def test_small_or_minor_share_not_asked(self):
        self.assertIsNone(pick([it(grams=50, kcal100=100)]))                  # σ < 50 ккал
        big = it("Торт", 300, 400, 0.4, unknowns=())                          # другой продукт забирает дисперсию
        self.assertIsNone(pick([it(grams=150, kcal100=150, cv=0.2), big]))

    def test_memory_label_fat_lines_and_no_unknowns_skipped(self):
        for src in ("memory", "label", "web"):
            self.assertIsNone(pick([it(source=src)]))
        self.assertIsNone(pick([it(unknowns=())]))

    def test_diff_mode_for_stated_mass(self):
        # масса названа (σ мала), но сухой/готовый вес меняет ккал в разы
        g = it("Гречка", 100, 110, 0.1, how="stated", unknowns=("raw_or_cooked",))
        self.assertEqual(pick([g])[2], "100 г «Гречка» — это вес сухой (сырой) или готовый?")
        self.assertIsNone(pick([it("Гречка", 30, 110, 0.1, how="stated", unknowns=("raw_or_cooked",))]))  # 33 ккал
        chicken = it("Курица", 300, 200, 0.1, how="stated", unknowns=("bone",))
        self.assertEqual(pick([chicken])[1], "bone")                           # 0,3 × 600 = 180

    def test_dressing_includes_fat_line(self):
        salad = it("Салат", 200, 20, 0.2, unknowns=("dressing",))            # сам салат ~40 ккал
        self.assertIsNone(pick([salad]))
        self.assertEqual(pick([salad, fat_line(26)])[1], "dressing")          # вместе с маслом — вопрос

    def test_largest_and_order(self):
        small = it("Суп", 300, 50, 0.3, unknowns=("origin",))
        big = it("Плов", 350, 200, 0.3, unknowns=("origin", "meat_type"))
        name, qid, _ = pick([small, big])
        self.assertEqual(name, "Плов")
        self.assertEqual(qid, "meat_type")                                    # равная важность — порядок в ini

    def test_already_asked_today(self):
        self.assertEqual(pick([it(unknowns=("meat_type", "origin"))], {("meat_type", "плов")})[1], "origin")
        self.assertIsNone(pick([it()], {("meat_type", "плов")}))

    def test_template_does_not_interpret_braces_in_name(self):
        self.assertIn("«{x} плов»", pick([it(name="{x} плов")])[2])


class FlowTest(WorkerBase):
    def worker(self, *outcomes):
        w = super().worker(*outcomes)
        w.config = dataclasses.replace(make_config(), questions=TABLE, mass=mass.load_tables(paths.MASS_FILE))
        w.estimator.config = w.config
        return w

    def dish(self, unknowns=("meat_type",), grams=300, **kw):
        r = raw_item("Плов", grams, how="estimated", per100=(200, 6, 8, 25), cv=30, **kw)
        r["fat_id"], r["fat_count"], r["unknowns"] = "none", None, list(unknowns)
        return r

    def test_question_in_reply_and_saved(self):
        self.add_msg(1, text="плов тарелка")
        self.step(self.worker(food(self.dish())))
        text = self.replies()[0]["text"]
        self.assertIn("❓ Какое мясо в «Плов»: курица, свинина, говядина, баранина? Ответьте реплаем", text)
        (q,) = self.db.conn.execute("SELECT * FROM questions").fetchall()
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((q["question_kind"], q["subject"], q["entry_id"]), ("meat_type", "плов", entry.id))
        self.assertEqual(entry.items[0].unknowns, ("meat_type",))

    def test_answer_is_clarification_and_question_visible(self):
        self.add_msg(1, text="плов тарелка")
        self.step(self.worker(food(self.dish())))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.add_msg(2, text="курица")
        answered = self.dish(unknowns=())
        answered["nutrition"].update(per100={"kcal": 160, "protein": 9, "fat": 5, "carbs": 22}, category_cv_pct=15)
        w = self.worker(answer("clarification", answered, target=entry.id))
        self.step(w)
        ctx = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(ctx["open_questions"][0]["entry_id"], entry.id)
        self.assertIn("Какое мясо", ctx["open_questions"][0]["questions"][0])
        new = self.diary.get_entry(ME, entry.id).items[0]
        self.assertEqual((new.per100[0], new.unknowns), (160, ()))
        self.assertEqual(self.memory.all(ME), [])                              # память не менялась
        self.assertNotIn("❓", self.replies()[-1]["text"])                     # у исправления вопроса нет
        self.assertIsNotNone(self.db.conn.execute("SELECT resolved_at FROM questions").fetchone()[0])

    def test_not_repeated_same_day(self):
        self.add_msg(1, text="плов тарелка")
        self.step(self.worker(food(self.dish())))
        self.add_msg(2, text="ещё плов тарелка")
        self.step(self.worker(food(self.dish())))
        self.assertNotIn("❓", self.replies()[1]["text"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0], 1)

    def test_no_question_for_memory_or_typo_or_tables_off(self):
        pid = self.memory.upsert(ME, "Творог", None, (121, 18, 0.6, 3), "as_eaten", "label", "dairy")
        r = raw_item("Творог", 800, how="stated", source="memory", memory_id=pid, ptype="dairy")
        r["fat_id"], r["fat_count"], r["unknowns"] = "none", None, ["fat_pct"]
        self.add_msg(1, text="творог 800 г")
        self.step(self.worker(food(r)))
        self.assertNotIn("❓", self.replies()[0]["text"])
        self.assertEqual(self.diary.entries_of_day(ME, "2026-09-22")[0].items[0].unknowns, ())
        self.add_msg(2, text="плов тарелка")
        self.step(self.worker(answer("food", self.dish(), questions=["Точно 3 кг?"])))
        self.assertEqual(self.replies()[1]["text"].count("❓"), 1)             # только вопрос про опечатку
        self.add_msg(3, text="плов тарелка")
        w = self.worker(food(self.dish(unknowns=("origin",))))
        w.config = w.estimator.config = make_config()                          # таблицы нет
        self.step(w)
        self.assertNotIn("❓", self.replies()[2]["text"])
