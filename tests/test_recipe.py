import dataclasses
import json

from bot import intake, mass, paths, questions
from bot.memory import per100_of
from bot.worker import Worker
from tests.helpers import ME, make_config
from tests.test_worker import T, WorkerBase, answer, food, raw_item


def ing(name, grams, per100, memory_id=None):
    r = raw_item(name, grams, how="stated", per100=per100, mbasis="raw", nbasis="raw", cv=10,
                 source="memory" if memory_id else "category", memory_id=memory_id)
    r["fat_id"], r["fat_count"], r["unknowns"] = "none", None, []
    return r


PLOV = [ing("Рис", 500, (344, 7, 1, 76)), ing("Свинина", 600, (250, 16, 21, 0)),
        ing("Морковь", 400, (35, 1.3, 0.1, 7)), ing("Масло подсолнечное", 80, (899, 0, 99.9, 0))]
# сумма: ккал 1720+1500+140+719.2 = 4079.2; белок 35+96+5.2 = 136.2; жир 5+126+0.4+79.92 = 211.32;
# углеводы 380+28 = 408 → на 100 г готового (2100 г): 194.2 / 6.5 / 10.1 / 19.4


def recipe(cooked=2100, items=PLOV, name="Плов"):
    return {"name": name, "full_name": None, "ingredients": list(items), "cooked_grams": cooked}


class RecipeTest(WorkerBase):
    def worker(self, *outcomes):
        w = super().worker(*outcomes)
        w.config = dataclasses.replace(make_config(), mass=mass.load_tables(paths.MASS_FILE),
                                       questions=questions.load_questions(paths.QUESTIONS_FILE))
        w.estimator.config = w.config
        return w

    def recipe_cmd(self, message_id=1, text="/recipe Плов: рис 500, свинина 600, морковь 400, масло 80, готовый 2100"):
        self.db.add_incoming(job_type="estimate", job_payload={"recipe": True}, chat_id=ME, message_id=message_id,
                             user_id=ME, sent_at=T, local_date="2026-09-22", kind="text", text=text)

    def test_command_skips_first_call_and_proposes(self):
        self.recipe_cmd()
        w = self.worker(recipe())
        self.step(w)
        self.assertEqual([c["purpose"] for c in self.runner.calls], ["recipe"])
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertTrue(sent["text"].startswith("Плов: рис 500"))                   # без «/recipe»
        self.assertEqual(self.memory.all(ME), [])                                    # до «Да» — ничего
        text = self.texts()[0]
        self.assertEqual(text.split("\n")[:3], ["Добавить в память ваше блюдо:", "Плов",
                                                "194 ккал, Б 6.5, Ж 10.1, У 19.4 на 100 г"])
        self.assertIn("Посчитано по рецепту: Рис 500 г, Свинина 600 г, Морковь 400 г, Масло подсолнечное 80 г"
                      " → готовое 2100 г.", text)
        (q,) = self.pending()
        self.press(q["id"])
        self.step(w)
        (row,) = self.memory.all(ME)
        self.assertEqual((row["name"], per100_of(row), row["basis"]), ("Плов", (194.2, 6.5, 10.1, 19.4), "as_eaten"))
        self.assertEqual(json.loads(row["given"]), ["kcal", "protein", "fat", "carbs"])
        self.assertEqual(json.loads(row["recipe"])["cooked_grams"], 2100)
        self.assertTrue(self.texts()[1].startswith("Добавлено в память: Плов"))
        # откат — как у любого изменения памяти
        self.memory.undo(ME, self.memory.last_change(ME)["id"])
        self.assertEqual(self.memory.all(ME), [])

    def test_recipe_by_words_uses_second_call(self):
        self.add_msg(1, text="запомни плов: рис 500, свинина 600, морковь 400, масло 80, готовый 2100")
        self.step(self.worker(answer("recipe"), recipe()))
        self.assertEqual([c["purpose"] for c in self.runner.calls], ["estimate", "recipe"])
        self.assertTrue(self.texts()[0].startswith("Добавить в память ваше блюдо:"))
        self.assertEqual(self.db.claude_calls_since(0)[0], 2)

    def test_missing_weight_asks_then_reply_completes(self):
        self.recipe_cmd(text="/recipe Плов: рис 500, свинина 600, морковь 400, масло 80")
        self.step(self.worker(recipe(cooked=None)))
        self.assertEqual(self.texts()[0], "Сколько весит готовое блюдо «Плов» (без кастрюли)? Ответьте на это "
                                          "сообщение, например «2100 г».")
        (q,) = self.db.conn.execute("SELECT * FROM questions").fetchall()
        self.assertEqual(q["question_kind"], "recipe_weight")
        bot_msg = self.db.conn.execute("SELECT id FROM outbox ORDER BY id").fetchone()["id"]
        self.db.conn.execute("UPDATE outbox SET status = 'sent', sent_message_id = 500 WHERE id = ?", (bot_msg,))
        self.add_msg(2, text="2100 г", reply_to_message_id=500)
        self.step(self.worker(recipe()))
        self.assertEqual([c["purpose"] for c in self.runner.calls], ["recipe"])     # без первого вызова
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])["text"]
        self.assertIn("Плов: рис 500", sent)
        self.assertIn("Вес готового блюда: 2100 г", sent)
        self.assertTrue(self.texts()[1].startswith("Добавить в память ваше блюдо:"))
        self.assertIsNotNone(self.db.conn.execute("SELECT resolved_at FROM questions WHERE id = ?",
                                                  (q["id"],)).fetchone()[0])

    def test_impossible_weight_and_empty(self):
        self.recipe_cmd()
        self.step(self.worker(recipe(cooked=200)))                                   # 200 г из 1580 г
        self.assertTrue(self.texts()[0].startswith("Готовое блюдо 200 г, а ингредиентов 1580 г"))
        self.recipe_cmd(message_id=2, text="/recipe")
        self.step(self.worker())
        self.assertTrue(self.texts()[1].startswith("Не понял рецепт."))
        self.assertEqual(self.pending(), [])

    def test_update_shows_before_and_after(self):
        self.memory.apply(ME, {"op": "add", "name": "Плов", "brand": None, "full_name": None,
                               "per100": [180, 6, 9, 19], "recipe": {"cooked_grams": 2000, "ingredients": []}})
        self.recipe_cmd()
        self.step(self.worker(recipe()))
        text = self.texts()[0]
        self.assertIn("Обновить в памяти ваше блюдо:", text)
        self.assertIn("было: 180 ккал, Б 6.0, Ж 9.0, У 19.0 на 100 г", text)
        self.assertIn("станет: 194 ккал", text)

    def test_portion_later_is_from_memory_without_fat_or_question(self):
        self.memory.apply(ME, {"op": "add", "name": "Плов", "brand": None, "full_name": None,
                               "per100": [194.2, 6.5, 10.1, 19.4], "recipe": {"cooked_grams": 2100,
                                                                             "ingredients": []}})
        (row,) = self.memory.all(ME)
        r = raw_item("Плов", 250, how="stated", source="memory", memory_id=row["id"])
        r["fat_id"], r["fat_count"], r["unknowns"] = "fry_meat", None, ["meat_type"]
        self.add_msg(1, text="плов 250 г")
        self.step(self.worker(food(r)))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        (it,) = entry.items
        self.assertEqual((it.nutrition_source, it.cv_content, it.unknowns, it.fat_id), ("memory", 0.08, (), None))
        self.assertAlmostEqual(it.kcal, 485.5, delta=0.1)
        self.assertNotIn("❓", self.texts()[0])
        self.assertIn("Ваши блюда (рецепты):\n1. Плов — 194 ккал", intake.render.memory_reply(
            list(enumerate(self.memory.all(ME), 1))))

    def test_command_hidden(self):
        self.assertNotIn("recipe", [c for c, _ in intake.COMMANDS])
        self.assertNotIn("/recipe", intake.HELP)
        self.assertNotIn("рецепт", intake.HELP.lower())
