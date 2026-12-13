"""Tests for QQ bot knowledge retrieval, text scanning, staged proposals, logging, and MCP server."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "mcp"))

import qqbot_knowledge as kb  # noqa: E402
import validate_knowledge as validator  # noqa: E402


def make_sandbox(destination: Path) -> None:
    for folder in ("scripts", "knowledge", "data", "mcp", "agents", "docs"):
        shutil.copytree(
            ROOT / folder,
            destination / folder,
            ignore=shutil.ignore_patterns("__pycache__"),
        )


class QQBotKnowledgeTests(unittest.TestCase):
    def test_lookup_and_search_and_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_log:
            log_dir = Path(tmp_log)
            res = kb.lookup_term("符木", log_dir=log_dir)
            self.assertTrue(res["found"])
            self.assertEqual(res["match_type"], "exact")
            self.assertEqual(res["matches"][0]["id"], "humu")

            alias_res = kb.lookup_term("CQP", log_dir=log_dir)
            self.assertTrue(alias_res["found"])
            self.assertEqual(alias_res["matches"][0]["id"], "tswn-cqp")

            miss = kb.lookup_term("根本不存在的黑话XYZ", log_dir=log_dir)
            self.assertFalse(miss["found"])
            self.assertEqual(miss["matches"], [])

            search_res = kb.search_knowledge("冰冻 物理免疫", category="boss", limit=5, log_dir=log_dir)
            self.assertGreater(search_res["total"], 0)
            self.assertEqual(search_res["results"][0]["id"], "boss-aokiji")

            src = kb.get_source("official-guide", log_dir=log_dir)
            self.assertTrue(src["found"])
            self.assertIn("deepmess.com", src["source"]["url"])

    def test_scan_terms_in_text_avoids_false_positives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_log:
            log_dir = Path(tmp_log)
            res = kb.scan_terms_in_text("I am happy today, 打这把 cqp 又符木了，群友在卖牢", log_dir=log_dir)
            hit_ids = {h["id"] for h in res["hits"]}
            self.assertIn("tswn-cqp", hit_ids)
            self.assertIn("humu", hit_ids)
            self.assertIn("liebao", hit_ids)
            # "happy" 不应该误触发 "pp"
            self.assertNotIn("normal-team-rating", hit_ids)

            single = kb.scan_terms_in_text("这个号在哪个区", log_dir=log_dir)
            self.assertIn("号", single["ambiguous_single_chars"])
            self.assertIn("区", single["ambiguous_single_chars"])
            self.assertEqual(single["hits"], [])

    def test_propose_approve_and_reject_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_sandbox(root)
            glossary_before = (root / "knowledge/glossary.json").read_bytes()
            sources_before = (root / "knowledge/sources.json").read_bytes()

            # 1) 禁词校验应当拦截带有文件名后缀的正文
            bad = kb.propose_term(
                term="测试新梗",
                definition="一个测试用的新黑话。",
                detailed_description="详细说明见 test.json 文件。",
                root=root,
            )
            self.assertFalse(bad["ok"])

            # 2) 提交合法草案：只能写入 pending-proposals.json，不能碰正式知识库
            prop = kb.propose_term(
                term="测试黑话甲",
                aliases=["甲梗"],
                definition="指测试时故意构造出来的示例新黑话。",
                detailed_description="测试黑话甲用于在群聊测试中验证草案暂存流程。",
                category="community",
                submitted_by="123456",
                group_id="999888",
                raw_context="群友原话：测试黑话甲就是用来测试的",
                root=root,
            )
            self.assertTrue(prop["ok"])
            self.assertEqual(prop["review_status"], "pending")
            self.assertEqual((root / "knowledge/glossary.json").read_bytes(), glossary_before)
            self.assertEqual((root / "knowledge/sources.json").read_bytes(), sources_before)

            # 3) 拒绝另一条草案：同样不改正式知识库
            prop2 = kb.propose_term(
                term="胡说八道梗",
                definition="群友瞎编的钓鱼说法。",
                submitted_by="654321",
                root=root,
            )
            self.assertTrue(prop2["ok"])
            rej = kb.reject_proposal(prop2["proposal_id"], reviewer="admin01", reason="群友钓鱼", root=root)
            self.assertTrue(rej["ok"])
            self.assertEqual((root / "knowledge/glossary.json").read_bytes(), glossary_before)

            # 4) 管理员采纳第一条草案：正式入库并可通过 validate_knowledge.py 校验
            app = kb.approve_proposal(
                prop["proposal_id"],
                reviewer="admin01",
                review_note="群内确认常用",
                override_id="qq-test-slang-a",
                root=root,
            )
            self.assertTrue(app["ok"], app)
            self.assertEqual(app["committed_term_id"], "qq-test-slang-a")
            self.assertEqual(app["status"], "unverified")

            found = kb.lookup_term("甲梗", root=root)
            self.assertTrue(found["found"])
            self.assertEqual(found["matches"][0]["id"], "qq-test-slang-a")

            # 5) 采纳一条对现有词条的补充
            prop3 = kb.propose_term(
                term="符木补充",
                definition="群内也常直接调侃叫「无符」。",
                detailed_description="部分玩家在复盘时也会把高熟练度护身符没发动简称为「无符」。",
                target_term_id="humu",
                submitted_by="123456",
                root=root,
            )
            self.assertTrue(prop3["ok"])
            app3 = kb.approve_proposal(prop3["proposal_id"], reviewer="admin01", root=root)
            self.assertTrue(app3["ok"], app3)

            with patch.object(validator, "ROOT", root), patch.object(sys, "argv", ["validate_knowledge.py"]):
                validator.main()

    def test_lookup_mechanics_is_second_tier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_log:
            log_dir = Path(tmp_log)
            basic = kb.lookup_term("潜行", log_dir=log_dir)
            self.assertTrue(basic["found"])
            self.assertTrue(basic.get("advanced_mechanics_available"))
            self.assertTrue(basic["matches"][0].get("has_advanced_mechanics"))
            # 第一档仍然只有词条正文，不附带进阶机制
            self.assertNotIn("mechanics", basic["matches"][0])

            deep = kb.lookup_mechanics("潜行", log_dir=log_dir)
            self.assertTrue(deep["found"])
            self.assertEqual(deep["mechanics"][0]["id"], "skill-stealth")
            self.assertIn("背刺", deep["mechanics"][0]["mechanics"])
            self.assertEqual(deep["general"], [])

            general = kb.lookup_mechanics("命中算法", log_dir=log_dir)
            self.assertTrue(general["found"])
            self.assertEqual(general["mechanics"], [])
            self.assertEqual(general["general"][0]["id"], "hit-formula")

            expanded = kb.lookup_mechanics("护盾", include_general=True, log_dir=log_dir)
            hit_ids = {entry["id"] for entry in expanded["mechanics"]}
            self.assertIn("skill-shield", hit_ids)
            self.assertEqual(len(expanded["general"]), len(kb._load_mechanics()["general"]))

            missing = kb.lookup_mechanics("根本没有的机制XYZ", log_dir=log_dir)
            self.assertFalse(missing["found"])

            # 只有技能词条才有进阶机制，普通黑话不会误报
            plain = kb.lookup_term("符木", log_dir=log_dir)
            self.assertFalse(plain.get("advanced_mechanics_available", False))

    def test_capture_unknown_then_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_sandbox(root)
            glossary_before = (root / "knowledge/glossary.json").read_bytes()

            gap = kb.capture_unknown(
                term="测试生词乙",
                note="群友用它形容运气特别差的一次测号",
                question="这是指运气还是指号？",
                submitted_by="123456",
                group_id="999888",
                raw_context="今天又测试生词乙了",
                root=root,
            )
            self.assertTrue(gap["ok"], gap)
            self.assertEqual(gap["review_status"], "needs_info")

            # 重复登记应返回同一条，不新建
            again = kb.capture_unknown(term="测试生词乙", root=root)
            self.assertTrue(again["ok"])
            self.assertTrue(again["duplicate"])
            self.assertEqual(again["proposal_id"], gap["proposal_id"])

            # 已收录的词不应被当作未知词
            known = kb.capture_unknown(term="符木", root=root)
            self.assertFalse(known["ok"])

            # needs_info 不能直接采纳
            blocked = kb.approve_proposal(gap["proposal_id"], reviewer="admin01", root=root)
            self.assertFalse(blocked["ok"])

            done = kb.complete_proposal(
                gap["proposal_id"],
                definition="群友用来形容测号运气极差的一次体验。",
                detailed_description="群聊语境下多用于自嘲，与号本身的强度无关。",
                root=root,
            )
            self.assertTrue(done["ok"], done)
            self.assertEqual(done["review_status"], "pending")
            self.assertEqual((root / "knowledge/glossary.json").read_bytes(), glossary_before)

            approved = kb.approve_proposal(gap["proposal_id"], reviewer="admin01", root=root)
            self.assertTrue(approved["ok"], approved)
            found = kb.lookup_term("测试生词乙", root=root)
            self.assertTrue(found["found"])

            with patch.object(validator, "ROOT", root), patch.object(sys, "argv", ["validate_knowledge.py"]):
                validator.main()

    def test_logging_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_sandbox(root)

            kb.lookup_term("符木", root=root)
            kb.lookup_term("完全没收录的黑话A", root=root)
            kb.lookup_term("完全没收录的黑话A", root=root)
            kb.lookup_mechanics("潜行", root=root)
            kb.scan_terms_in_text("这波 cqp 的号真入", root=root)
            kb.propose_term(
                term="违规草案",
                definition="带了文件名的违规内容。",
                detailed_description="见 foo.json 说明。",
                root=root,
            )
            kb.log_interaction(
                user_message="完全没收录的黑话A啥意思",
                bot_reply="知识库暂未收录，请补充原话。",
                group_id="100001",
                user_id="200002",
                model="gemini-3.8-flash",
                tools_used=["lookup_term"],
                latency_ms=420.5,
                feedback="需补充",
                root=root,
            )

            log_dir = root / ".qqbot-logs"
            self.assertTrue((log_dir / "qqbot.log").is_file())
            jsonl_files = list(log_dir.glob("events-*.jsonl"))
            self.assertEqual(len(jsonl_files), 1)
            text_log = (log_dir / "qqbot.log").read_text(encoding="utf-8")
            self.assertIn("event=bot_interaction", text_log)

            summary = kb.summarize_logs(days=7, root=root)
            self.assertEqual(summary["event_counts"]["lookup_term"], 3)
            self.assertEqual(summary["event_counts"]["bot_interaction"], 1)
            self.assertEqual(summary["top_missed_queries"][0], {"query": "完全没收录的黑话A", "count": 2})
            self.assertEqual(summary["top_scan_hits"][0]["id"], "tswn-cqp")
            self.assertEqual(summary["top_mechanics_terms"][0]["id"], "skill-stealth")
            self.assertEqual(summary["proposal_stats"]["submitted_rejected"], 1)
            self.assertGreaterEqual(len(summary["recent_warnings_and_errors"]), 1)

    def test_mcp_stdio_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_log:
            init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
            call_req = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "lookup_term", "arguments": {"query": "青雉"}},
            }
            stats_req = {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_log_summary", "arguments": {"days": 7}},
            }
            stdin_payload = (
                "\n".join(json.dumps(r, ensure_ascii=False) for r in (init_req, list_req, call_req, stats_req)) + "\n"
            )
            env = {**os.environ, "NAMERENA_LOG_DIR": tmp_log}
            proc = subprocess.run(
                [sys.executable, str(ROOT / "mcp/server.py")],
                input=stdin_payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                check=True,
            )
            lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
            self.assertEqual(len(lines), 4)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "namerena-knowledge")
            tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
            self.assertIn("propose_term", tool_names)
            self.assertIn("approve_proposal", tool_names)
            self.assertIn("lookup_mechanics", tool_names)
            self.assertIn("capture_unknown", tool_names)
            self.assertIn("complete_proposal", tool_names)
            self.assertIn("log_bot_interaction", tool_names)
            self.assertIn("get_log_summary", tool_names)
            payload = json.loads(lines[2]["result"]["content"][0]["text"])
            self.assertTrue(payload["found"])
            self.assertEqual(payload["matches"][0]["id"], "boss-aokiji")
            stats_payload = json.loads(lines[3]["result"]["content"][0]["text"])
            self.assertGreaterEqual(stats_payload["total_events"], 4)
            self.assertIn("tools/call lookup_term ok", proc.stderr)


if __name__ == "__main__":
    unittest.main()
