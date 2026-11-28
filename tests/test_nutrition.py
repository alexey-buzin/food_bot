"""Формулы алгоритма на примерах, посчитанных вручную."""
import math
import unittest

from bot.nutrition import Params, Portion, effective_mass, make_groups, point_values, summarize

P = Params()


def portion(name="Гречка", grams=150, how="stated", mass_basis="as_eaten", kcal=110, protein=4, carbs=21,
            basis="as_eaten", cv=0.15, method="none", group="other"):
    return Portion(name, grams, how, mass_basis, {"kcal": kcal, "protein": protein, "fat": 1.0, "carbs": carbs},
                   basis, cv, method, group)


class MassTest(unittest.TestCase):
    def test_stated_2_percent_min_2g(self):
        self.assertEqual(effective_mass(portion(grams=150), P), (150, 3.0))    # 2% от 150 = 3 г
        self.assertEqual(effective_mass(portion(grams=50), P), (50, 2.0))      # 2% = 1 г < 2 г → 2 г

    def test_estimated_30_percent(self):
        self.assertEqual(effective_mass(portion(grams=200, how="estimated"), P), (200, 60.0))

    def test_same_basis_no_yield(self):
        # Взвешено сырым, состав сырого — коэффициент выхода не нужен.
        p = portion(grams=200, mass_basis="raw", basis="raw", method="fry", group="meat")
        self.assertEqual(effective_mass(p, P), (200, 4.0))

    def test_raw_mass_cooked_values_uses_yield(self):
        # 200 г сырого мяса, состав жареного: 200·0,68 = 136 г; CV = √(0,02² + 0,10²) = 0,10198
        p = portion(grams=200, mass_basis="raw", basis="as_eaten", method="fry", group="meat")
        m, s = effective_mass(p, P)
        self.assertAlmostEqual(m, 136)
        self.assertAlmostEqual(s, 136 * math.sqrt(0.02 ** 2 + 0.10 ** 2))

    def test_cooked_mass_raw_values_divides(self):
        # 180 г варёных овощей, состав сырых: 180/0,9 = 200 г; CV потерь 6%
        p = portion(grams=180, mass_basis="as_eaten", basis="raw", method="boil", group="vegetables")
        m, s = effective_mass(p, P)
        self.assertAlmostEqual(m, 200)
        self.assertAlmostEqual(s, 200 * math.sqrt(0.02 ** 2 + 0.06 ** 2))


class GroupTest(unittest.TestCase):
    def test_single_item(self):
        # K = 150·110/100 = 165; CV_K = √(0,02² + 0,15²) → σ = 165·0,15133 = 24,97
        (g,) = make_groups([portion()], P)
        self.assertAlmostEqual(g.values["kcal"].point, 165)
        self.assertAlmostEqual(g.values["kcal"].sigma, 165 * math.sqrt(0.02 ** 2 + 0.15 ** 2))
        self.assertAlmostEqual(point_values(portion(), P)["protein"], 6)

    def test_repeat_masses_add_content_correlated(self):
        # Два раза по ~100 г (оценка, σ=30 г), c=200, CV=10%:
        # m=200, σ²_m = 900+900; K=400; σ² = (2)²·1800 + (400·0,1)² = 7200 + 1600 → σ = 93,81
        ps = [portion("Котлета", 100, "estimated", kcal=200, cv=0.10), portion("котлета ", 100, "estimated", kcal=200, cv=0.10)]
        (g,) = make_groups(ps, P)
        self.assertEqual(g.grams, 200)
        self.assertTrue(g.mass_estimated)
        self.assertAlmostEqual(g.values["kcal"].point, 400)
        self.assertAlmostEqual(g.values["kcal"].sigma, math.sqrt(7200 + 1600))

    def test_different_products_independent(self):
        s = summarize([portion("Гречка"), portion("Курица", 100, kcal=165, cv=0.10)], P)
        g1, g2 = s.groups
        expected = math.sqrt(g1.values["kcal"].sigma ** 2 + g2.values["kcal"].sigma ** 2)
        self.assertAlmostEqual(s.totals["kcal"].sigma, expected)
        self.assertAlmostEqual(s.totals["kcal"].point, 165 + 165)


class KRuleTest(unittest.TestCase):
    def test_wide_k_when_few_groups(self):
        self.assertEqual(summarize([portion()], P).k, 2.5)

    def test_normal_k_when_five_precise_groups(self):
        ps = [portion(f"Продукт {i}", 100, cv=0.10) for i in range(5)]   # CV_K = √(0,02²+0,1²) ≈ 10,2%
        self.assertEqual(summarize(ps, P).k, 1.96)

    def test_wide_k_when_one_group_imprecise(self):
        ps = [portion(f"Продукт {i}", 100, cv=0.10) for i in range(4)] + [portion("Оценка", 100, "estimated", cv=0.10)]
        self.assertEqual(summarize(ps, P).k, 2.5)

    def test_ci_lower_bound_not_negative(self):
        s = summarize([portion(grams=10, how="estimated", cv=0.40)], P)
        lo, hi = s.ci("kcal")
        self.assertEqual(lo, 0.0)
        self.assertGreater(hi, s.totals["kcal"].point)


class ParamsTest(unittest.TestCase):
    def test_content_cv(self):
        self.assertEqual(P.content_cv("label", "dairy", None), 0.065)
        self.assertEqual(P.content_cv("web", "sauce", None), 0.09)
        self.assertEqual(P.content_cv("category", "other", 0.05), 0.10)    # ограничение снизу
        self.assertEqual(P.content_cv("category", "other", 0.90), 0.40)    # и сверху

    def test_from_config_section(self):
        import configparser
        ini = configparser.ConfigParser()
        ini.read_string("[algorithm]\nmass_cv_estimated = 25\nyield_fish = 0.75\nlabel_cv_snack = 12\n")
        prm = Params.from_section(ini["algorithm"])
        self.assertAlmostEqual(prm.mass_cv_estimated, 0.25)
        self.assertAlmostEqual(prm.yield_fish, 0.75)
        self.assertAlmostEqual(prm.label_cv["snack"], 0.12)
        self.assertAlmostEqual(prm.mass_cv_stated, 0.02)  # не заданное — по умолчанию


if __name__ == "__main__":
    unittest.main()
