"""Вопросы-подтверждения «Да / Нет»: изменение прошлого дня, памяти о продуктах, откат изменения памяти.

Правило пользователя: существующую память и прошлые записи бот меняет только после явного «да».
Предложение хранится в questions (action + proposal), ответ — кнопкой или текстом «да»/«нет».
Данные кнопки приходят из Telegram и не доверяются: строгий формат, вопрос должен принадлежать нажавшему.
"""
import json
import re
from typing import Optional

from bot import render
from bot.db import Database, now
from bot.outbox import Outbox

CONFIRM_YES = re.compile(r"^\s*(да|ага|угу|ок|окей|ok|верно|подтверждаю|записывай|давай|\+)\W*$", re.IGNORECASE)
CONFIRM_NO = re.compile(r"^\s*(нет|не надо|отмена|отменить|не записывай|-)\W*$", re.IGNORECASE)
CALLBACK_RE = re.compile(r"^c:(\d{1,12}):([yn])$")
SECOND_STAGE = "Подтвердите ещё раз"  # texts вопроса — второе подтверждение давнего дня
PENDING_WINDOW = 30 * 60  # «да» без реплая относится к предложению не старше 30 минут


def callback_data(question_id: int, answer: str) -> str:
    return f"c:{question_id}:{answer}"


def parse_callback(data: Optional[str]) -> "tuple[int, bool] | None":
    m = CALLBACK_RE.match(data or "")
    return (int(m.group(1)), m.group(2) == "y") if m else None


def buttons_of(action: str) -> tuple:
    return render.BUTTONS_TYPO if action == "label_typo" else render.BUTTONS_YES_NO


def propose(db: Database, outbox: Outbox, owner: int, incoming_id: int, action: str, text: str, chat_id: int,
            key: str, reply_to: Optional[int], proposal=None, stage: int = 1, **fields) -> int:
    """Сохраняет предложение и отправляет вопрос с кнопками. fields — target_date, target_entry_id,
    eaten_at, entry_incoming_id (для записей дневника). stage 2 — повторное подтверждение давнего дня
    (хранится в texts: схема базы не менялась)."""
    # Прежнее неподтверждённое предложение того же вида по этому же сообщению заменяется новым.
    db.conn.execute("UPDATE questions SET resolved_at = ? WHERE owner_id = ? AND incoming_id = ? AND action = ?"
                    " AND resolved_at IS NULL", (now(), owner, incoming_id, action))
    cols = {"owner_id": owner, "incoming_id": incoming_id, "texts": json.dumps([SECOND_STAGE if stage == 2 else "Подтвердите изменение"]),
            "created_at": now(), "action": action, "outbox_key": key,
            "proposal": json.dumps(proposal, ensure_ascii=False) if proposal is not None else None, **fields}
    qid = db.conn.execute(f"INSERT INTO questions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                          tuple(cols.values())).lastrowid
    outbox.send_text(chat_id, text, key, reply_to,
                     buttons=[(label, callback_data(qid, code)) for label, code in buttons_of(action)])
    return qid


def open_question(db: Database, owner: int, question_id: int):
    return db.conn.execute("SELECT * FROM questions WHERE id = ? AND owner_id = ? AND action IS NOT NULL"
                           " AND resolved_at IS NULL", (question_id, owner)).fetchone()


def close(db: Database, outbox: Outbox, question, yes: bool, chat_id: int) -> None:
    """Закрыть вопрос и убрать у его сообщения кнопки (дописав ответ)."""
    db.conn.execute("UPDATE questions SET resolved_at = ? WHERE id = ?", (now(), question["id"]))
    sent = db.outbox_by_key(question["outbox_key"]) if question["outbox_key"] else None
    if sent is not None:
        text = json.loads(sent["payload"]).get("text") or ""
        label = dict((code, label) for label, code in buttons_of(question["action"]))["y" if yes else "n"]
        outbox.edit_text(chat_id, question["outbox_key"], render.with_answer(text, label),
                         f"answered:{question['id']}")
