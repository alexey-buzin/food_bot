"""Журнал ответов модели по сообщениям с фото.

Воркер включает его на время разбора сообщения с фото (Worker._logged_estimate) и сохраняет
в таблицу claude_answers: без этих ответов не понять, что модель прочитала на этикетке.
Контекст — по задачам asyncio, поэтому нажатия кнопок не смешиваются с разбором сообщения.
"""
import contextvars

from bot.claude_runner import ClaudeError

ANSWER_LOG: "contextvars.ContextVar[list | None]" = contextvars.ContextVar("answer_log", default=None)


class LoggedRunner:
    """Обёртка над ClaudeRunner для Estimator, DayTotal и рецептов: пока журнал включён,
    каждый вызов (назначение, ответ или ошибка) дописывается в него."""

    def __init__(self, claude):
        self.claude = claude

    async def run(self, prompt_file, schema, content, timeout, tools=(), settings_file=None, purpose="estimate"):
        record = {"purpose": purpose, "engine": "claude"}
        log_calls = ANSWER_LOG.get()
        if log_calls is not None:
            log_calls.append(record)
        try:
            result = await self.claude.run(prompt_file, schema, content, timeout, tools=tools,
                                           settings_file=settings_file, purpose=purpose)
        except ClaudeError as exc:
            record["error"] = str(exc)[:300]
            raise
        record["answer"] = result.data
        return result
