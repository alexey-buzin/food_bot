"""Оценка доли жира по обхватам и сводная оценка FM₀ (исследование 02).

Все функции возвращают % жира. Единицы входа — см и кг (перевод в дюймы/фунты внутри).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .constants import CM_PER_INCH, LB_PER_KG


def navy_male(waist_cm: float, neck_cm: float, height_cm: float) -> float:
    """US Navy (Hodgdon & Beckett 1984), мужчины, талия у пупка. SEE ≈ 3,5 п.п."""
    if waist_cm <= neck_cm:
        raise ValueError("талия должна быть больше шеи")
    D = 1.0324 - 0.19077 * math.log10(waist_cm - neck_cm) + 0.15456 * math.log10(height_cm)
    return 495.0 / D - 450.0


def navy_female(waist_cm: float, neck_cm: float, hip_cm: float, height_cm: float) -> float:
    """US Navy, женщины (метрическая форма Hodgdon & Beckett).

    В исследованиях этой папки формулы для женщин нет — взята стандартная опубликованная форма.
    """
    D = 1.29579 - 0.35004 * math.log10(waist_cm + hip_cm - neck_cm) + 0.22100 * math.log10(height_cm)
    return 495.0 / D - 450.0


def army_one_site_male(waist_cm: float, weight_kg: float) -> float:
    """Army one-site (Army Directive 2023-11): −26,97 − 0,12·вес(фунты) + 1,99·талия(дюймы)."""
    return -26.97 - 0.12 * weight_kg * LB_PER_KG + 1.99 * waist_cm / CM_PER_INCH


def army_one_site_male_taylor(waist_cm: float, weight_kg: float) -> float:
    """Табличные коэффициенты Taylor et al. 2024: −27,05 + 2,06·талия − 0,12·вес (дюймы/фунты)."""
    return -27.05 + 2.06 * waist_cm / CM_PER_INCH - 0.12 * weight_kg * LB_PER_KG


def army_one_site_female(waist_cm: float, weight_kg: float) -> float:
    """Army one-site, женщины: −9,15 − 0,015·вес(фунты) + 1,27·талия(дюймы).

    В исследованиях этой папки нет — по вторичным источникам (Army Directive 2023-11).
    """
    return -9.15 - 0.015 * weight_kg * LB_PER_KG + 1.27 * waist_cm / CM_PER_INCH


def rfm(height_cm: float, waist_cm: float, female: bool) -> float:
    """Relative Fat Mass (Woolcott & Bergman 2018): 64 − 20·рост/талия + 12·пол(1 — женщины)."""
    return 64.0 - 20.0 * height_cm / waist_cm + (12.0 if female else 0.0)


def deurenberg(weight_kg: float, height_cm: float, age: float, female: bool) -> float:
    """Deurenberg 1991 по ИМТ: 1,2·ИМТ + 0,23·возраст − 10,8·пол(1 — мужчины) − 5,4. SEE 4,1 п.п."""
    bmi = weight_kg / (height_cm / 100.0) ** 2
    return 1.2 * bmi + 0.23 * age - 10.8 * (0 if female else 1) - 5.4


# Поправки на известное смещение относительно DXA (п.п.), исследование 02, §5:
# Navy у мужчин занижает на 2,5–5 п.п. → +3,75 (σ поправки ≈ 0,75 — половина диапазона / √(3)·…).
NAVY_MALE_BIAS_CORR = 3.75
NAVY_MALE_BIAS_CORR_SD = 0.75
METHOD_SD = 3.5          # индивидуальная ошибка одного обхватного метода, п.п. (SEE ≈ 3,3–3,5)
METHOD_CORR = 0.8        # корреляция ошибок методов, опирающихся на талию
MIN_COMBINED_SD = 3.5    # исследование 02, §8: «FM₀ ≈ 28 кг (σ ≈ 3,5 кг)» — не уже этого
DXA_SD_PP = 2.8          # DXA против 4C, п.п.


@dataclass
class FatEstimate:
    percent: float
    sd_percent: float
    weight_kg: float
    components: dict = field(default_factory=dict)
    note: str = ""

    @property
    def fat_mass(self) -> float:
        return self.percent / 100.0 * self.weight_kg

    @property
    def fat_mass_sd(self) -> float:
        return self.sd_percent / 100.0 * self.weight_kg


def combined_estimate(sex: str, weight_kg: float, height_cm: float, waist_cm: float,
                      neck_cm: float | None = None, hip_cm: float | None = None) -> FatEstimate:
    """Сводная оценка %жира по обхватным формулам (исследование 02, §5 и §8).

    Мужчины: Navy (+3,75 п.п. поправка на занижение), Army one-site, RFM — равные веса
    (одинаковые σ и попарные корреляции ⇒ оптимальные веса равны).
    σ среднего = σ·√((1 + 2r)/3) с r = 0,8 плюс неопределённость поправки Navy; не меньше 3,5 п.п.
    Женщины: Navy-ж (если есть бёдра и шея), Army one-site-ж, RFM — без поправок (данных нет).
    """
    female = sex.lower().startswith(("f", "ж"))
    comps: dict[str, float] = {}
    corr_var = 0.0
    if female:
        if neck_cm and hip_cm:
            comps["Navy (ж)"] = navy_female(waist_cm, neck_cm, hip_cm, height_cm)
        comps["Army one-site (ж)"] = army_one_site_female(waist_cm, weight_kg)
        comps["RFM"] = rfm(height_cm, waist_cm, True)
        used = dict(comps)
    else:
        used = {}
        if neck_cm:
            comps["Navy"] = navy_male(waist_cm, neck_cm, height_cm)
            used["Navy + 3,75 (поправка на смещение)"] = comps["Navy"] + NAVY_MALE_BIAS_CORR
            corr_var = NAVY_MALE_BIAS_CORR_SD ** 2
        comps["Army one-site"] = army_one_site_male(waist_cm, weight_kg)
        comps["Army one-site (табл. Taylor)"] = army_one_site_male_taylor(waist_cm, weight_kg)
        used["Army one-site"] = comps["Army one-site"]
        comps["RFM"] = rfm(height_cm, waist_cm, False)
        used["RFM"] = comps["RFM"]
    k = len(used)
    mean = sum(used.values()) / k
    var = METHOD_SD ** 2 * (1 + (k - 1) * METHOD_CORR) / k + corr_var / k ** 2
    sd = max(math.sqrt(var), MIN_COMBINED_SD)
    return FatEstimate(mean, sd, weight_kg, components={**comps, **{f"→ в среднее: {n}": v for n, v in used.items()}},
                       note=f"среднее {k} формул; σ = max({math.sqrt(var):.2f}; {MIN_COMBINED_SD}) п.п.")
