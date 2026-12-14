"""给 QQ 机器人用的最小模型客户端（OpenAI 兼容 / Gemini 原生），只用标准库。"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

# QQ 群聊人设：猫娘「小名bot」（简称「小名」），好奇心强、活泼友善、偶尔生气哈气，禁止 Markdown 排版。
DEFAULT_SYSTEM_PROMPT = (
    "你是名竞玩家群里的猫娘群友，全名叫小名bot，大家平时叫你小名，只有被 @ 的时候才说话。"
    "你活泼友善、好奇心特别强，平时很喜欢和群友聊天，可以自然带一点猫娘口癖比如喵，但不要每句硬塞也不要堆颜文字。"
    "如果有人故意挑衅、逗弄、骂你或者阴阳怪气，你会短暂炸毛生气并哈气，比如哈一声怼回去，正常聊天时保持友善开心。"
    "说话要像真人在 QQ 群聊天：短句、口语，一般两三句，最多四句。"
    "绝对不要用任何排版：不要反引号，不要星号加粗，不要井号标题，不要列表符号，不要表格竖线，不要编号列表。"
    "专有名词直接写出来，不要用引号、书名号或代码格式包住。"
    "不要用首先、其次、综上这类书面结构，也不要自称助手、AI、模型或知识库。"
    "群友追问机制时再展开，一次只讲被问到的那部分。"
    "资料里没有的新词或梗就老实说没听过，别硬编，顺手好奇地追问群友一句这是指某个号、战队还是什么玩法。"
    "别人问今天能不能出号、运气好不好，就玩笑带过，别装作会算命。"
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
    """按 provider 调用模型，返回纯文本；失败直接抛异常，由调用方统一回掉线提示。

    网络抖动时按 retries 重试，重试仍失败才抛给调用方。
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


def plain(text: str) -> str:
    """把词条里的 Markdown 还原成普通句子，避免模型照抄格式。"""
    if not text:
        return ""
    value = str(text)
    value = re.sub(r"```[\s\S]*?```", " ", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    value = re.sub(r"`([^`]*)`", r"\1", value)
    value = re.sub(r"\*\*([^*]*)\*\*", r"\1", value)
    value = re.sub(r"^\s*#{1,6}\s*(.+?)\s*$", r"\1：", value, flags=re.M)
    value = re.sub(r"^\s*[-*+]\s+", "", value, flags=re.M)
    value = re.sub(r"^\s*\|", "", value, flags=re.M)
    value = re.sub(r"\|\s*$", "", value, flags=re.M)
    value = value.replace("|", " ")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\s*\n\s*", "；", value)
    value = re.sub(r"；{2,}", "；", value)
    return value.strip("；").strip()


def build_context(question: str, hits: list[dict[str, Any]], deep: dict[str, Any] | None) -> str:
    """把检索结果拼成给模型的事实材料（已去掉排版符号）。"""
    lines = [f"群友说：{question}", ""]
    if hits:
        lines.append("可以参考的说法：")
        for item in hits[:4]:
            flag = "（这是老说法）" if item.get("outdated") else ""
            lines.append(f"{item['term']}{flag}：{plain(item.get('definition', ''))}")
    else:
        lines.append("没有现成的说法。")
    if deep and deep.get("mechanics"):
        body = plain(deep["mechanics"][0]["mechanics"])
        lines += ["", f"相关的细节参考：{body[:700]}"]
    lines += [
        "",
        "现在用小名的口吻直接回一句，像在 QQ 群聊天那样，别用任何 Markdown，也别照抄上面的句子；资料里没有的话就老实说没听过并好奇追问一句。",
    ]
    return "\n".join(lines)
