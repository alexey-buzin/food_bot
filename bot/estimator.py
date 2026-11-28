"""Оценка сообщения о еде: вызов Claude (распознавание) → память и поиск → продукты с числами.

Claude возвращает только структуру (§2 плана). Этот модуль:
- проверяет её (схема уже проверена CLI, здесь — смысл и границы);
- для source=memory берёт числа ИЗ БАЗЫ, а не из ответа Claude;
- данные с этикетки сохраняет в память;
- для брендового продукта без этикетки и памяти запускает поиск (bot/lookup.py);
- считает точечные значения через bot/nutrition.py.
"""
import base64
import json
import logging
import re
from dataclasses import dataclass
from typing import Optional

from bot import lookup as web
from bot.claude_runner import ClaudeError, ClaudeRunner
from bot.config import Config
from bot.diary import InvalidItem, Item
from bot.guard import sanitize_model_text
from bot import fats as fat_tables, mass as mass_measure, render
from bot.questions import QUESTION_IDS, clean_unknowns
from bot.reference import DISH_CLASSES
from bot.memory import NUTRIENTS, Memory, given_of, per100_of, same_numbers
from bot.nutrition import Portion, point_values
from bot.personal import Personal, personalize, tableware_id

log = logging.getLogger("estimator")

_PER100 = web._PER100
_ITEM = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "maxLength": 40},
        "brand": {"type": ["string", "null"], "maxLength": 60},
        "mass": {"type": "object", "additionalProperties": False, "properties": {
            "grams": {"type": "number", "exclusiveMinimum": 0, "maximum": 5000},
            "basis": {"type": "string", "enum": ["raw", "as_eaten"]},
            "how": {"type": "string", "enum": ["stated", "estimated"]}},
            "required": ["grams", "basis", "how"]},
        "cooking": {"type": "object", "additionalProperties": False, "properties": {
            "method": {"type": "string", "enum": ["fry", "boil", "bake", "none", "other"]},
            "group": {"type": "string", "enum": ["meat", "fish", "vegetables", "other"]}},
            "required": ["method", "group"]},
        "nutrition": {"type": "object", "additionalProperties": False, "properties": {
            "source": {"type": "string", "enum": ["label", "memory", "reference", "category"]},
            "memory_id": {"type": ["integer", "null"]},
            "ref_id": {"type": ["string", "null"], "maxLength": 40},
            "per100": _PER100,
            "basis": {"type": "string", "enum": ["raw", "as_eaten"]},
            "product_type": {"type": "string", "enum": ["dairy", "meat", "sauce", "snack", "other"]},
            "dish_class": {"type": "string", "enum": list(DISH_CLASSES)},
            "given": {"type": "array", "maxItems": 4,
                      "items": {"type": "string", "enum": ["kcal", "protein", "fat", "carbs"]}},
            "variant_guess": {"type": "boolean"}},
            "required": ["source", "memory_id", "ref_id", "per100", "basis", "product_type", "dish_class", "given",
                         "variant_guess"]},
        "lookup": {"type": "object", "additionalProperties": False, "properties": {
            "needed": {"type": "boolean"},
            "query": {"type": "string", "maxLength": 80}},
            "required": ["needed", "query"]},
        "fat_id": {"type": "string", "enum": ["none", *fat_tables.FAT_IDS]},
        "fat_count": {"type": ["number", "null"], "minimum": 0.25, "maximum": 20},
        "unknowns": {"type": "array", "maxItems": 3, "items": {"type": "string", "enum": list(QUESTION_IDS)}},
    },
    "required": ["name", "brand", "mass", "cooking", "nutrition", "lookup", "fat_id", "fat_count", "unknowns"],
}
_NULLABLE_NUM = {"type": ["number", "null"], "minimum": 0, "maximum": 1000}
_MEMORY_EDIT = {
    "type": ["object", "null"], "additionalProperties": False,
    "properties": {
        "op": {"type": "string", "enum": ["add", "update", "delete", "forget_default", "tableware"]},
        "default_id": {"type": ["integer", "null"]},
        "tableware": {"type": "array", "maxItems": 6, "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"kind": {"type": "string", "enum": ["support", "vessel"]},
                           "ref_id": {"type": "string", "maxLength": 30},
                           "value": {"type": ["number", "null"], "minimum": 0, "maximum": 5000}},
            "required": ["kind", "ref_id", "value"]}},
        "product_id": {"type": ["integer", "null"]},
        "name": {"type": ["string", "null"], "maxLength": 40},
        "brand": {"type": ["string", "null"], "maxLength": 60},
        "full_name": {"type": ["string", "null"], "maxLength": 80},
        "per100": {"type": "object", "additionalProperties": False,
                   "properties": {k: _NULLABLE_NUM for k in ("kcal", "protein", "fat", "carbs")},
                   "required": ["kcal", "protein", "fat", "carbs"]},
        "basis": {"type": "string", "enum": ["raw", "as_eaten"]},
        "product_type": {"type": "string", "enum": ["dairy", "meat", "sauce", "snack", "other"]},
        "set_default": {"type": "boolean"},
    },
    "required": ["op", "product_id", "name", "brand", "full_name", "per100", "basis", "product_type", "set_default",
                 "default_id", "tableware"],
}
KINDS = ("food", "clarification", "incomplete", "not_food", "memory_edit", "recipe")
ESTIMATE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": list(KINDS)},
        "items": {"type": "array", "maxItems": 30, "items": _ITEM},
        "target_entry_id": {"type": ["integer", "null"]},
        "answers_question_id": {"type": ["integer", "null"]},
        "questions": {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 200}},
        "interpretation": {"type": "string", "maxLength": 250},
        "target_date": {"type": ["string", "null"], "maxLength": 10},
        "memory_edit": _MEMORY_EDIT,
    },
    "required": ["kind", "items", "target_entry_id", "answers_question_id", "questions", "interpretation",
                 "target_date", "memory_edit"],
}


OBVIOUS_TYPO_KCAL = 3000        # продукт дороже — очевидная опечатка: не записывать, спросить
IMPOSSIBLE_KCAL_PER_100G = 950  # больше не бывает (чистый жир ~900)


class ObviousTypo(Exception):
    def __init__(self, question: str):
        super().__init__(question)
        self.question = question


@dataclass(frozen=True)
class Estimation:
    """kind: food — полная еда; clarification — уточнение записи target_entry_id (items — её полный новый
    состав); incomplete — нет названия/количества, нужны вопросы; not_food."""
    kind: str
    items: tuple = ()                       # Item
    lookups: int = 0                        # сколько поисков в интернете понадобилось
    target_entry_id: Optional[int] = None   # для clarification — проверен: из переданного контекста
    answers_question_id: Optional[int] = None
    questions: tuple = ()                   # очищенные тексты вопросов
    interpretation: Optional[str] = None    # как понята отсылка/уточнение — одним предложением
    target_date: Optional[str] = None       # еда за другой (прошлый) день — проверен: ≤ 7 дней назад
    memory_edit: Optional[dict] = None      # проверенное изменение памяти (для Memory.apply после «да»)
    memory_conflicts: tuple = ()            # названные числа расходятся с памятью: «опечатка?», потом «обновить?»
    memory_notes: tuple = ()                # «В памяти уточнено: …» — оценки заменены названными числами
    ambiguities: tuple = ()                 # «Не уточнено, какой …» — вариант выбран по частоте (в конец ответа)
    mass_calls: int = 0                     # сколько вызовов «масса по фото» понадобилось (для часового лимита)

    @property
    def is_food(self) -> bool:
        return self.kind == "food"


def _per100(d: dict) -> tuple:
    return tuple(float(d[k]) for k in ("kcal", "protein", "fat", "carbs"))


# Признаки состава в тексте (этикетка): такой продукт запоминается — распознаём тщательнее.
_LABEL_HINT = re.compile(r"ккал|kcal|/\s*100|белк|жир|углев|б\s*/\s*ж|пищев|\bб\s*[\d.,]+\W{0,5}ж\s*[\d.,]",
                         re.IGNORECASE)


CONFIRM_TWICE_DAYS = 7     # старше — запись только после двух подтверждений подряд (bot/worker.py)
MAX_DAYS_BACK = 365        # старше года — не записываем, спрашиваем день (вероятна опечатка в дате)


def _valid_past_day(value, today: Optional[str], allow_today: bool = False) -> Optional[str]:
    """Прошлый день дневника из ответа Claude: ГГГГ-ММ-ДД в пределах года; «too_old» — старше; иначе None.
    allow_today — для уточнения записи: «перенеси на сегодня» (запись из прошлого дня — в сегодняшний)."""
    from datetime import date
    if not value or not today:
        return None
    try:
        day, now_day = date.fromisoformat(str(value)), date.fromisoformat(today)
    except ValueError:
        return None
    if day == now_day and allow_today:
        return day.isoformat()
    if day >= now_day:
        return None                      # сегодня или будущее — это не «другой день»
    if (now_day - day).days > MAX_DAYS_BACK:
        return "too_old"
    return day.isoformat()


def estimate_purpose(text: str, photo) -> str:
    """estimate_label — фото (может быть этикетка) или состав в тексте; иначе estimate (низкое усилие)."""
    return "estimate_label" if photo is not None or _LABEL_HINT.search(text or "") else "estimate"


_WEIGHT_TAIL = re.compile(r"[\s,(]*\d+(?:[.,]\d+)?\s*(?:г|гр|грамм\w*|кг|мл|л|шт)\.?\)?\s*$", re.IGNORECASE)


def strip_weight(name: str) -> str:
    """«Чудо йогурт 680 г» → «Чудо йогурт»: вес и объём не входят в название продукта."""
    prev = None
    while prev != name:
        prev, name = name, _WEIGHT_TAIL.sub("", name).strip()
    return name


NUTRIENT_NAMES = {"kcal": "калорийность", "protein": "белок", "fat": "жиры", "carbs": "углеводы"}


def _num(v: float) -> str:
    return f"{v:.0f}" if float(v).is_integer() or v >= 100 else f"{v:.1f}"


class MemoryEditRejected(Exception):
    """Изменение памяти нельзя предложить: текст — вопрос человеку."""


def _atwater(protein: float, fat: float, carbs: float) -> float:
    return 4 * protein + 4 * carbs + 9 * fat


def check_per100(per100: tuple) -> str:
    """'' — состав правдоподобен, иначе вопрос человеку (как проверка найденного в интернете)."""
    kcal, prot, fat, carbs = per100
    if not (0 <= kcal <= IMPOSSIBLE_KCAL_PER_100G and all(0 <= x <= 100 for x in (prot, fat, carbs))
            and prot + fat + carbs <= 102):
        return "Такие цифры на 100 г невозможны — проверьте, пожалуйста."
    if abs(kcal - _atwater(prot, fat, carbs)) > max(0.15 * kcal, 20):
        return (f"Калорийность {round(kcal)} ккал не сходится с Б/Ж/У (по ним ≈ {round(_atwater(prot, fat, carbs))} "
                f"ккал). Проверьте цифры.")
    return ""


TABLEWARE_LIMITS = {"support": (2, 100, "см"), "vessel": (30, 5000, "мл")}


def _personal_edit(raw: dict, defaults: list, tables) -> dict:
    """Забыть умолчание или запомнить посуду: проверенное изменение для Personal.apply."""
    if raw.get("op") == "forget_default":
        row = next((d for d in defaults if d["id"] == raw.get("default_id")), None)
        if row is None:
            raise MemoryEditRejected("Какое умолчание забыть? Список — /memory.")
        return {"op": "forget_default", "default_id": row["id"], "before": dict(row)}
    if tables is None:
        raise MemoryEditRejected("Размеры посуды сейчас не используются.")
    entries, items = [], list(raw.get("tableware") or [])
    if any(t.get("value") is not None for t in items):
        items = [t for t in items if t.get("value") is not None]    # «забыть» — только если ничего не названо
    for t in items:
        kind, ref = t.get("kind"), t.get("ref_id")
        table = tables.supports if kind == "support" else tables.vessels if kind == "vessel" else {}
        if ref not in table:
            raise MemoryEditRejected("Не понял, какая это посуда. Можно указать размер тарелки, блюдца, кружки, "
                                     "стакана, миски (см или мл).")
        lo, hi, unit = TABLEWARE_LIMITS[kind]
        value = t.get("value")
        if value is not None and not lo <= float(value) <= hi:
            raise MemoryEditRejected(f"Размер «{table[ref][1]}» {value} {unit} — так не бывает. Проверьте, пожалуйста.")
        entries.append({"ref_id": tableware_id(kind, ref), "value": float(value) if value is not None else None,
                        "title": table[ref][1], "unit": unit, "standard": table[ref][0]})
    if not entries:
        raise MemoryEditRejected("Не понял, какая посуда и какого размера.")
    return {"op": "tableware", "tableware": entries}


def prepare_memory_edit(memory: Memory, owner: int, raw: dict, allowed_ids: set, defaults: list = (),
                        tables=None) -> dict:
    """Ответ Claude → проверенное изменение для Memory.apply / Personal.apply (+ 'before' для показа).
    Иначе MemoryEditRejected."""
    if raw.get("op") in ("forget_default", "tableware"):
        return _personal_edit(raw, list(defaults), tables)
    op = raw.get("op")
    pid = raw.get("product_id") if raw.get("product_id") in allowed_ids else None
    name = strip_weight(_clean(raw.get("name"), 40) or "")
    brand, full_name = _clean(raw.get("brand"), 60), _clean(raw.get("full_name"), 80)
    given = raw.get("per100") or {}
    if op == "add" and pid is None and name:
        existing = memory.find(owner, name, brand, full_name)
        if existing is not None:
            op, pid = "update", existing["id"]           # такой продукт уже есть — это изменение
    if op in ("update", "delete") and pid is None:
        raise MemoryEditRejected("Какой продукт в памяти вы имеете в виду? Список — /memory.")
    before = memory.get(owner, pid) if pid is not None else None
    change = {"op": op, "product_id": pid, "set_default": bool(raw.get("set_default")) and op != "delete",
              "basis": raw.get("basis") or "as_eaten", "product_type": raw.get("product_type") or "other"}
    if op == "delete":
        return {**change, "name": before["name"], "brand": before["brand"], "full_name": before["full_name"],
                "per100": list(per100_of(before)), "before": dict(before)}
    old = per100_of(before) if before is not None else (None, None, None, None)
    values = [given.get(k) if given.get(k) is not None else o
              for k, o in zip(("kcal", "protein", "fat", "carbs"), old)]
    if any(v is None for v in values[1:]):
        raise MemoryEditRejected("Нужны белки, жиры и углеводы на 100 г (калорийность можно не писать).")
    prot, fat, carbs = (float(v) for v in values[1:])
    kcal = float(given["kcal"]) if given.get("kcal") is not None else (
        _atwater(prot, fat, carbs) if before is None or any(given.get(k) is not None for k in
                                                              ("protein", "fat", "carbs")) else float(values[0]))
    per100 = (round(kcal, 1), prot, fat, carbs)
    problem = check_per100(per100)
    if problem:
        raise MemoryEditRejected(problem)
    change.update(name=name or (before["name"] if before else "Продукт"),
                  brand=brand if brand is not None else (before["brand"] if before else None),
                  full_name=full_name if full_name is not None else (before["full_name"] if before else None),
                  per100=list(per100), before=dict(before) if before is not None else None,
                  # Названные человеком числа; ккал, посчитанные по трём названным Б/Ж/У, — тоже его данные.
                  given=[k for k in NUTRIENTS if given.get(k) is not None or
                         (k == "kcal" and all(given.get(m) is not None for m in ("protein", "fat", "carbs")))])
    if before is not None and op == "update" and same_numbers(per100, per100_of(before)) \
            and (change["name"], change["brand"], change["full_name"]) == \
            (before["name"], before["brand"], before["full_name"]) \
            and (not change["set_default"] or before["is_default"]):
        raise MemoryEditRejected("В памяти уже так — менять нечего.")
    return change


def _clean(text: Optional[str], limit: int) -> Optional[str]:
    if text is None:
        return None
    text = sanitize_model_text(str(text), max_len=limit)
    return text or None


def ref_view(rows) -> list:
    """Строки справочника для запроса Claude: id, название, состояние (цифры Claude не нужны — их берёт код)."""
    return [{"ref_id": r.id, "name": r.name, "state": r.state, **({"also": list(r.synonyms)} if r.synonyms else {})}
            for r in rows]


class Estimator:
    def __init__(self, runner: ClaudeRunner, config: Config, memory: Memory, prompt_file):
        self.runner = runner
        self.config = config
        self.memory = memory
        self.prompt_file = prompt_file
        self.mass_prompt_file = prompt_file.parent / "mass.txt"
        self.personal = Personal(memory.db)

    async def estimate(self, owner: int, text: str, photo: Optional[bytes], today_names: list,
                       timeout: int, context: Optional[dict] = None) -> Estimation:
        """context: reply_to, recent_entries, open_questions (см. Worker._context)."""
        context = context or {}
        reply_to = context.get("reply_to")
        recent = context.get("recent_entries", [])
        open_q = context.get("open_questions", [])
        context_text = " ".join([text or ""] + [e.get("text") or "" for e in ([reply_to] if reply_to else [])])
        # Ответ на вопрос о фото без подписи: продукт назван только в вопросе бота — по нему и ищем память.
        context_text += "".join(" " + " ".join(q.get("questions") or []) + " " + (q.get("original_text") or "")
                                for q in ([reply_to] if reply_to else []) + list(open_q) if q.get("photo_attached"))
        candidates = self.memory.candidates(owner, context_text)
        payload = {
            "text": text or "",
            "reply_to": reply_to,
            "recent_entries": recent,
            "open_questions": open_q,
            "memory_candidates": [{"id": r["id"], "name": r["name"], "brand": r["brand"],
                                   "full_name": r["full_name"], "is_default": bool(r["is_default"]),
                                   "uses": r["uses"], "basis": r["basis"]} for r in candidates],
            "today_names": today_names,
            "now": context.get("now"),
        }
        ref_rows = self.reference_candidates(context_text)
        if ref_rows:
            payload["reference_candidates"] = ref_view(ref_rows)
        # Ваши умолчания — только для продуктов из этого сообщения (обычно их нет, и ключа тоже нет).
        defaults = self.personal.matching_defaults(owner, context_text)
        if defaults:
            payload["personal_defaults"] = [{"id": d["id"], "product": d["subject_name"], "question": d["question"],
                                             "answer": d["answer"]} for d in defaults]
        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        if photo is not None:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                         "data": base64.b64encode(photo).decode("ascii")}})
        result = await self.runner.run(self.prompt_file, ESTIMATE_SCHEMA, content, timeout,
                                       purpose=estimate_purpose(text, photo))
        data = result.data
        kind = data.get("kind") if data.get("kind") in KINDS else "not_food"
        questions = tuple(q for q in (_clean(q, 200) for q in (data.get("questions") or [])[:2]) if q)
        # Номера записей и вопросов принимаются только из переданного контекста.
        allowed_entries = {e["entry_id"] for e in recent}
        allowed_questions = {q["question_id"] for q in open_q}
        if reply_to and reply_to.get("type") == "food_entry":
            allowed_entries.add(reply_to["entry_id"])
        if reply_to and reply_to.get("type") == "question":
            allowed_questions.add(reply_to["question_id"])
        target = data.get("target_entry_id") if data.get("target_entry_id") in allowed_entries else None
        answers = data.get("answers_question_id") if data.get("answers_question_id") in allowed_questions else None
        raw_items = data.get("items") or []
        if kind == "clarification" and target is None:
            kind = "incomplete"  # непонятно, к какой записи — спросить
        if kind in ("food", "clarification") and not raw_items:
            kind = "incomplete" if kind == "clarification" else "not_food"
        allowed_memory = {r["id"] for r in candidates}
        if kind == "memory_edit":
            try:
                edit = prepare_memory_edit(self.memory, owner, data.get("memory_edit") or {}, allowed_memory,
                                           defaults, self.config.mass)
            except MemoryEditRejected as exc:
                return Estimation("incomplete", questions=(str(exc),), answers_question_id=answers)
            return Estimation("memory_edit", answers_question_id=answers, memory_edit=edit)
        if kind == "recipe":
            return Estimation("recipe", answers_question_id=answers)     # рецепт разбирает bot/recipe.py
        if kind not in ("food", "clarification"):
            return Estimation(kind, questions=questions, answers_question_id=answers)
        items, lookups, conflicts, notes, ambiguities = [], 0, [], [], []
        mass_calls = 0
        if kind == "food" and photo is not None and self.config.mass is not None:
            mass_calls = await self._measure(owner, text, photo, raw_items, timeout)
        try:
            for raw in raw_items:
                item, did_lookup = await self.resolve(owner, raw, allowed_memory, conflicts, notes, ambiguities,
                                                      allowed_refs={r.id for r in ref_rows})
                items.append(item)
                fat = self.fat_line(item)
                if fat is not None:
                    items.append(fat)
                lookups += did_lookup
        except ObviousTypo as typo:
            # Невозможное значение (даже «подтверждённое») — не записываем, спрашиваем.
            return Estimation("incomplete", lookups=lookups, questions=(typo.question,), mass_calls=mass_calls)
        if answers is None and kind == "food":
            for it in items:
                if it.kcal > OBVIOUS_TYPO_KCAL:
                    # Очевидная опечатка (правило пользователя): > 3000 ккал на продукт — не пишем, уточняем.
                    return Estimation("incomplete", lookups=lookups, questions=(
                        f"«{it.name}» {round(it.grams)} г — это около {round(it.kcal)} ккал, похоже на опечатку. "
                        f"Уточните количество.",), mass_calls=mass_calls)
        interpretation = _clean(data.get("interpretation") or None, 250)
        target_date = _valid_past_day(data.get("target_date"), (context.get("now") or {}).get("date"),
                                      allow_today=kind == "clarification")
        if target_date == "too_old":
            return Estimation("incomplete", lookups=lookups,
                              questions=("Записать задним числом можно не раньше года назад. Какой это был день?",),
                              mass_calls=mass_calls)
        return Estimation(kind, tuple(items), lookups, target, answers, questions, interpretation, target_date,
                          memory_conflicts=tuple(conflicts), memory_notes=tuple(notes),
                          ambiguities=tuple(dict.fromkeys(ambiguities)), mass_calls=mass_calls)

    async def _measure(self, owner: int, text: str, photo: bytes, raw_items: list, timeout: int) -> int:
        """Второй вызов Claude: наблюдения по фото для продуктов с оценённой массой (bot/mass.py).
        Граммы, разброс и пояснение подставляются в raw["mass"]; при любой неудаче остаются граммы первого вызова.
        Возвращает число сделанных вызовов (0 или 1)."""
        tables = personalize(self.config.mass, self.personal.tableware(owner))   # ваша посуда вместо стандартной
        todo = {i: r for i, r in enumerate(raw_items[:30])
                if isinstance(r, dict) and isinstance(r.get("mass"), dict) and r["mass"].get("how") == "estimated"}
        if not todo:
            return 0
        payload = {"text": text or "",
                   "items": [{"index": i, "name": _clean(r.get("name"), 40) or "?"} for i, r in todo.items()],
                   "reference": mass_measure.reference_payload(tables)}
        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)},
                   {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                 "data": base64.b64encode(photo).decode("ascii")}}]
        try:
            result = await self.runner.run(self.mass_prompt_file, mass_measure.schema(tables), content, timeout,
                                           purpose="estimate_mass")
        except ClaudeError as exc:
            log.warning("масса по фото: вызов не удался (%s), остаются оценки первого вызова", exc.kind)
            return 1
        data = result.data if isinstance(result.data, dict) else {}
        view = data.get("view") if data.get("view") in mass_measure.VIEWS else "top"
        done = set()
        for obs in data.get("measurements") or []:
            i = obs.get("index") if isinstance(obs, dict) else None
            if i not in todo or i in done:
                continue
            name = strip_weight(_clean(todo[i].get("name"), 40) or "") or "Продукт"
            measured = mass_measure.compute(obs, view, name, tables, self.config.algorithm)
            if measured is None:
                continue
            done.add(i)
            todo[i]["mass"] = {**todo[i]["mass"], "grams": measured.grams, "cv": measured.cv,
                               "method": measured.method, "note": measured.note}
        return 1

    def reference_candidates(self, text: str) -> list:
        return self.config.reference.candidates(text) if self.config.reference is not None else []

    def _memory_match(self, owner: int, name: str, brand: Optional[str]):
        """Такой же продукт в памяти (приоритет над справочником и типичными значениями) или None:
        точное совпадение названия и бренда; без бренда — основной вариант или единственный."""
        row = self.memory.find(owner, name, brand)
        if row is not None or brand:
            return row
        variants = self.memory.variants(owner, name)
        defaults = [v for v in variants if v["is_default"]]
        return defaults[0] if defaults else (variants[0] if len(variants) == 1 else None)

    async def resolve(self, owner: int, raw: dict, allowed_memory: set,
                      conflicts: Optional[list] = None, notes: Optional[list] = None,
                      ambiguities: Optional[list] = None, allowed_refs: set = frozenset()) -> "tuple[Item, int]":
        """Сырой продукт от Claude → Item с числами (память, этикетка, поиск). Используется и итогом дня.
        conflicts — названные человеком числа расходятся с тоже названными им числами в памяти (память
        не меняется, будет вопрос); notes — оценки в памяти заменены названными числами. Итог дня передаёт
        None: память он не меняет."""
        prm = self.config.algorithm
        try:
            name = strip_weight(_clean(raw["name"], 40) or "") or "Продукт"
            brand = _clean(raw.get("brand"), 60)
            mass, cooking, nut = raw["mass"], raw["cooking"], raw["nutrition"]
            per100, basis, ptype = _per100(nut["per100"]), nut["basis"], nut["product_type"]
            source = nut["source"]
            dish_class = nut.get("dish_class") if nut.get("dish_class") in DISH_CLASSES else None
            category_cv = float(nut["category_cv_pct"]) / 100 if nut.get("category_cv_pct") is not None else None
        except (KeyError, TypeError, ValueError) as exc:
            raise ClaudeError("invalid_output", f"продукт: {type(exc).__name__}") from None
        if source != "memory" and per100[0] > IMPOSSIBLE_KCAL_PER_100G:
            # Проверка ДО сохранения этикетки в память — невозможные числа туда не попадают.
            raise ObviousTypo(f"У «{name}» указано {round(per100[0])} ккал на 100 г — так не бывает, похоже на опечатку. "
                              f"Уточните калорийность.")

        product_id, nutrition_source, did_lookup, ref_id = None, source, 0, None
        mem_row = None
        if source == "memory" and nut.get("memory_id") in allowed_memory:
            mem_row = self.memory.get(owner, nut["memory_id"])
        elif source in ("reference", "category"):
            mem_row = self._memory_match(owner, name, brand)      # ваша память — всегда раньше справочника
        ref = self.config.reference.get(nut.get("ref_id")) \
            if source == "reference" and self.config.reference is not None and nut.get("ref_id") in allowed_refs \
            else None
        if mem_row is not None:
            row, nutrition_source = mem_row, "memory"
            per100 = (row["per100_kcal"], row["per100_protein"], row["per100_fat"], row["per100_carbs"])
            basis, ptype, product_id = row["basis"], row["product_type"], row["id"]
            cv = prm.memory_cv(row)
            if ambiguities is not None and nut.get("variant_guess"):
                # Вариант выбран по частоте, а не по уточнению человека: проверяем по базе и сообщаем в конце ответа
                # (вопрос не задаём — решение пользователя).
                variants = self.memory.variants(owner, row["name"])
                if len(variants) > 1 and not any(v["is_default"] for v in variants) \
                        and row["id"] == variants[0]["id"]:
                    ambiguities.append(render.variant_note(variants))
            self.memory.touch(owner, product_id)
        elif ref is not None:
            per100, basis, ptype, ref_id = ref.per100, ref.basis, ref.product_type, ref.id
            nutrition_source = "reference"
            if ref.kind == "dish":      # блюдо справочника: типичный рецепт — разброс его класса (из данных)
                dish_class, cv = ref.dish_class, self.config.reference.classes[ref.dish_class].cv
            else:
                cv = prm.reference_product_cv
        elif source == "label":
            cv = prm.content_cv("label", ptype, None)
            # Какие числа назвал сам человек (остальные — типичные, подставленные Claude).
            given = frozenset(g for g in (nut.get("given") or []) if g in NUTRIENTS) or frozenset(NUTRIENTS)
            existing = self.memory.find(owner, name, brand)
            if existing is None:
                product_id = self.memory.upsert(owner, name, brand, per100, basis, "label", ptype,
                                                given=given)  # новый продукт — сразу
            else:
                per100, product_id = self._against_memory(owner, existing, per100, given, basis, ptype,
                                                          conflicts, notes)
        else:
            nutrition_source = "category"
            per100, cv = self._category_values(name, per100, dish_class, ptype, category_cv)
            query = _clean(raw["lookup"].get("query"), 80) if raw["lookup"].get("needed") else None
            if query:
                found_row, did_lookup = await self._lookup(owner, query, brand, per100, ptype, name)
                if found_row is not None:
                    per100 = (found_row["per100_kcal"], found_row["per100_protein"],
                              found_row["per100_fat"], found_row["per100_carbs"])
                    basis, product_id, nutrition_source = found_row["basis"], found_row["id"], "web"
                    cv = prm.content_cv("web", ptype, None)
                    if notes is not None:
                        # Не молча: человек видит, что цифры не с этикетки, и может прислать её.
                        site = found_row["source_domain"] or "сайт без названия"
                        notes.append(f"«{name}»: КБЖУ найдены в интернете ({site}). Есть этикетка — "
                                     f"пришлите фото или цифры, пересчитаю по ней.")

        # Скрытый жир — только к продуктам с типичными значениями: в памяти, этикетке и найденном жир уже есть.
        fat_id = raw.get("fat_id") if nutrition_source in ("category", "reference") and self.config.mass is not None \
            and raw.get("fat_id") in self.config.mass.fats else None
        if fat_id and ref is not None and ref.kind == "dish" and fat_id not in fat_tables.ADDITIONS:
            fat_id = None     # жир рецепта блюда справочника уже внутри; можно только добавку сверху (сметана, соус)
        fat_count = raw.get("fat_count") if fat_id and isinstance(raw.get("fat_count"), (int, float)) \
            and not isinstance(raw.get("fat_count"), bool) else None
        portion = Portion(name, float(mass["grams"]), mass["how"], mass["basis"],
                          dict(zip(("kcal", "protein", "fat", "carbs"), per100)), basis, cv,
                          cooking["method"], cooking["group"],
                          mass_cv=mass.get("cv") if mass["how"] == "estimated" else None)
        v = point_values(portion, prm)
        if v["kcal"] > 5000:
            raise ObviousTypo(f"«{name}» {round(portion.grams)} г — это около {round(v['kcal'])} ккал, "
                              f"похоже на опечатку. Уточните количество.")
        try:
            item = Item(name, portion.grams, mass["how"] == "estimated", v["kcal"], v["protein"], v["fat"],
                        v["carbs"], brand=brand, mass_how=mass["how"], mass_basis=mass["basis"],
                        cooking_method=cooking["method"], food_group=cooking["group"], per100=per100,
                        nutrition_basis=basis, nutrition_source=nutrition_source, product_type=ptype,
                        cv_content=cv, product_id=product_id, fat_id=fat_id, fat_count=fat_count,
                        # Вопросы — только к «типичному» составу: память, этикетка и найденное уже точны.
                        unknowns=clean_unknowns(raw.get("unknowns"))
                        if nutrition_source in ("category", "reference") else (), ref_id=ref_id,
                        dish_class=dish_class if nutrition_source in ("category", "reference") else None,
                        mass_cv=portion.mass_cv, mass_method=mass.get("method") if portion.mass_cv else None,
                        mass_note=mass.get("note") if portion.mass_cv else None)
        except InvalidItem as exc:
            raise ClaudeError("invalid_output", str(exc)) from None
        return item, did_lookup

    def _category_values(self, name: str, per100: tuple, dish_class: Optional[str], ptype: str,
                         category_cv: Optional[float]) -> "tuple[tuple, float]":
        """Типичные значения Claude: разброс — по классу блюда (посчитан из данных справочника), а не от Claude.
        Калорийность вне допустимого диапазона класса или не сходится с Б/Ж/У — ккал по Б/Ж/У, разброс
        максимальный (class_invalid_cv), запись в лог."""
        prm = self.config.algorithm
        classes = self.config.reference.classes if self.config.reference is not None else {}
        cls = classes.get(dish_class) if dish_class else None
        if cls is None:
            return per100, prm.content_cv("category", ptype, category_cv)
        kcal, prot, fat, carbs = per100
        atwater = _atwater(prot, fat, carbs)
        if abs(kcal - atwater) > max(0.15 * kcal, 20) or not cls.kcal_min <= kcal <= cls.kcal_max:
            log.warning("типичные значения «%s» (%s): %.0f ккал не проходят проверку класса (%.0f–%.0f, по Б/Ж/У %.0f)"
                        " — ккал по Б/Ж/У, разброс %.0f%%", name, cls.id, kcal, cls.kcal_min, cls.kcal_max, atwater,
                        prm.class_invalid_cv * 100)
            return (round(atwater, 1), prot, fat, carbs), prm.class_invalid_cv
        return per100, cls.cv

    def fat_line(self, item: Item) -> Optional[Item]:
        """Строка скрытого жира к продукту (fat_id из таблицы) или None. Граммы и состав — из reference_mass.ini."""
        tables = self.config.mass
        spec = tables.fats.get(item.fat_id) if tables is not None and item.fat_id else None
        if spec is None or not item.grams:
            return None
        grams = item.grams * spec.amount / 100 if spec.mode == "per100" else spec.amount * (item.fat_count or 1.0)
        if grams < fat_tables.MIN_FAT_GRAMS:
            return None
        grams = float(round(min(grams, fat_tables.MAX_FAT_GRAMS)))
        portion = Portion(spec.name, grams, "estimated", "as_eaten",
                          dict(zip(("kcal", "protein", "fat", "carbs"), spec.per100)), "as_eaten",
                          fat_tables.FAT_CONTENT_CV, mass_cv=spec.cv)
        v = point_values(portion, self.config.algorithm)
        return Item(spec.name, grams, True, v["kcal"], v["protein"], v["fat"], v["carbs"], mass_how="estimated",
                    per100=spec.per100, nutrition_source="category", cv_content=fat_tables.FAT_CONTENT_CV,
                    mass_cv=spec.cv, mass_method="fat")

    def _against_memory(self, owner: int, existing, stated: tuple, given: frozenset, basis: str, ptype: str,
                        conflicts: Optional[list], notes: Optional[list]) -> "tuple[tuple, int]":
        """Продукт уже в основной памяти. Сравниваются только числа, названные человеком сейчас:
        - в памяти то же — берётся память (и её оценки для неназванных чисел — без новых догадок);
        - в памяти на этом месте оценка или найденное — заменяется названным числом без вопроса;
        - в памяти другое число, тоже названное человеком, — вопрос «опечатка?» (conflicts).
        Возвращает (состав для записи, id продукта)."""
        mem, mem_given = per100_of(existing), given_of(existing)
        idx = {n: i for i, n in enumerate(NUTRIENTS)}
        differ = [n for n in NUTRIENTS if n in given and not same_numbers((stated[idx[n]],), (mem[idx[n]],))]
        fills = {n: stated[idx[n]] for n in differ if n not in mem_given}
        typos = [n for n in differ if n in mem_given]
        if fills and notes is not None:
            self.memory.fill_given(owner, existing["id"], fills)
            what = "найденного" if existing["source"] == "web" else "оценки"
            notes.append("В памяти уточнено: " + ", ".join(
                f"{NUTRIENT_NAMES[n]} {_num(v)} (вместо {what} ~{_num(mem[idx[n]])})" for n, v in fills.items())
                + f" — «{existing['name']}».")
            existing = self.memory.get(owner, existing["id"])
            mem = per100_of(existing)
        merged = tuple(stated[i] if n in given else mem[i] for i, n in enumerate(NUTRIENTS))
        if typos and conflicts is not None and not any(c["product_id"] == existing["id"] for c in conflicts):
            conflicts.append({"op": "update", "product_id": existing["id"], "name": existing["name"],
                              "brand": existing["brand"], "full_name": existing["full_name"],
                              "per100": list(merged), "basis": basis, "product_type": ptype,
                              "set_default": False, "given": sorted(given), "before": dict(existing)})
        if not differ:
            self.memory.touch(owner, existing["id"])
        return merged, existing["id"]

    async def _lookup(self, owner: int, query: str, brand: Optional[str], reference: tuple, ptype: str,
                      name: str):
        """(строка памяти или None, был ли настоящий поиск)."""
        cached = self.memory.cached_lookup(owner, query)
        if cached is not None:
            return (self.memory.get(owner, cached["product_id"]) if cached["found"] else None), 0
        found = await web.lookup(self.runner, self.config, query, brand, reference)
        if found is None:
            self.memory.record_lookup(owner, query, None)
            return None, 1
        # В память — название продукта (без веса), а не поисковый запрос.
        pid = self.memory.upsert(owner, name, brand, found.per100, found.basis, "web", ptype, found.domain)
        self.memory.record_lookup(owner, query, pid)
        return self.memory.get(owner, pid), 1
