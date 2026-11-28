"""Один полезный вопрос к сообщению о еде: то, что человек знает без взвешивания.

Claude при распознавании отмечает у продукта unknowns — что существенно влияет на калорийность и не названо
(какое мясо, заправка, сырой или готовый вес…). Сам он не спрашивает. Какой ОДИН вопрос задать и задавать ли,
решает этот модуль по разбросу из bot/nutrition.py и таблице reference_questions.ini — одинаково каждый раз.
Вопросы — только к продуктам с «типичным» составом: память, этикетка и найденное в интернете не спрашиваются.
"""
import configparser
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bot.nutrition import Params, group_key, portion_from_item, summarize

QUESTION_IDS = ("raw_or_cooked", "meat_type", "filling", "fat_pct", "dressing", "sauce", "drink_additions",
                "origin", "cooking", "pieces", "bone")
MAX_UNKNOWNS = 3


class QuestionTablesError(ValueError):
    pass


@dataclass(frozen=True)
class Question:
    qid: str
    mode: str          # sigma | sigma+fat | diff
    share: float       # для diff — доля ккал продукта, которую может изменить ответ
    template: str
    order: int


def load_questions(path: Path) -> dict:
    ini = configparser.ConfigParser(interpolation=None)
    try:
        if not ini.read(path, encoding="utf-8"):
            raise QuestionTablesError("reference_questions.ini не найден")
    except configparser.Error:
        raise QuestionTablesError("reference_questions.ini: ошибка разбора") from None
    if not ini.has_section("questions"):
        raise QuestionTablesError("reference_questions.ini: нет раздела [questions]")
    table = {}
    for order, (qid, raw) in enumerate(ini["questions"].items()):
        if qid not in QUESTION_IDS:
            raise QuestionTablesError(f"reference_questions.ini: неизвестный id {qid}")
        mode, sep, template = (p.strip() for p in raw.partition("|"))
        share = 0.0
        if mode.startswith("diff"):
            try:
                share = float(mode[4:].strip().replace(",", "."))
            except ValueError:
                raise QuestionTablesError(f"reference_questions.ini {qid}: после diff нужна доля") from None
            if not 0.05 <= share <= 3:
                raise QuestionTablesError(f"reference_questions.ini {qid}: доля вне 0.05–3")
            mode = "diff"
        if not sep or mode not in ("sigma", "sigma+fat", "diff"):
            raise QuestionTablesError(f"reference_questions.ini {qid}: режим sigma, sigma+fat или diff <доля>")
        if "{name}" not in template or not 10 <= len(template) <= 200:
            raise QuestionTablesError(f"reference_questions.ini {qid}: в тексте нужен {{name}}, до 200 символов")
        table[qid] = Question(qid, mode, share, template, order)
    missing = set(QUESTION_IDS) - set(table)
    if missing:
        raise QuestionTablesError("reference_questions.ini: нет строк " + ", ".join(sorted(missing)))
    return table


def clean_unknowns(raw) -> tuple:
    """Отметки из ответа Claude: только известные id, без повторов, не больше трёх."""
    if not isinstance(raw, list):
        return ()
    return tuple(dict.fromkeys(u for u in raw if u in QUESTION_IDS))[:MAX_UNKNOWNS]


def _sigma(items, prm: Params) -> float:
    return summarize([portion_from_item(it) for it in items], prm).totals["kcal"].sigma


def _grams(v: float) -> str:
    return f"{v:.0f}"


def pick_question(items, prm: Params, table: dict, asked: set) -> "Optional[tuple[str, str, str]]":
    """(название продукта, id вопроса, текст) или None.
    items — продукты сообщения по порядку (строка жира идёт сразу за своим продуктом);
    asked — {(id вопроса, group_key названия)}, уже заданные сегодня."""
    items = list(items)
    if not items:
        return None
    total_var = _sigma(items, prm) ** 2
    best = None
    for pos, it in enumerate(items):
        if it.nutrition_source not in ("category", "reference") or it.mass_method == "fat" or not it.unknowns:
            continue
        fat = items[pos + 1] if pos + 1 < len(items) and items[pos + 1].mass_method == "fat" else None
        for qid in it.unknowns:
            q = table.get(qid)
            if q is None or (qid, group_key(it.name)) in asked:
                continue
            if q.mode == "diff":
                importance = q.share * it.kcal
                ok = importance >= prm.question_min_sigma_kcal
            else:
                sigma = _sigma([it, fat] if q.mode == "sigma+fat" and fat is not None else [it], prm)
                importance = sigma
                ok = sigma >= prm.question_min_sigma_kcal and total_var > 0 \
                    and sigma ** 2 >= prm.question_min_share * total_var
            if ok and (best is None or (importance, -q.order) > (best[0], -best[1].order)):
                best = (importance, q, it)
    if best is None:
        return None
    _, q, it = best
    text = q.template.replace("{name}", it.name).replace("{grams}", _grams(it.grams or 0))
    return it.name, q.qid, text
