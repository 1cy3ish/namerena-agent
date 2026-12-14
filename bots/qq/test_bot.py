"""bots/qq/bot.py 的纯函数与回答逻辑测试（不连 QQ、不发消息）。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "bots" / "qq"))

import bot  # noqa: E402


class BotParsingTests(unittest.TestCase):
    def setUp(self):
        bot.SETTINGS.clear()
        bot.SETTINGS.update({"self_id": 10000, "reply_max_chars": 600, "cooldown_seconds": 0})

    def test_split_cq_string(self):
        segments = bot.split_segments("[CQ:at,qq=10000] 符木是什么")
        self.assertEqual(segments[0]["type"], "at")
        self.assertEqual(segments[1]["data"]["text"], " 符木是什么")

    def test_strip_at_requires_self(self):
        segments = bot.split_segments([
            {"type": "at", "data": {"qq": "10000"}},
            {"type": "text", "data": {"text": " 你好"}},
        ])
        text, mentioned = bot.strip_at(segments, 10000)
        self.assertTrue(mentioned)
        self.assertEqual(text, "你好")

        segments = bot.split_segments([
            {"type": "at", "data": {"qq": "12345"}},
            {"type": "text", "data": {"text": " 你好"}},
        ])
        _, mentioned = bot.strip_at(segments, 10000)
        self.assertFalse(mentioned)

    def test_group_message_needs_at(self):
        event = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 1,
            "user_id": 2,
            "message": [{"type": "text", "data": {"text": "符木是什么"}}],
        }
        reply, _ = bot.build_reply(event)
        self.assertIsNone(reply)

        event["message"] = [
            {"type": "at", "data": {"qq": "10000"}},
            {"type": "text", "data": {"text": " 符木是什么"}},
        ]
        reply, _ = bot.build_reply(event)
        self.assertIsNotNone(reply)
        self.assertIn("符木", reply)

    def test_group_whitelist(self):
        bot.SETTINGS["groups"] = [1108358061]
        event = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 999,
            "user_id": 413676978,
            "message": [
                {"type": "at", "data": {"qq": "10000"}},
                {"type": "text", "data": {"text": " 符木是什么"}},
            ],
        }
        reply, _ = bot.build_reply(event)
        self.assertIsNone(reply)

        event["group_id"] = 1108358061
        reply, _ = bot.build_reply(event)
        self.assertIsNotNone(reply)

    def test_private_mode_admins_only(self):
        bot.SETTINGS["admins"] = [413676978]
        bot.SETTINGS["private_mode"] = "admins"
        event = {
            "post_type": "message",
            "message_type": "private",
            "user_id": 111,
            "message": [{"type": "text", "data": {"text": "符木是什么"}}],
        }
        reply, _ = bot.build_reply(event)
        self.assertIsNone(reply)

        event["user_id"] = 413676978
        reply, _ = bot.build_reply(event)
        self.assertIsNotNone(reply)

    def test_answer_strips_question_affixes(self):
        reply = bot.answer("符木是什么", "1", "2")
        self.assertTrue(reply.startswith("符木："))

    def test_mechanics_trigger(self):
        reply = bot.answer("潜行的背刺伤害怎么算", "1", "3")
        self.assertIn("潜行", reply)
        self.assertIn("背刺", reply)


if __name__ == "__main__":
    unittest.main()
