"""白饭聊天请求的思考强度。只在白饭自己的一轮请求里生效，不改提供商配置，不影响其他插件。

宿主把思考强度挂在提供商条目上，没有按单次请求传参的入口。这里在各适配器拼好请求体的
最后一步改写思考相关的字段，用 ContextVar 限定在白饭接管的那次调用里。

映射表按“线路类型 + 型号”查。只列官方文档里写明了取值的型号，认不出的（包括同系列里没查到
文档的变体）一律不传，记为未应用。表里的写法来自各家官方文档（2026-12 查阅），没有用真实接口
验证过。带上某种写法后请求报错时，记下来改用下一种，都不行就先不传，过几个小时再从头试。

线路的自定义请求参数（custom_extra_body）里已经手写了思考设置的，以线路为准，白饭不改。
"""
from __future__ import annotations

import inspect
import re
import time
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from copy import copy
from functools import wraps
from importlib import import_module

from . import request_check, retreat, web_native
from .cache_scope import active, commit_retreat, responses_payload, responses_refused, responses_wrote

UNSET = "不指定"
LEVELS = ("最低", "低", "中", "高")
_ROUND = ContextVar("baifan_thinking_round", default=None)
# (线路 id, 型号, 档位) → (已被拒绝的写法个数, 到什么时候为止)。只在内存里，重载清空。
# 判断可能看错（别的报错也会提到这些字段），所以到点就从头再试一遍，不会一直停用。
_rejected: dict[tuple, tuple[int, float]] = {}
_RETRY_AFTER = 6 * 3600
_bindings: list[tuple] = []
# 报错里既提到思考相关的字段，又有“不支持、无效”这类字眼，才算这种写法被拒。
# 上下文超长一类的报错也可能提到 reasoning tokens，要排除。
_FIELD = re.compile(r"reasoning|thinking|effort|budget_tokens", re.I)
_REFUSED = re.compile(r"unsupported|not support|invalid|unknown|unrecogni[sz]ed|not allowed|not permitted|unexpected"
                      r"|must be|does not match|\bonly\b|extra inputs|不支持|无效|非法|不合法|有误|参数错误", re.I)
_TOO_LONG = re.compile(r"context length|context window|maximum context|too long|too many tokens|exceed", re.I)
# 报错类型名自带 invalid（几乎所有 400 都是 invalid_request_error），不能当成“无效”。
_ERROR_TYPE = re.compile(r"invalid_request_error|invalid_argument", re.I)
# 历史里缺思考内容、思考签名对不上，是回放历史的问题。不传思考参数也一样报，不算写法被拒。
_REPLAY = re.compile(r"reasoning_content|signature", re.I)


def directive(level):
    """本轮的思考指令。不指定时返回 None，所有入口都原样放行。"""
    if level not in LEVELS:
        return None
    return {"level": level, "provider": "", "model": "", "results": []}


@contextmanager
def scope(current):
    if current is None:
        yield
        return
    token = _ROUND.set(current)
    try:
        yield
    finally:
        _ROUND.reset(token)


def _effort(lowest, low="low", medium="medium", high="high"):
    return {"最低": [{"reasoning_effort": v} for v in lowest], "低": [{"reasoning_effort": low}],
            "中": [{"reasoning_effort": medium}], "高": [{"reasoning_effort": high}]}


def _toggle(key, off, on):
    return {"最低": [{key: off}], "低": [{key: on}], "中": [{key: on}], "高": [{key: on}]}


def _claude(lowest):
    adaptive = {"type": "adaptive"}
    return {"最低": lowest, "低": [{"thinking": adaptive, "effort": "low"}],
            "中": [{"thinking": adaptive, "effort": "medium"}], "高": [{"thinking": adaptive, "effort": "high"}]}


def _budget(tokens):
    return {"thinking": {"type": "enabled", "budget_tokens": tokens}, "effort": None}


_OFF = {"thinking": None, "effort": None}
_ADAPTIVE_LOW = {"thinking": {"type": "adaptive"}, "effort": "low"}
# 只关思考，不动 effort：这几个型号关着思考时中途改 effort 会被拒。
_DISABLED = {"thinking": {"type": "disabled"}}

# 型号本名，或带日期的快照。同系列别的后缀（mini、chat 之类）没查到文档，不认。
_SNAP = r"($|-\d{4}-\d{2}-\d{2}$)"
_CHAT_TOOLS_OFF = re.compile(r"^gpt-6-(luna|sol)" + _SNAP)
_CHAT_TOOLS_REJECTED = "线路拒绝了工具调用所需的思考设置，建议使用 Responses"
_DATED = r"($|-\d{8}$)"
_PREVIEW = r"(-preview(-\d{2}-\d{2})?)?$"

# OpenAI。常规请求中 Astra 和 Sol 最低用 low，带工具的 gpt-6-sol 在 _pick 单独处理。
_OPENAI = [
    (r"^gpt-6(\.[23])?-astra" + _SNAP, _effort(["low"])),
    (r"^gpt-6(\.[12])?-sol" + _SNAP, _effort(["low"])),
    (r"^(gpt-6\.1-terra|gpt-6-luna|gpt-5\.[56])" + _SNAP, _effort(["none", "low"])),
]
# OpenAI 兼容的 chat completions。每条规则：型号正则、各档位的候选写法（依次尝试）。
_CHAT_CLEAR = ("reasoning_effort", "reasoning", "thinking", "enable_thinking", "thinking_budget")
_CHAT = _OPENAI + [
    # DeepSeek：思考开关加强度。强度只有 low、high。
    (r"^deepseek-(flash|v4-pro|v4-flash)$", {
        "最低": [{"thinking": {"type": "disabled"}}],
        "低": [{"thinking": {"type": "enabled"}, "reasoning_effort": "low"}],
        "中": [{"thinking": {"type": "enabled"}, "reasoning_effort": "high"}],
        "高": [{"thinking": {"type": "enabled"}, "reasoning_effort": "high"}],
    }),
    # xAI：4.3 可以关，4.5 到 4.7 不能。
    (r"^grok-4\.3$", _effort(["none", "low"], high="medium")),
    (r"^grok-4\.[567]$", _effort(["low"])),
    # Gemini 走 OpenAI 兼容接口时。2.5 Pro 和 3 代以后关不掉；3 Pro 只有 low、high。
    # 更早的型号、出图型号（-image）和默认就是最低一档的 lite 型号不认：给后者传 low 反而是调高。
    (r"^gemini-2\.5-flash(-lite)?" + _PREVIEW, _effort(["none", "low"])),
    (r"^gemini-2\.5-pro" + _PREVIEW, _effort(["low"])),
    (r"^gemini-3-pro" + _PREVIEW, _effort(["low"], medium="high")),
    (r"^gemini-(4-argon|3\.[68]-flash|3\.1-pro|3-flash)" + _PREVIEW, _effort(["low"])),
    # 通义千问、智谱、Kimi：只有开关。只能思考、关不掉的型号（如 qwen3.7-max-preview）不在这里。
    (r"^qwen-(plus|flash)(-latest)?$|^qwen4-(max|35b-a3b)$|^qwen3\.8-(max|flash|27b|omni-flash)$"
     r"|^qwen3\.7-(max|plus|flash)$|^qwen3\.[56]-(plus|flash)$", _toggle("enable_thinking", False, True)),
    (r"^glm-(5\.[12]|5|5-turbo|4\.6|4\.5)$", _toggle("thinking", {"type": "disabled"}, {"type": "enabled"})),
    (r"^kimi-k2\.6$", _toggle("thinking", {"type": "disabled"}, {"type": "enabled"})),
]
# OpenAI Responses 接口。宿主会把 reasoning_effort 转成 reasoning.effort。
_RESPONSES = _OPENAI

# Anthropic 原生接口。5 代默认开着思考，不同型号能不能关不一样。
_ANTHROPIC = [
    (r"^claude-(fable|mythos)-5($|-)|^claude-(opus|sonnet)-5-[56]" + _DATED, _claude([_ADAPTIVE_LOW])),
    (r"^claude-(opus|sonnet)-5" + _DATED + r"|^claude-haiku-5-5" + _DATED, _claude([_DISABLED, _ADAPTIVE_LOW])),
    (r"^claude-(opus-4-[678]|sonnet-4-6)" + _DATED, _claude([_OFF])),
    (r"^claude-(opus|sonnet|haiku)-4-[15]" + _DATED + r"|^claude-(opus|sonnet)-4" + _DATED,
     {"最低": [_OFF], "低": [_budget(1024)], "中": [_budget(4096)], "高": [_budget(8192)]}),
]


def _can_disable(levels) -> bool:
    first = (levels.get("最低") or [{}])[0]
    thinking = first.get("thinking", "")
    return (first.get("reasoning_effort") == "none" or first.get("enable_thinking") is False
            or thinking is None or (isinstance(thinking, dict) and thinking.get("type") == "disabled"))


def _openrouter(model):
    """OpenRouter 用统一的 reasoning 字段，型号名带厂商前缀。

    只对上面几张表里认识的型号传。能关的型号最低传 none；关不掉的才传 low。
    不认识的型号不传：给一个本来不思考的型号传 effort，等于把思考打开，反而更贵。
    """
    name = _short(model).split(":", 1)[0]
    levels = _lookup(_CHAT, name) or _lookup(_ANTHROPIC, name.replace(".", "-") if name.startswith("claude-") else name)
    if levels is None:
        return None
    lowest = "none" if _can_disable(levels) else "low"
    return {level: [{"reasoning": {"effort": value}}] for level, value in zip(LEVELS, (lowest, "low", "medium", "high"))}


def _own(kind, provider) -> bool:
    """线路的自定义请求参数里是不是已经出现了思考相关的字段。出现了就以线路为准。

    宿主是整个字段覆盖过去的，不会和白饭写的值合并：线路写了 output_config 或 reasoning，哪怕里面
    没提强度，白饭写的强度也留不住。所以只要字段出现就不传，照实记为未应用。
    """
    custom = (getattr(provider, "provider_config", None) or {}).get("custom_extra_body")
    if not isinstance(custom, dict):
        return False
    if kind == "anthropic":
        return "thinking" in custom or "output_config" in custom
    if kind == "responses":
        return "reasoning" in custom or "reasoning_effort" in custom
    # chat 线路：宿主会把误写的嵌套 extra_body 提到顶层。google 是 Gemini 兼容接口放思考设置的地方。
    keys, nested = set(), custom
    for _ in range(4):
        if not isinstance(nested, dict):
            break
        keys |= set(nested)
        nested = nested.get("extra_body")
    return bool(keys & {*_CHAT_CLEAR, "google"})


def _short(model) -> str:
    """型号名取最后一段并转小写。中转站常带厂商前缀，如 openai/gpt-6-astra。"""
    return str(model or "").strip().lower().rsplit("/", 1)[-1]


def _lookup(rules, model):
    name = _short(model)
    for pattern, levels in rules:
        if re.search(pattern, name):
            return levels
    return None


def _show(op) -> str:
    parts = []
    for key, value in op.items():
        if value is None:
            continue
        if isinstance(value, dict):
            size = value.get("budget_tokens")
            value = str(value.get("type") or value.get("effort") or "已设") + (f"（预算 {size}）" if size else "")
        parts.append(f"{key}={value}")
    return "，".join(parts) or "不传思考参数"


def _pick(kind, provider, current):
    """本次调用该用哪种写法。返回 (写法或 None, 没应用的原因)。"""
    conf = getattr(provider, "provider_config", None) or {}
    model = current.get("model") or ""
    if not model:
        try:
            model = provider.get_model()
        except Exception:
            model = conf.get("model", "")
    if _own(kind, provider):
        return None, "线路的自定义请求参数里已经写了思考设置，以线路为准"
    if retreat.skip(retreat.THINK):
        return None, "接口不认思考参数，这次去掉后重发"
    router = kind == "chat" and "openrouter" in str(conf.get("api_base") or conf.get("type") or "").lower()
    if router:
        levels = _openrouter(model)
    else:
        levels = _lookup({"chat": _CHAT, "responses": _RESPONSES, "anthropic": _ANTHROPIC}[kind], model)
    if levels is None:
        return None, "这个型号不在映射表里，没有传思考参数"
    options = levels.get(current["level"]) or []
    # 本轮已处理网页工具。仅在仍需下发其他工具时，按这两个型号的 Chat 接口要求关思考。
    # 6.1 / 6.2 Sol 不套用这条。被拒后不影响无工具请求的档位选择。
    name = _short(model)
    tool_mode = (kind == "chat" and current.get("tools")
                 and _CHAT_TOOLS_OFF.match(name.split(":", 1)[0] if router else name))
    if tool_mode:
        options = [{"reasoning": {"effort": "none"}} if router else {"reasoning_effort": "none"}]
    key = (str(conf.get("id") or ""), name, "tools" if tool_mode else current["level"])
    current["_key"], current["_options"] = key, len(options)
    skip, until = _rejected.get(key, (0, 0.0))
    if until <= time.monotonic():
        skip = 0
        _rejected.pop(key, None)
    if skip >= len(options):
        if tool_mode:
            return None, _CHAT_TOOLS_REJECTED
        return None, "带这一档的写法请求会报错，先不传，过几个小时再试"
    return options[skip], "本轮工具调用需要关闭思考" if tool_mode else ""


def _note(current, op, reason=""):
    if op is not None:
        retreat.sent(retreat.THINK)
    current["results"].append(dict(applied=op is not None, value=_show(op) if op else "", reason=reason))
    del current["results"][:-16]


def _give_up(current) -> None:
    """去掉思考参数后就通了：这条线路的这个型号先不传，到点再从头试。"""
    key = (current or {}).get("_key")
    if key:
        _rejected[key] = (99, time.monotonic() + _RETRY_AFTER)
        while len(_rejected) > 256:
            _rejected.pop(next(iter(_rejected)))


def _advance(current) -> bool:
    """这种写法被点名拒了：记下来。还有下一种写法就返回 True。"""
    key = (current or {}).get("_key")
    if not key:
        return False
    tried = _rejected.get(key, (0, 0.0))[0] + 1
    _rejected[key] = (tried, time.monotonic() + _RETRY_AFTER)
    if current.get("results"):
        current["results"][-1].update(applied=False, value="", reason="接口不认这种写法，当场换掉重发")
    return tried < current.get("_options", 0)


def note_error(current, text) -> None:
    """请求报错且像是思考参数被拒时，记下来。下一次改用下一种写法或不再传。"""
    if not current or not current.get("results") or not current["results"][-1]["applied"]:
        return
    if getattr(text, "_baifan_retreat", False):
        return  # 发送那一层已经逐样试过了，结论在那边记
    key = current.get("_key")
    text = _ERROR_TYPE.sub(" ", str(text or ""))
    if (key and _FIELD.search(text) and _REFUSED.search(text)
            and not _TOO_LONG.search(text) and not _REPLAY.search(text)):
        _rejected[key] = (_rejected.get(key, (0, 0.0))[0] + 1, time.monotonic() + _RETRY_AFTER)
        current["results"][-1]["reason"] = (_CHAT_TOOLS_REJECTED if key[-1] == "tools"
                                             else "带这种写法的请求报了错，下次改用别的")
        while len(_rejected) > 256:
            _rejected.pop(next(iter(_rejected)))


def _apply_chat(provider, extra_body):
    current = _ROUND.get()
    if current is None or not isinstance(extra_body, dict):
        return
    op, reason = _pick("chat", provider, current)
    if op is not None:
        for key in _CHAT_CLEAR:
            extra_body.pop(key, None)
        extra_body.update({k: (dict(v) if isinstance(v, dict) else v) for k, v in op.items()})
    _note(current, op, reason)


def _apply_responses(provider, payloads):
    current = _ROUND.get()
    if current is None or not isinstance(payloads, dict):
        return
    op, reason = _pick("responses", provider, current)
    if op is not None:
        payloads.pop("reasoning", None)
        payloads["reasoning_effort"] = op["reasoning_effort"]
    _note(current, op, reason)


def _apply_anthropic(provider, payloads, original):
    current = _ROUND.get()
    if current is None or not isinstance(payloads, dict):
        return original(provider, payloads)
    op, reason = _pick("anthropic", provider, current)
    budget = ((op or {}).get("thinking") or {}).get("budget_tokens")
    # 线路在 custom_extra_body 里设的 max_tokens 发送时会盖过请求体里的默认值，要按它来判断。
    custom = (getattr(provider, "provider_config", None) or {}).get("custom_extra_body")
    ceiling = custom.get("max_tokens") if isinstance(custom, dict) and "max_tokens" in custom else payloads.get("max_tokens")
    if budget and not (type(ceiling) is int and ceiling > budget + 256):
        op, reason = None, "输出上限不够放这一档的思考预算"
    if op is None:
        _note(current, None, reason)
        return original(provider, payloads)
    payloads.pop("thinking", None)
    output = dict(payloads.get("output_config") or {})
    if op.get("thinking"):
        payloads["thinking"] = dict(op["thinking"])
    if "effort" in op:  # 写法里没提 effort 的，原来是什么就还是什么
        output.pop("effort", None)
        if op["effort"]:
            output["effort"] = op["effort"]
    if output:
        payloads["output_config"] = output
    else:
        payloads.pop("output_config", None)
    _note(current, op)
    return None


def _bind(module, cls_name, name, make):
    try:
        cls = getattr(import_module("astrbot.core.provider.sources." + module), cls_name)
        original = vars(cls)[name]
        wrapper = make(original)
        if wrapper is None:
            return
        wrapper._baifan_thinking = True
        setattr(cls, name, wrapper)
        _bindings.append((cls, name, original, wrapper))
    except Exception:
        return  # 这个适配器没装或入口变了：对应线路记为未应用，不影响请求。


def _chat_hook(original):
    params = list(inspect.signature(original).parameters)
    if params[:2] != ["self", "extra_body"]:
        return None

    @wraps(original)
    def hook(self, extra_body, *args, **kwargs):
        result = original(self, extra_body, *args, **kwargs)
        try:
            _apply_chat(self, extra_body)
        except Exception:
            pass
        return result
    return hook


def _check_request(provider, outgoing):
    # 宿主在 _query 内才补齐函数工具。只核对响应成功时仍可见的入参，不接管 SDK。
    try:
        extra = (getattr(provider, "provider_config", None) or {}).get("custom_extra_body")
        request_check.capture({**outgoing, "extra_body": extra} if extra else outgoing)
    except Exception:
        pass  # 观测失败不触发模型重试。
    try:
        from ..modules.cache.core.openai_input import confirm
        return confirm(outgoing)
    except Exception:
        return False  # 记不下来时，下一轮按最近两条打断点。


# 一次回复里最多重发几次：搜索工具逐级降级，加上缓存的几项和思考参数各退一次。
_ATTEMPTS = web_native.ATTEMPTS + 7


def _commit(current, provider):
    pid = str((getattr(provider, "provider_config", None) or {}).get("id") or "")

    def commit(name):
        if name == retreat.THINK:
            _give_up(current)
        else:
            commit_retreat(name, pid)
    return commit


def _walk(provider, kind):
    """只管白饭自己发起的请求。别的插件走同一条线路时返回 None，原样放行。"""
    current = _ROUND.get()
    if current is None and active() is None:
        return None
    return retreat.Walk(provider, kind, _commit(current, provider), lambda: _advance(current))


def _stuck(walk, exc):
    """逐样去掉都没用，抛最初那次的报错：它说的才是真正的原因。没试过、或后来换了毛病，就抛眼前这个。"""
    if not walk.failed(exc):
        return exc
    error = walk.first or exc
    try:
        error._baifan_retreat = True
    except Exception:
        pass
    return error


def _guard_hook(kind):
    """Chat 和 Claude 线路：带着白饭加的字段被 400 拒绝时，去掉一样当场重发。"""
    def make(original):
        if list(inspect.signature(original).parameters)[:2] != ["self", "payloads"]:
            return None
        if inspect.isasyncgenfunction(original):
            @wraps(original)
            async def stream(self, payloads, *args, **kwargs):
                walk = _walk(self, kind)
                if walk is None:
                    async with aclosing(original(self, payloads, *args, **kwargs)) as items:
                        async for item in items:
                            yield item
                    return
                while True:
                    started = False
                    try:
                        async with aclosing(original(self, _fresh(payloads), *args, **kwargs)) as items:
                            while True:
                                # 只在向底层要下一片时生效，不跨越向宿主的 yield。
                                token = walk.enter() if not started else None
                                try:
                                    item = await anext(items)
                                except StopAsyncIteration:
                                    break
                                finally:
                                    if token is not None:
                                        walk.leave(token)
                                if not started:
                                    started = True
                                    walk.done()
                                yield item
                        return
                    except Exception as exc:
                        if started:
                            raise
                        if walk.back(exc):
                            continue
                        if (error := _stuck(walk, exc)) is exc:
                            raise
                        raise error
            return stream
        if not inspect.iscoroutinefunction(original):
            return None

        @wraps(original)
        async def query(self, payloads, *args, **kwargs):
            walk = _walk(self, kind)
            if walk is None:
                return await original(self, payloads, *args, **kwargs)
            while True:
                token = walk.enter()
                try:
                    response = await original(self, _fresh(payloads), *args, **kwargs)
                    walk.done()
                    return response
                except Exception as exc:
                    if walk.back(exc):
                        continue
                    if (error := _stuck(walk, exc)) is exc:
                        raise
                    raise error
                finally:
                    walk.leave(token)
        return query
    return make


def _fresh(payloads):
    """宿主会在请求体上原地改字段。每次重发都从干净的浅副本开始。"""
    try:
        return copy(payloads) if isinstance(payloads, dict) else payloads
    except Exception:
        return payloads


def _resend(provider, outgoing, exc, attempt, walk) -> bool:
    """接口不认白饭加的字段时换一种写法重发。别的错误原样抛给宿主。"""
    if attempt + 1 >= _ATTEMPTS:
        return False
    return (responses_refused(provider, outgoing, exc) or web_native.note_error(provider, outgoing, exc)
            or walk is not None and walk.back(exc))


def _responses_outgoing(provider, payloads):
    """每次重发都从原始请求体重新加一遍，去掉的那几样由 retreat 记着。"""
    body = _fresh(payloads)
    try:
        _apply_responses(provider, body)
    except Exception:
        pass
    if isinstance(body, dict) and "prompt_cache_key" in body:
        if retreat.skip(retreat.KEY):
            body.pop("prompt_cache_key")
        elif str(body["prompt_cache_key"]).startswith("bf-"):
            retreat.sent(retreat.KEY)
    return web_native.payload(provider, responses_payload(provider, body))


def _responses_hook(original):
    if list(inspect.signature(original).parameters)[:2] != ["self", "payloads"]:
        return None
    if inspect.isasyncgenfunction(original):
        @wraps(original)
        async def stream(self, payloads, *args, **kwargs):
            await web_native.prepare_picture(self, payloads)
            walk = _walk(self, "responses")
            # 接口不认官方搜索工具时，换一种写法当场重发（逐级降级），还没有任何输出才重发。
            for attempt in range(_ATTEMPTS):
                token = walk.enter() if walk is not None else None
                try:
                    outgoing = _responses_outgoing(self, payloads)
                finally:
                    if token is not None:
                        walk.leave(token)
                started = fresh = False
                try:
                    through = web_native.sender(self, outgoing, *args[:1])
                    async with aclosing(original(through, outgoing, *args, **kwargs)) as items:
                        async for item in items:
                            if not started:
                                fresh = _check_request(self, outgoing)
                                if walk is not None:
                                    walk.done()
                            started = True
                            if not getattr(item, "is_chunk", False):
                                responses_wrote(self, outgoing, fresh, item)
                            yield web_native.settle(self, item, outgoing)
                    return
                except Exception as exc:
                    if started:
                        raise
                    if _resend(self, outgoing, exc, attempt, walk):
                        continue
                    if walk is None or (error := _stuck(walk, exc)) is exc:
                        raise
                    raise error
        return stream
    if not inspect.iscoroutinefunction(original):
        return None

    @wraps(original)
    async def query(self, payloads, *args, **kwargs):
        await web_native.prepare_picture(self, payloads)
        walk = _walk(self, "responses")
        for attempt in range(_ATTEMPTS):
            token = walk.enter() if walk is not None else None
            try:
                outgoing = _responses_outgoing(self, payloads)
            finally:
                if token is not None:
                    walk.leave(token)
            try:
                response = await original(web_native.sender(self, outgoing, *args[:1]), outgoing, *args, **kwargs)
                responses_wrote(self, outgoing, _check_request(self, outgoing), response)
                if walk is not None:
                    walk.done()
                return web_native.settle(self, response, outgoing)
            except Exception as exc:
                if _resend(self, outgoing, exc, attempt, walk):
                    continue
                if walk is None or (error := _stuck(walk, exc)) is exc:
                    raise
                raise error
    return query


def _anthropic_hook(original):
    if list(inspect.signature(original).parameters) != ["self", "payloads"] or inspect.iscoroutinefunction(original):
        return None

    @wraps(original)
    def hook(self, payloads):
        try:
            return _apply_anthropic(self, payloads, original)
        except Exception:
            return original(self, payloads)
    return hook


def install() -> None:
    """装上三个入口。已装过就不重复装。"""
    if _bindings:
        return
    _bind("openai_source", "ProviderOpenAIOfficial", "_apply_provider_specific_request_overrides", _chat_hook)
    _bind("openai_responses_source", "ProviderOpenAIResponses", "_query", _responses_hook)
    _bind("openai_responses_source", "ProviderOpenAIResponses", "_query_stream", _responses_hook)
    _bind("anthropic_source", "ProviderAnthropic", "_apply_thinking_config", _anthropic_hook)
    for name in ("_query", "_query_stream"):
        _bind("openai_source", "ProviderOpenAIOfficial", name, _guard_hook("chat"))
        _bind("anthropic_source", "ProviderAnthropic", name, _guard_hook("anthropic"))


def uninstall() -> None:
    """卸下自己装的入口。上面又被别人包了一层时不强拆，留下的旧包装不会再被激活。"""
    while _bindings:
        cls, name, original, wrapper = _bindings.pop()
        if vars(cls).get(name) is wrapper:
            setattr(cls, name, original)


def supported(kind: str) -> bool:
    """某类线路的入口有没有装上。面板据此区分“没装上”和“型号不认识”。"""
    names = {"chat": "_apply_provider_specific_request_overrides", "responses": "_query",
             "anthropic": "_apply_thinking_config"}
    return any(name == names.get(kind) for _, name, _, _ in _bindings)
