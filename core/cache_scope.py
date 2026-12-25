"""将缓存优化限制在白饭明确接管的提供商调用期间，不覆盖同进程的普通请求。"""
import re
from contextlib import contextmanager
from contextvars import ContextVar
from weakref import WeakSet, ref

_CURRENT = ContextVar("baifan_cache_owner", default=None)
# 断点超过上限时，报错多半说「最多 4 个」，不带「不支持、无效」这类字眼。
_TOO_MANY = re.compile(r"too many|at most|maximum|exceed|up to|more than|limit|最多|超过|上限", re.I)


class Slot:
    """每组宿主入口只保留一层调度。插件重载时新旧实例复用它，无强引用。"""

    version = 1

    def __init__(self):
        self.owners = WeakSet()
        self.current = _CURRENT
        self.bindings = []

    def attach(self, owner):
        self.owners.add(owner)
        # 热重载期间模块可能被整体替换。复用旧包装器自己的 ContextVar。
        if not hasattr(owner, "_cache_contexts"):
            owner._cache_contexts = set()
        if not hasattr(owner, "_cache_slots"):
            owner._cache_slots = WeakSet()
        owner._cache_slots.add(self)
        owner._cache_contexts.add(self.current)

    def active(self):
        get = self.current.get()
        owner = get() if get else None
        if owner is not None and owner in self.owners:
            return owner
        return None

    def bind(self, target, name, original, wrapper):
        if vars(target).get(name) is not original:
            raise ValueError("宿主入口已变更")
        wrapper._baifan_dispatch = self
        setattr(target, name, wrapper)
        self.bindings.append((target, name, original, wrapper))

    def release(self, owner):
        self.owners.discard(owner)
        # 原生、计量和多种提供商可能共用一个 ContextVar。只有该实例
        # 在这一组上下文中的最后一个钩子卸下时才停止绑定。
        slots = getattr(owner, "_cache_slots", None)
        if slots is not None:
            slots.discard(self)
            if not any(slot.current is self.current for slot in slots):
                owner._cache_contexts.discard(self.current)
        if self.owners:
            return False
        for target, name, original, wrapper in self.bindings:
            if vars(target).get(name) is wrapper:
                setattr(target, name, original)
        return True


def reuse(targets, owner):
    """只复用自己完整安装的钩子。第三方 wraps 可能复制属性，不能凭属性直接解包。"""
    current = [vars(target).get(name) for target, name in targets]
    slots = [getattr(fn, "_baifan_dispatch", None) for fn in current]
    if all(slot is None for slot in slots):
        if any(hasattr(fn, "_baifan_profile") or hasattr(fn, "_baifan_meter") for fn in current):
            raise ValueError("仍有旧版缓存包装，请先重载")
        return None
    slot = slots[0]
    if (getattr(slot, "version", None) != 1 or not all(s is slot for s in slots)
            or len(slot.bindings) != len(targets)
            or not all(t is target and n == name and wrapper is fn
                       for (t, n, _, wrapper), (target, name), fn in zip(slot.bindings, targets, current))):
        raise ValueError("第三方已接管此入口")
    slot.attach(owner)
    return slot


@contextmanager
def cache_scope(owner):
    tokens = []
    try:
        for var in getattr(owner, "_cache_contexts", ()):
            tokens.append((var, var.set(ref(owner))))
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


async def cache_call(brain, coro):
    gateway = getattr(brain, "llm", brain)
    cache = getattr(getattr(gateway, "cache_observer", None), "__self__", None)
    with cache_scope(cache):
        return await coro

def active():
    """本次调用是不是白饭发起的、归哪个缓存模块管。"""
    current = _CURRENT.get()
    return current() if current else None


# 逐样回退里确认惹事的那一样 → 缓存模块里的专项名。
_RETREAT = {"marks": "gpt_marks", "long": "gpt_ttl", "break": "gpt_breakpoints", "key": "cache_key", "claude": "claude_cache"}


def commit_retreat(name, pid) -> None:
    owner = active()
    if owner is not None and name in _RETREAT:
        owner.pause_feature(_RETREAT[name], pid)


def responses_refused(provider, sent, error) -> bool:
    """接口不认白饭加的缓存字段时，停用对应的一项并让调用方原样重发，这一轮照常有回复。"""
    current = _CURRENT.get()
    owner = current() if current else None
    if owner is None or not isinstance(sent, dict):
        return False
    try:
        from ..modules.cache.core.openai_input import BASE_MARKS, count_marks, marked_as
        # 限流、超时、余额和内容审核都不是参数问题，交回宿主处理，绝不多发一次。
        if getattr(error, "status_code", None) not in (None, 400, 422):
            return False
        from .web_native import _REFUSED
        many = count_marks(sent) > BASE_MARKS
        if not (_REFUSED.search(str(error or "")) or many and _TOO_MANY.search(str(error or ""))):
            return False
        marked, long = marked_as(sent)
        if not marked:
            return False
        pid = str((getattr(provider, "provider_config", None) or {}).get("id") or "")
        return owner.refuse(pid, error, long=long, many=many)
    except Exception:
        return False


def responses_wrote(provider, sent, fresh, response) -> None:
    """回包后核对新的一段写进缓存没有。只看用量数字，出错不影响回复。"""
    current = _CURRENT.get()
    owner = current() if current else None
    if owner is None or not fresh:
        return
    try:
        from ..modules.cache.core.openai_input import wrote
        from .usage import parse_usage
        wrote(owner, provider, sent, fresh, parse_usage(response))
    except Exception:
        return


def responses_payload(provider, payload):
    """只在本次白饭请求范围内调用。旧宿主、卸载后及第三方请求走原值。"""
    current = _CURRENT.get()
    owner = current() if current else None
    if owner is None:
        return payload
    try:
        if not owner.profiles.ready(provider, "openai_responses"):
            return payload
        from ..modules.cache.core.openai_input import prepare
        return prepare(owner, provider, payload)
    except Exception:
        return payload
