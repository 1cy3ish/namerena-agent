"""QQ 群「必须 @ 才回复」的知识库机器人。

事件经 NapCat 的 HTTP 上报（httpClients）推到本服务，回复走 OneBot 11 的
send_group_msg。只用 Python 标准库，知识库逻辑复用 scripts/qqbot_knowledge.py。

运行：
    python bots/qq/bot.py --config D:/napcat/bot-config.json

配置项见 bots/qq/config.example.json。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import qqbot_knowledge as kb  # noqa: E402

MECHANICS_TRIGGERS = ("机制", "怎么算", "怎么计算", "为什么", "触发", "数值", "公式", "叠加", "判定", "概率", "条件", "蓄力")
QUESTION_AFFIXES = re.compile(
    r"(是什么意思|什么意思|是什么|是啥意思|是啥|啥意思|怎么算的|怎么算|怎么计算|如何计算|的机制|怎么用|有什么用|"
    r"什么效果|有什么用啊|吗|呢|啊|呀|？|\?|。|！|!|～|~)+$"
)
PROPOSAL_COMMAND = re.compile(r"^/kb\s+(待审|草案|采纳|退回|状态)(?:\s+(\S+))?(?:\s+(.+))?$", re.S)

SETTINGS: dict[str, Any] = {}
COOLDOWN: dict[tuple[str, str], float] = {}


def load_config(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    defaults = {
        "onebot_base": "http://127.0.0.1:3000",
        "onebot_token": "",
        "listen_host": "127.0.0.1",
        "listen_port": 3002,
        "webhook_token": "",
        "self_id": 0,
        "admins": [],
        "reply_max_chars": 800,
        "cooldown_seconds": 3,
    }
    defaults.update(data)
    return defaults


# ---------------------------------------------------------------- OneBot 调用


def onebot_post(action: str, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    url = SETTINGS["onebot_base"].rstrip("/") + "/" + action
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json; charset=utf-8")
    token = SETTINGS.get("onebot_token") or ""
    if token:
        request.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def resolve_self_id() -> int:
    if SETTINGS.get("self_id"):
        return int(SETTINGS["self_id"])
    try:
        info = onebot_post("get_login_info", {})
        uid = int(info["data"]["user_id"])
        SETTINGS["self_id"] = uid
        return uid
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------- 消息处理


def split_segments(message: Any) -> list[dict[str, Any]]:
    if isinstance(message, list):
        return [seg for seg in message if isinstance(seg, dict)]
    if isinstance(message, str):
        segments = []
        pattern = re.compile(r"\[CQ:([a-zA-Z0-9_.-]+)((?:,[^\]]*)?)\]")
        last = 0
        for match in pattern.finditer(message):
            if match.start() > last:
                segments.append({"type": "text", "data": {"text": message[last:match.start()]}})
            params = {}
            for item in match.group(2).lstrip(",").split(","):
                if "=" in item:
                    key, value = item.split("=", 1)
                    params[key] = value
            segments.append({"type": match.group(1), "data": params})
            last = match.end()
        if last < len(message):
            segments.append({"type": "text", "data": {"text": message[last:]}})
        return segments
    return []


def strip_at(segments: list[dict[str, Any]], self_id: int) -> tuple[str, bool]:
    """去掉 @机器人 片段，返回 (剩余文本, 是否 @ 了机器人)。"""
    mentioned = False
    parts: list[str] = []
    for seg in segments:
        if seg.get("type") == "at":
            qq = str(seg.get("data", {}).get("qq", ""))
            if qq in (str(self_id), "all"):
                mentioned = mentioned or qq == str(self_id)
                continue
            parts.append(f"@{qq} ")
        elif seg.get("type") == "text":
            parts.append(str(seg.get("data", {}).get("text", "")))
        elif seg.get("type") == "face":
            continue
    text = "".join(parts).strip()
    return re.sub(r"\s+", " ", text), mentioned


def short(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def answer(question: str, group_id: str, user_id: str) -> str:
    """根据问题返回回复文本；不依赖大模型，纯检索 + 草案记录。"""
    q = question.strip()
    if not q:
        return "在的，@我想问什么？黑话、技能机制、某个号的来历都可以。"

    wants_mechanics = any(word in q for word in MECHANICS_TRIGGERS)
    core = QUESTION_AFFIXES.sub("", q).strip(" ，,、.")
    hits = kb.scan_terms_in_text(q).get("hits", [])

    exact = kb.lookup_term(core) if 0 < len(core) <= 20 else {"found": False, "matches": []}
    if exact.get("found") and exact.get("match_type") == "exact":
        term = exact["matches"][0]
        lines = [f"{term['term']}：{term['definition']}"]
        if term.get("outdated"):
            lines.append("（这是历史说法，别当现行规则用。）")
        if wants_mechanics:
            deep = kb.lookup_mechanics(term["term"])
            if deep.get("found") and deep.get("mechanics"):
                body = re.sub(r"^#+\s*", "", deep["mechanics"][0]["mechanics"], flags=re.M)
                lines.append(short(body, 450))
        return short("\n".join(lines), SETTINGS["reply_max_chars"])

    if hits:
        picked = hits[:3]
        lines = ["听到几个词，先按知识库说说："]
        for item in picked:
            flag = "（过时说法）" if item.get("outdated") else ""
            alias = ""
            if item.get("matched_text") and item["matched_text"] != item["term"]:
                alias = f"（这里写作「{item['matched_text']}」）"
            lines.append(f"· {item['term']}{alias}{flag}：{item['definition']}")
        if wants_mechanics:
            deep = kb.lookup_mechanics(picked[0]["term"])
            if deep.get("found") and deep.get("mechanics"):
                body = re.sub(r"^#+\s*", "", deep["mechanics"][0]["mechanics"], flags=re.M)
                lines.append(short(body, 450))
        elif len(lines) >= 2:
            lines.append("要我展开哪个的机制，直接接着问。")
        return short("\n".join(lines), SETTINGS["reply_max_chars"])

    # 完全没接住：先记录缺口，再问一句，避免只回“不知道”
    term_guess = q if len(q) <= 20 else q[:20]
    captured = kb.capture_unknown(
        term=term_guess,
        note="群聊里出现但知识库未收录",
        submitted_by=str(user_id),
        group_id=str(group_id),
        raw_context=q,
        question="这是指号、战队、评分，还是某种操作？",
    )
    if captured.get("ok") and not captured.get("duplicate"):
        return (
            "这个词我还没收录，已经先记下来了。\n"
            "能帮忙补一句吗：它是指某个号、某个战队，还是形容强度/运气/操作？"
        )
    if captured.get("duplicate"):
        return "这个词之前记过但还没弄明白，你要是有解释，直接说给我听，我补上。"
    return "这个我暂时没查到，也不太确定，能说说它一般用在什么场景吗？"


def handle_admin_command(text: str, user_id: str) -> str | None:
    match = PROPOSAL_COMMAND.match(text)
    if not match:
        return None
    action, arg, extra = match.group(1), match.group(2) or "", match.group(3) or ""
    if str(user_id) not in {str(a) for a in SETTINGS.get("admins", [])}:
        return "这个命令只有管理员能用。"

    if action == "待审":
        data = kb.list_proposals(status="pending")
        items = data.get("proposals", [])
        if not items:
            return "当前没有待审草案。"
        lines = [f"待审草案 {len(items)} 条："]
        for item in items[:10]:
            lines.append(f"· {item['proposal_id']} {item['entry']['term']}：{item['entry']['definition']}")
        return short("\n".join(lines), SETTINGS["reply_max_chars"])

    if action == "状态":
        lines = []
        for status in ("needs_info", "pending", "approved", "rejected"):
            lines.append(f"{status}: {kb.list_proposals(status=status)['total']}")
        return "；".join(lines)

    if not arg:
        return "用法：/kb 草案 <编号>、/kb 采纳 <编号>、/kb 退回 <编号> <理由>"

    if action == "草案":
        data = kb.list_proposals(status="all")
        item = next((p for p in data.get("proposals", []) if p["proposal_id"] == arg), None)
        if not item:
            return f"没找到草案 {arg}。"
        entry = item["entry"]
        return short(
            f"{arg}（{item['review_status']}）\n{entry['term']}：{entry['definition']}\n"
            f"来源：{item.get('submitted_by') or '未知'} / {item.get('submitted_at')}",
            SETTINGS["reply_max_chars"],
        )

    if action == "采纳":
        result = kb.approve_proposal(arg, reviewer=str(user_id), review_note=extra or "群管理员确认")
        if result.get("ok"):
            return f"已采纳，词条 ID：{result['committed_term_id']}（状态 {result['status']}）。"
        return f"没采纳成功：{result.get('error')}"

    if action == "退回":
        result = kb.reject_proposal(arg, reviewer=str(user_id), reason=extra or "管理员退回")
        if result.get("ok"):
            return f"已退回草案 {arg}。"
        return f"没退回成功：{result.get('error')}"
    return None


def build_reply(event: dict[str, Any]) -> tuple[str | None, str]:
    """返回 (回复文本, 用户原文)；不需要回复时返回 (None, 用户原文)。"""
    self_id = int(SETTINGS.get("self_id") or 0)
    message_type = event.get("message_type")
    sender = str(event.get("user_id") or "")
    group_id = str(event.get("group_id") or "")

    if message_type == "group":
        segments = split_segments(event.get("message"))
        text, mentioned = strip_at(segments, self_id)
        if not mentioned:
            return None, text
    elif message_type == "private":
        segments = split_segments(event.get("message"))
        text = "".join(
            str(seg.get("data", {}).get("text", ""))
            for seg in segments
            if seg.get("type") == "text"
        ).strip()
        if not text.startswith("/kb"):
            return None, text
    else:
        return None, ""

    command = handle_admin_command(text, sender)
    if command is not None:
        return command, text

    key = (group_id or "private", sender)
    now = time.time()
    cooldown = float(SETTINGS.get("cooldown_seconds") or 0)
    if cooldown and now - COOLDOWN.get(key, 0) < cooldown:
        return None, text
    COOLDOWN[key] = now

    reply = answer(text, group_id, sender)
    try:
        kb.log_interaction(
            user_message=text,
            bot_reply=reply,
            group_id=group_id,
            user_id=sender,
            tools_used=["lookup_term", "scan_terms_in_text", "capture_unknown"],
        )
    except Exception:  # noqa: BLE001
        pass
    return reply, text


def send_reply(event: dict[str, Any], text: str) -> None:
    message_type = event.get("message_type")
    if message_type == "private":
        onebot_post("send_private_msg", {"user_id": event.get("user_id"), "message": [{"type": "text", "data": {"text": text}}]})
        return
    payload = {
        "group_id": event.get("group_id"),
        "message": [
            {"type": "reply", "data": {"id": str(event.get("message_id"))}},
            {"type": "text", "data": {"text": text}},
        ],
    }
    onebot_post("send_group_msg", payload)


# ---------------------------------------------------------------- HTTP 入口


class WebhookHandler(BaseHTTPRequestHandler):
    server_version = "namerena-qqbot/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # 静默标准输出
        return

    def _authorized(self, raw: bytes) -> bool:
        expected = SETTINGS.get("webhook_token") or ""
        if not expected:
            return True
        header = self.headers.get("Authorization", "")
        if header == "Bearer " + expected:
            return True
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        if f"access_token={expected}" in query:
            return True
        # NapCat 的 HTTP 上报用 x-signature: sha1=HMAC_SHA1(token, body)
        signature = self.headers.get("x-signature", "")
        if signature.startswith("sha1="):
            digest = hmac.new(expected.encode("utf-8"), raw, hashlib.sha1).hexdigest()
            return hmac.compare_digest(signature[5:], digest)
        return False

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

        if not self._authorized(raw):
            sys.stderr.write("[qqbot] 事件签名校验失败，已忽略\n")
            return
        try:
            event = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return
        if event.get("post_type") != "message":
            return
        threading.Thread(target=self._process, args=(event,), daemon=True).start()

    def _process(self, event: dict[str, Any]) -> None:
        try:
            reply, _ = build_reply(event)
            if reply:
                if SETTINGS.get("dry_run"):
                    sys.stderr.write(f"[qqbot] dry_run 回复: {reply[:120]}\n")
                else:
                    send_reply(event, reply)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[qqbot] 处理失败: {exc}\n")


def serve() -> None:
    host = SETTINGS["listen_host"]
    port = int(SETTINGS["listen_port"])
    server = ThreadingHTTPServer((host, port), WebhookHandler)
    sys.stderr.write(f"[qqbot] webhook 监听 http://{host}:{port}/ ，self_id={SETTINGS.get('self_id')}\n")
    server.serve_forever()


def self_test(question: str) -> int:
    """不上报、不发消息，只验证解析与回答逻辑。"""
    SETTINGS["self_id"] = SETTINGS.get("self_id") or 10000
    event = {
        "post_type": "message",
        "message_type": "group",
        "group_id": 999999,
        "user_id": 123456,
        "message_id": 1,
        "message": [
            {"type": "at", "data": {"qq": str(SETTINGS["self_id"])}},
            {"type": "text", "data": {"text": " " + question}},
        ],
    }
    reply, text = build_reply(event)
    print(json.dumps({"question": text, "reply": reply}, ensure_ascii=False, indent=2))
    return 0 if reply else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="namerena QQ 群 @ 机器")
    parser.add_argument("--config", default=os.environ.get("NAMERENA_BOT_CONFIG", r"D:\napcat\bot-config.json"))
    parser.add_argument("--self-test", help="用一条模拟消息测试回答逻辑，不发消息")
    args = parser.parse_args()

    global SETTINGS
    SETTINGS = load_config(Path(args.config))

    if args.self_test:
        return self_test(args.self_test)

    uid = resolve_self_id()
    if not uid:
        sys.stderr.write("[qqbot] 无法获取登录账号，先确认 NapCat 已登录\n")
        return 1
    SETTINGS["self_id"] = uid
    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
