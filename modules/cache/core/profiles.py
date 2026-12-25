"""专项只作用在对应的序列化入口。每次核对实际适配器，不改共享配置、历史或工具实例。"""
import hashlib
import inspect
from functools import wraps
from importlib import import_module

from astrbot.core.agent.tool import FunctionTool, ToolSet

from ....core import retreat
from ....core.cache_scope import Slot, reuse
from . import openai_input
from .policies import CHAT, GOOGLE, RESPONSES
from .prefix import CHAR_LIMIT, TOOL_LIMIT, _check_size, _NAME

_HOOKS = {
    CHAT: ("openai_source", "ProviderOpenAIOfficial", "_open_chat_request"),
    RESPONSES: ("openai_responses_source", "ProviderOpenAIResponses", "_prepare_chat_payload"),
    GOOGLE: ("gemini_source", "ProviderGoogleGenAI", "_prepare_query_config"),
}


def _key(provider, payload, extra, owner=None):
    # 不上传线路名、群号、用户身份或聊天内容，也不覆盖用户自己指定的键。
    if "prompt_cache_key" in payload or "prompt_cache_key" in extra:
        return None
    pid = provider.provider_config.get("id")
    if owner is not None and (retreat.skip(retreat.KEY) or not owner.feature_ready("cache_key", str(pid or ""))):
        return None
    model = extra.get("model") or payload.get("model")
    if not isinstance(pid, str) or not pid or not isinstance(model, str) or not model:
        return None
    return "bf-" + hashlib.sha256(f"{pid}\n{model}".encode()).hexdigest()[:32]


def _schema(node, gemini):
    # 只对子模式的元数据排序。properties 的字段顺序、枚举、默认值、示例均原样保留。
    if not isinstance(node, dict):
        return node
    result = {key: node[key] for key in sorted(node)}
    props = node.get("properties")
    if isinstance(props, dict):
        result["properties"] = {name: _schema(child, gemini) for name, child in props.items()}
    # 组合模式的分支次序、引用名和属性次序有含义，仅规整各自内部的元数据。
    for key in ("items", "additionalProperties", "not", "contains", "if", "then", "else"):
        if isinstance(node.get(key), dict):
            result[key] = _schema(node[key], gemini)
    for key in ("$defs", "definitions", "patternProperties", "dependentSchemas"):
        if isinstance(node.get(key), dict):
            result[key] = {name: _schema(child, gemini) for name, child in node[key].items()}
    for key in ("anyOf", "oneOf", "allOf", "prefixItems", "items"):
        if isinstance(node.get(key), list):
            result[key] = [_schema(child, gemini) for child in node[key]]
    required = node.get("required")
    if isinstance(required, list) and all(isinstance(k, str) for k in required):
        order = node.get("propertyOrdering") or props
        result["required"] = _required(required, order) if gemini else sorted(required)
    return result


def _required(required, props):
    # Gemini 的必填列表跟随声明的属性顺序，而非来自 set 的不确定迭代顺序。
    index = {name: i for i, name in enumerate(props or {})}
    return sorted(required, key=lambda k: (index.get(k, len(index)), k))


def _independent(name):
    # AstrBot 序列化 HandoffTool 时去掉了 agent 和 provider_id，仅保留转交工具名。
    return isinstance(name, str) and _NAME.fullmatch(name) and not name.casefold().startswith("transfer_to_")


def _tools(items, gemini, *, flat=False):
    """仅在连续的独立函数段内排序。特殊工具保留原位，重名时不改变整组优先级。"""
    if not isinstance(items, list) or not 0 < len(items) <= TOOL_LIMIT:
        return items
    _check_size(items, CHAR_LIMIT)
    names, section, out = set(), [], []

    def flush():
        for _, fn in sorted(section, key=lambda pair: pair[0]):
            row = {k: fn[k] for k in ("name", "description", "parameters", "strict", "type") if k in fn}
            if "parameters" in row:
                row["parameters"] = _schema(row["parameters"], gemini)
            out.append(row if flat else {"type": "function", "function": row})
        section.clear()

    for item in items:
        if not isinstance(item, dict):
            return items
        fn = item if flat else item.get("function")
        name = fn.get("name") if isinstance(fn, dict) else None
        if isinstance(name, str):
            if name.casefold() in names:
                return items
            names.add(name.casefold())
        if (item.get("type") != "function" or not _independent(name)
                or (not flat and set(item) != {"type", "function"})
                or fn.keys() - {"name", "description", "parameters", "strict", "type"}):
            flush()
            out.append(item)
            continue
        section.append((name.casefold(), fn))
    flush()
    return out


class _ResponsePayload(dict):
    """宿主在 _query 和 _query_stream 才写入扁平工具，不能在此之前改共享 ToolSet。"""

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.update(*args, **kwargs)

    def __setitem__(self, key, value):
        if key == "tools":
            try:
                value = _tools(value, False, flat=True)
            except (ValueError, TypeError, RecursionError):
                pass  # 超出本地整理范围，交还宿主原值
        super().__setitem__(key, value)

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def setdefault(self, key, default=None, /):
        if key not in self:
            self[key] = default
        return self[key]

    def __ior__(self, other):
        self.update(other)
        return self


def _google_schema(node, depth=0):
    if node is None or depth > 24:
        return node
    changes = {}
    if node.properties:
        changes["properties"] = {k: _google_schema(v, depth + 1) for k, v in node.properties.items()}
    if node.items:
        changes["items"] = _google_schema(node.items, depth + 1)
    if getattr(node, "any_of", None):
        changes["any_of"] = [_google_schema(branch, depth + 1) for branch in node.any_of]
    if node.required:
        order = getattr(node, "property_ordering", None) or node.properties
        changes["required"] = _required(node.required, order)
    return node.model_copy(update=changes) if changes else node


def _deepseek_text(rows):
    """只统一无扩展字段的单段文本，保留群聊昵称和助手原有推理字段。"""
    if not isinstance(rows, list):
        return rows
    local = None
    for i, msg in enumerate(rows):
        if (type(msg) is not dict or msg.get("role") not in ("user", "system", "assistant")
                or msg.keys() - {"role", "content", "name", "reasoning_content"}
                or ("reasoning_content" in msg and msg["reasoning_content"] != "")):
            continue
        parts = msg.get("content")
        if not isinstance(parts, list) or len(parts) != 1:
            continue
        item = parts[0]
        if (type(item) is dict and len(item) == 2 and item.get("type") == "text"
                and isinstance(item.get("text"), str) and item["text"]):
            if local is None:
                local = list(rows)
            local[i] = dict(msg, content=item["text"])
    return local if local is not None else rows


def _gpt_marks(owner, provider, payloads, extra):
    """官方 Chat Completions 上的显式断点。不适用时返回 None，请求保持原样。"""
    model = extra.get("model") or payloads.get("model")
    if not isinstance(model, str) or not openai_input._BREAKPOINT_MODEL.fullmatch(model.lower()):
        return None
    pid = str(provider.provider_config.get("id") or "")
    note = lambda code: owner.feature_note(openai_input.FEATURE, pid, code)
    if any(key in payloads or key in extra for key in ("prompt_cache_options", "prompt_cache_retention")):
        return note("conflict")
    if owner.policies._state(provider)["family"] != "OpenAI":
        return note("family")
    if not owner.feature_ready(openai_input.FEATURE, pid) or retreat.skip(retreat.BREAK):
        return note("paused")
    messages = payloads["messages"]
    marked = openai_input.chat_messages(messages)
    if marked is None:
        if isinstance(messages, list) and any(map(openai_input._marked, messages)):
            return note("premarked")
        head = messages[0] if isinstance(messages, list) and messages else None
        if not isinstance(head, dict) or head.get("role") not in ("system", "developer"):
            return note("no_persona")
        return note(openai_input.why_unmarked(messages[1:], "text", is_user=openai_input._chat_user))
    owner.feature_used(openai_input.FEATURE, pid)
    retreat.sent(retreat.BREAK)
    note("applied")
    return marked


def _google_output(config):
    """只在 Gemini 专项中规范结构化输出。保留属性、候选项、分支及显式输出顺序。"""
    if config.cached_content:
        return config
    raw = getattr(config, "response_json_schema", None)
    node = getattr(config, "response_schema", None)
    if raw is not None and node is not None:
        return config
    spec = raw if raw is not None else node
    if type(spec) is dict:
        _check_size(spec, CHAR_LIMIT)
        updated = _schema(spec, True)
    elif node is not None and not isinstance(node, type) and hasattr(node, "property_ordering"):
        updated = _google_schema(node)
    else:
        return config
    key = "response_json_schema" if raw is not None else "response_schema"
    return config.model_copy(update={key: updated})


def _google(config, source=None):
    # 仅调整 SDK 的函数声明，内置搜索、代码执行和显式 cached_content 完全由宿主处理。
    if not config.tools or config.cached_content or len(config.tools) > TOOL_LIMIT:
        return config
    # 原生 Gemini 的入口仍有 ToolSet，利用原工具保留 SDK 序列化时丢失的关联信息。
    linked = set()
    if source is not None:
        if type(source) is not ToolSet or len(source.tools) > TOOL_LIMIT:
            return config
        for fn in source.tools:
            if not isinstance(fn, FunctionTool):
                return config
            if not vars(fn).keys() <= FunctionTool.__dataclass_fields__.keys():
                linked.add(fn.name)
    out = []
    for tool in config.tools:
        declarations = tool.function_declarations
        if not declarations or len(declarations) > TOOL_LIMIT or any(
                f != "function_declarations" and getattr(tool, f, None) is not None
                for f in getattr(tool, "model_fields_set", ())):
            out.append(tool)
            continue
        if (any(not isinstance(d.name, str) for d in declarations)
                or len({d.name.casefold() for d in declarations}) != len(declarations)):
            out.append(tool)
            continue
        ordered, section = [], []
        for d in declarations:
            if (not _independent(d.name) or d.name in linked or
                    d.model_fields_set - {"name", "description", "parameters", "parameters_json_schema"}):
                ordered.extend(sorted(section, key=lambda item: item.name.casefold()))
                section.clear()
                ordered.append(d)
                continue
            if d.parameters:
                d = d.model_copy(update={"parameters": _google_schema(d.parameters)})
            elif isinstance(getattr(d, "parameters_json_schema", None), dict):
                _check_size(d.parameters_json_schema, CHAR_LIMIT)
                d = d.model_copy(update={"parameters_json_schema": _schema(d.parameters_json_schema, True)})
            section.append(d)
        ordered.extend(sorted(section, key=lambda item: item.name.casefold()))
        out.append(tool.model_copy(update={"function_declarations": ordered}))
    return config.model_copy(update={"tools": out})


class Profiles:
    def __init__(self, owner):
        self.owner = owner
        self.hooks = {}

    def ready(self, provider, kind):
        if kind not in self.hooks:
            return False
        cls, name, current, _ = self.hooks[kind]
        if kind == CHAT and RESPONSES in self.hooks and isinstance(provider, self.hooks[RESPONSES][0]):
            return False
        return isinstance(provider, cls) and getattr(type(provider), name, None) is current

    def _active(self, provider, kind):
        policies = self.owner.policies
        if (not self.owner.config.get("enabled", True) or policies.notice
                or provider.provider_config.get("type") != kind or not self.ready(provider, kind)):
            return None
        return policies.profile(provider)

    @staticmethod
    def _chat(original, slot):
        @wraps(original)
        def hook(*args, **kwargs):
            owner = slot.active()
            if owner is None:
                return original(*args, **kwargs)
            try:
                provider = args[0] if args else kwargs["self"]
                payloads = args[1] if len(args) > 1 else kwargs["payloads"]
                extra = args[2] if len(args) > 2 else kwargs.get("extra_body")
                if extra is None:
                    extra = {}
                if not isinstance(extra, dict):
                    raise TypeError("非字典参数不覆盖")
                mode = owner.profiles._active(provider, CHAT)
                body, changes = None, {}
                if mode == "gpt":
                    key = _key(provider, payloads, extra, owner)
                    if key:
                        owner.feature_used("cache_key", str(provider.provider_config.get("id") or ""))
                        retreat.sent(retreat.KEY)
                        body = dict(extra, prompt_cache_key=key)
                    if "messages" in payloads and "messages" not in extra:
                        marked = _gpt_marks(owner, provider, payloads, extra)
                        if marked is not None:
                            changes["messages"] = marked
                            body = dict(body if body is not None else extra,
                                        prompt_cache_options={"mode": "explicit"})
                if mode == "deepseek" and "messages" in payloads and "messages" not in extra:
                    messages = _deepseek_text(payloads["messages"])
                    if messages is not payloads["messages"]:
                        changes["messages"] = messages
                if mode in ("gpt", "deepseek", "gemini", "general") and "tools" in payloads and "tools" not in extra:
                    changes["tools"] = _tools(payloads["tools"], mode == "gemini")
                # 全部算完再一起换上。中途出错时请求保持原样，不会只带着显式模式而没有断点。
                if changes:
                    payloads = dict(payloads, **changes)
                if body is not None:
                    if len(args) > 2:
                        args = (*args[:2], body, *args[3:])
                    else:
                        kwargs["extra_body"] = body
                if changes:
                    if len(args) > 1:
                        args = (args[0], payloads, *args[2:])
                    else:
                        kwargs["payloads"] = payloads
            except Exception:
                owner.marked["errors"] += 1
            return original(*args, **kwargs)
        return hook

    @staticmethod
    def _prepare(original, kind, slot):
        @wraps(original)
        async def hook(*args, **kwargs):
            prepared = await original(*args, **kwargs)
            owner = slot.active()
            if owner is None:
                return prepared
            try:
                provider = args[0] if args else kwargs["self"]
                mode = owner.profiles._active(provider, kind)
                if kind == RESPONSES and mode in ("gpt", "general"):
                    extra = provider.provider_config.get("custom_extra_body") or {}
                    payload, history = prepared
                    if not isinstance(extra, dict) or type(payload) is not dict:
                        return prepared
                    key = _key(provider, payload, extra, owner) if mode == "gpt" else None
                    local = dict(payload) if "tools" in extra or "tools" in kwargs else _ResponsePayload(payload)
                    if key and "prompt_cache_key" not in kwargs:
                        owner.feature_used("cache_key", str(provider.provider_config.get("id") or ""))
                        local["prompt_cache_key"] = key
                    return local, history
                if kind == GOOGLE and mode in ("gemini", "general"):
                    source = args[2] if len(args) > 2 else kwargs.get("tools")
                    return _google(_google_output(prepared) if mode == "gemini" else prepared, source)
            except Exception:
                owner.marked["errors"] += 1
            return prepared
        return hook

    def install(self):
        for kind, (module, cls_name, name) in _HOOKS.items():
            try:
                src = import_module("astrbot.core.provider.sources." + module)
                cls = getattr(src, cls_name)
                fn = vars(cls)[name]
                slot = reuse([(cls, name)], self.owner)
                if slot:
                    self.hooks[kind] = (cls, name, fn, slot)
                    continue
                slot = Slot()
                if kind == CHAT:
                    if list(inspect.signature(fn).parameters)[:3] != ["self", "payloads", "extra_body"]:
                        continue
                    hook = self._chat(fn, slot)
                else:
                    if not inspect.iscoroutinefunction(fn):
                        continue
                    hook = self._prepare(fn, kind, slot)
                slot.attach(self.owner)
                try:
                    slot.bind(cls, name, fn, hook)
                except Exception:
                    slot.release(self.owner)
                    raise
                self.hooks[kind] = (cls, name, hook, slot)
            except Exception:
                continue  # 此适配器未安装或入口已变化，界面仅开放通用策略。

    def uninstall(self):
        for _, _, _, slot in self.hooks.values():
            slot.release(self.owner)
        self.hooks.clear()
