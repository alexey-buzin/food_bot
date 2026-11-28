"""Итог дня: пересчёт всех сообщений дня с нуля (инструкция пользователя).

1. Собираются сообщения дня, по которым есть активные записи (последняя версия
   после правок; удалённое через /undo не входит), и уточнения пользователя.
2. Один вызов Claude (промпт bot/prompts/day_total.txt, без инструментов): весь
   день целиком — Claude видит связи между сообщениями и одинаковые продукты.
3. Продукты разбираются тем же кодом, что и одно сообщение (Estimator.resolve):
   память (числа из базы), этикетки, поиск.
4. Записи дня ЗАМЕНЯЮТСЯ пересчитанными (решение пользователя); старые версии
   остаются в истории записей.
5. До 3 уточняющих вопросов — по продуктам с наибольшим вкладом в дисперсию дня
   (выбирает код, текст по шаблону — детерминированно).
"""
import json
import logging
from dataclasses import dataclass, replace
from typing import Optional

from bot import energy_goal, paths, render
from bot.claude_runner import ClaudeRunner
from bot.config import Config
from bot.days import diary_time
from bot.db import Database, mark_dirty, now
from bot.diary import Diary
from bot.estimator import _ITEM, Estimator, ObviousTypo
from bot.mass import carry_measured
from bot.memory import Memory
from bot.nutrition import group_key, portion_from_item, summarize

log = logging.getLogger("day_total")

DAY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"messages": {"type": "array", "maxItems": 100, "items": {
        "type": "object", "additionalProperties": False,
        "properties": {"id": {"type": "integer"}, "items": {"type": "array", "maxItems": 30, "items": _ITEM}},
        "required": ["id", "items"]}}},
    "required": ["messages"],
}
MAX_QUESTIONS = 3
QUESTION_MIN_SHARE = 0.15   # вопрос — только если продукт даёт ≥ 15% дисперсии дня


@dataclass(frozen=True)
class TotalResult:
    total_id: int
    reply: render.Reply
    lookups: int


class DayTotal:
    def __init__(self, db: Database, runner: ClaudeRunner, config: Config, estimator: Estimator,
                 archive_base=None):
        self.db = db
        self.runner = runner
        self.config = config
        self.estimator = estimator
        self.diary = Diary(db)
        self.memory = Memory(db)
        self.archive_base = archive_base  # None — папка проекта; другое — только для тестов

    def clarifications(self, owner: int, local_date: str) -> list:
        return [r["text"] for r in self.db.conn.execute(
            "SELECT text FROM day_clarifications WHERE owner_id = ? AND local_date = ? ORDER BY id",
            (owner, local_date))]

    def followups(self, entry, own_incoming) -> list:
        """Позднейшие сообщения человека об этой записи: ответы на вопросы бота, уточнения реплаем — то, что
        привело к правкам записи. Исходное сообщение (и его правки в Telegram) и служебные команды не входят."""
        texts, seen = [], set()
        for rev in self.diary.revisions(entry.owner_id, entry.id):
            cid = rev["cause_incoming_id"]
            cause = self.db.get_incoming(cid) if cid else None
            if cause is None or cause["kind"] != "text" or cid in seen:
                continue
            seen.add(cid)
            if own_incoming is not None and (cause["chat_id"], cause["message_id"]) == (
                    own_incoming["chat_id"], own_incoming["message_id"]):
                continue
            text = self._latest_text(cause).strip()
            if text and text not in texts:
                texts.append(text)
        return texts

    def _latest_text(self, incoming) -> str:
        """Текст последней версии сообщения (с учётом правок в Telegram)."""
        row = self.db.conn.execute(
            "SELECT text FROM incoming WHERE chat_id = ? AND message_id = ? ORDER BY edit_date DESC LIMIT 1",
            (incoming["chat_id"], incoming["message_id"])).fetchone()
        return (row["text"] if row else incoming["text"]) or ""

    def _recorded(self, e) -> list:
        """Уже распознанные продукты записи с фото: в итог дня уходят они, а не само фото."""
        out = []
        for it in e.items:
            if not it.per100 or it.mass_method == "fat":     # строки жира создаёт программа по fat_id
                continue
            row = {"name": it.name, "brand": it.brand, "grams": round(it.grams or 0),
                   "mass": it.mass_how, "mass_basis": it.mass_basis, "measured_from_photo": bool(it.mass_method),
                   "cooking": {"method": it.cooking_method, "group": it.food_group},
                   "per100": dict(zip(("kcal", "protein", "fat", "carbs"), it.per100)),
                   "nutrition_basis": it.nutrition_basis, "nutrition_source": it.nutrition_source,
                   "product_type": it.product_type, "memory_id": it.product_id,
                   "fat_id": it.fat_id or "none", "fat_count": it.fat_count, "ref_id": it.ref_id,
                   "dish_class": it.dish_class or "standard"}
            out.append(row)
        return out

    def _messages(self, owner: int, entries: list, clarified: bool) -> "tuple[list, set]":
        """(сообщения дня для Claude, id записей с фото, которые пересчёту не подлежат).
        Фото в итог дня не отправляются: распознавание уже сделано и не повторяется. Запись с фото
        пересматривается только если о ней есть уточнения человека (ответы, правки, уточнения к дню)."""
        messages, frozen = [], set()
        for e in entries:
            inc = self.db.get_incoming(e.incoming_id) if e.incoming_id else None
            if inc is None:
                continue
            followups = self.followups(e, inc)
            message = {"id": e.id, "time": diary_time(inc["sent_at"], self.config.timezone, e.local_date),
                       "text": self._latest_text(inc), "followups": followups}
            if inc["kind"] == "photo":
                message["photo_already_analyzed"] = True
                message["recorded"] = self._recorded(e)
                if not followups and not clarified:
                    message["keep_recorded"] = True
                    frozen.add(e.id)
            messages.append(message)
        return messages, frozen

    async def run(self, owner: int, local_date: str, trigger: str, cause_incoming_id: int) -> Optional[TotalResult]:
        """None — за день нет записей."""
        prm = self.config.algorithm
        entries = self.diary.entries_of_day(owner, local_date)
        if not entries:
            return None
        before = summarize([portion_from_item(it) for e in entries for it in e.items], prm)
        clarifications = self.clarifications(owner, local_date)
        messages, frozen = self._messages(owner, entries, bool(clarifications))
        candidates = self.memory.candidates(
            owner, " ".join([m["text"] for m in messages] + [f for m in messages for f in m["followups"]]
                            + clarifications + [r["name"] for m in messages for r in m.get("recorded", [])]))
        # Продукты из памяти, уже вошедшие в записи с фото, доступны Claude по своему номеру.
        known = {r["id"] for r in candidates}
        for m in messages:
            for rec in m.get("recorded", []):
                if rec["memory_id"] is not None and rec["memory_id"] not in known:
                    row = self.memory.get(owner, rec["memory_id"])
                    if row is not None:
                        candidates.append(row)
                        known.add(row["id"])
        payload = {
            "messages": messages,
            "clarifications": clarifications,
            "memory_candidates": [{"id": r["id"], "name": r["name"], "brand": r["brand"],
                                   "full_name": r["full_name"], "is_default": bool(r["is_default"]),
                                   "uses": r["uses"], "basis": r["basis"]}
                                  for r in candidates],
        }
        day_text = " ".join([m["text"] for m in messages] + [f for m in messages for f in m["followups"]]
                            + clarifications + [r["name"] for m in messages for r in m.get("recorded", [])])
        ref_rows = self.estimator.reference_candidates(day_text)
        recorded_refs = [self.config.reference.get(r["ref_id"]) for m in messages for r in m.get("recorded", [])
                         if r.get("ref_id") and self.config.reference is not None]
        ref_rows += [r for r in recorded_refs if r is not None and r not in ref_rows]
        if ref_rows:
            from bot.estimator import ref_view
            payload["reference_candidates"] = ref_view(ref_rows)
        defaults = self.estimator.personal.matching_defaults(owner, day_text)
        if defaults:
            payload["personal_defaults"] = [{"product": d["subject_name"], "question": d["question"],
                                             "answer": d["answer"]} for d in defaults]
        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        timeout = max(self.config.claude_timeout_photo, self.config.lookup.timeout_sec)
        result = await self.runner.run(paths.safe_path("bot", "prompts", "day_total.txt"), DAY_SCHEMA,
                                       content, timeout, purpose="day_total")

        # Сначала разбираем все продукты (здесь возможны ожидания: поиск), потом — все замены разом.
        by_id = {m.get("id"): m.get("items") or [] for m in result.data.get("messages", [])}
        allowed = {r["id"] for r in candidates}
        new_items, lookups = {}, 0
        for e in entries:
            if e.id in frozen:
                continue                     # запись с фото без уточнений: распознавание не повторяется
            raw_items = by_id.get(e.id)
            if not raw_items:
                log.warning("итог %s: для записи %d нет продуктов в ответе — запись не изменена", local_date, e.id)
                continue
            items = []
            try:
                for raw in raw_items:
                    item, did = await self.estimator.resolve(owner, raw, allowed,
                                                             allowed_refs={r.id for r in ref_rows})
                    item = replace(item, unknowns=())     # вопросы итога дня — свои (questions), не эти
                    items.append(item)
                    fat = self.estimator.fat_line(item)
                    if fat is not None:
                        items.append(fat)
                    lookups += did
            except ObviousTypo:
                log.warning("итог %s: для записи %d невозможные значения — запись не изменена", local_date, e.id)
                continue
            new_items[e.id] = list(carry_measured(items, e.items, prm))   # масса по фото не «плывёт» при пересчёте

        for entry_id, items in new_items.items():
            self.diary.correct_entry(owner, entry_id, items, cause_incoming_id=cause_incoming_id)
        return self._finish(owner, local_date, before, trigger, lookups)

    def _finish(self, owner: int, local_date: str, before, trigger: str, lookups: int) -> TotalResult:
        prm = self.config.algorithm
        after_entries = self.diary.entries_of_day(owner, local_date)
        after = summarize([portion_from_item(it) for e in after_entries for it in e.items], prm)
        questions = self.questions(after_entries, after)
        energy = (energy_goal.goal_for(self.db, owner, local_date) if owner in self.config.energy_accounts
                  else None)
        reply, report = render.day_total_reply(local_date, after, before, self.config.goals.get(owner),
                                               questions, trigger, energy)
        stored_trigger = trigger if trigger in ("manual", "auto", "clarification") else "manual"
        total_id = self.db.conn.execute(
            "INSERT INTO day_totals (owner_id, local_date, created_at, trigger, before_kcal, before_protein,"
            " after_kcal, after_protein, report, questions) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (owner, local_date, now(), stored_trigger, before.totals["kcal"].point, before.totals["protein"].point,
             after.totals["kcal"].point, after.totals["protein"].point,
             json.dumps(report, ensure_ascii=False), json.dumps(questions, ensure_ascii=False))).lastrowid
        mark_dirty(self.db.conn, owner, local_date)  # архив дня — с разделом «Итог дня»
        return TotalResult(total_id, reply, lookups)

    @staticmethod
    def questions(entries: list, summary) -> list:
        """До 3 вопросов по продуктам с наибольшим вкладом в дисперсию калорий дня."""
        items_by_group: dict = {}
        for e in entries:
            for it in e.items:
                items_by_group.setdefault(group_key(it.name), []).append(it)
        total_var = sum(g.values["kcal"].sigma ** 2 for g in summary.groups)
        if total_var <= 0:
            return []
        out = []
        for g in sorted(summary.groups, key=lambda g: -g.values["kcal"].sigma ** 2):
            if len(out) >= MAX_QUESTIONS or g.values["kcal"].sigma ** 2 / total_var < QUESTION_MIN_SHARE:
                break
            its = items_by_group.get(group_key(g.name), [])
            if any(it.mass_how == "estimated" for it in its):
                out.append(f"Сколько весил(а) «{g.name}»? Сейчас оценено ~{round(g.grams)} г.")
            elif any(it.nutrition_source == "category" for it in its):
                out.append(f"Какой именно продукт «{g.name}»? Помогут бренд, состав или фото этикетки.")
        return out


# --- автоматический итог ------------------------------------------------------

AUTO_DAYS_BACK = 3        # сколько последних завершившихся дней проверять
AUTO_INTERVAL = 600       # проверка раз в 10 минут


def schedule_auto_totals(db: Database, config: Config, at: Optional[int] = None) -> int:
    """Ставит задачи итога для завершившихся дней, где итога нет или записи менялись после него.
    День заканчивается в day_start_hour, но итог считается с auto_total_hour (по умолчанию 04:00 → 05:00);
    границу дня это не меняет. at — момент проверки (для тестов). Возвращает число поставленных задач."""
    from datetime import date, timedelta
    from bot.days import diary_date

    moment = now() if at is None else at
    # Сдвиг назад на задержку: до auto_total_hour «сегодняшним» ещё считается только что закончившийся день.
    delay = (config.auto_total_hour - config.day_start_hour) * 3600
    today = date.fromisoformat(diary_date(moment - delay, config.timezone, config.day_start_hour))
    created = 0
    for owner in config.accounts:
        for back in range(1, AUTO_DAYS_BACK + 1):
            day = (today - timedelta(days=back)).isoformat()
            changed = db.day_changed_at(owner, day)
            if changed is None:
                continue  # за день нет записей
            last = db.last_total(owner, day)
            if last is not None and changed <= last["created_at"]:
                continue  # итог актуален
            if db.total_job_since(owner, day, changed):
                continue  # задача уже была поставлена после последнего изменения
            ts = now()
            # Служебная запись-команда: личный чат = id аккаунта; отрицательный message_id — не сообщение Telegram.
            db.add_incoming(job_type="day_total", job_payload={"date": day, "trigger": "auto"},
                            chat_id=owner, message_id=-int(day.replace("-", "")), edit_date=ts, user_id=owner,
                            sent_at=ts, local_date=day, kind="command", text=f"/total {day} (авто)")
            created += 1
            log.info("поставлен автоматический итог за %s", day)
    return created


async def auto_totals_loop(db: Database, config: Config) -> None:
    """Итоги закончившихся дней, затем — цель на сегодня по оценке расхода (после итога вчера, bot/energy_goal.py)."""
    import asyncio
    while True:
        schedule_auto_totals(db, config)
        await energy_goal.update_goals(db, config)
        await asyncio.sleep(AUTO_INTERVAL)
