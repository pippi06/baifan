"""在适配器组装完请求后复核可见输入。只回传数字，不保留原文和指纹。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar

from . import tokens

_TARGET = ContextVar("baifan_request_check", default=None)
_GROUP = "<system_reminder>You are in a group chat. "
_END = "\n--- END CONTEXT ---\n</system_reminder>"


@contextmanager
def scope(check):
    token = _TARGET.set(check)
    try:
        yield
    finally:
        _TARGET.reset(token)


def capture(payload):
    """一次请求一份快照。流式首条或非流式成功后调用，诊断失败不干扰主对话。"""
    check = _TARGET.get()
    if not isinstance(check, dict) or not isinstance(payload, dict):
        return
    try:
        data = dict(payload)
        for _ in range(2):
            extra = data.pop("extra_body", None)
            if not isinstance(extra, dict):
                break
            data.update(extra)
        if "input" not in data and "messages" not in data:
            return
        result = _measure(data)
        check.clear()
        check.update(result)
    except Exception:
        pass


def _measure(data):
    family = tokens.family_of("openai_responses" if "input" in data else "", data.get("model"))
    stats = dict(system=0, system_count=0, repeats=0, history=0, current=0,
                 functions=0, native=0, images=0, hidden=0, group=0)
    seen = set()

    def estimate(text):
        # 复用字符系数，绕过小段文字的 LRU，诊断不额外留存任何聊天内容。
        return tokens._estimate.__wrapped__(text, family) if isinstance(text, str) and text else 0

    def serialized(value):
        return estimate(value if isinstance(value, str) else
                        json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    def system(content):
        if isinstance(content, list):
            content = "".join(part if isinstance(part, str) else part.get("text", "")
                              for part in content if isinstance(part, (dict, str)))
        if isinstance(content, str) and content:
            stats["system"] += estimate(content)
            stats["system_count"] += 1
            stats["repeats"] += int(content in seen)
            seen.add(content)

    def parts(body):
        if isinstance(body, (list, tuple)):
            return sum(parts(p) for p in body)
        if isinstance(body, str):
            n = estimate(body)
            if body.startswith(_GROUP) and "--- BEGIN CONTEXT---" in body and body.endswith(_END):
                stats["group"] += n
            return n
        if not isinstance(body, dict):
            return 0
        kind = body.get("type")
        if kind in ("input_image", "image_url", "image"):
            stats["images"] += 1
            return tokens.IMAGE_TOKENS
        if kind in ("audio_url", "input_audio"):
            return tokens.AUDIO_TOKENS
        if kind in ("reasoning", "thinking", "think", "redacted_thinking"):
            stats["hidden"] += 1
            return estimate(body.get("thinking") or body.get("think"))
        if kind in ("function_call", "tool_use"):
            return estimate(body.get("name")) + serialized(body.get("arguments", body.get("input", "")))
        if kind in ("function_call_output", "tool_result"):
            return parts(body.get("output", body.get("content")))
        return parts(body.get("text"))

    system(data.get("instructions"))
    system(data.get("system"))
    messages = data.get("input", data.get("messages"))
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    last = next((i for i in range(len(messages) - 1, -1, -1)
                 if isinstance(messages[i], dict) and messages[i].get("role") == "user"), len(messages))
    for i, item in enumerate(messages):
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if item.get("type") == "additional_tools":
            stats["native"] = max(stats["native"], int(any(
                isinstance(t, dict) and str(t.get("type", "")).startswith("web_search") for t in item.get("tools") or ())))
            continue
        if role in ("system", "developer"):
            system(item.get("content"))
            continue
        count = parts(item.get("content") if role else item)
        if item.get("reasoning_content"):
            stats["hidden"] += 1
            count += estimate(item["reasoning_content"])
        for tool in item.get("tool_calls") or ():
            fn = tool.get("function") or tool
            count += estimate(fn.get("name")) + serialized(fn.get("arguments", ""))
        stats["history" if i < last else "current"] += tokens.MESSAGE_OVERHEAD + count

    functions = []
    for tool in data.get("tools") or ():
        if not isinstance(tool, dict):
            continue
        kind = tool.get("type")
        if kind == "function" or (not kind and "input_schema" in tool):
            functions.append(tool)
        elif isinstance(kind, str) and (kind == "web_search" or kind.startswith("web_search_")):
            stats["native"] = 1
    if functions:
        stats["functions"] = serialized(functions)
    stats["total"] = sum(stats[k] for k in ("system", "history", "current", "functions"))
    return stats
