"""SQLite: схема, миграции и операции с очередями.

Одно соединение на процесс, все операции короткие и выполняются прямо в цикле
asyncio. WAL + synchronous=FULL: подтверждённая транзакция переживает
выключение питания.

Схема: v1–v2 — механика надёжности (входящие, исходящие, задачи Claude),
v3 — дневник (записи о еде, история версий, очередь пересборки архива).
Операции с дневником — в bot/diary.py (с обязательным владельцем).
"""
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

SCHEMA_V1 = """
CREATE TABLE incoming (
    id                  INTEGER PRIMARY KEY,
    chat_id             INTEGER NOT NULL,
    message_id          INTEGER NOT NULL,
    edit_date           INTEGER NOT NULL DEFAULT 0,  -- 0 для исходного сообщения
    user_id             INTEGER NOT NULL,
    sent_at             INTEGER NOT NULL,            -- время отправки по Telegram, unix
    local_date          TEXT    NOT NULL,            -- день дневника ГГГГ-ММ-ДД (пояс и граница дня из config.ini)
    kind                TEXT    NOT NULL CHECK (kind IN ('text', 'photo', 'command')),
    text                TEXT,
    photo_file_id       TEXT,
    photo_path          TEXT,                        -- внутри папки архива аккаунта, после скачивания
    photo_status        TEXT CHECK (photo_status IN ('pending', 'done', 'failed')),
    photo_attempts      INTEGER NOT NULL DEFAULT 0,
    photo_next_at       INTEGER NOT NULL DEFAULT 0,
    media_group_id      TEXT,
    reply_to_message_id INTEGER,
    received_at         INTEGER NOT NULL,
    UNIQUE (chat_id, message_id, edit_date)
);

CREATE TABLE outbox (
    id              INTEGER PRIMARY KEY,
    chat_id         INTEGER NOT NULL,
    method          TEXT    NOT NULL CHECK (method IN ('sendMessage', 'setMessageReaction')),
    payload         TEXT    NOT NULL,               -- JSON с параметрами метода
    dedup_key       TEXT    NOT NULL UNIQUE,
    status          TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL,
    last_error      TEXT,
    sent_message_id INTEGER,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);
CREATE INDEX outbox_due ON outbox (status, next_attempt_at);

CREATE TABLE state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Задачи для Claude. Тип задачи проверяется в коде (этап 3 добавит новые типы
# без миграции CHECK, которую SQLite не умеет менять на месте).
SCHEMA_V2 = """
CREATE TABLE jobs (
    id              INTEGER PRIMARY KEY,
    incoming_id     INTEGER NOT NULL REFERENCES incoming (id),
    type            TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL,
    locked_at       INTEGER,
    last_error      TEXT,
    result          TEXT,                            -- JSON ответа Claude
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    UNIQUE (incoming_id, type)
);
CREATE INDEX jobs_due ON jobs (status, next_attempt_at);

-- Время каждого вызова Claude: для лимита «не больше N в час», переживает перезапуск.
CREATE TABLE claude_calls (
    ts INTEGER NOT NULL
);
CREATE INDEX claude_calls_ts ON claude_calls (ts);
"""

# Дневник (этап 2). У каждой записи есть владелец (owner_id = user_id аккаунта):
# дневники аккаунтов полностью раздельны. Физически ничего не удаляется —
# удаление и исправление создают новую версию в entry_revisions.
SCHEMA_V3 = """
CREATE TABLE entries (
    id          INTEGER PRIMARY KEY,
    owner_id    INTEGER NOT NULL,
    incoming_id INTEGER REFERENCES incoming (id),     -- сообщение, из которого создана запись
    local_date  TEXT    NOT NULL,                     -- день дневника (граница — day_start_hour)
    eaten_at    INTEGER NOT NULL,                     -- время отправки сообщения, unix
    status      TEXT    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    version     INTEGER NOT NULL DEFAULT 1,
    note        TEXT,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX entries_owner_date ON entries (owner_id, local_date);

CREATE TABLE entry_items (
    id              INTEGER PRIMARY KEY,
    entry_id        INTEGER NOT NULL REFERENCES entries (id),
    pos             INTEGER NOT NULL,
    name            TEXT    NOT NULL,
    grams           REAL CHECK (grams IS NULL OR grams > 0),
    grams_estimated INTEGER NOT NULL DEFAULT 0 CHECK (grams_estimated IN (0, 1)),
    kcal            REAL    NOT NULL CHECK (kcal >= 0),
    protein_g       REAL    NOT NULL CHECK (protein_g >= 0),
    fat_g           REAL    NOT NULL CHECK (fat_g >= 0),
    carbs_g         REAL    NOT NULL CHECK (carbs_g >= 0),
    UNIQUE (entry_id, pos)
);

CREATE TABLE entry_revisions (
    id                INTEGER PRIMARY KEY,
    entry_id          INTEGER NOT NULL REFERENCES entries (id),
    version           INTEGER NOT NULL,
    action            TEXT    NOT NULL CHECK (action IN ('created', 'corrected', 'deleted', 'restored')),
    local_date        TEXT    NOT NULL,
    items_json        TEXT    NOT NULL,               -- снимок продуктов в этой версии
    cause_incoming_id INTEGER REFERENCES incoming (id),
    created_at        INTEGER NOT NULL,
    UNIQUE (entry_id, version)
);

-- Дни, архив которых нужно пересобрать.
CREATE TABLE archive_dirty (
    owner_id   INTEGER NOT NULL,
    local_date TEXT    NOT NULL,
    PRIMARY KEY (owner_id, local_date)
);
"""

# Этап 3: исходные данные расчёта у каждого продукта записи (итоги и ДИ всегда
# пересчитываются кодом из них), память о продуктах и кэш поиска в интернете.
SCHEMA_V4 = """
ALTER TABLE entry_items ADD COLUMN brand TEXT;
ALTER TABLE entry_items ADD COLUMN mass_how TEXT;
ALTER TABLE entry_items ADD COLUMN mass_basis TEXT;
ALTER TABLE entry_items ADD COLUMN cooking_method TEXT;
ALTER TABLE entry_items ADD COLUMN food_group TEXT;
ALTER TABLE entry_items ADD COLUMN per100_kcal REAL;
ALTER TABLE entry_items ADD COLUMN per100_protein REAL;
ALTER TABLE entry_items ADD COLUMN per100_fat REAL;
ALTER TABLE entry_items ADD COLUMN per100_carbs REAL;
ALTER TABLE entry_items ADD COLUMN nutrition_basis TEXT;
ALTER TABLE entry_items ADD COLUMN nutrition_source TEXT;
ALTER TABLE entry_items ADD COLUMN product_type TEXT;
ALTER TABLE entry_items ADD COLUMN cv_content REAL;
ALTER TABLE entry_items ADD COLUMN product_id INTEGER;

CREATE TABLE products (
    id              INTEGER PRIMARY KEY,
    owner_id        INTEGER NOT NULL,
    norm_key        TEXT    NOT NULL,               -- нормализованные «название + бренд»
    name            TEXT    NOT NULL,
    brand           TEXT,
    per100_kcal     REAL    NOT NULL CHECK (per100_kcal >= 0),
    per100_protein  REAL    NOT NULL CHECK (per100_protein >= 0),
    per100_fat      REAL    NOT NULL CHECK (per100_fat >= 0),
    per100_carbs    REAL    NOT NULL CHECK (per100_carbs >= 0),
    basis           TEXT    NOT NULL CHECK (basis IN ('raw', 'as_eaten')),
    source          TEXT    NOT NULL CHECK (source IN ('label', 'web')),
    product_type    TEXT    NOT NULL,
    source_domain   TEXT,
    uses            INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    UNIQUE (owner_id, norm_key)
);

-- Кэш запросов поиска: удачные ведут в products, неудачные не повторяются 30 дней.
CREATE TABLE lookups (
    owner_id   INTEGER NOT NULL,
    query_key  TEXT    NOT NULL,
    found      INTEGER NOT NULL CHECK (found IN (0, 1)),
    product_id INTEGER REFERENCES products (id),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (owner_id, query_key)
);
"""

# Итог дня: параметры задачи (день, способ запуска), сами итоги и уточнения пользователя.
SCHEMA_V5 = """
ALTER TABLE jobs ADD COLUMN payload TEXT;

CREATE TABLE day_totals (
    id             INTEGER PRIMARY KEY,
    owner_id       INTEGER NOT NULL,
    local_date     TEXT    NOT NULL,
    created_at     INTEGER NOT NULL,
    trigger        TEXT    NOT NULL CHECK (trigger IN ('manual', 'auto', 'clarification')),
    before_kcal    REAL,
    before_protein REAL,
    after_kcal     REAL    NOT NULL,
    after_protein  REAL    NOT NULL,
    report         TEXT    NOT NULL,                  -- JSON: строки таблицы, ДИ, цели — для архива
    questions      TEXT    NOT NULL                   -- JSON: список вопросов
);
CREATE INDEX day_totals_owner_date ON day_totals (owner_id, local_date);

CREATE TABLE day_clarifications (
    id          INTEGER PRIMARY KEY,
    owner_id    INTEGER NOT NULL,
    local_date  TEXT    NOT NULL,
    text        TEXT    NOT NULL,
    incoming_id INTEGER REFERENCES incoming (id),
    created_at  INTEGER NOT NULL
);
CREATE INDEX day_clarifications_owner_date ON day_clarifications (owner_id, local_date);
"""

# Вопросы бота по сообщениям о еде: неполное сообщение (нет названия/количества, фото без подписи)
# или возможная опечатка в записи. Ответ — реплаем или по контексту — склеивается с исходным.
SCHEMA_V6 = """
CREATE TABLE questions (
    id          INTEGER PRIMARY KEY,
    owner_id    INTEGER NOT NULL,
    incoming_id INTEGER NOT NULL REFERENCES incoming (id),  -- исходное сообщение, о котором вопрос
    entry_id    INTEGER REFERENCES entries (id),            -- запись (для вопроса об опечатке), иначе NULL
    texts       TEXT    NOT NULL,                           -- JSON: список вопросов
    created_at  INTEGER NOT NULL,
    resolved_at INTEGER
);
CREATE INDEX questions_owner_open ON questions (owner_id, resolved_at);
"""

# Расход каждого вызова Claude (для выбора модели и экономии лимита); в боте не показывается.
SCHEMA_V7 = """
CREATE TABLE claude_usage (
    id                    INTEGER PRIMARY KEY,
    ts                    INTEGER NOT NULL,
    purpose               TEXT    NOT NULL,          -- estimate | day_total | lookup | selfcheck
    model                 TEXT,
    ok                    INTEGER NOT NULL,
    input_tokens          INTEGER,
    output_tokens         INTEGER,
    cache_read_tokens     INTEGER,
    cache_creation_tokens INTEGER,
    cost_usd              REAL,                      -- оценка Claude Code (для подписки — ориентир доли лимита)
    duration_ms           INTEGER,
    num_turns             INTEGER,
    images                INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX claude_usage_ts ON claude_usage (ts);
"""

# Изменение прошлого дня — только после явного подтверждения (решение пользователя):
# вопрос хранит предложенное действие; «да» применяет его без запроса к Claude.
SCHEMA_V8 = """
-- Предложение изменить прошлый день (ждёт подтверждения «да»):
-- action — create | correct (NULL — обычный вопрос), target_date — меняемый день дневника,
-- target_entry_id — для correct, proposal — JSON продуктов, eaten_at и entry_incoming_id — для create.
-- (Комментарии не в строках ALTER: SQLite дописал бы их в текст CREATE TABLE.)
ALTER TABLE questions ADD COLUMN action TEXT;
ALTER TABLE questions ADD COLUMN target_date TEXT;
ALTER TABLE questions ADD COLUMN target_entry_id INTEGER;
ALTER TABLE questions ADD COLUMN proposal TEXT;
ALTER TABLE questions ADD COLUMN eaten_at INTEGER;
ALTER TABLE questions ADD COLUMN entry_incoming_id INTEGER
"""

# Память: полное название и основной вариант, история изменений (для /undo), кнопки у вопросов,
# правка отправленных сообщений (снять кнопки после ответа).
SCHEMA_V9 = """
ALTER TABLE products ADD COLUMN full_name TEXT;
ALTER TABLE products ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0;
ALTER TABLE questions ADD COLUMN outbox_key TEXT;

-- Изменения памяти, подтверждённые человеком: before/after — JSON-списки полных строк затронутых
-- продуктов (before без строки — продукта не было). undone_at — изменение откатили.
CREATE TABLE memory_changes (
    id          INTEGER PRIMARY KEY,
    owner_id    INTEGER NOT NULL,
    product_id  INTEGER NOT NULL,
    kind        TEXT    NOT NULL CHECK (kind IN ('update', 'add', 'delete', 'undo')),
    before      TEXT    NOT NULL,
    after       TEXT    NOT NULL,
    created_at  INTEGER NOT NULL,
    outbox_key  TEXT,
    question_id INTEGER,
    undone_at   INTEGER
);
CREATE INDEX memory_changes_owner ON memory_changes (owner_id, created_at);

-- Очередь исходящих пересоздаётся: добавлен метод editMessageText.
CREATE TABLE outbox_new (
    id              INTEGER PRIMARY KEY,
    chat_id         INTEGER NOT NULL,
    method          TEXT    NOT NULL CHECK (method IN ('sendMessage', 'setMessageReaction', 'editMessageText')),
    payload         TEXT    NOT NULL,
    dedup_key       TEXT    NOT NULL UNIQUE,
    status          TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL,
    last_error      TEXT,
    sent_message_id INTEGER,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);
INSERT INTO outbox_new SELECT id, chat_id, method, payload, dedup_key, status, attempts, next_attempt_at,
    last_error, sent_message_id, created_at, updated_at FROM outbox;
DROP TABLE outbox;
ALTER TABLE outbox_new RENAME TO outbox;
CREATE INDEX outbox_due ON outbox (status, next_attempt_at)
"""

# Какие числа состава назвал сам человек: JSON-список из kcal/protein/fat/carbs.
# NULL — неизвестно (старые записи): считаются названными человеком (осторожно — без тихих замен).
SCHEMA_V10 = """
ALTER TABLE products ADD COLUMN given TEXT
"""

# Как оценена масса по фото (bot/mass.py): разброс массы (доля), способ и пояснение для ответа.
# NULL — масса названа человеком или оценена без второго вызова (прежние правила).
SCHEMA_V11 = """
ALTER TABLE entry_items ADD COLUMN mass_cv REAL;
ALTER TABLE entry_items ADD COLUMN mass_method TEXT;
ALTER TABLE entry_items ADD COLUMN mass_note TEXT
"""

# Скрытый жир (bot/fats.py): у продукта — id способа приготовления или заправки и количество ложек или порций.
# Сама строка жира лежит в entry_items отдельной записью с mass_method = 'fat'.
SCHEMA_V12 = """
ALTER TABLE entry_items ADD COLUMN fat_id TEXT;
ALTER TABLE entry_items ADD COLUMN fat_count REAL
"""

# Один полезный вопрос (bot/questions.py): у продукта — что Claude отметил как существенное и не названное
# (JSON-список id); у вопроса — какой это вопрос и про какой продукт (чтобы не повторять его в тот же день).
SCHEMA_V13 = """
ALTER TABLE entry_items ADD COLUMN unknowns TEXT;
ALTER TABLE questions ADD COLUMN question_kind TEXT;
ALTER TABLE questions ADD COLUMN subject TEXT
"""

# Ваши блюда (bot/recipe.py): рецепт продукта памяти — JSON с ингредиентами и весом готового блюда.
# NULL — обычный продукт (этикетка, интернет, изменение словами).
SCHEMA_V14 = """
ALTER TABLE products ADD COLUMN recipe TEXT
"""

# Личный слой, части 2–3 (bot/personal.py).
# answer_log — ваши ответы на полезные вопросы (после 3 одинаковых бот предлагает запомнить умолчание);
# defaults — умолчания (active) и отказы запоминать (declined — больше не предлагать);
# tableware — ваша посуда: размер опоры (см) или объём посуды (мл) вместо стандартных из reference_mass.ini.
# memory_changes пересоздаётся: изменения умолчаний и посуды тоже подтверждаются и откатываются (/undo),
# у них product_id пуст, before/after — строки своей таблицы.
SCHEMA_V15 = """
CREATE TABLE answer_log (
    id            INTEGER PRIMARY KEY,
    owner_id      INTEGER NOT NULL,
    question_kind TEXT    NOT NULL,
    subject       TEXT    NOT NULL,
    answer        TEXT    NOT NULL,
    created_at    INTEGER NOT NULL
);
CREATE INDEX answer_log_owner ON answer_log (owner_id, question_kind, subject);
CREATE TABLE defaults (
    id            INTEGER PRIMARY KEY,
    owner_id      INTEGER NOT NULL,
    question_kind TEXT    NOT NULL,
    subject       TEXT    NOT NULL,
    subject_name  TEXT    NOT NULL,
    question      TEXT    NOT NULL,
    answer        TEXT    NOT NULL,
    status        TEXT    NOT NULL CHECK (status IN ('active', 'declined')),
    created_at    INTEGER NOT NULL,
    UNIQUE (owner_id, question_kind, subject)
);
CREATE TABLE tableware (
    id         INTEGER PRIMARY KEY,
    owner_id   INTEGER NOT NULL,
    ref_id     TEXT    NOT NULL,
    value      REAL    NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (owner_id, ref_id)
);
CREATE TABLE memory_changes_new (
    id          INTEGER PRIMARY KEY,
    owner_id    INTEGER NOT NULL,
    product_id  INTEGER,
    kind        TEXT    NOT NULL CHECK (kind IN ('update', 'add', 'delete', 'undo', 'default', 'forget_default',
                                                 'tableware')),
    before      TEXT    NOT NULL,
    after       TEXT    NOT NULL,
    created_at  INTEGER NOT NULL,
    outbox_key  TEXT,
    question_id INTEGER,
    undone_at   INTEGER
);
INSERT INTO memory_changes_new SELECT id, owner_id, product_id, kind, before, after, created_at, outbox_key,
    question_id, undone_at FROM memory_changes;
DROP TABLE memory_changes;
ALTER TABLE memory_changes_new RENAME TO memory_changes;
CREATE INDEX memory_changes_owner ON memory_changes (owner_id, created_at)
"""

# Общий справочник (bot/reference.py): у продукта записи — id строки справочника, если состав взят оттуда.
SCHEMA_V16 = """
ALTER TABLE entry_items ADD COLUMN ref_id TEXT
"""

# Класс блюда (bot/reference.py) у продукта с типичным составом или блюда справочника: по нему берётся разброс.
SCHEMA_V17 = """
ALTER TABLE entry_items ADD COLUMN dish_class TEXT
"""

# Вес тела (bot/weight.py): каждое взвешивание — строка; вес дня — первое взвешивание за день.
# incoming_id — сообщение человека, outbox_key — ответ бота (по ним /undo реплаем находит запись).
SCHEMA_V18 = """
CREATE TABLE weights (
    id          INTEGER PRIMARY KEY,
    owner_id    INTEGER NOT NULL,
    incoming_id INTEGER NOT NULL,
    local_date  TEXT    NOT NULL,
    measured_at INTEGER NOT NULL,
    kg          REAL    NOT NULL CHECK (kg BETWEEN 30 AND 300),
    status      TEXT    NOT NULL CHECK (status IN ('active', 'deleted')),
    outbox_key  TEXT,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX weights_owner ON weights (owner_id, local_date, measured_at);
CREATE INDEX weights_incoming ON weights (owner_id, incoming_id)
"""

# Цель по калориям из оценки расхода энергии (bot/energy_goal.py): одна строка на аккаунт и день, для которого
# цель действует (данные — по предыдущий день включительно); при пересчёте строка заменяется, created_at — момент
# чтения данных. status: ok — оценка есть; insufficient — меньше
# min_points дней с весом и питанием; error — оценка не удалась (details.error). details — JSON для архива и разбора.
SCHEMA_V19 = """
CREATE TABLE energy_goals (
    id           INTEGER PRIMARY KEY,
    owner_id     INTEGER NOT NULL,
    local_date   TEXT    NOT NULL,
    status       TEXT    NOT NULL CHECK (status IN ('ok', 'insufficient', 'error')),
    points       INTEGER NOT NULL,
    window_start TEXT,
    window_end   TEXT,
    e_mean       REAL,
    e_low        REAL,
    e_high       REAL,
    e_now        REAL,
    e_now_sd     REAL,
    kcal_low     REAL,
    kcal_high    REAL,
    details      TEXT,
    created_at   INTEGER NOT NULL,
    UNIQUE (owner_id, local_date)
)
"""

# Ответы модели на сообщения с фото: без них не разобрать, что модель прочитала на этикетке.
# Само фото — в архиве (incoming.photo_path).
# answer — JSON ответа по схеме (или NULL при ошибке, тогда error); purpose — estimate_label, estimate_mass, lookup…
SCHEMA_V20 = """
CREATE TABLE claude_answers (
    id          INTEGER PRIMARY KEY,
    incoming_id INTEGER NOT NULL REFERENCES incoming (id),
    job_id      INTEGER,
    purpose     TEXT    NOT NULL,
    engine      TEXT    NOT NULL CHECK (engine = 'claude'),
    answer      TEXT,
    error       TEXT,
    created_at  INTEGER NOT NULL
);
CREATE INDEX claude_answers_incoming ON claude_answers (incoming_id)
"""

MIGRATIONS = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8,
              SCHEMA_V9, SCHEMA_V10, SCHEMA_V11, SCHEMA_V12, SCHEMA_V13, SCHEMA_V14, SCHEMA_V15, SCHEMA_V16, SCHEMA_V17,
              SCHEMA_V18, SCHEMA_V19, SCHEMA_V20]

# Виды входящих, которые попадают в архив «сообщения» (команды — нет).
ARCHIVED_KINDS = ("text", "photo")


def mark_dirty(conn: sqlite3.Connection, owner_id: int, local_date: str) -> None:
    conn.execute(
        "INSERT INTO archive_dirty (owner_id, local_date) VALUES (?, ?)"
        " ON CONFLICT (owner_id, local_date) DO NOTHING", (owner_id, local_date),
    )


def now() -> int:
    return int(time.time())


class Database:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path, isolation_level=None)  # транзакции — вручную
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            with self.tx() as c:
                for statement in script.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute(f"PRAGMA user_version={number}")

    # --- входящие -------------------------------------------------------

    def add_incoming(self, job_type: Optional[str] = None, job_payload: Optional[dict] = None,
                     **fields) -> Optional[int]:
        """Сохраняет входящее и (если задан job_type) задачу для него — в одной транзакции.

        Возвращает id входящего или None, если это повтор (уже сохранено).
        """
        fields.setdefault("received_at", now())
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        with self.tx() as c:
            # ON CONFLICT, а не INSERT OR IGNORE: тот молча проглатывает и нарушения CHECK.
            cur = c.execute(
                f"INSERT INTO incoming ({cols}) VALUES ({marks})"
                " ON CONFLICT (chat_id, message_id, edit_date) DO NOTHING", tuple(fields.values())
            )
            if not cur.rowcount:
                return None
            incoming_id = cur.lastrowid
            if fields.get("kind") in ARCHIVED_KINDS:
                mark_dirty(c, fields["user_id"], fields["local_date"])
            if job_type:
                ts = now()
                c.execute(
                    "INSERT INTO jobs (incoming_id, type, payload, next_attempt_at, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (incoming_id, job_type, json.dumps(job_payload, ensure_ascii=False) if job_payload else None,
                     ts, ts, ts),
                )
            return incoming_id

    def get_incoming(self, incoming_id: int):
        return self.conn.execute("SELECT * FROM incoming WHERE id = ?", (incoming_id,)).fetchone()

    # --- задачи Claude --------------------------------------------------

    def reset_processing(self) -> int:
        """При старте: задачи, «зависшие» в processing после сбоя, возвращаются в очередь."""
        cur = self.conn.execute(
            "UPDATE jobs SET status = 'pending', locked_at = NULL, updated_at = ? WHERE status = 'processing'",
            (now(),),
        )
        return cur.rowcount

    def claim_job(self):
        """Берёт следующую готовую задачу. Задача с фото ждёт, пока фото скачается.
        Нажатия кнопок — раньше сообщений: Claude им не нужен, а человек ждёт ответа на нажатие
        (иначе «Нет» может ждать минуту-другую за разбором фото)."""
        ts = now()
        return self.conn.execute(
            "UPDATE jobs SET status = 'processing', locked_at = ?, updated_at = ? WHERE id = ("
            "  SELECT j.id FROM jobs j JOIN incoming i ON i.id = j.incoming_id"
            "  WHERE j.status = 'pending' AND j.next_attempt_at <= ?"
            "    AND (i.photo_status IS NULL OR i.photo_status IN ('done', 'failed'))"
            "  ORDER BY j.type != 'confirm', j.id LIMIT 1"   # кнопки — первыми
            ") RETURNING *", (ts, ts, ts),
        ).fetchone()

    def save_answers(self, incoming_id: int, job_id: Optional[int], calls: list) -> None:
        """Ответы модели на сообщение с фото (см. SCHEMA_V20): по строке на вызов."""
        ts = now()
        with self.tx() as c:
            for r in calls:
                c.execute("INSERT INTO claude_answers (incoming_id, job_id, purpose, engine, answer, error, created_at)"
                          " VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (incoming_id, job_id, r["purpose"], r["engine"],
                           json.dumps(r["answer"], ensure_ascii=False) if "answer" in r else None,
                           r.get("error"), ts))

    def claim_confirm(self, incoming_id: int):
        """Задача нажатия кнопки этого входящего — сразу в работу (Worker.press_now), минуя очередь."""
        ts = now()
        return self.conn.execute(
            "UPDATE jobs SET status = 'processing', locked_at = ?, updated_at = ?"
            " WHERE incoming_id = ? AND type = 'confirm' AND status = 'pending' RETURNING *",
            (ts, ts, incoming_id)).fetchone()

    def confirm_pending(self, question_id: int) -> bool:
        """Нажатие кнопки под этим вопросом уже ждёт в очереди (или обрабатывается)."""
        return self.conn.execute(
            "SELECT 1 FROM jobs WHERE type = 'confirm' AND status IN ('pending', 'processing')"
            " AND json_extract(payload, '$.question_id') = ? LIMIT 1", (question_id,)).fetchone() is not None

    def job_done(self, job_id: int, result: dict) -> None:
        self.conn.execute(
            "UPDATE jobs SET status = 'done', result = ?, locked_at = NULL, updated_at = ? WHERE id = ?",
            (json.dumps(result, ensure_ascii=False), now(), job_id),
        )

    def job_retry(self, job_id: int, next_at: int, error: str, count_attempt: bool = True) -> None:
        self.conn.execute(
            "UPDATE jobs SET status = 'pending', attempts = attempts + ?, next_attempt_at = ?,"
            " last_error = ?, locked_at = NULL, updated_at = ? WHERE id = ?",
            (1 if count_attempt else 0, next_at, error[:200], now(), job_id),
        )

    def job_failed(self, job_id: int, error: str) -> None:
        self.conn.execute(
            "UPDATE jobs SET status = 'failed', attempts = attempts + 1, last_error = ?,"
            " locked_at = NULL, updated_at = ? WHERE id = ?", (error[:200], now(), job_id),
        )

    def next_job_time(self) -> Optional[int]:
        return self.conn.execute(
            "SELECT MIN(next_attempt_at) FROM jobs WHERE status = 'pending'"
        ).fetchone()[0]

    def record_usage(self, purpose: str, model: Optional[str], event: dict, images: int = 0) -> None:
        """Строка расхода из события result Claude Code (ошибки тоже учитываются)."""
        usage = event.get("usage") or {}
        self.conn.execute(
            "INSERT INTO claude_usage (ts, purpose, model, ok, input_tokens, output_tokens, cache_read_tokens,"
            " cache_creation_tokens, cost_usd, duration_ms, num_turns, images)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now(), purpose, model, int(not event.get("is_error")), usage.get("input_tokens"),
             usage.get("output_tokens"), usage.get("cache_read_input_tokens"),
             usage.get("cache_creation_input_tokens"), event.get("total_cost_usd"), event.get("duration_ms"),
             event.get("num_turns"), images))

    def record_claude_call(self) -> None:
        ts = now()
        self.conn.execute("INSERT INTO claude_calls (ts) VALUES (?)", (ts,))
        self.conn.execute("DELETE FROM claude_calls WHERE ts < ?", (ts - 86400,))

    def claude_calls_since(self, since: int) -> "tuple[int, Optional[int]]":
        """(число вызовов после since, время самого раннего из них)."""
        row = self.conn.execute(
            "SELECT COUNT(*), MIN(ts) FROM claude_calls WHERE ts > ?", (since,)
        ).fetchone()
        return row[0], row[1]

    def due_photos(self, limit: int = 5) -> list:
        return self.conn.execute(
            "SELECT * FROM incoming WHERE photo_status = 'pending' AND photo_next_at <= ?"
            " ORDER BY id LIMIT ?", (now(), limit)
        ).fetchall()

    def photo_done(self, incoming_id: int, rel_path: str) -> None:
        """rel_path — путь внутри папки архива аккаунта."""
        with self.tx() as c:
            c.execute("UPDATE incoming SET photo_status = 'done', photo_path = ? WHERE id = ?",
                      (rel_path, incoming_id))
            row = c.execute("SELECT user_id, local_date FROM incoming WHERE id = ?", (incoming_id,)).fetchone()
            mark_dirty(c, row["user_id"], row["local_date"])

    def photo_retry(self, incoming_id: int, next_at: int, failed: bool = False) -> None:
        self.conn.execute(
            "UPDATE incoming SET photo_attempts = photo_attempts + 1, photo_next_at = ?,"
            " photo_status = ? WHERE id = ?",
            (next_at, "failed" if failed else "pending", incoming_id),
        )

    # --- исходящие ------------------------------------------------------

    def enqueue(self, chat_id: int, method: str, payload: dict, dedup_key: str) -> bool:
        """Ставит исходящее в очередь. False, если с таким dedup_key уже есть."""
        ts = now()
        cur = self.conn.execute(
            "INSERT INTO outbox (chat_id, method, payload, dedup_key, next_attempt_at,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (dedup_key) DO NOTHING",
            (chat_id, method, json.dumps(payload, ensure_ascii=False), dedup_key, ts, ts, ts),
        )
        return bool(cur.rowcount)

    def due_outbox(self, limit: int = 20) -> list:
        return self.conn.execute(
            "SELECT * FROM outbox WHERE status = 'pending' AND next_attempt_at <= ?"
            " ORDER BY id LIMIT ?", (now(), limit)
        ).fetchall()

    def next_outbox_time(self) -> Optional[int]:
        row = self.conn.execute(
            "SELECT MIN(next_attempt_at) FROM outbox WHERE status = 'pending'"
        ).fetchone()
        return row[0]

    def incoming_for_reply(self, chat_id: int, replied_message_id: int) -> Optional[int]:
        """id исходного (не правки) входящего, к которому относится сообщение, на которое ответили:
        либо это сам ответ бота с расчётом, либо сообщение человека о еде."""
        row = self.conn.execute(
            "SELECT i.chat_id, i.message_id FROM outbox o JOIN jobs j ON o.dedup_key = 'result:' || j.id"
            " JOIN incoming i ON i.id = j.incoming_id WHERE o.chat_id = ? AND o.sent_message_id = ?",
            (chat_id, replied_message_id)).fetchone()
        message_id = row["message_id"] if row else replied_message_id
        row = self.conn.execute(
            "SELECT id FROM incoming WHERE chat_id = ? AND message_id = ? AND edit_date = 0",
            (chat_id, message_id)).fetchone()
        return row["id"] if row else None

    def bot_text_for_reply(self, chat_id: int, replied_message_id: int) -> Optional[str]:
        """Текст ответа бота, на который ответили (для ответов команд вроде /memory)."""
        row = self.conn.execute("SELECT payload FROM outbox WHERE chat_id = ? AND sent_message_id = ?",
                                (chat_id, replied_message_id)).fetchone()
        return json.loads(row["payload"]).get("text") if row else None

    def outbox_key_for_reply(self, chat_id: int, replied_message_id: int) -> Optional[str]:
        row = self.conn.execute("SELECT dedup_key FROM outbox WHERE chat_id = ? AND sent_message_id = ?",
                                (chat_id, replied_message_id)).fetchone()
        return row["dedup_key"] if row else None

    def outbox_by_key(self, dedup_key: str):
        return self.conn.execute("SELECT * FROM outbox WHERE dedup_key = ?", (dedup_key,)).fetchone()

    # --- итог дня ------------------------------------------------------

    def total_for_reply(self, chat_id: int, replied_message_id: int):
        """Итог дня, на сообщение которого ответили (строка day_totals) или None."""
        return self.conn.execute(
            "SELECT t.* FROM outbox o JOIN day_totals t ON o.dedup_key = 'total:' || t.id"
            " WHERE o.chat_id = ? AND o.sent_message_id = ?", (chat_id, replied_message_id)).fetchone()

    def last_total(self, owner: int, local_date: str):
        return self.conn.execute(
            "SELECT * FROM day_totals WHERE owner_id = ? AND local_date = ? ORDER BY id DESC LIMIT 1",
            (owner, local_date)).fetchone()

    def day_changed_at(self, owner: int, local_date: str) -> Optional[int]:
        """Когда записи дня менялись последний раз (None — активных записей нет)."""
        return self.conn.execute(
            "SELECT MAX(updated_at) FROM entries WHERE owner_id = ? AND local_date = ? AND status = 'active'",
            (owner, local_date)).fetchone()[0]

    def total_jobs_unfinished_before(self, owner: int, local_date: str) -> bool:
        """Есть ли задача итога дня раньше local_date, которая ещё ждёт или выполняется."""
        return self.conn.execute(
            "SELECT 1 FROM jobs j JOIN incoming i ON i.id = j.incoming_id"
            " WHERE j.type = 'day_total' AND i.user_id = ? AND json_extract(j.payload, '$.date') < ?"
            " AND j.status IN ('pending', 'processing') LIMIT 1", (owner, local_date)).fetchone() is not None

    def data_changed_before(self, owner: int, local_date: str) -> Optional[int]:
        """Когда последний раз менялись еда или вес дней раньше local_date (любые записи, и удалённые тоже)."""
        return self.conn.execute(
            "SELECT MAX(t) FROM (SELECT MAX(updated_at) AS t FROM entries WHERE owner_id = ? AND local_date < ?"
            " UNION ALL SELECT MAX(updated_at) FROM weights WHERE owner_id = ? AND local_date < ?)",
            (owner, local_date, owner, local_date)).fetchone()[0]

    def total_job_since(self, owner: int, local_date: str, since: int) -> bool:
        """Была ли (или стоит в очереди) задача итога этого дня, созданная не раньше since."""
        return self.conn.execute(
            "SELECT 1 FROM jobs j JOIN incoming i ON i.id = j.incoming_id"
            " WHERE j.type = 'day_total' AND i.user_id = ? AND json_extract(j.payload, '$.date') = ?"
            " AND j.created_at >= ? LIMIT 1", (owner, local_date, since)).fetchone() is not None

    def outbox_sent(self, outbox_id: int, message_id: Optional[int]) -> None:
        self.conn.execute(
            "UPDATE outbox SET status = 'sent', sent_message_id = ?, updated_at = ? WHERE id = ?",
            (message_id, now(), outbox_id),
        )

    def outbox_retry(self, outbox_id: int, next_at: int, error: str) -> None:
        self.conn.execute(
            "UPDATE outbox SET attempts = attempts + 1, next_attempt_at = ?, last_error = ?,"
            " updated_at = ? WHERE id = ?",
            (next_at, error[:200], now(), outbox_id),
        )

    def outbox_failed(self, outbox_id: int, error: str) -> None:
        self.conn.execute(
            "UPDATE outbox SET status = 'failed', attempts = attempts + 1, last_error = ?,"
            " updated_at = ? WHERE id = ?",
            (error[:200], now(), outbox_id),
        )

    # --- состояние ------------------------------------------------------

    def get_state(self, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value)
        )
