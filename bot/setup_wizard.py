"""Мастер настройки: токены в .env и аккаунты в config.ini.

Запуск: ./configure.sh (или .venv/bin/python -m bot.setup_wizard). Можно запускать повторно —
текущие значения сохраняются, меняется только то, что вы выберете.

- токен бота Telegram проверяется запросом getMe;
- токен Claude можно получить тут же: мастер запускает `claude setup-token`;
- id аккаунта Telegram не нужно искать: достаточно написать боту сообщение, мастер его увидит
  (getUpdates; работающего бота на это время нужно остановить).

Секреты вводятся без отображения на экране и не печатаются. .env пишется с правами 600.
Комментарии в .env и config.ini сохраняются: файлы правятся построчно.
"""
import configparser
import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

from bot import paths
from bot.config import (BOT_TOKEN_RE, CLAUDE_TOKEN_RE, SEXES, ConfigError, load_config, parse_env,
                        parse_timezone)

ENV_EXAMPLE = paths.safe_path(".env.example")
CLAUDE_LINK = Path.home() / ".local" / "bin" / "claude"
PLACEHOLDER_ID = "123456789"          # пример аккаунта из шаблона config.ini
DEFAULT_KCAL, DEFAULT_PROTEIN = "1800-2200", "90-140"
TELEGRAM_API = "https://api.telegram.org"
RANGE_RE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*")


class SetupError(Exception):
    """Понятная пользователю ошибка; секретов в тексте нет."""


# --- .env -------------------------------------------------------------------

def set_env_values(text: str, values: dict) -> str:
    """Заменяет строки KEY=... (первую встреченную), недостающие ключи дописывает в конец."""
    lines = text.splitlines()
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in values and key not in done:
            lines[i] = f"{key}={values[key]}"
            done.add(key)
    for key, value in values.items():
        if key not in done:
            lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def write_private(path: Path, text: str) -> None:
    """Атомарная запись с правами 600 (файл никогда не бывает виден другим)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_keep_mode(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- config.ini: правка с сохранением комментариев -------------------------------

_SECTION_RE = re.compile(r"\s*\[([^\]]+)\]\s*$")


class IniDoc:
    """Построчная правка INI: configparser при записи теряет комментарии."""

    def __init__(self, text: str):
        self.lines = text.splitlines()

    def text(self) -> str:
        return "\n".join(self.lines).rstrip("\n") + "\n"

    def _headers(self) -> list:
        return [(i, m.group(1).strip()) for i, line in enumerate(self.lines)
                if (m := _SECTION_RE.fullmatch(line))]

    def _span(self, name: str):
        """(строка заголовка, конец секции без комментариев перед следующим заголовком) или None."""
        headers = self._headers()
        for n, (i, sec) in enumerate(headers):
            if sec == name:
                end = headers[n + 1][0] if n + 1 < len(headers) else len(self.lines)
                # комментарии и пустые строки прямо перед следующим заголовком относятся к нему
                while end > i + 1 and (not self.lines[end - 1].strip() or self.lines[end - 1].lstrip().startswith("#")):
                    end -= 1
                return i, end
        return None

    def sections(self) -> list:
        return [name for _, name in self._headers()]

    def _key_line(self, start: int, end: int, key: str):
        for j in range(start + 1, end):
            line = self.lines[j]
            if line.lstrip().startswith(("#", ";")) or "=" not in line:
                continue
            if line.split("=", 1)[0].strip().lower() == key.lower():
                return j
        return None

    def set(self, section: str, key: str, value: str) -> None:
        span = self._span(section)
        if span is None:
            self.add_section(section)
            span = self._span(section)
        start, end = span
        j = self._key_line(start, end, key)
        if j is not None:
            self.lines[j] = f"{key} = {value}"
        else:
            self.lines.insert(self._insert_pos(start, end), f"{key} = {value}")

    def _insert_pos(self, start: int, end: int) -> int:
        """После последнего ключа секции; если ключей нет — после комментария под заголовком."""
        keys = [j for j in range(start + 1, end)
                if "=" in self.lines[j] and not self.lines[j].lstrip().startswith(("#", ";"))]
        if keys:
            return keys[-1] + 1
        pos = start + 1
        while pos < len(self.lines) and self.lines[pos].strip() and not _SECTION_RE.fullmatch(self.lines[pos]):
            pos += 1
        return pos

    def remove_key(self, section: str, key: str) -> None:
        span = self._span(section)
        if span:
            j = self._key_line(*span, key)
            if j is not None:
                del self.lines[j]

    def add_section(self, name: str, after_prefix: "str | None" = None) -> None:
        """Новая секция — после последней секции с тем же префиксом (goals.*, energy.*), иначе в конце."""
        prefix = after_prefix or (name.split(".", 1)[0] + "." if "." in name else None)
        pos = None
        if prefix:
            for sec in self.sections():
                if sec.startswith(prefix):
                    pos = self._span(sec)[1]
        if pos is None:
            while self.lines and not self.lines[-1].strip():
                self.lines.pop()
            pos = len(self.lines)
        block = [f"[{name}]"]
        if pos > 0 and self.lines[pos - 1].strip():
            block.insert(0, "")
        if pos < len(self.lines) and self.lines[pos].strip():
            block.append("")
        self.lines[pos:pos] = block

    def remove_section(self, name: str) -> None:
        span = self._span(name)
        if not span:
            return
        start, end = span
        while end < len(self.lines) and not self.lines[end].strip():
            end += 1   # пустые строки после секции — тоже убрать, иначе копятся
        del self.lines[start:end]


def read_ini(text: str) -> configparser.ConfigParser:
    ini = configparser.ConfigParser(interpolation=None)
    ini.read_string(text)
    return ini


def remove_account(doc: IniDoc, uid: str) -> None:
    doc.remove_key("accounts", uid)
    doc.remove_section(f"goals.{uid}")
    doc.remove_section(f"energy.{uid}")


def add_account(doc: IniDoc, uid: str, name: str, kcal: str, protein: str,
                energy: "dict | None" = None) -> None:
    """energy — {"sex": "м"|"ж", "height_cm": ..., "birth_date": "ГГГГ-ММ-ДД" или ""}; None — без цели по расходу."""
    doc.set("accounts", uid, name)
    doc.set(f"goals.{uid}", "kcal", kcal)
    doc.set(f"goals.{uid}", "protein", protein)
    if energy:
        for key in ("sex", "height_cm", "birth_date"):
            doc.set(f"energy.{uid}", key, energy.get(key, ""))
    else:
        doc.remove_section(f"energy.{uid}")


GIRTHS_TEMPLATE = """\
# Обхваты тела — для оценки доли жира (нужна цели по калориям из расхода энергии).
# Мерить утром натощак, сантиметровой лентой, не затягивая; желательно раз в 1–2 недели.
# Одна строка — один участок в один день; до трёх замеров в value1..value3 (берётся медиана).
# Участки (site): талия_пупок — на уровне пупка; талия_узкая — самое узкое место; талия_верх — посередине между
# рёбрами и пупком; талия_подвздошная — над тазовыми костями; бёдра — по самой широкой части ягодиц; шея — под
# кадыком; вес — кг (если не указан, берётся вес этого дня из бота). Минимум: талия_пупок и шея.
# comment: «не натощак» — шум талии считается больше. Строки, начинающиеся с «#», пропускаются.
# Пример:
# 2026-01-15,08:00,талия_пупок,см,92.5,92.0,92.8,
# 2026-01-15,08:00,шея,см,40.0,40.5,,
date,time,site,unit,value1,value2,value3,comment
"""


def parse_ids(raw: str) -> list:
    return [p.strip() for p in raw.split(",") if p.strip().isdigit()]


def valid_range(value: str) -> bool:
    m = RANGE_RE.fullmatch(value)
    return bool(m) and float(m.group(1)) <= float(m.group(2))


def archive_name_from(first: str, last: str) -> str:
    """Имя папки архива из имени в Telegram: только буквы, пробел и дефис; пусто — если ничего не осталось."""
    raw = f"{first} {last}".strip()
    name = re.sub(r"[^\w\s-]|[\d_]", "", raw)
    name = re.sub(r"\s+", " ", name).strip(" -")[:60].strip()
    try:
        return paths.validate_archive_name(name)
    except paths.ArchiveNameError:
        return ""


# --- Telegram ----------------------------------------------------------------

def _scrub(text: str, token: str) -> str:
    return BOT_TOKEN_RE.sub("***", text.replace(token, "***"))


def telegram_call(token: str, method: str, params: "dict | None" = None, timeout: float = 15) -> dict:
    """Запрос к Bot API. В тексте ошибок нет URL (в нём токен)."""
    url = f"{TELEGRAM_API}/bot{token}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError):
            raise SetupError(f"Telegram ответил кодом {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or type(exc).__name__
        raise SetupError(f"нет связи с Telegram ({_scrub(str(reason), token)})") from None
    if not body.get("ok"):
        code = body.get("error_code")
        if code == 401:
            raise SetupError("Telegram не принял токен (401): проверьте токен у @BotFather")
        if code == 409:
            raise SetupError("бот уже получает сообщения (409): остановите работающего бота и повторите")
        raise SetupError(f"ошибка Telegram {code}: {_scrub(str(body.get('description', '')), token)[:200]}")
    return body["result"]


def senders(updates: list, since: float) -> list:
    """Отправители личных сообщений не старше since: [(update_id, user)]."""
    found = []
    for upd in updates:
        msg = upd.get("message") or upd.get("edited_message")
        if not msg or msg.get("chat", {}).get("type") != "private" or msg.get("date", 0) < since:
            continue
        user = msg.get("from") or {}
        if user.get("id") and not user.get("is_bot"):
            found.append((upd["update_id"], user))
    return found


def describe_user(user: dict) -> str:
    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p)
    login = f" @{user['username']}" if user.get("username") else ""
    return f"{name}{login} (id {user['id']})"


# --- ввод ----------------------------------------------------------------------

def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        raise KeyboardInterrupt from None
    return value or default


def yes(prompt: str, default: bool = True) -> bool:
    hint = "Д/н" if default else "д/Н"
    while True:
        value = ask(f"{prompt} ({hint})").lower()
        if not value:
            return default
        if value in ("д", "да", "y", "yes"):
            return True
        if value in ("н", "нет", "n", "no"):
            return False


def ask_secret(prompt: str, pattern: re.Pattern, hint: str) -> str:
    while True:
        try:
            value = getpass.getpass(f"{prompt} (ввод не отображается): ").strip()
        except EOFError:
            raise KeyboardInterrupt from None
        if pattern.fullmatch(value):
            return value
        print(f"  Не похоже на токен ({hint}). Попробуйте ещё раз.")


def ask_range(prompt: str, default: str) -> str:
    while True:
        value = ask(prompt, default)
        if valid_range(value):
            return value.replace(" ", "")
        print("  Нужен диапазон «от-до», например 1800-2200.")


def ask_valid(prompt: str, default: str, check, error: str) -> str:
    while True:
        value = ask(prompt, default)
        try:
            check(value)
            return value
        except (ValueError, ConfigError, paths.ArchiveNameError):
            print(f"  {error}")


# --- шаги мастера ----------------------------------------------------------------

def suggest_username() -> str:
    """Логин для нового бота: у Telegram логины уникальны, случайная часть почти наверняка свободна."""
    return f"calorie_diary_{secrets.token_hex(3)}_bot"


def botfather_help(username: str) -> str:
    return (
        "Сначала создайте бота в Telegram — это делается только через @BotFather:\n"
        "  1. Откройте https://t.me/BotFather и нажмите «Start» (или отправьте /start).\n"
        "  2. Отправьте команду /newbot.\n"
        "  3. Имя бота — как он будет подписан в чате, любое, например: Дневник калорий\n"
        "  4. Логин бота — латиница, цифры и «_», должен оканчиваться на «bot» и быть свободным.\n"
        f"     Например: {username}\n"
        "     (если занят, BotFather попросит другой — поменяйте пару символов).\n"
        "  5. BotFather пришлёт сообщение с токеном вида 1234567890:AAH...xyz — скопируйте его целиком.\n"
        "Токен даёт полный доступ к боту: никому его не пересылайте. Если он утёк — /revoke у @BotFather.")


def step_bot_token(env: dict, new: dict) -> str:
    print("\n== 1. Бот Telegram ==")
    token = env.get("BOT_TOKEN", "")
    if BOT_TOKEN_RE.fullmatch(token):
        try:
            me = telegram_call(token, "getMe")
            print(f"Токен задан: бот @{me.get('username')}.")
        except SetupError as exc:
            print(f"Токен задан, но проверка не прошла: {exc}")
        if not yes("Заменить токен?", default=False):
            return token
    else:
        print(botfather_help(suggest_username()))
    while True:
        token = ask_secret("Токен бота", BOT_TOKEN_RE, "цифры, двоеточие, затем 30+ символов")
        try:
            me = telegram_call(token, "getMe")
        except SetupError as exc:
            print(f"  {exc}")
            if yes("Сохранить токен без проверки?", default=False):
                break
            continue
        print(f"  Ок: бот @{me.get('username')}.")
        break
    new["BOT_TOKEN"] = token
    return token


def step_claude_token(env: dict, new: dict) -> None:
    print("\n== 2. Claude ==")
    if CLAUDE_TOKEN_RE.fullmatch(env.get("CLAUDE_CODE_OAUTH_TOKEN", "")):
        print("Токен Claude задан.")
        if not yes("Заменить токен?", default=False):
            return
    print("Нужен токен подписки Claude (Pro/Max): его выдаёт команда `claude setup-token`\n"
          "(откроется браузер для входа; токен действует долго, его покажут один раз).")
    claude = str(CLAUDE_LINK) if CLAUDE_LINK.exists() else shutil.which("claude")
    if claude and yes("Запустить `claude setup-token` сейчас?"):
        subprocess.run([claude, "setup-token"], check=False)
        print("Скопируйте показанный токен (sk-ant-oat...) и вставьте ниже.")
    elif not claude:
        print(f"Claude CLI не найден ({CLAUDE_LINK}). Установите его (./install.sh) или получите токен на другом компьютере.")
    new["CLAUDE_CODE_OAUTH_TOKEN"] = ask_secret("Токен Claude", CLAUDE_TOKEN_RE, "начинается с sk-ant-oat")


def step_timezone(ini: configparser.ConfigParser, doc: IniDoc) -> None:
    print("\n== 3. Часовой пояс и границы дня ==")
    current = ini.get("bot", "timezone", fallback="UTC+3")
    print("Смещение вида UTC+3 или имя пояса, например Europe/Berlin (тогда с переходом на летнее время).")
    value = ask_valid("Часовой пояс", current, parse_timezone, "Неизвестный пояс. Пример: UTC+3, Europe/Moscow.")
    if value != current:
        doc.set("bot", "timezone", value)
    start = ini.get("bot", "day_start_hour", fallback="4")
    total = ini.get("bot", "auto_total_hour", fallback="5")
    print(f"День дневника начинается в {start}:00 (еда до этого часа — во вчерашний день), итог дня — в {total}:00.")
    if yes("Изменить эти часы?", default=False):
        start = ask_valid("Час начала дня (0–12)", start, lambda v: check_hour(v, 0, 12), "Целое число от 0 до 12.")
        lo = int(start)
        total = ask_valid(f"Час автоматического итога дня ({lo}–{lo + 12})", str(max(int(total), lo)),
                          lambda v: check_hour(v, lo, lo + 12), f"Целое число от {lo} до {lo + 12}.")
        doc.set("bot", "day_start_hour", start)
        doc.set("bot", "auto_total_hour", total)


def check_hour(value: str, lo: int, hi: int) -> None:
    if not value.isdigit() or not lo <= int(value) <= hi:
        raise ValueError(value)


def wait_for_message(token: str, wait_sec: int = 120) -> "dict | None":
    """Ждёт личное сообщение боту; возвращает отправителя, которого подтвердил пользователь."""
    if not free_updates():
        return None
    print(f"Напишите боту любое сообщение с добавляемого аккаунта Telegram. Жду до {wait_sec // 60} мин (Ctrl+C — отмена).")
    since, offset, rejected = time.time() - 5, None, set()
    deadline = time.monotonic() + wait_sec
    try:
        while time.monotonic() < deadline:
            params = {"timeout": 20, "allowed_updates": json.dumps(["message", "edited_message"])}
            if offset is not None:
                params["offset"] = offset
            updates = telegram_call(token, "getUpdates", params, timeout=30)
            if updates:
                offset = updates[-1]["update_id"] + 1
            for _, user in senders(updates, since):
                if user["id"] in rejected:
                    continue
                if yes(f"Сообщение от {describe_user(user)}. Добавить этот аккаунт?"):
                    if offset is not None:   # подтвердить полученные, чтобы бот их не обрабатывал
                        telegram_call(token, "getUpdates", {"offset": offset, "timeout": 0})
                    return user
                rejected.add(user["id"])
    except KeyboardInterrupt:
        print()
        return None
    print("Сообщений не пришло.")
    return None


def check_height(value: str) -> None:
    if not 100 <= float(value) <= 250:
        raise ValueError(value)


def account_details(uid: str, suggested: str, ini: configparser.ConfigParser) -> tuple:
    name = ask_valid("Имя (так будет называться папка архива; буквы, пробел, дефис)",
                     suggested or ini.get("accounts", uid, fallback=""),
                     paths.validate_archive_name, "Только буквы, пробел и дефис, до 60 символов.")
    goals = f"goals.{uid}"
    kcal = ask_range("Цель по калориям в день, ккал (от-до)", ini.get(goals, "kcal", fallback=DEFAULT_KCAL))
    protein = ask_range("Цель по белку в день, г (от-до)", ini.get(goals, "protein", fallback=DEFAULT_PROTEIN))
    energy = None
    print("Цель по калориям может считаться из вашего расхода энергии (по весу, питанию и обхватам тела).\n"
          "Для этого нужны пол, рост и дата рождения; без них цель — диапазон выше.")
    if yes("Указать пол, рост и дату рождения?",
           default=ini.has_section(f"energy.{uid}")):
        sec = f"energy.{uid}"
        sex = ask_valid("Пол: м или ж", ini.get(sec, "sex", fallback="м"), check_sex, "Введите «м» или «ж».")
        sex = SEXES[sex.strip().lower()]
        if sex == "ж":
            print("  Внимание: модель расхода энергии пока откалибрована только для мужчин (формулы жира по обхватам,\n"
                  "  уравнение Форбса). Для женщин цель по расходу не считается — будет цель из диапазонов выше.")
        height = ask_valid("Рост, см", ini.get(sec, "height_cm", fallback=""), check_height, "Рост в см, от 100 до 250.")
        birth = ask_valid("Дата рождения, ГГГГ-ММ-ДД (нужна формулам, учитывающим возраст; Enter — пропустить)",
                          ini.get(sec, "birth_date", fallback=""), check_birth, "Формат ГГГГ-ММ-ДД, например 1990-05-17.")
        energy = {"sex": sex, "height_cm": height, "birth_date": birth}
    return name, kcal, protein, energy


def check_sex(value: str) -> None:
    if value.strip().lower() not in SEXES:
        raise ValueError(value)


def check_birth(value: str) -> None:
    if value:
        d = date.fromisoformat(value)
        if not date(1900, 1, 1) <= d <= date.today():
            raise ValueError(value)


def step_accounts(token: str, env: dict, new: dict, doc: IniDoc) -> None:
    print("\n== 4. Аккаунты Telegram ==")
    print("Бот отвечает только этим аккаунтам; у каждого свой дневник и папка архива.")
    allowed = parse_ids(new.get("ALLOWED_USER_IDS", env.get("ALLOWED_USER_IDS", "")))
    while True:
        ini = read_ini(doc.text())
        print()
        if allowed:
            for n, uid in enumerate(allowed, 1):
                g = f"goals.{uid}"
                goals = (f"{ini.get(g, 'kcal', fallback='?')} ккал, белок {ini.get(g, 'protein', fallback='?')} г"
                         if ini.has_section(g) else "цели не заданы")
                print(f"  {n}) {ini.get('accounts', uid, fallback='(без имени)')} — id {uid}; {goals}")
        else:
            print("  Аккаунтов пока нет.")
        choice = ask("1 — добавить, 2 — изменить, 3 — удалить, Enter — готово")
        if not choice:
            if not allowed and not yes("Без аккаунтов бот будет всем отказывать. Всё равно продолжить?", default=False):
                continue
            break
        if choice == "1":
            uid, suggested = None, ""
            how = ask("Как узнать id: [1] написать боту сообщение, [2] ввести id вручную", "1")
            if how == "2":
                raw = ask("Telegram user_id (число)")
                if raw.isdigit() and int(raw) > 0:
                    uid = raw
                else:
                    print("  id — положительное число.")
            else:
                try:
                    user = wait_for_message(token)
                except SetupError as exc:
                    print(f"  {exc}")
                    user = None
                if user:
                    uid = str(user["id"])
                    suggested = archive_name_from(user.get("first_name", ""), user.get("last_name", ""))
            if not uid:
                continue
            if uid in allowed:
                print("  Этот аккаунт уже добавлен — выберите «изменить».")
                continue
            add_account(doc, uid, *account_details(uid, suggested, ini))
            allowed.append(uid)
        elif choice == "2" and allowed:
            uid = pick(allowed)
            if uid:
                add_account(doc, uid, *account_details(uid, "", ini))
        elif choice == "3" and allowed:
            uid = pick(allowed)
            if uid and yes(f"Удалить аккаунт {ini.get('accounts', uid, fallback=uid)}? Его дневник и архив останутся на диске",
                           default=False):
                remove_account(doc, uid)
                allowed.remove(uid)
    if PLACEHOLDER_ID not in allowed:
        # пример из шаблона config.ini; убирается в конце, чтобы новые секции встали на его место
        remove_account(doc, PLACEHOLDER_ID)
    new["ALLOWED_USER_IDS"] = ",".join(allowed)


def pick(allowed: list) -> "str | None":
    raw = ask("Номер аккаунта")
    if raw.isdigit() and 1 <= int(raw) <= len(allowed):
        return allowed[int(raw) - 1]
    print("  Нет такого номера.")
    return None


def missing_girths(ini: configparser.ConfigParser, base: "Path | None" = None) -> list:
    """Аккаунты с целью по расходу (мужчины), у которых нет файла обхватов: [(имя, путь)]."""
    from bot.energy_goal import GIRTHS_CSV
    out = []
    for sec in ini.sections():
        if not sec.startswith("energy."):
            continue
        uid = sec.split(".", 1)[1]
        name = ini.get("accounts", uid, fallback="")
        if not name or SEXES.get(ini.get(sec, "sex", fallback="м").strip().lower()) != "м":
            continue
        path = paths.archive_path(name, GIRTHS_CSV, base=base)
        if not path.exists():
            out.append((name, path))
    return out


def write_girths_template(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(GIRTHS_TEMPLATE)


def offer_girths_templates(ini: configparser.ConfigParser) -> None:
    for name, path in missing_girths(ini):
        print(f"\nДля цели по расходу у «{name}» нужен файл обхватов тела: {path.relative_to(paths.ROOT)}")
        if yes("Создать его с подсказками, как мерить и записывать?"):
            write_girths_template(path)
            print("  Создан. Внесите первые замеры — без них цель берётся из диапазонов [goals].")


# --- служба: пока бот работает, сообщения Telegram забирает он, а не мастер ------------------

MAC_LABEL = "local.caloriebot"
MAC_PLIST = Path("/Library/LaunchDaemons") / f"{MAC_LABEL}.plist"
LINUX_SERVICE, LINUX_DEV = "caloriebot.service", "caloriebot-dev.service"
_stopped: list = []     # службы, которые остановил мастер (запускаются снова при выходе)


def _run(cmd: list) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _sudo(cmd: list) -> bool:
    """Службы бота системные (systemd на linux, launchd на mac) — управлять ими можно только через sudo."""
    return subprocess.run(["sudo", *cmd], check=False).returncode == 0


def running_bots() -> list:
    """Запущенные экземпляры бота: имена юнитов systemd (linux) или метка launchd (mac)."""
    if sys.platform == "darwin":
        return [MAC_LABEL] if _run(["launchctl", "print", f"system/{MAC_LABEL}"]).returncode == 0 else []
    if not shutil.which("systemctl"):
        return []
    return [u for u in (LINUX_SERVICE, LINUX_DEV)
            if _run(["systemctl", "is-active", u]).stdout.strip() == "active"]


def stop_bots(bots: list) -> bool:
    for bot in bots:
        if sys.platform == "darwin":
            ok = _sudo(["launchctl", "bootout", f"system/{bot}"])
        else:
            ok = _sudo(["systemctl", "stop", bot])
        if not ok:
            print(f"  Не удалось остановить {bot}.")
            return False
        if bot in (LINUX_SERVICE, MAC_LABEL):   # ручной запуск (run_dev.sh) обратно не запускаем
            _stopped.append(bot)
    return True


def restart_stopped() -> None:
    """Запускает службы, остановленные мастером (они прочитают новые настройки)."""
    while _stopped:
        bot = _stopped.pop()
        if sys.platform == "darwin":
            ok = _sudo(["launchctl", "bootstrap", "system", str(MAC_PLIST)])
        else:
            ok = _sudo(["systemctl", "start", bot])
        print(f"Бот снова запущен ({bot})." if ok else f"Не удалось запустить {bot} — запустите вручную.")


def free_updates() -> bool:
    """Перед ожиданием сообщения: если бот запущен, предлагает остановить его на время."""
    bots = running_bots()
    if not bots:
        return True
    print("Бот сейчас запущен и сам забирает сообщения — мастер их не увидит.")
    if not yes("Остановить бота на время добавления аккаунта? (по выходе из мастера он запустится снова)"):
        return False
    return stop_bots(bots)


def final_checks() -> None:
    print("\n== 5. Проверка ==")
    try:
        load_config()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}\nИсправьте и запустите ./configure.sh ещё раз.")
        return
    print("Конфигурация в порядке.")
    if yes("Проверить вызов Claude в песочнице? (один короткий запрос)"):
        if sys.platform == "darwin":
            cmd = [sys.executable, "-m", "bot", "--claude-check"]
            env = None
        else:
            cmd = [str(paths.safe_path("run_dev.sh")), "--claude-check"]
            env = {**os.environ, "UNIT": "caloriebot-check"}
        subprocess.run(cmd, cwd=paths.ROOT, env=env, check=False)
    if _stopped:
        return   # остановлен мастером — запустится при выходе уже с новыми настройками
    if (sys.platform != "darwin" and LINUX_SERVICE in running_bots()
            and yes("Бот запущен службой. Перезапустить, чтобы он прочитал новые настройки?")):
        ok = _sudo(["systemctl", "restart", LINUX_SERVICE])
        print("Перезапущен." if ok else "Не удалось перезапустить: sudo systemctl restart caloriebot")
    elif sys.platform == "darwin" and running_bots():
        print("Чтобы бот прочитал новые настройки, перезапустите службу: ./deploy/mac/install.sh")


def main() -> int:
    try:
        return run()
    finally:
        restart_stopped()


def run() -> int:
    os.umask(0o077)
    env_path, ini_path = paths.ENV_FILE, paths.CONFIG_FILE
    print("Настройка бота. Текущие значения сохраняются; Enter — оставить как есть, Ctrl+C — выйти без сохранения.")
    if env_path.exists() and env_path.stat().st_mode & 0o077:
        os.chmod(env_path, 0o600)
        print("Права .env исправлены на 600.")
    env_text = env_path.read_text(encoding="utf-8") if env_path.exists() else ENV_EXAMPLE.read_text(encoding="utf-8")
    try:
        env = parse_env(env_text)
    except ConfigError as exc:
        print(f"Не удалось прочитать .env: {exc}")
        return 2
    ini_text = ini_path.read_text(encoding="utf-8") if ini_path.exists() else ""
    doc = IniDoc(ini_text)
    new = {}
    try:
        token = step_bot_token(env, new)
        step_claude_token(env, new)
        step_timezone(read_ini(ini_text), doc)
        step_accounts(token, env, new, doc)
    except KeyboardInterrupt:
        print("\nВыход без сохранения.")
        return 1
    write_private(env_path, set_env_values(env_text, new))
    if doc.text() != (ini_text.rstrip("\n") + "\n"):
        write_keep_mode(ini_path, doc.text())
    print("\nСохранено: .env и config.ini.")
    try:
        offer_girths_templates(read_ini(doc.text()))
    except KeyboardInterrupt:
        print()
    try:
        final_checks()
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
