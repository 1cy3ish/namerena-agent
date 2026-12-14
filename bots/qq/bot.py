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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm  # noqa: E402

MECHANICS_TRIGGERS = ("机制", "怎么算", "怎么计算", "为什么", "触发", "数值", "公式", "叠加", "判定", "概率", "条件", "蓄力")
QUESTION_AFFIXES = re.compile(
    r"(是什么意思|什么意思|是什么|是啥意思|是啥|啥意思|怎么算的|怎么算|怎么计算|如何计算|的机制|怎么用|有什么用|"
    r"什么效果|有什么用啊|吗|呢|啊|呀|？|\?|。|！|!|～|~)+$"
)
PROPOSAL_COMMAND = re.compile(r"^/kb\s+(待审|草案|采纳|退回|状态)(?:\s+(\S+))?(?:\s+(.+))?$", re.S)

SETTINGS: dict[str, Any] = {}
COOLDOWN: dict[tuple[str, str], float] = {}
LAST_ROUTE: dict[str, Any] = {"path": "retrieval", "model": "", "latency_ms": None, "note": ""}
FORTUNE_QUESTION = re.compile(r"(能|会|是不是|会不会|有没有).{0,8}(吗|么|嘛)[？?]?$")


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
        "groups": [],
        "private_mode": "admins",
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


def clean_reply(text: str) -> str:
    """去掉模型偶尔漏出的 Markdown 痕迹，让发言像普通群聊。"""
    if not text:
        return ""
    value = text.replace("`", "")
    value = re.sub(r"\*\*([^*]*)\*\*", r"\1", value)
    value = re.sub(r"^\s*#{1,6}\s*(.+?)\s*$", r"\1", value, flags=re.M)
    value = re.sub(r"^\s*[-*+]\s+", "", value, flags=re.M)
    value = re.sub(r"^\s*\d+[.、)]\s+", "", value, flags=re.M)
    value = value.replace("|", " ")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{2,}", "\n", value)
    return value.strip()


def load_system_prompt() -> str:
    # 人格提示词单独维护在 llm.py：agents/qq-group-bot.md 是给宿主和工具用的说明，
    # 直接喂给模型会带出工具腔和 Markdown 格式。
    return llm.DEFAULT_SYSTEM_PROMPT


SYSTEM_PROMPT = ""


def retrieve(question: str) -> dict[str, Any]:
    core = QUESTION_AFFIXES.sub("", question).strip(" ，,、.")
    hits = kb.scan_terms_in_text(question).get("hits", [])
    exact = kb.lookup_term(core) if 0 < len(core) <= 20 else {"found": False, "matches": []}
    term = None
    if exact.get("found") and exact.get("match_type") == "exact":
        term = exact["matches"][0]
    deep = None
    wants_deep = any(word in question for word in MECHANICS_TRIGGERS)
    if wants_deep:
        target = term["term"] if term else (hits[0]["term"] if hits else "")
        if target:
            candidate = kb.lookup_mechanics(target)
            if candidate.get("found") and candidate.get("mechanics"):
                deep = candidate
    return {"core": core, "hits": hits, "term": term, "deep": deep}


def retrieval_reply(question: str, info: dict[str, Any]) -> str:
    """不依赖模型时的确定性回答。"""
    term = info.get("term")
    hits = info.get("hits") or []
    wants_mechanics = any(word in question for word in MECHANICS_TRIGGERS)

    if term:
        lines = [f"{term['term']}：{term['definition']}"]
        if term.get("outdated"):
            lines.append("（这是历史说法，别当现行规则用。）")
        if wants_mechanics and info.get("deep"):
            lines.append(short(llm.plain(info["deep"]["mechanics"][0]["mechanics"]), 450))
        return short("\n".join(lines), SETTINGS["reply_max_chars"])

    if hits:
        picked = hits[:3]
        parts = []
        for item in picked:
            flag = "（老说法了）" if item.get("outdated") else ""
            alias = ""
            if item.get("matched_text") and item["matched_text"] != item["term"]:
                alias = f"{item['matched_text']}说的是{item['term']}，"
            parts.append(f"{alias}{item['term']}{flag}：{item['definition']}")
        lines = ["".join(parts)]
        if wants_mechanics and info.get("deep"):
            lines.append(short(llm.plain(info["deep"]["mechanics"][0]["mechanics"]), 450))
        elif len(lines) >= 2:
            lines.append("要我展开哪个的机制，直接接着问。")
        if FORTUNE_QUESTION.search(question):
            lines.append("顺带一提：这种“今天能不能出”的运气问题我算不了，只能陪你开开玩笑。")
        return short("\n".join(lines), SETTINGS["reply_max_chars"])

    return ""


def answer(question: str, group_id: str, user_id: str) -> str:
    """优先用模型组织回答；模型不可用时退回纯检索。"""
    q = question.strip()
    if not q:
        return "在的，@我想问什么？黑话、技能机制、某个号的来历都可以。"

    info = retrieve(q)
    fallback = retrieval_reply(q, info)

    if not fallback:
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
            fallback = (
                "这个词我还没收录，已经先记下来了。\n"
                "能帮忙补一句吗：它是指某个号、某个战队，还是形容强度/运气/操作？"
            )
        elif captured.get("duplicate"):
            fallback = "这个词之前记过但还没弄明白，你要是有解释，直接说给我听，我补上。"
        else:
            fallback = "这个我暂时没查到，也不太确定，能说说它一般用在什么场景吗？"

    llm_config = SETTINGS.get("llm") or {}
    if not llm_config.get("enabled"):
        LAST_ROUTE.update(path="retrieval", model="", latency_ms=None, note="llm_disabled")
        return fallback

    context_hits = info["hits"]
    if info.get("term"):
        context_hits = [info["term"], *context_hits]
    prompt = llm.build_context(q, context_hits, info.get("deep"))
    started = time.time()
    try:
        text = llm.chat(SYSTEM_PROMPT or llm.DEFAULT_SYSTEM_PROMPT, prompt, llm_config)
        LAST_ROUTE.update(
            path="llm",
            model=str(llm_config.get("model") or ""),
            latency_ms=round((time.time() - started) * 1000, 1),
            note="",
        )
        return short(text, SETTINGS["reply_max_chars"])
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[qqbot] 模型调用失败，退回检索回答: {exc}\n")
        LAST_ROUTE.update(
            path="retrieval",
            model="",
            latency_ms=round((time.time() - started) * 1000, 1),
            note=f"model_failed:{type(exc).__name__}",
        )
        return short(fallback or "模型这会儿连不上，我也没查到确切说法，换个问法再试试？", SETTINGS["reply_max_chars"])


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
        allowed = {str(g) for g in SETTINGS.get("groups") or []}
        if allowed and group_id not in allowed:
            return None, ""
        segments = split_segments(event.get("message"))
        text, mentioned = strip_at(segments, self_id)
        if not mentioned:
            return None, text
    elif message_type == "private":
        mode = str(SETTINGS.get("private_mode") or "admins").lower()
        if mode == "off":
            return None, ""
        if mode == "admins" and sender not in {str(a) for a in SETTINGS.get("admins", [])}:
            return None, ""
        segments = split_segments(event.get("message"))
        text = "".join(
            str(seg.get("data", {}).get("text", ""))
            for seg in segments
            if seg.get("type") == "text"
        ).strip()
        if not text:
            return None, text
    else:
        return None, ""

    command = handle_admin_command(text, sender)
    if command is not None:
        return command, text

    # 私聊里允许带 /kb 前缀提问，解析时去掉
    text = re.sub(r"^/kb\s*", "", text).strip()
    if not text:
        return None, ""

    key = (group_id or "private", sender)
    now = time.time()
    cooldown = float(SETTINGS.get("cooldown_seconds") or 0)
    if cooldown and now - COOLDOWN.get(key, 0) < cooldown:
        return None, text
    COOLDOWN[key] = now

    reply = clean_reply(answer(text, group_id, sender))
    try:
        kb.log_interaction(
            user_message=text,
            bot_reply=reply,
            group_id=group_id,
            user_id=sender,
            model=(LAST_ROUTE.get("model") or "") if LAST_ROUTE.get("path") == "llm" else "retrieval",
            tools_used=["lookup_term", "scan_terms_in_text", "capture_unknown"],
            latency_ms=LAST_ROUTE.get("latency_ms"),
            note=f"path={LAST_ROUTE.get('path')}" + (f";{LAST_ROUTE['note']}" if LAST_ROUTE.get("note") else ""),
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

    def _read_body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = b""
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    continue
                try:
                    size = int(line.split(b";", 1)[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                data += self.rfile.read(size)
                self.rfile.read(2)  # 每块后面的 CRLF
            return data
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_POST(self) -> None:
        raw = self._read_body()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

        if not self._authorized(raw):
            expected = SETTINGS.get("webhook_token") or ""
            got = self.headers.get("x-signature", "")
            calc = hmac.new(expected.encode("utf-8"), raw, hashlib.sha1).hexdigest() if expected else ""
            preview = raw[:80].decode("utf-8", "replace")
            sys.stderr.write(
                f"[qqbot] 事件签名校验失败，已忽略 | len={len(raw)} got={got} calc=sha1={calc} body={preview!r}\n"
            )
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
    groups = SETTINGS.get("groups") or []
    group_id = int(groups[0]) if groups else 999999
    sender = (SETTINGS.get("admins") or [123456])[0]
    event = {
        "post_type": "message",
        "message_type": "group",
        "group_id": group_id,
        "user_id": sender,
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

    global SETTINGS, SYSTEM_PROMPT
    SETTINGS = load_config(Path(args.config))
    SYSTEM_PROMPT = load_system_prompt()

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
