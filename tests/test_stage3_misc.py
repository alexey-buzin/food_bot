"""Этап 3: проверки поиска, профиль инструментов, команды, файл памяти, шаблон."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from aiogram.types import Update

from bot import app, render
from bot.archive import MEMORY_CSV, MEMORY_MD, ArchiveWriter
from bot.claude_runner import ClaudeError, ClaudeRunner, claude_argv
from bot.config import Goals
from bot.diary import Diary, Item
from bot.lookup import validate
from bot.memory import Memory, norm_key
from bot.nutrition import Params, Portion, summarize
from tests.helpers import ME, TempDb, make_config, message

FAKE = str(Path(__file__).with_name("fake_claude.py"))


def good(**kw):
    d = {"found": True, "product_name": "x", "per100": {"kcal": 121, "protein": 15, "fat": 5, "carbs": 3},
         "basis": "as_eaten", "source_domain": "www.example.org"}
    d["per100"].update(kw.pop("per100", {}))
    d.update(kw)
    return d


class LookupValidateTest(unittest.TestCase):
    def test_ok(self):
        found, _ = validate(good(), (120, 16, 5, 3))
        self.assertEqual((found.per100, found.domain), ((121, 15, 5, 3), "example.org"))

    def test_rejections(self):
        cases = {
            "не найдено": good(found=False),
            "0 ккал": good(per100={"kcal": 0, "protein": 0, "fat": 0, "carbs": 0}),
            "несогласованные Б/Ж/У": good(per100={"kcal": 500}),
            "вне диапазона": good(per100={"protein": 150}),
            "далеко от типичного": good(per100={"kcal": 400, "protein": 10, "fat": 30, "carbs": 25}),
            "плохой домен": good(source_domain="javascript:alert(1)"),
        }
        for name, data in cases.items():
            with self.subTest(name):
                found, reason = validate(data, (120, 16, 5, 3))
                self.assertIsNone(found)
                self.assertTrue(reason)


class ToolProfileTest(unittest.TestCase):
    def test_argv_tools(self):
        argv = claude_argv("sonnet", {}, ("WebSearch", "WebFetch"))
        self.assertEqual(argv[argv.index("--tools") + 1], "WebSearch,WebFetch")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "12")
        self.assertEqual(claude_argv("sonnet", {})[claude_argv("sonnet", {}).index("--tools") + 1], "")

    def test_init_check_is_set_based(self):
        runner = ClaudeRunner(make_config(), argv_override=[sys.executable, FAKE, "ok"])
        # Оценка без инструментов проходит; если же ждём поисковые инструменты, а их нет — нарушение.
        asyncio.run(runner.run(Path("/unused"), {}, "x", 10))
        with self.assertRaises(ClaudeError) as ctx:
            asyncio.run(runner.run(Path("/unused"), {}, "x", 10, tools=("WebSearch",)))
        self.assertEqual(ctx.exception.kind, "sandbox_violation")


class MemoryTest(unittest.TestCase):
    def test_candidates_and_isolation(self):
        with TempDb() as db:
            m = Memory(db)
            m.upsert(ME, "Творог 5%", "Простоквашино", (121, 16, 5, 3), "as_eaten", "label", "dairy")
            m.upsert(ME, "Хлеб Бородинский", None, (208, 7, 1, 40), "as_eaten", "label", "other")
            m.upsert(222, "Творог 9%", None, (160, 16, 9, 2), "as_eaten", "label", "dairy")
            names = [r["name"] for r in m.candidates(ME, "съел творога простоквашино")]
            self.assertEqual(names, ["Творог 5%"])  # чужая память не попадает
            self.assertIsNone(m.get(ME, 3))

    def test_web_does_not_overwrite_label(self):
        with TempDb() as db:
            m = Memory(db)
            pid = m.upsert(ME, "Творог", "П", (121, 16, 5, 3), "as_eaten", "label", "dairy")
            self.assertEqual(m.upsert(ME, "творог", "п", (200, 1, 1, 1), "as_eaten", "web", "dairy", "x.org"), pid)
            self.assertEqual(m.get(ME, pid)["per100_kcal"], 121)
            self.assertEqual(norm_key("Творог  5%", "П"), "творог 5|п")


class CommandsTest(unittest.TestCase):
    def feed(self, db, *texts):
        async def go():
            bot, dp, _, _ = app.build(make_config(), db)
            for i, text in enumerate(texts):
                cmd = text.split()[0]
                msg = message(ME, text=text, message_id=100 + i,
                              entities=[{"type": "bot_command", "offset": 0, "length": len(cmd)}])
                await dp.feed_update(bot, Update.model_validate({"update_id": i + 1, "message": msg}))
            await bot.session.close()
        asyncio.run(go())
        return [json.loads(r[0]) for r in db.conn.execute("SELECT payload FROM outbox ORDER BY id")]

    def test_undo_memory_today(self):
        with TempDb() as db:
            d, m = Diary(db), Memory(db)
            from bot.days import diary_date
            from bot.db import now
            today = diary_date(now(), make_config().timezone, 4)
            d.create_entry(ME, today, now(), [Item("Гречка", 150, False, 165, 6, 1.5, 31.5, per100=(110, 4, 1, 21),
                                                   cv_content=0.15)])
            m.upsert(ME, "Творог", None, (121, 16, 5, 3), "as_eaten", "label", "dairy")
            m.upsert(ME, "Хлеб", None, (208, 7, 1, 40), "as_eaten", "label", "other")
            out = self.feed(db, "/today", "/memory", "/memory хлеб", "/memory_del 1", "/undo", "/undo")
            self.assertIn("Накоплено: 165 ккал", out[0]["text"])
            self.assertEqual(out[0]["rich"]["table"]["rows"][0][0], "Гречка")
            self.assertIn("1. Творог — 121 ккал, Б 16.0, Ж 5.0, У 3.0 на 100 г — этикетка", out[1]["text"])
            self.assertTrue(out[2]["text"].startswith("2. Хлеб — 208 ккал"))    # тот же номер, что в полном списке
            self.assertNotIn("Творог", out[2]["text"])
            self.assertTrue(out[3]["text"].startswith("Такой команды нет."))  # /memory_del больше нет
            self.assertIn("Удалена запись", out[4]["text"])
            self.assertEqual(out[5]["text"], "Удалять нечего: записей нет.")
            self.assertEqual(len(m.all(ME)), 2)

    def test_undo_memory_change_asks_first(self):
        with TempDb() as db:
            m = Memory(db)
            pid = m.upsert(ME, "Творог", None, (121, 18, 0.6, 3), "as_eaten", "label", "dairy")
            m.apply(ME, {"op": "update", "product_id": pid, "name": "Творог", "brand": "Простоквашино",
                         "full_name": "Рассыпчатый 5%", "per100": [121, 16, 5, 3], "set_default": True},
                    outbox_key="result:77")
            self.assertEqual((m.get(ME, pid)["per100_protein"], m.get(ME, pid)["is_default"]), (16, 1))
            out = self.feed(db, "/undo")
            self.assertTrue(out[0]["text"].startswith("Откатить изменение памяти от "))
            self.assertIn("→ Творог: 121 ккал, Б 18.0", out[0]["text"])
            self.assertEqual([b[0] for b in out[0]["buttons"]], ["Да", "Нет"])
            self.assertEqual(m.get(ME, pid)["per100_protein"], 16)         # до «да» ничего не меняется
            q = db.conn.execute("SELECT * FROM questions WHERE action = 'memory_undo'").fetchone()
            self.assertEqual(json.loads(q["proposal"]), {"change_id": 1})


class UndoByReplyTest(unittest.TestCase):
    def test_undo_specific_entry(self):
        with TempDb() as db:
            d = Diary(db)
            from bot.db import now
            base = dict(chat_id=ME, user_id=ME, sent_at=now(), local_date="2026-09-23", kind="text")
            first = db.add_incoming(job_type="estimate", message_id=10, text="творог", **base)
            second = db.add_incoming(job_type="estimate", message_id=11, text="творог ещё раз", **base)
            third = db.add_incoming(job_type="estimate", message_id=12, text="йогурт", **base)
            item = lambda n: [Item(n, 100, False, 100, 10, 1, 5, per100=(100, 10, 1, 5), cv_content=0.1)]  # noqa: E731
            e1, e2, e3 = (d.create_entry(ME, "2026-09-23", now(), item(n), incoming_id=i)
                          for n, i in (("Творог", first), ("Творог", second), ("Йогурт", third)))
            # Ответ бота на второе сообщение (job 2) отправлен как сообщение 501.
            db.enqueue(ME, "sendMessage", {"text": "расчёт"}, "result:2")
            db.outbox_sent(1, 501)
            reply_to_bot = message(ME, text="/undo", message_id=200, reply_to_message=message(ME, text="x", message_id=501),
                                   entities=[{"type": "bot_command", "offset": 0, "length": 5}])
            reply_to_own = message(ME, text="/undo", message_id=201, reply_to_message=message(ME, text="йогурт", message_id=12),
                                   entities=[{"type": "bot_command", "offset": 0, "length": 5}])
            again = message(ME, text="/undo", message_id=202, reply_to_message=message(ME, text="x", message_id=501),
                            entities=[{"type": "bot_command", "offset": 0, "length": 5}])
            nothing = message(ME, text="/undo", message_id=203, reply_to_message=message(ME, text="?", message_id=999),
                              entities=[{"type": "bot_command", "offset": 0, "length": 5}])

            async def go():
                bot, dp, _, _ = app.build(make_config(), db)
                for i, m in enumerate((reply_to_bot, reply_to_own, again, nothing)):
                    await dp.feed_update(bot, Update.model_validate({"update_id": i + 1, "message": m}))
                await bot.session.close()
            asyncio.run(go())
            status = {e: d.get_entry(ME, e).status for e in (e1, e2, e3)}
            self.assertEqual(status, {e1: "active", e2: "deleted", e3: "deleted"})  # удалены именно выбранные
            texts = [json.loads(r[0])["text"] for r in db.conn.execute("SELECT payload FROM outbox WHERE id > 1 ORDER BY id")]
            self.assertIn("Удалена запись", texts[0])
            self.assertIn("Йогурт", texts[1])
            self.assertEqual(texts[2], "Эта запись уже удалена.")
            self.assertEqual(texts[3], "К этому сообщению не относится ни одна запись.")


class ArchiveMemoryTest(unittest.TestCase):
    def test_memory_files_written(self):
        with TempDb() as db, tempfile.TemporaryDirectory() as tmp:
            Memory(db).upsert(ME, "Творог 5%", "Простоквашино", (121, 16, 5, 3), "as_eaten", "label", "dairy")
            ArchiveWriter(db, Diary(db), make_config(), base=Path(tmp)).flush()
            folder = Path(tmp) / "Тест Первый"
            csv_text = (folder / MEMORY_CSV).read_text(encoding="utf-8")
            self.assertTrue(csv_text.startswith("name,brand,full_name,is_default,kcal_100g"))
            self.assertIn("Творог 5%,Простоквашино,,0,121.0,16.0,5.0,3.0,as_eaten,label", csv_text)
            self.assertIn("| Творог 5% |  | Простоквашино |  | 121 |", (folder / MEMORY_MD).read_text(encoding="utf-8"))
            self.assertEqual(db.get_state(f"memory_dirty:{ME}"), "0")


class RenderTest(unittest.TestCase):
    def test_html_escaped_and_goal_exceeded(self):
        p = Portion("<b>Торт</b> & co", 1000, "stated", "as_eaten", {"kcal": 300, "protein": 5, "fat": 15, "carbs": 40},
                    "as_eaten", 0.2)
        s = summarize([p], Params())
        reply = render.food_reply(s, s)
        # В rich-сообщении название — простая строка (не разметка), целиком.
        self.assertEqual(reply.rich["table"]["rows"][0][0], "<b>Торт</b> & co")
        from bot.outbox import build_rich
        msg = build_rich(reply.rich)
        self.assertTrue(msg.skip_entity_detection)
        cell = msg.blocks[len(reply.rich["before"])].cells[1][0]
        self.assertEqual(cell.text, "<b>Торт</b> & co")   # отправляется как текст, не как HTML
        self.assertIsNone(getattr(msg, "html", None))


if __name__ == "__main__":
    unittest.main()
