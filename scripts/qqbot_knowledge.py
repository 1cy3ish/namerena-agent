"""QQ 群聊机器人与知识库之间的检索、预扫描、待审草案管理及运行日志工具（零第三方依赖）。"""

from __future__ import annotations

import argparse
import copy
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TZ_SHANGHAI = timezone(timedelta(hours=8))

GLOSSARY_REL = Path("knowledge/glossary.json")
SOURCES_REL = Path("knowledge/sources.json")
QQBOT_TERMS_REL = Path("knowledge/community/qq-bots/terminology.json")
PROPOSALS_REL = Path("knowledge/community/qq-bots/pending-proposals.json")
MECHANICS_REL = Path("knowledge/community/tutorials-and-history/skill-mechanics.json")
DEFAULT_LOG_DIR_NAME = ".qqbot-logs"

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
    "player",
    "name",
}

# 单字词在日常中文对话中极易误触发，扫描聊天文本时默认跳过（用户显式问及或精确查词时仍可查到）
AMBIGUOUS_SINGLE_CHAR_TERMS = {
    "号", "区", "入", "桂", "攻", "防", "速", "敏", "魔", "抗", "智", "蚊", "T", "t",
}

_LOG_LOCK = threading.Lock()
_FILE_LOGGERS: dict[str, logging.Logger] = {}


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


def resolve_log_dir(root: Path = ROOT, log_dir: Path | None = None) -> Path:
    """解析日志目录，支持参数覆盖或环境变量 NAMERENA_LOG_DIR。"""
    if log_dir is not None:
        return Path(log_dir)
    env_dir = os.environ.get("NAMERENA_LOG_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return root / DEFAULT_LOG_DIR_NAME


def _get_text_logger(target_log_dir: Path) -> logging.Logger:
    key = str(target_log_dir.resolve())
    logger = _FILE_LOGGERS.get(key)
    if logger is not None:
        return logger

    target_log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"namerena.qqbot.{abs(hash(key))}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = RotatingFileHandler(
            target_log_dir / "qqbot.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S%z",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    _FILE_LOGGERS[key] = logger
    return logger


def record_event(
    event: str,
    payload: dict[str, Any],
    *,
    level: str = "INFO",
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """同时写入每日结构化 JSONL 事件日志与可读文本滚动日志。"""
    now = _now_shanghai()
    entry = {
        "timestamp": now.isoformat(timespec="milliseconds"),
        "level": level.upper(),
        "event": event,
        **payload,
    }
    target_dir = resolve_log_dir(root=root, log_dir=log_dir)
    jsonl_path = target_dir / f"events-{now.strftime('%Y-%m-%d')}.jsonl"
    summary_parts = [f"event={event}"]
    for k, v in payload.items():
        if v is None or v == "" or v == []:
            continue
        text_v = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        if len(text_v) > 160:
            text_v = text_v[:157] + "..."
        summary_parts.append(f"{k}={text_v}")
    text_line = " | ".join(summary_parts)

    with _LOG_LOCK:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            with jsonl_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            text_logger = _get_text_logger(target_dir)
            log_fn = getattr(text_logger, level.lower(), text_logger.info)
            log_fn(text_line)
        except OSError:
            # 日志写入失败不应阻塞主流程问答
            pass
    return entry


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
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """按词条 ID、名称或别名精确/模糊查询词条完整说明。"""
    started = time.perf_counter()
    q = (query or "").strip()
    if not q:
        res = {"found": False, "query": query, "matches": [], "suggestions": []}
        record_event(
            "lookup_term",
            {"query": query, "found": False, "reason": "empty_query", "duration_ms": 0.0},
            root=root,
            log_dir=log_dir,
        )
        return res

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
        res = {
            "found": True,
            "match_type": "exact",
            "query": q,
            "matches": exact,
        }
    elif partial:
        res = {
            "found": True,
            "match_type": "partial",
            "query": q,
            "matches": partial[:5],
        }
    else:
        search_res = search_knowledge(
            q, include_outdated=include_outdated, limit=5, root=root, log_dir=log_dir, _log_event=False
        )
        res = {
            "found": False,
            "query": q,
            "matches": [],
            "suggestions": [
                {"id": item["id"], "term": item["term"], "definition": item["definition"]}
                for item in search_res["results"]
            ],
        }

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    mech_ids = set(_mechanics_index(root))
    for item in res["matches"]:
        if item["id"] in mech_ids:
            item["has_advanced_mechanics"] = True
    if any(item.get("has_advanced_mechanics") for item in res["matches"]):
        res["advanced_mechanics_available"] = True
        res["advanced_mechanics_hint"] = "群友只问「是什么」时用上面的简要解释即可；若继续追问判定、数值、叠加或例外，再调用 lookup_mechanics。"
    record_event(
        "lookup_term",
        {
            "query": q,
            "include_outdated": include_outdated,
            "found": res["found"],
            "match_type": res.get("match_type", "miss"),
            "matched_ids": [m["id"] for m in res["matches"]],
            "suggestion_ids": [s["id"] for s in res.get("suggestions", [])],
            "has_advanced_mechanics": bool(res.get("advanced_mechanics_available")),
            "duration_ms": elapsed_ms,
        },
        root=root,
        log_dir=log_dir,
    )
    return res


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
    log_dir: Path | None = None,
    _log_event: bool = True,
) -> dict[str, Any]:
    """在术语表与语境补充中按关键词检索相关词条。"""
    started = time.perf_counter()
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

    res = {"query": q, "total": len(scored), "results": results}
    if _log_event:
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        record_event(
            "search_knowledge",
            {
                "query": q,
                "category": category,
                "include_outdated": include_outdated,
                "total": len(scored),
                "returned_ids": [r["id"] for r in results],
                "duration_ms": elapsed_ms,
            },
            root=root,
            log_dir=log_dir,
        )
    return res


def _load_mechanics(root: Path = ROOT) -> dict[str, Any]:
    path = root / MECHANICS_REL
    if not path.exists():
        return {"general": [], "mechanics": []}
    return _read_json(path)


def _mechanics_index(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    return {entry["id"]: entry for entry in _load_mechanics(root).get("mechanics", []) if "id" in entry}


def lookup_mechanics(
    query: str,
    include_general: bool = False,
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """按技能名、别名或通用机制名查询进阶机制（判定、数值、叠加、例外）。

    只在群友追问具体机制时才应调用；只问「是什么」时用 lookup_term 的简要解释即可。
    """
    started = time.perf_counter()
    q = (query or "").strip()
    data = _load_mechanics(root)
    mechanics = data.get("mechanics", [])
    general = data.get("general", [])

    if not q:
        return {"found": False, "query": query, "mechanics": [], "general": []}

    q_lower = q.lower()

    general_hits: list[dict[str, Any]] = []
    for item in general:
        title = item.get("title", "").lower()
        detail = item.get("detail", "").lower()
        if q_lower in title or q_lower in detail:
            general_hits.append(item)

    by_id = {entry["id"]: entry for entry in mechanics}
    glossary = _read_json(root / GLOSSARY_REL)
    matched_ids: list[str] = []
    for term in glossary.get("terms", []):
        if term["id"] not in by_id:
            continue
        names = [term["id"], term["term"], *term.get("aliases", [])]
        if any(q_lower == str(name).lower() for name in names if name):
            matched_ids.append(term["id"])
    if not matched_ids:
        for term in glossary.get("terms", []):
            if term["id"] not in by_id:
                continue
            names = [term["term"], *term.get("aliases", [])]
            if any(q_lower in str(name).lower() or str(name).lower() in q_lower for name in names if len(str(name)) >= 2):
                matched_ids.append(term["id"])

    mech_hits = [by_id[tid] for tid in matched_ids if tid in by_id]

    if not mech_hits and not general_hits:
        for entry in mechanics:
            if q_lower in entry.get("term", "").lower():
                mech_hits.append(entry)
        if not mech_hits:
            for entry in mechanics:
                if q_lower in entry.get("mechanics", "").lower():
                    mech_hits.append(entry)
                    if len(mech_hits) >= 4:
                        break

    if include_general:
        seen_ids = {item.get("id") for item in general_hits}
        general_hits = general_hits + [item for item in general if item.get("id") not in seen_ids]

    result = {
        "found": bool(mech_hits or general_hits),
        "query": q,
        "mechanics": mech_hits[:5],
        "general": general_hits[:8],
        "source_ids": data.get("source_ids", []),
        "reminder": "先给结论，再按群友追问逐项展开；不要一次贴完整篇机制。",
    }
    if not result["found"]:
        result["hint"] = "进阶机制表里没有这个词，可先 lookup_term 看是否有收录，或说明暂未覆盖。"

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    record_event(
        "lookup_mechanics",
        {
            "query": q,
            "found": result["found"],
            "hit_ids": [entry["id"] for entry in mech_hits],
            "general_hit_ids": [entry["id"] for entry in general_hits],
            "include_general": include_general,
            "duration_ms": elapsed_ms,
        },
        root=root,
        log_dir=log_dir,
    )
    return result


def get_source(
    source_id: str,
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """根据 source_id 查询来源元数据与原始链接。"""
    started = time.perf_counter()
    sid = (source_id or "").strip()
    sources = _read_json(root / SOURCES_REL).get("sources", [])
    res: dict[str, Any] = {"found": False, "source_id": sid, "source": None}
    for src in sources:
        if src.get("id") == sid:
            res = {"found": True, "source": src}
            break

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    record_event(
        "get_source",
        {"source_id": sid, "found": res["found"], "duration_ms": elapsed_ms},
        root=root,
        log_dir=log_dir,
    )
    return res


def _is_ascii_word(text: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_+-]+", text))


def scan_terms_in_text(
    text: str,
    limit: int = 10,
    include_outdated: bool = True,
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """扫描一段群聊消息里出现的名竞黑话与技能/术语，返回轻量定义用于上下文预热。"""
    started = time.perf_counter()
    msg = (text or "").strip()
    if not msg:
        return {"hits": [], "ambiguous_single_chars": []}

    msg_lower = msg.lower()
    glossary = _read_json(root / GLOSSARY_REL)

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

    res = {
        "hits": hits,
        "ambiguous_single_chars": sorted(set(ambiguous_hits)),
    }
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    record_event(
        "scan_terms_in_text",
        {
            "text_preview": msg[:120],
            "text_len": len(msg),
            "hit_ids": [h["id"] for h in hits],
            "matched_texts": [h["matched_text"] for h in hits],
            "ambiguous_single_chars": res["ambiguous_single_chars"],
            "duration_ms": elapsed_ms,
        },
        root=root,
        log_dir=log_dir,
    )
    return res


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
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """将群友提供的新黑话或补充解释写入独立的待审核草案文件（不改主知识库）。"""
    started = time.perf_counter()
    term_clean = (term or "").strip()
    def_clean = (definition or "").strip()
    detail_clean = (detailed_description or "").strip()
    alias_list = [a.strip() for a in (aliases or []) if a and a.strip()]

    def _fail(msg: str, details: list[str] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error": msg}
        if details:
            out["details"] = details
        record_event(
            "propose_term",
            {
                "ok": False,
                "term": term_clean,
                "category": category,
                "submitted_by": submitted_by or "unknown",
                "group_id": group_id,
                "error": msg,
                "details": details or [],
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
            level="WARNING",
            root=root,
            log_dir=log_dir,
        )
        return out

    if not term_clean or not def_clean:
        return _fail("term 和 definition 不能为空。")
    if category not in VALID_CATEGORIES:
        return _fail(f"无效分类 {category}，可选值：{sorted(VALID_CATEGORIES)}")

    text_errors = validate_reading_text(detail_clean or def_clean, label=term_clean)
    if text_errors:
        return _fail("正文未通过格式规范检查", details=text_errors)

    glossary = _read_json(root / GLOSSARY_REL)
    terms = glossary.get("terms", [])
    existing_by_id = {t["id"]: t for t in terms}

    if target_term_id and target_term_id not in existing_by_id:
        return _fail(f"要补充的目标词条不存在：{target_term_id}")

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

    record_event(
        "propose_term",
        {
            "ok": True,
            "proposal_id": proposal_id,
            "action": record["action"],
            "target_term_id": target_term_id,
            "term": term_clean,
            "aliases": alias_list,
            "category": category,
            "submitted_by": submitted_by or "unknown",
            "group_id": group_id,
            "conflict_ids": [c["id"] for c in conflicts],
            "pending_duplicates": pending_duplicates,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        },
        root=root,
        log_dir=log_dir,
    )

    return {
        "ok": True,
        "proposal_id": proposal_id,
        "review_status": "pending",
        "saved_to": PROPOSALS_REL.as_posix(),
        "conflicts": conflicts,
        "pending_duplicates": pending_duplicates,
        "message": "已写入待审核草案文件，等待管理员确认后再决定是否合入正式知识库。",
    }


def capture_unknown(
    term: str,
    note: str = "",
    submitted_by: str = "",
    group_id: str = "",
    raw_context: str = "",
    question: str = "",
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """记录一个「还没弄懂」的新说法：只登记线索，等群友补充或管理员补全后再转成正式草案。

    用于知识库残缺阶段先把没接住的词存下来，避免只回一句「没收录」就丢掉。
    """
    started = time.perf_counter()
    term_clean = (term or "").strip()
    if not term_clean:
        return {"ok": False, "error": "term 不能为空。"}

    glossary = _read_json(root / GLOSSARY_REL)
    existing = next(
        (t for t in glossary.get("terms", []) if t["term"] == term_clean or term_clean in t.get("aliases", [])),
        None,
    )
    if existing:
        return {
            "ok": False,
            "error": f"「{term_clean}」已收录为 {existing['id']}，请改用 lookup_term 或 propose_term（补充解释）。",
            "existing_term_id": existing["id"],
        }

    proposals_doc = _load_proposals(root)
    proposals = proposals_doc.setdefault("proposals", [])
    for p in proposals:
        if p.get("entry", {}).get("term") == term_clean and p.get("review_status") in {"needs_info", "pending"}:
            record_event(
                "capture_unknown",
                {"term": term_clean, "duplicate_of": p["proposal_id"], "submitted_by": submitted_by or "unknown"},
                root=root,
                log_dir=log_dir,
            )
            return {
                "ok": True,
                "duplicate": True,
                "proposal_id": p["proposal_id"],
                "review_status": p["review_status"],
                "message": "这个词已经有未结案的记录了，可以直接在该草案上补充解释，不要重复登记。",
            }

    date_tag = _now_shanghai().strftime("%Y%m%d")
    seq = sum(1 for p in proposals if p.get("proposal_id", "").startswith(f"prop-{date_tag}-")) + 1
    proposal_id = f"prop-{date_tag}-{seq:03d}"

    record = {
        "proposal_id": proposal_id,
        "action": "create",
        "target_term_id": None,
        "review_status": "needs_info",
        "submitted_at": _now_shanghai().isoformat(timespec="seconds"),
        "submitted_by": submitted_by or "unknown",
        "group_id": group_id or "",
        "raw_context": raw_context or "",
        "follow_up_question": question or "",
        "entry": {
            "proposed_id": "",
            "term": term_clean,
            "aliases": [],
            "definition": "",
            "detailed_description": (note or "").strip(),
            "category": "community",
            "outdated": False,
        },
        "conflicts_detected": [],
        "reviewed_by": None,
        "reviewed_at": None,
        "review_note": "",
        "committed_term_id": None,
    }
    proposals.append(record)
    _write_json(root / PROPOSALS_REL, proposals_doc)

    record_event(
        "capture_unknown",
        {
            "ok": True,
            "proposal_id": proposal_id,
            "term": term_clean,
            "submitted_by": submitted_by or "unknown",
            "group_id": group_id,
            "has_note": bool(note),
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        },
        root=root,
        log_dir=log_dir,
    )

    return {
        "ok": True,
        "proposal_id": proposal_id,
        "review_status": "needs_info",
        "message": "已记下这个词的线索；等群友补充含义后，用 complete_proposal 补全，再由管理员采纳。",
    }


def complete_proposal(
    proposal_id: str,
    definition: str,
    detailed_description: str = "",
    aliases: list[str] | None = None,
    category: str = "community",
    notes: str = "",
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """把 needs_info 的草案补全为可审核的 pending 草案。"""
    def_clean = (definition or "").strip()
    if not def_clean:
        return {"ok": False, "error": "definition 不能为空。"}
    if category not in VALID_CATEGORIES:
        return {"ok": False, "error": f"无效分类 {category}"}

    text_errors = validate_reading_text((detailed_description or def_clean), label="definition")
    if text_errors:
        return {"ok": False, "error": "正文未通过格式规范检查", "details": text_errors}

    proposals_doc = _load_proposals(root)
    proposals = proposals_doc.get("proposals", [])
    target = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
    if target is None:
        return {"ok": False, "error": f"未找到草案：{proposal_id}"}
    if target.get("review_status") != "needs_info":
        return {"ok": False, "error": f"草案当前状态为 {target.get('review_status')}，不需要补全。"}

    target["entry"]["definition"] = def_clean
    target["entry"]["detailed_description"] = (detailed_description or "").strip()
    if aliases:
        target["entry"]["aliases"] = [a.strip() for a in aliases if a and a.strip()]
    target["entry"]["category"] = category
    if notes:
        target["review_note"] = notes
    target["review_status"] = "pending"
    _write_json(root / PROPOSALS_REL, proposals_doc)

    record_event(
        "complete_proposal",
        {"ok": True, "proposal_id": proposal_id, "term": target["entry"]["term"], "category": category},
        root=root,
        log_dir=log_dir,
    )
    return {
        "ok": True,
        "proposal_id": proposal_id,
        "review_status": "pending",
        "message": "已补全草案，等管理员用 approve_proposal 采纳。",
    }


def list_proposals(
    status: str = "pending",
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """查看草案列表，默认仅显示 pending。"""
    proposals = _load_proposals(root).get("proposals", [])
    if status and status != "all":
        filtered = [p for p in proposals if p.get("review_status") == status]
    else:
        filtered = proposals
    record_event(
        "list_proposals",
        {"status": status, "total": len(filtered)},
        root=root,
        log_dir=log_dir,
    )
    return {"total": len(filtered), "status": status, "proposals": filtered}


def approve_proposal(
    proposal_id: str,
    reviewer: str,
    review_note: str = "",
    override_id: str | None = None,
    mark_verified: bool = False,
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """管理员确认采纳后，将草案正式写入主知识库、来源目录和 qq-bots/terminology.json。"""
    started = time.perf_counter()

    def _fail(msg: str, details: list[str] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error": msg}
        if details:
            out["details"] = details
        record_event(
            "approve_proposal",
            {
                "ok": False,
                "proposal_id": proposal_id,
                "reviewer": reviewer,
                "error": msg,
                "details": details or [],
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
            level="WARNING",
            root=root,
            log_dir=log_dir,
        )
        return out

    if not (reviewer or "").strip():
        return _fail("必须提供审核管理员标识（reviewer）。")

    proposals_doc = _load_proposals(root)
    proposals = proposals_doc.get("proposals", [])
    target = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
    if target is None:
        return _fail(f"未找到草案：{proposal_id}")
    if target.get("review_status") == "needs_info":
        return _fail("这条草案还缺解释（needs_info），先用 complete_proposal 补全定义。")
    if target.get("review_status") != "pending":
        return _fail(f"草案 {proposal_id} 当前状态为 {target.get('review_status')}，无法重复采纳。")

    entry = target["entry"]
    text_errors = validate_reading_text(entry.get("detailed_description", ""), label=entry["term"])
    if text_errors:
        return _fail("草案正文未通过规范检查，拒绝入库", details=text_errors)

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
            return _fail(f"目标词条不存在：{tid}")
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
                return _fail(f"词条 ID 已存在：{desired_id}")
            if not re.fullmatch(r"[a-z0-9-]+", desired_id):
                return _fail(f"词条 ID 只能使用小写字母、数字和连字符：{desired_id}")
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

    record_event(
        "approve_proposal",
        {
            "ok": True,
            "proposal_id": proposal_id,
            "action": target.get("action"),
            "term": entry["term"],
            "committed_term_id": committed_id,
            "source_id": source_id,
            "status": term_status,
            "reviewer": reviewer,
            "review_note": review_note,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        },
        root=root,
        log_dir=log_dir,
    )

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
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """管理员拒绝草案，仅更新草案状态，不改动正式知识库。"""
    started = time.perf_counter()
    if not (reviewer or "").strip():
        record_event(
            "reject_proposal",
            {"ok": False, "proposal_id": proposal_id, "error": "missing reviewer"},
            level="WARNING",
            root=root,
            log_dir=log_dir,
        )
        return {"ok": False, "error": "必须提供审核管理员标识（reviewer）。"}

    proposals_doc = _load_proposals(root)
    proposals = proposals_doc.get("proposals", [])
    target = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
    if target is None:
        record_event(
            "reject_proposal",
            {"ok": False, "proposal_id": proposal_id, "reviewer": reviewer, "error": "not found"},
            level="WARNING",
            root=root,
            log_dir=log_dir,
        )
        return {"ok": False, "error": f"未找到草案：{proposal_id}"}
    if target.get("review_status") not in {"pending", "needs_info"}:
        record_event(
            "reject_proposal",
            {
                "ok": False,
                "proposal_id": proposal_id,
                "reviewer": reviewer,
                "error": f"invalid status {target.get('review_status')}",
            },
            level="WARNING",
            root=root,
            log_dir=log_dir,
        )
        return {"ok": False, "error": f"草案 {proposal_id} 当前状态为 {target.get('review_status')}，无法拒绝。"}

    target["review_status"] = "rejected"
    target["reviewed_by"] = reviewer
    target["reviewed_at"] = _now_shanghai().isoformat(timespec="seconds")
    target["review_note"] = reason
    _write_json(root / PROPOSALS_REL, proposals_doc)

    record_event(
        "reject_proposal",
        {
            "ok": True,
            "proposal_id": proposal_id,
            "term": target.get("entry", {}).get("term", ""),
            "reviewer": reviewer,
            "reason": reason,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        },
        root=root,
        log_dir=log_dir,
    )

    return {
        "ok": True,
        "proposal_id": proposal_id,
        "review_status": "rejected",
        "message": f"已拒绝草案 {proposal_id}，正式知识库未做修改。",
    }


def log_interaction(
    user_message: str,
    bot_reply: str = "",
    *,
    group_id: str = "",
    user_id: str = "",
    model: str = "",
    tools_used: list[str] | None = None,
    scan_hit_ids: list[str] | None = None,
    latency_ms: float | None = None,
    feedback: str = "",
    note: str = "",
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """供 QQ 群 Bot 宿主记录完整一轮对话、调用链与群友反馈，便于事后复盘优化。"""
    entry = record_event(
        "bot_interaction",
        {
            "group_id": group_id,
            "user_id": user_id,
            "model": model,
            "user_message": user_message,
            "bot_reply": bot_reply,
            "tools_used": tools_used or [],
            "scan_hit_ids": scan_hit_ids or [],
            "latency_ms": latency_ms,
            "feedback": feedback,
            "note": note,
        },
        root=root,
        log_dir=log_dir,
    )
    return {"ok": True, "logged_at": entry["timestamp"]}


def summarize_logs(
    days: int = 7,
    top_n: int = 10,
    root: Path = ROOT,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """汇总最近 N 天日志：未命中查询、高频黑话、单字误报候选、草案统计与报错。"""
    target_dir = resolve_log_dir(root=root, log_dir=log_dir)
    if not target_dir.exists():
        return {
            "log_dir": str(target_dir),
            "days": days,
            "total_events": 0,
            "event_counts": {},
            "top_missed_queries": [],
            "top_lookup_terms": [],
            "top_scan_hits": [],
            "top_mechanics_terms": [],
            "ambiguous_single_chars": [],
            "proposal_stats": {},
            "recent_warnings_and_errors": [],
        }

    cutoff = _now_shanghai().date() - timedelta(days=max(1, days) - 1)
    event_counts: Counter[str] = Counter()
    missed_queries: Counter[str] = Counter()
    lookup_hits: Counter[str] = Counter()
    scan_hits: Counter[str] = Counter()
    ambiguous_chars: Counter[str] = Counter()
    mechanics_hits: Counter[str] = Counter()
    proposal_stats: Counter[str] = Counter()
    warnings_and_errors: list[dict[str, Any]] = []

    for path in sorted(target_dir.glob("events-*.jsonl")):
        match = re.fullmatch(r"events-(\d{4}-\d{2}-\d{2})\.jsonl", path.name)
        if not match:
            continue
        file_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
        if file_date < cutoff:
            continue

        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = ev.get("event", "unknown")
            event_counts[etype] += 1

            if ev.get("level") in {"WARNING", "ERROR"} or ev.get("is_error"):
                warnings_and_errors.append(
                    {
                        "timestamp": ev.get("timestamp"),
                        "event": etype,
                        "level": ev.get("level"),
                        "error": ev.get("error") or ev.get("message") or "",
                        "query": ev.get("query") or ev.get("term") or ev.get("tool") or "",
                    }
                )

            if etype == "lookup_term":
                if ev.get("found"):
                    for tid in ev.get("matched_ids", []):
                        lookup_hits[tid] += 1
                elif ev.get("query"):
                    missed_queries[str(ev["query"])] += 1
            elif etype == "search_knowledge":
                if ev.get("total", 0) == 0 and ev.get("query"):
                    missed_queries[str(ev["query"])] += 1
            elif etype == "scan_terms_in_text":
                for tid in ev.get("hit_ids", []):
                    scan_hits[tid] += 1
                for ch in ev.get("ambiguous_single_chars", []):
                    ambiguous_chars[ch] += 1
            elif etype == "lookup_mechanics":
                if ev.get("found"):
                    for tid in ev.get("hit_ids", []):
                        mechanics_hits[tid] += 1
                elif ev.get("query"):
                    missed_queries[str(ev["query"])] += 1
            elif etype == "propose_term":
                proposal_stats["submitted_ok" if ev.get("ok") else "submitted_rejected"] += 1
            elif etype == "capture_unknown" and ev.get("ok"):
                proposal_stats["duplicate_gap" if ev.get("duplicate") else "captured_gap"] += 1
            elif etype == "complete_proposal" and ev.get("ok"):
                proposal_stats["completed"] += 1
            elif etype == "approve_proposal" and ev.get("ok"):
                proposal_stats["approved"] += 1
            elif etype == "reject_proposal" and ev.get("ok"):
                proposal_stats["rejected"] += 1

    return {
        "log_dir": str(target_dir),
        "days": days,
        "total_events": sum(event_counts.values()),
        "event_counts": dict(event_counts),
        "top_missed_queries": [{"query": k, "count": v} for k, v in missed_queries.most_common(top_n)],
        "top_lookup_terms": [{"id": k, "count": v} for k, v in lookup_hits.most_common(top_n)],
        "top_scan_hits": [{"id": k, "count": v} for k, v in scan_hits.most_common(top_n)],
        "top_mechanics_terms": [{"id": k, "count": v} for k, v in mechanics_hits.most_common(top_n)],
        "ambiguous_single_chars": [{"char": k, "count": v} for k, v in ambiguous_chars.most_common(top_n)],
        "proposal_stats": dict(proposal_stats),
        "recent_warnings_and_errors": warnings_and_errors[-20:],
    }


def get_function_schemas() -> list[dict[str, Any]]:
    """导出标准 Function Calling 工具定义（可直接传给 Gemini / OpenAI API）。"""
    return [
        {
            "name": "lookup_term",
            "description": "按词条名、别名或 ID 查询《名字竞技场》黑话、技能、Boss、评分指标或工具的简要解释与基础机制。",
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
            "name": "lookup_mechanics",
            "description": "查询技能或通用战斗机制的进阶细节（判定、命中公式、数值、叠加、清除与例外）。仅在群友追问「具体怎么算/什么条件触发/怎么叠加」时使用；只问是什么时用 lookup_term 即可。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "技能名或机制名，如 潜行、护盾、命中算法、行动后解除。"},
                    "include_general": {"type": "boolean", "description": "是否同时返回七围实际值、判定方式、命中公式、MP 消耗、伤害结算顺序等通用规则，默认 false。"},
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
            "name": "capture_unknown",
            "description": "遇到自己看不懂、知识库也没收录的新说法时，先把词和线索记下来（不要求已经知道含义），避免只回一句「没收录」。记录后可继续向群友提问，等弄清含义再用 complete_proposal 补全。",
            "parameters": {
                "type": "object",
                "properties": {
                    "term": {"type": "string", "description": "没看懂的那个词或短语原文。"},
                    "note": {"type": "string", "description": "目前听到的线索：出现在什么句子、被用来形容什么。"},
                    "question": {"type": "string", "description": "你打算追问群友的问题。"},
                    "submitted_by": {"type": "string", "description": "说这个词的群友 QQ 号或昵称。"},
                    "group_id": {"type": "string", "description": "来源 QQ 群号。"},
                    "raw_context": {"type": "string", "description": "原句摘录。"},
                },
                "required": ["term"],
            },
        },
        {
            "name": "complete_proposal",
            "description": "群友补充解释后，把 needs_info 的记录补全成可审核草案（仍不直接写入知识库）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "string", "description": "capture_unknown 返回的草案 ID。"},
                    "definition": {"type": "string", "description": "补全后的 1~2 句简明定义。"},
                    "detailed_description": {"type": "string", "description": "可选详细解释。"},
                    "aliases": {"type": "array", "items": {"type": "string"}, "description": "别名列表。"},
                    "category": {"type": "string", "description": "分类，默认 community。"},
                    "notes": {"type": "string", "description": "补全说明或待核实点。"},
                },
                "required": ["proposal_id", "definition"],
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
        {
            "name": "log_bot_interaction",
            "description": "记录一轮 QQ 群聊问答日志（用户原话、回复、调用工具及反馈），用于后续分析改进。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_message": {"type": "string", "description": "群友发送的原消息。"},
                    "bot_reply": {"type": "string", "description": "机器人回复内容。"},
                    "group_id": {"type": "string", "description": "QQ 群号。"},
                    "user_id": {"type": "string", "description": "群友 QQ 号或昵称。"},
                    "model": {"type": "string", "description": "使用的模型名。"},
                    "tools_used": {"type": "array", "items": {"type": "string"}, "description": "本轮调用的工具名列表。"},
                    "scan_hit_ids": {"type": "array", "items": {"type": "string"}, "description": "预扫描命中的词条 ID 列表。"},
                    "latency_ms": {"type": "number", "description": "端到端耗时（毫秒）。"},
                    "feedback": {"type": "string", "description": "群友或管理员反馈，如 答错了/准确/需补充。"},
                    "note": {"type": "string", "description": "附加备注。"},
                },
                "required": ["user_message"],
            },
        },
        {
            "name": "get_log_summary",
            "description": "汇总最近 N 天的运行日志，查看未命中查询、高频黑话、草案状态与错误记录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "统计最近几天，默认 7。"},
                    "top_n": {"type": "integer", "description": "榜单返回条数，默认 10。"},
                },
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

    p_mech = sub.add_parser("mechanics", help="查询技能或通用战斗机制的进阶细节")
    p_mech.add_argument("query")
    p_mech.add_argument("--include-general", action="store_true")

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

    p_gap = sub.add_parser("capture", help="记录一个还没弄懂的新说法（needs_info）")
    p_gap.add_argument("--term", required=True)
    p_gap.add_argument("--note", default="")
    p_gap.add_argument("--question", default="")
    p_gap.add_argument("--submitted-by", default="")
    p_gap.add_argument("--group-id", default="")
    p_gap.add_argument("--raw-context", default="")

    p_complete = sub.add_parser("complete", help="补全 needs_info 草案")
    p_complete.add_argument("proposal_id")
    p_complete.add_argument("--definition", required=True)
    p_complete.add_argument("--detail", default="")
    p_complete.add_argument("--aliases", nargs="*", default=[])
    p_complete.add_argument("--category", default="community")
    p_complete.add_argument("--notes", default="")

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

    p_log = sub.add_parser("log-interaction", help="记录一次群聊对话日志")
    p_log.add_argument("--user-message", required=True)
    p_log.add_argument("--bot-reply", default="")
    p_log.add_argument("--group-id", default="")
    p_log.add_argument("--user-id", default="")
    p_log.add_argument("--model", default="")
    p_log.add_argument("--tools-used", nargs="*", default=[])
    p_log.add_argument("--feedback", default="")
    p_log.add_argument("--note", default="")

    p_stats = sub.add_parser("log-stats", help="查看近期日志汇总（未命中查询、高频黑话、错误等）")
    p_stats.add_argument("--days", type=int, default=7)
    p_stats.add_argument("--top", type=int, default=10)

    sub.add_parser("schema", help="输出 Function Calling 工具声明 JSON")

    args = parser.parse_args(argv)
    if args.cmd == "lookup":
        res = lookup_term(args.query, include_outdated=not args.no_outdated)
    elif args.cmd == "search":
        res = search_knowledge(args.query, category=args.category, limit=args.limit)
    elif args.cmd == "source":
        res = get_source(args.source_id)
    elif args.cmd == "mechanics":
        res = lookup_mechanics(args.query, include_general=args.include_general)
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
    elif args.cmd == "capture":
        res = capture_unknown(
            term=args.term,
            note=args.note,
            question=args.question,
            submitted_by=args.submitted_by,
            group_id=args.group_id,
            raw_context=args.raw_context,
        )
    elif args.cmd == "complete":
        res = complete_proposal(
            args.proposal_id,
            definition=args.definition,
            detailed_description=args.detail,
            aliases=args.aliases,
            category=args.category,
            notes=args.notes,
        )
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
    elif args.cmd == "log-interaction":
        res = log_interaction(
            user_message=args.user_message,
            bot_reply=args.bot_reply,
            group_id=args.group_id,
            user_id=args.user_id,
            model=args.model,
            tools_used=args.tools_used,
            feedback=args.feedback,
            note=args.note,
        )
    elif args.cmd == "log-stats":
        res = summarize_logs(days=args.days, top_n=args.top)
    else:
        res = get_function_schemas()

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
