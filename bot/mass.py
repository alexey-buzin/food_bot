"""Масса по фото: Claude только наблюдает (какая единица, какая доля тарелки, какая посуда), граммы считает код.

Второй вызов Claude (purpose estimate_mass) делается, только если есть фото и у продукта масса оценена,
а не названа. Ответ проверяется по таблицам reference_mass.ini; при любой неувязке остаются граммы первого вызова.

Способы (method):
- units  — стандартная единица × количество × размер;
- mound  — еда на предмете известного размера: длина и ширина пятна — доли размера предмета, высота — в см;
- vessel — еда в посуде известного объёма: доля заполнения;
- guess  — опереться не на что: граммы прямо, разброс шире;
- keep   — масса следует из текста (например, «полпачки»), а не из фото: без изменений.
"""
import configparser
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from bot import fats as fat_tables
from bot.nutrition import Params, group_key, point_values, portion_from_item

METHODS = ("units", "mound", "vessel", "guess", "keep")
VIEWS = ("top", "angle", "side")
SHAPES = ("mound", "layer", "block")     # горка (полуэллипсоид), ровный овальный слой, прямоугольный кусок
MIN_GRAMS, MAX_GRAMS = 5.0, 2000.0

_ID_RE = re.compile(r"[a-z][a-z0-9_]{0,30}")
_SECTIONS = ("supports", "vessels", "density", "units", "sizes", "fats")


class MassTablesError(ValueError):
    pass


@dataclass(frozen=True)
class Tables:
    supports: dict      # id → (размер см, название)
    vessels: dict       # id → (объём мл, название)
    density: dict       # id → (г/мл, название)
    units: dict         # id → (г, название)
    sizes: dict         # small | normal | large → коэффициент
    fats: dict          # id из bot.fats.FAT_IDS → FatSpec (скрытый жир)


def _entries(section, name: str, lo: float, hi: float) -> dict:
    out = {}
    for key, raw in section.items():
        if not _ID_RE.fullmatch(key):
            raise MassTablesError(f"reference_mass.ini [{name}]: недопустимый id")
        number, sep, title = raw.partition("|")
        try:
            value = float(number.strip().replace(",", "."))
        except ValueError:
            raise MassTablesError(f"reference_mass.ini [{name}] {key}: ожидается число") from None
        if not (math.isfinite(value) and lo <= value <= hi):
            raise MassTablesError(f"reference_mass.ini [{name}] {key}: число вне диапазона {lo}–{hi}")
        title = title.strip()
        if not sep or not title or len(title) > 60:
            raise MassTablesError(f"reference_mass.ini [{name}] {key}: нужно «число | название»")
        out[key] = (value, title)
    if not out:
        raise MassTablesError(f"reference_mass.ini [{name}]: раздел пуст")
    return out


def load_tables(path: Path) -> Tables:
    ini = configparser.ConfigParser(interpolation=None)
    try:
        if not ini.read(path, encoding="utf-8"):
            raise MassTablesError("reference_mass.ini не найден")
    except configparser.Error:
        raise MassTablesError("reference_mass.ini: ошибка разбора") from None
    for name in _SECTIONS:
        if not ini.has_section(name):
            raise MassTablesError(f"reference_mass.ini: нет раздела [{name}]")
    sizes = {}
    for key in ("small", "normal", "large"):
        try:
            sizes[key] = ini.getfloat("sizes", key)
        except (configparser.Error, ValueError):
            raise MassTablesError(f"reference_mass.ini [sizes]: нет числа {key}") from None
        if not 0.3 <= sizes[key] <= 3:
            raise MassTablesError(f"reference_mass.ini [sizes] {key}: число вне диапазона 0.3–3")
    fats = {}
    for key in fat_tables.FAT_IDS:
        if not ini.has_option("fats", key):
            raise MassTablesError(f"reference_mass.ini [fats]: нет строки {key}")
        try:
            fats[key] = fat_tables.parse_fat(key, ini.get("fats", key))
        except ValueError as exc:
            raise MassTablesError(f"reference_mass.ini {exc}") from None
    return Tables(supports=_entries(ini["supports"], "supports", 2, 100),
                  vessels=_entries(ini["vessels"], "vessels", 30, 5000),
                  density=_entries(ini["density"], "density", 0.1, 2.0),
                  units=_entries(ini["units"], "units", 1, 1500),
                  sizes=sizes, fats=fats)


def schema(t: Tables) -> dict:
    """Строгая схема ответа: id — только из таблиц, числа — в границах."""
    def ids(table: dict) -> dict:
        return {"type": ["string", "null"], "enum": [*table, None]}
    measurement = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "index": {"type": "integer", "minimum": 0, "maximum": 29},
            "method": {"type": "string", "enum": list(METHODS)},
            "unit_id": ids(t.units),
            "count": {"type": ["number", "null"], "minimum": 0.25, "maximum": 50},
            "size": {"type": ["string", "null"], "enum": [*t.sizes, None]},
            "support_id": ids(t.supports),
            "length_frac": {"type": ["number", "null"], "minimum": 0.02, "maximum": 2.5},
            "width_frac": {"type": ["number", "null"], "minimum": 0.02, "maximum": 2.5},
            "height_cm": {"type": ["number", "null"], "minimum": 0.2, "maximum": 20},
            "shape": {"type": ["string", "null"], "enum": [*SHAPES, None]},
            "vessel_id": ids(t.vessels),
            "fill": {"type": ["number", "null"], "minimum": 0.05, "maximum": 1},
            "density_id": ids(t.density),
            "guess_grams": {"type": ["number", "null"], "minimum": MIN_GRAMS, "maximum": MAX_GRAMS},
        },
        "required": ["index", "method", "unit_id", "count", "size", "support_id", "length_frac", "width_frac",
                     "height_cm", "shape", "vessel_id", "fill", "density_id", "guess_grams"],
    }
    return {"type": "object", "additionalProperties": False,
            "properties": {"view": {"type": "string", "enum": list(VIEWS)},
                           "measurements": {"type": "array", "maxItems": 30, "items": measurement}},
            "required": ["view", "measurements"]}


def reference_payload(t: Tables) -> dict:
    """Таблицы для запроса: модель видит id, названия и размеры (расчёт — не её дело)."""
    return {
        "supports": [{"id": k, "name": n, "size_cm": v} for k, (v, n) in t.supports.items()],
        "vessels": [{"id": k, "name": n} for k, (_, n) in t.vessels.items()],
        "densities": [{"id": k, "name": n} for k, (_, n) in t.density.items()],
        "units": [{"id": k, "name": n, "grams": v} for k, (v, n) in t.units.items()],
        "sizes": list(t.sizes),
    }


@dataclass(frozen=True)
class Measured:
    grams: float
    method: str        # units | mound | vessel | guess
    cv: float          # разброс массы, доля
    note: str          # «плов ~280 г — …» (без префикса)


def _num(v: float) -> str:
    text = f"{v:.1f}".rstrip("0").rstrip(".") if v < 10 else f"{v:.0f}"
    return text.replace(".", ",")


def _stem(word: str) -> str:
    word = word.lower().replace("ё", "е")
    if len(word) >= 5 and word.endswith("ец"):
        return word[:-2]                              # беглая гласная: «огурец»/«огурцы»
    return word[:-1] if len(word) >= 4 else word     # «банан»/«бананы», «яйцо»/«яйца»


def unit_for_name(name: str, t: Tables) -> Optional[str]:
    """Штучный продукт таблицы [units], на который похоже название («Бананы спелые» → banana), или None.
    Название единицы до скобок, варианты через запятую; каждое её слово — начало соответствующего слова продукта."""
    words = re.findall(r"[а-яёa-z]+", name.lower())
    for uid, (_, title) in t.units.items():
        for variant in title.split("(")[0].split(","):
            unit_words = re.findall(r"[а-яёa-z]+", variant.lower())
            if unit_words and len(words) >= len(unit_words) and all(
                    w.replace("ё", "е").startswith(_stem(u)) for w, u in zip(words, unit_words)):
                return uid
    return None


def compute(obs: dict, view: str, name: str, t: Tables, prm: Params) -> Optional[Measured]:
    """Одно наблюдение → граммы, разброс, пояснение. None — не измерено (оставить граммы первого вызова)."""
    method = obs.get("method")
    angled = view in ("angle", "side")
    try:
        if method == "units":
            unit, size = t.units.get(obs.get("unit_id")), t.sizes.get(obs.get("size") or "normal")
            count = obs.get("count")
            if unit is None or size is None or not count:
                return None
            each = unit[0] * size
            grams, cv = each * count, prm.mass_cv_units
            note = f"{_num(count)} шт. по ~{_num(each)} г ({unit[1]})"
        elif method in ("mound", "vessel"):
            density = t.density.get(obs.get("density_id"))
            if density is None:
                return None
            cv = prm.mass_cv_photo_angle if angled else prm.mass_cv_photo_top
            if method == "vessel":
                vessel, fill = t.vessels.get(obs.get("vessel_id")), obs.get("fill")
                if vessel is None or not fill:
                    return None
                grams = vessel[0] * fill * density[0]
                note = f"{vessel[1]}, заполнено ~{round(fill * 100)}%"
            else:
                support, shape = t.supports.get(obs.get("support_id")), obs.get("shape")
                lf, wf, h = obs.get("length_frac"), obs.get("width_frac"), obs.get("height_cm")
                if support is None or shape not in SHAPES or not (lf and wf and h):
                    return None
                length, width = lf * support[0], wf * support[0]
                factor = {"mound": math.pi / 8, "layer": math.pi / 4, "block": 1.0}[shape]
                grams = factor * length * width * h * density[0]
                kind = {"mound": "горка", "layer": "слой", "block": "кусок"}[shape]
                note = (f"{kind} ~{_num(length)}×{_num(width)}×{_num(h)} см, "
                        f"для масштаба: {support[1]} ~{_num(support[0])} см")
        elif method == "guess":
            grams = obs.get("guess_grams")
            if not grams:
                return None
            cv = prm.mass_cv_guess
            note = "опереться не на что, оценка на глаз"
        else:
            return None                       # keep и всё неизвестное — без изменений
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(grams) and MIN_GRAMS <= grams <= MAX_GRAMS):
        return None
    grams = float(round(grams))
    return Measured(grams, method, cv, f"{name} ~{_num(grams)} г — {note} (±{round(cv * 100)}%)")


CARRY_TOLERANCE = 0.10   # граммы нового ответа в пределах ±10% от измеренных — модель приняла их как есть


def carry_measured(items, old_items, prm: Params) -> tuple:
    """Уточнение записи или пересчёт дня: продукты с оценённой массой, которые уже были измерены по фото
    (то же название, граммы в пределах 10%), сохраняют прежние граммы, способ, разброс и пояснение.
    Если граммы изменились заметно — модель или человек поменяли их намеренно: без переноса."""
    measured = {}
    for old in old_items:
        if old.mass_method and old.mass_how == "estimated" and old.grams:
            measured.setdefault(group_key(old.name), old)
    out = []
    for it in items:
        old = measured.get(group_key(it.name))
        if (old is None or it.mass_how != "estimated" or it.mass_method or not it.grams
                or abs(it.grams - old.grams) > CARRY_TOLERANCE * old.grams):
            out.append(it)
            continue
        it = replace(it, grams=old.grams, mass_cv=old.mass_cv, mass_method=old.mass_method, mass_note=old.mass_note)
        v = point_values(portion_from_item(it), prm)
        out.append(replace(it, kcal=v["kcal"], protein_g=v["protein"], fat_g=v["fat"], carbs_g=v["carbs"]))
    return tuple(out)
