import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from bot import energy_goal, render
from bot.config import EnergyAccount, EnergySettings
from bot.nutrition import Params, Portion, summarize
from tests.helpers import ME, NAMES, TempDb, make_config

RHO = 7000.0
ACCOUNT = EnergyAccount(175.0, date(1990, 1, 1))
SETTINGS = EnergySettings()
GIRTHS = ("date,time,site,unit,value1,value2,value3,comment\n"
          "{d},,вес,кг,100,,,\n{d},,талия_узкая,см,101.5,,,\n{d},,шея,см,42,,,\n")


def synthetic(days: int, e_true: float = 2800.0, start: str = "2026-06-01", seed: int = 1,
              noise: float = 0.15, hidden: "dict | None" = None) -> "tuple[dict, dict]":
    """Еда ~ N(2400, 300), вес по балансу энергии с ρ = 7000 + шум. hidden — дата → ккал, которые съедены,
    но не записаны (дня нет в питании)."""
    rng = np.random.default_rng(seed)
    d0 = date.fromisoformat(start)
    food, weights, m = {}, {}, 100.0
    for i in range(days):
        day = (d0 + timedelta(days=i)).isoformat()
        weights[day] = round(m + rng.normal(0, noise), 2)
        kcal = float(rng.normal(2400, 300))
        if hidden and day in hidden:
            kcal = hidden[day]
        else:
            food[day] = kcal
        m += (kcal - e_true) / RHO
    return food, weights


class ComputeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.girths = Path(self.tmp.name) / "измерения тела.csv"
        self.girths.write_text(GIRTHS.format(d="2026-06-01"), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_too_few_points_not_run(self):
        food, weights = synthetic(20)
        row = energy_goal.compute(food, weights, self.girths, ACCOUNT, SETTINGS, "2026-06-21")
        self.assertEqual(row["status"], "insufficient")
        self.assertEqual(row["points"], 20)
        self.assertNotIn("e_mean", row)

    def test_point_needs_weight_and_food(self):
        food, weights = synthetic(30)
        for d in list(food)[:10]:
            del food[d]                          # 10 дней без питания — не точки
        row = energy_goal.compute(food, weights, self.girths, ACCOUNT, SETTINGS, "2026-07-01")
        self.assertEqual((row["status"], row["points"]), ("insufficient", 20))

    def test_goal_is_share_of_mean_expenditure(self):
        food, weights = synthetic(60)
        row = energy_goal.compute(food, weights, self.girths, ACCOUNT, SETTINGS, "2026-07-31")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["points"], 42)
        self.assertEqual(row["window_start"], "2026-06-19")    # 42-я точка с конца (данные по 30.07)
        self.assertEqual(row["window_end"], "2026-07-30")
        self.assertLess(abs(row["e_mean"] - 2800), 250)
        self.assertLess(row["e_low"], row["e_mean"])
        self.assertGreater(row["e_high"], row["e_mean"])
        self.assertAlmostEqual(row["kcal_low"], 0.7 * row["e_mean"])
        self.assertAlmostEqual(row["kcal_high"], 0.9 * row["e_mean"])
        self.assertTrue(np.isfinite(row["e_now"]))

    def test_data_of_the_goal_day_not_used(self):
        food, weights = synthetic(60)
        a = energy_goal.compute(food, weights, self.girths, ACCOUNT, SETTINGS, "2026-07-20")
        food2 = {k: (v if k < "2026-07-19" else 9000.0) for k, v in food.items()}
        weights2 = {k: (v if k < "2026-07-20" else 50.0) for k, v in weights.items()}
        b = energy_goal.compute(food2, weights2, self.girths, ACCOUNT, SETTINGS, "2026-07-20")
        self.assertAlmostEqual(a["e_mean"], b["e_mean"], places=6)   # еда 19.07 в оценку не входит (вес 20.07)

    def test_long_food_gap_is_a_break_not_filled(self):
        # 21 день без записей, а ели много: вес за пропуск вырос на ~10 кг. Заполнение соседями решило бы,
        # что расход упал; разрыв не связывает вес через пропуск с балансом энергии.
        gap = [(date(2026, 7, 1) + timedelta(days=i)).isoformat() for i in range(21)]
        food, weights = synthetic(80, seed=3, hidden={d: 6000.0 for d in gap})
        row = energy_goal.compute(food, weights, self.girths, ACCOUNT, SETTINGS, "2026-08-20")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["points"], 42)
        self.assertLess(row["window_start"], gap[0])           # окно по календарю накрывает пропуск
        self.assertTrue(any("разрыв" in n for n in row["details"]["notes"]))
        self.assertLess(abs(row["e_mean"] - 2800), 300)

    def test_short_gap_is_filled(self):
        food, weights = synthetic(50)
        for d in ("2026-07-01", "2026-07-02"):
            del food[d]
        row = energy_goal.compute(food, weights, self.girths, ACCOUNT, SETTINGS, "2026-07-21")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["details"]["food_filled"], 2)
        self.assertFalse(any("разрыв" in n for n in row["details"]["notes"]))

    def test_no_girths_file_is_error(self):
        food, weights = synthetic(30)
        row = energy_goal.compute(food, weights, Path(self.tmp.name) / "нет.csv", ACCOUNT, SETTINGS, "2026-07-01")
        self.assertEqual(row["status"], "error")
        self.assertIn("измерения тела", row["details"]["error"])

    def test_female_not_estimated(self):
        food, weights = synthetic(30)
        row = energy_goal.compute(food, weights, None, replace(ACCOUNT, sex="ж"), SETTINGS, "2026-07-01")
        self.assertEqual(row["status"], "error")
        self.assertIn("только для мужчин", row["details"]["error"])


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone(timedelta(hours=3))).timestamp())


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / NAMES[ME]).mkdir()
        (base / NAMES[ME] / "измерения тела.csv").write_text(GIRTHS.format(d="2026-06-01"), encoding="utf-8")
        self.base = base
        self.config = replace(make_config(), energy_accounts={ME: ACCOUNT})

    def tearDown(self):
        self.tmp.cleanup()

    def fill(self, db, days=40):
        from bot.weight import Weights
        food, weights = synthetic(days)
        w = Weights(db)
        for d, kg in weights.items():
            w.add(ME, 0, d, at(d + "T08:00:00"), kg)
        db.conn.execute("UPDATE weights SET created_at = 1000, updated_at = 1000")   # внесено давно
        return food

    def total_job(self, db, day):
        db.add_incoming(job_type="day_total", job_payload={"date": day, "trigger": "auto"},
                        chat_id=ME, message_id=-int(day.replace("-", "")), edit_date=1, user_id=ME, sent_at=1,
                        local_date=day, kind="command", text=f"/total {day} (авто)")

    def run_update(self, db, moment):
        return asyncio.run(energy_goal.update_goals(db, self.config, moment=at(moment), archive_base=self.base))

    def test_once_per_day_and_waits_for_yesterdays_total(self):
        with TempDb() as db:
            food = self.fill(db)
            # еда — напрямую из подмены загрузки (дневник с записями здесь не нужен)
            orig = energy_goal.load_inputs
            energy_goal.load_inputs = lambda db_, owner: (food, energy_goal.Weights(db_).day_weights(owner))
            try:
                self.total_job(db, "2026-07-05")
                self.assertEqual(self.run_update(db, "2026-07-06T05:30:00"), 0)   # итог вчера ещё не посчитан
                db.conn.execute("UPDATE jobs SET status = 'done'")
                self.assertEqual(self.run_update(db, "2026-07-06T05:40:00"), 1)
                self.assertEqual(self.run_update(db, "2026-07-06T20:00:00"), 0)   # уже есть на этот день
                # до auto_total_hour «сегодня» — ещё вчерашний день, новой цели нет
                self.assertEqual(self.run_update(db, "2026-07-07T04:30:00"), 0)
            finally:
                energy_goal.load_inputs = orig
            row = db.conn.execute("SELECT * FROM energy_goals").fetchone()
            self.assertEqual((row["local_date"], row["status"], row["points"]), ("2026-07-06", "ok", 35))
            g = energy_goal.goal_for(db, ME, "2026-07-08")       # следующих оценок нет — действует последняя
            self.assertEqual(g.local_date, "2026-07-06")
            self.assertAlmostEqual(g.kcal[0], 0.7 * row["e_mean"])
            self.assertIsNone(energy_goal.goal_for(db, ME, "2026-07-05"))

    def test_recomputed_after_past_day_changes_and_its_total(self):
        from bot.weight import Weights
        with TempDb() as db:
            food = self.fill(db)
            orig = energy_goal.load_inputs
            energy_goal.load_inputs = lambda db_, owner: (food, energy_goal.Weights(db_).day_weights(owner))
            try:
                self.assertEqual(self.run_update(db, "2026-07-06T06:00:00"), 1)
                first = db.conn.execute("SELECT * FROM energy_goals").fetchone()
                db.conn.execute("UPDATE energy_goals SET created_at = 2000")          # посчитано «давно»
                self.assertEqual(self.run_update(db, "2026-07-06T07:00:00"), 0)   # ничего не менялось
                # сегодняшний вес — не повод: в цель сегодняшнего дня он не входит
                Weights(db).add(ME, 0, "2026-07-06", at("2026-07-06T08:00:00"), 90.0)
                self.assertEqual(self.run_update(db, "2026-07-06T08:00:00"), 0)
                # дописали вчерашнее (после ручного /total), итог вчера поставлен в очередь — ждём его
                Weights(db).add(ME, 0, "2026-07-05", at("2026-07-06T09:00:00"), 80.0)
                food["2026-07-04"] = 5000.0
                self.total_job(db, "2026-07-05")
                self.assertEqual(self.run_update(db, "2026-07-06T09:05:00"), 0)
                db.conn.execute("UPDATE jobs SET status = 'done'")
                self.assertEqual(self.run_update(db, "2026-07-06T09:15:00"), 1)
            finally:
                energy_goal.load_inputs = orig
            rows = db.conn.execute("SELECT * FROM energy_goals").fetchall()
            self.assertEqual(len(rows), 1)                                        # строка дня заменена
            self.assertNotAlmostEqual(rows[0]["e_mean"], first["e_mean"], places=0)
            self.assertGreater(rows[0]["created_at"], 2000)

    def test_insufficient_latest_means_no_goal(self):
        with TempDb() as db:
            for d, status in (("2026-07-01", "ok"), ("2026-07-02", "insufficient")):
                energy_goal.save(db, ME, d, {"status": status, "points": 30, "e_mean": 3000, "e_now": 3000,
                                             "kcal_low": 2100, "kcal_high": 2700,
                                             "details": {"share": [0.7, 0.9]}})
            self.assertIsNotNone(energy_goal.goal_for(db, ME, "2026-07-01"))
            self.assertIsNone(energy_goal.goal_for(db, ME, "2026-07-03"))


class RenderTest(unittest.TestCase):
    def summary(self, kcal):
        p = Portion("Еда", 100, "stated", "as_eaten", {"kcal": kcal, "protein": 10, "fat": 1, "carbs": 1},
                    "as_eaten", 0.05)
        return summarize([p], Params())

    def goal(self):
        return energy_goal.EnergyGoal("2026-07-01", (2100, 2700), 3000, 2900, 3100, 3050, (0.7, 0.9))

    def lines(self, kcal, energy):
        s = self.summary(kcal)
        _, report = render.day_total_reply("2026-07-01", s, s, make_config().goals[ME], [], "auto", energy)
        return report["lines"]

    def test_energy_goal_replaces_config_kcal_goal(self):
        lines = self.lines(2500, self.goal())
        self.assertIn("Цель по калориям 2100–2700 ккал (70–90 % среднего расхода 3000 ккал): в пределах", lines)
        self.assertTrue(any(line.startswith("Цель по белку") for line in lines))
        self.assertFalse(any("2000–2750" in line for line in lines))
        self.assertFalse(any("текущего расхода" in line for line in lines))

    def test_above_current_expenditure_shown(self):
        lines = self.lines(3200, self.goal())
        self.assertIn("⚠️ Больше текущего расхода (3050 ккал) на 150 ккал", lines)
        self.assertIn("Цель по калориям 2100–2700 ккал (70–90 % среднего расхода 3000 ккал): превышена на 500 ккал",
                      lines)

    def test_without_energy_goal_config_goal(self):
        lines = self.lines(2500, None)
        self.assertIn("Цель по калориям 2000–2750 ккал: в пределах", lines)


if __name__ == "__main__":
    unittest.main()
