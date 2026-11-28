"""День дневника и местное время.

День дневника начинается не в полночь, а в config.day_start_hour (по умолчанию 04:00):
еда в 01:30 относится к предыдущему дню. Определяется по времени ОТПРАВКИ сообщения.
"""
from datetime import datetime, timedelta, timezone, tzinfo


def _as_datetime(moment: "int | float | datetime") -> datetime:
    if isinstance(moment, datetime):
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(moment, timezone.utc)


def diary_date(moment: "int | float | datetime", tz: tzinfo, day_start_hour: int) -> str:
    """ГГГГ-ММ-ДД дня дневника для момента времени."""
    local = _as_datetime(moment).astimezone(tz)
    return (local - timedelta(hours=day_start_hour)).date().isoformat()


def local_time(moment: "int | float | datetime", tz: tzinfo, fmt: str = "%H:%M") -> str:
    return _as_datetime(moment).astimezone(tz).strftime(fmt)


def diary_time(moment: "int | float | datetime", tz: tzinfo, local_date: str) -> str:
    """Время для показа в контексте дня дневника local_date: «13:40», а если момент
    приходится на другие календарные сутки (ночь после полуночи, правка через день) —
    «01:30 (24.09)»."""
    local = _as_datetime(moment).astimezone(tz)
    if local.date().isoformat() == local_date:
        return local.strftime("%H:%M")
    return local.strftime("%H:%M (%d.%m)")
