"""Tests for QQ bot knowledge retrieval, text scanning, staged proposals, and MCP server."""

import json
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
import server as mcp_server  # noqa: E402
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
        res = kb.lookup_term("符木")
        self.assertTrue(res["found"])
        self.assertEqual(res["match_type"], "exact")
        self.assertEqual(res["matches"][0]["id"], "humu")

        alias_res = kb.lookup_term("CQP")
        self.assertTrue(alias_res["found"])
        self.assertEqual(alias_res["matches"][0]["id"], "tswn-cqp")

        miss = kb.lookup_term("根本不存在的黑话XYZ")
        self.assertFalse(miss["found"])
        self.assertEqual(miss["matches"], [])

        search_res = kb.search_knowledge("冰冻 物理免疫", category="boss", limit=5)
        self.assertGreater(search_res["total"], 0)
        self.assertEqual(search_res["results"][0]["id"], "boss-aokiji")

        src = kb.get_source("official-guide")
        self.assertTrue(src["found"])
        self.assertIn("deepmess.com", src["source"]["url"])

    def test_scan_terms_in_text_avoids_false_positives(self) -> None:
        res = kb.scan_terms_in_text("I am happy today, 打这把 cqp 又符木了，群友在卖牢")
        hit_ids = {h["id"] for h in res["hits"]}
        self.assertIn("tswn-cqp", hit_ids)
        self.assertIn("humu", hit_ids)
        self.assertIn("liebao", hit_ids)
        # "happy" 不应该误触发 "pp"
        self.assertNotIn("normal-team-rating", hit_ids)

        single = kb.scan_terms_in_text("这个号在哪个区")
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

    def test_mcp_stdio_server(self) -> None:
        init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        call_req = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "lookup_term", "arguments": {"query": "青雉"}},
        }
        stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in (init_req, list_req, call_req)) + "\n"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "mcp/server.py")],
            input=stdin_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "namerena-knowledge")
        tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
        self.assertIn("propose_term", tool_names)
        self.assertIn("approve_proposal", tool_names)
        payload = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertTrue(payload["found"])
        self.assertEqual(payload["matches"][0]["id"], "boss-aokiji")


if __name__ == "__main__":
    unittest.main()
