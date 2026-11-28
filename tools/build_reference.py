"""Сборка справочника продуктов reference/products.csv из USDA FoodData Central (SR Legacy, общественное достояние).

Запуск (разово; сырые файлы USDA — вне проекта):
    .venv/bin/python tools/build_reference.py <папка с распакованным FoodData_Central_sr_legacy_food_csv_2018-04>
Список продуктов, русские названия и синонимы — tools/reference_products_list.py.
Из USDA берутся только числа: ккал, белки, жиры, углеводы на 100 г.
"""
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reference_products_list import ITEMS  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NUTRIENTS = {"1008": "kcal", "1003": "protein", "1004": "fat", "1005": "carbs"}
# Калории, которые не сходятся с Б/Ж/У по законной причине (спирт, клетчатка) — проверка Атуотера для них не делается.
ATWATER_EXEMPT = {"beer": "alcohol", "wine_red": "alcohol", "cocoa_powder": "fiber"}
HEADER = ["id", "name", "synonyms", "state", "product_type", "kcal", "protein", "fat", "carbs", "fdc_id",
          "usda_description", "atwater_exempt"]


def main(src: Path) -> None:
    foods = {r["fdc_id"]: r["description"] for r in csv.DictReader(open(src / "food.csv", encoding="utf-8"))}
    nut: dict = {}
    for r in csv.DictReader(open(src / "food_nutrient.csv", encoding="utf-8")):
        key = NUTRIENTS.get(r["nutrient_id"])
        if key and r["fdc_id"] in foods:
            nut.setdefault(r["fdc_id"], {})[key] = float(r["amount"])
    by_desc = {d: f for f, d in foods.items()}
    rows = []
    for iid, name, synonyms, state, ptype, query in ITEMS:
        fid = query if query.isdigit() else by_desc.get(query)
        values = nut.get(fid or "", {})
        if len(values) != 4:
            raise SystemExit(f"{iid}: нет данных USDA ({query})")
        rows.append([iid, name, synonyms, state, ptype, round(values["kcal"], 1), round(values["protein"], 1),
                     round(values["fat"], 1), round(values["carbs"], 1), fid, foods[fid], ATWATER_EXEMPT.get(iid, "")])
    out = ROOT / "reference" / "products.csv"
    with open(out, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(HEADER)
        writer.writerows(rows)
    print(f"{out}: {len(rows)} продуктов")


def build_dishes() -> None:
    """reference/dishes.csv из tools/reference_dishes_list.py (состав на 100 г бот считает сам при старте)."""
    from reference_dishes_list import DISHES
    out = ROOT / "reference" / "dishes.csv"
    with open(out, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["id", "name", "synonyms", "family", "dish_class", "ingredients", "cooked_grams"])
        for iid, name, synonyms, family, cls, ingredients, cooked in DISHES:
            writer.writerow([iid, name, synonyms, family, cls, ";".join(f"{k}:{g}" for k, g in ingredients.items()),
                             cooked])
    print(f"{out}: {len(DISHES)} блюд")


def report_classes() -> None:
    """reference/classes.csv — отчёт: разброс и допустимая калорийность классов, посчитанные из данных."""
    sys.path.insert(0, str(ROOT))
    from bot.reference import load_reference
    ref = load_reference(ROOT / "reference")
    out = ROOT / "reference" / "classes.csv"
    with open(out, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["dish_class", "cv_pct", "kcal_min", "kcal_max", "samples"])
        for c in ref.classes.values():
            writer.writerow([c.id, round(c.cv * 100, 1), round(c.kcal_min), round(c.kcal_max), c.samples])
            print(f"{c.id:15} CV {c.cv * 100:5.1f}%  ккал {c.kcal_min:.0f}–{c.kcal_max:.0f}  (выборок: {c.samples})")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main(Path(sys.argv[1]))
    build_dishes()
    report_classes()
