"""Интервалы повторов с растущей паузой и случайным разбросом."""
import random

# Для задач Claude и скачивания фото: 30 с → 1 ч, дальше каждый час.
SLOW = (30, 60, 120, 300, 900, 1800, 3600)
# Для исходящих сообщений Telegram: быстрее, дальше каждые 5 минут.
FAST = (5, 10, 30, 60, 120, 300)


def backoff_delay(attempt: int, schedule: tuple = SLOW, jitter: float = 0.2) -> int:
    """attempt — сколько попыток уже было (0 — первая неудача)."""
    base = schedule[min(attempt, len(schedule) - 1)]
    return max(1, round(base * random.uniform(1 - jitter, 1 + jitter)))
