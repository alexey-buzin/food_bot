"""Загрузка конфигурации.

Секреты берутся только из .env (права не шире 600), остальные настройки —
из config.ini. Значения секретов никогда не попадают в repr, str или
тексты ошибок: в сообщениях упоминается только имя параметра.
"""
import configparser
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import date, timedelta, timezone, tzinfo
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot import paths
from bot import mass as mass_tables
from bot import questions as question_tables
from bot import reference as reference_tables
from bot.nutrition import Params

BOT_TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
CLAUDE_TOKEN_RE = re.compile(r"sk-ant-oat\d*-[A-Za-z0-9_-]{20,}")


def _empty_map() -> MappingProxyType:
    # не MappingProxyType({}) по умолчанию: в Python 3.11 dataclass отвергает нехешируемые значения
    return MappingProxyType({})


class ConfigError(Exception):
    """Ошибка конфигурации. Текст безопасен для лога: секретов в нём нет."""


@dataclass(frozen=True)
class Secret:
    _value: str = field(repr=False)

    def get(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__


@dataclass(frozen=True)
class Goals:
    kcal: "tuple[float, float]"
    protein: "tuple[float, float]"


@dataclass(frozen=True)
class EnergySettings:
    """Цель по калориям из оценки расхода (bot/energy_goal.py), раздел [energy]."""
    window_points: int = 42                      # дней с весом и питанием в окне оценки (пропуски не считаются)
    min_points: int = 21                         # меньше — оценка не делается
    share: "tuple[float, float]" = (0.7, 0.9)    # цель = доля среднего расхода окна
    max_fill_days: int = 3                       # пропуск питания длиннее — разрыв, а не заполнение соседями


@dataclass(frozen=True)
class EnergyAccount:
    """[energy.<user_id>]: для оценки жира по обхватам (файл «измерения тела.csv» в папке архива)."""
    height_cm: float
    birth_date: "date | None" = None
    sex: str = "м"      # «м» | «ж»; модель расхода (формулы обхватов, Форбс) пока только для мужчин


@dataclass(frozen=True)
class Lookup:
    fetch_domains: tuple = ()
    preferred_store: str = ""
    timeout_sec: int = 180


@dataclass(frozen=True)
class Config:
    bot_token: Secret
    claude_token: Secret
    allowed_user_ids: frozenset
    timezone: tzinfo
    claude_model: str                       # модель по умолчанию
    claude_timeout_text: int
    claude_timeout_photo: int
    claude_max_calls_per_hour: int
    accounts: "MappingProxyType[int, str]" = field(default_factory=_empty_map)  # user_id → имя папки архива
    day_start_hour: int = 4
    auto_total_hour: int = 5             # с этого часа автоматически считается итог закончившегося дня
    goals: "MappingProxyType[int, Goals]" = field(default_factory=_empty_map)
    energy: EnergySettings = EnergySettings()
    energy_accounts: "MappingProxyType[int, EnergyAccount]" = field(default_factory=_empty_map)   # у кого цели по расходу
    lookup: Lookup = Lookup()
    algorithm: Params = Params()
    reference: "reference_tables.Reference | None" = None   # общий справочник продуктов и блюд (None — нет)
    questions: "dict | None" = None    # вопросы к сообщениям (reference_questions.ini; None — не задаются)
    mass: "mass_tables.Tables | None" = None   # справочные таблицы массы по фото (None — измерение выключено)
    models: "MappingProxyType[str, str]" = field(default_factory=_empty_map)  # задача → модель (estimate, day_total, lookup)
    efforts: "MappingProxyType[str, str]" = field(default_factory=_empty_map)  # задача → усилие (пусто — по умолчанию)

    def model_for(self, purpose: str) -> str:
        return self.models.get(purpose) or self.claude_model

    def effort_for(self, purpose: str) -> "str | None":
        return self.efforts.get(purpose) or None

    @property
    def discovery_mode(self) -> bool:
        """Список разрешённых пуст: бот только пишет id отправителей в лог."""
        return not self.allowed_user_ids

    def secrets(self) -> tuple:
        return (self.bot_token.get(), self.claude_token.get())


def check_private_file(path: Path) -> None:
    """Файл должен принадлежать текущему пользователю и быть закрыт для остальных."""
    try:
        st = path.stat()
    except FileNotFoundError:
        raise ConfigError(f"не найден файл {path.name}") from None
    if st.st_uid != os.getuid():
        raise ConfigError(f"{path.name}: владелец не текущий пользователь")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise ConfigError(f"{path.name}: права слишком широкие, выполните chmod 600 {path.name}")


def parse_env(text: str) -> dict:
    values = {}
    for num, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f".env, строка {num}: нет знака '=' (обрывок значения?)")
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if re.search(r"['\"]", value):
            raise ConfigError(f".env: в значении {key} есть кавычки, их нужно убрать")
        if key.endswith("TOKEN") and re.search(r"\s", value):
            raise ConfigError(f".env: в значении {key} есть пробел (ошибка копирования?)")
        values[key] = value
    return values


def parse_user_ids(raw: str) -> frozenset:
    if not raw:
        return frozenset()
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if not part.isdigit() or int(part) <= 0:
            raise ConfigError("ALLOWED_USER_IDS: ожидаются положительные числа через запятую")
        ids.add(int(part))
    return frozenset(ids)


def parse_accounts(section, allowed: frozenset) -> "MappingProxyType[int, str]":
    """[accounts] user_id = Имя Фамилия. У каждого разрешённого аккаунта должно быть имя."""
    accounts, seen = {}, set()
    for key, name in section.items():
        if not key.isdigit():
            raise ConfigError("config.ini [accounts]: ключ должен быть числовым user_id")
        name = name.strip()
        try:
            paths.validate_archive_name(name)
        except paths.ArchiveNameError as exc:
            raise ConfigError(f"config.ini [accounts] {key}: {exc}") from None
        if name.casefold() in seen:
            raise ConfigError("config.ini [accounts]: у разных аккаунтов одинаковые имена")
        seen.add(name.casefold())
        accounts[int(key)] = name
    missing = sorted(uid for uid in allowed if uid not in accounts)
    if missing:
        raise ConfigError(f"config.ini [accounts]: нет имени для аккаунтов {missing} (имя = название папки архива)")
    return MappingProxyType({uid: accounts[uid] for uid in allowed})


def _range(value: str, what: str) -> "tuple[float, float]":
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*", value or "")
    if not m or float(m.group(1)) > float(m.group(2)):
        raise ConfigError(f"config.ini: {what} — ожидается диапазон «от-до», например 2000-2750")
    return float(m.group(1)), float(m.group(2))


def parse_goals(ini, allowed: frozenset) -> "MappingProxyType[int, Goals]":
    goals = {}
    for name in ini.sections():
        if not name.startswith("goals."):
            continue
        uid = name.split(".", 1)[1]
        if not uid.isdigit():
            raise ConfigError(f"config.ini [{name}]: после «goals.» должен быть user_id")
        if int(uid) in allowed:
            goals[int(uid)] = Goals(_range(ini[name].get("kcal"), f"[{name}] kcal"),
                                    _range(ini[name].get("protein"), f"[{name}] protein"))
    return MappingProxyType(goals)


SEXES = {"м": "м", "муж": "м", "m": "м", "male": "м", "ж": "ж", "жен": "ж", "f": "ж", "female": "ж"}


def parse_sex(value: str, section: str) -> str:
    sex = SEXES.get(value.strip().lower())
    if sex is None:
        raise ConfigError(f"config.ini [{section}] sex — «м» или «ж»")
    return sex


def parse_energy(ini, allowed: frozenset) -> "tuple[EnergySettings, MappingProxyType[int, EnergyAccount]]":
    if not ini.has_section("energy"):
        ini.add_section("energy")
    sec = ini["energy"]
    lo, hi = _range(sec.get("goal_share", "0.7-0.9"), "[energy] goal_share")
    if not 0 < lo <= hi <= 1.5:
        raise ConfigError("config.ini [energy] goal_share — доли от 0 до 1,5, например 0.7-0.9")
    settings = EnergySettings(
        window_points=_int_in_range(sec, "window_points", 42, 7, 365),
        min_points=_int_in_range(sec, "min_points", 21, 7, 365),
        share=(lo, hi),
        max_fill_days=_int_in_range(sec, "max_fill_days", 3, 0, 30))
    if settings.min_points > settings.window_points:
        raise ConfigError("config.ini [energy]: min_points больше window_points")
    accounts = {}
    for name in ini.sections():
        if not name.startswith("energy."):
            continue
        uid = name.split(".", 1)[1]
        if not uid.isdigit():
            raise ConfigError(f"config.ini [{name}]: после «energy.» должен быть user_id")
        if int(uid) not in allowed:
            continue
        try:
            height = float(ini[name].get("height_cm", ""))
        except ValueError:
            raise ConfigError(f"config.ini [{name}] height_cm — рост в см, например 175") from None
        if not 100 <= height <= 250:
            raise ConfigError(f"config.ini [{name}] height_cm — рост в см, например 175")
        bd = ini[name].get("birth_date", "").strip()
        try:
            birth = date.fromisoformat(bd) if bd else None
        except ValueError:
            raise ConfigError(f"config.ini [{name}] birth_date — ГГГГ-ММ-ДД") from None
        accounts[int(uid)] = EnergyAccount(height, birth, parse_sex(ini[name].get("sex", "м"), name))
    return settings, MappingProxyType(accounts)


def parse_lookup(section) -> Lookup:
    domains = tuple(d.strip().lower() for d in section.get("fetch_domains", "").split(",") if d.strip())
    for d in domains:
        if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d):
            raise ConfigError("config.ini [lookup] fetch_domains: ожидаются имена сайтов через запятую")
    store = section.get("preferred_store", "").strip()
    if len(store) > 60:
        raise ConfigError("config.ini [lookup] preferred_store: слишком длинно")
    return Lookup(domains, store, _int_in_range(section, "timeout_sec", 180, 30, 600))


_OFFSET_RE = re.compile(r"UTC([+-])(\d{1,2})(?::(\d{2}))?")


def _auto_total_hour(section) -> int:
    """Час автоитога: от начала дня до +12 часов (итог не может быть раньше конца дня)."""
    start = _int_in_range(section, "day_start_hour", 4, 0, 12)
    return _int_in_range(section, "auto_total_hour", 5, start, start + 12)


def parse_timezone(value: str) -> tzinfo:
    """«UTC+3», «UTC-05:30» — фиксированное смещение без перехода на летнее/зимнее время;
    иначе — имя пояса IANA («Регион/Название»), с переходами."""
    value = value.strip()
    m = _OFFSET_RE.fullmatch(value)
    if m:
        sign, hours, minutes = m.group(1), int(m.group(2)), int(m.group(3) or 0)
        if hours > 14 or minutes > 59:
            raise ConfigError("config.ini: смещение часового пояса вне диапазона")
        delta = timedelta(hours=hours, minutes=minutes)
        return timezone(-delta if sign == "-" else delta, value)
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("config.ini: неизвестный часовой пояс") from None


def _params(section) -> Params:
    try:
        return Params.from_section(section)
    except ValueError:
        raise ConfigError("config.ini [algorithm]: ожидаются числа") from None


def _mass_tables(path: Path):
    try:
        return mass_tables.load_tables(path)
    except mass_tables.MassTablesError as exc:
        raise ConfigError(str(exc)) from None


def _reference(folder: Path):
    try:
        return reference_tables.load_reference(folder)
    except reference_tables.ReferenceError_ as exc:
        raise ConfigError(str(exc)) from None


def _question_tables(path: Path):
    try:
        return question_tables.load_questions(path)
    except question_tables.QuestionTablesError as exc:
        raise ConfigError(str(exc)) from None


def _int_in_range(section, key: str, default: int, lo: int, hi: int) -> int:
    try:
        value = section.getint(key, fallback=default)
    except ValueError:
        raise ConfigError(f"config.ini: {key} должно быть целым числом") from None
    if not lo <= value <= hi:
        raise ConfigError(f"config.ini: {key} должно быть от {lo} до {hi}")
    return value


def load_config(env_file: Path = paths.ENV_FILE, config_file: Path = paths.CONFIG_FILE,
                mass_file: Path = paths.MASS_FILE, questions_file: Path = paths.QUESTIONS_FILE,
                reference_dir: Path = paths.REFERENCE_DIR) -> Config:
    check_private_file(env_file)
    env = parse_env(env_file.read_text(encoding="utf-8"))

    bot_token = env.get("BOT_TOKEN", "")
    if not BOT_TOKEN_RE.fullmatch(bot_token):
        raise ConfigError(".env: BOT_TOKEN пуст или имеет неверный формат")
    claude_token = env.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    if not CLAUDE_TOKEN_RE.fullmatch(claude_token):
        raise ConfigError(".env: CLAUDE_CODE_OAUTH_TOKEN пуст или имеет неверный формат")

    ini = configparser.ConfigParser(interpolation=None)
    if config_file.exists():
        ini.read(config_file, encoding="utf-8")
    for name in ("bot", "claude", "accounts", "lookup", "algorithm"):
        if not ini.has_section(name):
            ini.add_section(name)

    tz = parse_timezone(ini["bot"].get("timezone", "UTC+3"))

    model = ini["claude"].get("model", "sonnet")
    models, efforts = {}, {}
    for purpose in ("estimate", "estimate_label", "estimate_mass", "recipe", "day_total", "lookup"):
        models[purpose] = ini["claude"].get(f"model_{purpose}", model)
        effort = ini["claude"].get(f"effort_{purpose}", "").strip()
        if effort not in ("", "low", "medium", "high", "xhigh", "max"):
            raise ConfigError(f"config.ini: effort_{purpose} — low, medium, high, xhigh, max или пусто")
        efforts[purpose] = effort
    for m in (model, *models.values()):
        if not re.fullmatch(r"[a-z0-9.-]{3,40}", m):
            raise ConfigError("config.ini: недопустимое имя модели")

    allowed = parse_user_ids(env.get("ALLOWED_USER_IDS", ""))
    accounts = parse_accounts(ini["accounts"], allowed)
    energy, energy_accounts = parse_energy(ini, allowed)

    claude = ini["claude"]
    return Config(
        bot_token=Secret(bot_token),
        claude_token=Secret(claude_token),
        allowed_user_ids=allowed,
        accounts=accounts,
        day_start_hour=_int_in_range(ini["bot"], "day_start_hour", 4, 0, 12),
        auto_total_hour=_auto_total_hour(ini["bot"]),
        goals=parse_goals(ini, allowed),
        energy=energy,
        energy_accounts=energy_accounts,
        lookup=parse_lookup(ini["lookup"]),
        algorithm=_params(ini["algorithm"]),
        mass=_mass_tables(mass_file),
        questions=_question_tables(questions_file),
        reference=_reference(reference_dir),
        timezone=tz,
        claude_model=model,
        models=MappingProxyType(models),
        efforts=MappingProxyType(efforts),
        claude_timeout_text=_int_in_range(claude, "timeout_text_sec", 90, 10, 600),
        claude_timeout_photo=_int_in_range(claude, "timeout_photo_sec", 150, 10, 600),
        claude_max_calls_per_hour=_int_in_range(claude, "max_calls_per_hour", 30, 1, 300),
    )
