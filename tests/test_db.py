import time
import unittest

from tests.helpers import TempDb


def incoming(**over):
    base = dict(chat_id=111, message_id=1, user_id=111, sent_at=1, local_date="2026-09-23", kind="text", text="x")
    base.update(over)
    return base


class DbTest(unittest.TestCase):
    def test_schema_version_and_wal(self):
        with TempDb() as db:
            self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], 20)
            self.assertEqual(db.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_incoming_idempotent(self):
        with TempDb() as db:
            self.assertIsNotNone(db.add_incoming(**incoming()))
            self.assertIsNone(db.add_incoming(**incoming()))  # повтор того же сообщения
            self.assertIsNotNone(db.add_incoming(**incoming(chat_id=222)))  # тот же message_id в другом чате
            self.assertIsNotNone(db.add_incoming(**incoming(edit_date=5)))  # правка сообщения
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM incoming").fetchone()[0], 3)

    def test_kind_constraint(self):
        import sqlite3
        with TempDb() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.add_incoming(**incoming(kind="evil"))

    def test_outbox_flow(self):
        with TempDb() as db:
            self.assertTrue(db.enqueue(111, "sendMessage", {"text": "a"}, "k1"))
            self.assertFalse(db.enqueue(111, "sendMessage", {"text": "a"}, "k1"))  # дедупликация
            (row,) = db.due_outbox()
            db.outbox_retry(row["id"], int(time.time()) + 100, "net")
            self.assertEqual(db.due_outbox(), [])
            self.assertGreater(db.next_outbox_time(), time.time())
            db.conn.execute("UPDATE outbox SET next_attempt_at = 0")
            (row,) = db.due_outbox()
            self.assertEqual(row["attempts"], 1)
            db.outbox_sent(row["id"], 42)
            self.assertEqual(db.due_outbox(), [])
            self.assertIsNone(db.next_outbox_time())

    def test_photo_queue(self):
        with TempDb() as db:
            pid = db.add_incoming(**incoming(kind="photo", photo_file_id="f", photo_status="pending"))
            self.assertEqual(len(db.due_photos()), 1)
            db.photo_retry(pid, int(time.time()) + 100)
            self.assertEqual(db.due_photos(), [])
            db.photo_done(pid, "data/photos/x.jpg")
            row = db.conn.execute("SELECT photo_status, photo_attempts FROM incoming").fetchone()
            self.assertEqual(tuple(row), ("done", 1))

    def test_state(self):
        with TempDb() as db:
            self.assertIsNone(db.get_state("pause_until"))
            db.set_state("pause_until", "1")
            db.set_state("pause_until", "2")
            self.assertEqual(db.get_state("pause_until"), "2")


if __name__ == "__main__":
    unittest.main()
