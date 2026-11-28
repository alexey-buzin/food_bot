"""Вычисления по алгоритму пользователя: масса, CV, группировка, доверительные интервалы.

Claude только распознаёт (что за продукт, масса и откуда она известна, состав на
100 г и его источник). Все числа считает этот модуль — одинаково каждый раз.

Формулы (из инструкции пользователя):
    K = m·c/100, P = m·p/100
    CV_K = √(CV_m² + CV_c²), σ_K = K·CV_K (для белка и углеводов так же)
    Повтор продукта (одинаковое название): массы складываются, σ²_m = Σσ²_mᵢ
      (массы независимы), состав общий (r = 1) — формула применяется к группе один раз.
    Разные продукты независимы: σ² = Σσ²_g.
    ДИ = K ± k·σ, k = 1,96 если групп ≥ 5 и у каждой CV_K ≤ 15%, иначе k = 2,5.
"""
import math
from dataclasses import dataclass, field
from typing import Iterable, Optional

NUTRIENTS = ("kcal", "protein", "fat", "carbs")


@dataclass(frozen=True)
class Params:
    """Параметры алгоритма; проценты хранятся долями (2% → 0.02)."""
    mass_cv_stated: float = 0.02
    mass_min_sigma_g: float = 2.0
    mass_cv_estimated: float = 0.30
    mass_cv_units: float = 0.15
    mass_cv_photo_angle: float = 0.22
    mass_cv_photo_top: float = 0.35
    mass_cv_guess: float = 0.40
    loss_cv_meat: float = 0.10
    loss_cv_other: float = 0.06
    yield_meat_fry: float = 0.68
    yield_meat_boil: float = 0.62
    yield_meat_bake: float = 0.70
    yield_fish: float = 0.80
    yield_vegetables: float = 0.90
    label_cv: dict = field(default_factory=lambda: {
        "dairy": 0.065, "meat": 0.065, "sauce": 0.09, "snack": 0.115, "other": 0.08})
    category_cv_min: float = 0.10
    reference_product_cv: float = 0.06      # продукт из общего справочника USDA (разные образцы одного продукта)
    class_invalid_cv: float = 0.40          # типичные значения не прошли проверку класса блюда
    recipe_cv: float = 0.08                 # состав вашего блюда, посчитанный по рецепту и весу готового
    category_cv_max: float = 0.40
    k_normal: float = 1.96
    k_wide: float = 2.5
    k_min_groups: int = 5
    k_max_group_cv: float = 0.15
    question_min_share: float = 0.25        # вопрос к сообщению: доля продукта в дисперсии ккал сообщения
    question_min_sigma_kcal: float = 50.0   # и не меньше стольких ккал разброса (или возможной ошибки)
    default_after_answers: int = 3          # после стольких одинаковых ответов — предложение запомнить

    @classmethod
    def from_section(cls, section) -> "Params":
        """Из раздела [algorithm] config.ini (проценты — числами, коэффициенты выхода — долями)."""
        if section is None:
            return cls()
        d = cls()
        pct = lambda key, default: section.getfloat(key, fallback=default * 100) / 100  # noqa: E731
        num = lambda key, default: section.getfloat(key, fallback=default)  # noqa: E731
        return cls(
            mass_cv_stated=pct("mass_cv_stated", d.mass_cv_stated),
            mass_min_sigma_g=num("mass_min_sigma_g", d.mass_min_sigma_g),
            mass_cv_estimated=pct("mass_cv_estimated", d.mass_cv_estimated),
            mass_cv_units=pct("mass_cv_units", d.mass_cv_units),
            mass_cv_photo_angle=pct("mass_cv_photo_angle", d.mass_cv_photo_angle),
            mass_cv_photo_top=pct("mass_cv_photo_top", d.mass_cv_photo_top),
            mass_cv_guess=pct("mass_cv_guess", d.mass_cv_guess),
            loss_cv_meat=pct("loss_cv_meat", d.loss_cv_meat),
            loss_cv_other=pct("loss_cv_other", d.loss_cv_other),
            yield_meat_fry=num("yield_meat_fry", d.yield_meat_fry),
            yield_meat_boil=num("yield_meat_boil", d.yield_meat_boil),
            yield_meat_bake=num("yield_meat_bake", d.yield_meat_bake),
            yield_fish=num("yield_fish", d.yield_fish),
            yield_vegetables=num("yield_vegetables", d.yield_vegetables),
            label_cv={t: pct(f"label_cv_{t}", v) for t, v in d.label_cv.items()},
            category_cv_min=pct("category_cv_min", d.category_cv_min),
            recipe_cv=pct("recipe_cv", d.recipe_cv),
            class_invalid_cv=pct("class_invalid_cv", d.class_invalid_cv),
            reference_product_cv=pct("reference_product_cv", d.reference_product_cv),
            category_cv_max=pct("category_cv_max", d.category_cv_max),
            k_normal=num("k_normal", d.k_normal),
            k_wide=num("k_wide", d.k_wide),
            k_min_groups=int(num("k_min_groups", d.k_min_groups)),
            k_max_group_cv=pct("k_max_group_cv", d.k_max_group_cv),
            question_min_share=pct("question_min_share", d.question_min_share),
            question_min_sigma_kcal=num("question_min_sigma_kcal", d.question_min_sigma_kcal),
            default_after_answers=max(2, int(num("default_after_answers", d.default_after_answers))),
        )

    def yield_factor(self, method: str, group: str) -> Optional[float]:
        """Коэффициент выхода (готовое/сырое) или None, если для этой пары его нет."""
        if group == "meat":
            return {"fry": self.yield_meat_fry, "boil": self.yield_meat_boil,
                    "bake": self.yield_meat_bake}.get(method)
        if group == "fish" and method in ("fry", "boil", "bake", "other"):
            return self.yield_fish
        if group == "vegetables" and method in ("fry", "boil", "bake", "other"):
            return self.yield_vegetables
        return None

    def memory_cv(self, row) -> float:
        """CV состава продукта из памяти: рецепт — recipe_cv, иначе по исходному источнику."""
        if "recipe" in row.keys() and row["recipe"]:
            return self.recipe_cv
        return self.content_cv(row["source"], row["product_type"], None)

    def content_cv(self, source: str, product_type: str, category_cv: Optional[float]) -> float:
        """CV состава по источнику (память получает CV своего исходного источника заранее)."""
        if source in ("label", "web"):
            return self.label_cv.get(product_type, self.label_cv["other"])
        cv = category_cv if category_cv is not None else self.category_cv_max
        return min(max(cv, self.category_cv_min), self.category_cv_max)


@dataclass(frozen=True)
class Portion:
    """Один продукт из одного сообщения — исходные данные для расчёта."""
    name: str
    grams: float                 # масса, как её описал человек (или оценил Claude)
    mass_how: str                # stated | estimated
    mass_basis: str              # raw | as_eaten
    per100: dict                 # kcal, protein, fat, carbs — на 100 г в состоянии nutrition_basis
    nutrition_basis: str         # raw | as_eaten
    cv_content: float            # CV состава (доля)
    cooking_method: str = "none"
    food_group: str = "other"
    mass_cv: Optional[float] = None   # разброс оценённой массы (измерение по фото); None — общий mass_cv_estimated


@dataclass(frozen=True)
class Value:
    point: float
    sigma: float

    def ci(self, k: float) -> "tuple[float, float]":
        return max(0.0, self.point - k * self.sigma), self.point + k * self.sigma


def effective_mass(p: Portion, prm: Params) -> "tuple[float, float]":
    """(масса в состоянии, к которому относится состав; σ этой массы)."""
    if p.mass_how == "stated":
        sigma = max(p.grams * prm.mass_cv_stated, prm.mass_min_sigma_g)
    else:
        sigma = p.grams * (prm.mass_cv_estimated if p.mass_cv is None else p.mass_cv)
    if p.mass_basis == p.nutrition_basis:
        return p.grams, sigma
    # Масса и состав относятся к разным состояниям — пересчёт через коэффициент выхода.
    factor = prm.yield_factor(p.cooking_method, p.food_group) or 1.0
    loss_cv = prm.loss_cv_meat if p.food_group == "meat" else prm.loss_cv_other
    m = p.grams * factor if p.mass_basis == "raw" else p.grams / factor
    cv = math.sqrt((sigma / p.grams) ** 2 + loss_cv ** 2)
    return m, m * cv


def point_values(p: Portion, prm: Params) -> dict:
    m, _ = effective_mass(p, prm)
    return {n: m * p.per100[n] / 100 for n in NUTRIENTS}


@dataclass(frozen=True)
class Group:
    name: str
    grams: float                 # сумма масс, как их описал человек (для таблицы)
    mass_estimated: bool         # хотя бы одна масса оценена — в таблице «~»
    values: dict                 # nutrient → Value

    def cv(self, nutrient: str = "kcal") -> float:
        v = self.values[nutrient]
        return v.sigma / v.point if v.point > 0 else 0.0


def group_key(name: str) -> str:
    return " ".join(name.casefold().split())


def make_groups(portions: Iterable[Portion], prm: Params) -> list:
    """Группировка по названию: массы складываются, состав общий (r = 1)."""
    buckets: dict = {}
    order = []
    for p in portions:
        key = group_key(p.name)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(p)
    groups = []
    for key in order:
        ps = buckets[key]
        masses = [effective_mass(p, prm) for p in ps]
        m = sum(mm for mm, _ in masses)
        var_m = sum(s ** 2 for _, s in masses)
        cv_c = max(p.cv_content for p in ps)
        values = {}
        for n in NUTRIENTS:
            # Состав группы — средний, взвешенный по массе (при одном источнике — он сам).
            c = sum(mm * p.per100[n] for (mm, _), p in zip(masses, ps)) / m if m > 0 else 0.0
            k_point = m * c / 100
            var = (c / 100) ** 2 * var_m + (k_point * cv_c) ** 2
            values[n] = Value(k_point, math.sqrt(var))
        groups.append(Group(ps[0].name, sum(p.grams for p in ps),
                            any(p.mass_how == "estimated" for p in ps), values))
    return groups


@dataclass(frozen=True)
class Summary:
    groups: list
    totals: dict                 # nutrient → Value
    k: float

    def ci(self, nutrient: str) -> "tuple[float, float]":
        return self.totals[nutrient].ci(self.k)


def portion_from_item(it) -> Portion:
    """Продукт записи дневника (bot.diary.Item) → исходные данные расчёта.
    Для записей без сохранённого состава (старые данные) состав восстанавливается из значений."""
    if it.per100 is not None:
        per100 = dict(zip(NUTRIENTS, it.per100))
        return Portion(it.name, it.grams, it.mass_how, it.mass_basis, per100, it.nutrition_basis,
                       it.cv_content if it.cv_content is not None else 0.0, it.cooking_method, it.food_group,
                       getattr(it, "mass_cv", None))
    grams = it.grams or 100.0
    per100 = {"kcal": it.kcal * 100 / grams, "protein": it.protein_g * 100 / grams,
              "fat": it.fat_g * 100 / grams, "carbs": it.carbs_g * 100 / grams}
    return Portion(it.name, grams, "estimated" if it.grams_estimated or it.grams is None else "stated",
                   "as_eaten", per100, "as_eaten", 0.0)


def summarize(portions: Iterable[Portion], prm: Params) -> Summary:
    groups = make_groups(portions, prm)
    totals = {n: Value(sum(g.values[n].point for g in groups),
                       math.sqrt(sum(g.values[n].sigma ** 2 for g in groups))) for n in NUTRIENTS}
    narrow = len(groups) >= prm.k_min_groups and all(g.cv("kcal") <= prm.k_max_group_cv for g in groups)
    return Summary(groups, totals, prm.k_normal if narrow else prm.k_wide)
