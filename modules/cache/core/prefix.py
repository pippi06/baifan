"""在 AstrBot 的请求钩子中稳定工具次序，比较相邻请求可见的前缀。

此时尚未经过宿主的上下文压缩、提供商序列化或回退模型选择。
前缀相同仅表示有复用机会，实际读取量以模型回传的用量为准。
"""
import copy
import json
import re
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import blake2b

from astrbot.core.agent.tool import FunctionTool, ToolSet


SESSION_LIMIT = 128
HISTORY_LIMIT = 128
TOOL_LIMIT = 256
CHAR_LIMIT = 256 * 1024  # 每个部分的诊断预算，超过时放弃判断，原请求完整发送
_JSON = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")


@dataclass(frozen=True, slots=True)
class _Sample:
    system: bytes | None
    tools: bytes | None
    history: tuple[bytes, ...]
    count: int


def _tools(req, *, sort_tools=True):
    """只给本次请求换一个工具列表。保留工具实例、权限、参数顺序及处理函数。"""
    group = req.func_tool
    if group is None:
        return [], False
    if type(group) is not ToolSet or not isinstance(group.tools, list) or len(group.tools) > TOOL_LIMIT:
        return None, False
    tools = group.tools
    names, boundaries = set(), []
    for i, tool in enumerate(tools):
        if not isinstance(tool, FunctionTool):
            return None, False
        name = tool.name
        if type(name) is not str or not name or len(name) > 1024:
            return None, False
        folded = name.casefold()
        if folded in names:
            return None, False  # 不能改变同名或仅大小写不同的工具的派发优先级
        names.add(folded)
        # 关联工具、特殊声明和非标准名称保留原位置，两侧各自排序。
        if (not _NAME.fullmatch(name) or not vars(tool).keys() <= FunctionTool.__dataclass_fields__.keys()):
            boundaries.append(i)
    ordered = tools
    if sort_tools and len(tools) > 1:
        ordered = list(tools)
        start = 0
        for end in (*boundaries, len(tools)):
            if end - start > 1:
                ordered[start:end] = sorted(tools[start:end], key=lambda t: (t.name.casefold(), t.name))
            start = end + 1
    changed = any(a is not b for a, b in zip(tools, ordered))
    if changed:
        # 宿主可浅拷贝 ProviderRequest，原 ToolSet 可能还被其他请求引用。
        # 4.30.4 的 OpenAI 已排序，Anthropic 和 Google 仍使用列表次序。
        local = copy.copy(group)
        local.tools = ordered
        req.func_tool = local
    # 带额外字段的工具（转交给子代理的、其他插件自带类型的）看实际声明，额外字段不进声明就不影响缓存。
    special = {id(tools[i]) for i in boundaries}
    try:
        return [(t.name, t.description, t.parameters, t.active, *([_declared(t)] if id(t) in special else ()))
                for t in ordered], changed
    except Exception:
        return None, changed  # 声明拿不到就不比较，也不误判为稳定


def _declared(tool):
    """这个工具发给各家时的声明。只用来算指纹，不导出内容。"""
    group = ToolSet([tool])
    return [group.openai_schema(), group.anthropic_schema()]


def _check_size(value, budget, depth=0):
    """编码前先检查下限，避免为超长图片数据 URI 创建等大的临时字符串。"""
    if budget <= 0 or depth > 32:
        raise ValueError
    if isinstance(value, str):
        budget -= len(value)
    elif isinstance(value, (list, tuple)):
        for item in value:
            budget = _check_size(item, budget, depth + 1)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError
            budget = _check_size(item, budget - len(key) - 3, depth + 1)
    if budget <= 0:
        raise ValueError
    return budget - 1


def _compare(value, old):
    if value is None or old is None:
        return "unknown"
    return "same" if value == old else "changed"


def _history(previous, current):
    common = 0
    for a, b in zip(previous.history, current.history):
        if a != b:
            return "changed", common
        common += 1
    # 未摘要的部分不能猜测为相同，尤其是长会话和含大图的会话。
    if len(previous.history) != previous.count or len(current.history) != current.count:
        return "unknown", common
    if previous.count == current.count:
        return "same", common
    return ("extended" if previous.count < current.count else "changed"), common


class PrefixTracker:
    """每个实例维护独立的有界摘要。既不保存原文和身份，也不向面板传递摘要。"""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._recent = OrderedDict()

    def _digest(self, value, budget=CHAR_LIMIT):
        # 保留对象键顺序，避免把参数顺序变化误报为稳定。拒绝未知对象，不调用 repr。
        try:
            _check_size(value, budget)
            data = _JSON.encode(value)
            if len(data) > budget:
                return None, 0
            digest = blake2b(data.encode("utf-8"), key=self._key, digest_size=16)
        except (TypeError, ValueError, RecursionError):
            return None, 0
        return digest.digest(), budget - len(data)

    def _sample(self, req, schemas):
        system = req.system_prompt
        messages = req.contexts
        count = len(messages) if isinstance(messages, list) else -1
        history = []
        budget = CHAR_LIMIT
        if count > 0:
            for msg in messages[:HISTORY_LIMIT]:
                if not isinstance(msg, dict):
                    break
                fingerprint, budget = self._digest(msg, budget)
                if fingerprint is None:
                    break
                history.append(fingerprint)
        return _Sample(
            self._digest(system)[0] if isinstance(system, str) else None,
            self._digest(schemas)[0] if schemas is not None else None,
            tuple(history),
            count,
        )

    def capture(self, req, *, sort_tools=True):
        """同一次请求的两种诊断只采样一次。工具明文仅供本次同步调用，不写入事件。"""
        try:
            schemas, changed = _tools(req, sort_tools=sort_tools)
            return self._sample(req, schemas), schemas, changed
        except Exception:
            return _Sample(None, None, (), -1), None, False

    def observe(self, req, session: str, provider: str, model: str, *, sort_tools=True, captured=None) -> dict:
        """比较同会话、对话和模型的两轮快照。当前输入和临时记忆不属于历史。"""
        result = dict(state="unknown", system="unknown", tools="unknown", history="unknown",
                      common=0, count=0, sorted=False)
        try:
            if isinstance(getattr(req, "contexts", None), list):
                result["count"] = len(req.contexts)
            current, _, result["sorted"] = captured or self.capture(req, sort_tools=sort_tools)
            if not all(isinstance(s, str) and s.strip() for s in (session, provider, model)):
                return result
            model = getattr(req, "model", None) or model
            cid = getattr(getattr(req, "conversation", None), "cid", "")
            key, _ = self._digest([session, getattr(req, "session_id", "") or "", cid, provider, model])
            if key is None:
                return result
            previous = self._recent.get(key)
            self._recent[key] = current
            self._recent.move_to_end(key)
            if len(self._recent) > SESSION_LIMIT:
                self._recent.popitem(last=False)

            if previous is None:
                if current.system is not None:
                    result["system"] = "new"
                if current.tools is not None:
                    result["tools"] = "new"
                if len(current.history) == current.count:
                    result["history"] = "new"
            else:
                result["system"] = _compare(current.system, previous.system)
                result["tools"] = _compare(current.tools, previous.tools)
                result["history"], result["common"] = _history(previous, current)
            fields = ("system", "tools", "history")
            changes = [k for k in fields if result[k] == "changed"]
            if changes:
                result["state"] = changes[0] if len(changes) == 1 else "multiple"
            elif all(result[k] != "unknown" for k in fields):
                result["state"] = "new" if previous is None else "stable"
        except Exception:
            # 未识别的宿主或工具实现不应影响模型调用，也不记录可能带内容的异常。
            pass
        return result
