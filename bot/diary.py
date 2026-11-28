"""Дневник питания: записи о еде с историей версий.

Правило раздельных дневников: у КАЖДОЙ функции первый параметр — владелец
(user_id аккаунта), и КАЖДЫЙ запрос фильтрует по нему. Чужая запись для
функции не существует (NotFound), даже если известен её id.

Ничего не удаляется физически: исправление, удаление и восстановление
повышают версию записи и сохраняют снимок в entry_revisions. Любое изменение
помечает затронутые дни для пересборки архива.
"""
import json
import math
from dataclasses import asdict, dataclass
from typing import Iterable, Optional

from bot.db import Database, mark_dirty, now

MAX_ITEMS = 30


class NotFound(Exception):
    """Записи нет у этого владельца (или она в неподходящем состоянии)."""


class InvalidItem(ValueError):
    pass


def _number(value, name: str, lo: float, hi: float, optional: bool = False) -> Optional[float]:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise InvalidItem(f"{name}: ожидается число")
    if not lo <= value <= hi:
        raise InvalidItem(f"{name}: вне диапазона {lo}–{hi}")
    return float(value)


@dataclass(frozen=True)
class Item:
    name: str
    grams: Optional[float]
    grams_estimated: bool
    kcal: float
    protein_g: float
    fat_g: float
    carbs_g: float
    # Исходные данные расчёта (этап 3). Итоги и ДИ пересчитываются из них кодом (bot/nutrition.py).
    brand: Optional[str] = None
    mass_how: str = "stated"            # stated | estimated
    mass_basis: str = "as_eaten"        # raw | as_eaten
    cooking_method: str = "none"
    food_group: str = "other"
    per100: Optional[tuple] = None      # (kcal, protein, fat, carbs) на 100 г в состоянии nutrition_basis
    nutrition_basis: str = "as_eaten"
    nutrition_source: str = "category"  # label | web | memory | reference | category
    product_type: str = "other"
    cv_content: Optional[float] = None
    product_id: Optional[int] = None
    mass_cv: Optional[float] = None     # разброс массы (доля) — если масса измерена по фото
    mass_method: Optional[str] = None   # units | mound | vessel | guess
    mass_note: Optional[str] = None     # как измерена масса (строка для ответа)
    fat_id: Optional[str] = None        # скрытый жир, добавленный к продукту отдельной строкой (bot/fats.py)
    fat_count: Optional[float] = None   # ложек или порций жира, если они названы или видны
    unknowns: tuple = ()                # что существенно и не названо (id вопросов bot/questions.py)
    ref_id: Optional[str] = None        # строка общего справочника (bot/reference.py), если состав оттуда
    dish_class: Optional[str] = None    # класс блюда (разброс типичного состава — по нему)

    def __post_init__(self):
        if not isinstance(self.name, str) or not 1 <= len(self.name.strip()) <= 80:
            raise InvalidItem("название продукта: от 1 до 80 символов")
        object.__setattr__(self, "name", self.name.strip())
        if self.grams is not None and _number(self.grams, "граммы", 0, 5000) <= 0:
            raise InvalidItem("граммы: должны быть больше нуля")
        object.__setattr__(self, "grams", _number(self.grams, "граммы", 0, 5000, optional=True))
        object.__setattr__(self, "grams_estimated", bool(self.grams_estimated))
        object.__setattr__(self, "kcal", _number(self.kcal, "ккал", 0, 5000))
        for field in ("protein_g", "fat_g", "carbs_g"):
            object.__setattr__(self, field, _number(getattr(self, field), field, 0, 1000))
        if self.per100 is not None:
            if len(self.per100) != 4:
                raise InvalidItem("состав на 100 г: ожидаются 4 числа")
            object.__setattr__(self, "per100", tuple(
                _number(v, "состав на 100 г", 0, 1000 if i == 0 else 100) for i, v in enumerate(self.per100)))
        if self.cv_content is not None:
            object.__setattr__(self, "cv_content", _number(self.cv_content, "CV состава", 0, 1))
        if self.mass_cv is not None:
            object.__setattr__(self, "mass_cv", _number(self.mass_cv, "CV массы", 0, 1))
        if self.fat_id is not None and not (isinstance(self.fat_id, str) and 1 <= len(self.fat_id) <= 30):
            raise InvalidItem("fat_id: строка до 30 символов")
        if self.fat_count is not None:
            object.__setattr__(self, "fat_count", _number(self.fat_count, "количество жира", 0, 100))
        unknowns = tuple(self.unknowns or ())
        if len(unknowns) > 3 or not all(isinstance(u, str) and 1 <= len(u) <= 30 for u in unknowns):
            raise InvalidItem("unknowns: до 3 строк")
        object.__setattr__(self, "unknowns", unknowns)
        if self.mass_note is not None:
            object.__setattr__(self, "mass_note", str(self.mass_note)[:200])

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Totals:
    kcal: float = 0.0
    protein_g: float = 0.0
    fat_g: float = 0.0
    carbs_g: float = 0.0

    def __add__(self, other: "Totals") -> "Totals":
        return Totals(self.kcal + other.kcal, self.protein_g + other.protein_g,
                      self.fat_g + other.fat_g, self.carbs_g + other.carbs_g)

    @classmethod
    def of(cls, items: Iterable[Item]) -> "Totals":
        total = cls()
        for it in items:
            total = total + cls(it.kcal, it.protein_g, it.fat_g, it.carbs_g)
        return total


@dataclass(frozen=True)
class Entry:
    id: int
    owner_id: int
    incoming_id: Optional[int]
    local_date: str
    eaten_at: int
    status: str
    version: int
    note: Optional[str]
    items: tuple

    @property
    def totals(self) -> Totals:
        return Totals.of(self.items)


@dataclass(frozen=True)
class DayTotal:
    local_date: str
    totals: Totals
    entries: int


def _check_items(items) -> tuple:
    items = tuple(items)
    if not 1 <= len(items) <= MAX_ITEMS:
        raise InvalidItem(f"в записи должно быть от 1 до {MAX_ITEMS} продуктов")
    if not all(isinstance(it, Item) for it in items):
        raise InvalidItem("ожидаются объекты Item")
    return items


def _item_from_row(r) -> Item:
    per100 = None if r["per100_kcal"] is None else (
        r["per100_kcal"], r["per100_protein"], r["per100_fat"], r["per100_carbs"])
    return Item(r["name"], r["grams"], bool(r["grams_estimated"]), r["kcal"], r["protein_g"], r["fat_g"],
                r["carbs_g"], brand=r["brand"], mass_how=r["mass_how"] or "stated",
                mass_basis=r["mass_basis"] or "as_eaten", cooking_method=r["cooking_method"] or "none",
                food_group=r["food_group"] or "other", per100=per100,
                nutrition_basis=r["nutrition_basis"] or "as_eaten",
                nutrition_source=r["nutrition_source"] or "category", product_type=r["product_type"] or "other",
                cv_content=r["cv_content"], product_id=r["product_id"], mass_cv=r["mass_cv"],
                mass_method=r["mass_method"], mass_note=r["mass_note"], fat_id=r["fat_id"],
                fat_count=r["fat_count"], unknowns=tuple(json.loads(r["unknowns"])) if r["unknowns"] else (),
                ref_id=r["ref_id"], dish_class=r["dish_class"])


class Diary:
    def __init__(self, db: Database):
        self.db = db

    # --- изменения --------------------------------------------------------

    def create_entry(self, owner: int, local_date: str, eaten_at: int, items,
                     incoming_id: Optional[int] = None, note: Optional[str] = None,
                     cause_incoming_id: Optional[int] = None) -> int:
        """incoming_id — сообщение о еде, к которому привязана запись; cause_incoming_id — сообщение, из-за
        которого запись создана, если это не оно само (например, ответ на вопрос бота «260г»)."""
        items = _check_items(items)
        ts = now()
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO entries (owner_id, incoming_id, local_date, eaten_at, note, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)", (owner, incoming_id, local_date, eaten_at, note, ts, ts),
            )
            entry_id = cur.lastrowid
            self._write_items(c, entry_id, items)
            self._revision(c, entry_id, 1, "created", local_date, items, cause_incoming_id or incoming_id)
            mark_dirty(c, owner, local_date)
        return entry_id

    def correct_entry(self, owner: int, entry_id: int, items, cause_incoming_id: Optional[int] = None,
                      local_date: Optional[str] = None) -> int:
        """Заменяет продукты (и, если задан, день) записи. Возвращает новую версию."""
        items = _check_items(items)
        with self.db.tx() as c:
            row = self._row(c, owner, entry_id)
            if row["status"] != "active":
                raise NotFound("запись удалена")
            version = row["version"] + 1
            new_date = local_date or row["local_date"]
            c.execute("DELETE FROM entry_items WHERE entry_id = ?", (entry_id,))
            self._write_items(c, entry_id, items)
            c.execute("UPDATE entries SET version = ?, local_date = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                      (version, new_date, now(), entry_id, owner))
            self._revision(c, entry_id, version, "corrected", new_date, items, cause_incoming_id)
            mark_dirty(c, owner, row["local_date"])
            mark_dirty(c, owner, new_date)
        return version

    def delete_entry(self, owner: int, entry_id: int, cause_incoming_id: Optional[int] = None) -> bool:
        """True — удалена сейчас; False — уже была удалена."""
        return self._set_status(owner, entry_id, "deleted", cause_incoming_id)

    def restore_entry(self, owner: int, entry_id: int, cause_incoming_id: Optional[int] = None) -> bool:
        return self._set_status(owner, entry_id, "active", cause_incoming_id)

    def _set_status(self, owner: int, entry_id: int, status: str, cause: Optional[int]) -> bool:
        with self.db.tx() as c:
            row = self._row(c, owner, entry_id)
            if row["status"] == status:
                return False
            version = row["version"] + 1
            items = self._items(c, entry_id)
            c.execute("UPDATE entries SET status = ?, version = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                      (status, version, now(), entry_id, owner))
            action = "deleted" if status == "deleted" else "restored"
            self._revision(c, entry_id, version, action, row["local_date"], items, cause)
            mark_dirty(c, owner, row["local_date"])
        return True

    # --- чтение -----------------------------------------------------------

    def get_entry(self, owner: int, entry_id: int) -> Entry:
        return self._entry(self._row(self.db.conn, owner, entry_id))

    def last_active_entry(self, owner: int) -> Optional[Entry]:
        row = self.db.conn.execute(
            "SELECT * FROM entries WHERE owner_id = ? AND status = 'active'"
            " ORDER BY created_at DESC, id DESC LIMIT 1", (owner,),
        ).fetchone()
        return self._entry(row) if row else None

    def entry_by_incoming(self, owner: int, incoming_id: int) -> Optional[Entry]:
        row = self.db.conn.execute(
            "SELECT * FROM entries WHERE owner_id = ? AND incoming_id = ? ORDER BY id DESC LIMIT 1",
            (owner, incoming_id),
        ).fetchone()
        return self._entry(row) if row else None

    def entries_of_day(self, owner: int, local_date: str, include_deleted: bool = False) -> list:
        sql = "SELECT * FROM entries WHERE owner_id = ? AND local_date = ?"
        if not include_deleted:
            sql += " AND status = 'active'"
        rows = self.db.conn.execute(sql + " ORDER BY eaten_at, id", (owner, local_date)).fetchall()
        return [self._entry(r) for r in rows]

    def day_totals(self, owner: int, local_date: str) -> Totals:
        total = Totals()
        for entry in self.entries_of_day(owner, local_date):
            total = total + entry.totals
        return total

    def totals_by_day(self, owner: int) -> list:
        rows = self.db.conn.execute(
            "SELECT e.local_date, SUM(i.kcal), SUM(i.protein_g), SUM(i.fat_g), SUM(i.carbs_g),"
            "       COUNT(DISTINCT e.id)"
            " FROM entries e JOIN entry_items i ON i.entry_id = e.id"
            " WHERE e.owner_id = ? AND e.status = 'active'"
            " GROUP BY e.local_date ORDER BY e.local_date", (owner,),
        ).fetchall()
        return [DayTotal(r[0], Totals(r[1], r[2], r[3], r[4]), r[5]) for r in rows]

    def messages_of_day(self, owner: int, local_date: str) -> list:
        """Что человек писал за день (без команд), по времени отправки."""
        return self.db.conn.execute(
            "SELECT * FROM incoming WHERE user_id = ? AND local_date = ? AND kind IN ('text', 'photo')"
            " ORDER BY sent_at, edit_date, id", (owner, local_date),
        ).fetchall()

    def revisions(self, owner: int, entry_id: int) -> list:
        self._row(self.db.conn, owner, entry_id)  # проверка владельца
        return self.db.conn.execute(
            "SELECT version, action, local_date, items_json, cause_incoming_id, created_at"
            " FROM entry_revisions WHERE entry_id = ? ORDER BY version", (entry_id,),
        ).fetchall()

    # --- внутреннее ---------------------------------------------------------

    @staticmethod
    def _row(conn, owner: int, entry_id: int):
        row = conn.execute("SELECT * FROM entries WHERE id = ? AND owner_id = ?", (entry_id, owner)).fetchone()
        if row is None:
            raise NotFound("нет такой записи")
        return row

    @staticmethod
    def _items(conn, entry_id: int) -> tuple:
        rows = conn.execute(
            "SELECT * FROM entry_items WHERE entry_id = ? ORDER BY pos", (entry_id,),
        ).fetchall()
        return tuple(_item_from_row(r) for r in rows)

    def _entry(self, row) -> Entry:
        return Entry(row["id"], row["owner_id"], row["incoming_id"], row["local_date"], row["eaten_at"],
                     row["status"], row["version"], row["note"], self._items(self.db.conn, row["id"]))

    @staticmethod
    def _write_items(conn, entry_id: int, items: tuple) -> None:
        conn.executemany(
            "INSERT INTO entry_items (entry_id, pos, name, grams, grams_estimated, kcal, protein_g, fat_g, carbs_g,"
            " brand, mass_how, mass_basis, cooking_method, food_group, per100_kcal, per100_protein, per100_fat,"
            " per100_carbs, nutrition_basis, nutrition_source, product_type, cv_content, product_id, mass_cv, mass_method,"
            " mass_note, fat_id, fat_count, unknowns, ref_id, dish_class)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(entry_id, pos, it.name, it.grams, int(it.grams_estimated), it.kcal, it.protein_g, it.fat_g, it.carbs_g,
              it.brand, it.mass_how, it.mass_basis, it.cooking_method, it.food_group,
              *(it.per100 or (None, None, None, None)), it.nutrition_basis, it.nutrition_source, it.product_type,
              it.cv_content, it.product_id, it.mass_cv, it.mass_method, it.mass_note, it.fat_id, it.fat_count,
              json.dumps(list(it.unknowns)) if it.unknowns else None, it.ref_id,
              it.dish_class)
             for pos, it in enumerate(items)],
        )

    @staticmethod
    def _revision(conn, entry_id: int, version: int, action: str, local_date: str, items: tuple,
                  cause: Optional[int]) -> None:
        conn.execute(
            "INSERT INTO entry_revisions (entry_id, version, action, local_date, items_json, cause_incoming_id,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (entry_id, version, action, local_date,
             json.dumps([it.as_dict() for it in items], ensure_ascii=False), cause, now()),
        )
