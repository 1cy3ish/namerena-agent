"""给 QQ 机器人用的最小模型客户端（OpenAI 兼容 / Gemini 原生），只用标准库。"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

DEFAULT_SYSTEM_PROMPT = (
    "你是《名字竞技场》（名竞）QQ 群里的助手。回答要口语化，先给结论，2～4 句讲清楚；"
    "群友追问机制时再展开。不要编造知识库里没有的机制，不要声称自己跑过模拟或测过号。"
    "回答里不要出现「知识库」「词条」「字段」这类系统词。"
)


def _api_key(config: dict[str, Any]) -> str:
    if config.get("api_key"):
        return str(config["api_key"]).strip()
    env_name = str(config.get("api_key_env") or "").strip()
    if env_name:
        return os.environ.get(env_name, "").strip()
    return ""


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json; charset=utf-8")
    for key, value in headers.items():
        request.add_header(key, value)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def chat(system_prompt: str, user_prompt: str, config: dict[str, Any]) -> str:
    """按 provider 调用模型，返回纯文本；失败直接抛异常，由调用方降级。

    网络抖动时按 retries 重试一次，重试仍失败才抛给调用方。
    """
    attempts = 1 + max(0, int(config.get("retries") or 0))
    last_error: Exception | None = None
    for _ in range(attempts):
        try:
            return _chat_once(system_prompt, user_prompt, config)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    raise RuntimeError(str(last_error))


def _chat_once(system_prompt: str, user_prompt: str, config: dict[str, Any]) -> str:
    provider = str(config.get("provider") or "openai").lower()
    model = str(config.get("model") or "deepseek-chat")
    timeout = float(config.get("timeout") or 30)
    key = _api_key(config)
    if not key:
        raise RuntimeError("缺少模型 API key")

    if provider == "gemini":
        base = str(config.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        url = f"{base}/models/{model}:generateContent?key={key}"
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": float(config.get("temperature") or 0.6),
                "maxOutputTokens": int(config.get("max_tokens") or 800),
            },
        }
        data = _post_json(url, payload, {}, timeout)
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError("模型没有返回候选结果")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(part.get("text", "") for part in parts).strip()
        if not text:
            raise RuntimeError("模型返回了空文本")
        return text

    base = str(config.get("base_url") or "https://api.deepseek.com/v1").rstrip("/")
    url = base + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": float(config.get("temperature") or 0.6),
        "max_tokens": int(config.get("max_tokens") or 800),
        "stream": False,
    }
    data = _post_json(url, payload, {"Authorization": "Bearer " + key}, timeout)
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("模型没有返回 choices")
    choice = choices[0]
    text = (choice.get("message", {}).get("content") or "").strip()
    if not text:
        raise RuntimeError("模型返回了空文本")
    # 有些模型会先把 token 花在思考上，撞到上限时只回半句
    if choice.get("finish_reason") == "length" and len(text) < 20:
        raise RuntimeError(f"输出被截断（{len(text)} 字）")
    return text


def build_context(question: str, hits: list[dict[str, Any]], deep: dict[str, Any] | None) -> str:
    """把检索结果拼成给模型的事实材料。"""
    lines = [f"群友的消息：{question}", ""]
    if hits:
        lines.append("知识库命中的词条：")
        for item in hits[:4]:
            flag = "（历史说法）" if item.get("outdated") else ""
            lines.append(f"- {item['term']}{flag}：{item['definition']}")
    else:
        lines.append("知识库里没有直接命中的词条。")
    if deep and deep.get("mechanics"):
        body = deep["mechanics"][0]["mechanics"]
        lines += ["", "该技能的进阶机制（可按需摘取，不要整段照抄）：", body[:900]]
    lines += [
        "",
        "请用中文口语回答，2～4 句；只使用上面的事实，没有的就说没收录并反问。",
    ]
    return "\n".join(lines)
