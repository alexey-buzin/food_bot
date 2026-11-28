"""Приём сообщений: сразу сохранить в SQLite вместе с задачей на оценку.

Подтверждения «принято» нет (решение пользователя 2026-09-23): первым ответом
приходит сам расчёт — это достаточно быстро.

Обработчики не ходят в сеть: только запись в базу. Сообщения обрабатываются
последовательно (handle_as_tasks=False), поэтому Telegram считает обновление
полученным только после того, как оно записано. Если запись не удалась, бот
завершается (StorageFailure), и после перезапуска Telegram пришлёт то же
сообщение снова — оно не теряется.

Подсчёт калорий — в воркере (bot/worker.py). Команды обрабатываются здесь же:
они только читают или меняют базу (без сети), ответ — через outbox.
"""
import logging
import re
import sqlite3
from datetime import date

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from bot import confirm, render
from bot import weight as body_weight
from bot.config import Config
from bot.days import diary_date, local_time
from bot.db import Database, now
from bot.diary import Diary
from bot.memory import Memory
from bot.nutrition import portion_from_item, summarize
from bot.outbox import Outbox
from bot.personal import Personal
from bot.photos import MAX_PHOTO_BYTES
from bot.weight import Weights

log = logging.getLogger("intake")

HELP = (
    "Я веду дневник калорий и белка.\n\n"
    "Как это работает\n"
    "• Пишете, что съели, с примерным количеством («гречка 150 г, котлета»). Я сразу отвечаю расчётом: "
    "калории, белок и доверительный интервал.\n"
    "• Калорийность, которую вы указали («творог 200 г, 121 ккал/100 г»), я запоминаю: в следующий раз её можно "
    "не писать. Если укажете другую, я использую новую.\n"
    "• Уточнить или исправить запись: ответьте на неё реплаем («было 200 г», «345 ккал/100г») или "
    "отредактируйте сообщение.\n"
    "• Забыли записать вчера? Напишите «вчера …»: я спрошу подтверждение кнопками. Запись попала не в тот день — "
    "ответьте на неё «это было вчера». Изменения памяти и прошлых дней — только после вашего «Да».\n"
    "• День заканчивается в 04:00. В 05:00 я сам подвожу итог прошлого дня.\n"
    "• Мои вопросы можно игнорировать: без ответа записи остаются по моим оценкам, память не меняется, "
    "ничего не ломается.\n"
    "• Вес тела: «вес 82,4» (можно «вчера вес 83», «вес 6 ноября 83»). Запишу и сравню "
    "со средним за 7 прошлых дней.\n\n"
    "Команды\n"
    "/today — итоги за сегодня\n"
    "/undo — удалить последнюю запись; реплаем — конкретную; откатить изменение памяти"
)
# Команды для меню Telegram (латиница — требование Telegram, описания — по-русски).
COMMANDS = [("today", "Итоги за сегодня"), ("total", "Итог дня (пересчёт)"), ("undo", "Удалить последнюю запись"),
            ("memory", "Память о продуктах")]
AS_PHOTO = "Пришлите изображение как фото (со сжатием), а не файлом."
TOO_BIG = "Фото слишком большое."

# Задача для Claude: оценка калорий, белка и углеводов (bot/worker.py).
JOB_TYPE = "estimate"


class StorageFailure(BaseException):
    """Не удалось сохранить входящее. BaseException — чтобы aiogram не проглотил ошибку."""


def local_date(message: Message, config: Config) -> str:
    """День дневника по времени ОТПРАВКИ (граница дня — config.day_start_hour)."""
    return diary_date(message.date, config.timezone, config.day_start_hour)


def store(db: Database, message: Message, config: Config, kind: str, job_type: "str | None" = None,
          job_payload: "dict | None" = None, **extra) -> "int | None":
    try:
        return db.add_incoming(
            job_type=job_type,
            job_payload=job_payload,
            chat_id=message.chat.id,
            message_id=message.message_id,
            edit_date=edit_ts(message),
            user_id=message.from_user.id,
            sent_at=int(message.date.timestamp()),
            local_date=local_date(message, config),
            kind=kind,
            media_group_id=message.media_group_id,
            reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
            **extra,
        )
    except sqlite3.Error as exc:
        log.critical("не удалось сохранить входящее: %s", type(exc).__name__)
        raise StorageFailure() from exc


def edit_ts(message: Message) -> int:
    """Время правки (unix) или 0 для исходного сообщения. В aiogram edit_date — число или datetime."""
    value = message.edit_date
    if not value:
        return 0
    return value if isinstance(value, int) else int(value.timestamp())


def key(message: Message, suffix: str) -> str:
    edit = edit_ts(message)
    return f"{suffix}:{message.chat.id}:{message.message_id}:{edit}"


async def on_help(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    store(db, message, config, "command", text=message.text)
    outbox.send_text(message.chat.id, HELP, key(message, "help"))


def _day_summary(db: Database, config: Config, owner: int, day: str):
    entries = Diary(db).entries_of_day(owner, day)
    return summarize([portion_from_item(it) for e in entries for it in e.items], config.algorithm)


async def on_today(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    store(db, message, config, "command", text=message.text)
    owner = message.from_user.id
    day = diary_date(now(), config.timezone, config.day_start_hour)
    reply = render.today_reply(day, _day_summary(db, config, owner, day))
    if reply is None:
        outbox.send_text(message.chat.id, f"{day}: записей пока нет.", key(message, "today"))
    else:
        outbox.send_rich(message.chat.id, reply, key(message, "today"))


async def on_undo(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    if store(db, message, config, "command", text=message.text) is None:
        return  # повторная доставка той же команды — второй раз не удаляем
    owner = message.from_user.id
    diary = Diary(db)
    undo_incoming = db.conn.execute("SELECT id FROM incoming WHERE chat_id = ? AND message_id = ? AND edit_date = 0",
                                    (message.chat.id, message.message_id)).fetchone()["id"]
    memory = Memory(db)
    if message.reply_to_message is not None:
        # Ответ на сообщение об изменении памяти — откат этого изменения (с подтверждением).
        replied_key = db.outbox_key_for_reply(message.chat.id, message.reply_to_message.message_id)
        change = memory.change_by_outbox_key(owner, replied_key) if replied_key else None
        if change is not None:
            _propose_memory_undo(db, outbox, config, message, undo_incoming, change)
            return
        # Ответ на сообщение (бота с расчётом или своё о еде) — удаляется именно эта запись.
        incoming_id = db.incoming_for_reply(message.chat.id, message.reply_to_message.message_id)
        weights = Weights(db)
        w = weights.by_outbox_key(owner, replied_key) or weights.by_incoming(owner, incoming_id)
        if w is not None:
            _undo_weight(db, outbox, message, w)
            return
        entry = diary.entry_by_incoming(owner, incoming_id) if incoming_id else None
        if entry is None:
            outbox.send_text(message.chat.id, "К этому сообщению не относится ни одна запись.", key(message, "undo"))
            return
        if entry.status != "active":
            outbox.send_text(message.chat.id, "Эта запись уже удалена.", key(message, "undo"))
            return
    else:
        entry = diary.last_active_entry(owner)
        change = memory.last_change(owner)
        entry_at = db.conn.execute("SELECT created_at FROM entries WHERE id = ?",
                                   (entry.id,)).fetchone()[0] if entry else 0
        w = Weights(db).last_active(owner)
        change_at = change["created_at"] if change is not None and not memory.undoable(change) else 0
        if w is not None and w["created_at"] >= max(entry_at, change_at):
            _undo_weight(db, outbox, message, w)     # последнее действие — запись веса
            return
        if change is not None and not memory.undoable(change):
            if change["created_at"] >= entry_at:
                # Последнее действие — изменение памяти: откат только после «да».
                _propose_memory_undo(db, outbox, config, message, undo_incoming, change)
                return
    if entry is None:
        outbox.send_text(message.chat.id, "Удалять нечего: записей нет.", key(message, "undo"))
        return
    diary.delete_entry(owner, entry.id)
    names = ", ".join(it.name for it in entry.items)
    day = render.totals_line(_day_summary(db, config, owner, entry.local_date))
    outbox.send_text(message.chat.id, f"Удалена запись ({entry.local_date}): {names}\nЗа этот день теперь: {day}",
                     key(message, "undo"))


def _undo_weight(db: Database, outbox: Outbox, message: Message, w) -> None:
    Weights(db).delete(message.from_user.id, w["id"])
    outbox.send_text(message.chat.id, f"Удалена запись веса ({w['local_date']}): {body_weight.fmt(w['kg'])} кг",
                     key(message, "undo"))


def _propose_memory_undo(db: Database, outbox: Outbox, config: Config, message: Message, incoming_id: int,
                         change) -> None:
    memory = Memory(db)
    problem = memory.undoable(change)
    if problem:
        outbox.send_text(message.chat.id, problem, key(message, "undo"))
        return
    current, before = memory.preview_undo(message.from_user.id, change)
    when = local_time(change["created_at"], config.timezone, "%d.%m %H:%M")
    if change["kind"] in ("default", "forget_default", "tableware"):
        text = render.confirm_personal_undo(when, change["kind"], current, before, _tableware_titles(config))
    else:
        text = render.confirm_memory_undo(when, current, before)
    confirm.propose(db, outbox, message.from_user.id, incoming_id, "memory_undo", text, message.chat.id,
                    key(message, "undo"), message.message_id, proposal={"change_id": change["id"]})


def _tableware_titles(config: Config) -> dict:
    """ref_id посуды → (название, единица) из reference_mass.ini."""
    if config.mass is None:
        return {}
    titles = {f"support:{k}": (n, "см") for k, (_, n) in config.mass.supports.items()}
    titles.update({f"vessel:{k}": (n, "мл") for k, (_, n) in config.mass.vessels.items()})
    return titles


def _tableware_lines(config: Config, rows) -> list:
    titles, out = _tableware_titles(config), []
    for r in rows:
        name, unit = titles.get(r["ref_id"], (r["ref_id"], ""))
        kind, _, ref = r["ref_id"].partition(":")
        table = (config.mass.supports if kind == "support" else config.mass.vessels) if config.mass else {}
        out.append({"title": name, "unit": unit, "value": r["value"], "standard": table.get(ref, (r["value"],))[0]})
    return out


async def on_memory(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    store(db, message, config, "command", text=message.text)
    query = ((message.text or "").split(maxsplit=1)[1:] or [""])[0].strip()
    memory = Memory(db)
    owner = message.from_user.id
    numbered = memory.search(owner, query) if query else list(enumerate(memory.all(owner), 1))
    personal = Personal(db)
    defaults = personal.matching_defaults(owner, query) if query else personal.active_defaults(owner)
    tableware = [] if query else _tableware_lines(config, personal.tableware_rows(owner))
    outbox.send_text(message.chat.id, render.memory_reply(numbered, query or None, defaults, tableware),
                     key(message, "memory"))


PRESS_ACCEPTED = "Принято"
PRESS_PENDING = "Уже принято — обрабатываю"


async def on_button(callback: CallbackQuery, db: Database, outbox: Outbox, config: Config,
                    press_now=None) -> None:
    """Кнопка «Да» / «Нет» под вопросом-подтверждением. Нажатие сохраняется задачей (переживает сбой) и сразу
    применяется (press_now = Worker.press_now: Claude не нужен); не вышло — его возьмёт воркер, кнопки первыми."""
    parsed = confirm.parse_callback(callback.data)
    owner = callback.from_user.id
    question = confirm.open_question(db, owner, parsed[0]) if parsed else None
    if question is None or callback.message is None:
        await outbox.answer_callback(callback.id, "Уже обработано")
        return
    if db.confirm_pending(question["id"]):
        # Повторное нажатие, пока первое ждёт очереди: вторая задача только устарела бы.
        await outbox.answer_callback(callback.id, PRESS_PENDING)
        return
    ts = now()
    try:
        incoming_id = db.add_incoming(
            job_type="confirm", job_payload={"question_id": question["id"], "yes": parsed[1]},
            chat_id=callback.message.chat.id, message_id=callback.message.message_id, edit_date=ts,
            user_id=owner, sent_at=ts, local_date=diary_date(ts, config.timezone, config.day_start_hour),
            kind="command", text=f"[кнопка] {'Да' if parsed[1] else 'Нет'}")
    except sqlite3.Error as exc:
        log.critical("не удалось сохранить нажатие кнопки: %s", type(exc).__name__)
        raise StorageFailure() from exc
    await outbox.answer_callback(callback.id, PRESS_ACCEPTED)   # видно сразу, даже если бот занят фото
    if press_now is not None and incoming_id is not None:
        press_now(incoming_id)


async def on_photo(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    photo = message.photo[-1]  # самый большой размер
    if (photo.file_size or 0) > MAX_PHOTO_BYTES:
        outbox.send_text(message.chat.id, TOO_BIG, key(message, "big"), reply_to=message.message_id)
        return
    store(db, message, config, "photo", JOB_TYPE, text=message.caption,
          photo_file_id=photo.file_id, photo_status="pending")


async def on_total(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    """/total [ГГГГ-ММ-ДД] — итог дня: задача в общую очередь (пересчёт через Claude)."""
    today = diary_date(now(), config.timezone, config.day_start_hour)
    arg = ((message.text or "").split(maxsplit=1)[1:] or [""])[0].strip()
    day = arg or today
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day > today:
        outbox.send_text(message.chat.id, "Формат: /total или /total ГГГГ-ММ-ДД (не позже сегодняшнего дня).",
                         key(message, "total"))
        return
    store(db, message, config, "command", "day_total", text=message.text,
          job_payload={"date": day, "trigger": "manual"})


async def on_text(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    replied = message.reply_to_message
    if replied is not None:
        total = db.total_for_reply(message.chat.id, replied.message_id)
        if total is not None:
            # Ответ на итог дня — уточнение к тому дню, а не новая еда.
            incoming_id = store(db, message, config, "text", "day_total", text=message.text,
                                job_payload={"date": total["local_date"], "trigger": "clarification"})
            if incoming_id is not None:
                db.conn.execute(
                    "INSERT INTO day_clarifications (owner_id, local_date, text, incoming_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (message.from_user.id, total["local_date"], message.text[:2000], incoming_id, now()))
            return
    parsed = body_weight.parse(message.text)
    if parsed is not None:
        on_weight(message, db, outbox, config, parsed)
        return
    store(db, message, config, "text", JOB_TYPE, text=message.text)


def _original_id(db: Database, message: Message) -> "int | None":
    row = db.conn.execute("SELECT id FROM incoming WHERE chat_id = ? AND message_id = ? AND edit_date = 0",
                          (message.chat.id, message.message_id)).fetchone()
    return row["id"] if row else None


def on_weight(message: Message, db: Database, outbox: Outbox, config: Config,
              parsed: "body_weight.Parsed | None") -> None:
    """Вес тела — без Claude: сразу запись и ответ. parsed None — правка, после которой веса в тексте нет.
    Изменение не сегодняшнего дня — только после «Да» (как у еды)."""
    incoming_id = store(db, message, config, "text", text=message.text)
    if incoming_id is None:
        return  # повторная доставка
    owner, chat = message.from_user.id, message.chat.id
    orig_id = _original_id(db, message) or incoming_id
    weights = Weights(db)
    existing = weights.by_incoming(owner, orig_id)
    now_day = diary_date(edit_ts(message) or int(message.date.timestamp()), config.timezone, config.day_start_hour)
    reply_key = key(message, "weight")
    if parsed is None:
        op, day = {"op": "delete", "weight_id": existing["id"]}, existing["local_date"]
    else:
        day = body_weight.resolve_day(parsed, local_date(message, config))
        if day is None:
            outbox.send_text(chat, "Не понял день: вес можно записать за сегодня или прошедший день, не раньше "
                                   "года назад. Напишите, например, «вес 6 ноября 84,7».", reply_key,
                             reply_to=message.message_id)
            return
        if existing is not None and existing["local_date"] == day:
            op = {"op": "update", "weight_id": existing["id"], "kg": parsed.kg}
        else:
            op = {"op": "add", "kg": parsed.kg, "day": day, "measured_at": int(message.date.timestamp()),
                  "replace_id": existing["id"] if existing is not None else None}
    notes = []
    entry = Diary(db).entry_by_incoming(owner, orig_id) if edit_ts(message) else None
    if entry is not None and entry.status == "active":
        # Сообщение о еде исправлено на вес: запись еды из него удаляется.
        Diary(db).delete_entry(owner, entry.id, cause_incoming_id=incoming_id)
        notes.append("Запись еды из этого сообщения удалена.")
    old_day = existing["local_date"] if existing is not None else day
    if day != now_day or old_day != now_day:
        label = render.day_label(day if day != now_day else old_day, now_day)
        confirm.propose(db, outbox, owner, orig_id, "weight",
                        "\n".join(notes + [body_weight.confirm_text(op, label, existing["kg"] if existing else None)]),
                        chat, reply_key, message.message_id, proposal=op, target_date=day)
        return
    wid = weights.apply(owner, op, orig_id, reply_key)
    if wid is None:
        text = "После правки в сообщении нет веса — запись веса удалена."
    else:
        text = weights.result_text(owner, wid, corrected=op["op"] == "update")
    outbox.send_text(chat, "\n".join(notes + [text]), reply_key, reply_to=message.message_id)


async def on_recipe(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    """/recipe — ваше блюдо в память (скрытая команда: нет в меню и приветствии; так же работает словами
    «запомни плов: …»). Разбор — в worker, изменение памяти — только после «Да»."""
    store(db, message, config, "text", JOB_TYPE, text=message.text, job_payload={"recipe": True})


async def on_unknown_command(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    """Команды, которой нет (например, старая /memory_del): подсказка, в Claude не отправляется."""
    store(db, message, config, "command", text=message.text)
    outbox.send_text(message.chat.id, "Такой команды нет.\n\n" + HELP, key(message, "unknown"))


async def on_edit(message: Message, db: Database, outbox: Outbox, config: Config) -> None:
    kind = "photo" if message.photo else "text"
    if kind == "text":
        parsed = body_weight.parse(message.text)
        was_weight = Weights(db).by_incoming(message.from_user.id, _original_id(db, message)) is not None
        if parsed is not None or was_weight:
            on_weight(message, db, outbox, config, parsed)
            return
    store(db, message, config, kind, JOB_TYPE, text=message.text or message.caption)


async def on_document(message: Message, outbox: Outbox) -> None:
    outbox.send_text(message.chat.id, AS_PHOTO, key(message, "doc"), reply_to=message.message_id)


async def on_other(message: Message, outbox: Outbox) -> None:
    outbox.send_text(message.chat.id, HELP, key(message, "other"))


def make_router() -> Router:
    """Новый роутер на каждый Dispatcher (aiogram не позволяет подключить роутер дважды)."""
    router = Router(name="intake")
    router.message.register(on_help, CommandStart())
    router.message.register(on_today, Command("today"))
    router.message.register(on_total, Command("total"))
    router.message.register(on_undo, Command("undo"))
    router.message.register(on_memory, Command("memory"))
    router.message.register(on_recipe, Command("recipe"))
    router.callback_query.register(on_button)
    router.message.register(on_photo, F.photo)
    router.message.register(on_unknown_command, F.text.regexp(r"^/[A-Za-z_]"))
    router.message.register(on_text, F.text)
    router.edited_message.register(on_edit, F.text | F.caption)
    router.message.register(on_document, F.document)
    router.message.register(on_other)
    return router
