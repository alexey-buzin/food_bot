"""Запуск `claude -p` в песочнице (linux — bubblewrap, mac — sandbox-exec) и разбор результата.

Слои защиты:
- песочница: Claude видит только системные библиотеки, свой бинарник и runtime/claude_*
  (linux — bwrap, bwrap_argv; mac — профиль bot/macos_claude.sb, seatbelt_argv);
- флаги: ни одного инструмента, кроме служебного StructuredOutput, без MCP,
  хуков, CLAUDE.md, пользовательских настроек и сохранения сессий;
- проверка каждого вызова: если в событии init набор инструментов не ровно ожидаемый
  (оценка: только StructuredOutput; поиск: + WebSearch, WebFetch) или есть MCP, вызов обрывается;
- окружение собирается с нуля: только токен Claude, без токена бота;
- весь ввод идёт через stdin, в аргументах процесса нет ни секретов, ни текста.
"""
import asyncio
import json
import logging
import os
import re
import signal
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot import paths
from bot.config import Config
from bot.logging_setup import redact

log = logging.getLogger("claude")

CLAUDE_LINK = Path.home() / ".local" / "bin" / "claude"
CLAUDE_VERSIONS = Path.home() / ".local" / "share" / "claude" / "versions"
BASE_TOOL = "StructuredOutput"  # служебный инструмент ответа по схеме — есть всегда
MAX_TURNS = "3"  # Э2: успешный ответ по схеме занимает 2 шага
MAX_TURNS_LOOKUP = "12"  # поиск: несколько запросов и страниц
STDOUT_LIMIT = 4 * 1024 * 1024
IS_MAC = sys.platform == "darwin"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SEATBELT_PROFILE = paths.safe_path("bot", "macos_claude.sb")
# Пути внутри bwrap (linux); на mac Claude видит настоящие пути (claude_paths)
BWRAP_BIN, BWRAP_PROMPT, BWRAP_SETTINGS = "/opt/claude/claude", "/opt/cfg/system_prompt.txt", "/opt/cfg/settings.json"


class ClaudeError(Exception):
    """kind: network | timeout | rate_limit | auth | invalid_output | sandbox_violation | internal"""

    def __init__(self, kind: str, detail: str = "", reset_at: Optional[int] = None):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail
        self.reset_at = reset_at


@dataclass(frozen=True)
class ClaudeResult:
    data: dict
    duration_ms: Optional[int]
    num_turns: Optional[int]


# --- классификация ошибок ------------------------------------------------

_LIMIT_RE = re.compile(r"(?i)hit your .{0,40}limit|usage limit|rate limit|limit reached")
_RESET_EPOCH_RE = re.compile(r"\|(\d{10})\b")
_RESET_TIME_RE = re.compile(
    r"(?i)resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]{1,40})\))?"
)
_OFFSET_RE = re.compile(r"(?i)^(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$")
MAX_RESET_AHEAD = 6 * 3600   # окно лимита — 5 часов; время сброса дальше этого — не верим ему


def _tz_from_label(label: str) -> Optional[tzinfo]:
    """Часовой пояс из подписи в скобках: UTC, GMT, Etc/UTC, Region/City, UTC+3, GMT-05:30. Иначе None."""
    label = label.strip()
    m = _OFFSET_RE.match(label)
    if m:
        hours, minutes = int(m.group(2)), int(m.group(3) or 0)
        if hours > 14 or minutes > 59:
            return None
        delta = timedelta(hours=hours, minutes=minutes)
        return timezone(-delta if m.group(1) == "-" else delta)
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*", label):
        return None
    if label.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        return ZoneInfo(label)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def parse_reset(text: str, default_tz: tzinfo, now: Optional[datetime] = None) -> Optional[int]:
    """Время сброса лимита из текста ошибки (unix) или None, если не распознано.
    Подпись часового пояса есть, но не распознана — None: гадать нельзя (час «6:10pm» по UTC и по UTC+3 —
    разные моменты); без подписи берётся часовой пояс бота."""
    m = _RESET_EPOCH_RE.search(text)
    if m:
        return int(m.group(1))
    m = _RESET_TIME_RE.search(text)
    if not m:
        return None
    hour, minute, ampm, tz_label = int(m.group(1)), int(m.group(2) or 0), m.group(3), m.group(4)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    tz = default_tz
    if tz_label:
        tz = _tz_from_label(tz_label)
        if tz is None:
            return None
    now = (now or datetime.now(tz)).astimezone(tz)
    reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    return int(reset.timestamp())


def classify_result(event: dict, tz: tzinfo) -> ClaudeError:
    """Ошибочное событие result → ClaudeError нужного вида."""
    text = str(event.get("result") or "")
    status = event.get("api_error_status")
    if status in (401, 403) or re.search(r"(?i)authenticat|login|oauth", text):
        return ClaudeError("auth", f"status={status}")
    if status == 429 or _LIMIT_RE.search(text):
        return ClaudeError("rate_limit", redact(text)[:200], parse_reset(text, tz))
    if event.get("subtype") == "error_max_turns":
        return ClaudeError("invalid_output", "error_max_turns")
    if status is None or (isinstance(status, int) and status >= 500) or re.search(r"(?i)overloaded|network|timeout|connect", text):
        return ClaudeError("network", f"status={status}")
    return ClaudeError("internal", f"status={status} {redact(text)[:200]}")


# --- песочница -----------------------------------------------------------

def _sandbox_etc() -> Path:
    """Поддельные passwd/group для песочницы (без данных реальных пользователей)."""
    etc = paths.safe_path("runtime", "sandbox_etc")
    etc.mkdir(mode=0o700, exist_ok=True)
    for name, text in (("passwd", "bot:x:1000:1000::/home/bot:/usr/sbin/nologin\n"), ("group", "bot:x:1000:\n")):
        f = etc / name
        if not f.exists() or f.read_text() != text:
            f.write_text(text)
    return etc


def _version_key(path: Path) -> tuple:
    return tuple(int(x) for x in path.name.split("."))


def resolve_claude_binary() -> Path:
    """Текущая версия Claude из каталога версий.

    Вне песочницы ~/.local/bin/claude — символическая ссылка на активную версию.
    В песочнице systemd ссылка смонтирована как копия файла (проверено), поэтому
    там берём самую новую версию из каталога.
    """
    if CLAUDE_LINK.is_symlink():
        real = Path(os.path.realpath(CLAUDE_LINK))
        if real.is_relative_to(CLAUDE_VERSIONS) and real.is_file():
            return real
    try:
        versions = [p for p in CLAUDE_VERSIONS.iterdir()
                    if re.fullmatch(r"\d+\.\d+\.\d+", p.name) and p.is_file() and os.access(p, os.X_OK)]
    except OSError:
        versions = []
    if not versions:
        raise ClaudeError("internal", "бинарник claude не найден в каталоге версий")
    return max(versions, key=_version_key)


def bwrap_argv(claude_bin: Path, prompt_file: Path, settings_file: Optional[Path] = None) -> list:
    etc = _sandbox_etc()
    ro = lambda src, dst=None: ["--ro-bind", str(src), dst or str(src)]  # noqa: E731
    return [
        "bwrap", "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
        *ro("/usr"), "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
        *ro("/etc/resolv.conf"), *ro("/etc/hosts"), *ro("/etc/nsswitch.conf"),
        *ro("/etc/ssl"), *ro("/etc/ca-certificates"),
        *ro(etc / "passwd", "/etc/passwd"), *ro(etc / "group", "/etc/group"),
        *ro(claude_bin, "/opt/claude/claude"),
        *ro(settings_file or paths.safe_path("runtime", "claude_settings.json"), "/opt/cfg/settings.json"),
        *ro(prompt_file, "/opt/cfg/system_prompt.txt"),
        "--bind", str(paths.safe_path("runtime", "claude_home")), "/home/bot",
        "--ro-bind", str(paths.safe_path("runtime", "claude_cwd")), "/work", "--chdir", "/work",
        "--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev",
        "--",
    ]


def seatbelt_dirs() -> dict:
    """Папки Claude на mac (создаются при необходимости): состояние, пустая рабочая, временная."""
    dirs = {"HOME_DIR": paths.safe_path("runtime", "claude_home"),
            "CWD_DIR": paths.safe_path("runtime", "claude_cwd"),
            "TMP_DIR": paths.safe_path("runtime", "claude_tmp")}
    for key, d in dirs.items():
        if not d.is_dir():
            d.mkdir(mode=0o700, parents=True)
            if key == "CWD_DIR":
                d.chmod(0o500)
    return dirs


def seatbelt_argv(claude_bin: Path, prompt_file: Path, settings_file: Optional[Path] = None,
                  profile: Path = SEATBELT_PROFILE) -> list:
    """sandbox-exec с профилем bot/macos_claude.sb; после него идёт сам бинарник (claude_argv)."""
    params = {"CLAUDE_BIN": claude_bin, "PROMPT": prompt_file,
              "SETTINGS": settings_file or paths.safe_path("runtime", "claude_settings.json"),
              **seatbelt_dirs()}
    argv = [SANDBOX_EXEC]
    for key, value in params.items():
        argv += ["-D", f"{key}={os.path.realpath(value)}"]
    return argv + ["-f", str(profile)]


def claude_argv(model: str, schema: dict, tools: tuple = (), effort: Optional[str] = None,
                binary: str = BWRAP_BIN, prompt: str = BWRAP_PROMPT, settings: str = BWRAP_SETTINGS) -> list:
    """Аргументы claude; binary/prompt/settings — пути, как их видит Claude (по умолчанию — внутри bwrap)."""
    return [
        binary, "-p",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--system-prompt-file", prompt,
        "--json-schema", json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
        "--tools", ",".join(tools),
        "--restricted", "--safe-mode", "--strict-mcp-config", "--disable-slash-commands",
        "--settings", settings,
        "--permission-mode", "dontAsk", "--permission-prompts", "none",
        "--no-session-persistence", "--max-turns", MAX_TURNS_LOOKUP if tools else MAX_TURNS,
        "--model", model,
        *(["--effort", effort] if effort else []),
    ]


def sandbox_env(config: Config, mac: bool = IS_MAC) -> dict:
    if mac:
        d = {k: os.path.realpath(v) for k, v in seatbelt_dirs().items()}
        place = {"LANG": "en_US.UTF-8", "HOME": d["HOME_DIR"], "CLAUDE_CONFIG_DIR": d["HOME_DIR"] + "/.claude",
                 # без этого Claude создаёт /tmp/claude-<uid>, а /tmp в песочнице закрыт
                 "TMPDIR": d["TMP_DIR"] + "/", "CLAUDE_CODE_TMPDIR": d["TMP_DIR"]}
    else:
        place = {"LANG": "C.UTF-8", "HOME": "/home/bot", "CLAUDE_CONFIG_DIR": "/home/bot/.claude"}
    return {
        "PATH": "/usr/bin:/bin",
        **place,
        "CLAUDE_CODE_OAUTH_TOKEN": config.claude_token.get(),
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
    }


# --- запуск --------------------------------------------------------------

class ClaudeRunner:
    def __init__(self, config: Config, argv_override: Optional[list] = None, usage_sink=None):
        """argv_override — только для тестов (поддельный claude без песочницы).
        usage_sink(purpose, model, result_event, images) — запись расхода (Database.record_usage)."""
        self.config = config
        self._argv_override = argv_override
        self.usage_sink = usage_sink

    async def run(self, prompt_file: Path, schema: dict, content, timeout: int,
                  tools: tuple = (), settings_file: Optional[Path] = None, purpose: str = "estimate") -> ClaudeResult:
        """content — строка или список блоков (text/image) для сообщения пользователя.

        tools — разрешённые инструменты (по умолчанию никаких; для поиска — WebSearch/WebFetch
        вместе со своим файлом настроек settings_file). В init проверяется, что доступно
        ровно {StructuredOutput} ∪ tools.
        """
        self._expected = {BASE_TOOL, *tools}
        cwd = None
        if self._argv_override is not None:
            argv = list(self._argv_override)
        else:
            model, effort = self.config.model_for(purpose), self.config.effort_for(purpose)
            claude_bin = resolve_claude_binary()
            if IS_MAC:
                settings = settings_file or paths.safe_path("runtime", "claude_settings.json")
                argv = (seatbelt_argv(claude_bin, prompt_file, settings)
                        + claude_argv(model, schema, tools, effort, binary=os.path.realpath(claude_bin),
                                      prompt=os.path.realpath(prompt_file), settings=os.path.realpath(settings)))
                cwd = os.path.realpath(seatbelt_dirs()["CWD_DIR"])
            else:
                argv = (bwrap_argv(claude_bin, prompt_file, settings_file)
                        + claude_argv(model, schema, tools, effort))
        self._purpose = purpose
        self._images = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "image") \
            if isinstance(content, list) else 0
        message = json.dumps({"type": "user", "message": {"role": "user", "content": content}}, ensure_ascii=False)

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=sandbox_env(self.config) if self._argv_override is None else sandbox_env(self.config, mac=False),
            cwd=cwd, start_new_session=True, limit=STDOUT_LIMIT,
        )
        try:
            return await asyncio.wait_for(self._communicate(proc, message), timeout)
        except asyncio.TimeoutError:
            raise ClaudeError("timeout", f"{timeout} с") from None
        finally:
            await _terminate(proc)

    async def _communicate(self, proc, message: str) -> ClaudeResult:
        proc.stdin.write(message.encode("utf-8") + b"\n")
        await proc.stdin.drain()
        proc.stdin.close()

        stderr_task = asyncio.create_task(proc.stderr.read())
        try:
            return await self._read_events(proc, stderr_task)
        finally:
            if not stderr_task.done():
                stderr_task.cancel()

    async def _read_events(self, proc, stderr_task) -> ClaudeResult:
        init_seen = False
        result = None
        async for raw in proc.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            etype = event.get("type")
            if etype == "system" and event.get("subtype") == "init":
                _check_init(event, self._expected)
                init_seen = True
            elif etype == "assistant":
                for block in event.get("message", {}).get("content", []):
                    if block.get("type") in ("tool_use", "server_tool_use") and block.get("name") not in self._expected:
                        raise ClaudeError("sandbox_violation", f"вызов инструмента {block.get('name')}")
            elif etype == "result":
                result = event
                if self.usage_sink is not None:
                    try:
                        self.usage_sink(self._purpose, self.config.model_for(self._purpose), event, self._images)
                    except Exception:  # запись расхода не должна ломать обработку
                        log.exception("не удалось записать расход вызова")
        await proc.wait()
        stderr = (await stderr_task).decode("utf-8", "replace")

        if result is None:
            log.warning("claude завершился без результата (код %s): %s", proc.returncode, redact(stderr)[:300])
            raise ClaudeError("network" if proc.returncode else "internal", f"exit={proc.returncode}")
        if not init_seen:
            raise ClaudeError("sandbox_violation", "нет события init — нельзя проверить инструменты")
        if result.get("is_error"):
            raise classify_result(result, self.config.timezone)
        data = result.get("structured_output")
        if not isinstance(data, dict):
            raise ClaudeError("invalid_output", "нет structured_output")
        return ClaudeResult(data, result.get("duration_ms"), result.get("num_turns"))


def _check_init(event: dict, expected: set) -> None:
    tools = event.get("tools")
    if not isinstance(tools, list) or set(tools) != expected or len(tools) != len(expected):
        raise ClaudeError("sandbox_violation", f"неожиданные инструменты: {tools}")
    if event.get("mcp_servers"):
        raise ClaudeError("sandbox_violation", "подключены MCP-серверы")


async def _terminate(proc) -> None:
    """Гасит всю группу процессов: сначала SIGTERM, через 5 с — SIGKILL."""
    if proc.returncode is not None:
        return
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), wait)
            return
        except asyncio.TimeoutError:
            continue
