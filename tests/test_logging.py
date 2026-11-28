import logging
import unittest

from bot.logging_setup import RedactingFormatter, redact

BOT = "1234567890:AAFakeTokenForTests_abcdefghijklmno-12"
CLAUDE = "sk-ant-oat01-" + "x" * 90


class RedactTest(unittest.TestCase):
    def test_patterns(self):
        text = f"GET https://api.telegram.org/bot{BOT}/getUpdates и {CLAUDE}"
        out = redact(text)
        self.assertNotIn(BOT, out)
        self.assertNotIn(CLAUDE, out)
        self.assertNotIn("AAFake", out)

    def test_explicit_secret(self):
        self.assertEqual(redact("a my-secret b", ("my-secret",)), "a *** b")

    def test_traceback_is_redacted(self):
        fmt = RedactingFormatter("%(message)s", (BOT,))
        try:
            raise ConnectionError(f"Cannot connect to https://api.telegram.org/bot{BOT}/getMe")
        except ConnectionError:
            record = logging.LogRecord("t", logging.ERROR, __file__, 1, "ошибка сети", None, exc_info=True)
            import sys
            record.exc_info = sys.exc_info()
        out = fmt.format(record)
        self.assertIn("Traceback", out)
        self.assertNotIn(BOT, out)


if __name__ == "__main__":
    unittest.main()
