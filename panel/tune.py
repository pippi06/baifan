"""从一条回复出发，只调这个群（或群里这个人、这段私聊）的她怎么说话。

看现状、核对改动、保存、撤销都在这里。改动落在两份文件：长度、玩梗、插话这些写进会话规则（core/scoped.py），
性格文案和强度写成绑定快照（core/scope_persona.py）。两份一起成，一起退。这里不调用模型，试聊仍走 laboratory.py。
"""

import secrets
import time
from copy import deepcopy
from hashlib import sha256

from ..core import recall, scope_persona as sp, scoped as sc
from ..core.chat.language import OWN_NOISE, VOICE_TAG
from ..core.chat.personality import _BOOK, preference_for
from ..preset_clock import deadline, resolve
from . import personas
from .common import PanelError, redact
from .configuration import _FIELDS as _SETTINGS, _KEY, _get
from .laboratory import _mask, _permitted
from .scopes import _format_until, _resolve, _rule_ends

_ACTIONS = {
    "tune_open": {"row", "sid", "uid"}, "tune_preview": {"target", "plan", "minutes", "uid"},
    "tune_save": {"token", "confirm"}, "tune_list": {"target"},
    "tune_undo": {"id", "confirm", "partial", "revision"},
}
_LEVEL, _TALK, _SERIOUS, _FOLLOW = sp.LEVEL, "air.talkativeness", "context.serious_mode", "context.follow_persona"
_NAMES = {_LEVEL: "性格", "tone.length": "回复长度", "tone.banter": "玩梗", "tone.warmth": "亲近程度",
          _TALK: "主动插话", _SERIOUS: "遇到正事", _FOLLOW: "原人设"}
_OTHERS = {"chat.model": "聊天模型", "chat.fallback": "备用模型", "paint.limit": "每日画图上限",
           "sticker.album": "指定表情图库", "reach.cap": "每日主动联系上限", "reach.gap": "主动联系至少间隔"}
_HOLD = 300  # 核对页最多放五分钟
_GONE = "这条记录已经不在了，可能重载过。你可以自己写一句来试。"
_STALE = "设置刚刚变过，请重新核对一遍。"


def _require(ok, message="请核对要调整的内容。", code="invalid"):
    if not ok:
        raise PanelError(message, code)


def _label(level):
    return _BOOK["labels"].get(level, level)


def _persona_text(snap):
    if snap["level"]:
        return f"{_label(snap['level'])} · 强度 {snap['strength']}"
    return f"「{redact(snap['name'])}」第 {snap['version']} 版 · 强度 {snap['strength']}"


def _text(key, value):
    if key == _LEVEL:
        return _label(value)
    if key == _TALK:
        return f"{value:g} 倍"
    if key == _SERIOUS:
        return "收起玩笑，正经回答" if value else "照样用平时的口吻"
    if key == _FOLLOW:
        return "口吻贴着原人设" if value else "口吻以选的性格为准"
    if key == "air.called_only":
        return "只在被叫时回" if value else "没人叫也会接话"
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    return "没有特别要求" if value is None else redact(str(value))


def _name(key):
    return (_NAMES.get(key) or _OTHERS.get(key) or (_SETTINGS[key]["name"] if key in _SETTINGS else key))


def _parts(target):
    return ("", target[2:]) if target.startswith("p:") else tuple((target[2:] + ":").split(":")[:2])


def _person(brain, uid):
    name = redact(str(getattr(brain, "names", {}).get(uid) or ""))[:48]
    return f"{name}（{uid}）" if name and name != uid else uid


def _title(brain, target):
    gid, uid = _parts(target)
    if not gid:
        return "和 " + _person(brain, uid) + " 的私聊"
    name = redact(str(getattr(brain, "_gnames", {}).get(gid) or ""))[:48]
    return "群 " + (f"{name}（{gid}）" if name else gid) + ("里的 " + _person(brain, uid) if uid else "")


def _where(target):
    return "本人" if target.startswith("p:") or target.count(":") == 2 else "本群"


def _stores(brain):
    scopes, store = sc.attach(brain), sp.attach(brain)
    _require(scopes is not None and store is not None, "暂时读不到会话设置。", "unavailable")
    return scopes, store


def _revision(brain):
    scopes, store = _stores(brain)
    return sha256((scopes.raw or b"") + b"\0" + (store.raw or b"")).hexdigest()[:32]


# ---------- 现在是什么样 ----------

def _source(target, text, until):
    """把会话规则页的来源说法换成主人看得懂的：全局、本群、本人，后面带上限时到几点。"""
    head, _, tail = text.partition(" · ")
    if head == "无专属设置":
        return ""
    head = {"所在群": "本群", "本范围": _where(target)}.get(head, head)
    if not tail:
        return head
    until = f"到 {until}" if until else ""
    return f"{head} · " + (("限时" + until) if tail == "临时" else "，".join(x for x in (tail, until) if x))


def _keys(target):
    gid, uid = _parts(target)
    return list(sc.keys(gid, uid))


def _now(brain, target, items, binds, now):
    """这个范围此刻生效的样子，每项带来源。items 和 binds 可以是还没保存的那份。"""
    point = _resolve(brain, target, items, now)
    ends = _rule_ends(brain, target, items, now)
    offset, facets = sc.offset(brain), {}
    for key, name in _NAMES.items():
        if key not in point["values"]:
            continue  # 私聊没有主动插话
        value = point["values"][key]
        facets[key] = dict(key=key, name=name, value=value, text=_text(key, value),
                           source=_source(target, point["sources"][key], ends.get(key, "")))
    persona = facets[_LEVEL]
    scope, snap = sp.choose(items, binds, _keys(target), offset, now)
    if snap:
        until = snap.get("until", 0)
        persona.update(text=_persona_text(snap), strength=snap["strength"], profile=snap["id"], version=snap["version"],
                       source=_where(scope) + (" · 限时到 " + _format_until(until, offset, now) if until else ""))
    elif point["sources"][_LEVEL] == "全局":
        # 只有没被任何预设或会话规则改过档位时，全局工坊文案才算数。
        store = personas.attach(brain)
        if store and not store.error and store.current(persona["value"], facets[_SERIOUS]["value"], facets[_FOLLOW]["value"]):
            live = store.state["active"]
            persona.update(text=_persona_text(dict(live, level="")), strength=live["strength"], profile=live["id"],
                           version=live["version"])
    return facets


def _sourced(fact):
    return fact["text"] + (f"（{fact['source']}）" if fact["source"] else "")


def _line(facets, called_only):
    """一句话说清她现在什么样。没设过的不提。"""
    out = [facets[_LEVEL]["text"]]
    out += [f"{facets[k]['name']}{facets[k]['value']}" for k in sc.TONES if facets[k]["value"]]
    if _TALK in facets:
        out.append("只在被叫时回" if called_only else "主动插话 " + facets[_TALK]["text"] if facets[_TALK]["value"] else "没人叫就不插话")
    return "，".join(out)


def bindings(brain, target, now=None):
    """会话规则页用：这个范围绑着哪份、是不是正在用、没在用是为什么。"""
    now = int(time.time()) if now is None else now
    store = sp.attach(brain)
    scopes = sc.attach(brain)
    if store is None or scopes is None:
        return dict(error="", now=None, slots=[])
    items, binds, offset = scopes.state["items"], store.state["items"], sc.offset(brain)
    item, slots = items.get(target) or sc.empty(), binds.get(target) or sp.empty()
    used = sp.choose(items, binds, _keys(target), offset, now)
    rows = []
    for slot in reversed(sp.SLOTS):
        snap = slots[slot]
        if not snap or slot == "temporary" and snap["until"] <= now:
            continue
        why = ""
        if used != (target, snap):
            why = ("已暂停：绑定之后，这里的性格档位又改过，现在按后来改的说话。" if sp.paused(slot, snap, item, now)
                   else "现在被限时或定时的设置盖着，过了那段时间才用它。")
        rows.append(dict(slot=slot, text=_persona_text(snap), active=not why, why=why,
                         until=_format_until(snap["until"], offset, now) if slot == "temporary" else ""))
    fact = _now(brain, target, items, binds, now)[_LEVEL]
    return dict(error=store.error, now=dict(text=fact["text"], source=fact["source"], bound=used[1] is not None), slots=rows)


def bound_keys(brain, now=None):
    """单独绑过性格的范围。只绑了性格、没设别的，也要在会话规则页找得到。"""
    store, now = sp.attach(brain), time.time() if now is None else now
    return [k for k, row in store.state["items"].items()
            if row["regular"] or row["temporary"] and row["temporary"]["until"] > now] if store else []


# ---------- 从回复打开 ----------

def _said(panel, rows, uid):
    """库里取回的原文按聊天时同一套规则筛：撤回的、被忘掉的不给，再脱敏。"""
    brain = panel.brain
    rows = [r for r in rows if r and r["text"] != recall.TEXT and not recall.recalled(brain, r["id"])]
    texts = [OWN_NOISE.sub("", str(r["text"]).replace(VOICE_TAG, "")).strip() for r in brain._visible_history(rows, uid)]
    text = "\n".join(t for t in texts if t)
    return _mask(brain, text, getattr(panel.owner, "config", None)).strip()[:300]


def _open(panel, data):
    brain, now = panel.brain, int(time.time())
    row, sid, uid = None, data.get("sid", ""), data.get("uid", "")
    _require(type(sid) is str and type(uid) is str)
    if data.get("row") is not None:
        _require(type(data["row"]) is int)
        record = panel.traces._rows.get(data["row"])
        row = record["row"] if record else None
        # 重载后编号从头数。页面上的旧编号可能对上别的回复，对不上人就当它没了。
        if row and (sid and row["sid"] != sid or uid and row["uid"] != uid):
            row = None
        _require(row or sid, _GONE, "conflict")
        if row:
            sid, uid = row["sid"], row["uid"]
    group = sid.startswith("g:")
    _require(sc.valid_target(sid) and sid.count(":") == 1 and (not uid or sc.valid_target("p:" + uid)), "请先选一个群或一段私聊。")
    if not group:
        uid = sid[2:]
    target = sid + ":" + uid if group and uid else sid
    allowed = _permitted(panel, {"sid": sid, "scope": "group" if group else "private"})

    text = reply = ""
    note = reply_note = ""
    if data.get("row") is not None and not row:
        note = _GONE
    elif row and not allowed:
        note = "这个会话现在没放行，不显示聊天内容。你可以自己写一句来试。"
    elif row:
        ids = [i for i in (row.get("msg_ids") or ()) if type(i) is int][:20]
        found = [brain.db.get_message(i) for i in ids]
        text = _said(panel, [m for m in found if m and m["sid"] == sid and m["uid"] == uid and not m["is_bot"]], uid)
        if not text:
            note = "取不到对方的原话，可能已撤回、已忘掉，或者是一张图。自己写一句也能试。"
        sent = brain.db.get_message(row["bot_id"]) if type(row.get("bot_id")) is int else None
        if sent and sent["sid"] == sid and sent["is_bot"]:
            reply = _said(panel, [sent], uid)
        if not reply:
            reply_note = "⟨她⟩这句没有留下记录，或者已经忘掉了。" if row["outcome"] == "已发送" else f"这一轮的结果是「{row['outcome']}」。"
    reason = row["reason"] if row else ""
    mode = "direct"
    if group and row:
        mode = ("mention" if reason == "有人提到我" else
                "direct" if reason in ("群里 @ 机器人", "@ 或唤醒词", "引用了我的话", "戳一戳") else "chime")

    scopes, store = _stores(brain)
    items, binds = scopes.state["items"], store.state["items"]
    facets = _now(brain, target, items, binds, now)
    called_only = bool(_resolve(brain, target, items, now)["values"].get("air.called_only"))
    targets = [dict(target=sid, name=_title(brain, sid), hint="别的群和私聊不变" if group else "群聊和别人的私聊不变")]
    if group and uid:
        targets.append(dict(target=target, name="只对 " + _person(brain, uid), hint="只在这个群里，别人不变"))
    name = redact(str((row or {}).get("name") or getattr(brain, "names", {}).get(uid) or uid))[:32]
    return dict(
        scene=dict(sid=sid, uid=uid, scope="group" if group else "private", mode=mode, name=name, text=text, note=note),
        reply=dict(text=reply, note=reply_note, why=reason), title=_title(brain, sid),
        now=list(facets.values()), line=_line(facets, called_only), called_only=called_only,
        targets=targets, tones={k: v[1] for k, v in sc.TONES.items()}, profiles=_profiles(brain),
        writable=panel._writable() and not scopes.error and not store.error, blocked=scopes.error or store.error,
    )


def _profiles(brain):
    store = personas.attach(brain)
    if not store or store.error:
        return []
    return [dict(id=f"{r['id']}:{r['version']}", name=redact(r["name"]), version=r["version"], strength=r["strength"],
                 text=redact(r["text"])[:80]) for r in store.state["items"]]


# ---------- 把方案变成改动 ----------

def _snap(brain, plan, strength):
    """按工坊里选定的那一版抄一份。之后工坊怎么改都不影响这份。"""
    store = personas._store(brain)
    key, _, version = plan["profile"].partition(":")
    row = personas._select(store.state["items"], key)
    if version and version != str(row["version"]):
        _require(version.isdecimal() and len(version) < 16, "请重新选择性格。")
        row = personas._history(row, int(version))
    return dict(id=key, version=row["version"], level="", strength=strength or row["strength"],
                **{k: deepcopy(row[k]) for k in ("name", "text", "scenes")})


def _level_snap(level, strength):
    return dict(id="", version=0, level=level, name=_label(level)[:24], text="", scenes={}, strength=strength)


def _plan(plan, target):
    _require(type(plan) is dict and plan.keys() <= {
        "level", "profile", "serious", "follow", "strength", "talk", "tones", "preset", "provider", "unbind"})
    level, profile, strength = plan.get("level", ""), plan.get("profile", ""), plan.get("strength", 0)
    _require(type(level) is str and (not level or level in _BOOK["preferences"]) and type(profile) is str and len(profile) <= 48
             and not (level and profile), "性格档位和工坊文案只能选一种。")
    _require(type(strength) is int and 0 <= strength <= 5, "强度可选 1 到 5 档。")
    changes = {}
    for key, path in (("serious", _SERIOUS), ("follow", _FOLLOW)):
        if plan.get(key) is not None:
            changes[path] = plan[key]
    tones = plan.get("tones") or {}
    _require(type(tones) is dict and tones.keys() <= sc.TONES.keys())
    changes.update(tones)
    if plan.get("talk") not in (None, ""):
        _require(not target.startswith("p:"), "私聊没有主动插话，不用调这项。")
        changes[_TALK] = plan["talk"]
    if changes:
        sc._validate_values(target, changes)
    return level, profile, strength, changes


def _settled(brain, target, items, key):
    """不算任何限时、定时，这一项平时是多少。"""
    value = _get(brain.config, key) if key in sc.NEXT_KEYS else None
    for scope in _keys(target):
        value = (items.get(scope) or sc.empty())["values"].get(key, value)
    return value


def _build(panel, target, plan, minutes, now, uid=""):
    """算出保存后的两份内容和给人核对的说明。只算不存，核对和保存各算一遍，对得上才写。"""
    brain = panel.brain
    scopes, store = _stores(brain)
    items, binds = scopes.state["items"], store.state["items"]
    offset = sc.offset(brain)
    item0, slots0 = items.get(target) or sc.empty(), binds.get(target) or sp.empty()
    item, slots = deepcopy(item0), deepcopy(slots0)
    facts = _now(brain, target, items, binds, now)
    warn, tips, rows = [], [], []
    row = lambda key, before, after: rows.append({"key": key, "name": _NAMES[key], "from": before, "to": after})
    was = lambda key: _sourced(facts[key])
    until = 0

    if plan.get("unbind"):
        slot = plan["unbind"]
        _require(plan.keys() == {"unbind"} and slot in sp.SLOTS and slots[slot], "这里已经没有绑定的性格了。", "conflict")
        old, slots[slot] = slots[slot], None
    else:
        try:
            until = deadline(minutes, offset, now) if minutes else 0
        except ValueError as exc:
            raise PanelError(str(exc)) from None
        level, profile, strength, changes = _plan(plan, target)
        fact = facts[_LEVEL]
        snap = None
        if profile:
            snap = _snap(brain, plan, strength)
        elif strength:
            base = level or ("" if fact.get("profile") else fact["value"])
            if base:
                _require(preference_for(base), "「沿用原人设」没有附加口吻，强度没东西可调。先选一份性格。")
                level, snap = base, _level_snap(base, strength)
            else:
                # 现在用的就是工坊文案，照抄正在用的那一版，只换强度。
                _, live = sp.choose(items, binds, _keys(target), offset, now)
                live = live or personas.attach(brain).state["active"]
                snap = dict({k: deepcopy(live[k]) for k in ("id", "version", "name", "text", "scenes")}, level="", strength=strength)
        same = lambda key, value: facts[key]["value"] == value and (until or _settled(brain, target, items, key) == value)
        changes = {k: v for k, v in changes.items() if not same(k, v)}
        if level and not snap and same(_LEVEL, level) and not fact.get("profile") and not fact.get("strength"):
            level = ""
        if snap and _persona_text(snap) == fact["text"] and fact["source"] == _where(target) and not until and (
                not snap["id"] or slots["regular"] and all(slots["regular"][k] == snap[k] for k in snap)):
            snap, level = None, ""
        if level or snap:
            row(_LEVEL, was(_LEVEL), _persona_text(snap) if snap else _label(level))
        for key in _NAMES:
            if key in changes:
                row(key, was(key), _text(key, changes[key]))
        if level:
            changes[_LEVEL] = level
        _require(rows, "和现在一样，没有要改的。")
        if until:
            if changes:
                old = item["temporary"]
                if old and old["until"] > now:
                    warn.append("这里原来有一份临时设置（" + "，".join(f"{_name(k)} {_text(k, v)}" for k, v in old["values"].items())
                                + f"，到 {_format_until(old['until'], offset, now)}），会被这次的换掉，到期后也不会回来。")
                item["temporary"] = {"values": changes, "until": until, "name": "临时"}
            if snap:
                slots["temporary"] = dict(snap, anchor=item["values"].get(_LEVEL, ""), mark=sp.live_level(item, now), until=until)
            elif level:
                slots["temporary"] = None
        else:
            item["values"].update(changes)
            if snap:
                slots["regular"] = dict(snap, anchor=item["values"].get(_LEVEL, ""))
            elif level:
                slots["regular"] = None
            covered = [k for k in dict.fromkeys(r["key"] for r in rows) if k in _covering(item, slots, offset, now, bool(snap))]
            if covered:
                warn.append("、".join(_NAMES[k] for k in covered) + "这会儿被限时或定时的设置盖着，过了那段时间才看得出变化。")
        if snap and snap["id"]:
            tips.append("绑的是现在这一版。以后在人格工坊改它，这里不会跟着变。")
        if snap or level:
            tips.append("只管⟨她⟩回话的口吻。没人叫时⟨她⟩主动发的话，还是原来人设的口吻。")
        if _TALK in changes:
            point = _resolve(brain, target, {**items, target: item}, now)["values"]
            if point.get("air.called_only"):
                warn.append("这里现在只在被叫时回，调插话要等这条限制解除才有用。")
            elif not _get(brain.config, "air.enabled"):
                warn.append("主动插话的总开关关着，调这项暂时没有效果。")
        skipped = [n for k, n in (("provider", "试聊模型"), ("preset", "整套预设")) if plan.get(k)]
        if skipped:
            tips.append("、".join(skipped) + "只用来试，不会存到这里。")

    after = {**items, target: item}, {**binds, target: slots}
    if plan.get("unbind"):
        row(_LEVEL, _persona_text(old), _sourced(_now(brain, target, *after, now)[_LEVEL]))
    if target.count(":") == 1 and target.startswith("g:"):
        warn += _exceptions(brain, target, items, binds, {r["key"] for r in rows}, now, uid)
    restore = ""
    if until:
        later = _now(brain, target, *after, until)
        restore = _format_until(until, offset, now) + " 自动恢复成：" + "，".join(f"{later[r['key']]['name']} {later[r['key']]['text']}" for r in rows)
    return dict(item=item, slots=slots, item0=item0, slots0=slots0, rows=rows, warn=warn, tips=tips, until=until, restore=restore)


def _covering(item, slots, offset, now, snap):
    """这个范围自己的限时、定时此刻盖着哪些项。"""
    temp = item["temporary"]
    live = set(resolve(item["rules"], temp, offset, now))
    bound = slots["temporary"]
    if bound and bound["until"] > now and not sp.paused("temporary", bound, item, now):
        live.add(_LEVEL)
    return live


def _exceptions(brain, target, items, binds, keys, now, uid=""):
    """群里改了，对单独设过同一项的人不生效，得说在前面。眼前这条回复的人排第一个。"""
    names = []
    for key in sorted({k for k in (*items, *binds) if k.startswith(target + ":")}, key=lambda k: (k != f"{target}:{uid}", k)):
        item, slots = items.get(key) or sc.empty(), binds.get(key) or sp.empty()
        own = set(item["values"]) | set(resolve(item["rules"], item["temporary"], sc.offset(brain), now))
        if slots["regular"] or slots["temporary"] and slots["temporary"]["until"] > now:
            own.add(_LEVEL)
        if hit := keys & own:
            names.append(_person(brain, key.split(":")[2]) + "（" + "、".join(_NAMES[k] for k in _NAMES if k in hit) + "）")
    if not names:
        return []
    more = f" 等 {len(names)} 人" if len(names) > 3 else ""
    return ["、".join(names[:3]) + more + "另外单独设过，群里改了对 TA 不生效。"]


def _who(brain, target):
    gid, uid = _parts(target)
    if not gid:
        return "只影响" + _title(brain, target) + "。群聊和别人的私聊都不变。"
    if uid:
        return f"只影响{_person(brain, uid)}在这个群里跟⟨她⟩说话。群里别人、别的群、两人的私聊都不变。"
    return "只影响" + _title(brain, target) + "。别的群和私聊都不变。"


def _view(build, brain, target):
    return dict(target=target, title=_title(brain, target), who=_who(brain, target),
                **{k: build[k] for k in ("rows", "warn", "tips", "until", "restore")})


def _preview(panel, data):
    brain, now = panel.brain, int(time.time())
    target, minutes, plan = data.get("target"), data.get("minutes", 0), data.get("plan")
    _require(sc.valid_target(target), "请先选好应用到哪里。")
    _require(type(plan) is dict and (minutes == "midnight" or type(minutes) is int and 0 <= minutes <= 10080), "时长请填 1 到 10080 分钟。")
    scopes, store = _stores(brain)
    _require(not (scopes.error or store.error), scopes.error or store.error, "unavailable")
    _require(panel._writable(), "现在是只读，不能保存。", "unavailable")
    uid = data.get("uid", "")
    _require(type(uid) is str)
    build = _build(panel, target, plan, minutes, now, uid)
    sc.validate_item(target, build["item"])
    token = secrets.token_hex(16)
    panel._tune_preview = dict(token=token, expires=now + _HOLD, target=target, plan=deepcopy(plan), minutes=minutes, uid=uid,
                               revision=_revision(brain), rows=build["rows"], warn=build["warn"])
    return dict(token=token, expires=now + _HOLD, **_view(build, brain, target))


def _diff(build):
    """这次动了哪几项。撤销时只看这些，不碰别的。"""
    out = []
    for where, slot in (("bind", "regular"), ("bind_temp", "temporary")):
        if build["slots0"][slot] != build["slots"][slot]:
            out.append(dict(where=where, key="", before=build["slots0"][slot], after=build["slots"][slot]))
    before, after = build["item0"], build["item"]
    for key in sorted(before["values"].keys() | after["values"].keys()):
        if before["values"].get(key) != after["values"].get(key):
            out.append(dict(where="values", key=key, before=before["values"].get(key), after=after["values"].get(key)))
    if before["temporary"] != after["temporary"]:
        out.append(dict(where="temporary", key="", before=before["temporary"], after=after["temporary"]))
    return deepcopy(out)


def _fields(diff):
    keys = set()
    for row in diff:
        if row["where"] == "values":
            keys.add(row["key"])
        elif row["where"] == "temporary":
            keys.update(k for side in ("before", "after") if row[side] for k in row[side]["values"])
    return keys


def _entry(target, kind, diff, now, of=""):
    return dict(id=secrets.token_hex(12), ts=now, target=target, kind=kind, of=of, undone=0, kept=0, items=diff)


def _save(panel, data):
    brain, now = panel.brain, int(time.time())
    held = getattr(panel, "_tune_preview", None)
    _require(data.get("confirm") is True and type(data.get("token")) is str and held and held["token"] == data["token"]
             and now < held["expires"], "核对页已经过期，请重新核对。", "conflict")
    _require(panel._writable(), "现在是只读，不能保存。", "unavailable")
    _require(held["revision"] == _revision(brain), _STALE, "conflict")
    target = held["target"]
    # 截止时间从点下确认算起。等待期间定时规则可能刚好切换，说法变了就重新给他看。
    build = _build(panel, target, held["plan"], held["minutes"], now, held["uid"])
    _require(build["rows"] == held["rows"] and build["warn"] == held["warn"], _STALE, "conflict")
    diff = _diff(build)
    _require(diff, "和现在一样，没有要改的。")
    entry = _entry(target, "unbind" if held["plan"].get("unbind") else "tune", diff, now)
    panel._tune_preview = None
    sp.commit_pair(brain, target, build["item"], build["slots"], entry, "临时" if build["until"] else "常规", _fields(diff),
                   _get(panel.owner.config, _KEY))
    done = "已解除" if entry["kind"] == "unbind" else "已改好"
    until = f"{_format_until(build['until'], sc.offset(brain), now)} 自动恢复。" if build["until"] else ""
    return dict(id=entry["id"], revision=_revision(brain), restore=build["restore"], message=f"{done}，下一句开始生效。{until}")


# ---------- 最近的调整和撤销 ----------

def _state_of(row, item, slots, now):
    """这一项现在还是不是当时改成的样子。"""
    where, after = row["where"], row["after"]
    if where in ("temporary", "bind_temp") and after and after["until"] <= now:
        return "expired"
    cur = item["values"].get(row["key"]) if where == "values" else item["temporary"] if where == "temporary" \
        else slots["regular" if where == "bind" else "temporary"]
    if where in ("temporary", "bind_temp") and cur and cur["until"] <= now:
        cur = None
    # 旧值自己也到期了，等于没有。
    before = row["before"]
    if where in ("temporary", "bind_temp") and before and before["until"] <= now:
        before = None
    return "on" if cur == after else "back" if cur == before else "changed"


def _item_rows(row, target, offset, now, state):
    """一项改动写成人看的「从什么到什么」。"""
    def show(value):
        if row["where"] == "values":
            return "没单独设" if value is None else _text(row["key"], value)
        if value is None:
            return "没单独设"
        text = _persona_text(value) if row["where"].startswith("bind") else "，".join(
            f"{_name(k)} {_text(k, v)}" for k, v in value["values"].items())
        return text + (f"（限时到 {_format_until(value['until'], offset, now)}）" if "until" in value else "")

    name = {"values": _name(row["key"]) if row["key"] else "", "temporary": "临时设置"}.get(row["where"], "性格")
    return {"name": name, "from": show(row["before"]), "to": show(row["after"]), "state": state}


def _event(brain, row, now):
    scopes, store = _stores(brain)
    offset = sc.offset(brain)
    item = scopes.state["items"].get(row["target"]) or sc.empty()
    slots = store.state["items"].get(row["target"]) or sp.empty()
    states = [_state_of(x, item, slots, now) for x in row["items"]]
    live = [s for s in states if s != "expired"]
    if row["kind"] == "undo":
        status = "撤销记录"
    elif row["undone"]:
        status = "撤了一部分" if row["kept"] else "已撤销"
    elif not live:
        status = "到期了，已自动恢复"
    elif "on" in live:
        status = "后来又改过一部分" if "changed" in live else "还在用"
    elif "changed" not in live:
        status = "已经改回去了"
    else:
        status = "后来又改过"
    return dict(id=row["id"], ts=row["ts"], target=row["target"], title=_title(brain, row["target"]), kind=row["kind"], of=row["of"],
                status=status, can=row["kind"] != "undo" and not row["undone"] and "on" in live,
                rows=[_item_rows(x, row["target"], offset, now, s) for x, s in zip(row["items"], states)])


def _list(panel, data):
    brain, now = panel.brain, int(time.time())
    target = data.get("target", "")
    _require(target == "" or sc.valid_target(target))
    scopes, store = _stores(brain)
    return dict(items=[_event(brain, r, now) for r in store.state["log"] if not target or r["target"] == target],
                revision=_revision(brain), writable=panel._writable() and not scopes.error and not store.error,
                blocked=scopes.error or store.error, keep=sp.KEEP)


def _undo(panel, data):
    brain, now = panel.brain, int(time.time())
    scopes, store = _stores(brain)
    row = next((r for r in store.state["log"] if r["id"] == data.get("id")), None)
    _require(row, "这条记录已经不在了，只留最近 30 次。", "conflict")
    view = _event(brain, row, now)
    if data.get("confirm") is not True:
        return dict(event=view, revision=_revision(brain))
    _require(panel._writable(), "现在是只读，不能保存。", "unavailable")
    _require(data.get("revision") == _revision(brain), _STALE, "conflict")
    _require(view["can"], "这次调整" + ("已经撤过了。" if row["undone"] else "没有可撤的了：" + view["status"] + "。"), "conflict")
    kept = [x["name"] for x in view["rows"] if x["state"] == "changed"]
    _require(not kept or data.get("partial") is True, "、".join(kept) + "后来又改过，撤销不会动它。要只撤其余的，请确认一下。", "partial")
    target = row["target"]
    item = deepcopy(scopes.state["items"].get(target) or sc.empty())
    slots = deepcopy(store.state["items"].get(target) or sp.empty())
    diff = []
    for x, shown in zip(row["items"], view["rows"]):
        if shown["state"] != "on":
            continue
        where, before = x["where"], deepcopy(x["before"])
        if where in ("temporary", "bind_temp") and before and before["until"] <= now:
            before = None
        if where == "values":
            item["values"].pop(x["key"], None) if before is None else item["values"].update({x["key"]: before})
        elif where == "temporary":
            item["temporary"] = before
        else:
            slots["regular" if where == "bind" else "temporary"] = before
        diff.append(dict(where=where, key=x["key"], before=deepcopy(x["after"]), after=before))
    sc.validate_item(target, item)
    sp.commit_pair(brain, target, item, slots, _entry(target, "undo", diff, now, row["id"]), "撤销", _fields(diff),
                   _get(panel.owner.config, _KEY), undone=(row["id"], len(kept)))
    return dict(message="已撤销，恢复到调整前。" if not kept else "其余的撤了，" + "、".join(kept) + "保持后来改的。",
                revision=_revision(brain))


def handle(panel, data):
    action = data.get("action")
    _require(action in _ACTIONS and data.keys() <= _ACTIONS[action] | {"action", "session"}, "请刷新页面后再试。")
    if panel is None or getattr(panel, "brain", None) is None or getattr(panel.brain, "closed", False):
        raise PanelError("白饭正在重载，请稍后刷新。", "offline")
    scopes, store = _stores(panel.brain)
    run = {"tune_open": _open, "tune_preview": _preview, "tune_save": _save, "tune_list": _list, "tune_undo": _undo}[action]
    try:
        with scopes.lock, store.lock:
            return run(panel, data)
    except (TypeError, KeyError, IndexError, OverflowError, ValueError, AttributeError, RecursionError):
        raise PanelError("请求内容不完整，请刷新页面后再试。") from None
