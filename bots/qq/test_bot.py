"""bots/qq/bot.py 的纯函数与回答逻辑测试（不连 QQ、不发消息）。"""

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "bots" / "qq"))

import bot  # noqa: E402
import llm  # noqa: E402


class BotParsingTests(unittest.TestCase):
    def setUp(self):
        bot.SETTINGS.clear()
        bot.SETTINGS.update(
            {
                "self_id": 10000,
                "reply_max_chars": 600,
                "cooldown_seconds": 0,
                "llm": {"enabled": True, "model": "test-model"},
            }
        )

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
        with mock.patch.object(llm, "chat", return_value="符木就是带符咒木桩的号。"):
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
        with mock.patch.object(llm, "chat", return_value="符木是带符咒木桩的号。"):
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
        with mock.patch.object(llm, "chat", return_value="收到。"):
            reply, _ = bot.build_reply(event)
            self.assertIsNone(reply)

            event["user_id"] = 413676978
            reply, _ = bot.build_reply(event)
            self.assertIsNotNone(reply)

    def test_retrieve_strips_question_affixes_and_mechanics(self):
        info = bot.retrieve("符木是什么")
        self.assertIsNotNone(info["term"])
        self.assertEqual(info["term"]["term"], "符木")

        deep_info = bot.retrieve("潜行的背刺伤害怎么算")
        self.assertIsNotNone(deep_info["deep"])

    def test_llm_failure_returns_offline_without_fallback(self):
        with mock.patch.object(llm, "chat", side_effect=RuntimeError("boom")):
            reply = bot.answer("符木是什么", "1", "2")
        self.assertEqual(reply, bot.DEFAULT_OFFLINE_REPLY)
        self.assertEqual(bot.LAST_ROUTE["path"], "offline")
        self.assertNotIn("符木", reply)

    def test_llm_disabled_returns_offline_without_fallback(self):
        bot.SETTINGS["llm"] = {"enabled": False}
        reply = bot.answer("符木是什么", "1", "2")
        self.assertEqual(reply, bot.DEFAULT_OFFLINE_REPLY)
        self.assertEqual(bot.LAST_ROUTE["path"], "offline")

    def test_clean_reply_strips_markdown(self):
        cleaned = bot.clean_reply("**符木**就是 `符咒木桩`\n- 第一点\n# 标题")
        self.assertNotIn("**", cleaned)
        self.assertNotIn("`", cleaned)
        self.assertNotIn("#", cleaned)

    def test_default_prompt_has_no_persona_quirks(self):
        for word in ("猫娘", "哈气", "炸毛", "喵", "活泼友善", "好奇心"):
            self.assertNotIn(word, llm.DEFAULT_SYSTEM_PROMPT)
            self.assertNotIn(word, bot.DEFAULT_OFFLINE_REPLY)
        self.assertIn("Markdown", llm.DEFAULT_SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
