"""本地 token 估算。不联网、不读库、不加载分词器，结果是估算值。

宿主环境里的 tiktoken 首次使用要联网下载词表，不能放进每轮的热路径。这里按字符类别估算，
取略偏高的系数：预算是上限，宁可少带一点，也不要因为低估而超出。
"""
from __future__ import annotations

import json
from functools import lru_cache

EXACT = False  # 界面据此标“估算”
MESSAGE_OVERHEAD = 4
IMAGE_TOKENS = 765
AUDIO_TOKENS = 500
FAMILIES = ("openai", "anthropic", "gemini", "deepseek", "")

# 每类字符折合多少 token：汉字、其他全角与 CJK 符号、ASCII 字母数字、ASCII 标点与空格、emoji、其余、换行。
# 系数由 240 条自编样本对真实分词器拟合后取偏保守的一组（开发包 tests/calib）。
# 通用与 OpenAI 系按 o200k_base：各类文本总量误差约 -9% 到 +20%。
_O200K = dict(han=1.00, wide=0.60, word=0.15, punct=0.64, emoji=1.5, other=1.75, line=2.9)
_COEF = {
    "": _O200K,
    "openai": _O200K,
    "gemini": _O200K,
    # DeepSeek 没有可离线使用的参考分词器。按其文档给的粗略比例（汉字约 0.6、英文字符约 0.3）取略高的值。
    "deepseek": dict(_O200K, han=0.80, word=0.20),
    # Claude 只有旧版分词器可参考，中文更碎，新模型可能更高。
    "anthropic": dict(han=1.53, wide=0.43, word=0.13, punct=0.60, emoji=2.48, other=2.35, line=4.30),
}
_DEFAULT = _O200K


def _kind(code: int) -> str:
    if code < 0x80:
        if code == 0x0A:
            return "line"
        if 0x30 <= code <= 0x39 or 0x41 <= code <= 0x5A or 0x61 <= code <= 0x7A:
            return "word"
        return "punct"
    if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0x20000 <= code <= 0x2EBEF:
        return "han"
    if (0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF or 0x3040 <= code <= 0x30FF
            or 0xAC00 <= code <= 0xD7AF or 0x2010 <= code <= 0x206F and code != 0x200D):
        return "wide"
    if (code == 0x200D or 0x2600 <= code <= 0x27BF or 0xFE00 <= code <= 0xFE0F
            or 0x1F000 <= code <= 0x1FAFF or 0x1F1E6 <= code <= 0x1F1FF or 0xE0020 <= code <= 0xE007F):
        return "emoji"
    return "other"


@lru_cache(maxsize=4096)
def _estimate(text: str, family: str) -> int:
    coef = _COEF.get(family, _DEFAULT)
    counts = dict.fromkeys(coef, 0)
    for ch in text:
        counts[_kind(ord(ch))] += 1
    total = sum(coef[k] * n for k, n in counts.items())
    import math
    return max(math.ceil(total), 1)


def estimate(text: str, family: str = "") -> int:
    """一段文字大约多少 token。空串为 0，非空至少为 1，随文字增长单调不减。"""
    if not isinstance(text, str) or not text:
        return 0
    calc = _estimate if len(text)<=2048 else _estimate.__wrapped__
    return calc(text, family if family in _COEF else "")


def family_of(provider_type: str = "", model: str = "") -> str:
    """从线路类型和模型名判断分词口径。认不出返回空串，用通用系数。"""
    name = str(model or "").lower()
    kind = str(provider_type or "").lower()
    if "claude" in name or "anthropic" in kind:
        return "anthropic"
    if "gemini" in name or "googlegenai" in kind:
        return "gemini"
    if "deepseek" in name or "deepseek" in kind:
        return "deepseek"
    if name.startswith(("gpt", "o1", "o3", "o4", "chatgpt")) or "astra" in name or "openai_responses" in kind:
        return "openai"
    return ""


def _field(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _argument_tokens(value, family: str) -> int:
    if value is None:
        return 0
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return estimate(value, family)


def part_tokens(part, family: str, modalities=None) -> int:
    if isinstance(part, str):
        return estimate(part, family)
    kind = str(_field(part, "type", "") or "")
    if kind in ("image_url", "image", "input_image"):
        return IMAGE_TOKENS if not modalities or "image" in modalities else estimate("[Image]", family)
    if kind in ("audio_url", "input_audio", "audio"):
        return AUDIO_TOKENS if not modalities or "audio" in modalities else estimate("[Audio]", family)
    if kind == "tool_use":
        return estimate(_field(part, "name"), family) + _argument_tokens(_field(part, "input"), family)
    if kind == "tool_result":
        body = _field(part, "content")
        if isinstance(body, (list, tuple)):
            return sum(part_tokens(child, family, modalities) for child in body)
        if _field(body, "type"):
            return part_tokens(body, family, modalities)
        return _argument_tokens(body, family)
    for key in ("text", "think", "thinking"):
        value = _field(part, key)
        if isinstance(value, str):
            return estimate(value, family)
    return 0


def message_tokens(message, family: str = "", *, thinking: bool = True) -> int:
    """一条消息大约多少 token。接受 OpenAI 格式的 dict，或带 role、content、tool_calls 属性的对象。

    thinking 为 False 时不算思考内容：服务商不会把这条消息的旧思考拼进上下文（或白饭发出时已置空）。
    """
    total = MESSAGE_OVERHEAD
    content = _field(message, "content")
    calls = _field(message, "tool_calls") or ()
    reasoning = _field(message, "reasoning_content") if thinking else None
    mirrored = set()
    if isinstance(content, str):
        total += estimate(content, family)
    elif isinstance(content, (list, tuple)):
        for part in content:
            if not thinking and _field(part, "type") in ("think", "thinking"):
                continue
            total += part_tokens(part, family)
            if calls and _field(part, "type") == "tool_use" and _field(part, "id"):
                mirrored.add(_field(part, "id"))
            if reasoning and _field(part, "type") in ("think", "thinking"):
                reasoning = None
    total += estimate(reasoning, family)
    for call in calls:
        # 转换中若同时保留两种表示，同一个调用只算一次。
        if _field(call, "id") in mirrored:
            continue
        fn = _field(call, "function") or call
        name, args = _field(fn, "name", ""), _field(fn, "arguments", "")
        total += estimate(str(name or ""), family) + _argument_tokens(args, family)
    return total
