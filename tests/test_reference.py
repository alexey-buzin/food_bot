import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

from bot import paths, reference
from bot.config import ConfigError, load_config
from tests.helpers import ME, make_config
from tests.test_day_total import D, DayTotalBase
from tests.test_worker import WorkerBase, food, raw_item

REF = reference.load_reference(paths.REFERENCE_DIR)


def ref_item(name, grams, ref_id, per100=(100, 5, 5, 5), **kw):
    r = raw_item(name, grams, how="stated", source="reference", per100=per100, **kw)
    r["nutrition"]["ref_id"] = ref_id
    r["fat_id"], r["fat_count"], r["unknowns"] = "none", None, []
    return r


class LoadTest(unittest.TestCase):
    def write(self, rows):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        header = "id,name,synonyms,state,product_type,kcal,protein,fat,carbs,fdc_id,usda_description,atwater_exempt\n"
        (folder / "products.csv").write_text(header + "".join(r + "\n" for r in rows), encoding="utf-8")
        return folder

    def test_project_reference(self):
        self.assertGreater(len(REF.products), 200)
        banana = REF.get("banana")
        self.assertEqual((banana.name, banana.per100[0], banana.basis), ("Банан", 89.0, "raw"))
        self.assertEqual(REF.get("buckwheat_boiled").basis, "as_eaten")

    def test_broken_rows_refused(self):
        good = "banana,Банан,бананы,raw,other,89,1.1,0.3,22.8,1,x,"
        reference.load_products(self.write([good]) / "products.csv")
        for bad in ([good, good],                                             # повтор id
                    ["Banana!,Банан,,raw,other,89,1.1,0.3,22.8,1,x,"],
                    ["banana,Банан,,raw,other,300,1.1,0.3,22.8,1,x,"],        # Атуотер
                    ["banana,Банан,,raw,other,много,1.1,0.3,22.8,1,x,"],
                    ["banana,Банан,,boiled,other,89,1.1,0.3,22.8,1,x,"],
                    []):
            with self.assertRaises(reference.ReferenceError_):
                reference.load_products(self.write(bad) / "products.csv")
        reference.load_products(self.write(["beer,Пиво,,raw,other,43,0.5,0,3.6,1,x,alcohol"]) / "products.csv")

    def test_candidates(self):
        names = lambda t: [i.name for i in REF.candidates(t)]                 # noqa: E731
        self.assertEqual(names("гречка варёная 200 г, бананы"),
                         ["Гречка варёная", "Гречка по-купечески", "Банан", "Гречка сухая"])
        self.assertNotIn("Варенье", names("гречка варёная"))
        self.assertEqual(names("плов тарелка"), ["Плов с курицей", "Плов с бараниной", "Плов со свининой"])
        self.assertEqual(names("торт наполеон"), [])
        self.assertEqual(names("творог 5%")[0][:6], "Творог")

    def test_config_refuses_broken_reference(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        (d / ".env").write_text("BOT_TOKEN=1234567890:" + "A" * 35 + "\nALLOWED_USER_IDS=11\n"
                                "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-" + "b" * 90 + "\n", encoding="utf-8")
        (d / ".env").chmod(0o600)
        (d / "config.ini").write_text("[accounts]\n11 = Анна Иванова\n", encoding="utf-8")
        (d / "ref").mkdir()
        (d / "ref" / "products.csv").write_text("id,name\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(d / ".env", d / "config.ini", reference_dir=d / "ref")


class FlowTest(WorkerBase):
    def worker(self, *outcomes):
        w = super().worker(*outcomes)
        w.config = dataclasses.replace(make_config(), reference=REF)
        w.estimator.config = w.config
        return w

    def test_numbers_from_table_and_candidates_sent(self):
        self.add_msg(1, text="банан 120 г")
        self.step(self.worker(food(ref_item("Банан", 120, "banana", per100=(95, 1, 0, 24)))))
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertEqual(sent["reference_candidates"][0], {"ref_id": "banana", "name": "Банан", "state": "raw",
                                                           "also": ["бананы"]})
        (it,) = self.diary.entries_of_day(ME, "2026-09-22")[0].items
        self.assertEqual((it.nutrition_source, it.ref_id, it.per100, it.cv_content),
                         ("reference", "banana", (89.0, 1.1, 0.3, 22.8), 0.06))
        self.assertAlmostEqual(it.kcal, 106.8)

    def test_no_key_when_nothing_matches(self):
        self.add_msg(1, text="торт наполеон кусок")
        self.step(self.worker(food(raw_item("Торт", 150, how="estimated"))))
        self.assertNotIn("reference_candidates", json.loads(self.runner.calls[0]["content"][0]["text"]))

    def test_ref_id_not_offered_is_ignored(self):
        self.add_msg(1, text="банан 120 г")
        self.step(self.worker(food(ref_item("Банан", 120, "salmon_raw", per100=(95, 1, 0, 24)))))
        (it,) = self.diary.entries_of_day(ME, "2026-09-22")[0].items
        self.assertEqual((it.nutrition_source, it.ref_id), ("category", None))

    def test_memory_wins_over_reference_and_category(self):
        pid = self.memory.upsert(ME, "Банан", None, (95, 1.2, 0.4, 23), "as_eaten", "label", "other")
        self.add_msg(1, text="банан 120 г")
        self.add_msg(2, text="ещё банан 100 г")
        w = self.worker(food(ref_item("Банан", 120, "banana")), food(raw_item("Банан", 100)))
        self.step(w)
        self.step(w)
        items = [e.items[0] for e in self.diary.entries_of_day(ME, "2026-09-22")]
        self.assertEqual([(i.nutrition_source, i.product_id, i.per100[0]) for i in items],
                         [("memory", pid, 95), ("memory", pid, 95)])

    def test_recipe_in_memory_wins(self):
        self.memory.apply(ME, {"op": "add", "name": "Гречка варёная", "brand": None, "full_name": None,
                               "per100": [110, 4, 2, 20], "recipe": {"cooked_grams": 1000, "ingredients": []}})
        self.add_msg(1, text="гречка варёная 200 г")
        self.step(self.worker(food(ref_item("Гречка варёная", 200, "buckwheat_boiled"))))
        (it,) = self.diary.entries_of_day(ME, "2026-09-22")[0].items
        self.assertEqual((it.nutrition_source, it.per100[0], it.cv_content), ("memory", 110, 0.08))


class DayTotalRefTest(DayTotalBase):
    def test_recorded_ref_kept_in_day_total(self):
        import asyncio
        from bot.diary import Item
        from bot.worker import Worker
        from tests.test_worker import StubRunner
        inc = self.db.add_incoming(chat_id=ME, message_id=1, user_id=ME, sent_at=1790100001, local_date=D,
                                   kind="text", text="банан 120 г")
        self.diary.create_entry(ME, D, 1790100001, [Item("Банан", 120, False, 106.8, 1.3, 0.4, 27.4,
                                                         per100=(89, 1.1, 0.3, 22.8), nutrition_source="reference",
                                                         ref_id="banana", cv_content=0.06)], incoming_id=inc)
        self.total_job()
        self.runner = StubRunner({"messages": [{"id": 1, "items": [ref_item("Банан", 120, "banana")]}]})
        w = Worker(self.db, self.outbox, self.runner, dataclasses.replace(make_config(), reference=REF))
        asyncio.run(w.process(self.db.claim_job()))
        sent = json.loads(self.runner.calls[0]["content"][0]["text"])
        self.assertIn("banana", [r["ref_id"] for r in sent["reference_candidates"]])
        (it,) = self.diary.entries_of_day(ME, D)[0].items
        self.assertEqual((it.nutrition_source, it.ref_id, it.per100[0]), ("reference", "banana", 89.0))


class DishesTest(unittest.TestCase):
    def folder(self, dishes_rows, check_rows):
        import shutil
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        shutil.copy(paths.REFERENCE_DIR / "products.csv", d / "products.csv")
        # к проектным блюдам (нужны для классов) добавляются проверяемые строки
        (d / "dishes.csv").write_text((paths.REFERENCE_DIR / "dishes.csv").read_text(encoding="utf-8")
                                      + "".join(r + "\n" for r in dishes_rows), encoding="utf-8")
        (d / "dishes_check.csv").write_text((paths.REFERENCE_DIR / "dishes_check.csv").read_text(encoding="utf-8")
                                            + "".join(r + "\n" for r in check_rows), encoding="utf-8")
        return d

    def test_project_dishes_computed_and_validated(self):
        plov = REF.get("plov_pork")
        self.assertEqual((plov.kind, plov.dish_class, plov.basis), ("dish", "home_composite", "as_eaten"))
        self.assertAlmostEqual(plov.per100[0], 190.0, delta=0.5)                # из продуктов: сумма / вес готового
        self.assertGreaterEqual(len(REF.dishes), 50)
        self.assertEqual(set(REF.classes), set(reference.DISH_CLASSES))
        for c in REF.classes.values():
            self.assertTrue(reference.CLASS_CV_MIN <= c.cv <= reference.CLASS_CV_MAX)

    def test_unvalidated_or_deviating_dish_refused(self):
        row = "rice_dish,Рис,,rice,simple_cooked,rice_dry:100,300"               # 365/3 ≈ 122 ккал
        ok = self.folder([row], ["rice_dish,130,,a,"])
        self.assertIn("rice_dish", reference.load_reference(ok).dishes)
        for checks in ([], ["rice_dish,200,90,a,b"]):                          # нет сверки / > 20% от обоих
            with self.assertRaises(reference.ReferenceError_):
                reference.load_reference(self.folder([row], checks))
        for bad in ("rice_dish,Рис,,rice,simple_cooked,nothing:100,300",           # нет продукта
                    "rice_dish,Рис,,rice,space_food,rice_dry:100,300",             # нет класса
                    "rice_dish,Рис,,rice,simple_cooked,rice_dry:100,3000"):        # вес готового 30×
            with self.assertRaises(reference.ReferenceError_):
                reference.load_reference(self.folder([bad], ["rice_dish,130,,a,"]))

    def test_class_cv_from_variants_and_checks(self):
        # выборочный CV вариантов 100 и 140: 28,3 / 120 = 23,6% (деление на n − 1)
        self.assertAlmostEqual(reference._cv([100, 140]), 0.2357, places=4)
        # класс = среднеквадратичное по выборкам: варианты блюд + отклонения от сверки + разброс сверки
        dishes, families, checks = reference.load_dishes(paths.REFERENCE_DIR / "dishes.csv",
                                                         paths.REFERENCE_DIR / "dishes_check.csv", REF.products)
        cafe = [reference._cv([dishes[i].per100[0] for i in ids]) for (f, c), ids in families.items()
                if c == "cafe" and len(ids) > 1]
        for d in dishes.values():
            if d.dish_class == "cafe":
                v = checks[d.id]
                cafe.append(abs(d.per100[0] - sum(v) / len(v)) / (sum(v) / len(v)))
                if len(v) > 1:
                    cafe.append(reference._cv(v))
        expected = (sum(x * x for x in cafe) / len(cafe)) ** 0.5
        self.assertAlmostEqual(REF.classes["cafe"].cv, min(max(expected, 0.08), 0.40))
        self.assertEqual(REF.classes["cafe"].samples, len(cafe))


class ClassFlowTest(WorkerBase):
    def worker(self, *outcomes):
        w = super().worker(*outcomes)
        w.config = dataclasses.replace(make_config(), reference=REF)
        w.estimator.config = w.config
        return w

    def cat(self, name, per100, dish_class, **kw):
        r = raw_item(name, 200, how="stated", per100=per100, **kw)
        r["nutrition"]["dish_class"] = dish_class
        del r["nutrition"]["category_cv_pct"]
        r["fat_id"], r["fat_count"], r["unknowns"] = "fry_meat", None, []
        return r

    def test_out_of_class_range(self):
        self.add_msg(1, text="суп")
        self.step(self.worker(food(self.cat("Суп", (400, 10, 30, 20), "drinks"))))    # 400 ккал для напитка
        (it,) = self.diary.entries_of_day(ME, "2026-09-22")[0].items
        self.assertEqual(it.cv_content, 0.40)

    def test_category_cv_from_class_and_invalid_values(self):
        self.add_msg(1, text="торт и бургер")
        self.step(self.worker(food(self.cat("Торт", (300, 5, 15, 34), "bakery"),        # в пределах класса
                                   self.cat("Бургер", (900, 10, 10, 20), "cafe"))))     # 900 ккал: не сходится
        cake, burger = self.diary.entries_of_day(ME, "2026-09-22")[0].items
        self.assertEqual((cake.dish_class, cake.cv_content), ("bakery", REF.classes["bakery"].cv))
        self.assertEqual((burger.per100[0], burger.cv_content), (210.0, 0.40))           # ккал по Б/Ж/У, 40%

    def test_reference_dish_uses_class_cv_and_no_fat(self):
        self.add_msg(1, text="плов тарелка")
        self.step(self.worker(food(ref_item("Плов со свининой", 300, "plov_pork"))))
        (it,) = self.diary.entries_of_day(ME, "2026-09-22")[0].items
        self.assertEqual((it.ref_id, it.dish_class, it.cv_content, it.fat_id),
                         ("plov_pork", "home_composite", REF.classes["home_composite"].cv, None))
        self.assertAlmostEqual(it.per100[0], REF.get("plov_pork").per100[0])
