"""发给模型的已结束轮次。预算、前缀诊断和真正发出时使用同样的副本。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .chat.budget import _get, _replace

_IMAGE = re.compile(
    r"(?:刚才|前面|刚发|之前|上一?|前一|这|那)(?:几|两|三)?张|(?:这|那|这些|那些|上一?|前一?|原)图|图[里中上示]|"
    r"(?:刚才|之前|那|这|上一?)(?:发的|个|幅|张)?(?:图片|截图|照片|表情包)|"
    r"(?:previous|this|that|last) (?:picture|image|photo)", re.IGNORECASE,
)
_RECHECK = re.compile(r"(?:你|请|帮我|仔细|再|重新|好好)*(?:再看|再认|再瞅|看仔细|仔细看)(?:看|认|一|下|点|呢|吧|啊|[？?!！。 ])*")
_LINK = re.compile(r"链接|网址|出处|来源|原文地址|参考资料|\b(?:links?|sources?|urls?)\b", re.IGNORECASE)
_SEARCH = re.compile(
    r"web_search(?:_(?:baidu|tavily|bocha|brave|firecrawl|exa|anysearch|serpapi|deepseek))?|search_web|websearch|"
    r"(?:news|image|finance|scholar)_search_serpapi|"
    r"(?:tavily|firecrawl)_extract_web_page|exa_get_contents|deepseek_fetch_web_page"
)


def is_search_tool(name):
    return bool(isinstance(name, str) and _SEARCH.fullmatch(name))


@dataclass(frozen=True)
class Mode:
    private_image: int = 0
    source: bool = False


def _just_sent(req):
    """上一轮他发了几张图。最多带三张，和明确要对比时一样。"""
    history = getattr(req, "contexts", None)
    for message in reversed(history if isinstance(history, (list, tuple)) else ()):
        if _get(message, "role") == "user" and not _get(message, "_turn_continuation"):
            body = _get(message, "content")
            return min(sum(_get(p, "type") == "image_url" for p in body), 3) if isinstance(body, list) else 0
    return 0


def mode_for(event, req, group):
    """群聊由 pictures.follow 验人、验撤回后按需附图；私聊允许明确指向上一张的追问。
    刚发完图的下一轮不看措辞都带着：历史原样没动，前缀缓存照常命中，再下一轮才换成 [图片]。"""
    text = str(getattr(event, "message_str", "") or getattr(req, "prompt", "") or "").strip()[:512]
    previous = (not group and not getattr(req, "image_urls", None)
                and not any(_get(p, "type") == "image_url" for p in getattr(req, "extra_user_content_parts", ()) or ()))
    fresh = _just_sent(req) if previous else 0
    previous = previous and bool(fresh or _IMAGE.search(text) or _RECHECK.fullmatch(text))
    limit = max(fresh, 3 if re.search(r"[几两三多]张|这些图|那几张|对比", text) else 1)
    links = event.get_extra("bf_search_links")
    return Mode(limit if previous else 0, bool(_LINK.search(text)) if links is None else bool(links))


def _image_mark(part):
    if isinstance(part, dict):
        return {"type": "text", "text": "[图片]"}
    from astrbot.core.agent.message import TextPart
    return TextPart(text="[图片]")


def _old_answer(body, keep_link):
    """只去掉已独立作答的 Responses 旧推理。工具续轮、签名依赖和其他适配器均保留。"""
    from .search_reply import compact_history

    if isinstance(body, str):
        return body if keep_link else compact_history(body) or "[此前的来源链接]"
    if not isinstance(body, list) or not any(
        _get(p, "type") == "text" and _get(p, "text") for p in body
    ):
        return body
    parts = []
    for part in body:
        kind = _get(part, "type")
        if kind == "think":
            state = _get(part, "encrypted")
            if isinstance(state, str) and re.match(r'\s*\{\s*"type"\s*:\s*"openai_responses_reasoning"\s*,', state):
                continue
        if kind == "text" and not keep_link:
            text = _get(part, "text")
            if isinstance(text, str) and (clean := compact_history(text)) != text:
                part = _replace(part, "text", clean or "[此前的来源链接]")
        parts.append(part)
    return parts if len(parts) != len(body) or any(a is not b for a, b in zip(parts, body)) else body


def _old_images(body, keep):
    images = [i for i, part in enumerate(body) if _get(part, "type") == "image_url"]
    if len(images) <= keep:
        return body
    parts = []
    for i, part in enumerate(body):
        if i <= images[-keep - 1] and _get(part, "type") == "image_url":
            if not parts or _get(parts[-1], "text") != "[图片]":
                parts.append(_image_mark(part))
        else:
            parts.append(part)
    return parts


def _large_result(body):
    if isinstance(body, str):
        return len(body) > 384
    if isinstance(body, list):
        return (any(_get(p, "type") == "image_url" for p in body)
                or sum(len(_get(p, "text") or "") for p in body) > 384)
    return False


def compact(messages, mode=None):
    """只接收当前提问之前的消息，不改角色、消息条数、工具 ID 或任何原对象。"""
    mode = mode if isinstance(mode, Mode) else Mode()
    keep_image = keep_link = None
    if mode.private_image or mode.source:
        turns = 0
        for i in range(len(messages) - 1, -1, -1):
            message = messages[i]
            body = _get(message, "content")
            if _get(message, "role") == "user" and not _get(message, "_turn_continuation"):
                turns += 1
                if turns > 3:
                    break
                if mode.private_image and keep_image is None and isinstance(body, list) and any(
                    _get(p, "type") == "image_url" for p in body
                ):
                    keep_image = i
            elif mode.source and keep_link is None and _get(message, "role") == "assistant":
                texts = [body] if isinstance(body, str) else [_get(p, "text") for p in body or ()]
                if any(isinstance(t, str) and "://" in t for t in texts):
                    keep_link = i

    result = None
    searches = set()
    for i, message in enumerate(messages):
        role, body = _get(message, "role"), _get(message, "content")
        cleaned = body
        if role != "tool":
            searches.clear()
        if role == "assistant":
            calls = _get(message, "tool_calls")
            if calls:
                for call in calls:
                    name = _get(_get(call, "function") or call, "name")
                    ident = _get(call, "id")
                    if isinstance(ident, str) and ident and is_search_tool(name):
                        searches.add(ident)
            else:
                cleaned = _old_answer(body, i == keep_link)
        elif role == "tool" and _get(message, "tool_call_id") in searches:
            # 搜索器的网页原文只供本轮推理。跨轮保留调用关系、短结果和当时给用户的答复。
            if _large_result(body):
                cleaned = "[旧网页检索长结果已省略，参见当时的答复]"
        elif role == "user" and isinstance(body, list):
            cleaned = _old_images(body, mode.private_image if i == keep_image else 0)
        if cleaned is not body and not (isinstance(body, str) and cleaned == body):
            if result is None:
                result = list(messages)
            result[i] = _replace(message, "content", cleaned)
    return messages if result is None else result
