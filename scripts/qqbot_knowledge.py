"""QQ 群聊机器人与知识库之间的检索、预扫描与待审草案管理工具（零第三方依赖）。"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TZ_SHANGHAI = timezone(timedelta(hours=8))

GLOSSARY_REL = Path("knowledge/glossary.json")
SOURCES_REL = Path("knowledge/sources.json")
QQBOT_TERMS_REL = Path("knowledge/community/qq-bots/terminology.json")
PROPOSALS_REL = Path("knowledge/community/qq-bots/pending-proposals.json")

FORBIDDEN_DESCRIPTION_PATTERNS = (
    r"版本|项目边界|适用范围|本仓库|本词条|委托方|附件|提示词|本轮",
    r"(?<![\w])[A-Za-z]:[\\/]",
    r"\b(?=[a-f0-9]*[a-f])(?=[a-f0-9]*\d)[a-f0-9]{7,40}\b",
    r"[\w./-]+\.(?:rs|md|py|toml|json|ya?ml|txt|js|html|dll|exe|bat)\b",
    r"(?m)^\s*(?:出处|来源|资料定位|证据定位)[：:]",
)

VALID_CATEGORIES = {
    "concept",
    "gameplay",
    "input",
    "rating",
    "attribute",
    "skill",
    "boss",
    "minion",
    "equipment",
    "mechanics",
    "implementation",
    "api",
    "tool",
    "command",
    "community",
    "competition",
    "forum-tag",
    "language-only",
}

# 单字词在日常中文对话中极易误触发，扫描聊天文本时默认跳过（用户显式问及或精确查词时仍可查到）
AMBIGUOUS_SINGLE_CHAR_TERMS = {
    "号", "区", "入", "桂", "攻", "防", "速", "敏", "魔", "抗", "智", "蚊", "T", "t",
}


def _now_shanghai() -> datetime:
    return datetime.now(TZ_SHANGHAI)


def _today_str() -> str:
    return _now_shanghai().strftime("%Y-%m-%d")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def validate_reading_text(text: str, label: str = "text") -> list[str]:
    """检查文本是否符合知识库正文规范，返回违规提示列表。"""
    errors: list[str] = []
    prose = re.sub(r"https?://[^\s<>]+", "", text or "")
    for pattern in FORBIDDEN_DESCRIPTION_PATTERNS:
        match = re.search(pattern, prose, re.I)
        if match:
            errors.append(f"{label} 包含禁止出现的内容：{match.group()}")
    return errors


def _compact_term(term: dict[str, Any], include_detail: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": term["id"],
        "term": term["term"],
        "aliases": term.get("aliases", []),
        "category": term.get("category", ""),
        "outdated": bool(term.get("outdated", False)),
        "status": term.get("status", "unverified"),
        "definition": term.get("definition", ""),
        "source_ids": term.get("source_ids", []),
        "checked_at": term.get("checked_at", ""),
    }
    if include_detail:
        out["detailed_description"] = term.get("detailed_description", "")
        if term.get("context_notes"):
            out["context_notes"] = [
                {
                    "context_id": note["context_id"],
                    "explanation": note["explanation"],
                    "source_ids": note.get("source_ids", []),
                }
                for note in term["context_notes"]
            ]
    return out


def lookup_term(
    query: str,
    include_outdated: bool = True,
    root: Path = ROOT,
) -> dict[str, Any]:
    """按词条 ID、名称或别名精确/模糊查询词条完整说明。"""
    q = (query or "").strip()
    if not q:
        return {"found": False, "query": query, "matches": [], "suggestions": []}

    glossary = _read_json(root / GLOSSARY_REL)
    terms = glossary.get("terms", [])
    q_lower = q.lower()

    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []

    for term in terms:
        if not include_outdated and term.get("outdated"):
            continue
        names = [term["id"], term["term"], *term.get("aliases", [])]
        names_lower = [n.lower() for n in names if n]
        if q_lower in names_lower:
            exact.append(_compact_term(term, include_detail=True))
        elif any(q_lower in n or n in q_lower for n in names_lower if len(n) >= 2):
            partial.append(_compact_term(term, include_detail=True))

    if exact:
        return {
            "found": True,
            "match_type": "exact",
            "query": q,
            "matches": exact,
        }
    if partial:
        return {
            "found": True,
            "match_type": "partial",
            "query": q,
            "matches": partial[:5],
        }

    search_res = search_knowledge(q, include_outdated=include_outdated, limit=5, root=root)
    return {
        "found": False,
        "query": q,
        "matches": [],
        "suggestions": [
            {"id": item["id"], "term": item["term"], "definition": item["definition"]}
            for item in search_res["results"]
        ],
    }


def _tokenize_query(query: str) -> list[str]:
    tokens = [tok.strip().lower() for tok in re.split(r"[\s,，。？！?!、/]+", query) if tok.strip()]
    if query.strip().lower() not in tokens and query.strip():
        tokens.insert(0, query.strip().lower())
    return list(dict.fromkeys(tokens))


def search_knowledge(
    query: str,
    category: str | None = None,
    include_outdated: bool = True,
    limit: int = 8,
    root: Path = ROOT,
) -> dict[str, Any]:
    """在术语表与语境补充中按关键词检索相关词条。"""
    q = (query or "").strip()
    if not q:
        return {"query": query, "total": 0, "results": []}

    glossary = _read_json(root / GLOSSARY_REL)
    tokens = _tokenize_query(q)
    scored: list[tuple[int, dict[str, Any]]] = []

    for term in glossary.get("terms", []):
        if not include_outdated and term.get("outdated"):
            continue
        if category and term.get("category") != category:
            continue

        score = 0
        t_id = term["id"].lower()
        t_name = term["term"].lower()
        aliases = [a.lower() for a in term.get("aliases", [])]
        defn = term.get("definition", "").lower()
        detail = term.get("detailed_description", "").lower()
        notes_text = " ".join(n.get("explanation", "").lower() for n in term.get("context_notes", []))

        for tok in tokens:
            if tok == t_id or tok == t_name or tok in aliases:
                score += 20
            else:
                if tok in t_name or tok in t_id:
                    score += 10
                if any(tok in a for a in aliases):
                    score += 8
                if tok in defn:
                    score += 5
                if tok in detail:
                    score += 2
                if tok in notes_text:
                    score += 2

        if score > 0:
            scored.append((score, term))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    results = []
    for score, term in scored[: max(1, min(limit, 20))]:
        item = _compact_term(term, include_detail=False)
        item["score"] = score
        detail = term.get("detailed_description", "")
        if detail:
            item["detail_preview"] = detail[:280] + ("..." if len(detail) > 280 else "")
        results.append(item)

    return {"query": q, "total": len(scored), "results": results}


def get_source(source_id: str, root: Path = ROOT) -> dict[str, Any]:
    """根据 source_id 查询来源元数据与原始链接。"""
    sid = (source_id or "").strip()
    sources = _read_json(root / SOURCES_REL).get("sources", [])
    for src in sources:
        if src.get("id") == sid:
            return {"found": True, "source": src}
    return {"found": False, "source_id": sid, "source": None}


def _is_ascii_word(text: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_+-]+", text))


def scan_terms_in_text(
    text: str,
    limit: int = 10,
    include_outdated: bool = True,
    root: Path = ROOT,
) -> dict[str, Any]:
    """扫描一段群聊消息里出现的名竞黑话与技能/术语，返回轻量定义用于上下文预热。"""
    msg = (text or "").strip()
    if not msg:
        return {"hits": [], "ambiguous_single_chars": []}

    msg_lower = msg.lower()
    glossary = _read_json(root / GLOSSARY_REL)

    # 构建候选表面词 -> 词条列表
    candidates: list[tuple[str, dict[str, Any]]] = []
    for term in glossary.get("terms", []):
        if not include_outdated and term.get("outdated"):
            continue
        surface_forms = list(dict.fromkeys([term["term"], *term.get("aliases", [])]))
        for form in surface_forms:
            form_s = form.strip()
            if not form_s:
                continue
            candidates.append((form_s, term))

    # 优先匹配较长的词形，避免短词抢占
    candidates.sort(key=lambda pair: (-len(pair[0]), pair[1]["id"]))

    matched_term_ids: set[str] = set()
    hits: list[dict[str, Any]] = []
    ambiguous_hits: list[str] = []

    for form, term in candidates:
        if term["id"] in matched_term_ids:
            continue
        if form in AMBIGUOUS_SINGLE_CHAR_TERMS:
            if form in msg:
                ambiguous_hits.append(form)
            continue

        matched = False
        if _is_ascii_word(form):
            if len(form) <= 2 and form.lower() not in {"pp", "pd", "qp", "qd", "rp", "py", "ol", "1a", "1b", "2a", "2b", "3a"}:
                continue
            pattern = r"(?<![A-Za-z0-9_])" + re.escape(form.lower()) + r"(?![A-Za-z0-9_])"
            matched = bool(re.search(pattern, msg_lower))
        else:
            matched = form.lower() in msg_lower

        if matched:
            matched_term_ids.add(term["id"])
            hits.append(
                {
                    "id": term["id"],
                    "term": term["term"],
                    "matched_text": form,
                    "category": term.get("category", ""),
                    "outdated": bool(term.get("outdated", False)),
                    "definition": term.get("definition", ""),
                }
            )
            if len(hits) >= limit:
                break

    return {
        "hits": hits,
        "ambiguous_single_chars": sorted(set(ambiguous_hits)),
    }


def _slugify_id(term: str, existing_ids: set[str]) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-")
    base = f"qq-{ascii_part}" if ascii_part else f"qq-term-{_now_shanghai().strftime('%Y%m%d%H%M%S')}"
    candidate = base
    idx = 2
    while candidate in existing_ids:
        candidate = f"{base}-{idx}"
        idx += 1
    return candidate


def _load_proposals(root: Path) -> dict[str, Any]:
    path = root / PROPOSALS_REL
    if not path.exists():
        return {
            "schema_version": "0.1",
            "description": "QQ 群聊机器人收集的新黑话或词条补充草案；在管理员确认采纳前，不写入正式知识库。",
            "proposals": [],
        }
    return _read_json(path)


def propose_term(
    term: str,
    definition: str,
    detailed_description: str = "",
    aliases: list[str] | None = None,
    category: str = "community",
    outdated: bool = False,
    submitted_by: str = "",
    group_id: str = "",
    raw_context: str = "",
    target_term_id: str | None = None,
    proposed_id: str | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    """将群友提供的新黑话或补充解释写入独立的待审核草案文件（不改主知识库）。"""
    term_clean = (term or "").strip()
    def_clean = (definition or "").strip()
    detail_clean = (detailed_description or "").strip()
    alias_list = [a.strip() for a in (aliases or []) if a and a.strip()]

    if not term_clean or not def_clean:
        return {"ok": False, "error": "term 和 definition 不能为空。"}
    if category not in VALID_CATEGORIES:
        return {"ok": False, "error": f"无效分类 {category}，可选值：{sorted(VALID_CATEGORIES)}"}

    # 校验正文是否触犯仓库写作规则
    text_errors = validate_reading_text(detail_clean or def_clean, label=term_clean)
    if text_errors:
        return {"ok": False, "error": "正文未通过格式规范检查", "details": text_errors}

    glossary = _read_json(root / GLOSSARY_REL)
    terms = glossary.get("terms", [])
    existing_by_id = {t["id"]: t for t in terms}

    if target_term_id and target_term_id not in existing_by_id:
        return {"ok": False, "error": f"要补充的目标词条不存在：{target_term_id}"}

    # 查重
    conflicts: list[dict[str, str]] = []
    check_names = {term_clean.lower(), *(a.lower() for a in alias_list)}
    for existing in terms:
        if target_term_id and existing["id"] == target_term_id:
            continue
        existing_names = {existing["term"].lower(), *(a.lower() for a in existing.get("aliases", []))}
        overlap = check_names & existing_names
        if overlap:
            conflicts.append(
                {
                    "id": existing["id"],
                    "term": existing["term"],
                    "overlap": ", ".join(sorted(overlap)),
                    "definition": existing["definition"],
                }
            )

    proposals_doc = _load_proposals(root)
    proposals = proposals_doc.setdefault("proposals", [])

    pending_duplicates = [
        p["proposal_id"]
        for p in proposals
        if p.get("review_status") == "pending"
        and p.get("entry", {}).get("term", "").lower() == term_clean.lower()
    ]

    date_tag = _now_shanghai().strftime("%Y%m%d")
    seq = sum(1 for p in proposals if p.get("proposal_id", "").startswith(f"prop-{date_tag}-")) + 1
    proposal_id = f"prop-{date_tag}-{seq:03d}"

    record = {
        "proposal_id": proposal_id,
        "action": "enrich" if target_term_id else "create",
        "target_term_id": target_term_id,
        "review_status": "pending",
        "submitted_at": _now_shanghai().isoformat(timespec="seconds"),
        "submitted_by": submitted_by or "unknown",
        "group_id": group_id or "",
        "raw_context": raw_context or "",
        "entry": {
            "proposed_id": proposed_id or "",
            "term": term_clean,
            "aliases": alias_list,
            "definition": def_clean,
            "detailed_description": detail_clean or def_clean,
            "category": category,
            "outdated": bool(outdated),
        },
        "conflicts_detected": conflicts,
        "reviewed_by": None,
        "reviewed_at": None,
        "review_note": "",
        "committed_term_id": None,
    }
    proposals.append(record)
    _write_json(root / PROPOSALS_REL, proposals_doc)

    return {
        "ok": True,
        "proposal_id": proposal_id,
        "review_status": "pending",
        "saved_to": PROPOSALS_REL.as_posix(),
        "conflicts": conflicts,
        "pending_duplicates": pending_duplicates,
        "message": "已写入待审核草案文件，等待管理员确认后再决定是否合入正式知识库。",
    }


def list_proposals(status: str = "pending", root: Path = ROOT) -> dict[str, Any]:
    """查看草案列表，默认仅显示 pending。"""
    proposals = _load_proposals(root).get("proposals", [])
    if status and status != "all":
        filtered = [p for p in proposals if p.get("review_status") == status]
    else:
        filtered = proposals
    return {"total": len(filtered), "status": status, "proposals": filtered}


def approve_proposal(
    proposal_id: str,
    reviewer: str,
    review_note: str = "",
    override_id: str | None = None,
    mark_verified: bool = False,
    root: Path = ROOT,
) -> dict[str, Any]:
    """管理员确认采纳后，将草案正式写入主知识库、来源目录和 qq-bots/terminology.json。"""
    if not (reviewer or "").strip():
        return {"ok": False, "error": "必须提供审核管理员标识（reviewer）。"}

    proposals_doc = _load_proposals(root)
    proposals = proposals_doc.get("proposals", [])
    target = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
    if target is None:
        return {"ok": False, "error": f"未找到草案：{proposal_id}"}
    if target.get("review_status") != "pending":
        return {"ok": False, "error": f"草案 {proposal_id} 当前状态为 {target.get('review_status')}，无法重复采纳。"}

    entry = target["entry"]
    text_errors = validate_reading_text(entry.get("detailed_description", ""), label=entry["term"])
    if text_errors:
        return {"ok": False, "error": "草案正文未通过规范检查，拒绝入库", "details": text_errors}

    glossary_path = root / GLOSSARY_REL
    sources_path = root / SOURCES_REL
    qqbot_terms_path = root / QQBOT_TERMS_REL

    glossary = _read_json(glossary_path)
    sources_doc = _read_json(sources_path)
    qqbot_terms = _read_json(qqbot_terms_path)

    today = _today_str()
    source_id = f"qqbot-{proposal_id}"
    existing_source_ids = {s["id"] for s in sources_doc.get("sources", [])}
    if source_id not in existing_source_ids:
        sources_doc["sources"].append(
            {
                "id": source_id,
                "title": f"QQ群社区补充：{entry['term']}（{proposal_id}）",
                "local_path": PROPOSALS_REL.as_posix(),
                "type": "community-oral",
                "accessed_at": today,
                "read_status": "maintainer_reviewed",
                "notes": (
                    f"由 {target.get('submitted_by') or '群友'} 于 {target.get('submitted_at', today)} 提供，"
                    f"经管理员 {reviewer} 审核采纳。"
                    + (f" 原话摘要：{target['raw_context']}" if target.get("raw_context") else "")
                ),
            }
        )

    term_status = "source_supported" if mark_verified else "unverified"
    glossary_terms = glossary["terms"]
    existing_ids = {t["id"] for t in glossary_terms}

    if target.get("action") == "enrich" and target.get("target_term_id"):
        tid = target["target_term_id"]
        g_term = next((t for t in glossary_terms if t["id"] == tid), None)
        if g_term is None:
            return {"ok": False, "error": f"目标词条不存在：{tid}"}
        ctx_id = f"qqbot-{proposal_id}"
        note = {
            "context_id": ctx_id,
            "scope": f"QQ群社区补充（审核人：{reviewer}，{today}）。",
            "explanation": entry["detailed_description"] or entry["definition"],
            "source_ids": [source_id],
            "checked_at": today,
        }
        g_term.setdefault("context_notes", []).append(note)
        g_term.setdefault("context_refs", []).append(
            {"path": "community/qq-bots/terminology.json", "context_id": ctx_id}
        )
        if source_id not in g_term["source_ids"]:
            g_term["source_ids"].append(source_id)
        for alias in entry.get("aliases", []):
            if alias not in g_term["aliases"]:
                g_term["aliases"].append(alias)

        qqbot_terms.setdefault("enrichments", []).append(
            {
                "context_id": ctx_id,
                "term_id": tid,
                "scope": note["scope"],
                "explanation": note["explanation"],
                "aliases_add": entry.get("aliases", []),
                "source_ids": [source_id],
                "checked_at": today,
            }
        )
        committed_id = tid
    else:
        desired_id = (override_id or entry.get("proposed_id") or "").strip()
        if desired_id:
            if desired_id in existing_ids:
                return {"ok": False, "error": f"词条 ID 已存在：{desired_id}"}
            if not re.fullmatch(r"[a-z0-9-]+", desired_id):
                return {"ok": False, "error": f"词条 ID 只能使用小写字母、数字和连字符：{desired_id}"}
            committed_id = desired_id
        else:
            committed_id = _slugify_id(entry["term"], existing_ids)

        new_term = {
            "id": committed_id,
            "term": entry["term"],
            "aliases": entry.get("aliases", []),
            "definition": entry["definition"],
            "category": entry["category"],
            "status": term_status,
            "source_ids": [source_id],
            "checked_at": today,
            "detailed_description": entry["detailed_description"],
            "outdated": bool(entry.get("outdated", False)),
            "origin": "community-curation",
        }
        glossary_terms.append(new_term)
        qqbot_terms.setdefault("terms", []).append(copy.deepcopy(new_term))

    target["review_status"] = "approved"
    target["reviewed_by"] = reviewer
    target["reviewed_at"] = _now_shanghai().isoformat(timespec="seconds")
    target["review_note"] = review_note
    target["committed_term_id"] = committed_id

    _write_json(sources_path, sources_doc)
    _write_json(glossary_path, glossary)
    _write_json(qqbot_terms_path, qqbot_terms)
    _write_json(root / PROPOSALS_REL, proposals_doc)

    return {
        "ok": True,
        "proposal_id": proposal_id,
        "committed_term_id": committed_id,
        "source_id": source_id,
        "status": term_status,
        "message": f"已采纳草案 {proposal_id}，并正式写入词条 {committed_id}。",
    }


def reject_proposal(
    proposal_id: str,
    reviewer: str,
    reason: str = "",
    root: Path = ROOT,
) -> dict[str, Any]:
    """管理员拒绝草案，仅更新草案状态，不改动正式知识库。"""
    if not (reviewer or "").strip():
        return {"ok": False, "error": "必须提供审核管理员标识（reviewer）。"}

    proposals_doc = _load_proposals(root)
    proposals = proposals_doc.get("proposals", [])
    target = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
    if target is None:
        return {"ok": False, "error": f"未找到草案：{proposal_id}"}
    if target.get("review_status") != "pending":
        return {"ok": False, "error": f"草案 {proposal_id} 当前状态为 {target.get('review_status')}，无法拒绝。"}

    target["review_status"] = "rejected"
    target["reviewed_by"] = reviewer
    target["reviewed_at"] = _now_shanghai().isoformat(timespec="seconds")
    target["review_note"] = reason
    _write_json(root / PROPOSALS_REL, proposals_doc)

    return {
        "ok": True,
        "proposal_id": proposal_id,
        "review_status": "rejected",
        "message": f"已拒绝草案 {proposal_id}，正式知识库未做修改。",
    }


def get_function_schemas() -> list[dict[str, Any]]:
    """导出标准 Function Calling 工具定义（可直接传给 Gemini / OpenAI API）。"""
    return [
        {
            "name": "lookup_term",
            "description": "按词条名、别名或 ID 查询《名字竞技场》黑话、技能、Boss、评分指标或工具的完整解释。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要查询的黑话、技能名、别名或缩写（如 符木、cqp、青雉）。"},
                    "include_outdated": {"type": "boolean", "description": "是否包含已过时的历史词条，默认 true。"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "search_knowledge",
            "description": "当不确定准确词条名时，按关键词或分类检索知识库中最相关的词条摘要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "问题或关键词，支持空格分隔多个词。"},
                    "category": {"type": "string", "description": "可选分类过滤，如 skill、rating、community、tool、boss。"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 8。"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "get_source",
            "description": "根据词条里的 source_id 查询原始来源标题、链接和局限说明。",
            "parameters": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string", "description": "词条 source_ids 中的来源 ID。"},
                },
                "required": ["source_id"],
            },
        },
        {
            "name": "scan_terms_in_text",
            "description": "扫描一段群聊发言中出现的名竞黑话与缩写，返回命中的词条简短释义。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "群聊消息原文。"},
                    "limit": {"type": "integer", "description": "最多返回命中数，默认 10。"},
                },
                "required": ["text"],
            },
        },
        {
            "name": "propose_term",
            "description": "将群友教的新黑话或词条补充写到待审核草案文件（不直接改正式知识库，需等管理员确认）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "term": {"type": "string", "description": "新黑话或词条主名称。"},
                    "definition": {"type": "string", "description": "1~2 句简明定义。"},
                    "detailed_description": {"type": "string", "description": "详细解释（Markdown，不得包含文件名、本地路径或 AI 免责声明）。"},
                    "aliases": {"type": "array", "items": {"type": "string"}, "description": "常见别名或缩写列表。"},
                    "category": {"type": "string", "description": "分类，新黑话一般填 community、rating 或 tool。"},
                    "outdated": {"type": "boolean", "description": "是否为已过时的历史说法，默认 false。"},
                    "submitted_by": {"type": "string", "description": "提供该说法的群友标识（QQ号或昵称）。"},
                    "group_id": {"type": "string", "description": "来源 QQ 群号。"},
                    "raw_context": {"type": "string", "description": "群友原话或上下文摘录。"},
                    "target_term_id": {"type": "string", "description": "如果是补充已有词条，填目标词条 ID；新词条留空。"},
                },
                "required": ["term", "definition"],
            },
        },
        {
            "name": "list_proposals",
            "description": "列出当前待审核、已采纳或已拒绝的黑话草案。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["pending", "approved", "rejected", "all"], "description": "筛选状态，默认 pending。"},
                },
            },
        },
        {
            "name": "approve_proposal",
            "description": "仅限管理员明确确认采纳后调用：将指定草案正式写入知识库。",
            "parameters": {
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "string", "description": "草案 ID（如 prop-20261211-001）。"},
                    "reviewer": {"type": "string", "description": "确认采纳的管理员标识（QQ号或昵称）。"},
                    "review_note": {"type": "string", "description": "可选审核备注。"},
                    "override_id": {"type": "string", "description": "可选：指定正式入库使用的英文词条 ID。"},
                },
                "required": ["proposal_id", "reviewer"],
            },
        },
        {
            "name": "reject_proposal",
            "description": "仅限管理员确认拒绝后调用：将草案标记为已拒绝，不写入知识库。",
            "parameters": {
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "string", "description": "草案 ID。"},
                    "reviewer": {"type": "string", "description": "审核管理员标识。"},
                    "reason": {"type": "string", "description": "拒绝原因。"},
                },
                "required": ["proposal_id", "reviewer"],
            },
        },
    ]


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Namerena QQ Bot 知识库工具 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_lookup = sub.add_parser("lookup", help="按词条名或别名查词条")
    p_lookup.add_argument("query")
    p_lookup.add_argument("--no-outdated", action="store_true")

    p_search = sub.add_parser("search", help="关键词搜索知识库")
    p_search.add_argument("query")
    p_search.add_argument("--category")
    p_search.add_argument("--limit", type=int, default=8)

    p_source = sub.add_parser("source", help="查询来源元数据")
    p_source.add_argument("source_id")

    p_scan = sub.add_parser("scan", help="扫描文本中的黑话")
    p_scan.add_argument("text")
    p_scan.add_argument("--limit", type=int, default=10)

    p_prop = sub.add_parser("propose", help="写入待审核草案（不改正式库）")
    p_prop.add_argument("--term", required=True)
    p_prop.add_argument("--definition", required=True)
    p_prop.add_argument("--detail", default="")
    p_prop.add_argument("--aliases", nargs="*", default=[])
    p_prop.add_argument("--category", default="community")
    p_prop.add_argument("--outdated", action="store_true")
    p_prop.add_argument("--submitted-by", default="")
    p_prop.add_argument("--group-id", default="")
    p_prop.add_argument("--raw-context", default="")
    p_prop.add_argument("--target-term-id")

    p_list = sub.add_parser("list-proposals", help="查看待审草案")
    p_list.add_argument("--status", default="pending")

    p_approve = sub.add_parser("approve", help="管理员确认采纳草案入库")
    p_approve.add_argument("proposal_id")
    p_approve.add_argument("--reviewer", required=True)
    p_approve.add_argument("--note", default="")
    p_approve.add_argument("--id", dest="override_id")
    p_approve.add_argument("--verified", action="store_true")

    p_reject = sub.add_parser("reject", help="管理员拒绝草案")
    p_reject.add_argument("proposal_id")
    p_reject.add_argument("--reviewer", required=True)
    p_reject.add_argument("--reason", default="")

    sub.add_parser("schema", help="输出 Function Calling 工具声明 JSON")

    args = parser.parse_args(argv)
    if args.cmd == "lookup":
        res = lookup_term(args.query, include_outdated=not args.no_outdated)
    elif args.cmd == "search":
        res = search_knowledge(args.query, category=args.category, limit=args.limit)
    elif args.cmd == "source":
        res = get_source(args.source_id)
    elif args.cmd == "scan":
        res = scan_terms_in_text(args.text, limit=args.limit)
    elif args.cmd == "propose":
        res = propose_term(
            term=args.term,
            definition=args.definition,
            detailed_description=args.detail,
            aliases=args.aliases,
            category=args.category,
            outdated=args.outdated,
            submitted_by=args.submitted_by,
            group_id=args.group_id,
            raw_context=args.raw_context,
            target_term_id=args.target_term_id,
        )
    elif args.cmd == "list-proposals":
        res = list_proposals(status=args.status)
    elif args.cmd == "approve":
        res = approve_proposal(
            args.proposal_id,
            reviewer=args.reviewer,
            review_note=args.note,
            override_id=args.override_id,
            mark_verified=args.verified,
        )
    elif args.cmd == "reject":
        res = reject_proposal(args.proposal_id, reviewer=args.reviewer, reason=args.reason)
    else:
        res = get_function_schemas()

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
