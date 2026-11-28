"""Ваше блюдо в память: состав на 100 г считается по ингредиентам и весу готового блюда.

Claude (промпт bot/prompts/recipe.txt) только разбирает рецепт: название, ингредиенты с граммами и составом
(память / этикетка / типичные значения) и вес готового блюда, если он назван. Числа ингредиентов берёт
Estimator.resolve (память — из базы, этикетка, поиск), сумму и деление на вес готового делает этот модуль.
Результат — предложение изменить память: применяется только после «Да» (правило пользователя).
"""
import json
from dataclasses import dataclass
from typing import Optional

from bot.claude_runner import ClaudeError
from bot.estimator import _ITEM, ObviousTypo, _clean, check_per100, ref_view, strip_weight
from bot.memory import NUTRIENTS

RECIPE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "name": {"type": ["string", "null"], "maxLength": 40},
        "full_name": {"type": ["string", "null"], "maxLength": 80},
        "ingredients": {"type": "array", "maxItems": 30, "items": _ITEM},
        "cooked_grams": {"type": ["number", "null"], "exclusiveMinimum": 0, "maximum": 30000},
    },
    "required": ["name", "full_name", "ingredients", "cooked_grams"],
}
MIN_YIELD, MAX_YIELD = 0.2, 5.0     # вес готового / сумма ингредиентов — иначе, похоже, ошибка в весе

WEIGHT_QUESTION = "Сколько весит готовое блюдо «{name}» (без кастрюли)? Ответьте на это сообщение, например «2100 г»."
NOT_RECIPE = ("Не понял рецепт. Напишите название, ингредиенты с граммами и вес готового блюда, например: "
              "«запомни плов: рис 500 г, свинина 600 г, морковь 400 г, масло 80 г, готовый 2100 г».")


class RecipeProblem(Exception):
    """Рецепт не посчитать: текст — ответ человеку."""


@dataclass(frozen=True)
class Recipe:
    name: str
    full_name: Optional[str]
    ingredients: tuple      # Item
    cooked_grams: Optional[float]
    lookups: int


async def parse(estimator, owner: int, text: str, timeout: int) -> Recipe:
    """Вызов Claude + числа ингредиентов. RecipeProblem — непонятный рецепт или невозможные числа."""
    candidates = estimator.memory.candidates(owner, text)
    ref_rows = estimator.reference_candidates(text)
    payload = {"text": text,
               "memory_candidates": [{"id": r["id"], "name": r["name"], "brand": r["brand"],
                                      "full_name": r["full_name"], "is_default": bool(r["is_default"]),
                                      "uses": r["uses"], "basis": r["basis"]} for r in candidates]}
    if ref_rows:
        payload["reference_candidates"] = ref_view(ref_rows)
    result = await estimator.runner.run(estimator.prompt_file.parent / "recipe.txt", RECIPE_SCHEMA,
                                        [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                                        timeout, purpose="recipe")
    data = result.data if isinstance(result.data, dict) else {}
    name = strip_weight(_clean(data.get("name"), 40) or "")
    raw_items = data.get("ingredients") or []
    if not name or not raw_items:
        raise RecipeProblem(NOT_RECIPE)
    allowed = {r["id"] for r in candidates}
    items, lookups = [], 0
    try:
        for raw in raw_items:
            item, did = await estimator.resolve(owner, raw, allowed, allowed_refs={r.id for r in ref_rows})
            items.append(item)
            lookups += did
    except ObviousTypo as typo:
        raise RecipeProblem(typo.question) from None
    cooked = data.get("cooked_grams")
    cooked = float(cooked) if isinstance(cooked, (int, float)) and not isinstance(cooked, bool) and cooked > 0 \
        else None
    return Recipe(name, _clean(data.get("full_name"), 80), tuple(items), cooked, lookups)


def per100(recipe: Recipe) -> tuple:
    """Состав готового блюда на 100 г: сумма ингредиентов / вес готового. RecipeProblem — неправдоподобно."""
    raw_total = sum(it.grams or 0 for it in recipe.ingredients)
    if raw_total <= 0 or not recipe.cooked_grams:
        raise RecipeProblem(NOT_RECIPE)
    ratio = recipe.cooked_grams / raw_total
    if not MIN_YIELD <= ratio <= MAX_YIELD:
        raise RecipeProblem(f"Готовое блюдо {round(recipe.cooked_grams)} г, а ингредиентов {round(raw_total)} г — "
                            f"так не бывает. Проверьте вес готового блюда (без кастрюли).")
    sums = (sum(it.kcal for it in recipe.ingredients), sum(it.protein_g for it in recipe.ingredients),
            sum(it.fat_g for it in recipe.ingredients), sum(it.carbs_g for it in recipe.ingredients))
    values = tuple(round(v * 100 / recipe.cooked_grams, 1) for v in sums)
    problem = check_per100(values)
    if problem:
        raise RecipeProblem(problem)
    return values


def change(memory, owner: int, recipe: Recipe) -> dict:
    """Предложение для Memory.apply: новое блюдо или новые цифры существующего (было / станет)."""
    values = per100(recipe)
    existing = memory.find(owner, recipe.name, None, recipe.full_name)
    stored = {"cooked_grams": round(recipe.cooked_grams),
              "ingredients": [{"name": it.name, "grams": round(it.grams or 0), "kcal": round(it.kcal)}
                              for it in recipe.ingredients]}
    return {"op": "update" if existing is not None else "add",
            "product_id": existing["id"] if existing is not None else None,
            "name": recipe.name, "brand": None, "full_name": recipe.full_name, "per100": list(values),
            "basis": "as_eaten", "product_type": "other", "set_default": False, "given": list(NUTRIENTS),
            "before": dict(existing) if existing is not None else None, "recipe": stored}
