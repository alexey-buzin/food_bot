"""Личный слой: умолчания из ваших ответов и ваша посуда. Своё у каждого аккаунта.

Умолчание — ответ на полезный вопрос (bot/questions.py), который вы дали несколько раз одинаково
(«гречка — вес готовый»). Бот предлагает его запомнить; после «Да» этот вопрос про этот продукт больше
не задаётся, а Claude получает умолчание как сказанное вами. После «Нет» — больше не предлагает.
Посуда — размеры ваших тарелок и кружек вместо стандартных из reference_mass.ini (масса по фото).
Все изменения — только после «Да» и откатываются /undo (memory_changes, как изменения продуктов).
"""
import re
from dataclasses import replace
from typing import Optional

from bot.db import Database, now
from bot.memory import DEFAULT_COLUMNS, TABLEWARE_COLUMNS, Memory, _stems

MAX_ANSWER_CHARS = 40


def normalize_answer(text: str) -> Optional[str]:
    """Короткий ответ для сравнения: без регистра, пунктуации и лишних пробелов; длинный — не ответ."""
    words = re.findall(r"[a-zа-яё0-9.,]+", (text or "").casefold().replace("ё", "е"))
    answer = " ".join(w.strip(".,") for w in words).strip()
    return answer if answer and len(answer) <= MAX_ANSWER_CHARS else None


class Personal:
    def __init__(self, db: Database):
        self.db = db
        self.memory = Memory(db)

    # --- ответы и умолчания -------------------------------------------------

    def log_answer(self, owner: int, question_kind: str, subject: str, text: str) -> Optional[str]:
        answer = normalize_answer(text)
        if answer is None:
            return None
        self.db.conn.execute("INSERT INTO answer_log (owner_id, question_kind, subject, answer, created_at)"
                             " VALUES (?, ?, ?, ?, ?)", (owner, question_kind, subject, answer, now()))
        return answer

    def same_answers(self, owner: int, question_kind: str, subject: str, answer: str) -> int:
        return self.db.conn.execute(
            "SELECT COUNT(*) FROM answer_log WHERE owner_id = ? AND question_kind = ? AND subject = ? AND answer = ?",
            (owner, question_kind, subject, answer)).fetchone()[0]

    def default_row(self, owner: int, question_kind: str, subject: str):
        return self.db.conn.execute("SELECT * FROM defaults WHERE owner_id = ? AND question_kind = ? AND subject = ?",
                                    (owner, question_kind, subject)).fetchone()

    def active_defaults(self, owner: int) -> list:
        return self.db.conn.execute("SELECT * FROM defaults WHERE owner_id = ? AND status = 'active'"
                                    " ORDER BY subject_name COLLATE NOCASE, id", (owner,)).fetchall()

    def matching_defaults(self, owner: int, text: str) -> list:
        """Умолчания для продуктов, упомянутых в тексте (по общим основам слов) — обычно пусто."""
        stems = _stems(text)
        return [r for r in self.active_defaults(owner) if stems & _stems(r["subject_name"])] if stems else []

    def asked_or_known(self, owner: int) -> set:
        """{(id вопроса, продукт)} с умолчанием — такие вопросы не задаются."""
        return {(r["question_kind"], r["subject"]) for r in self.active_defaults(owner)}

    def decline(self, owner: int, change: dict) -> None:
        """«Нет» на предложение запомнить: больше не предлагать."""
        self.db.conn.execute(
            "INSERT INTO defaults (owner_id, question_kind, subject, subject_name, question, answer, status,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, 'declined', ?) ON CONFLICT (owner_id, question_kind, subject)"
            " DO NOTHING", (owner, change["question_kind"], change["subject"], change["subject_name"],
                            change["question"], change["answer"], now()))

    # --- посуда -------------------------------------------------------------

    def tableware(self, owner: int) -> dict:
        return {r["ref_id"]: r["value"] for r in self.db.conn.execute(
            "SELECT ref_id, value FROM tableware WHERE owner_id = ?", (owner,))}

    def tableware_rows(self, owner: int) -> list:
        return self.db.conn.execute("SELECT * FROM tableware WHERE owner_id = ? ORDER BY ref_id", (owner,)).fetchall()

    # --- применение подтверждённого -----------------------------------------

    def apply(self, owner: int, change: dict, outbox_key: Optional[str] = None,
              question_id: Optional[int] = None) -> None:
        """op: default (запомнить), forget_default (забыть), tableware (посуда: [{ref_id, value|None}])."""
        op, ts = change["op"], now()
        with self.db.tx() as c:
            if op == "default":
                old = self.default_row(owner, change["question_kind"], change["subject"])
                before = [dict(old)] if old is not None else []
                c.execute(
                    "INSERT INTO defaults (owner_id, question_kind, subject, subject_name, question, answer, status,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?) ON CONFLICT (owner_id, question_kind, subject)"
                    " DO UPDATE SET answer = excluded.answer, question = excluded.question, status = 'active',"
                    " subject_name = excluded.subject_name, created_at = excluded.created_at",
                    (owner, change["question_kind"], change["subject"], change["subject_name"], change["question"],
                     change["answer"], ts))
                row = self.default_row(owner, change["question_kind"], change["subject"])
                after = [{k: row[k] for k in DEFAULT_COLUMNS}]
            elif op == "forget_default":
                row = self.db.conn.execute("SELECT * FROM defaults WHERE id = ? AND owner_id = ? AND status = 'active'",
                                           (change["default_id"], owner)).fetchone()
                if row is None:
                    raise KeyError("умолчание не найдено")
                before, after = [{k: row[k] for k in DEFAULT_COLUMNS}], []
                c.execute("DELETE FROM defaults WHERE id = ? AND owner_id = ?", (row["id"], owner))
            elif op == "tableware":
                before, after = [], []
                for entry in change["tableware"]:
                    old = c.execute("SELECT * FROM tableware WHERE owner_id = ? AND ref_id = ?",
                                    (owner, entry["ref_id"])).fetchone()
                    if old is not None:
                        before.append({k: old[k] for k in TABLEWARE_COLUMNS})
                    if entry["value"] is None:
                        c.execute("DELETE FROM tableware WHERE owner_id = ? AND ref_id = ?", (owner, entry["ref_id"]))
                        continue
                    c.execute("INSERT INTO tableware (owner_id, ref_id, value, created_at) VALUES (?, ?, ?, ?)"
                              " ON CONFLICT (owner_id, ref_id) DO UPDATE SET value = excluded.value,"
                              " created_at = excluded.created_at", (owner, entry["ref_id"], entry["value"], ts))
                    new = c.execute("SELECT * FROM tableware WHERE owner_id = ? AND ref_id = ?",
                                    (owner, entry["ref_id"])).fetchone()
                    after.append({k: new[k] for k in TABLEWARE_COLUMNS})
            else:
                raise KeyError(op)
            self.memory.record_change(c, owner, op, before, after, outbox_key, question_id)


def tableware_id(kind: str, ref: str) -> str:
    """Ключ посуды: support:<id> — предмет для масштаба (см), vessel:<id> — посуда (мл). У них бывают одинаковые id."""
    return f"{kind}:{ref}"


def personalize(tables, overrides: dict):
    """Таблицы массы с вашей посудой вместо стандартной (в названии — «(ваш размер)»)."""
    if not overrides:
        return tables

    def merged(table: dict, kind: str) -> dict:
        out = {}
        for k, (v, n) in table.items():
            value = overrides.get(tableware_id(kind, k))
            out[k] = (value, f"{n} (ваш размер)") if value is not None else (v, n)
        return out
    return replace(tables, supports=merged(tables.supports, "support"), vessels=merged(tables.vessels, "vessel"))
