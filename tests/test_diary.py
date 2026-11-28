import json
import unittest

from bot.diary import Diary, InvalidItem, Item, NotFound
from tests.helpers import ALT, ME, TempDb

D = "2026-09-23"


def item(name="Гречка", grams=150, est=False, kcal=165, p=6.0, f=1.5, c=33.0):
    return Item(name, grams, est, kcal, p, f, c)


class DiaryTest(unittest.TestCase):
    def setUp(self):
        self._ctx = TempDb()
        self.db = self._ctx.__enter__()
        self.diary = Diary(self.db)

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def dirty(self):
        return {tuple(r) for r in self.db.conn.execute("SELECT owner_id, local_date FROM archive_dirty")}

    def test_create_and_read(self):
        eid = self.diary.create_entry(ME, D, 1000, [item(), item("Котлета", 100, True, 250, 15, 18, 8)])
        entry = self.diary.get_entry(ME, eid)
        self.assertEqual((entry.version, entry.status, len(entry.items)), (1, "active", 2))
        self.assertEqual(entry.totals.kcal, 415)
        self.assertTrue(entry.items[1].grams_estimated)
        self.assertEqual(self.dirty(), {(ME, D)})

    def test_correct_delete_restore_keep_history(self):
        eid = self.diary.create_entry(ME, D, 1000, [item()])
        self.assertEqual(self.diary.correct_entry(ME, eid, [item(grams=200, kcal=220)]), 2)
        self.assertTrue(self.diary.delete_entry(ME, eid))
        self.assertFalse(self.diary.delete_entry(ME, eid))  # повторное удаление — без изменений
        self.assertTrue(self.diary.restore_entry(ME, eid))
        revs = self.diary.revisions(ME, eid)
        self.assertEqual([r["action"] for r in revs], ["created", "corrected", "deleted", "restored"])
        self.assertEqual(json.loads(revs[0]["items_json"])[0]["grams"], 150)  # старая версия сохранена
        self.assertEqual(json.loads(revs[1]["items_json"])[0]["grams"], 200)
        self.assertEqual(self.diary.get_entry(ME, eid).version, 4)

    def test_deleted_excluded_from_totals(self):
        e1 = self.diary.create_entry(ME, D, 1000, [item(kcal=100)])
        self.diary.create_entry(ME, D, 2000, [item(kcal=300)])
        self.diary.delete_entry(ME, e1)
        self.assertEqual(self.diary.day_totals(ME, D).kcal, 300)
        (day,) = self.diary.totals_by_day(ME)
        self.assertEqual((day.local_date, day.totals.kcal, day.entries), (D, 300, 1))
        self.assertEqual(len(self.diary.entries_of_day(ME, D, include_deleted=True)), 2)

    def test_correction_can_move_to_other_day(self):
        eid = self.diary.create_entry(ME, D, 1000, [item()])
        self.db.conn.execute("DELETE FROM archive_dirty")
        self.diary.correct_entry(ME, eid, [item()], local_date="2026-09-22")
        self.assertEqual(self.dirty(), {(ME, D), (ME, "2026-09-22")})  # оба дня пересоберутся
        self.assertEqual(self.diary.entries_of_day(ME, D), [])

    def test_cannot_correct_deleted(self):
        eid = self.diary.create_entry(ME, D, 1000, [item()])
        self.diary.delete_entry(ME, eid)
        with self.assertRaises(NotFound):
            self.diary.correct_entry(ME, eid, [item()])

    def test_diaries_are_isolated(self):
        mine = self.diary.create_entry(ME, D, 1000, [item(kcal=100)])
        theirs = self.diary.create_entry(ALT, D, 1000, [item(kcal=999)])
        # Чужая запись «не существует», даже по известному id.
        for action in (lambda: self.diary.get_entry(ME, theirs),
                       lambda: self.diary.correct_entry(ME, theirs, [item()]),
                       lambda: self.diary.delete_entry(ME, theirs),
                       lambda: self.diary.restore_entry(ME, theirs),
                       lambda: self.diary.revisions(ME, theirs)):
            with self.assertRaises(NotFound):
                action()
        self.assertEqual(self.diary.day_totals(ME, D).kcal, 100)
        self.assertEqual([e.id for e in self.diary.entries_of_day(ME, D)], [mine])
        self.assertEqual([d.totals.kcal for d in self.diary.totals_by_day(ME)], [100])
        self.assertEqual(self.diary.last_active_entry(ME).id, mine)
        self.assertEqual(self.diary.get_entry(ALT, theirs).totals.kcal, 999)  # у владельца всё на месте

    def test_messages_of_day_isolated_and_without_commands(self):
        base = dict(message_id=1, sent_at=1, local_date=D, edit_date=0)
        self.db.add_incoming(chat_id=ME, user_id=ME, kind="text", text="моё", **base)
        self.db.add_incoming(chat_id=ALT, user_id=ALT, kind="text", text="чужое", **base)
        self.db.add_incoming(chat_id=ME, user_id=ME, kind="command", text="/help", **{**base, "message_id": 2})
        self.assertEqual([m["text"] for m in self.diary.messages_of_day(ME, D)], ["моё"])

    def test_item_validation(self):
        bad = [
            lambda: item(name=""), lambda: item(name="x" * 81), lambda: item(kcal=-1), lambda: item(kcal=float("nan")),
            lambda: item(grams=0), lambda: item(grams=-5), lambda: item(p=True), lambda: item(kcal="100"),
            lambda: item(kcal=5001),
        ]
        for make in bad:
            with self.assertRaises(InvalidItem):
                make()
        self.assertIsNone(item(grams=None).grams)  # граммы могут быть неизвестны
        with self.assertRaises(InvalidItem):
            self.diary.create_entry(ME, D, 1000, [])


if __name__ == "__main__":
    unittest.main()
