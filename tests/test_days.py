import unittest
from datetime import datetime, timezone

from bot.config import parse_timezone
from bot.days import diary_date, diary_time, local_time

TZ = parse_timezone("UTC+3")


def utc(*args) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


class DiaryDateTest(unittest.TestCase):
    def test_day_starts_at_four(self):
        # 03:59 по UTC+3 — ещё предыдущий день, 04:00 — уже новый.
        self.assertEqual(diary_date(utc(2026, 9, 23, 0, 59), TZ, 4), "2026-09-22")
        self.assertEqual(diary_date(utc(2026, 9, 23, 1, 0), TZ, 4), "2026-09-23")

    def test_late_dinner_goes_to_previous_day(self):
        self.assertEqual(diary_date(utc(2026, 9, 22, 22, 30), TZ, 4), "2026-09-22")  # 01:30 местного

    def test_midnight_boundary_option(self):
        self.assertEqual(diary_date(utc(2026, 9, 22, 22, 30), TZ, 0), "2026-09-23")

    def test_no_dst_in_winter(self):
        # Зимой смещение то же: 00:59 UTC = 03:59 по UTC+3 → предыдущий день.
        self.assertEqual(diary_date(utc(2026, 1, 15, 0, 59), TZ, 4), "2026-01-14")
        self.assertEqual(local_time(utc(2026, 1, 15, 0, 59), TZ), "03:59")

    def test_diary_time_marks_other_calendar_day(self):
        self.assertEqual(diary_time(utc(2026, 9, 22, 10, 40), TZ, "2026-09-22"), "13:40")
        self.assertEqual(diary_time(utc(2026, 9, 22, 22, 30), TZ, "2026-09-22"), "01:30 (23.09)")  # ночь → следующие сутки
        self.assertEqual(diary_time(utc(2026, 9, 24, 7, 0), TZ, "2026-09-22"), "10:00 (24.09)")    # правка через два дня

    def test_accepts_datetime(self):
        self.assertEqual(diary_date(datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc), TZ, 4), "2026-09-23")


if __name__ == "__main__":
    unittest.main()
