"""基于 Python 标准库的轻量 stdio MCP Server，暴露 namerena 知识检索与草案管理工具。"""

from __future__ import annotations

import json
import sys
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
    raise KeyError(f"Unknown tool: {name}")


def handle_request(request: dict[str, Any]) -> dict[str, Any] | None:
    req_id = request.get("id")
    method = request.get("method", "")
    params = request.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        tools = [
            {
                "name": schema["name"],
                "description": schema["description"],
                "inputSchema": schema["parameters"],
            }
            for schema in kb.get_function_schemas()
        ]
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            payload = _dispatch_tool(tool_name, arguments)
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

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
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
