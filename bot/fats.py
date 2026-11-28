"""Скрытый жир: масло при жарке, заправка, майонез, сметана, соус.

Claude на фото или в тексте только отмечает, ЧЕМ приготовлено или заправлено блюдо (id из списка ниже)
и, если это ложки или порции, сколько их. Граммы и состав берёт код из раздела [fats] reference_mass.ini.
Жир добавляется в дневник отдельной строкой — только к продуктам с «типичными» значениями состава:
у продуктов из памяти, с этикетки и из интернета жир уже учтён.
"""
from dataclasses import dataclass

# Список закреплён в коде и в промпте (estimate.txt); числа для каждого id лежат в reference_mass.ini.
FAT_IDS = ("fry_meat", "fry_veg", "fry_potato", "fry_dough", "fry_egg", "deep_fry",
           "oil_spoon", "butter_piece", "mayo_spoon", "sour_cream_spoon", "sauce_portion")
# Добавки сверху (не жарка): их можно добавить и к блюду справочника, в рецепте которого жир уже учтён.
ADDITIONS = ("oil_spoon", "butter_piece", "mayo_spoon", "sour_cream_spoon", "sauce_portion")
MODES = ("per100", "each")     # per100 — граммы жира на 100 г блюда; each — граммы на одну ложку или порцию
MAX_FAT_GRAMS = 150.0
MIN_FAT_GRAMS = 1.0
FAT_CONTENT_CV = 0.03          # состав масла и соусов известен точно: неопределённость только в количестве


@dataclass(frozen=True)
class FatSpec:
    amount: float       # г на 100 г блюда (per100) или г на единицу (each)
    mode: str
    per100: tuple       # ккал, белок, жир, углеводы на 100 г самого жира или соуса
    cv: float           # разброс количества, доля
    name: str           # название строки в дневнике


def parse_fat(key: str, raw: str) -> FatSpec:
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) != 5:
        raise ValueError(f"[fats] {key}: нужно «граммы | режим | ккал/Б/Ж/У | разброс % | название»")
    amount, mode, comp, cv, name = parts
    if mode not in MODES:
        raise ValueError(f"[fats] {key}: режим per100 или each")
    try:
        amount_v = float(amount.replace(",", "."))
        per100 = tuple(float(x.replace(",", ".")) for x in comp.split("/"))
        cv_v = float(cv.replace(",", ".")) / 100
    except ValueError:
        raise ValueError(f"[fats] {key}: ожидаются числа") from None
    if len(per100) != 4 or not (0 < amount_v <= 200) or not (0.05 <= cv_v <= 1) or not name or len(name) > 40:
        raise ValueError(f"[fats] {key}: значения вне допустимых границ")
    kcal, protein, fat, carbs = per100
    if not (0 <= kcal <= 950 and all(0 <= x <= 100 for x in (protein, fat, carbs))):
        raise ValueError(f"[fats] {key}: состав вне границ")
    if abs(kcal - (4 * protein + 9 * fat + 4 * carbs)) > max(0.15 * kcal, 20):
        raise ValueError(f"[fats] {key}: калорийность не сходится с Б/Ж/У")
    return FatSpec(amount_v, mode, per100, cv_v, name)
