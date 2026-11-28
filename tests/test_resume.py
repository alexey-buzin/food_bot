import asyncio
import unittest
from unittest import mock

from bot import app


class SleptForTest(unittest.TestCase):
    def test_no_sleep(self):
        self.assertAlmostEqual(app.slept_for((1000, 50), (1005, 55)), 0)

    def test_sleep_detected(self):
        # Реальное время ушло на 36 минут, монотонное — на 5 секунд: компьютер спал.
        self.assertAlmostEqual(app.slept_for((1000, 50), (1000 + 2160, 55)), 2155)


class WatchdogTest(unittest.TestCase):
    def test_closes_session_after_sleep_only(self):
        class Session:
            closed = 0

            async def close(self):
                self.closed += 1

        bot = mock.Mock()
        bot.session = Session()
        # Замеры (реальное, монотонное): старт, обычный шаг, шаг после «сна», обычный шаг.
        samples = iter([(1000, 50), (1005, 55), (1005 + 3000, 60), (1015 + 3000, 70)])

        async def go():
            task = asyncio.create_task(app.resume_watchdog(bot, interval=0, clock=lambda: next(samples)))
            for _ in range(10):
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(go())
        self.assertEqual(bot.session.closed, 1)


if __name__ == "__main__":
    unittest.main()


class NetworkResetTest(unittest.TestCase):
    """29.09: запомненный адрес роутера вместо Telegram — сбрасываем соединение после 3 неудач подряд."""

    def test_resets_every_three_failures_and_recovers(self):
        from types import SimpleNamespace
        from aiogram.exceptions import TelegramNetworkError

        closed = []

        async def close():
            closed.append(1)

        bot = SimpleNamespace(session=SimpleNamespace(close=close))
        mw = app.NetworkResetMiddleware()
        method = SimpleNamespace()
        outcomes = []

        async def make_request(b, m):
            outcome = outcomes.pop(0)
            if outcome == "fail":
                raise TelegramNetworkError(method=m, message="ClientConnectorCertificateError: CERTIFICATE_VERIFY_FAILED")
            return "ok"

        async def call():
            try:
                return await mw(make_request, bot, method)
            except TelegramNetworkError:
                return "err"

        async def go():
            outcomes.extend(["fail"] * 7 + ["ok", "fail", "fail", "ok"])
            return [await call() for _ in range(11)]

        with self.assertLogs("app", "INFO") as logs:
            results = asyncio.run(go())
        self.assertEqual(results, ["err"] * 7 + ["ok", "err", "err", "ok"])
        self.assertEqual(len(closed), 2)                       # после 3-й и 6-й неудачи
        self.assertEqual(sum("сертификат Telegram не прошёл проверку" in m for m in logs.output), 1)
        self.assertEqual(sum("связь с Telegram восстановлена" in m for m in logs.output), 2)
