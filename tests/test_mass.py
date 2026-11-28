import dataclasses
import tempfile
import unittest
from pathlib import Path

from bot import mass, paths
from bot.claude_runner import ClaudeError
from bot.diary import Item
from bot.nutrition import Params, effective_mass, portion_from_item
from tests.helpers import ME, make_config
from tests.test_worker import WorkerBase, answer, food, raw_item

TABLES = mass.load_tables(paths.MASS_FILE)
PRM = Params()


def obs(**kw):
    base = {"index": 0, "method": "guess", "unit_id": None, "count": None, "size": None, "support_id": None,
            "length_frac": None, "width_frac": None, "height_cm": None, "shape": None, "vessel_id": None,
            "fill": None, "density_id": None, "guess_grams": None}
    base.update(kw)
    return base


class TablesTest(unittest.TestCase):
    def write(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "m.ini"
        path.write_text(text, encoding="utf-8")
        return path

    def test_project_file_is_valid(self):
        self.assertEqual(TABLES.supports["plate"], (26.0, "обычная тарелка"))
        self.assertEqual(TABLES.sizes["large"], 1.3)
        self.assertGreater(len(TABLES.units), 30)

    def test_broken_files_rejected(self):
        good = paths.MASS_FILE.read_text(encoding="utf-8")
        for bad in (good.replace("plate = 26 | обычная тарелка", "Plate! = 26 | тарелка"),
                    good.replace("plate = 26 | обычная тарелка", "plate = 26"),
                    good.replace("plate = 26 | обычная тарелка", "plate = много | тарелка"),
                    good.replace("plate = 26 |", "plate = 2600 |"),
                    good.replace("[sizes]", "[sizes_x]"),
                    "мусор"):
            with self.assertRaises(mass.MassTablesError, msg=bad[:40]):
                mass.load_tables(self.write(bad))
        with self.assertRaises(mass.MassTablesError):
            mass.load_tables(Path("/нет/такого.ini"))

    def test_schema_ids_only_from_tables(self):
        props = mass.schema(TABLES)["properties"]["measurements"]["items"]["properties"]
        self.assertIn("cutlet", props["unit_id"]["enum"])
        self.assertIn(None, props["unit_id"]["enum"])
        self.assertEqual(set(props["size"]["enum"]) - {None}, {"small", "normal", "large"})
        self.assertNotIn("reference", str(mass.schema(TABLES)))


class ComputeTest(unittest.TestCase):
    def go(self, view="angle", **kw):
        return mass.compute(obs(**kw), view, "Плов", TABLES, PRM)

    def test_units(self):
        m = self.go(method="units", unit_id="cutlet", count=2, size="normal")
        self.assertEqual((m.grams, m.method, m.cv), (180.0, "units", 0.15))
        self.assertEqual(m.note, "Плов ~180 г — 2 шт. по ~90 г (котлета) (±15%)")
        big = self.go(method="units", unit_id="cutlet", count=1, size="large")
        self.assertEqual(big.grams, 117.0)

    def test_mound_and_view(self):
        kw = dict(method="mound", support_id="plate", length_frac=0.5, width_frac=0.4, height_cm=3, shape="mound",
                  density_id="porridge")
        m = self.go("angle", **kw)                    # π/8 · 13 · 10,4 · 3 · 0,85 ≈ 135
        self.assertEqual((m.grams, m.cv), (135.0, 0.22))
        self.assertIn("горка ~13×10×3 см", m.note)
        self.assertIn("обычная тарелка ~26 см", m.note)
        self.assertEqual(self.go("top", **kw).cv, 0.35)
        self.assertEqual(self.go("side", **kw).cv, 0.22)
        layer = self.go(**{**kw, "shape": "layer"})
        self.assertAlmostEqual(layer.grams, 270, delta=1)
        self.assertGreater(self.go(**{**kw, "shape": "block"}).grams, layer.grams)

    def test_vessel(self):
        m = self.go(method="vessel", vessel_id="soup_bowl", fill=0.8, density_id="soup")
        self.assertEqual((m.grams, m.cv), (360.0, 0.22))
        self.assertIn("суповая тарелка, заполнено ~80%", m.note)

    def test_guess_and_keep(self):
        m = self.go(method="guess", guess_grams=250)
        self.assertEqual((m.grams, m.cv), (250.0, 0.40))
        self.assertIsNone(self.go(method="keep"))

    def test_bad_observations_rejected(self):
        self.assertIsNone(self.go(method="units", unit_id="нет", count=2, size="normal"))
        self.assertIsNone(self.go(method="units", unit_id="egg", count=None, size="normal"))
        self.assertIsNone(self.go(method="mound", support_id="plate", length_frac=0.5, width_frac=0.4,
                                  height_cm=3, shape="mound", density_id=None))
        self.assertIsNone(self.go(method="vessel", vessel_id="soup_bowl", fill=None, density_id="soup"))
        self.assertIsNone(self.go(method="guess", guess_grams=None))
        self.assertIsNone(self.go(method="units", unit_id="egg", count=50, size="large"))    # 3575 г — слишком много
        self.assertIsNone(self.go(method="mound", support_id="plate", length_frac=0.02, width_frac=0.02,
                                  height_cm=0.2, shape="mound", density_id="porridge"))      # почти ноль
        self.assertIsNone(self.go(method="волшебство"))
        self.assertIsNone(self.go(method="units", unit_id="egg", count="много", size="normal"))


def item(name="Плов", grams=200.0, method=None, cv=None, note=None, how="estimated"):
    return Item(name, grams, how == "estimated", grams * 2, 10, 5, 30, mass_how=how, per100=(200, 5, 3, 25),
                cv_content=0.2, mass_cv=cv, mass_method=method, mass_note=note)


class CarryTest(unittest.TestCase):
    def test_carry_keeps_measurement_for_same_grams(self):
        old = [item(grams=280, method="mound", cv=0.22, note="Плов ~280 г — горка")]
        new = mass.carry_measured([item(grams=285)], old, PRM)
        self.assertEqual((new[0].grams, new[0].mass_cv, new[0].mass_method), (280, 0.22, "mound"))
        self.assertAlmostEqual(new[0].kcal, 280 * 2, delta=0.5)        # 200 ккал/100 г

    def test_carry_skipped_when_changed_or_stated_or_other_name(self):
        old = [item(grams=280, method="mound", cv=0.22, note="n")]
        for new in (item(grams=400), item(grams=280, how="stated"), item(name="Суп", grams=280)):
            self.assertIsNone(mass.carry_measured([new], old, PRM)[0].mass_method)

    def test_sigma_uses_mass_cv(self):
        it = item(grams=280, method="mound", cv=0.22, note="n")
        self.assertAlmostEqual(effective_mass(portion_from_item(it), PRM)[1], 280 * 0.22)
        self.assertAlmostEqual(effective_mass(portion_from_item(item(grams=280)), PRM)[1], 280 * 0.30)


class PhotoFlowTest(WorkerBase):
    def setUp(self):
        super().setUp()
        self._base = tempfile.TemporaryDirectory()
        self.addCleanup(self._base.cleanup)
        self.rel = "по дням/2026-09-22/фото/12-53-20_1.jpg"
        img = paths.archive_path("Тест Первый", self.rel, base=Path(self._base.name))
        img.parent.mkdir(parents=True)
        img.write_bytes(b"\xff\xd8fakejpeg")

    def photo(self, message_id=1, text="плов"):
        self.add_msg(message_id, kind="photo", photo_file_id=f"f{message_id}", photo_status="pending", text=text)
        self.db.photo_done(message_id, self.rel)

    def worker(self, *outcomes):
        w = super().worker(*outcomes)
        w.config = dataclasses.replace(make_config(), mass=TABLES)
        w.estimator.config = w.config
        w.archive_base = Path(self._base.name)
        return w

    def mound(self, **kw):
        base = obs(method="mound", support_id="plate", length_frac=0.5, width_frac=0.4, height_cm=3, shape="mound",
                   density_id="porridge")
        return {"view": "angle", "measurements": [{**base, **kw}]}

    def test_estimated_mass_on_photo_is_measured(self):
        self.photo()
        w = self.worker(food(raw_item("Плов", 300, how="estimated")), self.mound())
        self.step(w)
        self.assertEqual([c["purpose"] for c in self.runner.calls], ["estimate_label", "estimate_mass"])
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        it = entry.items[0]
        self.assertEqual((it.grams, it.mass_cv, it.mass_method), (135.0, 0.22, "mound"))
        self.assertTrue(it.grams_estimated)
        self.assertIn("горка", it.mass_note)
        reply = self.replies()[0]
        self.assertIn("Масса по фото: Плов ~135 г — горка", reply["text"])
        # тот же продукт в запросе второго вызова: только название, без граммов первого вызова
        payload = self.runner.calls[1]["content"][0]["text"]
        self.assertIn('"name": "Плов"', payload)
        self.assertNotIn("300", payload)
        self.assertEqual(self.runner.calls[1]["content"][1]["type"], "image")

    def test_no_second_call_when_not_needed(self):
        self.photo()                                                            # масса названа
        self.step(self.worker(food(raw_item("Плов", 300, how="stated"))))
        self.assertEqual(len(self.runner.calls), 1)
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        self.assertEqual((entry.items[0].grams, entry.items[0].mass_cv, entry.items[0].mass_method),
                         (300.0, None, None))
        self.assertNotIn("Масса по фото", self.replies()[0]["text"])

    def test_no_second_call_without_photo(self):
        self.add_msg(1, text="плов тарелка")
        self.step(self.worker(food(raw_item("Плов", 300, how="estimated"))))
        self.assertEqual(len(self.runner.calls), 1)
        self.assertIsNone(self.diary.entries_of_day(ME, "2026-09-22")[0].items[0].mass_cv)

    def test_no_second_call_when_tables_off(self):
        self.photo()
        w = self.worker(food(raw_item("Плов", 300, how="estimated")))
        w.config = w.estimator.config = make_config()                           # mass=None
        self.step(w)
        self.assertEqual(len(self.runner.calls), 1)

    def assert_first_estimate_kept(self, outcome):
        self.photo()
        self.step(self.worker(food(raw_item("Плов", 300, how="estimated")), outcome))
        it = self.diary.entries_of_day(ME, "2026-09-22")[0].items[0]
        self.assertEqual((it.grams, it.mass_cv, it.mass_method), (300.0, None, None))
        self.assertEqual(len(self.replies()), 1)                        # ответ пришёл всё равно

    def test_timeout_keeps_first_estimate(self):
        self.assert_first_estimate_kept(ClaudeError("timeout"))

    def test_rate_limit_keeps_first_estimate(self):
        self.assert_first_estimate_kept(ClaudeError("rate_limit"))

    def test_unknown_id_keeps_first_estimate(self):
        self.assert_first_estimate_kept(
            {"view": "top", "measurements": [obs(method="units", unit_id="нет", count=1, size="normal")]})

    def test_keep_method_keeps_first_estimate(self):
        self.assert_first_estimate_kept({"view": "top", "measurements": [obs(method="keep")]})

    def test_second_call_counted_in_hourly_limit(self):
        self.photo()
        self.step(self.worker(food(raw_item("Плов", 300, how="estimated")), self.mound()))
        self.assertEqual(self.db.claude_calls_since(0)[0], 2)

    def clarify(self, entry_id, name, grams, message_id):
        self.add_msg(message_id, text="уточнение")
        self.step(self.worker(answer("clarification", raw_item(name, grams, how="estimated"), target=entry_id)))
        return self.diary.get_entry(ME, entry_id).items[0]

    def test_clarification_keeps_measured_mass(self):
        self.photo()
        self.step(self.worker(food(raw_item("Плов", 300, how="estimated")), self.mound()))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        new = self.clarify(entry.id, "Плов", 138, 2)                # модель оставила почти те же граммы
        self.assertEqual((new.grams, new.mass_cv, new.mass_method), (135.0, 0.22, "mound"))
        self.assertEqual(len(self.runner.calls), 1)                   # второго вызова у уточнения нет
        self.assertNotIn("Масса по фото", self.replies()[-1]["text"])

    def test_clarification_with_changed_mass_drops_measurement(self):
        self.photo()
        self.step(self.worker(food(raw_item("Плов", 300, how="estimated")), self.mound()))
        (entry,) = self.diary.entries_of_day(ME, "2026-09-22")
        new = self.clarify(entry.id, "Плов", 250, 2)                # массу изменили намеренно
        self.assertEqual((new.grams, new.mass_cv, new.mass_method), (250.0, None, None))
