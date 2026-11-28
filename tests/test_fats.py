import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

from bot import fats, mass, paths
from bot.diary import Item
from bot.estimator import ESTIMATE_SCHEMA
from bot.nutrition import Params, effective_mass, portion_from_item
from tests.helpers import ME, make_config
from tests.test_day_total import D, DayTotalBase
from tests.test_worker import WorkerBase, answer, food, raw_item

TABLES = mass.load_tables(paths.MASS_FILE)


def cat(name="Котлета", grams=200, fat_id="fry_meat", fat_count=None, **kw):
    r = raw_item(name, grams, how="stated", **kw)
    r["fat_id"], r["fat_count"] = fat_id, fat_count
    return r


class FatTablesTest(unittest.TestCase):
    def test_project_table_complete(self):
        self.assertEqual(set(TABLES.fats), set(fats.FAT_IDS))
        self.assertEqual(TABLES.fats["mayo_spoon"].mode, "each")
        self.assertEqual(TABLES.fats["fry_meat"].cv, 0.5)

    def test_schema_has_fat_fields(self):
        props = ESTIMATE_SCHEMA["properties"]["items"]["items"]["properties"]
        self.assertEqual(props["fat_id"]["enum"], ["none", *fats.FAT_IDS])
        self.assertIn("fat_count", ESTIMATE_SCHEMA["properties"]["items"]["items"]["required"])

    def test_bad_rows_rejected(self):
        good = "4 | per100 | 899/0/99.9/0 | 50 | Масло"
        self.assertEqual(fats.parse_fat("x", good).amount, 4)
        for bad in ("4 | per100 | 899/0/99.9/0 | 50", "4 | daily | 899/0/99.9/0 | 50 | М",
                    "много | per100 | 899/0/99.9/0 | 50 | М", "4 | per100 | 899/0/99.9 | 50 | М",
                    "4 | per100 | 899/0/20/0 | 50 | М", "4 | per100 | 899/0/99.9/0 | 0 | М",
                    "400 | per100 | 899/0/99.9/0 | 50 | М"):
            with self.assertRaises(ValueError, msg=bad):
                fats.parse_fat("x", bad)

    def test_missing_row_rejected(self):
        text = paths.MASS_FILE.read_text(encoding="utf-8").replace("mayo_spoon =", "mayo_spoon_x =")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.ini"
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(mass.MassTablesError):
                mass.load_tables(path)


class FatFlowTest(WorkerBase):
    def worker(self, *outcomes):
        w = super().worker(*outcomes)
        w.config = dataclasses.replace(make_config(), mass=TABLES)
        w.estimator.config = w.config
        return w

    def items(self):
        return self.diary.entries_of_day(ME, "2026-09-22")[0].items

    def test_fry_adds_separate_line(self):
        self.add_msg(1, text="котлеты жареные 200 г")
        self.step(self.worker(food(cat())))
        base, fat = self.items()
        self.assertEqual((base.name, base.fat_id, base.fat_count), ("Котлета", "fry_meat", None))
        self.assertEqual((fat.name, fat.grams, fat.mass_method, fat.mass_cv), ("Масло при жарке", 8.0, "fat", 0.5))
        self.assertAlmostEqual(fat.kcal, 8 * 8.99, delta=0.1)
        self.assertAlmostEqual(fat.fat_g, 8 * 0.999, delta=0.01)
        self.assertIn("Масло при жарке", self.replies()[0]["text"])

    def test_spoons_and_count(self):
        self.add_msg(1, text="салат 150 г с двумя ложками масла")
        self.step(self.worker(food(cat("Салат", 150, "oil_spoon", 2))))
        base, fat = self.items()
        self.assertEqual((fat.name, fat.grams), ("Масло (заправка)", 26.0))
        self.assertEqual(base.fat_count, 2.0)

    def test_no_fat_for_memory_label_and_none(self):
        pid = self.memory.upsert(ME, "Творог", None, (121, 18, 0.6, 3), "as_eaten", "label", "dairy")
        self.add_msg(1, text="творог 100, каша 200, блин 100")
        self.step(self.worker(food(
            cat("Творог", 100, "fry_meat", source="memory", memory_id=pid, per100=(121, 18, 0.6, 3), ptype="dairy"),
            cat("Каша", 200, "butter_piece", 1, source="label", per100=(90, 3, 2, 15)),
            cat("Блин", 100, "none"))))
        names = [i.name for i in self.items()]
        self.assertEqual(names, ["Творог", "Каша", "Блин"])                   # ни одной строки жира
        self.assertTrue(all(i.fat_id is None for i in self.items()))

    def test_no_fat_when_tables_missing_or_unknown_id(self):
        self.add_msg(1, text="котлета 200 г")
        w = self.worker(food(cat(fat_id="fry_meat")))
        w.config = w.estimator.config = make_config()
        self.step(w)
        self.assertEqual(len(self.items()), 1)

    def test_clarification_keeps_and_regenerates_fat(self):
        self.add_msg(1, text="котлеты 200 г")
        w = self.worker(food(cat()))
        self.step(w)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.add_msg(2, text="было 250 г")
        w = self.worker(answer("clarification", cat(grams=250), target=entry.id))
        self.step(w)
        ctx = json.loads(self.runner.calls[0]["content"][0]["text"])
        listed = ctx["recent_entries"][0]["items"]
        self.assertEqual([i["name"] for i in listed], ["Котлета"])            # строки жира в контексте нет
        self.assertEqual(listed[0]["fat_id"], "fry_meat")
        base, fat = self.items()
        self.assertEqual((base.grams, fat.grams), (250.0, 10.0))              # жир пересчитан по новой массе

    def test_sigma_uses_line_cv(self):
        it = Item("Масло при жарке", 10, True, 90, 0, 10, 0, mass_how="estimated", per100=(899, 0, 99.9, 0),
                  cv_content=0.03, mass_cv=0.5, mass_method="fat")
        self.assertAlmostEqual(effective_mass(portion_from_item(it), Params())[1], 5.0)


class FatDayTotalTest(DayTotalBase):
    def run_job(self, *outcomes):
        import asyncio
        from bot.worker import Worker
        from tests.test_worker import StubRunner
        self.runner = StubRunner(*outcomes)
        w = Worker(self.db, self.outbox, self.runner, dataclasses.replace(make_config(), mass=TABLES))
        job = self.db.claim_job()
        asyncio.run(w.process(job))

    def test_text_entry_fat_regenerated_and_photo_recorded_without_fat_rows(self):
        base = Item("Котлета", 200, False, 400, 30, 20, 10, mass_how="stated", per100=(200, 15, 10, 5),
                    cv_content=0.2, fat_id="fry_meat")
        line = Item("Масло при жарке", 8, True, 72, 0, 8, 0, mass_how="estimated", per100=(899, 0, 99.9, 0),
                    cv_content=0.03, mass_cv=0.5, mass_method="fat")
        self.food_msg(1, "котлеты жареные 200 г", [base, line])
        inc = self.db.add_incoming(chat_id=ME, message_id=2, user_id=ME, sent_at=1790100002, local_date=D,
                                   kind="photo", text="картошка", photo_path="x/1.jpg", photo_status="done")
        pbase = Item("Картошка", 300, True, 500, 6, 20, 70, mass_how="estimated", per100=(160, 2, 6, 23),
                     cv_content=0.2, fat_id="fry_potato")
        pline = Item("Масло при жарке", 24, True, 216, 0, 24, 0, mass_how="estimated", per100=(899, 0, 99.9, 0),
                     cv_content=0.03, mass_cv=0.5, mass_method="fat")
        self.diary.create_entry(ME, D, 1790100002, [pbase, pline], incoming_id=inc)
        self.total_job()
        from tests.test_worker import raw_item as ri
        r = ri("Котлета", 200, how="stated")
        r["fat_id"], r["fat_count"] = "fry_meat", None
        self.run_job({"messages": [{"id": 1, "items": [r]}, {"id": 2, "items": []}]})
        payload = json.loads(self.runner.calls[0]["content"][0]["text"])
        recorded = payload["messages"][1]["recorded"]
        self.assertEqual([x["name"] for x in recorded], ["Картошка"])         # строка жира не передаётся
        self.assertEqual(recorded[0]["fat_id"], "fry_potato")
        e1, e2 = self.diary.entries_of_day(ME, D)
        self.assertEqual([i.name for i in e1.items], ["Котлета", "Масло при жарке"])
        self.assertEqual(e1.items[1].grams, 8.0)
        self.assertEqual([i.name for i in e2.items], ["Картошка", "Масло при жарке"])   # замороженная запись цела
