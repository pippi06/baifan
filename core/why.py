"""「这条为什么这样回、为什么没回」的当场记录。

在做决定的地方把有限的原因码、规则来源和几个数字放到事件上，panel/traces.py 收进回复记录，重载即清空。
这里只认写死的码：消息正文、提示词、模型写的理由、没带上的记忆内容都进不来。记不成就空着，不影响聊天。
"""

from __future__ import annotations

import math
import time

from .chat.state import EXTRA_CHIME, EXTRA_POKED, EXTRA_QUOTE_TS, FOLLOW_REASON
from .metering import ROUND
from .usage import safe_id

EXTRA = "bf_why"

# ---------- 码表。页面按码写文字，新加的码两边都要有 ----------

YES = frozenset(("call", "name", "quote", "follow", "chime", "unanswered", "poke", "private", "bare", "other"))
NO = frozenset((
    "off", "group_off", "private_off", "roster", "roster_broken", "line", "line_broken", "line_refused",
    "called_only", "asleep", "later", "muted", "air_off", "busy", "hourly", "aside", "short", "cooldown", "filler",
    "will", "quiet", "closing", "bot", "bot_loop", "share", "streak", "topic", "repeated", "batch", "changed",
    "answered", "judge", "picture", "budget", "recalled", "queue", "poke_off", "poke_skip", "poke_fast", "poke_busy",
    "echo_skip", "tail", "fault", "unknown",
))
# 本来就不用回，或者已经用别的方式处理了的，不列进「没回」
SILENT = frozenset(("notice", "command", "receipt", "echo", "poke_back", "repush", "joined"))
SCOPES = frozenset(("global", "group", "self", "broken"))
HOWS = frozenset(("base", "rule", "temp"))
SLEEP = frozenset(("silent", "private", "called", "delay", "wake"))

# 读空气和智能决策写的原因 → 码。没列到的不猜。
AIR = {
    "插话已关闭": "air_off", "被闭嘴了": "muted", "上一句还没说完": "busy", "这小时说够了": "hourly",
    "别人在互相聊": "aside", "消息太短": "short", "刚说完，歇一会儿": "cooldown", "水词不接": "filler",
}
JUDGE = {
    "对方是机器人": "bot", "对方是机器人，已经回过几次": "bot_loop", "最近说得太多": "share",
    "连着几次没人接": "streak", "前几次没人接，这次先不说": "streak", "这段讨论已经插过几次": "topic",
    "群里刚问过相同的问题": "repeated", "刚判断过，没有新情况": "repeated", "并入后面的消息一起判断": "batch",
    "等的时候情况变了": "changed", "已经有人接话了": "answered",
}
# 每种「没回」归哪项设置管。来源按这一项查。
RULES = {
    "called_only": "air.called_only", "air_off": "air.enabled", "hourly": "air.max_per_hour",
    "cooldown": "air.cooldown", "will": "air.talkativeness", "quiet": "air.quiet_hours",
    "poke_off": "poke.enabled", "poke_skip": "poke.reply_prob", "echo_skip": "air.repeat_prob",
    "asleep": "life.sleep_mode", "later": "life.sleep_mode", "share": "decision.share_cap",
    "topic": "decision.topic_repeat", "judge": "decision.mode", "group_off": "basic.groups",
    "private_off": "basic.private_enabled", "off": "basic.enabled", "bot": "decision.bots", "bot_loop": "decision.bots",
}
CHIMES = ("聊到感兴趣的", "像是在跟我说话", "可能在接我的话", "沾到群里的梗", "冷场了来暖暖场", "群里正热闹",
          "随缘", "接着刚才的话聊", "等了一会儿没人接")

_BASE = {
    "群聊默认": "default", "普通私聊默认": "default", "管理员私聊默认": "default", "聊天默认": "default",
    "管理员私聊跟随普通私聊": "default", "限时或定时预设指定聊天默认线路": "preset", "跟随 AstrBot": "host",
    "临时分流": "temporary", "会话专属线路": "scope", "指定群聊": "group", "指定个人": "person",
    "智能升档 · 带图": "smart_image", "智能升档 · 长消息": "smart_long", "智能升档 · 关键词": "smart_word",
    "其他插件已选": "plugin", "其他插件改选": "plugin",
}
_SWAP = {
    "主线路冷却，备用接管": "cooling", "主线路未加载，备用接管": "unloaded", "主线路不可用，备用接管": "unfit",
    "主线路等待恢复，备用接管": "probing", "主线路未加载，跟随 AstrBot": "to_host", "预算降档": "budget",
    "低余额切换": "balance",
}
_BASES, _SWAPS = frozenset(_BASE.values()), frozenset(_SWAP.values())
ERRORS = frozenset(("鉴权失败", "提供商不存在", "余额不足", "请求限流", "请求超时", "临时故障", "内容被拒", "调用失败",
                    "流式响应未完成"))
WEBS = frozenset(("open", "blocked", "private", "budget", "unsure", "unset", "indirect", "local", "none", "looked",
                  "failed"))
HELD = {"private": frozenset(("chime", "aside", "setting", "roster")), "paused": frozenset(("rule",)),
        "elsewhere": frozenset(("rule",))}


# ---------- 记 ----------

def mark(event, part: str, **data) -> None:
    """往事件上记一项。同一项再记就盖掉，重试时以最后一次为准。"""
    try:
        box = event.get_extra(EXTRA)
        box = dict(box) if isinstance(box, dict) else {}
        box[part] = data
        event.set_extra(EXTRA, box)
    except Exception:
        pass


def origin(brain, gid: str, uid: str, key: str) -> dict:
    """这一项设置此刻由谁定的：scope 是全局、本群还是本人，how 是平时、定时还是限时，until 是到几点。

    先后和 scoped.lookup 一样。算出来的值和这一轮快照对不上（中途改过、刚好到点）就不写来源。"""
    try:
        from ..panel.scopes import _format_until, _presets, _rule_ends
        from ..preset_clock import _clock, _windows
        from . import scoped
        from .chat.round_settings import current_settings

        section, _, field = key.partition(".")
        value = (brain.config.get(section) or {}).get(field)
        found = dict(key=key, scope="global", how="base", until="")
        live = key in scoped.NEXT_KEYS or key in scoped.MODELS
        if live:
            store = scoped.attach(brain)
            if store is not None and store.error:
                return dict(key=key, scope="broken", how="base", until="")
            items = store.state["items"] if store is not None else {}
            layers = [("global", _presets(brain))]
            if gid:
                layers.append(("group", items.get(scoped.target(gid, ""))))
            if uid:
                layers.append(("self", items.get(scoped.target(gid, uid))))
            now, tz = int(time.time()), scoped.offset(brain)
            clock = _clock(tz, now)
            for scope, row in layers:
                if not row:
                    continue
                if key in row.get("values", {}):
                    value, found = row["values"][key], dict(key=key, scope=scope, how="base", until="")
                for start, end, rule in _windows(row["rules"], row["temporary"], clock, 86400):
                    if start == clock[0] and key in rule["values"]:
                        value = rule["values"][key]
                        found = dict(key=key, scope=scope, how="temp" if rule is row["temporary"] else "rule",
                                     until=_format_until(rule.get("until", end), tz, now))
                        break
            if key == "air.called_only" and found["how"] != "base":
                # 几段规则首尾相接时按整段算到几点
                found["until"] = _rule_ends(brain, scoped.target(gid, uid), items, now).get(key, "")
            snapshot = current_settings(brain)
            if snapshot is not None and key in scoped.NEXT_KEYS:
                used = snapshot.get(section, field, None)
                if used is not None and value is not None and used != value and str(used) != str(value):
                    return dict(key=key)
        return found
    except Exception:
        return dict(key=key)


def refuse(brain, event, code: str, *, gid: str = "", uid: str = "", **data) -> dict:
    """没回这一条的记录：码、归哪项设置管、当时的来源。"""
    out = dict(origin(brain, gid, uid, RULES[code]), code=code) if code in RULES else dict(code=code)
    out.update(data)
    return out


def route(event, router, plan: dict) -> None:
    """模型真正要用之前记一次：本来该用哪条、为什么是它，选路时有没有换掉。"""
    try:
        reason = str(plan.get("reason") or "").removeprefix("临时分流不可用 · ")
        base = ""
        for step in (*(plan.get("steps") or ()), reason):
            # 预设指定的默认线路，后面跟着的「群聊默认」说的是同一条
            if (code := _BASE.get(step)) and not (base == "preset" and code == "default"):
                base = code
        swap, wanted = _SWAP.get(reason, ""), str(plan.get("configured") or "")
        error = ""
        if swap in ("cooling", "probing"):
            error = str((router.health.stats.get(wanted) or {}).get("error") or "")
        data = dict(base=base, swap=swap, error=error, wanted=wanted, used=str(plan.get("provider") or ""))
        if base == "scope":
            data.update(origin(router.owner.brain, str(event.get_group_id() or ""), str(event.get_sender_id() or ""), "chat.model"))
        mark(event, "route", **data)
    except Exception:
        pass


def persona(brain, event, settings, level, serious: bool, careful: bool, gid: str, uid: str) -> None:
    """本轮真正用的性格。工坊文案的名字和版本由 ReplySettings.persona_from 给，读不到就空着。"""
    try:
        from .chat.personality import _BOOK
        label = lambda x: _BOOK["labels"].get(x, x)
        data = dict(origin(brain, gid, uid, "context.personality"), serious=bool(serious), careful=bool(careful))
        if settings is not None and settings.persona:
            bound = _bound(brain, gid, uid, settings.persona, serious)
            if bound and bound["level"]:
                data.update(bound["at"], kind="tier", name=f"{label(bound['level'])} · 强度 {bound['strength']}", version=0, source="")
            else:
                name, version, source = getattr(settings, "persona_from", ()) or ("", 0, "")
                data.update(bound["at"] if bound else {}, kind="studio", name=name, version=version, source=source)
        else:
            level = str(level or "沿用原人设")
            data.update(kind="host" if level == "沿用原人设" else "tier", name=label(level), version=0, source="")
        mark(event, "persona", **data)
    except Exception:
        pass


def _bound(brain, gid: str, uid: str, text: str, serious) -> dict | None:
    """这一轮用的是不是按范围绑的性格。是的话 at 写绑在哪：绑定不存在会话设置里，origin 查不到，
    不写对的话「改性格」会把人带去改全局。中途改过、文案对不上就不认。"""
    from . import scope_persona as sp, scoped
    from ..panel.scopes import _format_until
    bound = sp.current(brain, gid, uid)
    if not bound or text not in (sp.render(bound, serious, follow) for follow in (True, False)):
        return None
    until = bound["until"]
    group = bound["scope"].startswith("g:") and bound["scope"].count(":") == 1
    return dict(bound, at=dict(scope="group" if group else "self", how="temp" if until else "base",
                               until=_format_until(until, scoped.offset(brain), int(time.time())) if until else ""))


# ---------- 收 ----------

def _num(value):
    return round(value, 2) if type(value) in (int, float) and math.isfinite(value) and abs(value) < 1e9 else None


def _pick(value, allowed):
    return value if type(value) is str and value in allowed else ""


def _source(data) -> dict:
    """来源只留码和设置名。设置名要在白名单里，时刻只认 12:34 或 12-31 12:34 这种写法。"""
    from ..live_settings import _REGISTRY
    until = data.get("until")
    ok = type(until) is str and len(until) <= 11 and all(c in "0123456789:- " for c in until)
    key = data.get("key")
    return dict(key=key if type(key) is str and (key in _REGISTRY or key in ("chat.model", "chat.fallback")) else "",
                scope=_pick(data.get("scope"), SCOPES), how=_pick(data.get("how"), HOWS), until=until if ok else "")


def _short(text, limit=24) -> str:
    """性格的名字和来源。只在单行、不像密钥时显示。"""
    from ..panel.common import redact
    return redact(text)[:limit] if type(text) is str and text.isprintable() else ""


def refusal(data) -> dict | None:
    """没回的那一条。"""
    if not isinstance(data, dict) or (code := data.get("code")) not in NO | SILENT:
        return None
    out = dict(_source(data), code=code)
    for key in ("will", "bar", "factor", "minutes"):
        if (value := _num(data.get(key))) is not None:
            out[key] = value
    for key, allowed in (("mode", SLEEP), ("entry", ("off", "default"))):
        if value := _pick(data.get(key), allowed):
            out[key] = value
    for key in ("backup", "reacted"):  # 决策模型没用上，按本地规则定的；没说话但贴了个表情
        if data.get(key) is True:
            out[key] = True
    return out


def _go(event, gid, box) -> dict:
    """这一轮是怎么开始的。只看事件上的标记，和回复记录里的「触发」同一口径。"""
    chime = event.get_extra(EXTRA_CHIME)
    if event.get_extra(EXTRA_POKED):
        code = "poke"
    elif event.get_extra("bf_bare_call"):
        code = "bare"
    elif not gid:
        code = "private"
    elif chime:
        code = {"引用了我的话": "quote", "有人提到我": "name", FOLLOW_REASON: "follow",
                "这个问题没人理": "unanswered"}.get(chime, "chime")
    elif event.get_extra(EXTRA_QUOTE_TS):
        code = "quote"
    else:
        code = "call" if event.is_at_or_wake_command else "other"
    out = dict(code=code)
    data = box.get("go")
    if isinstance(data, dict) and data.get("code") == code:
        out.update(_source(data))
        for key in ("will", "bar"):
            if (value := _num(data.get(key))) is not None:
                out[key] = value
        if data.get("model") is True:
            out["model"] = True
        out["reason"] = _pick(chime, CHIMES)
    late = event.get_extra("bf_life_late")
    if type(late) is int and 0 < late < 10000:
        out["late"] = late
    if event.get_extra("bf_life_woken"):
        out["woken"] = True
    return out


def _memory(event, box) -> dict | None:
    data = box.get("memory")
    if not isinstance(data, dict):
        return None
    held = [dict(kind=kind, n=n, code=code) for kind, n, code in data.get("held") or ()
            if code in HELD.get(kind, ()) and type(n) is int and 0 < n < 10**6]
    refs = event.get_extra("bf_memory_refs")
    used = refs[3] if isinstance(refs, tuple) and len(refs) == 4 and isinstance(refs[3], dict) else None
    budget = event.get_extra("bf_budget")
    cut = ((budget or {}).get("dropped") or {}).get("memory") if isinstance(budget, dict) else None
    return dict(on=data.get("on") is True, held=held, cut=cut if type(cut) is int and cut > 0 else 0,
                used=None if used is None else {k: used[k] for k in ("speaker", "mentioned", "group", "style", "life")
                                                if type(used.get(k)) is int and used[k] > 0})


def collect(event, gid) -> dict:
    """请求发出前收一次。哪一块没记到就是 None，页面写「没记到」。"""
    box = event.get_extra(EXTRA)
    box = box if isinstance(box, dict) else {}
    out = dict(go=_go(event, gid, box), route=None, persona=None, memory=_memory(event, box), web=None, sent=None,
               error="")
    if isinstance(data := box.get("route"), dict):
        out["route"] = dict(_source(data), base=_pick(data.get("base"), _BASES), swap=_pick(data.get("swap"), _SWAPS),
                            error=_pick(data.get("error"), ERRORS), wanted=safe_id(data.get("wanted")),
                            used=safe_id(data.get("used")), hops=[])
    if isinstance(data := box.get("persona"), dict):
        version = data.get("version")
        out["persona"] = dict(_source(data), kind=_pick(data.get("kind"), ("host", "tier", "studio")),
                              name=_short(data.get("name")), source=_short(data.get("source"), 40),
                              version=version if type(version) is int and 0 < version < 2**53 else 0,
                              serious=data.get("serious") is True, careful=data.get("careful") is True)
    if isinstance(data := box.get("web"), dict):
        out["web"] = dict(code=_pick(data.get("code"), WEBS), did=False)
    return out


def looked(event, row: dict) -> None:
    """模型回话以后补上到底搜没搜：白饭预查、官方联网、她自己调的搜索工具都算。"""
    web = (row.get("why") or {}).get("web")
    if not web:
        return
    search = row.get("search") or {}
    media = (event.get_extra(ROUND) or {}).get("media_stats") or {}
    web["did"] = bool(search.get("called") or search.get("status") == "hit" or media.get("searches")
                      or event.get_extra("bf_search_function"))


def trail(turn) -> dict:
    """这一轮换过几次线路、最后错在哪。发请求的地方边走边记，回复记录拿着同一份。"""
    return turn.setdefault("trail", dict(hops=[], error="", tools=None))


def error(data) -> str:
    return _pick(data.get("error"), ERRORS)


def hop(turn, prior, pid, error) -> None:
    hops = trail(turn)["hops"]
    if len(hops) < 6:
        hops.append(dict(wanted=safe_id(prior), used=safe_id(pid), error=_pick(error, ERRORS)))
