import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from bot import paths
from bot import setup_wizard as w
from bot.config import load_config

BOT = "1234567890:" + "A" * 35
CLAUDE = "sk-ant-oat01-" + "b" * 90


class EnvTest(unittest.TestCase):
    def test_set_values_keeps_comments(self):
        text = "# комментарий\nBOT_TOKEN=\n# ещё\nALLOWED_USER_IDS=1\n"
        out = w.set_env_values(text, {"BOT_TOKEN": BOT, "CLAUDE_CODE_OAUTH_TOKEN": CLAUDE})
        self.assertEqual(out, f"# комментарий\nBOT_TOKEN={BOT}\n# ещё\nALLOWED_USER_IDS=1\n"
                              f"CLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n")

    def test_commented_key_not_replaced(self):
        out = w.set_env_values("# BOT_TOKEN=old\n", {"BOT_TOKEN": BOT})
        self.assertEqual(out, f"# BOT_TOKEN=old\nBOT_TOKEN={BOT}\n")

    def test_write_private_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("x")
            os.chmod(p, 0o644)
            w.write_private(p, "y\n")
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            self.assertEqual(p.read_text(), "y\n")


class IniDocTest(unittest.TestCase):
    TEXT = ("[bot]\ntimezone = UTC+3\n\n[accounts]\n# комментарий\n1 = Анна\n\n"
            "# Цели на день\n[goals.1]\nkcal = 1-2\nprotein = 1-2\n\n# про энергию\n[energy]\nmin_points = 21\n")

    def test_set_existing_and_new_key(self):
        doc = w.IniDoc(self.TEXT)
        doc.set("bot", "timezone", "Europe/Berlin")
        doc.set("accounts", "2", "Пётр")
        ini = w.read_ini(doc.text())
        self.assertEqual(ini["bot"]["timezone"], "Europe/Berlin")
        self.assertEqual(dict(ini["accounts"]), {"1": "Анна", "2": "Пётр"})
        self.assertIn("# комментарий\n1 = Анна\n2 = Пётр\n\n# Цели на день\n[goals.1]", doc.text())

    def test_remove_account_keeps_comments_of_next_section(self):
        doc = w.IniDoc(self.TEXT)
        w.remove_account(doc, "1")
        text = doc.text()
        self.assertNotIn("[goals.1]", text)
        self.assertNotIn("1 = Анна", text)
        self.assertIn("# про энергию\n[energy]", text)
        self.assertIn("# комментарий", text)

    def test_key_into_section_with_only_comments(self):
        doc = w.IniDoc("[accounts]\n# комментарий\n\n# --- раздел ---\n\n[x]\n")
        doc.set("accounts", "5", "Ия")
        self.assertEqual(doc.text(), "[accounts]\n# комментарий\n5 = Ия\n\n# --- раздел ---\n\n[x]\n")

    def test_edit_without_energy_removes_it(self):
        doc = w.IniDoc(self.TEXT)
        w.add_account(doc, "1", "Анна", "1-2", "1-2", {"sex": "ж", "height_cm": "170", "birth_date": "1990-01-01"})
        w.add_account(doc, "1", "Анна Б", "3-4", "1-2")
        ini = w.read_ini(doc.text())
        self.assertFalse(ini.has_section("energy.1"))
        self.assertEqual(ini["accounts"]["1"], "Анна Б")
        self.assertEqual(ini["goals.1"]["kcal"], "3-4")

    def test_new_section_after_same_prefix(self):
        doc = w.IniDoc(self.TEXT)
        w.add_account(doc, "2", "Пётр", "1800-2200", "90-140", {"sex": "м", "height_cm": "175", "birth_date": "1990-01-01"})
        text = doc.text()
        self.assertLess(text.index("[goals.1]"), text.index("[goals.2]"))
        self.assertLess(text.index("[goals.2]"), text.index("# про энергию"))
        ini = w.read_ini(text)
        self.assertEqual(ini["goals.2"]["kcal"], "1800-2200")
        self.assertEqual(ini["energy.2"]["birth_date"], "1990-01-01")
        self.assertEqual(ini["energy.2"]["sex"], "м")


class ShippedConfigTest(unittest.TestCase):
    """Мастер на настоящем шаблоне: пример аккаунта убирается, новый проходит load_config."""

    def test_replace_placeholder(self):
        original = paths.CONFIG_FILE.read_text(encoding="utf-8")
        doc = w.IniDoc(original)
        w.add_account(doc, "555", "Мария Сидорова", "1600-2000", "80-120")
        w.remove_account(doc, w.PLACEHOLDER_ID)
        text = doc.text()
        self.assertNotIn(w.PLACEHOLDER_ID, text)
        # новые строки — на месте примера: ключ после комментария [accounts], цели — до [energy]
        self.assertIn("в logs/bot.log.\n555 = Мария Сидорова\n", text)
        self.assertLess(text.index("[goals.555]"), text.index("[energy]"))
        self.assertEqual(len(text.splitlines()), len(original.splitlines()) - 5)  # +5 нового аккаунта, −10 примера
        self.assertIn("[lookup]", text)
        with tempfile.TemporaryDirectory() as d:
            env, ini = Path(d) / ".env", Path(d) / "config.ini"
            w.write_private(env, w.set_env_values(paths.safe_path(".env.example").read_text(encoding="utf-8"),
                                                  {"BOT_TOKEN": BOT, "CLAUDE_CODE_OAUTH_TOKEN": CLAUDE,
                                                   "ALLOWED_USER_IDS": "555"}))
            ini.write_text(text, encoding="utf-8")
            cfg = load_config(env, ini)
        self.assertEqual(dict(cfg.accounts), {555: "Мария Сидорова"})
        self.assertEqual(cfg.goals[555].kcal, (1600.0, 2000.0))
        self.assertNotIn(555, cfg.energy_accounts)


class GirthsTemplateTest(unittest.TestCase):
    def test_template_is_read_by_model(self):
        from bot.energy.tdee import girths
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a" / "измерения тела.csv"
            w.write_girths_template(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(girths.read_sessions(path), [])          # только заголовок и комментарии
            with path.open("a", encoding="utf-8") as f:
                f.write("2026-01-15,08:00,талия_пупок,см,92.5,92.0,92.8,\n2026-01-15,08:00,шея,см,40.0,40.5,,\n")
            (session,) = girths.read_sessions(path)
            self.assertAlmostEqual(session.values["талия_пупок"], 92.5)
            self.assertAlmostEqual(session.values["шея"], 40.25)
            with self.assertRaises(FileExistsError):                  # существующий файл не перезаписывается
                w.write_girths_template(path)

    def test_missing_only_for_men_without_file(self):
        ini = w.read_ini("[accounts]\n1 = Анна\n2 = Пётр\n3 = Иван\n"
                         "[energy.1]\nsex = ж\nheight_cm = 165\n[energy.2]\nheight_cm = 180\n"
                         "[energy.3]\nsex = м\nheight_cm = 175\n")
        with tempfile.TemporaryDirectory() as d:
            w.write_girths_template(Path(d) / "Иван" / "измерения тела.csv")
            self.assertEqual([n for n, _ in w.missing_girths(ini, base=Path(d))], ["Пётр"])


class ServiceStopTest(unittest.TestCase):
    """Пока бот запущен, getUpdates отдаёт ему сообщения — мастер останавливает его и потом запускает."""

    def setUp(self):
        self.calls = []
        active = {"caloriebot.service", "caloriebot-dev.service"}

        def run(cmd):
            self.calls.append(cmd)
            out = "active" if cmd[1] == "is-active" and cmd[2] in active else "inactive"
            return mock.Mock(returncode=0, stdout=out + "\n")

        def sudo(cmd):
            self.calls.append(cmd)
            return True

        patches = [mock.patch.object(w, "_run", side_effect=run), mock.patch.object(w, "_sudo", side_effect=sudo),
                   mock.patch.object(w.sys, "platform", "linux"),
                   mock.patch.object(w.shutil, "which", return_value="/usr/bin/systemctl"),
                   mock.patch("builtins.print")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(w._stopped.clear)

    def test_stop_and_restart_only_service(self):
        with mock.patch.object(w, "yes", return_value=True):
            self.assertTrue(w.free_updates())
        stops = [c[2] for c in self.calls if c[1] == "stop"]
        self.assertEqual(stops, ["caloriebot.service", "caloriebot-dev.service"])
        w.restart_stopped()
        starts = [c[2] for c in self.calls if c[1] == "start"]
        self.assertEqual(starts, ["caloriebot.service"])     # ручной run_dev.sh обратно не запускается
        self.assertEqual(w._stopped, [])

    def test_declined(self):
        with mock.patch.object(w, "yes", return_value=False):
            self.assertFalse(w.free_updates())
        self.assertFalse([c for c in self.calls if c[1] == "stop"])

    def test_restart_on_exit_even_after_ctrl_c(self):
        w._stopped.append("caloriebot.service")
        with mock.patch.object(w, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                w.main()
        self.assertIn(["systemctl", "start", "caloriebot.service"], self.calls)


class HelpersTest(unittest.TestCase):
    def test_sudo(self):
        with mock.patch.object(w.subprocess, "run", return_value=mock.Mock(returncode=1)) as run:
            self.assertFalse(w._sudo(["systemctl", "stop", "caloriebot.service"]))
        self.assertEqual(run.call_args.args[0], ["sudo", "systemctl", "stop", "caloriebot.service"])

    def test_archive_name(self):
        self.assertEqual(w.archive_name_from("Анна", "Иванова"), "Анна Иванова")
        self.assertEqual(w.archive_name_from("John 🍕", "O'Neil_2"), "John ONeil")
        self.assertEqual(w.archive_name_from("123", ""), "")

    def test_suggested_username(self):
        name = w.suggest_username()
        self.assertRegex(name, r"^[a-z][a-z0-9_]{4,31}$")   # правила логинов Telegram: 5–32 символа
        self.assertTrue(name.endswith("_bot"))
        self.assertNotEqual(name, w.suggest_username())
        self.assertIn(name, w.botfather_help(name))

    def test_ranges(self):
        self.assertTrue(w.valid_range("1800-2200"))
        self.assertTrue(w.valid_range(" 90 - 140 "))
        self.assertFalse(w.valid_range("2200-1800"))
        self.assertFalse(w.valid_range("2000"))

    def test_senders(self):
        upd = [
            {"update_id": 1, "message": {"date": 50, "chat": {"type": "private"}, "from": {"id": 7}}},
            {"update_id": 2, "message": {"date": 200, "chat": {"type": "group"}, "from": {"id": 8}}},
            {"update_id": 3, "message": {"date": 200, "chat": {"type": "private"}, "from": {"id": 9, "is_bot": True}}},
            {"update_id": 4, "message": {"date": 200, "chat": {"type": "private"},
                                         "from": {"id": 10, "first_name": "Анна", "username": "anna"}}},
        ]
        found = w.senders(upd, since=100)
        self.assertEqual([u["id"] for _, u in found], [10])
        self.assertEqual(w.describe_user(found[0][1]), "Анна @anna (id 10)")


class TelegramErrorsTest(unittest.TestCase):
    def call_with(self, exc):
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(w.SetupError) as cm:
                w.telegram_call(BOT, "getMe")
        self.assertNotIn(BOT, str(cm.exception))
        self.assertNotIn(BOT.split(":")[1], str(cm.exception))
        return str(cm.exception)

    def test_401(self):
        body = io.BytesIO(json.dumps({"ok": False, "error_code": 401}).encode())
        err = urllib.error.HTTPError(f"https://api.telegram.org/bot{BOT}/getMe", 401, "x", {}, body)
        self.assertIn("401", self.call_with(err))

    def test_409(self):
        body = io.BytesIO(json.dumps({"ok": False, "error_code": 409}).encode())
        err = urllib.error.HTTPError(f"https://api.telegram.org/bot{BOT}/getMe", 409, "x", {}, body)
        self.assertIn("остановите", self.call_with(err))

    def test_network(self):
        self.assertIn("нет связи", self.call_with(urllib.error.URLError(f"fail bot{BOT}")))


if __name__ == "__main__":
    unittest.main()
