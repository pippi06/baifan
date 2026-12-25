"""仅复用本轮 AstrBot 已授权的原生网页工具，不从全局工具表重新取。"""

from contextlib import aclosing
from copy import copy
from dataclasses import dataclass, field

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_runtime.context import AstrAgentContext
from astrbot.core.astr_agent_runtime.main_agent import web_search as native
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.core.star.star_handler import EventType


# 仅网页检索。SerpApi 其他分类和抓全文工具不会主动调用。
_PROVIDERS = {
    "tavily": native.TavilyWebSearchTool,
    "bocha": native.BochaWebSearchTool,
    "brave": native.BraveWebSearchTool,
    "firecrawl": native.FirecrawlWebSearchTool,
    "baidu_ai_search": native.BaiduWebSearchTool,
    "exa": native.ExaWebSearchTool,
    "anysearch": native.AnySearchWebSearchTool,
    "deepseek": native.DeepSeekWebSearchTool,
    "serpapi": native.SerpApiWebSearchTool,
}
_WEB_NAMES = native.WEB_SEARCH_CITATION_TOOL_NAMES | {
    "web_search_firecrawl", "tavily_extract_web_page", "firecrawl_extract_web_page",
    "exa_get_contents", "deepseek_fetch_web_page", "web_search", "search_web", "websearch",
}


class Denied(Exception):
    """会话权限不足或事件已停止。只携带固定文案。"""


@dataclass
class Target:
    name: str
    backend: str
    locale: str
    filters: dict
    tool: object = field(repr=False)
    _event_id: int = field(repr=False)
    _offered: ToolSet = field(repr=False)
    _approved: str = field(default="", repr=False)


def _profile(context, event):
    cfg = context.get_config(umo=event.unified_msg_origin)
    settings = cfg.get("provider_settings", {})
    if not settings.get("web_search"):
        raise Denied("当前会话未开启 AstrBot 网页搜索")
    provider = settings.get("websearch_provider", "tavily")
    if provider not in _PROVIDERS:
        raise Denied("当前搜索后端暂不支持主动检索")
    # AnySearch 原生支持匿名调用。
    key = "websearch_baidu_app_builder_key" if provider == "baidu_ai_search" else f"websearch_{provider}_key"
    keys = settings.get(key) or ()
    if isinstance(keys, str):
        keys = (keys,)
    if provider != "anysearch" and not any(k.strip() for k in keys if isinstance(k, str)):
        raise Denied("当前网页搜索服务尚未配置密钥")
    locale = cfg.get("platform_settings", {}).get("locale") or "zh-CN"
    return provider, locale, cfg.get("agent", {}).get("config", {}).get("misc", {}).get("tool_call_timeout", 120)


def _enabled(tool, provider):
    return (type(tool) is _PROVIDERS[provider] and tool.active and not tool.handler
            and not tool.is_background_task)


def has_web(req) -> bool:
    """这份请求里有没有网页搜索工具。"""
    tools = getattr(req, "func_tool", None)
    return bool(tools) and any(t.name in _WEB_NAMES for t in tools.tools)


def resolve(context, event, req):
    """只用活动会话的配置快照。单有配置或同名第三方工具都不足以授权。"""
    if event.is_stopped():
        return None, "本轮已停止"
    try:
        provider, locale, _ = _profile(context, event)
    except Denied as exc:
        return None, str(exc)
    name = "web_search_baidu" if provider == "baidu_ai_search" else f"web_search_{provider}"
    tool = req.func_tool.get_tool(name) if req.func_tool else None
    if not _enabled(tool, provider):
        return None, "本轮未提供可用的网页搜索工具或没有使用权限"
    return Target(name, provider, locale, {}, tool, id(event), req.func_tool), ""


def idle_strippable(brain, event, req) -> bool:
    """这个会话的闲聊是否会省去内置网页工具。只做判断，不改请求。

    「积极」「极致」搜索配合缓存时，闲聊不带网页工具是常态；其余情况常态是带着。
    每一轮都要按同一个常态处理工具，工具列表才不会在同一个会话里变来变去。
    """
    tools = getattr(req, "func_tool", None)
    if not tools:
        return False
    offered = [t for t in tools.tools if t.name in _WEB_NAMES]
    if not offered or any(type(t).__module__ != native.TavilyWebSearchTool.__module__ for t in offered):
        return False
    context = brain.context
    policies = getattr(brain, "cache_policies", None)
    try:
        if policies and policies.entries:
            pid = event.get_extra("selected_provider")
            provider = (context.get_provider_by_id(pid) if isinstance(pid, str) and pid
                        else context.get_using_provider(event.unified_msg_origin))
            if provider is None or policies.profile(provider) == "host":
                return False
        target, _ = resolve(context, event, req)
    except (AttributeError, LookupError, TypeError, ValueError, RuntimeError):
        # 线路或内置工具不可用时，不改变宿主提供给闲聊的工具。
        return False
    return target is not None


def strip_builtin_idle(brain, event, req):
    """只省去白饭能自行预查的内置网页工具，不影响同名第三方工具或未配置预查的会话。"""
    if idle_strippable(brain, event, req):
        strip_web(req)


HELD_TEXT = "这一轮搜索工具不可用。请直接根据已有的信息回答，不要再调用搜索工具。"


async def _held(event, **kwargs):
    """网页工具的替身。只回一句固定的话，不联网、不读参数、不产生费用。"""
    return HELD_TEXT


def is_held(tool) -> bool:
    return getattr(tool, "handler", None) is _held


def _schemas(tool):
    out = []
    for name in ("openai_schema", "anthropic_schema", "google_schema"):
        try:
            out.append(("ok", getattr(ToolSet([tool]), name)()))
        except Exception as exc:
            out.append(("error", type(exc).__name__))
    return out


def _stub(tool):
    """声明与原工具完全相同的替身。任何一家序列化结果对不上就不造，由调用方改回摘除。"""
    try:
        # 带额外字段的工具（转交、关联工具）在排序和序列化时有专门的处理，替身学不像，不造。
        if not vars(tool).keys() <= FunctionTool.__dataclass_fields__.keys():
            return None
        stub = FunctionTool(name=tool.name, description=tool.description, parameters=tool.parameters,
                            handler=_held, handler_module_path=__name__, active=tool.active)
        return stub if _schemas(stub) == _schemas(tool) else None
    except Exception:
        return None


def hold_web(req) -> bool:
    """保留网页工具的声明，只把本轮的执行换成一句固定答复。声明留住了返回 True。

    工具声明排在请求最前面。摘掉再加回来，各家的缓存前缀都要整段重算两次；
    DeepSeek 还会因为请求里有没有工具而改变是否拼入旧思考。所以不摘，只让它这一轮调不动。
    """
    before = req.func_tool
    if not before:
        return False
    tools, held = [], False
    for tool in before.tools:
        if tool.name not in _WEB_NAMES:
            tools.append(tool)
            continue
        held = True
        if is_held(tool):
            tools.append(tool)
            continue
        stub = _stub(tool)
        if stub is None:
            strip_web(req)
            return False
        tools.append(stub)
    if held and any(a is not b for a, b in zip(tools, before.tools)):
        local = copy(before)  # 原 ToolSet 可能被其他请求共用，只换本次请求的引用。
        local.tools = tools
        req.func_tool = local
    return held


def release(req, hold) -> bool:
    """本轮不让模型自己联网。hold 为真时保留声明并返回 True，否则沿用 2.9.2 的摘除。"""
    if hold:
        return hold_web(req)
    strip_web(req)
    return False


def strip_web(req):
    """只替换本次请求的工具集合。保留其他插件的工具和模型设置。"""
    before = req.func_tool
    if not before:
        return 0
    keep = [t for t in before.tools if t.name not in _WEB_NAMES]
    removed = len(before.tools) - len(keep)
    if removed:
        req.func_tool = ToolSet(keep) if keep else None
        if req.system_prompt:
            prompt = native.WEB_SEARCH_CITATION_PROMPT
            req.system_prompt = req.system_prompt.replace(f"\n{prompt}\n", "").replace(prompt, "")
    return removed


def validate(target, context, event):
    """执行前后、等待同一检索返回后，复核本轮权限和停止状态。"""
    if event.is_stopped() or id(event) != target._event_id:
        raise Denied("本轮搜索已停止")
    provider, locale, timeout = _profile(context, event)
    if (provider != target.backend or locale != target.locale or not _enabled(target.tool, provider)
            or target._offered.get_tool(target.name) is not target.tool):
        raise Denied("搜索配置或权限已变化")
    return timeout


async def authorize(target, context, event, query):
    """缓存命中也要经过调用前钩子。拒绝把外部钩子加回的会话信息发给搜索后端。"""
    target._approved = ""
    validate(target, context, event)
    if not query or len(query) > (72 if target.backend == "baidu_ai_search" else 128):
        raise Denied("请用更简短的关键词搜索")
    args = {"query": query}
    stopped = await call_event_hook(event, EventType.OnUsingLLMToolEvent, target.tool, args)
    if stopped or args != {"query": query}:
        raise Denied("本轮搜索被工具钩子拦截或改写")
    validate(target, context, event)
    target._approved = query


async def execute(target, context, event, query):
    """由宿主执行器处理凭据、超时和后端。只返回网页工具实际输出的资料。"""
    if not target._approved or target._approved != query:
        await authorize(target, context, event, query)
    target._approved = ""
    timeout = validate(target, context, event)
    ctx = ContextWrapper(context=AstrAgentContext(context=context, event=event), tool_call_timeout=timeout)
    result = None
    async with aclosing(FunctionToolExecutor.execute(target.tool, ctx, query=query)) as stream:
        async for part in stream:
            result = part
    validate(target, context, event)
    if await call_event_hook(event, EventType.OnLLMToolRespondEvent, target.tool, {"query": query}, result):
        raise Denied("搜索结果已被工具钩子拦截")
    validate(target, context, event)
    if not result or result.isError:
        return ""
    raw = "".join(p.text for p in result.content if p.type == "text")
    return "" if raw.startswith("Error:") else raw
