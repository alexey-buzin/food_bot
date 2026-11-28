import os
import tempfile
import unittest
from pathlib import Path

from datetime import datetime, timedelta, timezone

from bot.config import ConfigError, Secret, load_config, parse_env, parse_timezone, parse_user_ids

BOT = "1234567890:" + "A" * 35
CLAUDE = "sk-ant-oat01-" + "b" * 90


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.env = self.dir / ".env"
        self.ini = self.dir / "config.ini"

    def tearDown(self):
        self.tmp.cleanup()

    def write_env(self, text, mode=0o600):
        self.env.write_text(text, encoding="utf-8")
        os.chmod(self.env, mode)

    def test_valid(self):
        self.write_env(f"BOT_TOKEN={BOT}\nALLOWED_USER_IDS=11, 22\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        self.ini.write_text("[accounts]\n11 = Анна Иванова\n22 = Пётр Петров-Водкин\n", encoding="utf-8")
        cfg = load_config(self.env, self.ini)
        self.assertEqual(cfg.allowed_user_ids, frozenset({11, 22}))
        self.assertEqual(dict(cfg.accounts), {11: "Анна Иванова", 22: "Пётр Петров-Водкин"})
        self.assertEqual(cfg.day_start_hour, 4)
        self.assertEqual(cfg.bot_token.get(), BOT)
        self.assertEqual(cfg.claude_model, "sonnet")
        self.assertFalse(cfg.discovery_mode)

    def test_energy_goals(self):
        self.write_env(f"BOT_TOKEN={BOT}\nALLOWED_USER_IDS=11, 22\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        base = "[accounts]\n11 = Анна Иванова\n22 = Пётр Петров-Водкин\n"
        self.ini.write_text(base, encoding="utf-8")
        cfg = load_config(self.env, self.ini)
        self.assertEqual((cfg.energy.window_points, cfg.energy.min_points, cfg.energy.share), (42, 21, (0.7, 0.9)))
        self.assertEqual(dict(cfg.energy_accounts), {})
        self.ini.write_text(base + "[energy]\ngoal_share = 0.75-0.85\nwindow_points = 56\n"
                            "[energy.11]\nheight_cm = 175\nbirth_date = 1990-01-01\n[energy.99]\nheight_cm = 170\n",
                            encoding="utf-8")
        cfg = load_config(self.env, self.ini)
        self.assertEqual((cfg.energy.window_points, cfg.energy.share), (56, (0.75, 0.85)))
        self.assertEqual(list(cfg.energy_accounts), [11])           # 99 — не разрешённый аккаунт
        self.assertEqual(cfg.energy_accounts[11].height_cm, 175.0)
        self.assertEqual(cfg.energy_accounts[11].sex, "м")          # по умолчанию
        self.ini.write_text(base + "[energy.11]\nsex = Ж\nheight_cm = 165\n", encoding="utf-8")
        self.assertEqual(load_config(self.env, self.ini).energy_accounts[11].sex, "ж")
        for bad in ("[energy]\ngoal_share = 0.9-0.7\n", "[energy]\nmin_points = 50\n",
                    "[energy.11]\nheight_cm = сто\n", "[energy.11]\nheight_cm = 175\nbirth_date = 01.01.1990\n",
                    "[energy.11]\nheight_cm = 175\nsex = x\n"):
            self.ini.write_text(base + bad, encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(self.env, self.ini)

    def test_wide_permissions_refused(self):
        self.write_env(f"BOT_TOKEN={BOT}\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n", mode=0o644)
        with self.assertRaisesRegex(ConfigError, "chmod 600"):
            load_config(self.env, self.ini)

    def test_missing_env(self):
        with self.assertRaises(ConfigError):
            load_config(self.env, self.ini)

    def test_secrets_not_in_repr_or_errors(self):
        self.write_env(f"BOT_TOKEN={BOT}\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        cfg = load_config(self.env, self.ini)
        self.assertNotIn(BOT, repr(cfg))
        self.assertNotIn(CLAUDE, repr(cfg))
        self.assertNotIn(BOT, str(Secret(BOT)))
        self.write_env(f"BOT_TOKEN={BOT} x\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env, self.ini)
        self.assertNotIn(BOT, str(ctx.exception))

    def test_broken_token_line_detected(self):
        # Перенос строки внутри токена: вторая половина оказывается строкой без '='.
        self.write_env(f"BOT_TOKEN={BOT}\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE[:50]}\n{CLAUDE[50:]}\n")
        with self.assertRaisesRegex(ConfigError, "нет знака"):
            load_config(self.env, self.ini)

    def test_bad_token_format(self):
        self.write_env(f"BOT_TOKEN=abc\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        with self.assertRaisesRegex(ConfigError, "BOT_TOKEN"):
            load_config(self.env, self.ini)

    def test_discovery_mode(self):
        self.write_env(f"BOT_TOKEN={BOT}\nALLOWED_USER_IDS=\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        self.assertTrue(load_config(self.env, self.ini).discovery_mode)

    def test_ini_validation(self):
        self.write_env(f"BOT_TOKEN={BOT}\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        self.ini.write_text("[claude]\ntimeout_text_sec = 100000\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.env, self.ini)
        self.ini.write_text("[bot]\ntimezone = Mars/Base\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.env, self.ini)

    def test_parse_user_ids(self):
        self.assertEqual(parse_user_ids(""), frozenset())
        for bad in ("abc", "-5", "0", "1,,2"):
            with self.assertRaises(ConfigError):
                parse_user_ids(bad)

    def test_fixed_offset_has_no_dst(self):
        tz = parse_timezone("UTC+3")
        for month in (1, 7):  # зимой и летом — одинаково +3
            self.assertEqual(datetime(2026, month, 1, tzinfo=timezone.utc).astimezone(tz).utcoffset(), timedelta(hours=3))
        self.assertEqual(parse_timezone("UTC-05:30").utcoffset(None), -timedelta(hours=5, minutes=30))
        self.assertEqual(str(parse_timezone("Etc/UTC")), "Etc/UTC")  # имена поясов IANA тоже поддерживаются
        for bad in ("UTC+15", "UTC+3:99", "GMT+3", "Mars/Base"):
            with self.assertRaises(ConfigError):
                parse_timezone(bad)

    def test_default_timezone_is_utc3(self):
        self.write_env(f"BOT_TOKEN={BOT}\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        self.assertEqual(load_config(self.env, self.ini).timezone.utcoffset(None), timedelta(hours=3))

    def test_accounts_validation(self):
        self.write_env(f"BOT_TOKEN={BOT}\nALLOWED_USER_IDS=11,22\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        bad = [
            "[accounts]\n11 = Анна Иванова\n",                        # у 22 нет имени
            "[accounts]\n11 = Анна\n22 = анна\n",                    # одинаковые имена
            "[accounts]\n11 = ../etc\n22 = Пётр\n",                  # выход из папки
            "[accounts]\n11 = Анна/Иванова\n22 = Пётр\n",
            "[accounts]\n11 = .скрытая\n22 = Пётр\n",
            "[accounts]\nanna = Анна\n22 = Пётр\n",                  # ключ не id
            "[accounts]\n11 = " + "А" * 61 + "\n22 = Пётр\n",
        ]
        for text in bad:
            with self.subTest(text=text):
                self.ini.write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(self.env, self.ini)

    def test_parse_env_quotes(self):
        with self.assertRaises(ConfigError):
            parse_env('BOT_TOKEN="x"')


if __name__ == "__main__":
    unittest.main()


class MassTablesConfigTest(unittest.TestCase):
    """reference_mass.ini проверяется при старте; ошибка — бот не запускается."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.env = self.dir / ".env"
        self.ini = self.dir / "config.ini"

    def tearDown(self):
        self.tmp.cleanup()

    def write_env(self, text):
        self.env.write_text(text, encoding="utf-8")
        os.chmod(self.env, 0o600)

    def load(self, mass_text):
        self.write_env(f"BOT_TOKEN={BOT}\nALLOWED_USER_IDS=11\nCLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")
        self.ini.write_text("[accounts]\n11 = Анна Иванова\n", encoding="utf-8")
        mass_file = self.dir / "m.ini"
        if mass_text is not None:
            mass_file.write_text(mass_text, encoding="utf-8")
        return load_config(self.env, self.ini, mass_file)

    def test_project_tables_load(self):
        from bot import paths
        cfg = self.load(paths.MASS_FILE.read_text(encoding="utf-8"))
        self.assertIn("plate", cfg.mass.supports)

    def test_missing_or_broken_file_refuses_to_start(self):
        for text in (None, "[supports]\nplate = x | тарелка\n"):
            with self.assertRaises(ConfigError):
                self.load(text)
