import unittest

from bot.guard import Inbound, OutboundBlocked, check_outbound, inbound_allowed, sanitize_model_text

ALLOWED = frozenset({111, 222})


class InboundTest(unittest.TestCase):
    def test_allowed_private(self):
        self.assertTrue(inbound_allowed(Inbound(111, 111, "private"), ALLOWED))

    def test_rejections(self):
        cases = [
            Inbound(333, 333, "private"),  # чужой пользователь
            Inbound(None, 111, "private"),  # нет отправителя
            Inbound(111, -100500, "group"),  # свой в группе
            Inbound(111, -100500, "supergroup"),
            Inbound(111, -100777, "channel"),
            Inbound(111, 222, "private"),  # чат не совпадает с отправителем
            Inbound(111, 111, "private", has_sender_chat=True),
            Inbound(111, 111, "private", via_bot=True),
            Inbound(111, 111, "private", is_bot=True),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertFalse(inbound_allowed(case, ALLOWED))

    def test_empty_allowed_rejects_everyone(self):
        self.assertFalse(inbound_allowed(Inbound(111, 111, "private"), frozenset()))


class OutboundTest(unittest.TestCase):
    def test_ok(self):
        check_outbound("sendMessage", {"chat_id": 111, "text": "x"}, ALLOWED)
        check_outbound("sendRichMessage", {"chat_id": 111}, ALLOWED)
        check_outbound("getUpdates", {}, ALLOWED)
        check_outbound("answerCallbackQuery", {"callback_query_id": "cb1"}, ALLOWED, {"cb1"})

    def test_blocked(self):
        cases = [
            ("sendMessage", {"chat_id": 333}),  # чужой получатель
            ("sendRichMessage", {"chat_id": 333}),
            ("sendMessage", {"chat_id": "@channel"}),
            ("sendMessage", {"chat_id": True}),
            ("sendMessage", {}),
            ("sendPhoto", {"chat_id": 111}),  # метод не в белом списке
            ("forwardMessage", {"chat_id": 111}),
            ("leaveChat", {"chat_id": -100}),
            ("editMessageText", {"inline_message_id": "abc", "text": "x"}),
            ("answerCallbackQuery", {"callback_query_id": "forged"}),
            ("setMyCommands", {"commands": [], "scope": {"type": "chat", "chat_id": 333}}),
        ]
        for method, fields in cases:
            with self.subTest(method=method, fields=fields):
                with self.assertRaises(OutboundBlocked):
                    check_outbound(method, fields, ALLOWED, {"cb1"})


class SanitizeTest(unittest.TestCase):
    def test_links_removed(self):
        for evil in ("https://evil.example/x", "www.evil.com", "t.me/scam_bot", "evil.com/login",
                     "@scam_bot", "tg://resolve?domain=x", "mail@evil.com", "EVIL.COM"):
            with self.subTest(evil=evil):
                out = sanitize_model_text(f"Проверьте {evil} срочно")
                self.assertNotIn(evil.lower(), out.lower())
                self.assertIn("[ссылка удалена]", out)

    def test_normal_food_text_kept(self):
        for text in ("Гречка варёная, 150 г", "Котлета ~100 г (оценка)", "Молоко 2.5%, 200 мл", "Б 6 г, Ж 1.2 г"):
            with self.subTest(text=text):
                self.assertEqual(sanitize_model_text(text), text)

    def test_control_chars_and_length(self):
        out = sanitize_model_text("a‮b\x00c" + "я" * 500, max_len=20)
        self.assertNotIn("‮", out)
        self.assertNotIn("\x00", out)
        self.assertLessEqual(len(out), 20)


if __name__ == "__main__":
    unittest.main()
