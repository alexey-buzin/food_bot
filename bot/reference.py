"""Общий справочник (один на всех аккаунтов, без личных данных): базовые продукты USDA и частые блюда.

Файлы в reference/ проверяются при старте (ошибка — бот не запускается). Справочник не смешивается с
памятью: память продуктов и ваших рецептов каждого аккаунта всегда в приоритете (bot/estimator.py).
Claude получает только подходящие по словам строки (reference_candidates) и выбирает ref_id — числа
берёт код отсюда.
"""
import csv
import math
import re
from dataclasses import dataclass
from pathlib import Path

_WORD_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)
PRODUCT_TYPES = ("dairy", "meat", "sauce", "snack", "other")
DISH_CLASSES = ("standard", "simple_cooked", "home_composite", "bakery", "cafe", "drinks")
CHECK_TOLERANCE = 0.20        # блюдо справочника: не дальше 20% хотя бы от одного опубликованного значения
CLASS_CV_MIN, CLASS_CV_MAX = 0.08, 0.40
# Допустимая калорийность класса: мин × 0,5 … макс × 1,5 по справочнику — ловит явные ошибки (900 ккал у бургера),
# но не отсекает реальные блюда, которых в справочнике нет (торт «Наполеон» 330 ккал при выпечке справочника до 260).
CLASS_RANGE_LOW, CLASS_RANGE_HIGH = 0.5, 1.5
# «Стандартный продукт»: разброс между разновидностями одного продукта в справочнике (какой именно сорт, жирность,
# часть туши — часто не сказано). Семейства — по id строк products.csv.
STANDARD_FAMILIES = {
    "milk": ("milk_0", "milk_1", "milk_2", "milk_3"),
    "cottage": ("cottage_cheese_1", "cottage_cheese_2", "cottage_cheese_4"),
    "sour_cream": ("sour_cream", "sour_cream_light"),
    "hard_cheese": ("cheese_hard", "cheese_cheddar", "cheese_parmesan"),
    "yogurt": ("yogurt_plain", "yogurt_greek", "yogurt_fruit"),
    "bread": ("bread_white", "bread_whole", "bread_rye"),
    "white_fish": ("cod_raw", "pollock_raw", "hake_raw", "tilapia_raw"),
    "red_fish": ("salmon_raw", "trout_raw"),
    "chicken_raw": ("chicken_breast_raw", "chicken_thigh_raw", "chicken_whole_raw"),
    "minced": ("beef_minced_raw", "pork_minced_raw", "chicken_minced_raw", "turkey_minced_raw"),
    "berries": ("strawberry", "raspberry", "blueberry", "blackcurrant", "cherry"),
    "citrus": ("orange", "mandarin", "grapefruit"),
    "stone_fruit": ("peach", "apricot", "plum"),
    "cooked_grain": ("buckwheat_boiled", "rice_boiled", "bulgur_boiled", "pearl_barley_boiled", "millet_boiled"),
    "nuts": ("walnuts", "almonds", "cashew", "hazelnuts", "peanuts"),
    "sausages": ("sausage_frankfurter", "bologna", "ham"),
}
MAX_CANDIDATES = 8


class ReferenceError_(ValueError):
    pass


def _norm(word: str) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", word.casefold().replace("ё", "е"))


def _words(text: str) -> list:
    return [_norm(w) for w in _WORD_RE.findall(text or "") if len(w) >= 3]


def _same_word(a: str, b: str) -> bool:
    """Одно слово в разных формах: общее начало не короче (меньшая длина − 1) и не меньше 3 букв, длины
    различаются не больше чем на 2 («банан/бананы», «яйцо/яйца», «гречка/гречку» — да;
    «варенье/вареная», «сыр/сырники» — нет)."""
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n >= max(3, min(len(a), len(b)) - 1) and abs(len(a) - len(b)) <= 2


def _stems(text: str) -> set:
    return {w.casefold().replace("ё", "е")[:5] for w in _WORD_RE.findall(text or "") if len(w) >= 3}


@dataclass(frozen=True)
class RefItem:
    id: str
    name: str
    synonyms: tuple
    state: str              # raw | cooked
    product_type: str
    per100: tuple           # ккал, белок, жир, углеводы
    kind: str = "product"   # product | dish
    dish_class: str = ""    # для блюд
    source: str = ""        # USDA fdc_id или «рецепт справочника»

    @property
    def basis(self) -> str:
        return "raw" if self.state == "raw" else "as_eaten"

    def stems(self) -> set:
        return _stems(" ".join((self.name,) + self.synonyms))

    def heads(self) -> set:
        """ГЛАВНЫЕ слова (первое слово названия и каждого синонима): «гречка», «банан», «плов»."""
        return {_norm(n.split()[0]) for n in (self.name,) + self.synonyms if n.split()} - {""}


def _check(item: RefItem, exempt: str = "") -> None:
    kcal, prot, fat, carbs = item.per100
    if not (0 <= kcal <= 950 and all(0 <= v <= 100 for v in (prot, fat, carbs)) and prot + fat + carbs <= 102):
        raise ReferenceError_(f"справочник {item.id}: числа вне границ")
    if not exempt and abs(kcal - (4 * prot + 9 * fat + 4 * carbs)) > max(0.15 * kcal, 20):
        raise ReferenceError_(f"справочник {item.id}: калорийность не сходится с Б/Ж/У")
    if item.state not in ("raw", "cooked") or item.product_type not in PRODUCT_TYPES:
        raise ReferenceError_(f"справочник {item.id}: неверное состояние или тип")


def load_products(path: Path) -> dict:
    items = {}
    try:
        with open(path, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", r["id"] or "") or r["id"] in items:
                    raise ReferenceError_(f"справочник: неверный или повторный id {r['id']!r}")
                item = RefItem(r["id"], r["name"].strip(), tuple(s.strip() for s in r["synonyms"].split(";") if s.strip()),
                               r["state"], r["product_type"],
                               tuple(float(r[k]) for k in ("kcal", "protein", "fat", "carbs")),
                               source=f"USDA {r['fdc_id']}")
                if not item.name:
                    raise ReferenceError_(f"справочник {item.id}: нет названия")
                _check(item, r.get("atwater_exempt", ""))
                items[item.id] = item
    except (OSError, KeyError, ValueError) as exc:
        if isinstance(exc, ReferenceError_):
            raise
        raise ReferenceError_(f"справочник продуктов: {type(exc).__name__}") from None
    if not items:
        raise ReferenceError_("справочник продуктов пуст")
    return items


@dataclass(frozen=True)
class DishClass:
    id: str
    cv: float           # разброс калорийности блюд этого класса (доля), посчитан из данных
    kcal_min: float     # допустимая калорийность на 100 г (для проверки «типичных» значений Claude)
    kcal_max: float
    samples: int


def _dish(row: dict, products: dict) -> RefItem:
    """Строка dishes.csv → блюдо с составом на 100 г, посчитанным из продуктов справочника."""
    iid = row["id"]
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", iid or ""):
        raise ReferenceError_(f"справочник блюд: неверный id {iid!r}")
    if row["dish_class"] not in DISH_CLASSES:
        raise ReferenceError_(f"справочник блюд {iid}: неизвестный класс")
    parts = {}
    for part in row["ingredients"].split(";"):
        key, _, grams = part.partition(":")
        if key not in products:
            raise ReferenceError_(f"справочник блюд {iid}: нет продукта {key!r}")
        parts[key] = float(grams)
        if not 0 < parts[key] <= 10000:
            raise ReferenceError_(f"справочник блюд {iid}: граммы {key} вне границ")
    cooked = float(row["cooked_grams"])
    raw_total = sum(parts.values())
    if not 0.2 <= cooked / raw_total <= 5:
        raise ReferenceError_(f"справочник блюд {iid}: вес готового не сходится с ингредиентами")
    per100 = tuple(round(sum(products[k].per100[i] * g / 100 for k, g in parts.items()) * 100 / cooked, 1)
                   for i in range(4))
    exempt = any(products[k].id in ("beer", "wine_red", "cocoa_powder") for k in parts)
    item = RefItem(iid, row["name"].strip(), tuple(x.strip() for x in row["synonyms"].split(";") if x.strip()),
                   "cooked", "other", per100, kind="dish", dish_class=row["dish_class"], source="рецепт справочника")
    _check(item, "exempt" if exempt else "")
    return item


def load_dishes(path: Path, check_path: Path, products: dict) -> "tuple[dict, dict]":
    """(блюда, семейства вариантов). Каждое блюдо должно быть сверено с опубликованными значениями."""
    checks = {}
    with open(check_path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            checks[r["id"]] = [float(v) for v in (r["check1_kcal"], r["check2_kcal"]) if (v or "").strip()]
    dishes, families = {}, {}
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r["id"] in dishes or r["id"] in products:
                raise ReferenceError_(f"справочник блюд: повторный id {r['id']}")
            dish = _dish(r, products)
            values = checks.get(dish.id) or []
            if not values:
                raise ReferenceError_(f"справочник блюд {dish.id}: нет сверки с опубликованными значениями")
            if not any(abs(dish.per100[0] - v) <= CHECK_TOLERANCE * v for v in values):
                raise ReferenceError_(f"справочник блюд {dish.id}: {dish.per100[0]} ккал расходится с опубликованными "
                                      f"значениями {values} больше чем на 20%")
            dishes[dish.id] = dish
            families.setdefault((r["family"], dish.dish_class), []).append(dish.id)
    return dishes, families, checks


def _cv(values: list) -> float:
    """Выборочный коэффициент вариации (деление на n − 1: по 2–3 значениям иначе разброс занижен)."""
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1)) / mean if mean > 0 else 0.0


def compute_classes(products: dict, dishes: dict, families: dict, checks: dict) -> dict:
    """Разброс и допустимая калорийность каждого класса — из данных справочника (валидация, а не догадка):
    - разброс вариантов одного блюда (плов со свининой / курицей / бараниной) — сколько стоит незнание варианта;
    - отклонение рецепта от опубликованных значений — сколько стоит незнание конкретного рецепта;
    - для «стандартного продукта» — разброс разновидностей одного продукта (STANDARD_FAMILIES)."""
    samples: dict = {c: [] for c in DISH_CLASSES}
    kcal: dict = {c: [] for c in DISH_CLASSES}
    for (family, cls), ids in families.items():
        if len(ids) > 1:
            samples[cls].append(_cv([dishes[i].per100[0] for i in ids]))
    for d in dishes.values():
        kcal[d.dish_class].append(d.per100[0])
        values = checks.get(d.id) or []
        if values:
            mean = sum(values) / len(values)
            samples[d.dish_class].append(abs(d.per100[0] - mean) / mean)
            if len(values) > 1:
                samples[d.dish_class].append(_cv(values))
    for ids in STANDARD_FAMILIES.values():
        present = [products[i].per100[0] for i in ids if i in products]
        if len(present) > 1:
            samples["standard"].append(_cv(present))
    kcal["standard"] = [p.per100[0] for p in products.values()]
    out = {}
    for c in DISH_CLASSES:
        s = samples[c]
        if not s or not kcal[c]:
            raise ReferenceError_(f"класс {c}: нет данных для проверки")
        cv = min(max(math.sqrt(sum(x * x for x in s) / len(s)), CLASS_CV_MIN), CLASS_CV_MAX)
        out[c] = DishClass(c, cv, min(kcal[c]) * CLASS_RANGE_LOW, min(max(kcal[c]) * CLASS_RANGE_HIGH, 950.0), len(s))
    return out


class Reference:
    def __init__(self, products: dict, dishes: dict = None, classes: dict = None):
        self.products = products
        self.dishes = dishes or {}
        self.classes = classes or {}
        self.items = {**products, **self.dishes}
        self._stems = {k: v.stems() for k, v in self.items.items()}
        self._heads = {k: v.heads() for k, v in self.items.items()}

    def get(self, ref_id: str):
        return self.items.get(ref_id)

    def candidates(self, text: str) -> list:
        """Строки, похожие на текст (общие основы слов): блюда раньше продуктов, самые похожие — первыми."""
        stems, words = _stems(text), _words(text)
        if not words:
            return []
        # Главное слово строки должно быть в тексте («варёная» само по себе не тянет всё варёное).
        scored = []
        for k, s in self._stems.items():
            if not any(_same_word(h, w) for h in self._heads[k] for w in words):
                continue
            item = self.items[k]
            by_name = any(_same_word(_norm(item.name.split()[0]), w) for w in words)   # совпало само название
            scored.append((by_name, len(stems & s), item))
        scored.sort(key=lambda t: (not t[0], -t[1], t[2].kind != "dish", t[2].id))
        return [item for _, _, item in scored[:MAX_CANDIDATES]]


def load_reference(folder: Path) -> Reference:
    products = load_products(folder / "products.csv")
    try:
        dishes, families, checks = load_dishes(folder / "dishes.csv", folder / "dishes_check.csv", products)
    except (OSError, KeyError, ValueError, ZeroDivisionError) as exc:
        if isinstance(exc, ReferenceError_):
            raise
        raise ReferenceError_(f"справочник блюд: {type(exc).__name__}") from None
    return Reference(products, dishes, compute_classes(products, dishes, families, checks))
