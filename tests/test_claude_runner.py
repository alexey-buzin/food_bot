import asyncio
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path

from bot.config import parse_timezone
from bot.claude_runner import ClaudeError, ClaudeRunner, claude_argv, parse_reset, sandbox_env, seatbelt_argv
from tests.helpers import FAKE_BOT_TOKEN, make_config

FAKE = str(Path(__file__).with_name("fake_claude.py"))
TZ = parse_timezone("UTC+3")


def run_fake(scenario, content="гречка", timeout=10):
    runner = ClaudeRunner(make_config(), argv_override=[sys.executable, FAKE, scenario])
    return asyncio.run(runner.run(Path("/unused"), {}, content, timeout))


class RunnerTest(unittest.TestCase):
    def test_ok_and_input_via_stdin(self):
        res = run_fake("ok", content=[{"type": "text", "text": "котлета"}])
        self.assertEqual(res.data, {"got": [{"type": "text", "text": "котлета"}]})
        self.assertEqual(res.num_turns, 2)

    def test_env_is_whitelisted(self):
        data = run_fake("env").data
        self.assertFalse(data["has_bot_token"])
        self.assertNotIn("BOT_TOKEN", data["keys"])
        self.assertTrue(all(not k.startswith("ANTHROPIC_") for k in data["keys"]))

    def assert_kind(self, scenario, kind, **kw):
        with self.assertRaises(ClaudeError) as ctx:
            run_fake(scenario, **kw)
        self.assertEqual(ctx.exception.kind, kind)
        return ctx.exception

    def test_sandbox_violations(self):
        for scenario in ("extra_tool", "mcp", "tool_use_bash", "no_init"):
            with self.subTest(scenario=scenario):
                self.assert_kind(scenario, "sandbox_violation")

    def test_rate_limit_with_reset(self):
        exc = self.assert_kind("rate_limit", "rate_limit")
        self.assertIsNotNone(exc.reset_at)
        self.assertGreater(exc.reset_at, time.time())

    def test_other_errors(self):
        self.assert_kind("auth", "auth")
        self.assert_kind("no_structured", "invalid_output")
        self.assert_kind("crash", "network")

    def test_timeout_kills_process(self):
        start = time.monotonic()
        self.assert_kind("hang", "timeout", timeout=1)
        self.assertLess(time.monotonic() - start, 10)


class UsageTest(unittest.TestCase):
    def test_usage_recorded_for_success_and_error(self):
        from tests.helpers import TempDb
        for scenario, ok in (("ok", 1), ("auth", 0)):
            with self.subTest(scenario=scenario), TempDb() as db:
                runner = ClaudeRunner(make_config(), argv_override=[sys.executable, FAKE, scenario],
                                      usage_sink=db.record_usage)
                try:
                    asyncio.run(runner.run(Path("/unused"), {}, [{"type": "text", "text": "x"},
                                                                  {"type": "image", "source": {}}], 10, purpose="estimate"))
                except ClaudeError:
                    pass
                row = db.conn.execute("SELECT purpose, model, ok, duration_ms, images FROM claude_usage").fetchone()
                self.assertEqual(tuple(row), ("estimate", "sonnet", ok, 1500, 1))

    def test_models_per_purpose(self):
        import dataclasses
        from types import MappingProxyType
        cfg = dataclasses.replace(make_config(), models=MappingProxyType({"estimate": "haiku", "day_total": "sonnet"}))
        self.assertEqual((cfg.model_for("estimate"), cfg.model_for("day_total"), cfg.model_for("lookup")),
                         ("haiku", "sonnet", "sonnet"))


class ArgvTest(unittest.TestCase):
    def test_no_secrets_or_user_text_in_argv(self):
        argv = claude_argv("sonnet", {"type": "object"})
        joined = " ".join(argv)
        self.assertNotIn("sk-ant", joined)
        self.assertNotIn(FAKE_BOT_TOKEN, joined)
        for flag in ("--tools", "--restricted", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")

    def test_estimate_purpose(self):
        from bot.estimator import estimate_purpose
        self.assertEqual(estimate_purpose("гречка 150 г", None), "estimate")
        for text in ("творог 121ккал/100г", "Б 16 Ж 5 У 3", "белки 10", "345 kcal"):
            self.assertEqual(estimate_purpose(text, None), "estimate_label", text)
        self.assertEqual(estimate_purpose("", b"jpeg"), "estimate_label")

    def test_effort_flag(self):
        self.assertEqual(claude_argv("sonnet", {}, (), "low")[-2:], ["--effort", "low"])
        self.assertNotIn("--effort", claude_argv("sonnet", {}))

    def test_seatbelt_argv(self):
        argv = seatbelt_argv(Path("/opt/claude"), Path("/p.txt"), Path("/s.json"))
        self.assertEqual(argv[0], "/usr/bin/sandbox-exec")
        self.assertEqual(argv[-2], "-f")
        self.assertTrue(argv[-1].endswith("macos_claude.sb"))
        params = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-D")
        self.assertEqual(set(params), {"CLAUDE_BIN", "PROMPT", "SETTINGS", "HOME_DIR", "CWD_DIR", "TMP_DIR"})
        self.assertTrue(params["HOME_DIR"].endswith("runtime/claude_home"))

    def test_mac_env_paths_and_token_only(self):
        env = sandbox_env(make_config(), mac=True)
        self.assertTrue(env["HOME"].endswith("runtime/claude_home"))
        self.assertEqual(env["CLAUDE_CODE_TMPDIR"] + "/", env["TMPDIR"])
        self.assertNotIn(FAKE_BOT_TOKEN, "".join(env.values()))

    def test_env_has_only_claude_token(self):
        env = sandbox_env(make_config())
        self.assertNotIn(FAKE_BOT_TOKEN, env.values())
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", env)


class ParseResetTest(unittest.TestCase):
    NOW = datetime(2026, 9, 23, 13, 0, tzinfo=TZ)

    def test_pm_later_today(self):
        ts = parse_reset("You've hit your session limit · resets 3pm", TZ, self.NOW)
        self.assertEqual(datetime.fromtimestamp(ts, TZ), datetime(2026, 9, 23, 15, 0, tzinfo=TZ))

    def test_time_passed_means_tomorrow(self):
        ts = parse_reset("resets at 9:30", TZ, self.NOW)
        self.assertEqual(datetime.fromtimestamp(ts, TZ), datetime(2026, 9, 24, 9, 30, tzinfo=TZ))

    def test_epoch_and_other_tz(self):
        self.assertEqual(parse_reset("Claude AI usage limit reached|1790200000", TZ, self.NOW), 1790200000)
        ts = parse_reset("resets 5pm (Etc/UTC)", TZ, self.NOW)
        self.assertEqual(datetime.fromtimestamp(ts, TZ).hour, 20)  # 17:00 UTC = 20:00 UTC+3

    def test_utc_labels_and_offsets(self):
        """Случай 01.10: «6:10pm (UTC)» читалось как 18:10 по UTC+3 и переносилось на завтра."""
        now = datetime(2026, 10, 1, 20, 16, tzinfo=TZ)                     # 17:16 UTC
        for label in ("UTC", "GMT", "Etc/UTC", "utc", "UTC+0", "GMT+00:00"):
            ts = parse_reset(f"You've hit your session limit · resets 6:10pm ({label})", TZ, now)
            self.assertEqual(datetime.fromtimestamp(ts, TZ), datetime(2026, 10, 1, 21, 10, tzinfo=TZ), label)
        ts = parse_reset("resets 9:10pm (UTC+3)", TZ, now)
        self.assertEqual(datetime.fromtimestamp(ts, TZ), datetime(2026, 10, 1, 21, 10, tzinfo=TZ))
        ts = parse_reset("resets 2pm (GMT-5)", TZ, now)                    # 19:00 UTC уже скоро
        self.assertEqual(datetime.fromtimestamp(ts, TZ).hour, 22)
        ts = parse_reset("resets 6:10pm (Europe/Moscow)", TZ, now)         # 18:10 МСК уже прошло — завтра
        self.assertEqual(datetime.fromtimestamp(ts, TZ), datetime(2026, 10, 2, 18, 10, tzinfo=TZ))

    def test_unknown_label_is_not_guessed(self):
        for text in ("resets 6:10pm (Mars/Olympus)", "resets 6:10pm (PST)", "resets 6:10pm (UTC+99)"):
            self.assertIsNone(parse_reset(text, TZ, self.NOW), text)

    def test_unparseable(self):
        for text in ("You've hit your weekly limit", "resets 25pm", ""):
            self.assertIsNone(parse_reset(text, TZ, self.NOW))


if __name__ == "__main__":
    unittest.main()
