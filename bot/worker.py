"""Воркер очереди задач Claude.

Берёт задачи по одной, вызывает Claude в песочнице и ставит ответ в outbox.
Поведение при ошибках:
- сеть, таймаут, неизвестная ошибка — повтор с растущим интервалом, бесконечно;
- лимит подписки — ГЛОБАЛЬНАЯ пауза до времени сброса (или пробные попытки раз
  в 30 мин, если время не распознано), одно уведомление; попытка не засчитывается;
- ошибка авторизации или нарушение песочницы — глобальная пауза на час и одно
  уведомление: само это не пройдёт, нужен человек;
- ответ не по схеме — до 3 попыток, потом задача закрывается с сообщением.
Приём новых сообщений при паузе продолжается: он от воркера не зависит.

Задача «estimate» (этап 3): Claude распознаёт продукты (bot/estimator.py), код
считает по алгоритму пользователя (bot/nutrition.py), запись сохраняется в дневник,
ответ — по шаблону (bot/render.py). Правка сообщения в Telegram → исправление
той же записи. В ответе на сообщение о еде вопросов нет — только оценка.
"""
import asyncio
import json
import logging
import re
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Optional

from bot import confirm, paths, render
from bot import mass as mass_measure
from bot import recipe as recipes
from bot.personal import Personal
from bot.weight import Weights
from bot.questions import QUESTION_IDS, pick_question
from bot.claude_runner import MAX_RESET_AHEAD, ClaudeError, ClaudeRunner
from bot.config import Config
from bot.db import Database, now
from bot.diary import Diary, Item, NotFound
from bot.day_total import DayTotal
from bot.estimator import CONFIRM_TWICE_DAYS, Estimator
from bot.memory import Memory, norm_key, per100_of
from bot.days import diary_date, diary_time
from bot.nutrition import NUTRIENTS, group_key, point_values, portion_from_item, summarize
from bot.outbox import Outbox
from bot.answer_log import ANSWER_LOG, LoggedRunner
from bot.retry import SLOW, backoff_delay

log = logging.getLogger("worker")

PROBE_INTERVAL = 1800      # пауза без известного времени сброса: пробуем раз в 30 мин
HUMAN_PAUSE = 3600         # auth / sandbox_violation: пауза на час
MAX_INVALID_ATTEMPTS = 3

MSG_RATE_LIMIT_AT = "Лимит Claude исчерпан. Сообщения принимаю и сохраняю, обработаю после {time}."
MSG_RATE_LIMIT = "Лимит Claude исчерпан. Сообщения принимаю и сохраняю, обработаю, когда лимит восстановится."
MSG_NEEDS_HUMAN = "Обработка временно остановлена: нужна проверка настроек бота. Сообщения сохраняются."
MSG_FAILED = "Не получилось обработать это сообщение. Попробуйте описать иначе."
MSG_PHOTO_FAILED = "Не удалось скачать фото. Пришлите его ещё раз."
MSG_NOT_FOOD = ("Не нашёл здесь еды. Напишите, что съели (например: «гречка 150 г, котлета») "
                "или пришлите фото еды или этикетки. Вес тела — «вес 82,4». Команды: /today, /total, /undo, /memory")
MSG_EDIT_NOT_FOOD = "После правки в сообщении нет еды — запись удалена."
DEFAULT_QUESTION = "Уточните, пожалуйста: что это за продукт и сколько примерно (граммы, штуки или порция)?"
QUESTION_HINT = "Ответьте на это сообщение (или просто следующим сообщением)."
OPEN_QUESTION_WINDOW = 30 * 60  # вопросы, на которые можно ответить без реплая
RECENT_ENTRIES = 5
MSG_CANCELLED = "Отменено: ничего не записано."
MSG_CANCELLED_MEMORY = "Отменено: память не изменена."
MSG_MEMORY_FAILED = "Не получилось: продукт с тех пор изменился или удалён. Посмотрите /memory и повторите."
REPEAT_WINDOW = 15 * 60  # те же продукты с теми же граммами в пределах 15 минут — вероятный повтор


RECIPE_CMD = re.compile(r"^\s*/recipe(@\w+)?", re.IGNORECASE)


class Worker:
    def __init__(self, db: Database, outbox: Outbox, runner: ClaudeRunner, config: Config,
                 archive_base=None):
        self.archive_base = archive_base  # None — папка проекта; другое — только для тестов
        self.db = db
        self.outbox = outbox
        self.runner = LoggedRunner(runner)
        self.config = config
        self.diary = Diary(db)
        self.memory = Memory(db)
        self.personal = Personal(db)
        self.estimator = Estimator(self.runner, config, self.memory, paths.safe_path("bot", "prompts", "estimate.txt"))
        self.day_total = DayTotal(db, self.runner, config, self.estimator, archive_base)

    # --- глобальная пауза -------------------------------------------------

    def pause_until(self) -> int:
        return int(self.db.get_state("pause_until") or 0)

    def _pause(self, until: int, reason: str, chat_id: int, text: str) -> None:
        # Эпизод паузы длится до первого успешного ответа Claude (_clear_pause),
        # поэтому пробные попытки каждые 30 минут не порождают новых уведомлений.
        episode = self.db.get_state("pause_episode") or str(now())
        self.db.set_state("pause_until", str(until))
        self.db.set_state("pause_reason", reason)
        self.db.set_state("pause_episode", episode)
        log.warning("глобальная пауза (%s) до %s", reason,
                    datetime.fromtimestamp(until, self.config.timezone).strftime("%d.%m %H:%M"))
        # Одно уведомление на эпизод, причину и чат, сколько бы задач ни упёрлось в паузу.
        self.outbox.send_text(chat_id, text, f"pause:{episode}:{reason}:{chat_id}")

    def _clear_pause(self) -> None:
        if self.db.get_state("pause_episode"):
            self.db.set_state("pause_episode", "")
            self.db.set_state("pause_until", "0")
            log.info("пауза снята: Claude снова отвечает")

    def _record_call(self) -> None:
        """Вызов Claude — в часовой лимит."""
        self.db.record_claude_call()

    # --- лимит вызовов в час ----------------------------------------------

    def budget_wait(self) -> int:
        """Сколько секунд ждать до следующего разрешённого вызова (0 — можно сейчас)."""
        count, oldest = self.db.claude_calls_since(now() - 3600)
        if count < self.config.claude_max_calls_per_hour:
            return 0
        return max(1, oldest + 3600 - now())

    # --- основной цикл ----------------------------------------------------

    async def run(self) -> None:
        while True:
            paused = self.pause_until() - now()
            wait = paused if paused > 0 else self.budget_wait()
            if wait > 0:
                await asyncio.sleep(min(wait, 60))
                continue
            job = self.db.claim_job()
            if job is None:
                await asyncio.sleep(2)
                continue
            await self.process(job)

    async def process(self, job) -> None:
        if job["type"] == "confirm":
            self.process_button(job)
            return
        await self._process(job)

    async def _process(self, job) -> None:
        if job["type"] == "day_total":
            await self.process_total(job)
            return
        incoming = self.db.get_incoming(job["incoming_id"])
        chat_id, reply_to = incoming["chat_id"], incoming["message_id"]
        if self._handle_confirmation(job, incoming):
            return

        if incoming["photo_status"] == "failed":
            self.db.job_failed(job["id"], "photo_failed")
            self.outbox.send_text(chat_id, MSG_PHOTO_FAILED, f"result:{job['id']}", reply_to)
            return

        try:
            photo, timeout = self._photo(incoming)
        except (KeyError, OSError, ValueError) as exc:
            # Фото лежит в архиве, который виден человеку: файл могли удалить или переместить.
            log.warning("задача %d: фото недоступно (%s)", job["id"], type(exc).__name__)
            self.db.job_failed(job["id"], "photo_unavailable")
            self.outbox.send_text(chat_id, MSG_PHOTO_FAILED, f"result:{job['id']}", reply_to)
            return

        owner, day = incoming["user_id"], incoming["local_date"]
        payload = json.loads(job["payload"] or "{}")
        weight_q = self._recipe_question(incoming)
        if payload.get("recipe") or RECIPE_CMD.match(incoming["text"] or "") or weight_q is not None:
            # /recipe или ответ на вопрос о весе готового блюда — сразу разбор рецепта (без первого вызова).
            await self._recipe(job, incoming, weight_q)
            return
        entry = self._entry_being_edited(incoming)
        today_names = sorted({it.name for e in self.diary.entries_of_day(owner, day) for it in e.items})
        context = self._context(incoming, owner, day)
        if photo is None:
            photo, timeout = self._question_photo(context, timeout)
        try:
            self._record_call()
            est = await self._logged_estimate(incoming["id"], job["id"], photo,
                                              owner, incoming["text"] or "", photo, today_names, timeout, context)
        except ClaudeError as exc:
            self._on_error(job, exc, chat_id, reply_to)
            return
        for _ in range(est.lookups + est.mass_calls):
            self._record_call()  # поиск и измерение массы по фото — отдельные вызовы, тоже в часовом лимите
        self._clear_pause()

        key = f"result:{job['id']}"
        orig_id = self._original_incoming_id(incoming)

        if est.kind == "not_food":
            if entry is not None:
                self.diary.delete_entry(owner, entry.id, cause_incoming_id=incoming["id"])
                self.outbox.send_text(chat_id, MSG_EDIT_NOT_FOOD, key, reply_to)
            else:
                self.outbox.send_text(chat_id, MSG_NOT_FOOD, key, reply_to)
            self.db.job_done(job["id"], {"kind": est.kind})
            return

        if est.kind == "incomplete":
            # Не хватает названия или количества (или фото без подписи): вопрос, запись не создаётся.
            questions = list(est.questions) or [DEFAULT_QUESTION]
            self._ask(owner, orig_id, None, questions)
            self.outbox.send_text(chat_id, "\n".join(questions + [QUESTION_HINT]), key, reply_to)
            self.db.job_done(job["id"], {"kind": est.kind})
            return

        if est.kind == "recipe":
            q = self.db.conn.execute("SELECT * FROM questions WHERE id = ? AND owner_id = ?",
                                     (est.answers_question_id, owner)).fetchone() if est.answers_question_id else None
            await self._recipe(job, incoming, q if q is not None and q["question_kind"] == "recipe_weight" else None,
                               counted=True)
            return

        if est.kind == "memory_edit":
            # Изменение памяти — только после «да» (правило пользователя).
            if est.answers_question_id is not None:
                self.db.conn.execute("UPDATE questions SET resolved_at = ? WHERE id = ? AND owner_id = ?",
                                     (now(), est.answers_question_id, owner))
            self._propose_memory(owner, orig_id, est.memory_edit, render.confirm_memory(est.memory_edit), chat_id,
                                 key, reply_to)
            self.db.job_done(job["id"], {"kind": est.kind, "op": est.memory_edit["op"]})
            return

        # Что меняется и в каком дне дневника.
        plan = self._plan(est, incoming, entry, orig_id, owner)
        msg_day = self._message_day(incoming)
        if plan["day"] != msg_day or plan.get("from_day", msg_day) != msg_day:
            # Изменение другого (прошлого) дня — только после явного подтверждения (решение пользователя).
            # Перенос записи меняет оба дня: подтверждение нужно, если хоть один из них не сегодняшний.
            self._propose_day(owner, orig_id, plan, est.items, msg_day, chat_id, key, reply_to)
            self.db.job_done(job["id"], {"kind": est.kind, "proposed_day": plan["day"]})
            return

        repeat_of, tips = None, ()
        corrected = plan["action"] == "correct"
        entry_id = plan["entry_id"]
        learned = None
        if corrected:
            learned = self._log_answer(owner, est, plan["entry_id"], incoming)
            old = self.diary.get_entry(owner, plan["entry_id"])
            est = replace(est, items=mass_measure.carry_measured(est.items, old.items, self.config.algorithm))
            self.diary.correct_entry(owner, plan["entry_id"], est.items, cause_incoming_id=incoming["id"])
            self._resolve_questions(owner, plan["entry_incoming_id"])
        else:
            # Явная отсылка («ещё такой же») — не случайный повтор, предупреждать не нужно.
            if not est.interpretation and plan["answered"] is None:
                repeat_of = self._repeat_of(owner, plan["day"], plan["eaten_at"], est.items)
            entry_id = self.diary.create_entry(owner, plan["day"], plan["eaten_at"], est.items,
                                               incoming_id=plan["entry_incoming_id"],
                                               cause_incoming_id=incoming["id"])
            self._resolve_questions(owner, plan["entry_incoming_id"])  # ответ на вопрос / правка неполного
            if est.questions and est.kind == "food":  # возможная опечатка: записано как есть, вопрос в ответе
                self._ask(owner, orig_id, entry_id, list(est.questions))
            elif est.kind == "food":
                tip = self._useful_question(owner, plan["day"], orig_id, entry_id, est.items)
                tips = (tip,) if tip else ()
        text = self._food_answer(owner, est.items, plan["day"], msg_day, corrected, repeat_of,
                                 est.interpretation, est.questions if est.kind == "food" and not corrected else (),
                                 notes=est.memory_notes, ambiguities=est.ambiguities, tips=tips)
        self.outbox.send_rich(chat_id, text, key, reply_to)
        for n, change in enumerate(est.memory_conflicts):
            # Цифры расходятся с памятью: еда записана как написано; сначала — не опечатка ли,
            # и только если цифры верные — предложение обновить память (решение пользователя).
            confirm.propose(self.db, self.outbox, owner, orig_id, "label_typo", render.label_typo(change), chat_id,
                            f"{key}:typo:{n}", reply_to, proposal={"change": change, "entry_id": entry_id})
        if learned is not None:
            # Несколько одинаковых ответов на один вопрос — предложить запомнить (решение пользователя).
            change, times = learned
            confirm.propose(self.db, self.outbox, owner, orig_id, "memory", render.confirm_default(change, times),
                            chat_id, f"{key}:default", reply_to, proposal=change)
        self.db.job_done(job["id"], {"kind": est.kind, "items": len(est.items), "lookups": est.lookups})

    # --- вопросы и контекст -------------------------------------------------

    def _ask(self, owner: int, incoming_id: int, entry_id, questions: list, kind: Optional[str] = None,
             subject: Optional[str] = None) -> None:
        self.db.conn.execute(
            "INSERT INTO questions (owner_id, incoming_id, entry_id, texts, created_at, question_kind, subject)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (owner, incoming_id, entry_id, json.dumps(questions, ensure_ascii=False), now(), kind, subject))

    def _log_answer(self, owner: int, est, entry_id: int, incoming):
        """Ответ на полезный вопрос об этой записи — в журнал ответов. (предложение, сколько раз) или None."""
        if est.answers_question_id is None:
            return None
        q = self.db.conn.execute(
            "SELECT * FROM questions WHERE id = ? AND owner_id = ? AND entry_id = ?",
            (est.answers_question_id, owner, entry_id)).fetchone()
        if q is None or q["question_kind"] not in QUESTION_IDS or not q["subject"]:
            return None
        answer = self.personal.log_answer(owner, q["question_kind"], q["subject"], incoming["text"] or "")
        if answer is None:
            return None
        times = self.personal.same_answers(owner, q["question_kind"], q["subject"], answer)
        if times < self.config.algorithm.default_after_answers \
                or self.personal.default_row(owner, q["question_kind"], q["subject"]) is not None:
            return None
        entry = self.diary.get_entry(owner, entry_id)
        name = next((it.name for it in entry.items if group_key(it.name) == q["subject"]), q["subject"])
        question = json.loads(q["texts"])[0] if q["texts"] else ""
        return ({"op": "default", "question_kind": q["question_kind"], "subject": q["subject"],
                 "subject_name": name, "question": question, "answer": answer}, times)

    def _useful_question(self, owner: int, day: str, incoming_id: int, entry_id: int, items) -> Optional[str]:
        """Один вопрос о том, что человек знает без взвешивания (bot/questions.py), или None.
        Тот же вопрос про тот же продукт в этот день не повторяется."""
        if self.config.questions is None:
            return None
        asked = {(r["question_kind"], r["subject"]) for r in self.db.conn.execute(
            "SELECT q.question_kind, q.subject FROM questions q JOIN incoming i ON i.id = q.incoming_id"
            " WHERE q.owner_id = ? AND i.local_date = ? AND q.question_kind IS NOT NULL", (owner, day))}
        asked |= self.personal.asked_or_known(owner)        # на что есть ваше умолчание — не спрашиваем
        picked = pick_question(items, self.config.algorithm, self.config.questions, asked)
        if picked is None:
            return None
        name, qid, text = picked
        self._ask(owner, incoming_id, entry_id, [text], kind=qid, subject=group_key(name))
        return text

    def _resolve_questions(self, owner: int, incoming_id) -> None:
        self.db.conn.execute("UPDATE questions SET resolved_at = ? WHERE owner_id = ? AND incoming_id = ?"
                             " AND resolved_at IS NULL", (now(), owner, incoming_id))

    def _latest_text(self, incoming) -> str:
        row = self.db.conn.execute(
            "SELECT text FROM incoming WHERE chat_id = ? AND message_id = ? ORDER BY edit_date DESC LIMIT 1",
            (incoming["chat_id"], incoming["message_id"])).fetchone()
        return (row["text"] if row else incoming["text"]) or ""

    def _entry_view(self, e) -> dict:
        inc = self.db.get_incoming(e.incoming_id) if e.incoming_id else None
        return {"entry_id": e.id, "day": e.local_date, "time": diary_time(e.eaten_at, self.config.timezone, e.local_date),
                "text": self._latest_text(inc) if inc else "",
                # Строки скрытого жира программа создаёт сама по fat_id продукта — в контексте их нет.
                "items": [{"name": it.name, "grams": round(it.grams or 0), "mass": it.mass_how,
                           "kcal_per_100g": round(it.per100[0]) if it.per100 else None,
                           "fat_id": it.fat_id or "none", "fat_count": it.fat_count,
                           "unknowns": list(it.unknowns)}
                          for it in e.items if it.mass_method != "fat"]}

    def _open_question(self, row) -> dict:
        original = self.db.get_incoming(row["incoming_id"])
        return {"question_id": row["id"], "questions": json.loads(row["texts"]), "entry_id": row["entry_id"],
                "original_text": self._latest_text(original) if original else ""}

    def _question_photo(self, context: dict, timeout: int) -> "tuple[bytes | None, int]":
        """Ответ на вопрос бота о фото (реплай на вопрос или, без реплая, самый свежий открытый вопрос)
        или реплай-уточнение к записи, сделанной по фото: модель снова получает фото исходного сообщения —
        иначе этикетку она не видит и берёт типичный состав или ищет продукт в интернете. Вопрос или запись
        помечается photo_attached (промпт: фото — от того сообщения)."""
        reply_to = context.get("reply_to")
        if reply_to is not None and reply_to.get("type") == "food_entry":
            row = self.db.conn.execute("SELECT incoming_id FROM entries WHERE id = ?",
                                       (reply_to["entry_id"],)).fetchone()
            return self._attach_photo(reply_to, row["incoming_id"] if row else None, timeout)
        if reply_to is not None:
            target = reply_to if reply_to.get("type") == "question" else None
        else:
            target = context["open_questions"][0] if context.get("open_questions") else None
        if target is None:
            return None, timeout
        # Только обычный вопрос; подтверждения с кнопками (action) — не о содержимом фото.
        row = self.db.conn.execute("SELECT incoming_id FROM questions WHERE id = ? AND action IS NULL",
                                   (target["question_id"],)).fetchone()
        return self._attach_photo(target, row["incoming_id"] if row else None, timeout)

    def _attach_photo(self, target: dict, incoming_id, timeout: int) -> "tuple[bytes | None, int]":
        original = self.db.get_incoming(incoming_id) if incoming_id else None
        if original is None or original["kind"] != "photo" or original["photo_status"] != "done":
            return None, timeout
        try:
            photo, photo_timeout = self._photo(original)
        except (KeyError, OSError, ValueError) as exc:
            log.warning("фото сообщения %d недоступно (%s)", incoming_id, type(exc).__name__)
            return None, timeout
        target["photo_attached"] = True
        return photo, max(timeout, photo_timeout)

    def _context(self, incoming, owner: int, day: str) -> dict:
        """Контекст для Claude: на что ответили (реплай), последние записи, открытые вопросы."""
        reply_to = None
        if incoming["reply_to_message_id"]:
            rid = self.db.incoming_for_reply(incoming["chat_id"], incoming["reply_to_message_id"])
            target = self.diary.entry_by_incoming(owner, rid) if rid else None
            question = self.db.conn.execute(
                "SELECT * FROM questions WHERE owner_id = ? AND incoming_id = ? AND resolved_at IS NULL"
                " ORDER BY id DESC LIMIT 1", (owner, rid)).fetchone() if rid else None
            if target is not None and target.status == "active":
                reply_to = {"type": "food_entry", **self._entry_view(target)}
            elif question is not None:
                reply_to = {"type": "question", **self._open_question(question)}
            elif rid:
                reply_to = {"type": "message", "text": self._latest_text(self.db.get_incoming(rid))}
            else:
                # Ответ бота на команду (например, список /memory) — показываем его текст.
                bot_text = self.db.bot_text_for_reply(incoming["chat_id"], incoming["reply_to_message_id"])
                reply_to = {"type": "bot_message", "text": bot_text or ""}
        previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        recent = [self._entry_view(e) for d in (previous, day)
                  for e in self.diary.entries_of_day(owner, d)[-RECENT_ENTRIES:]]
        open_q = [self._open_question(r) for r in self.db.conn.execute(
            "SELECT * FROM questions WHERE owner_id = ? AND resolved_at IS NULL AND created_at >= ?"
            " ORDER BY id DESC LIMIT 3", (owner, now() - OPEN_QUESTION_WINDOW))]
        return {"reply_to": reply_to, "recent_entries": recent, "open_questions": open_q,
                "now": self._now_view(incoming)}

    def _now_view(self, incoming) -> dict:
        """Когда написано сообщение — день дневника, день недели, время (для Claude)."""
        moment = incoming["edit_date"] or incoming["sent_at"]
        msg_day = self._message_day(incoming)
        return {"date": msg_day, "weekday": render.WEEKDAYS[date.fromisoformat(msg_day).weekday()],
                "time": diary_time(moment, self.config.timezone, msg_day)}

    # --- изменения прошлых дней: план, предложение, подтверждение ------------

    def _message_day(self, incoming) -> str:
        """День дневника, когда человек написал (или исправил) сообщение."""
        moment = incoming["edit_date"] or incoming["sent_at"]
        return diary_date(moment, self.config.timezone, self.config.day_start_hour)

    def _plan(self, est, incoming, entry, orig_id: int, owner: int) -> dict:
        if est.kind == "clarification":
            target = self.diary.get_entry(owner, est.target_entry_id)
            # target_date у уточнения — перенос записи в другой день («это было вчера, а не сегодня»).
            return {"action": "correct", "day": est.target_date or target.local_date, "from_day": target.local_date,
                    "entry_id": target.id, "entry_incoming_id": target.incoming_id, "eaten_at": target.eaten_at,
                    "answered": None}
        if est.answers_question_id is not None:
            q = self.db.conn.execute("SELECT * FROM questions WHERE id = ? AND owner_id = ?",
                                     (est.answers_question_id, owner)).fetchone()
            original = self.db.get_incoming(q["incoming_id"])
            if q["action"] and not est.target_date:
                est = replace(est, target_date=q["target_date"])  # уточнение к предложению — день тот же
            return {"action": "create", "day": est.target_date or original["local_date"], "entry_id": None,
                    "entry_incoming_id": original["id"], "eaten_at": original["sent_at"], "answered": q["id"]}
        if entry is not None:
            return {"action": "correct", "day": est.target_date or entry.local_date, "from_day": entry.local_date,
                    "entry_id": entry.id,
                    "entry_incoming_id": entry.incoming_id, "eaten_at": entry.eaten_at, "answered": None}
        return {"action": "create", "day": est.target_date or incoming["local_date"], "entry_id": None,
                "entry_incoming_id": orig_id, "eaten_at": incoming["sent_at"], "answered": None}

    def _propose_day(self, owner: int, orig_id: int, plan: dict, items, msg_day: str, chat_id: int, key: str,
                     reply_to) -> None:
        rows = [(it.name, f"{'~' if it.mass_how == 'estimated' else ''}{round(it.grams or 0)}", round(it.kcal))
                for it in items]
        entry_time = diary_time(plan["eaten_at"], self.config.timezone, plan["day"])
        days_back = (date.fromisoformat(msg_day) - date.fromisoformat(plan["day"])).days
        from_day = plan.get("from_day", plan["day"])
        if from_day != plan["day"]:
            days_back = max(days_back, (date.fromisoformat(msg_day) - date.fromisoformat(from_day)).days)
            text = render.confirm_move(render.day_label(from_day, msg_day), render.day_label(plan["day"], msg_day),
                                       rows, entry_time, days_back, CONFIRM_TWICE_DAYS)
        else:
            text = render.confirm_other_day(render.day_label(plan["day"], msg_day), plan["action"], rows,
                                            entry_time, days_back, CONFIRM_TWICE_DAYS)
        confirm.propose(self.db, self.outbox, owner, orig_id, plan["action"], text, chat_id, key, reply_to,
                        proposal=[it.as_dict() for it in items], target_date=plan["day"],
                        target_entry_id=plan["entry_id"], eaten_at=plan["eaten_at"],
                        entry_incoming_id=plan["entry_incoming_id"])

    def _pending_change(self, incoming):
        """Неподтверждённое предложение, на которое отвечает это сообщение."""
        owner = incoming["user_id"]
        if incoming["reply_to_message_id"]:
            key = self.db.outbox_key_for_reply(incoming["chat_id"], incoming["reply_to_message_id"])
            if key is not None:
                row = self.db.conn.execute(
                    "SELECT * FROM questions WHERE owner_id = ? AND outbox_key = ? AND action IS NOT NULL"
                    " AND resolved_at IS NULL", (owner, key)).fetchone()
                if row is not None:
                    return row
            rid = self.db.incoming_for_reply(incoming["chat_id"], incoming["reply_to_message_id"])
            if rid is None:
                return None
            return self.db.conn.execute(
                "SELECT * FROM questions WHERE owner_id = ? AND incoming_id = ? AND action IS NOT NULL"
                " AND resolved_at IS NULL ORDER BY id DESC LIMIT 1", (owner, rid)).fetchone()
        return self.db.conn.execute(
            "SELECT * FROM questions WHERE owner_id = ? AND action IS NOT NULL AND resolved_at IS NULL"
            " AND created_at >= ? ORDER BY id DESC LIMIT 1", (owner, now() - OPEN_QUESTION_WINDOW)).fetchone()

    def _handle_confirmation(self, job, incoming) -> bool:
        """Текст «да» / «нет» на предложение — без запроса к Claude. True — обработано."""
        text = incoming["text"] or ""
        yes, no = confirm.CONFIRM_YES.match(text), confirm.CONFIRM_NO.match(text)
        if incoming["kind"] != "text" or not (yes or no):
            return False
        q = self._pending_change(incoming)
        if q is None:
            return False
        self._answer(job, q, bool(yes), incoming)
        return True

    async def _logged_estimate(self, incoming_id: int, job_id, photo, *args):
        """Estimator.estimate; если модель видела фото — все её ответы (разбор, масса по фото, поиск, в том числе
        неудачные) сохраняются в claude_answers. Без них не понять, что модель прочитала на этикетке."""
        if photo is None:
            return await self.estimator.estimate(*args)
        calls = []
        token = ANSWER_LOG.set(calls)
        try:
            return await self.estimator.estimate(*args)
        finally:
            ANSWER_LOG.reset(token)
            if calls:
                try:
                    self.db.save_answers(incoming_id, job_id, calls)
                except sqlite3.Error as exc:     # журнал ответов не должен ломать обработку сообщения
                    log.warning("ответы модели на сообщение %d не сохранены (%s)", incoming_id, type(exc).__name__)

    def press_now(self, incoming_id: int) -> bool:
        """Нажатие кнопки — сразу из обработчика Telegram, не дожидаясь очереди: Claude для него не нужен,
        а код синхронный, поэтому не перемежается с шагами воркера (тот в это время может только ждать
        модель). False — задача осталась в очереди (её возьмёт воркер, нажатия — первыми)."""
        job = self.db.claim_confirm(incoming_id)
        if job is None:
            return False
        try:
            self.process_button(job)
        except Exception:  # noqa: BLE001 — нажатие не теряется: его обработает воркер
            log.exception("нажатие кнопки (задача %d) не обработано сразу — в очередь", job["id"])
            self.db.job_retry(job["id"], now(), "press_now_failed", count_attempt=False)
            return False
        return True

    def process_button(self, job) -> None:
        """Нажатие кнопки «Да» / «Нет» (задача из intake.on_button)."""
        incoming = self.db.get_incoming(job["incoming_id"])
        payload = json.loads(job["payload"] or "{}")
        q = confirm.open_question(self.db, incoming["user_id"], int(payload.get("question_id", 0)))
        if q is None:
            self.db.job_done(job["id"], {"kind": "button_stale"})  # уже отвечено (двойное нажатие)
            return
        self._answer(job, q, bool(payload.get("yes")), incoming)

    def _answer(self, job, q, yes: bool, incoming) -> None:
        owner, chat_id = incoming["user_id"], incoming["chat_id"]
        key, reply_to = f"result:{job['id']}", incoming["message_id"]
        confirm.close(self.db, self.outbox, q, yes, chat_id)
        if q["action"] == "label_typo":
            self._answer_typo(job, q, yes, incoming)
            return
        memory_action = q["action"] in ("memory", "memory_undo")
        if not yes:
            if q["action"] == "memory" and q["proposal"] and json.loads(q["proposal"]).get("op") == "default":
                self.personal.decline(owner, json.loads(q["proposal"]))     # «Нет» — больше не предлагать
            self.outbox.send_text(chat_id, MSG_CANCELLED_MEMORY if memory_action else MSG_CANCELLED, key, reply_to)
            self.db.job_done(job["id"], {"kind": "cancelled"})
            return
        proposal = json.loads(q["proposal"])
        if q["action"] == "memory":
            try:
                if proposal["op"] in ("default", "forget_default", "tableware"):
                    self.personal.apply(owner, proposal, outbox_key=key, question_id=q["id"])
                else:
                    self.memory.apply(owner, proposal, outbox_key=key, question_id=q["id"])
            except (KeyError, sqlite3.IntegrityError):
                self.outbox.send_text(chat_id, MSG_MEMORY_FAILED, key, reply_to)
                self.db.job_done(job["id"], {"kind": "memory_failed"})
                return
            self.outbox.send_text(chat_id, render.memory_done(proposal), key, reply_to)
            self.db.job_done(job["id"], {"kind": "memory_changed"})
            return
        if q["action"] == "memory_undo":
            change = self.memory.change(owner, proposal["change_id"])
            problem = self.memory.undoable(change) if change is not None else "Изменение не найдено."
            if not problem:
                try:
                    self.memory.undo(owner, change["id"], outbox_key=key)
                except (KeyError, sqlite3.IntegrityError):
                    problem = MSG_MEMORY_FAILED
            self.outbox.send_text(chat_id, problem or "Изменение памяти откачено.", key, reply_to)
            self.db.job_done(job["id"], {"kind": "memory_undo" if not problem else "memory_undo_failed"})
            return
        if q["action"] == "weight":
            self._answer_weight(job, q, proposal, incoming)
            return
        items = tuple(Item(**d) for d in proposal)
        moved_from = None
        if self._needs_second_confirm(q):
            # Давний день (старше недели): записываем только после второго «да» подряд.
            msg_day = self._message_day(self.db.get_incoming(q["incoming_id"]))   # день исходного сообщения
            rows = [(it.name, f"{'~' if it.mass_how == 'estimated' else ''}{round(it.grams or 0)}", round(it.kcal))
                    for it in items]
            days_back = (date.fromisoformat(msg_day) - date.fromisoformat(q["target_date"])).days
            text = render.confirm_old_day_again(
                render.day_label(q["target_date"], msg_day), q["action"], rows, days_back,
                diary_time(q["eaten_at"], self.config.timezone, q["target_date"]))
            confirm.propose(self.db, self.outbox, owner, q["incoming_id"], q["action"], text, chat_id, key,
                            reply_to, proposal=proposal, stage=2, target_date=q["target_date"],
                            target_entry_id=q["target_entry_id"], eaten_at=q["eaten_at"],
                            entry_incoming_id=q["entry_incoming_id"])
            self.db.job_done(job["id"], {"kind": "confirm_again", "day": q["target_date"]})
            return
        try:
            if q["action"] == "create":
                self.diary.create_entry(owner, q["target_date"], q["eaten_at"], items,
                                        incoming_id=q["entry_incoming_id"], cause_incoming_id=q["incoming_id"])
            else:
                old_day = self.diary.get_entry(owner, q["target_entry_id"]).local_date
                self.diary.correct_entry(owner, q["target_entry_id"], items, cause_incoming_id=q["incoming_id"],
                                         local_date=q["target_date"])
                if old_day != q["target_date"]:
                    moved_from = render.day_label(old_day, self._message_day(incoming))
        except NotFound:
            self.outbox.send_text(chat_id, "Эта запись уже удалена — ничего не изменено.", key, reply_to)
            self.db.job_done(job["id"], {"kind": "confirmed_missing"})
            return
        self._resolve_questions(owner, q["entry_incoming_id"])
        text = self._food_answer(owner, items, q["target_date"], self._message_day(incoming),
                                 corrected=q["action"] == "correct",
                                 interpretation=f"Запись перенесена сюда из дня {moved_from}." if moved_from else None)
        self.outbox.send_rich(chat_id, text, key, reply_to)
        self.db.job_done(job["id"], {"kind": "confirmed", "day": q["target_date"]})

    def _answer_weight(self, job, q, op: dict, incoming) -> None:
        """«Да» на изменение веса не в сегодняшнем дне (bot/weight.py)."""
        owner, chat_id = incoming["user_id"], incoming["chat_id"]
        key, reply_to = f"result:{job['id']}", incoming["message_id"]
        weights = Weights(self.db)
        try:
            wid = weights.apply(owner, op, q["incoming_id"], key)
        except KeyError:
            self.outbox.send_text(chat_id, "Эта запись веса уже изменена или удалена — ничего не изменено.", key,
                                  reply_to)
            self.db.job_done(job["id"], {"kind": "weight_missing"})
            return
        if wid is None:
            text = "Запись веса удалена."
        else:
            day, msg_day = weights.get(owner, wid)["local_date"], self._message_day(incoming)
            text = weights.result_text(owner, wid, render.day_label(day, msg_day) if day != msg_day else None,
                                 corrected=op["op"] == "update")
        self.outbox.send_text(chat_id, text, key, reply_to)
        self.db.job_done(job["id"], {"kind": "weight", "op": op["op"]})

    def _needs_second_confirm(self, q) -> bool:
        """Первое «да» на запись/исправление дня старше CONFIRM_TWICE_DAYS: нужно ещё одно."""
        if q["action"] not in ("create", "correct") or not q["target_date"]:
            return False
        if q["texts"] and json.loads(q["texts"])[:1] == [confirm.SECOND_STAGE]:
            return False
        msg_day = self._message_day(self.db.get_incoming(q["incoming_id"]))   # день исходного сообщения
        days = {q["target_date"]}
        if q["action"] == "correct" and q["target_entry_id"]:
            try:
                days.add(self.diary.get_entry(q["owner_id"], q["target_entry_id"]).local_date)  # перенос: и откуда
            except NotFound:
                pass
        return (date.fromisoformat(msg_day) - date.fromisoformat(min(days))).days > CONFIRM_TWICE_DAYS

    def _answer_typo(self, job, q, is_typo: bool, incoming) -> None:
        """Ответ на «Это опечатка?»: опечатка — запись по данным памяти; цифры верные — вопрос про память."""
        owner, chat_id = incoming["user_id"], incoming["chat_id"]
        key, reply_to = f"result:{job['id']}", incoming["message_id"]
        proposal = json.loads(q["proposal"])
        change = proposal["change"]
        if not is_typo:
            self._propose_memory(owner, q["incoming_id"], change, render.confirm_memory(change), chat_id, key,
                                 reply_to)
            self.db.job_done(job["id"], {"kind": "label_confirmed"})
            return
        row = self.memory.get(owner, change["product_id"])
        try:
            entry = self.diary.get_entry(owner, proposal["entry_id"])
        except NotFound:
            entry = None
        if row is None or entry is None or entry.status != "active":
            self.outbox.send_text(chat_id, "Запись или продукт в памяти уже удалены — ничего не изменено.", key,
                                  reply_to)
            self.db.job_done(job["id"], {"kind": "typo_missing"})
            return
        target = norm_key(change["name"], change["brand"])
        items = tuple(self._recount(it, row) if norm_key(it.name, it.brand) == target else it for it in entry.items)
        self.diary.correct_entry(owner, entry.id, items, cause_incoming_id=incoming["id"])
        text = self._food_answer(owner, items, entry.local_date, self._message_day(incoming), corrected=True,
                                 interpretation=f"Опечатка исправлена: «{render.product_title(row)}» посчитан "
                                                f"по данным из памяти.")
        self.outbox.send_rich(chat_id, text, key, reply_to)
        self.db.job_done(job["id"], {"kind": "typo_fixed"})

    def _recount(self, it: Item, row) -> Item:
        """Продукт записи, пересчитанный по составу из памяти (масса и способ готовки — прежние)."""
        prm = self.config.algorithm
        per100 = per100_of(row)
        cv = prm.memory_cv(row)
        portion = replace(portion_from_item(it), per100=dict(zip(NUTRIENTS, per100)), nutrition_basis=row["basis"],
                          cv_content=cv)
        v = point_values(portion, prm)
        return replace(it, kcal=v["kcal"], protein_g=v["protein"], fat_g=v["fat"], carbs_g=v["carbs"], per100=per100,
                       nutrition_basis=row["basis"], nutrition_source="memory", product_type=row["product_type"],
                       cv_content=cv, product_id=row["id"])

    def _recipe_question(self, incoming):
        """Открытый вопрос «сколько весит готовое блюдо», на который это сообщение отвечает реплаем."""
        if incoming["kind"] != "text" or not incoming["reply_to_message_id"]:
            return None
        rid = self.db.incoming_for_reply(incoming["chat_id"], incoming["reply_to_message_id"])
        key = self.db.outbox_key_for_reply(incoming["chat_id"], incoming["reply_to_message_id"])
        return self.db.conn.execute(
            "SELECT q.* FROM questions q WHERE q.owner_id = ? AND q.question_kind = 'recipe_weight'"
            " AND q.resolved_at IS NULL AND (q.incoming_id = ? OR q.outbox_key = ?) ORDER BY q.id DESC LIMIT 1",
            (incoming["user_id"], rid, key)).fetchone()

    async def _recipe(self, job, incoming, weight_q=None, counted: bool = False) -> None:
        """Ваше блюдо: разбор рецепта (bot/recipe.py) → вопрос о весе готового или предложение изменить память."""
        owner, chat_id, reply_to = incoming["user_id"], incoming["chat_id"], incoming["message_id"]
        key = f"result:{job['id']}"
        text = RECIPE_CMD.sub("", incoming["text"] or "").strip()
        orig_id = self._original_incoming_id(incoming)
        if weight_q is not None:
            original = self.db.get_incoming(weight_q["incoming_id"])
            text = f"{RECIPE_CMD.sub('', self._latest_text(original)).strip()}\nВес готового блюда: {text}"
            orig_id = weight_q["incoming_id"]
        if not text:
            self.outbox.send_text(chat_id, recipes.NOT_RECIPE, key, reply_to)
            self.db.job_done(job["id"], {"kind": "recipe_empty"})
            return
        try:
            if not counted:
                self._record_call()
            recipe = await recipes.parse(self.estimator, owner, text, self.config.claude_timeout_text)
            if counted:
                self._record_call()        # первый вызов уже учтён, это второй
        except ClaudeError as exc:
            self._on_error(job, exc, chat_id, reply_to)
            return
        except recipes.RecipeProblem as problem:
            self.outbox.send_text(chat_id, str(problem), key, reply_to)
            self.db.job_done(job["id"], {"kind": "recipe_problem"})
            return
        for _ in range(recipe.lookups):
            self._record_call()
        self._clear_pause()
        if weight_q is not None:
            self.db.conn.execute("UPDATE questions SET resolved_at = ? WHERE id = ?", (now(), weight_q["id"]))
        if recipe.cooked_grams is None:
            question = recipes.WEIGHT_QUESTION.replace("{name}", recipe.name)
            self._ask(owner, orig_id, None, [question], kind="recipe_weight", subject=group_key(recipe.name))
            self.outbox.send_text(chat_id, question, key, reply_to)
            self.db.job_done(job["id"], {"kind": "recipe_needs_weight"})
            return
        try:
            change = recipes.change(self.memory, owner, recipe)
        except recipes.RecipeProblem as problem:
            self.outbox.send_text(chat_id, str(problem), key, reply_to)
            self.db.job_done(job["id"], {"kind": "recipe_problem"})
            return
        self._propose_memory(owner, orig_id, change, render.confirm_recipe(change), chat_id, key, reply_to)
        self.db.job_done(job["id"], {"kind": "recipe", "op": change["op"]})

    def _propose_memory(self, owner: int, incoming_id: int, change: dict, text: str, chat_id: int, key: str,
                        reply_to) -> None:
        confirm.propose(self.db, self.outbox, owner, incoming_id, "memory", text, chat_id, key, reply_to,
                        proposal=change)

    def _food_answer(self, owner: int, items, day: str, msg_day: str, corrected: bool = False, repeat_of=None,
                     interpretation=None, questions=(), notes=(), ambiguities=(), tips=()) -> "render.Reply":
        prm = self.config.algorithm
        message_summary = summarize([portion_from_item(it) for it in items], prm)
        day_summary = summarize([portion_from_item(it) for e in self.diary.entries_of_day(owner, day)
                                 for it in e.items], prm)
        title = render.day_label(day, msg_day) if day != msg_day else None
        mass_notes = () if corrected else tuple(it.mass_note for it in items if it.mass_note)
        return render.food_reply(message_summary, day_summary, corrected=corrected, repeat_of=repeat_of,
                                 interpretation=interpretation, questions=questions, day_title=title, notes=notes,
                                 ambiguities=ambiguities, mass_notes=mass_notes, tips=tips)

    async def process_total(self, job) -> None:
        """Итог дня: пересчёт всех сообщений дня (bot/day_total.py) и сообщение итога."""
        incoming = self.db.get_incoming(job["incoming_id"])
        payload = json.loads(job["payload"] or "{}")
        owner, day, trigger = incoming["user_id"], payload.get("date"), payload.get("trigger", "manual")
        chat_id = incoming["chat_id"]
        reply_to = incoming["message_id"] if incoming["message_id"] > 0 else None  # авто — без ответа
        try:
            self._record_call()
            result = await self.day_total.run(owner, day, trigger, incoming["id"])
        except ClaudeError as exc:
            self._on_error(job, exc, chat_id, reply_to)
            return
        self._clear_pause()
        key = f"result:{job['id']}"
        if result is None:
            if trigger != "auto":
                self.outbox.send_text(chat_id, f"За {day} записей нет — итог не нужен.", key, reply_to)
            self.db.job_done(job["id"], {"entries": 0})
            return
        for _ in range(result.lookups):
            self._record_call()
        self.outbox.send_rich(chat_id, result.reply, f"total:{result.total_id}", reply_to)
        self.db.job_done(job["id"], {"total_id": result.total_id})

    def _repeat_of(self, owner: int, day: str, sent_at: int, items) -> "str | None":
        """Время недавней записи с теми же продуктами и граммами (вероятный повтор) или None."""
        def signature(its):
            return sorted((group_key(it.name), round(it.grams or 0)) for it in its)

        mine = signature(items)
        for e in reversed(self.diary.entries_of_day(owner, day)):
            if 0 <= sent_at - e.eaten_at <= REPEAT_WINDOW and signature(e.items) == mine:
                return diary_time(e.eaten_at, self.config.timezone, day)
        return None

    def _photo(self, incoming) -> "tuple[bytes | None, int]":
        if incoming["kind"] != "photo" or not incoming["photo_path"]:
            return None, self.config.claude_timeout_text
        folder = self.config.accounts[incoming["user_id"]]
        data = paths.archive_path(folder, incoming["photo_path"], base=self.archive_base).read_bytes()
        return data, self.config.claude_timeout_photo

    def _original_incoming_id(self, incoming) -> int:
        """Для правки — id исходного сообщения (запись дневника привязана к нему)."""
        if not incoming["edit_date"]:
            return incoming["id"]
        row = self.db.conn.execute(
            "SELECT id FROM incoming WHERE chat_id = ? AND message_id = ? AND edit_date = 0",
            (incoming["chat_id"], incoming["message_id"])).fetchone()
        return row["id"] if row else incoming["id"]

    def _entry_being_edited(self, incoming):
        """Запись, которую исправляет правка сообщения (или None)."""
        if not incoming["edit_date"]:
            return None
        entry = self.diary.entry_by_incoming(incoming["user_id"], self._original_incoming_id(incoming))
        if entry is None or entry.status != "active":
            return None
        return entry

    def _on_error(self, job, exc: ClaudeError, chat_id: int, reply_to: int) -> None:
        kind = exc.kind
        if kind == "rate_limit":
            # Текст ошибки (очищенный от секретов) — в журнал: по нему видно, что именно написал Claude.
            log.warning("лимит Claude: %s (разобранное время сброса: %s)", exc.detail,
                        datetime.fromtimestamp(exc.reset_at, self.config.timezone).strftime("%d.%m %H:%M")
                        if exc.reset_at else "нет")
            # Время сброса — только подсказка: лимит проверяется пробой не реже, чем раз в PROBE_INTERVAL.
            # Ошибка в разборе времени стоит не больше 30 минут ожидания.
            reset_ok = exc.reset_at is not None and 0 < exc.reset_at - now() <= MAX_RESET_AHEAD
            until = min(exc.reset_at + 60, now() + PROBE_INTERVAL) if reset_ok else now() + PROBE_INTERVAL
            today = datetime.now(self.config.timezone).date().isoformat()
            text = MSG_RATE_LIMIT_AT.format(time=diary_time(exc.reset_at, self.config.timezone, today)) \
                if reset_ok else MSG_RATE_LIMIT
            self.db.job_retry(job["id"], until, kind, count_attempt=False)
            self._pause(until, kind, chat_id, text)
        elif kind in ("auth", "sandbox_violation"):
            log.critical("Claude: %s — нужна проверка человеком", exc)
            until = now() + HUMAN_PAUSE
            self.db.job_retry(job["id"], until, kind, count_attempt=False)
            self._pause(until, kind, chat_id, MSG_NEEDS_HUMAN)
        elif kind == "invalid_output" and job["attempts"] + 1 >= MAX_INVALID_ATTEMPTS:
            log.warning("задача %d: ответ не по схеме %d раз подряд, закрыта", job["id"], job["attempts"] + 1)
            self.db.job_failed(job["id"], kind)
            self.outbox.send_text(chat_id, MSG_FAILED, f"result:{job['id']}", reply_to)
        else:  # network, timeout, internal, invalid_output (ещё есть попытки)
            delay = backoff_delay(job["attempts"], SLOW)
            log.warning("задача %d: %s, повтор через %d с", job["id"], exc, delay)
            self.db.job_retry(job["id"], now() + delay, kind)
