import asyncio
import csv
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from bot import paths
from bot.archive import TOTALS_CSV, TOTALS_MD, ArchiveWriter, md_text
from bot.diary import Diary, Item
from bot.photos import PhotoFetcher
from tests.helpers import ALT, ME, TempDb, make_config

D = "2026-09-22"
T = int(datetime(2026, 9, 22, 9, 15, tzinfo=timezone.utc).timestamp())  # 12:15 по UTC+3


def item(name, grams, kcal, est=False):
    return Item(name, grams, est, kcal, 10.0, 5.0, 20.0)


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self._ctx = TempDb()
        self.db = self._ctx.__enter__()
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.diary = Diary(self.db)
        self.writer = ArchiveWriter(self.db, self.diary, make_config(), base=self.base)

    def tearDown(self):
        self._ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def folder(self, name="Тест Первый"):
        return self.base / name

    def day_file(self, kind, name="Тест Первый", day=D):
        return self.folder(name) / "по дням" / day / f"{day} {kind}.md"

    def msg(self, user=ME, message_id=1, text="овсянка на молоке", **extra):
        fields = dict(chat_id=user, message_id=message_id, user_id=user, sent_at=T, local_date=D, kind="text", text=text)
        fields.update(extra)
        return self.db.add_incoming(**fields)

    def test_day_files_and_totals(self):
        inc = self.msg()
        self.diary.create_entry(ME, D, T, [item("Овсянка на молоке", 250, 280, est=True), item("Банан", 120, 107)],
                                incoming_id=inc)
        self.assertEqual(self.writer.flush(), 1)
        messages = self.day_file("сообщения").read_text(encoding="utf-8")
        self.assertIn("### 12:15", messages)
        self.assertIn("овсянка на молоке", messages)
        summary = self.day_file("итог").read_text(encoding="utf-8")
        self.assertIn("| 12:15 | Овсянка на молоке | ~250 | 280 |", summary)
        self.assertIn("**387**", summary)
        self.assertTrue((self.folder() / TOTALS_MD).exists())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM archive_dirty").fetchone()[0], 0)

    def test_csv_is_pandas_default_friendly(self):
        """Формат, который pd.read_csv читает без параметров: запятая, точка, UTF-8 без BOM, \\n."""
        self.diary.create_entry(ME, D, T, [item("Гречка", 150, 165.4)])
        self.diary.create_entry(ME, "2026-09-23", T + 86400, [item("Творог", 100, 120)])
        self.writer.flush()
        raw = (self.folder() / TOTALS_CSV).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw)
        rows = list(csv.reader(raw.decode("utf-8").splitlines()))
        self.assertEqual(rows[0], ["date", "kcal", "protein_g", "fat_g", "carbs_g", "entries", "weight_kg"])
        self.assertEqual(rows[1], ["2026-09-22", "165", "10.0", "5.0", "20.0", "1", ""])
        self.assertEqual([r[0] for r in rows[1:]], ["2026-09-22", "2026-09-23"])
        for r in rows[1:]:
            [float(x) for x in r[1:6]]  # все числа — с точкой, парсятся (вес пуст: в эти дни не взвешивались)

    def test_correction_and_deletion_rebuild(self):
        inc = self.msg()
        eid = self.diary.create_entry(ME, D, T, [item("Котлета", 100, 250)], incoming_id=inc)
        self.writer.flush()
        self.diary.correct_entry(ME, eid, [item("Котлета", 200, 500)])
        self.writer.flush()
        self.assertIn("| 12:15 | Котлета | 200 | 500 |", self.day_file("итог").read_text(encoding="utf-8"))
        self.diary.delete_entry(ME, eid)
        self.writer.flush()
        self.assertIn("Записей нет.", self.day_file("итог").read_text(encoding="utf-8"))
        self.assertIn("_запись удалена_", self.day_file("сообщения").read_text(encoding="utf-8"))
        rows = (self.folder() / TOTALS_CSV).read_text(encoding="utf-8").splitlines()
        self.assertEqual(rows, ["date,kcal,protein_g,fat_g,carbs_g,entries,weight_kg"])  # день пропал из итогов

    def test_accounts_written_to_own_folders_only(self):
        self.msg(ME, text="моё")
        self.msg(ALT, text="чужое")
        self.diary.create_entry(ALT, D, T, [item("Чужой обед", 300, 900)])
        self.writer.flush()
        mine = self.day_file("сообщения").read_text(encoding="utf-8")
        theirs = self.day_file("сообщения", "Тест Второй").read_text(encoding="utf-8")
        self.assertIn("моё", mine)
        self.assertNotIn("чужое", mine)
        self.assertIn("чужое", theirs)
        self.assertNotIn("Чужой обед", self.day_file("итог").read_text(encoding="utf-8"))
        self.assertIn("900", (self.folder("Тест Второй") / TOTALS_CSV).read_text(encoding="utf-8"))

    def test_recipes_in_own_folder_separately_from_products(self):
        from bot.memory import Memory
        mem = Memory(self.db)
        mem.upsert(ME, "Творог", None, (121, 18, 0.6, 3), "as_eaten", "label", "dairy")
        mem.apply(ME, {"op": "add", "name": "Плов", "brand": None, "full_name": None, "per100": [194, 6.5, 10.1, 19.4],
                       "recipe": {"cooked_grams": 2100, "ingredients": [{"name": "Рис", "grams": 500, "kcal": 1720}]}})
        mem.apply(ALT, {"op": "add", "name": "Суп", "brand": None, "full_name": None, "per100": [40, 2, 1, 5],
                        "recipe": {"cooked_grams": 3000, "ingredients": []}})
        self.writer.flush()
        products = (self.folder() / "память о продуктах.md").read_text(encoding="utf-8")
        recipes = (self.folder() / "память о рецептах.md").read_text(encoding="utf-8")
        self.assertIn("Творог", products)
        self.assertNotIn("Плов", products)
        self.assertIn("| Плов |", recipes)
        self.assertIn("Рис 500 г", recipes)
        self.assertNotIn("Суп", recipes)                                   # чужой рецепт — в чужой папке
        self.assertIn("Суп", (self.folder("Тест Второй") / "память о рецептах.csv").read_text(encoding="utf-8"))

    def test_edit_and_markdown_escaping(self):
        self.msg(text="# не заголовок *и* [не ссылка](x)")
        self.msg(text="правка", edit_date=T + 300)
        self.writer.flush()
        text = self.day_file("сообщения").read_text(encoding="utf-8")
        self.assertIn("### 12:20 — правка сообщения от 12:15", text)
        self.assertIn("\\# не заголовок \\*и\\* \\[не ссылка\\](x)", text)

    def test_night_times_show_calendar_date(self):
        night = T + 14 * 3600  # 12:15 + 14 ч = 02:15 следующих календарных суток, но тот же день дневника
        inc = self.msg(message_id=5, text="ночной перекус", sent_at=night)
        self.diary.create_entry(ME, D, night, [item("Сыр", 30, 110)], incoming_id=inc)
        self.writer.flush()
        self.assertIn("### 02:15 (23.09)", self.day_file("сообщения").read_text(encoding="utf-8"))
        self.assertIn("| 02:15 (23.09) | Сыр |", self.day_file("итог").read_text(encoding="utf-8"))

    def test_atomic_write_leaves_no_temp_files(self):
        self.msg()
        self.writer.flush()
        leftovers = [p for p in self.base.rglob("*") if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_md_text_multiline(self):
        self.assertEqual(md_text("a\n- b"), "a  \n\\- b")


class PhotoToArchiveTest(unittest.TestCase):
    class StubBot:
        async def get_file(self, file_id):
            class F:
                file_size = 10
                file_path = "photos/x.jpg"
            return F()

        async def download_file(self, file_path, destination, timeout):
            Path(destination).write_bytes(b"\xff\xd8jpeg")

    def test_photo_goes_to_day_folder_and_linked(self):
        with TempDb() as db, tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = make_config()
            db.add_incoming(chat_id=ME, message_id=8, user_id=ME, sent_at=T, local_date=D, kind="photo",
                            photo_file_id="f", photo_status="pending", text="обед")
            fetcher = PhotoFetcher(db, self.StubBot(), config, base=base)
            (row,) = db.due_photos()
            asyncio.run(fetcher._fetch(row))
            photo = base / "Тест Первый" / "по дням" / D / "фото" / "12-15-00_8.jpg"
            self.assertEqual(photo.read_bytes(), b"\xff\xd8jpeg")
            self.assertEqual([p.name for p in photo.parent.iterdir()], [photo.name])  # временного .part не осталось
            ArchiveWriter(db, Diary(db), config, base=base).flush()
            text = (base / "Тест Первый" / "по дням" / D / f"{D} сообщения.md").read_text(encoding="utf-8")
            self.assertIn("![фото](фото/12-15-00_8.jpg)", text)
            self.assertIn("обед", text)


class ArchivePathTest(unittest.TestCase):
    def test_escape_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertEqual(paths.archive_path("Анна Иванова", "по дням", base=base),
                             base.resolve() / "Анна Иванова" / "по дням")
            for folder in ("..", "a/b", "", ".скрытая", "Анна.."):
                with self.assertRaises((paths.ArchiveNameError, paths.PathEscapeError)):
                    paths.archive_path(folder, base=base)
            with self.assertRaises(paths.PathEscapeError):
                paths.archive_path("Анна", "..", "Пётр", base=base)
            (base / "Анна").symlink_to("/etc")
            with self.assertRaises(paths.PathEscapeError):
                paths.archive_path("Анна", "passwd", base=base)


if __name__ == "__main__":
    unittest.main()
