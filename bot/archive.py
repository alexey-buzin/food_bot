"""Человекочитаемый архив — производная от базы (база — единственный источник правды).

Структура папки аккаунта (рядом с «реализация»):
    <Имя Фамилия>/
        по дням/<ГГГГ-ММ-ДД>/
            <ГГГГ-ММ-ДД> сообщения.md   — что человек писал: время, текст, фото
            <ГГГГ-ММ-ДД> итог.md        — продукты, граммы, ккал, Б/Ж/У, итог дня
            фото/                        — фото этого дня (кладёт bot/photos.py)
        итоги по дням.csv                — для pandas: pd.read_csv(путь) без параметров
        итоги по дням.md                 — та же таблица для чтения
        вес.csv, вес.md                  — все взвешивания (вес дня — первое за день)

Любое изменение помечает день в archive_dirty; цикл здесь пересобирает файлы
этих дней и таблицы итогов владельца. Запись атомарная (временный файл → rename):
наполовину записанный файл не виден никогда.
"""
import asyncio
import csv
import io
import logging
import os
import re
from pathlib import Path

from bot import paths
from bot.config import Config
from bot.days import diary_time, local_time
from bot.db import Database
from bot.diary import Diary, Totals
from bot.weight import Weights

log = logging.getLogger("archive")

DAYS_DIR = "по дням"
PHOTOS_DIR = "фото"
TOTALS_CSV = "итоги по дням.csv"
TOTALS_MD = "итоги по дням.md"
MEMORY_CSV = "память о продуктах.csv"
MEMORY_MD = "память о продуктах.md"
RECIPES_CSV = "память о рецептах.csv"
RECIPES_MD = "память о рецептах.md"
RECIPES_HEADER = ["name", "full_name", "kcal_100g", "protein_100g", "fat_100g", "carbs_100g", "cooked_grams",
                  "ingredients", "uses", "updated"]
MEMORY_HEADER = ["name", "brand", "full_name", "is_default", "kcal_100g", "protein_100g", "fat_100g", "carbs_100g", "basis", "source",
                 "source_domain", "product_type", "cv_pct", "uses", "updated"]
CSV_HEADER = ["date", "kcal", "protein_g", "fat_g", "carbs_g", "entries", "weight_kg"]
WEIGHT_CSV = "вес.csv"
WEIGHT_MD = "вес.md"
WEIGHT_HEADER = ["date", "time", "weight_kg", "day_weight"]


def photo_rel_path(local_date: str, sent_time: str, message_id: int) -> str:
    """Путь фото внутри папки архива аккаунта (хранится в incoming.photo_path)."""
    return f"{DAYS_DIR}/{local_date}/{PHOTOS_DIR}/{sent_time}_{message_id}.jpg"


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>|])")


def md_text(text: str) -> str:
    """Текст пользователя в Markdown: экранирование разметки, строки сохраняются."""
    lines = []
    for line in (text or "").splitlines():
        line = _MD_SPECIAL.sub(r"\\\1", line)
        if re.match(r"\s*(#|>|-|\+|\d+\.)", line):
            line = "\\" + line.lstrip()
        lines.append(line)
    return "  \n".join(lines)  # два пробела — перенос строки в Markdown


def fmt_kcal(x: float) -> str:
    return str(round(x))


def fmt_g(x: float) -> str:
    return f"{x:.1f}"


def fmt_weight(kg: float) -> str:
    return f"{kg:.1f}"


def fmt_grams(grams, estimated: bool) -> str:
    if grams is None:
        return "—"
    return f"~{round(grams)}" if estimated else str(round(grams))


class ArchiveWriter:
    def __init__(self, db: Database, diary: Diary, config: Config, base: "Path | None" = None):
        self.db = db
        self.diary = diary
        self.config = config
        self.base = base  # None — папка проекта; другое — только для тестов

    def _path(self, folder: str, *parts) -> Path:
        return paths.archive_path(folder, *parts, base=self.base)

    async def run(self) -> None:
        while True:
            self.flush()
            await asyncio.sleep(2)

    def flush(self) -> int:
        """Пересобирает все помеченные дни. Возвращает число обработанных дней."""
        rows = self.db.conn.execute(
            "SELECT owner_id, local_date FROM archive_dirty ORDER BY owner_id, local_date"
        ).fetchall()
        owners = set()
        for owner, local_date in rows:
            folder = self.config.accounts.get(owner)
            if folder:
                self.write_day(owner, folder, local_date)
                owners.add(owner)
            else:
                log.warning("день %s: у аккаунта нет папки архива в config.ini — пропущен", local_date)
            self.db.conn.execute("DELETE FROM archive_dirty WHERE owner_id = ? AND local_date = ?",
                                 (owner, local_date))
        for owner in owners:
            self.write_totals(owner, self.config.accounts[owner])
        for owner, folder in self.config.accounts.items():
            if self.db.get_state(f"memory_dirty:{owner}") == "1":
                self.write_memory(owner, folder)
                self.db.set_state(f"memory_dirty:{owner}", "0")
        return len(rows)

    # --- память о продуктах ---------------------------------------------------

    def write_memory(self, owner: int, folder: str) -> None:
        from bot.memory import Memory  # здесь, чтобы не создавать цикл импортов
        everything = Memory(self.db).all(owner)
        rows = [r for r in everything if not r["recipe"]]            # ваши рецепты — отдельными файлами
        self.write_recipes(owner, folder, [r for r in everything if r["recipe"]])
        prm = self.config.algorithm
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(MEMORY_HEADER)
        md = ["# Память о продуктах", "",
              "Пополняется автоматически: данные с этикеток и найденные в интернете. "
              "Посмотреть — /memory; изменить или удалить — написать боту словами (с подтверждением).", "",
              "| Продукт | Полное название | Бренд | Основной | Ккал | Белки | Жиры | Углеводы | Состояние | Источник "
              "| CV | Использований |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in rows:
            cv = prm.memory_cv(r) * 100
            updated = local_time(r["updated_at"], self.config.timezone, "%Y-%m-%d")
            writer.writerow([r["name"], r["brand"] or "", r["full_name"] or "", int(r["is_default"]), r["per100_kcal"], r["per100_protein"], r["per100_fat"],
                             r["per100_carbs"], r["basis"], r["source"], r["source_domain"] or "",
                             r["product_type"], round(cv, 1), r["uses"], updated])
            src = "этикетка" if r["source"] == "label" else f"сайт {r['source_domain'] or ''}".strip()
            state = "сырой" if r["basis"] == "raw" else "готовый"
            md.append(f"| {md_text(r['name'])} | {md_text(r['full_name'] or '')} | {md_text(r['brand'] or '')} | "
                      f"{'да' if r['is_default'] else ''} | {fmt_kcal(r['per100_kcal'])} | "
                      f"{fmt_g(r['per100_protein'])} | {fmt_g(r['per100_fat'])} | {fmt_g(r['per100_carbs'])} | "
                      f"{state} | {md_text(src)} | {cv:.1f}% | {r['uses']} |")
        if not rows:
            md.append("| — | | | | | | | | | | | |")
        md += ["", "Значения — на 100 г."]
        write_atomic(self._path(folder, MEMORY_CSV), buf.getvalue())
        write_atomic(self._path(folder, MEMORY_MD), "\n".join(md) + "\n")

    def write_recipes(self, owner: int, folder: str, rows: list) -> None:
        """Память о ваших рецептах — в папке этого аккаунта (своя у каждого)."""
        import json
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(RECIPES_HEADER)
        md = ["# Память о рецептах", "",
              "Ваши блюда: состав на 100 г посчитан по ингредиентам и весу готового. Используется раньше общего "
              "справочника блюд. Добавить — «запомни плов: …, готовый 2100 г»; изменить или удалить — написать боту "
              "словами (с подтверждением).", "",
              "| Блюдо | Полное название | Ккал | Белки | Жиры | Углеводы | Готовое, г | Ингредиенты | Использований |",
              "|---|---|---|---|---|---|---|---|---|"]
        for r in rows:
            try:
                recipe = json.loads(r["recipe"])
                cooked = recipe.get("cooked_grams", "")
                parts = ", ".join(f"{i['name']} {i['grams']} г" for i in recipe.get("ingredients", []))
            except (ValueError, TypeError, KeyError):
                cooked, parts = "", ""
            updated = local_time(r["updated_at"], self.config.timezone, "%Y-%m-%d")
            writer.writerow([r["name"], r["full_name"] or "", r["per100_kcal"], r["per100_protein"], r["per100_fat"],
                             r["per100_carbs"], cooked, parts, r["uses"], updated])
            md.append(f"| {md_text(r['name'])} | {md_text(r['full_name'] or '')} | {fmt_kcal(r['per100_kcal'])} | "
                      f"{fmt_g(r['per100_protein'])} | {fmt_g(r['per100_fat'])} | {fmt_g(r['per100_carbs'])} | "
                      f"{cooked} | {md_text(parts)} | {r['uses']} |")
        if not rows:
            md.append("| — | | | | | | | | |")
        md += ["", "Значения — на 100 г готового блюда."]
        write_atomic(self._path(folder, RECIPES_CSV), buf.getvalue())
        write_atomic(self._path(folder, RECIPES_MD), "\n".join(md) + "\n")

    # --- файлы дня ------------------------------------------------------------

    def write_day(self, owner: int, folder: str, local_date: str) -> None:
        day_dir = (DAYS_DIR, local_date)
        write_atomic(self._path(folder, *day_dir, f"{local_date} сообщения.md"),
                     self.render_messages(owner, local_date))
        write_atomic(self._path(folder, *day_dir, f"{local_date} итог.md"),
                     self.render_summary(owner, local_date))

    def render_messages(self, owner: int, local_date: str) -> str:
        tz = self.config.timezone
        out = [f"# {local_date} — сообщения", ""]
        messages = self.diary.messages_of_day(owner, local_date)
        if not messages:
            out.append("Сообщений нет.")
        sent_times = {m["message_id"]: diary_time(m["sent_at"], tz, local_date) for m in messages if not m["edit_date"]}
        for m in messages:
            if m["edit_date"]:
                original = sent_times.get(m["message_id"], diary_time(m["sent_at"], tz, local_date))
                out.append(f"### {diary_time(m['edit_date'], tz, local_date)} — правка сообщения от {original}")
            else:
                out.append(f"### {diary_time(m['sent_at'], tz, local_date)}")
            if m["kind"] == "photo":
                if m["photo_status"] == "done" and m["photo_path"]:
                    # photo_path — внутри папки аккаунта; ссылка — относительно папки дня
                    rel = m["photo_path"].split(f"{local_date}/", 1)[-1]
                    out.append(f"![фото]({rel.replace(' ', '%20')})")
                elif m["photo_status"] == "failed":
                    out.append("_(фото не удалось скачать)_")
                else:
                    out.append("_(фото ещё загружается)_")
            if m["text"]:
                out.append(md_text(m["text"]))
            entry = self.diary.entry_by_incoming(owner, m["id"])
            if entry is not None and entry.status == "deleted":
                out.append("_запись удалена_")
            out.append("")
        return "\n".join(out).rstrip() + "\n"

    def render_summary(self, owner: int, local_date: str) -> str:
        tz = self.config.timezone
        entries = self.diary.entries_of_day(owner, local_date)
        out = [f"# {local_date} — итог", ""]
        if not entries:
            out.append("Записей нет.")
            return "\n".join(out) + "\n"
        out += ["| Время | Продукт | Граммы | Ккал | Белки, г | Жиры, г | Углеводы, г |",
                "|---|---|---|---|---|---|---|"]
        total = Totals()
        for entry in entries:
            for n, it in enumerate(entry.items):
                time_cell = diary_time(entry.eaten_at, tz, local_date) if n == 0 else ""
                out.append(f"| {time_cell} | {md_text(it.name)} | {fmt_grams(it.grams, it.grams_estimated)} | "
                           f"{fmt_kcal(it.kcal)} | {fmt_g(it.protein_g)} | {fmt_g(it.fat_g)} | {fmt_g(it.carbs_g)} |")
            total = total + entry.totals
        out.append(f"| **Итого** | | | **{fmt_kcal(total.kcal)}** | **{fmt_g(total.protein_g)}** | "
                   f"**{fmt_g(total.fat_g)}** | **{fmt_g(total.carbs_g)}** |")
        out += ["", f"Приёмов пищи: {len(entries)}. «~» — граммовка оценена, а не указана."]
        out += self.render_total_section(owner, local_date)
        return "\n".join(out) + "\n"

    def render_total_section(self, owner: int, local_date: str) -> list:
        """Раздел «Итог дня» — из последнего итога этого дня (если был)."""
        import json
        total = self.db.last_total(owner, local_date)
        if total is None:
            return []
        report = json.loads(total["report"])
        when = local_time(total["created_at"], self.config.timezone, "%d.%m %H:%M")
        out = ["", f"## {md_text(report['title'])} (пересчёт {when})", ""]
        out.append("| " + " | ".join(report["header"]) + " |")
        out.append("|" + "---|" * len(report["header"]))
        out += ["| " + " | ".join(md_text(c) for c in row) + " |" for row in report["rows"]]
        out.append("")
        out += [md_text(line) + "  " for line in report["lines"]]
        return out

    # --- итоги по дням ----------------------------------------------------------

    def write_totals(self, owner: int, folder: str) -> None:
        """Итоги по дням (еда и вес дня) и файлы веса. Дни только с весом — с пустыми ячейками еды."""
        food = {d.local_date: d for d in self.diary.totals_by_day(owner)}
        weights = Weights(self.db).day_weights(owner)
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(CSV_HEADER)
        md = ["# Итоги по дням", "",
              "| Дата | Ккал | Белки, г | Жиры, г | Углеводы, г | Приёмов пищи | Вес, кг |",
              "|---|---|---|---|---|---|---|"]
        for day in sorted(food.keys() | weights.keys()):
            kg = weights.get(day)
            kg_csv, kg_md = ("", "") if kg is None else (round(kg, 2), fmt_weight(kg))
            d = food.get(day)
            if d is None:
                writer.writerow([day, "", "", "", "", 0, kg_csv])
                md.append(f"| {day} | | | | | 0 | {kg_md} |")
                continue
            t = d.totals
            writer.writerow([day, round(t.kcal), round(t.protein_g, 1), round(t.fat_g, 1),
                             round(t.carbs_g, 1), d.entries, kg_csv])
            md.append(f"| {day} | {fmt_kcal(t.kcal)} | {fmt_g(t.protein_g)} | {fmt_g(t.fat_g)} | "
                      f"{fmt_g(t.carbs_g)} | {d.entries} | {kg_md} |")
        if not food and not weights:
            md.append("| — | | | | | | |")
        write_atomic(self._path(folder, TOTALS_CSV), buf.getvalue())
        write_atomic(self._path(folder, TOTALS_MD), "\n".join(md) + "\n")
        self.write_weights(owner, folder)

    def write_weights(self, owner: int, folder: str) -> None:
        """Все взвешивания этого аккаунта — в его папке."""
        tz = self.config.timezone
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(WEIGHT_HEADER)
        md = ["# Вес", "", "Вес дня — первое взвешивание за день. Записать — «вес 82,4»; удалить — /undo реплаем.", "",
              "| Дата | Время | Вес, кг | Вес дня |", "|---|---|---|---|"]
        seen = set()
        rows = Weights(self.db).all(owner)
        for r in rows:
            first = r["local_date"] not in seen
            seen.add(r["local_date"])
            time = diary_time(r["measured_at"], tz, r["local_date"])
            writer.writerow([r["local_date"], time, round(r["kg"], 2), int(first)])
            md.append(f"| {r['local_date']} | {time} | {fmt_weight(r['kg'])} | {'да' if first else ''} |")
        if not rows:
            md.append("| — | | | |")
        write_atomic(self._path(folder, WEIGHT_CSV), buf.getvalue())
        write_atomic(self._path(folder, WEIGHT_MD), "\n".join(md) + "\n")
