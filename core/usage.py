"""从同一份模型回包提取统计。只看用量和模型标识，不读文本、配置或密钥。"""
import re
from collections.abc import Mapping

_HIDDEN = "（已隐藏）"
_SECRET = re.compile(
    r"(?i)://|^\s*//|(?<![a-z0-9])sk[-_]|bearer|api[_-]?key|access[_-]?token|password|密钥|令牌|密码|"
    r"[?=&@<>]|[a-z0-9_]{48,}|\b(?:ghp_|github_pat_|xox[baprs]-|AKIA|AIza)[a-z0-9_-]{12,}"
)


def safe_id(value) -> str:
    """仅展示短的提供商或模型名，拒绝拼有地址、控制字符或凭证的标识。"""
    if not isinstance(value, str) or not value:
        return ""
    if len(value) > 96 or not value.isprintable() or _SECRET.search(value):
        return _HIDDEN
    return value.strip()


def _field(obj, *names):
    # 同时支持原始 JSON 和适配器转换后的 SDK 对象。
    if obj is None:
        return None
    mapping = type(obj) is dict or isinstance(obj, Mapping)
    for name in names:
        try:
            value = obj.get(name) if mapping else getattr(obj, name, None)
        except Exception:
            continue
        if value is not None:
            return value
    return None


def _number(n):
    return n if type(n) is int and 0 <= n < 2**53 else None


def _count(obj, *names):
    return _number(_field(obj, *names))


def _sum(a, b):
    return _number(a + b) if a is not None and b is not None else None


def _model(raw, resp):
    name = _field(raw, "model", "model_version", "modelVersion") or _field(
        resp, "model", "model_version", "modelVersion"
    )
    clean = safe_id(name)
    if clean == _HIDDEN:
        # 兼容原面板对疑似密钥与地址的两种展示。
        return "〔已隐藏〕" if name[:3].lower() in ("sk-", "sk_") else ""
    return clean


def _framework(usage):
    """4.30.4 的 TokenUsage 在未上报时也会填零，无法据此断言缓存未命中。"""
    cached = _count(usage, "input_cached")
    other = _count(usage, "input_other")
    output = _count(usage, "output")
    return _sum(other, cached) or None, cached or None, output or None


def _modality_sum(items):
    # 只接受完整、互不重复的模态分项；空列表不能证明没有命中。
    if not isinstance(items, (tuple, list)) or not 0 < len(items) <= 32:
        return None
    seen = set()
    total = 0
    for item in items:
        kind = _field(item, "modality")
        if not isinstance(kind, str) or not kind or kind in seen:
            return None
        seen.add(kind)
        total = _sum(total, _count(item, "token_count", "tokenCount"))
        if total is None:
            return None
    return total


def _gemini(metadata):
    # prompt_token_count 已含缓存，额外的工具提示和思考分别归入输入和输出。
    prompt = _count(metadata, "prompt_token_count", "promptTokenCount")
    tools = _count(metadata, "tool_use_prompt_token_count", "toolUsePromptTokenCount")
    read = _field(metadata, "cached_content_token_count", "cachedContentTokenCount")
    cached = _number(read) if read is not None else _modality_sum(
        _field(metadata, "cache_tokens_details", "cacheTokensDetails"))
    if prompt is not None and cached is not None and cached > prompt:
        cached = None
    output = _count(metadata, "candidates_token_count", "candidatesTokenCount")
    thoughts = _count(metadata, "thoughts_token_count", "thoughtsTokenCount")
    return _sum(prompt, tools or 0), cached, _sum(output, thoughts or 0)


def _anthropic(data):
    # 与 Responses 不同，Anthropic 的 input_tokens 不含读缓存和写缓存。
    write = _count(data, "cache_creation_input_tokens")
    if write is None:
        split = _field(data, "cache_creation")
        write = _sum(_count(split, "ephemeral_5m_input_tokens"), _count(split, "ephemeral_1h_input_tokens"))
    cached = _count(data, "cache_read_input_tokens")
    other = _sum(_count(data, "input_tokens"), write)
    return _sum(other, cached), cached, write


def _openai_write(details, data):
    # 写入是输入的一部分。Responses 的保留时长是同一笔写入的细分，不能再相加。
    write = _field(details, "cache_write_tokens", "cache_creation_input_tokens", "cache_creation")
    if write is None:
        write = _field(data, "cache_write_tokens", "prompt_cache_write_tokens", "cache_creation_input_tokens")
    if write is not None:
        return _number(write)
    split = _field(details, "cache_write_tokens_details")
    if split is None:
        split = _field(data, "cache_write_tokens_details")
    if split is not None:
        return _sum(_count(split, "ttl_30m_tokens"), _count(split, "ttl_12h_tokens"))
    # Chat 中转可能仅透传 Claude 的分项。这里仅合计一次，绝不把原生档价套到兼容线路。
    split = _field(data, "cache_creation")
    return _sum(_count(split, "ephemeral_5m_input_tokens"), _count(split, "ephemeral_1h_input_tokens"))


def _raw(resp):
    raw = _field(resp, "raw_completion")
    # 原生适配器可能同时保留一个空包装和一份只含数字的 Claude 快照。
    captured = _field(resp, "_baifan_anthropic_usage")
    if captured is not None and _field(_field(captured, "usage"), "input_tokens", "output_tokens",
                                      "cache_read_input_tokens", "cache_creation_input_tokens",
                                      "cache_creation") is not None:
        return captured
    if raw is None:
        raw = resp
    # Responses 流的结束事件和 Claude 的开始事件把元数据放在内层。
    event_type = _field(raw, "type")
    if event_type in ("message_start", "response.completed", "response.incomplete") and _field(raw, "usage") is None:
        nested = _field(raw, "message" if event_type == "message_start" else "response")
        if _field(nested, "usage", "usage_metadata", "usageMetadata") is not None:
            return nested
    return raw


def _parse(resp):
    raw = _raw(resp)
    usage = _field(resp, "usage")
    native_input, native_cached, native_output = _framework(usage)
    data = _field(raw, "usage")
    if data is None:
        data = usage
    meta = _field(raw, "usage_metadata", "usageMetadata")
    if meta is None:
        meta = _field(resp, "usage_metadata", "usageMetadata")
    # 兼容网关会把 Gemini 元数据直接作为 usage，或把标准化的用量放进 usage_metadata。
    if data is None:
        data = meta
    gemini_keys = ("prompt_token_count", "promptTokenCount", "cached_content_token_count",
                   "cachedContentTokenCount", "candidates_token_count", "candidatesTokenCount",
                   "total_token_count", "totalTokenCount", "cache_tokens_details", "cacheTokensDetails")
    if _field(meta, *gemini_keys) is None:
        meta = data if _field(data, *gemini_keys) is not None else None

    source = "unknown"
    prompt = cached = write = output = None
    total = _count(data, "total_tokens")
    allow_native_cache = True
    if meta is not None:
        source = "gemini"
        prompt, cached, output = _gemini(meta)
        total = _count(meta, "total_token_count", "totalTokenCount")
        allow_native_cache = _field(meta, "cached_content_token_count", "cachedContentTokenCount",
                                    "cache_tokens_details", "cacheTokensDetails") is None
    elif _field(data, "input_tokens", "output_tokens", "prompt_tokens", "completion_tokens",
                "prompt_tokens_details", "input_tokens_details", "input_token_details",
                "cache_read_input_tokens", "cache_creation_input_tokens", "cache_creation",
                "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "cached_tokens") is not None:
        chat = _field(data, "prompt_tokens", "completion_tokens") is not None
        details = (_field(data, "prompt_tokens_details", "input_tokens_details", "input_token_details")
                   if chat else _field(data, "input_tokens_details", "input_token_details", "prompt_tokens_details"))
        output = _count(data, "completion_tokens", "output_tokens")
        prompt = _count(data, "prompt_tokens", "input_tokens")
        deepseek = _field(data, "prompt_cache_hit_tokens", "prompt_cache_miss_tokens") is not None
        separate = _field(data, "cache_read_input_tokens", "cache_creation_input_tokens", "cache_creation")
        # Claude 的原生 input_tokens 不含缓存。兼容接口的 prompt_tokens 与 Responses
        # 的 input_tokens 已含缓存，即使透传 Claude 字段也只能按同一笔输入计算。
        inclusive = (chat or details is not None or deepseek or _field(raw, "object") == "response"
                     or (total is not None and total == _sum(prompt, output)))
        if _field(raw, "type") == "message" or (separate is not None and not inclusive):
            source = "anthropic"
            prompt, cached, write = _anthropic(data)
            allow_native_cache = _field(data, "cache_read_input_tokens") is None
        else:
            source = "deepseek" if deepseek else "openai" if chat else "responses"
            read = _field(details, "cached_tokens", "cache_read_tokens", "cache_read_input_tokens", "cache_read")
            if read is None:
                read = _field(data, "cached_tokens", "cache_read_tokens", "cache_read_input_tokens")
            allow_native_cache = read is None
            cached = _number(read)
            write = _openai_write(details, data)
            if deepseek:
                hit = _field(data, "prompt_cache_hit_tokens")
                miss = _count(data, "prompt_cache_miss_tokens")
                if hit is not None:
                    allow_native_cache = False
                    cached = _number(hit)
                if prompt is None:
                    prompt = _sum(cached, miss)
                if miss is not None and cached is not None and _sum(cached, miss) != prompt:
                    # 不能再用框架按同一份矛盾回包算出的命中数覆盖未知。
                    cached = None
                    allow_native_cache = False

    # 有明确回包优先使用它（包括显式 0），框架仅补充缺失的正数。
    if prompt is None:
        prompt = native_input
    if output is None:
        output = native_output
    if allow_native_cache and cached is None and (prompt is None or native_input == prompt):
        cached = native_cached
    if source == "unknown" and any(n is not None for n in (prompt, cached, output)):
        source = "astrbot"
    if prompt is not None and cached is not None and cached > prompt:
        cached = None
    other = prompt - cached if prompt is not None and cached is not None else None
    if write is not None and prompt is not None and write > prompt - (cached or 0):
        write = None
    if prompt is not None and output is not None:
        if source in ("openai", "responses", "deepseek") and total is not None:
            # 标准输出已含思考。仅在兼容线路的总量明确多出整段思考时补计一次。
            spent = _field(data, "completion_tokens_details", "output_tokens_details")
            reasoning = _count(spent, "reasoning_tokens")
            if reasoning and total == prompt + output + reasoning:
                output += reasoning
        total = _sum(prompt, output)
    elif total is not None and total < max(prompt or 0, output or 0, cached or 0):
        total = None
    result = dict(input=prompt, cached=cached, other=other, write=write, output=output,
                  total=total, model=_model(raw, resp), source=source)
    if source in ("openai", "responses"):
        # 只有一个期限时，保留报出的分项供诊断。缺失项不能当零，也不能套用另一家的档价。
        split = _field(details, "cache_write_tokens_details")
        if split is None:
            split = _field(data, "cache_write_tokens_details")
        if split is not None:
            short = _count(split, "ttl_30m_tokens")
            long = _count(split, "ttl_12h_tokens")
            known = (short or 0) + (long or 0)
            both = _sum(short, long)
            if (short is not None or long is not None) and (
                    prompt is None or known <= prompt - (cached or 0)) and (
                    write is None or (known <= write and (both is None or both == write))):
                if write is not None:  # 写入只有这两档，总量减去一档就是另一档
                    short, long = (write - long if short is None else short), (write - short if long is None else long)
                result.update(write_30m=short, write_12h=long)
    if source == "anthropic":
        split = _field(data, "cache_creation")
        short = _count(split, "ephemeral_5m_input_tokens")
        long = _count(split, "ephemeral_1h_input_tokens")
        if short is not None or long is not None:
            # 不从缺失字段反推零，也不拿和总量矛盾的拆分去定价。
            both = _sum(short, long)
            known = (short or 0) + (long or 0)
            if ((prompt is None or known <= prompt - (cached or 0))
                    and (write is None or (known <= write and (both is None or both == write)))):
                result.update(write_5m=short, write_1h=long)
    return result


def parse_usage(resp) -> dict:
    """单次回复的统计。数值未知时为 None。input 含 cached，other 含 write。"""
    try:
        return _parse(resp)
    except Exception:
        # 第三方适配器可能把字段实现成抛异常的属性，统计失败不应影响回复。
        return dict(input=None, cached=None, other=None, write=None, output=None,
                    total=None, model="", source="unknown")


def reported(resp):
    """没有用量字段的普通流式分片直接跳过，避免逐字解析空统计。"""
    if (_field(resp, "usage", "raw_completion", "_baifan_anthropic_usage", "usage_metadata", "usageMetadata") is None
            and _field(resp, "type") not in ("message_start", "response.completed", "response.incomplete")):
        return False
    usage = parse_usage(resp)
    return any(usage[key] is not None for key in ("input", "cached", "write", "output"))


def budget_usage(resp) -> tuple[int, int, int, str]:
    """兼容已有账本的三个整数列，面板统计不能从这里反推真实命中量。"""
    stats = parse_usage(resp)
    other = stats["other"] if stats["other"] is not None else stats["input"]
    if other is None and stats["source"] == "anthropic":
        # 只有部分拆分项时总输入仍未知，但不能漏掉已经上报的普通输入和写入。
        data = _field(_raw(resp), "usage")
        base = _count(data if data is not None else _field(resp, "usage"), "input_tokens")
        known_write = stats["write"]
        if known_write is None:
            known_write = (stats.get("write_5m") or 0) + (stats.get("write_1h") or 0)
        other = _sum(base or 0, known_write)
    return other or 0, stats["cached"] or 0, stats["output"] or 0, stats["model"]


def unpriced(io, ic, out, priced):
    """扣掉已经按线路计价的用量，只有余量按统一单价计算。"""
    ai, ac, ao, known = priced
    if ai > io or ac > ic or ao > out:
        return io, ic, out, 0.0
    return io - ai, ic - ac, out - ao, known
