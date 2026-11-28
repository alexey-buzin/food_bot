"""Память о продуктах (личный справочник) — своя у каждого аккаунта.

Попадает сюда автоматически только надёжное: данные с этикетки (текстом или с
фото) и найденное в интернете (после проверок кодом). Когда продукт снова
упоминается, Claude получает его как кандидата, а числа берутся ИЗ БАЗЫ.
Как и дневник: первый параметр каждой функции — владелец.

Правило пользователя: существующий продукт меняется только после явного подтверждения.
Без вопроса — только добавление нового и данные из интернета поверх прежних из интернета.
Подтверждённые изменения (apply) пишутся в memory_changes — их можно откатить (/undo, 7 дней).
"""
import json
import re
from typing import Optional

from bot.db import Database, now

LOOKUP_NEGATIVE_TTL = 30 * 86400  # неудачный поиск не повторяется 30 дней
_WORD_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)


def _words(text: str) -> list:
    return [w.casefold() for w in _WORD_RE.findall(text or "")]


def norm_key(name: str, brand: Optional[str], full_name: Optional[str] = None) -> str:
    key = " ".join(_words(name)) + "|" + " ".join(_words(brand or ""))
    return key + "|" + " ".join(_words(full_name)) if full_name else key


def same_numbers(a: tuple, b: tuple) -> bool:
    """Совпадают ли составы (с точностью округления на этикетке)."""
    return all(abs(float(x) - float(y)) <= max(0.05, 0.01 * abs(float(y))) for x, y in zip(a, b))


def per100_of(row) -> tuple:
    return (row["per100_kcal"], row["per100_protein"], row["per100_fat"], row["per100_carbs"])


NUTRIENTS = ("kcal", "protein", "fat", "carbs")


def given_of(row) -> frozenset:
    """Какие числа продукта назвал сам человек. Данные из интернета — ни одного;
    старые записи с этикетки без отметки — все (осторожно: без тихих замен)."""
    if row["source"] == "web" and not row["given"]:
        return frozenset()
    if row["given"] is None:
        return frozenset(NUTRIENTS)
    return frozenset(json.loads(row["given"])) & frozenset(NUTRIENTS)


def _recipe_json(change: dict) -> Optional[str]:
    return json.dumps(change["recipe"], ensure_ascii=False) if change.get("recipe") else None


def given_json(given) -> str:
    return json.dumps([n for n in NUTRIENTS if n in given])


UNDO_WINDOW = 7 * 86400
PRODUCT_COLUMNS = ("id", "owner_id", "norm_key", "name", "brand", "full_name", "per100_kcal", "per100_protein",
                   "per100_fat", "per100_carbs", "basis", "source", "product_type", "source_domain", "uses",
                   "is_default", "given", "recipe", "created_at", "updated_at")


DEFAULT_COLUMNS = ("id", "owner_id", "question_kind", "subject", "subject_name", "question", "answer", "status",
                   "created_at")
TABLEWARE_COLUMNS = ("id", "owner_id", "ref_id", "value", "created_at")
# Какая таблица затронута изменением памяти (для отката): продукты, умолчания, посуда.
CHANGE_TABLES = {"default": ("defaults", DEFAULT_COLUMNS), "forget_default": ("defaults", DEFAULT_COLUMNS),
                 "tableware": ("tableware", TABLEWARE_COLUMNS)}


def change_table(kind: str) -> "tuple[str, tuple]":
    return CHANGE_TABLES.get(kind, ("products", PRODUCT_COLUMNS))


def _stems(text: str) -> set:
    """Грубые основы слов: первые 5 букв слов длиной от 3 (творог/творога/творожный)."""
    return {w[:5] for w in _words(text) if len(w) >= 3}


class Memory:
    def __init__(self, db: Database):
        self.db = db

    def _changed(self, owner: int) -> None:
        self.db.set_state(f"memory_dirty:{owner}", "1")  # архив пересоберёт файл памяти

    def candidates(self, owner: int, text: str, limit: int = 30) -> list:
        """Продукты, похожие на текст сообщения (по общим основам слов)."""
        stems = _stems(text)
        if not stems:
            return []
        scored = []
        for row in self.db.conn.execute("SELECT * FROM products WHERE owner_id = ?", (owner,)):
            score = len(stems & _stems(f"{row['name']} {row['brand'] or ''} {row['full_name'] or ''}"))
            if score:
                scored.append((score, row["uses"], row))
        scored.sort(key=lambda t: (-t[0], -t[1], t[2]["id"]))
        return [row for _, _, row in scored[:limit]]

    def get(self, owner: int, product_id: int):
        return self.db.conn.execute("SELECT * FROM products WHERE id = ? AND owner_id = ?",
                                    (product_id, owner)).fetchone()

    def all(self, owner: int) -> list:
        return self.db.conn.execute(
            # Сначала продукты, потом ваши рецепты — два раздела /memory со сквозной нумерацией.
            "SELECT * FROM products WHERE owner_id = ? ORDER BY recipe IS NOT NULL, name COLLATE NOCASE,"
            " is_default DESC, id",
            (owner,)).fetchall()

    def search(self, owner: int, query: str) -> list:
        """(номер в /memory, строка) для продуктов, где есть все слова запроса (по основам)."""
        stems = _stems(query)
        return [(i, r) for i, r in enumerate(self.all(owner), 1)
                if stems <= _stems(f"{r['name']} {r['brand'] or ''} {r['full_name'] or ''}")]

    def variants(self, owner: int, name: str) -> list:
        """Все варианты продукта с таким названием (без учёта бренда и полного названия), самые частые — первыми."""
        words = _words(name)
        rows = [r for r in self.db.conn.execute("SELECT * FROM products WHERE owner_id = ?", (owner,))
                if _words(r["name"]) == words]
        return sorted(rows, key=lambda r: (-r["is_default"], -r["uses"], r["id"]))

    def find(self, owner: int, name: str, brand: Optional[str], full_name: Optional[str] = None):
        return self.db.conn.execute("SELECT * FROM products WHERE owner_id = ? AND norm_key = ?",
                                    (owner, norm_key(name, brand, full_name))).fetchone()

    def upsert(self, owner: int, name: str, brand: Optional[str], per100: tuple, basis: str, source: str,
               product_type: str, source_domain: Optional[str] = None, given=None) -> int:
        """Сохраняет продукт автоматически. Существующий перезаписывается только данными из интернета
        поверх прежних из интернета; иначе он не меняется (изменение — через подтверждение, см. apply)."""
        key = norm_key(name, brand)
        ts = now()
        existing = self.db.conn.execute("SELECT * FROM products WHERE owner_id = ? AND norm_key = ?",
                                        (owner, key)).fetchone()
        if existing:
            if not (source == "web" and existing["source"] == "web"):
                return existing["id"]
            self.db.conn.execute(
                "UPDATE products SET name = ?, brand = ?, per100_kcal = ?, per100_protein = ?, per100_fat = ?,"
                " per100_carbs = ?, basis = ?, source = ?, product_type = ?, source_domain = ?, updated_at = ?"
                " WHERE id = ? AND owner_id = ?",
                (name, brand, *per100, basis, source, product_type, source_domain, ts, existing["id"], owner))
            self._changed(owner)
            return existing["id"]
        cur = self.db.conn.execute(
            "INSERT INTO products (owner_id, norm_key, name, brand, per100_kcal, per100_protein, per100_fat,"
            " per100_carbs, basis, source, product_type, source_domain, given, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (owner, key, name, brand, *per100, basis, source, product_type, source_domain,
             given_json(given if given is not None else (NUTRIENTS if source == "label" else ())), ts, ts))
        self._changed(owner)
        return cur.lastrowid

    def touch(self, owner: int, product_id: int) -> None:
        self.db.conn.execute("UPDATE products SET uses = uses + 1 WHERE id = ? AND owner_id = ?",
                             (product_id, owner))
        self._changed(owner)

    def fill_given(self, owner: int, product_id: int, values: dict) -> None:
        """Числа, которые назвал человек, вместо оценок/найденного (без вопроса — решение пользователя:
        его данные важнее автоматических). values — {питательное вещество: значение} только для
        значений, которые в памяти НЕ названы человеком."""
        row = self.get(owner, product_id)
        given = given_of(row) | set(values)
        cols = {f"per100_{k}": float(v) for k, v in values.items()}
        sets = ", ".join(f"{k} = ?" for k in cols)
        self.db.conn.execute(
            f"UPDATE products SET {sets}, given = ?, source = 'label', source_domain = NULL, updated_at = ?"
            f" WHERE id = ? AND owner_id = ?", (*cols.values(), given_json(given), now(), product_id, owner))
        self._changed(owner)

    # --- изменения по просьбе человека (после подтверждения) и их откат ------------

    def _snapshot(self, product_ids, table: str = "products", columns: tuple = PRODUCT_COLUMNS) -> list:
        rows = []
        for pid in product_ids:
            row = self.db.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (pid,)).fetchone()
            if row is not None:
                rows.append({k: row[k] for k in columns})
        return rows

    def record_change(self, c, owner: int, kind: str, before: list, after: list, outbox_key: Optional[str],
                      question_id: Optional[int], product_id: Optional[int] = None) -> None:
        c.execute("INSERT INTO memory_changes (owner_id, product_id, kind, before, after, created_at, outbox_key,"
                  " question_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (owner, product_id, kind, json.dumps(before, ensure_ascii=False),
                   json.dumps(after, ensure_ascii=False), now(), outbox_key, question_id))

    def preview_undo(self, owner: int, change) -> "tuple[list, list]":
        """(строки сейчас, строки после отката) для вопроса-подтверждения."""
        table, columns = change_table(change["kind"])
        before = json.loads(change["before"])
        ids = list(dict.fromkeys([r["id"] for r in json.loads(change["after"])] + [r["id"] for r in before]))
        current = [r for r in self._snapshot(ids, table, columns) if r["owner_id"] == owner]
        return current, before

    def _default_siblings(self, owner: int, name: str) -> list:
        """Другие варианты того же названия, отмеченные основными."""
        return [r["id"] for r in self.db.conn.execute(
            "SELECT id, name FROM products WHERE owner_id = ? AND is_default = 1", (owner,))
            if _words(r["name"]) == _words(name)]

    def apply(self, owner: int, change: dict, outbox_key: Optional[str] = None,
              question_id: Optional[int] = None) -> int:
        """Подтверждённое изменение: {op: add | update | delete, product_id, name, brand, full_name,
        per100, basis, product_type, set_default}. Возвращает id продукта. Всё — в одной транзакции."""
        op, ts = change["op"], now()
        with self.db.tx() as c:
            pid = change.get("product_id")
            if op == "add":
                cur = c.execute(
                    "INSERT INTO products (owner_id, norm_key, name, brand, full_name, per100_kcal, per100_protein,"
                    " per100_fat, per100_carbs, basis, source, product_type, given, recipe, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'label', ?, ?, ?, ?, ?)",
                    (owner, norm_key(change["name"], change["brand"], change["full_name"]), change["name"],
                     change["brand"], change["full_name"], *change["per100"], change.get("basis") or "as_eaten",
                     change.get("product_type") or "other", given_json(change.get("given", NUTRIENTS)),
                     _recipe_json(change), ts, ts))
                pid = cur.lastrowid
            if self.get(owner, pid) is None:
                raise KeyError("продукт не найден")
            siblings = self._default_siblings(owner, change.get("name") or self.get(owner, pid)["name"]) \
                if change.get("set_default") else []
            touched = [pid] + [s for s in siblings if s != pid]
            before = [] if op == "add" else self._snapshot(touched)
            if op == "add":
                before = self._snapshot([s for s in siblings if s != pid])
            if op == "delete":
                c.execute("DELETE FROM lookups WHERE owner_id = ? AND product_id = ?", (owner, pid))
                c.execute("DELETE FROM products WHERE id = ? AND owner_id = ?", (pid, owner))
            else:
                if op == "update":
                    # Данные, исправленные человеком, считаются как с этикетки.
                    old_given = given_of(self.get(owner, pid))
                    c.execute(
                        "UPDATE products SET norm_key = ?, name = ?, brand = ?, full_name = ?, per100_kcal = ?,"
                        " per100_protein = ?, per100_fat = ?, per100_carbs = ?, source = 'label',"
                        " source_domain = NULL, given = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                        (norm_key(change["name"], change["brand"], change["full_name"]), change["name"],
                         change["brand"], change["full_name"], *change["per100"],
                         given_json(old_given | set(change.get("given", ()))), ts, pid, owner))
                    if "recipe" in change:     # рецепт: новые цифры по новой порции (или больше не рецепт)
                        c.execute("UPDATE products SET recipe = ? WHERE id = ?", (_recipe_json(change), pid))
                if change.get("set_default"):
                    for s in siblings:
                        c.execute("UPDATE products SET is_default = 0, updated_at = ? WHERE id = ?", (ts, s))
                    c.execute("UPDATE products SET is_default = 1, updated_at = ? WHERE id = ?", (ts, pid))
            after = self._snapshot(touched)
            c.execute("INSERT INTO memory_changes (owner_id, product_id, kind, before, after, created_at, outbox_key,"
                      " question_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (owner, pid, op, json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                       ts, outbox_key, question_id))
        self._changed(owner)
        return pid

    def change(self, owner: int, change_id: int):
        return self.db.conn.execute("SELECT * FROM memory_changes WHERE id = ? AND owner_id = ?",
                                    (change_id, owner)).fetchone()

    def change_by_outbox_key(self, owner: int, key: str):
        """Изменение, о котором сообщение с этим ключом: ответ «Память обновлена» или вопрос-предложение."""
        return self.db.conn.execute(
            "SELECT m.* FROM memory_changes m LEFT JOIN questions q ON q.id = m.question_id"
            " WHERE m.owner_id = ? AND m.kind != 'undo' AND (m.outbox_key = ? OR q.outbox_key = ?)"
            " ORDER BY m.id DESC LIMIT 1", (owner, key, key)).fetchone()

    def last_change(self, owner: int):
        return self.db.conn.execute(
            "SELECT * FROM memory_changes WHERE owner_id = ? AND kind != 'undo' AND undone_at IS NULL"
            " ORDER BY id DESC LIMIT 1", (owner,)).fetchone()

    def undoable(self, change) -> str:
        """'' — можно откатить, иначе причина."""
        if change["undone_at"] is not None:
            return "Это изменение памяти уже откачено."
        if now() - change["created_at"] > UNDO_WINDOW:
            return "Изменения памяти откатываются только за последние 7 дней."
        return ""

    def undo(self, owner: int, change_id: int, outbox_key: Optional[str] = None) -> None:
        """Возвращает затронутые продукты к состоянию до изменения (добавленный — удаляется)."""
        ch = self.change(owner, change_id)
        table, columns = change_table(ch["kind"])
        before = {r["id"]: r for r in json.loads(ch["before"])}
        after_ids = [r["id"] for r in json.loads(ch["after"])]
        ids = list(dict.fromkeys(after_ids + list(before)))
        ts = now()
        with self.db.tx() as c:
            current = self._snapshot(ids, table, columns)
            for pid in ids:
                if pid not in before:
                    if table == "products":
                        c.execute("DELETE FROM lookups WHERE owner_id = ? AND product_id = ?", (owner, pid))
                    c.execute(f"DELETE FROM {table} WHERE id = ? AND owner_id = ?", (pid, owner))
                    continue
                row = dict(before[pid])
                if row["owner_id"] != owner:
                    raise KeyError("чужая строка")
                cols = [k for k in columns if k != "id"]
                c.execute(f"INSERT INTO {table} (id, {', '.join(cols)}) VALUES (?, {', '.join('?' for _ in cols)})"
                          f" ON CONFLICT (id) DO UPDATE SET {', '.join(f'{k} = excluded.{k}' for k in cols)}",
                          (pid, *[row.get(k) for k in cols]))
            c.execute("UPDATE memory_changes SET undone_at = ? WHERE id = ?", (ts, change_id))
            c.execute("INSERT INTO memory_changes (owner_id, product_id, kind, before, after, created_at, outbox_key)"
                      " VALUES (?, ?, 'undo', ?, ?, ?, ?)",
                      (owner, ch["product_id"], json.dumps(current, ensure_ascii=False),
                       json.dumps(self._snapshot(ids, table, columns), ensure_ascii=False), ts, outbox_key))
        self._changed(owner)

    # --- кэш поиска -----------------------------------------------------------

    def cached_lookup(self, owner: int, query: str):
        """None — не искали (или давно); иначе строка lookups."""
        row = self.db.conn.execute("SELECT * FROM lookups WHERE owner_id = ? AND query_key = ?",
                                   (owner, norm_key(query, None))).fetchone()
        if row is None:
            return None
        if row["found"] and self.get(owner, row["product_id"]) is None:
            return None  # продукт из памяти удалили — можно искать заново
        if not row["found"] and now() - row["created_at"] > LOOKUP_NEGATIVE_TTL:
            return None
        return row

    def record_lookup(self, owner: int, query: str, product_id: Optional[int]) -> None:
        self.db.conn.execute(
            "INSERT INTO lookups (owner_id, query_key, found, product_id, created_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (owner_id, query_key) DO UPDATE SET found = excluded.found,"
            " product_id = excluded.product_id, created_at = excluded.created_at",
            (owner, norm_key(query, None), int(product_id is not None), product_id, now()))
