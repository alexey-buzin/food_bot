"""Поиск состава брендового продукта в интернете — отдельный изолированный вызов Claude.

Защита:
- на вход — только запрос {query, brand, preferred_store}: ни текста сообщения, ни фото, ни истории;
- инструменты — только WebSearch и WebFetch; WebFetch — только на сайты из белого
  списка config.ini (правила файла настроек + режим dontAsk);
- на выход — только числа по JSON-схеме; свободный текст дальше не идёт;
- числа проверяет код: диапазоны, согласованность с Б/Ж/У, отличие от типичного
  значения не больше 60% (подброшенные «0 ккал» не пройдут).
"""
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bot import paths
from bot.claude_runner import ClaudeError, ClaudeRunner
from bot.config import Config

log = logging.getLogger("lookup")

TOOLS = ("WebSearch", "WebFetch")
MAX_REFERENCE_DEVIATION = 0.60

_PER100 = {"type": "object", "additionalProperties": False,
           "properties": {k: {"type": "number", "minimum": 0, "maximum": 1000}
                          for k in ("kcal", "protein", "fat", "carbs")},
           "required": ["kcal", "protein", "fat", "carbs"]}
LOOKUP_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "found": {"type": "boolean"},
        "product_name": {"type": "string", "maxLength": 80},
        "per100": _PER100,
        "basis": {"type": "string", "enum": ["raw", "as_eaten"]},
        "source_domain": {"type": "string", "maxLength": 80},
    },
    "required": ["found", "product_name", "per100", "basis", "source_domain"],
}
_DOMAIN_RE = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,}")


@dataclass(frozen=True)
class Found:
    per100: tuple        # kcal, protein, fat, carbs
    basis: str
    domain: str


def write_settings(config: Config) -> Path:
    """Файл разрешений для вызова поиска (пересоздаётся при старте из config.ini)."""
    path = paths.safe_path("runtime", "claude_settings_lookup.json")
    settings = {
        "permissions": {
            "allow": ["WebSearch", *[f"WebFetch(domain:{d})" for d in config.lookup.fetch_domains]],
            "deny": ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "NotebookEdit", "Agent"],
            "disableBypassPermissionsMode": "disable",
        },
        "disableAllHooks": True,
    }
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def validate(data: dict, reference: Optional[tuple]) -> "tuple[Optional[Found], str]":
    """(результат или None, причина отказа). reference — типичные значения от оценки."""
    if not data.get("found"):
        return None, "не найдено"
    p = data.get("per100") or {}
    try:
        kcal, prot, fat, carbs = (float(p[k]) for k in ("kcal", "protein", "fat", "carbs"))
    except (KeyError, TypeError, ValueError):
        return None, "нет чисел"
    if not (0 <= kcal <= 950 and all(0 <= x <= 100 for x in (prot, fat, carbs)) and prot + fat + carbs <= 102):
        return None, "значения вне диапазона"
    atwater = 4 * prot + 4 * carbs + 9 * fat
    if abs(kcal - atwater) > max(0.15 * kcal, 20):
        return None, "ккал не согласуются с Б/Ж/У"
    if reference and reference[0] > 0 and abs(kcal - reference[0]) / reference[0] > MAX_REFERENCE_DEVIATION:
        return None, "слишком далеко от типичного значения"
    domain = str(data.get("source_domain", "")).strip().lower().removeprefix("www.")
    if not _DOMAIN_RE.fullmatch(domain):
        return None, "нет корректного сайта-источника"
    basis = data.get("basis") if data.get("basis") in ("raw", "as_eaten") else "as_eaten"
    return Found((kcal, prot, fat, carbs), basis, domain), ""


async def lookup(runner: ClaudeRunner, config: Config, query: str, brand: Optional[str],
                 reference: Optional[tuple]) -> Optional[Found]:
    """Найденный и проверенный состав или None. Лимит/авторизация/нарушение песочницы — пробрасываются."""
    request = json.dumps({"query": query, "brand": brand or "", "preferred_store": config.lookup.preferred_store},
                         ensure_ascii=False)
    try:
        result = await runner.run(paths.safe_path("bot", "prompts", "lookup.txt"), LOOKUP_SCHEMA,
                                  [{"type": "text", "text": request}], config.lookup.timeout_sec,
                                  tools=TOOLS, settings_file=write_settings(config), purpose="lookup")
    except ClaudeError as exc:
        if exc.kind in ("rate_limit", "auth", "sandbox_violation"):
            raise
        log.warning("поиск не выполнен (%s) — будет типичное значение", exc.kind)
        return None
    found, reason = validate(result.data, reference)
    if found is None:
        log.info("результат поиска отклонён: %s", reason)
    return found
