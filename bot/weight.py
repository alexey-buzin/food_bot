"""Вес тела: «вес 82,4», «вешу 82.4 кг», «вчера вес 83», «вес 6 ноября 84.7», «06.11 вес 84,7» — без Claude
(бесплатно, работает и при паузе).

Распознавание строгое: в тексте есть слово «вес» / «вешу» / «взвесился», ровно одно число 30–300 и только
слова из короткого списка («утром», «кг», «вчера» …). Любое другое слово — это не вес, сообщение уходит
в обычный разбор еды. У каждого аккаунта свои записи (owner_id).

Вес дня — первое взвешивание за день (решение пользователя 2026-10-13). В ответе — разница записанного
веса со средним весом дня за 7 прошлых дней (сам день не считается).
"""
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from bot.db import Database, mark_dirty, now

MIN_KG, MAX_KG = 30.0, 300.0
AVERAGE_DAYS = 7
TYPO_KG = 3.0          # отличие от прошлого взвешивания (за неделю) больше этого — подсказка про опечатку

KEYWORDS = {"вес", "вешу", "взвесился", "взвесилась", "взвешивание", "весы"}
DAYS_BACK = {"сегодня": 0, "вчера": 1, "позавчера": 2}
FILLER = {"мой", "моя", "текущий", "сейчас", "утром", "утро", "утренний", "натощак", "вечером", "днём", "днем",
          "после", "сна", "тела", "был", "было", "кг", "kg", "кило", "килограмм", "килограмма", "килограммов",
          "примерно", "около", "на", "весах", "показали", "показывают", "и", "за", "го", "года", "г"}
MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6, "июля": 7, "августа": 8,
          "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
MAX_DAYS_BACK = 365    # вес задним числом — не раньше года назад (как у еды)
_MONTH_DATE = re.compile(r"(?<![\d.,])(\d{1,2})(?:-?го)?\s+(" + "|".join(MONTHS) + r")(?:\s+(\d{4}))?(?![\w])")
_NUM_DATE = re.compile(r"(?<![\d.,])(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?(?![\d,]|\.\d)")
_TOKEN = re.compile(r"\d+(?:[.,]\d+)?|[a-zа-я]+")
_ONLY = re.compile(r"[\w\s.,:;!()~≈-]*")


@dataclass(frozen=True)
class Parsed:
    kg: float
    days_back: int      # 0 — сегодня, 1 — вчера, 2 — позавчера
    on: Optional[tuple] = None   # явная дата (число, месяц, год или None) — тогда days_back не используется


def _dates(text: str) -> list:
    """Кандидаты явной даты: (число, месяц, год | None, текст без даты)."""
    out = []
    for m in _MONTH_DATE.finditer(text):
        out.append((int(m.group(1)), MONTHS[m.group(2)], int(m.group(3)) if m.group(3) else None,
                    text[:m.start()] + " " + text[m.end():]))
    for m in _NUM_DATE.finditer(text):
        year = m.group(3)
        if year is not None:
            year = int(year) + (2000 if len(year) == 2 else 0)
        out.append((int(m.group(1)), int(m.group(2)), year, text[:m.start()] + " " + text[m.end():]))
    return [c for c in out if 1 <= c[0] <= 31 and 1 <= c[1] <= 12]


def resolve_day(parsed: Parsed, message_day: str) -> Optional[str]:
    """День дневника для веса: явная дата (без года — ближайшая прошедшая) или «вчера»/«позавчера».
    None — дата невозможна, в будущем или старше года."""
    today = date.fromisoformat(message_day)
    if parsed.on is None:
        return (today - timedelta(days=parsed.days_back)).isoformat()
    d, m, y = parsed.on
    try:
        day = date(y or today.year, m, d)
        if y is None and day > today:
            day = date(today.year - 1, m, d)
    except ValueError:
        return None
    if day > today or (today - day).days > MAX_DAYS_BACK:
        return None
    return day.isoformat()


def parse(text: Optional[str]) -> Optional[Parsed]:
    """Сообщение о весе тела или None (тогда это обычное сообщение о еде)."""
    text = (text or "").casefold().replace("ё", "е").strip()
    if not text or len(text) > 80 or not _ONLY.fullmatch(text):
        return None
    plain = _parse_tokens(text)
    if plain is not None:
        return plain                     # «вес 30.5» — вес, а не дата 30 мая
    for d, m, y, rest in _dates(text):
        found = _parse_tokens(rest)
        if found is not None and found.days_back == 0 and not DAYS_BACK.keys() & set(_TOKEN.findall(rest)):
            return Parsed(found.kg, 0, (d, m, y))
    return None


def _parse_tokens(text: str) -> Optional[Parsed]:
    tokens = _TOKEN.findall(text)
    numbers = [t for t in tokens if t[0].isdigit()]
    words = [t for t in tokens if not t[0].isdigit()]
    if len(numbers) != 1 or not KEYWORDS & set(words):
        return None
    if any(w not in KEYWORDS and w not in FILLER and w not in DAYS_BACK for w in words):
        return None
    days = {DAYS_BACK[w] for w in words if w in DAYS_BACK}
    if len(days) > 1:
        return None
    kg = float(numbers[0].replace(",", "."))
    if not MIN_KG <= kg <= MAX_KG:
        return None
    return Parsed(round(kg, 2), days.pop() if days else 0)


def fmt(kg: float) -> str:
    return f"{kg:.1f}".replace(".", ",")


def fmt_diff(d: float) -> str:
    d = round(d, 1)
    return "0,0" if d == 0 else f"{'+' if d > 0 else '−'}{fmt(abs(d))}"


def confirm_text(op: dict, label: str, old_kg: Optional[float] = None) -> str:
    """Вопрос перед изменением веса не в сегодняшнем дне (правило: прошлые записи — только после «да»)."""
    if op["op"] == "delete":
        what = f"Удалить запись веса {fmt(old_kg)} кг?"
    elif op["op"] == "update":
        what = f"Исправить вес: {fmt(old_kg)} → {fmt(op['kg'])} кг?"
    else:
        what = f"Записать вес {fmt(op['kg'])} кг в этот день?"
    return f"{label}\n{what}\nПодтвердите кнопкой (или ответьте «да» / «нет»)."


class Weights:
    """Записи веса (таблица weights). Каждое изменение помечает день для пересборки архива."""

    def __init__(self, db: Database):
        self.db = db

    def add(self, owner: int, incoming_id: int, local_date: str, measured_at: int, kg: float,
            outbox_key: Optional[str] = None) -> int:
        ts = now()
        with self.db.tx() as c:
            wid = c.execute(
                "INSERT INTO weights (owner_id, incoming_id, local_date, measured_at, kg, status, outbox_key,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)",
                (owner, incoming_id, local_date, measured_at, kg, outbox_key, ts, ts)).lastrowid
            mark_dirty(c, owner, local_date)
        return wid

    def update(self, owner: int, weight_id: int, kg: float, outbox_key: Optional[str] = None) -> None:
        with self.db.tx() as c:
            row = self._get(c, owner, weight_id, active=True)
            c.execute("UPDATE weights SET kg = ?, outbox_key = COALESCE(?, outbox_key), updated_at = ?"
                      " WHERE id = ? AND owner_id = ?", (kg, outbox_key, now(), weight_id, owner))
            mark_dirty(c, owner, row["local_date"])

    def delete(self, owner: int, weight_id: int) -> None:
        with self.db.tx() as c:
            row = self._get(c, owner, weight_id)
            c.execute("UPDATE weights SET status = 'deleted', updated_at = ? WHERE id = ? AND owner_id = ?",
                      (now(), weight_id, owner))
            mark_dirty(c, owner, row["local_date"])

    @staticmethod
    def _get(c, owner: int, weight_id: int, active: bool = False):
        row = c.execute("SELECT * FROM weights WHERE id = ? AND owner_id = ?", (weight_id, owner)).fetchone()
        if row is None or (active and row["status"] != "active"):
            raise KeyError(weight_id)
        return row

    def apply(self, owner: int, op: dict, incoming_id: int, outbox_key: Optional[str] = None) -> Optional[int]:
        """Изменение из предложения (после «Да»): add | update | delete. id записи (None — удалена).
        KeyError — запись с тех пор изменилась или удалена."""
        if op["op"] == "delete":
            with self.db.tx() as c:
                self._get(c, owner, op["weight_id"], active=True)
            self.delete(owner, op["weight_id"])
            return None
        if op["op"] == "update":
            self.update(owner, op["weight_id"], op["kg"], outbox_key)
            return op["weight_id"]
        if op.get("replace_id"):
            self.delete(owner, op["replace_id"])
        return self.add(owner, incoming_id, op["day"], op["measured_at"], op["kg"], outbox_key)

    def get(self, owner: int, weight_id: int):
        return self.db.conn.execute("SELECT * FROM weights WHERE id = ? AND owner_id = ?",
                                    (weight_id, owner)).fetchone()

    def by_incoming(self, owner: int, incoming_id: Optional[int]):
        """Активная запись веса, привязанная к сообщению человека, или None."""
        if incoming_id is None:
            return None
        return self.db.conn.execute(
            "SELECT * FROM weights WHERE owner_id = ? AND incoming_id = ? AND status = 'active'"
            " ORDER BY id DESC LIMIT 1", (owner, incoming_id)).fetchone()

    def by_outbox_key(self, owner: int, key: Optional[str]):
        """Активная запись веса, о которой было это сообщение бота, или None."""
        if not key:
            return None
        return self.db.conn.execute(
            "SELECT * FROM weights WHERE owner_id = ? AND outbox_key = ? AND status = 'active'"
            " ORDER BY id DESC LIMIT 1", (owner, key)).fetchone()

    def last_active(self, owner: int):
        return self.db.conn.execute(
            "SELECT * FROM weights WHERE owner_id = ? AND status = 'active' ORDER BY created_at DESC, id DESC"
            " LIMIT 1", (owner,)).fetchone()

    def all(self, owner: int) -> list:
        return self.db.conn.execute(
            "SELECT * FROM weights WHERE owner_id = ? AND status = 'active' ORDER BY local_date, measured_at, id",
            (owner,)).fetchall()

    def day_weights(self, owner: int) -> dict:
        """Дата → вес дня (первое взвешивание за день)."""
        out = {}
        for r in self.all(owner):
            out.setdefault(r["local_date"], r["kg"])
        return out

    def average_before(self, owner: int, day: str) -> "tuple[Optional[float], int]":
        """Средний вес дня за AVERAGE_DAYS дней до day (сам day не считается) и число таких дней."""
        d = date.fromisoformat(day)
        window = {(d - timedelta(days=n)).isoformat() for n in range(1, AVERAGE_DAYS + 1)}
        values = [kg for day_, kg in self.day_weights(owner).items() if day_ in window]
        return (sum(values) / len(values), len(values)) if values else (None, 0)

    def previous(self, owner: int, weight_id: int, day: str):
        """Прошлое взвешивание (до этой записи, не раньше чем за неделю до её дня) — для подсказки об опечатке."""
        since = (date.fromisoformat(day) - timedelta(days=AVERAGE_DAYS)).isoformat()
        rows = [r for r in self.all(owner) if r["id"] != weight_id and since <= r["local_date"] <= day]
        mine = self.get(owner, weight_id)
        rows = [r for r in rows if (r["local_date"], r["measured_at"], r["id"])
                < (mine["local_date"], mine["measured_at"], mine["id"])]
        return rows[-1] if rows else None

    def result_text(self, owner: int, weight_id: int, day_label: Optional[str] = None, corrected: bool = False) -> str:
        """Ответ: «записан» и разница со средним за 7 прошлых дней; при большом скачке — про опечатку."""
        row = self.get(owner, weight_id)
        kg, day = row["kg"], row["local_date"]
        where = f" — {day_label}" if day_label else ""
        lines = [f"Вес {fmt(kg)} кг {'исправлен' if corrected else 'записан'}{where}."]
        avg, n = self.average_before(owner, day)
        if avg is None:
            lines.append(f"За {AVERAGE_DAYS} дней до этого записей веса нет — сравнить не с чем.")
        else:
            lines.append(f"Среднее за {AVERAGE_DAYS} дней до этого: {fmt(avg)} кг (дней с весом: {n}). "
                         f"Разница: {fmt_diff(kg - avg)} кг.")
        prev = self.previous(owner, weight_id, day)
        if prev is not None and abs(kg - prev["kg"]) > TYPO_KG:
            lines.append(f"Сильно отличается от прошлого взвешивания ({fmt(prev['kg'])} кг, "
                         f"{date.fromisoformat(prev['local_date']).strftime('%d.%m')}). Если это опечатка — "
                         f"отредактируйте сообщение или ответьте на него /undo.")
        return "\n".join(lines)
