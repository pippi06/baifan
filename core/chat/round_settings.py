"""把同一次回复的设置绑定到事件，跨宿主钩子或协程切换仍使用同一份。

只保留登记过的本轮字段、私聊提醒状态及管理员明确启用的口吻文案。名单、权限、模块状态和密钥都不进入快照。
ContextVar 只负责把本轮信息带进 split_lines 等无 event 参数的辅助函数。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from weakref import ref

from ...live_settings import NEXT_FIELDS, NEXT_ITEMS
from .. import myself

_EVENT_KEY = "baifan_reply_settings"
_CURRENT = ContextVar("baifan_reply_settings", default=None)


@dataclass(frozen=True, slots=True, repr=False)
class ReplySettings:
    owner: ref
    gid: str | None
    uid: str | None
    values: tuple
    persona: str = ""
    # 这一轮用的工坊文案（名字, 版本号, 来源文字）。没用工坊文案时是空的。只给回复记录看，不进提示词。
    persona_from: tuple = ()
    continuity: bool = True
    tone: str = ""
    album: str = ""
    # 同一时刻的群级取值（群内成员另有覆盖时才有）。系统规则按它生成，同群共用一份提示词前缀。
    shared: object = None
    reduction: tuple = ()  # 仅在本轮自动节流时记录原值和原因

    @classmethod
    def capture(cls, brain, gid=None, uid=None):
        cfg = getattr(brain, "config", None)
        # 定时与临时预设只在本轮开始时取一次。中途到期不拆分同一轮对话。
        overlay = {}
        if getattr(brain, "_preset_store", None) is not None:
            from ...panel.presets import overrides
            overlay = overrides(brain)
        from ..scoped import lookup, offset, tone_hints
        from .. import scope_persona
        scoped = lookup(brain, gid, uid)
        if scoped:
            overlay = {**overlay, **scoped}
        values = []
        reduction = ()
        finance = getattr(brain, "finance", None)
        for (section, field), cast in NEXT_ITEMS:
            group = cfg.get(section) if isinstance(cfg, dict) else None
            value = group.get(field) if isinstance(group, dict) else None
            value = overlay.get(section + "." + field, value)
            # 保留 ci/cf/cb 的读取语义。缺失或无法转换时，使用各调用点的默认值。
            if value is not None:
                try:
                    value = cast(value)
                except (ValueError, TypeError, OverflowError):
                    value = None
            if (section == "context" and field == "budget_tokens" and value and (gid or uid)
                    and getattr(finance, "throttling", False)):
                plan = finance.adjust_context(value, group=gid or "", user=uid or "")
                if plan["tokens"] < value:
                    reduction = (value, plan["reason"])
                    value = plan["tokens"]
            values.append(value)
        # 稿件与正式文案分离。只固定本轮文案，不带入用户的编辑记录或整个配置。
        store = getattr(brain, "_persona_store", None)
        snapshot = cls(ref(brain), gid, uid, tuple(values), reduction=reduction, tone=tone_hints(scoped), album=scoped.get("sticker.album", ""), continuity=getattr(store, "continuity", True))
        if gid and uid:
            # 与本轮快照同时固定，之后改了设置也不影响这一轮的系统规则。
            base = cls.capture(brain, gid, "")
            if base.values != snapshot.values or base.album != snapshot.album:
                snapshot = replace(snapshot, shared=base)
        serious = snapshot.get("context", "serious_mode", True)
        follow = snapshot.get("context", "follow_persona", True)
        if bound := scope_persona.current(brain, gid or "", uid or ""):
            # 只给内置档位调了强度的不算工坊文案，不报名字。
            source = () if bound["level"] else (bound["name"], bound["version"], scope_persona.origin(bound, offset(brain)))
            return replace(snapshot, persona=scope_persona.render(bound, serious, follow), persona_from=source)
        if not store or not store.compiled or "context.personality" in overlay:
            return snapshot
        persona = store.current(snapshot.get("context", "personality", "沿用原人设"), serious, follow)
        if not persona:
            return snapshot
        active = store.state["active"]
        return replace(snapshot, persona=persona, persona_from=(active["name"], active["version"], "全局"))

    def get(self, section, key, default):
        value = self.values[NEXT_FIELDS.index((section, key))]
        return default if value is None else value


def scope_album(lib, gid):
    current = _CURRENT.get()
    if current and getattr(current.owner(), "stickers", None) is lib and current.gid == gid:
        return current.album
    return ""


def current_settings(brain):
    current = _CURRENT.get()
    return current if current is not None and current.owner() is brain else None


@contextmanager
def use_settings(settings):
    token = _CURRENT.set(settings)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def message_settings(fn):
    """首次处理先固定设置。消息合并以承载最终回复的事件为准，重试也复用它。"""
    @wraps(fn)
    async def wrapped(self, event, *args, **kwargs):
        current = event.get_extra(_EVENT_KEY)
        if not isinstance(current, ReplySettings) or current.owner() is not self:
            current = ReplySettings.capture(self, str(event.get_group_id() or ""),
                                            str(event.get_sender_id() or ""))
            event.set_extra(_EVENT_KEY, current)
        with use_settings(current):
            return await fn(self, event, *args, **kwargs)
    return wrapped


def job_settings(fn):
    """每次后台工作开始时重新取值，不能继承触发任务的聊天设置。"""
    @wraps(fn)
    async def wrapped(self, *args, **kwargs):
        myself.speak_as(None)
        with use_settings(ReplySettings.capture(self)):
            return await fn(self, *args, **kwargs)
    return wrapped
