"""基于 Python 标准库的轻量 stdio MCP Server，暴露 namerena 知识检索、草案管理与日志工具。"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import qqbot_knowledge as kb  # noqa: E402

SERVER_INFO = {
    "name": "namerena-knowledge",
    "version": "0.1.0",
}

PROTOCOL_VERSION = "2024-11-05"


def _disabled_tools() -> set[str]:
    raw = os.environ.get("NAMERENA_MCP_DISABLED_TOOLS", "")
    return {item.strip() for item in raw.split(",") if item.strip()}

_stderr_logger = logging.getLogger("namerena.mcp")
if not _stderr_logger.handlers:
    _stderr_logger.setLevel(logging.INFO)
    _stderr_logger.propagate = False
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter("%(asctime)s [MCP %(levelname)s] %(message)s"))
    _stderr_logger.addHandler(_h)


def _dispatch_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "lookup_term":
        return kb.lookup_term(
            query=arguments.get("query", ""),
            include_outdated=arguments.get("include_outdated", True),
        )
    if name == "search_knowledge":
        return kb.search_knowledge(
            query=arguments.get("query", ""),
            category=arguments.get("category"),
            limit=arguments.get("limit", 8),
        )
    if name == "get_source":
        return kb.get_source(source_id=arguments.get("source_id", ""))
    if name == "lookup_mechanics":
        return kb.lookup_mechanics(
            query=arguments.get("query", ""),
            include_general=arguments.get("include_general", False),
        )
    if name == "scan_terms_in_text":
        return kb.scan_terms_in_text(
            text=arguments.get("text", ""),
            limit=arguments.get("limit", 10),
        )
    if name == "propose_term":
        return kb.propose_term(
            term=arguments.get("term", ""),
            definition=arguments.get("definition", ""),
            detailed_description=arguments.get("detailed_description", ""),
            aliases=arguments.get("aliases"),
            category=arguments.get("category", "community"),
            outdated=arguments.get("outdated", False),
            submitted_by=arguments.get("submitted_by", ""),
            group_id=arguments.get("group_id", ""),
            raw_context=arguments.get("raw_context", ""),
            target_term_id=arguments.get("target_term_id"),
            proposed_id=arguments.get("proposed_id"),
        )
    if name == "capture_unknown":
        return kb.capture_unknown(
            term=arguments.get("term", ""),
            note=arguments.get("note", ""),
            submitted_by=arguments.get("submitted_by", ""),
            group_id=arguments.get("group_id", ""),
            raw_context=arguments.get("raw_context", ""),
            question=arguments.get("question", ""),
        )
    if name == "complete_proposal":
        return kb.complete_proposal(
            proposal_id=arguments.get("proposal_id", ""),
            definition=arguments.get("definition", ""),
            detailed_description=arguments.get("detailed_description", ""),
            aliases=arguments.get("aliases"),
            category=arguments.get("category", "community"),
            notes=arguments.get("notes", ""),
        )
    if name == "list_proposals":
        return kb.list_proposals(status=arguments.get("status", "pending"))
    if name == "approve_proposal":
        return kb.approve_proposal(
            proposal_id=arguments.get("proposal_id", ""),
            reviewer=arguments.get("reviewer", ""),
            review_note=arguments.get("review_note", ""),
            override_id=arguments.get("override_id"),
            mark_verified=arguments.get("mark_verified", False),
        )
    if name == "reject_proposal":
        return kb.reject_proposal(
            proposal_id=arguments.get("proposal_id", ""),
            reviewer=arguments.get("reviewer", ""),
            reason=arguments.get("reason", ""),
        )
    if name == "log_bot_interaction":
        return kb.log_interaction(
            user_message=arguments.get("user_message", ""),
            bot_reply=arguments.get("bot_reply", ""),
            group_id=arguments.get("group_id", ""),
            user_id=arguments.get("user_id", ""),
            model=arguments.get("model", ""),
            tools_used=arguments.get("tools_used"),
            scan_hit_ids=arguments.get("scan_hit_ids"),
            latency_ms=arguments.get("latency_ms"),
            feedback=arguments.get("feedback", ""),
            note=arguments.get("note", ""),
        )
    if name == "get_log_summary":
        return kb.summarize_logs(
            days=arguments.get("days", 7),
            top_n=arguments.get("top_n", 10),
        )
    raise KeyError(f"Unknown tool: {name}")


def handle_request(request: dict[str, Any]) -> dict[str, Any] | None:
    started = time.perf_counter()
    req_id = request.get("id")
    method = request.get("method", "")
    params = request.get("params") or {}

    if method == "notifications/initialized":
        kb.record_event("mcp_request", {"method": method, "id": req_id})
        return None

    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
        kb.record_event("mcp_request", {"method": method, "id": req_id, "duration_ms": round((time.perf_counter() - started) * 1000, 2)})
        return resp

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        disabled = _disabled_tools()
        tools = [
            {
                "name": schema["name"],
                "description": schema["description"],
                "inputSchema": schema["parameters"],
            }
            for schema in kb.get_function_schemas()
            if schema["name"] not in disabled
        ]
        kb.record_event("mcp_request", {"method": method, "id": req_id, "tool_count": len(tools)})
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            if tool_name in _disabled_tools():
                raise PermissionError(f"Tool disabled by server policy: {tool_name}")
            payload = _dispatch_tool(tool_name, arguments)
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            _stderr_logger.info("tools/call %s ok (%.2f ms)", tool_name, elapsed_ms)
            kb.record_event(
                "mcp_tool_call",
                {
                    "id": req_id,
                    "tool": tool_name,
                    "arg_keys": sorted(arguments.keys()),
                    "is_error": False,
                    "duration_ms": elapsed_ms,
                },
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(payload, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            _stderr_logger.warning("tools/call %s failed: %s (%.2f ms)", tool_name, exc, elapsed_ms)
            kb.record_event(
                "mcp_tool_call",
                {
                    "id": req_id,
                    "tool": tool_name,
                    "arg_keys": sorted(arguments.keys()),
                    "is_error": True,
                    "error": str(exc),
                    "duration_ms": elapsed_ms,
                },
                level="ERROR",
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None

    kb.record_event("mcp_request", {"method": method, "id": req_id, "is_error": True, "error": "Method not found"}, level="WARNING")
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
    _stderr_logger.info("Starting namerena-knowledge MCP stdio server")
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
            _stderr_logger.warning("JSON parse error: %s", exc)
            kb.record_event("mcp_parse_error", {"error": str(exc)}, level="ERROR")
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
