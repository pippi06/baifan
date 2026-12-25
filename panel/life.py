"""生活中心。查看本机日程和联系状态。仅在明确核对重新生成时请求模型。"""

import hmac
import json
import re
import secrets

from ..core import agenda, life, lunar, reach
from ..core import automation_hooks as jobs
from ..core.chat.round_settings import job_settings
from ..core.route_policy import permitted
from ..core.scoped import contact
from ..core.identity import ACCOUNT_ID as _UID, OPEN_ID
from ..core.util import now_local
from . import agenda as calendar_view
from .common import PanelError, redact
from .probe import known_session

_KEY = secrets.token_bytes(32)
_SIZE = 15
_ACTIONS = {
    "life_get": set(),
    "life_add": {"slot"},
    "life_delete": {"index"},
    "life_pin": {"index", "locked"},
    "life_regenerate": {"model_confirm"},
    "life_diary": {"note", "favorite"},
    "life_event_save": {"id", "event"},
    "life_event_remove": {"id"},
    "life_event_done": {"id"},
    "life_edit": {"index", "slot"},
    "life_reorder": {"order"},
    "life_switch": {"uid", "on"},
    "life_skip": {"uid", "skip"},
}
_LIMITS = {"doing": 30, "status": 8, "mood": 12, "detail": 60, "place": 24, "outfit": 36}


def _validate(data):
    action = data.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        raise PanelError("未知的生活中心操作。")
    fields = {"action", "session", "page", "q", "date"} | _ACTIONS[action]
    if action != "life_get":
        fields |= {"revision", "confirm"}
        if data.get("confirm") is not True:
            raise PanelError("请先核对本次更改。")
    if set(data) - fields:
        raise PanelError("本次请求含有不支持的字段。")
    page, q = data.get("page", 1), data.get("q", "")
    if type(page) is not int or not 1 <= page <= 1_000_000 or not isinstance(q, str) or len(q) > 64:
        raise PanelError("请检查页码或搜索词。")
    return action


def _revision(brain, day, row, book, policy, chat_active, *, focus, diary, events, token):
    # 独立核对日程和主动名单。管理员编辑日程时，后台恰好做了一次私聊检查不应导致冲突。
    def sign(value):
        raw = json.dumps([day, focus, brain.tz_hours, value], sort_keys=True).encode()
        return hmac.digest(_KEY, raw, "sha256")[:16].hex()

    return (sign(["day", dict(row) if row is not None else None, brain._life_stamp(), diary, token])
            + sign(["reach", book, policy, brain._reach_mark, brain.reach_on(), chat_active, events]))


def _timeline(row, now_min):
    slots = life.load_slots(row)
    current = life.split_slots(slots, now_min)[0] if now_min < 1440 else None
    index = -1
    moods, items = [], []
    for i, slot in enumerate(slots):
        if slot is current:
            index = i
        phase = "now" if slot is current else "past" if life.minutes(slot["end"]) <= now_min else "future"
        item = {k: redact(slot.get(k))[:n] for k, n in _LIMITS.items()}
        busy, asleep = slot.get("busy"), slot.get("asleep")
        item.update(start=slot["start"], end=slot["end"], busy=busy if type(busy) is bool else None,
                    asleep=asleep if type(asleep) is bool else None, sleeping=life.is_sleep(slot),
                    index=i, phase=phase, locked=slot.get("locked") is True)
        items.append(item)
        if phase != "future" and item["mood"] and (not moods or item["mood"] != moods[-1]["mood"]):
            moods.append(dict(time=item["start"], mood=item["mood"], reason=item["detail"] or item["doing"]))
    return dict(line=redact(row["line"]) if row else "", share=redact(row["share"]) if row else "",
                shared=bool(row and row["shared"]), slots=items, current=index, moods=moods)


def _edit(slots, now_min, data):
    i, changed = data.get("index"), data.get("slot")
    if type(i) is not int or not 0 <= i < len(slots) or not isinstance(changed, dict):
        raise PanelError("请选择要修改的时段。")
    if set(changed) - _LIMITS.keys() - {"busy", "asleep", "start", "end"}:
        raise PanelError("时段包含不支持的内容。")
    old = slots[i]
    if life.minutes(old["end"]) <= now_min:
        raise PanelError("这个时段已经结束。")
    if old.get("locked"):
        raise PanelError("请先解除时段锁定。")
    slot = dict(old, **changed)
    if "asleep" not in changed and slot.get("doing") != old.get("doing"):
        slot.pop("asleep", None)  # 活动换了，原来标的「在睡」不一定还对
    for k, n in _LIMITS.items():
        value = slot.get(k, "")
        if (not isinstance(value, str) or len(value.strip()) > n
                or re.search(r"[\x00-\x1f\x7f]", value) or redact(value) != value or "〔已隐藏〕" in value):
            raise PanelError("请检查文字长度，不要填写密钥、隐私或多行内容。")
        slot[k] = value.strip()
    if not slot["doing"] or (slot.get("busy") is not None and type(slot["busy"]) is not bool):
        raise PanelError("请填写活动并检查忙闲状态。")
    if slot.get("asleep") is None:
        slot.pop("asleep", None)
    elif type(slot["asleep"]) is not bool:
        raise PanelError("请检查⟨她⟩是否在睡。")
    for k in ("start", "end"):
        value = slot[k]
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) or life.minutes(value) < 0:
            raise PanelError("请填写正确的时间，例如 09:30。")
    start, end = life.minutes(slot["start"]), life.minutes(slot["end"])
    if end <= start or end <= now_min:
        raise PanelError("结束时间应晚于开始时间和现在。")
    if min(start, life.minutes(old["start"])) <= now_min and slot["start"] != old["start"]:
        raise PanelError("不能修改已经开始的时间，也不能把活动移到过去。")
    if ((i and life.minutes(slots[i - 1]["end"]) > start)
            or (i + 1 < len(slots) and end > life.minutes(slots[i + 1]["start"]))):
        raise PanelError("这个时段与前后的安排重叠。")
    slots[i] = slot


def _reorder(slots, now_min, order):
    future = [i for i, s in enumerate(slots) if life.minutes(s["start"]) > now_min and not s.get("locked")]
    if (len(future) < 2 or not isinstance(order, list) or len(order) != len(future)
            or not all(type(i) is int for i in order) or sorted(order) != future):
        raise PanelError("只可重排尚未开始的全部时段，不能重复或遗漏。")
    source = slots.copy()
    for i, j in zip(future, order):
        slots[i] = dict(source[j], start=source[i]["start"], end=source[i]["end"])


def _schedule(db, day, row, now_min, data):
    slots = life.load_slots(row)
    action, index = data["action"], data.get("index")
    if action == "life_add":
        if len(slots) >= 48:
            raise PanelError("每日最多手动安排 48 段。")
        slot = data.get("slot")
        if not isinstance(slot, dict) or not all(k in slot for k in ("start", "end", "doing")):
            raise PanelError("请填写活动起止时间及内容。")
        start = life.minutes(slot["start"])
        if start <= now_min:
            raise PanelError("请选择尚未开始的时段。")
        i = sum(life.minutes(s["start"]) < start for s in slots)
        slots.insert(i, {"start": slot["start"], "end": slot["end"]})
        _edit(slots, now_min, {**data, "index": i})
        slots[i]["locked"] = True
        message = "已添加并锁定，重新生成时保留。"
    elif action in ("life_pin", "life_delete"):
        if type(index) is not int or not 0 <= index < len(slots):
            raise PanelError("时段已变动，请刷新。")
        slot = slots[index]
        if life.minutes(slot["start"]) <= now_min:
            raise PanelError("只能操作未开始的时段。")
        if action == "life_delete":
            if slot.get("locked"):
                raise PanelError("请先解除时段锁定。")
            slots.pop(index)
            message = "已移除这段安排。"
        else:
            if type(data.get("locked")) is not bool:
                raise PanelError("请选择锁定状态。")
            slot["locked"] = data["locked"]
            message = "已锁定安排。" if slot["locked"] else "已解除锁定。"
    elif action == "life_edit":
        _edit(slots, now_min, data)
        message = "时段已保存。"
    else:
        _reorder(slots, now_min, data.get("order"))
        message = "已调整剩余安排，时间不变。"
    # 自动排程前先加了一段今天的安排，也要保留等待补齐的标记。
    if now_min == -1 or (row is None and action == "life_add"):
        if not slots:
            db._exec("DELETE FROM life_days WHERE day = ?", (day,))
            db._exec("DELETE FROM kv WHERE key = ?", (agenda.PENDING + day,))
            return message
        db.kv_set(agenda.PENDING + day, "1")
    # 修改不会重置已分享标记，不会发消息。
    db.life_put(day, json.dumps(slots, ensure_ascii=False), row["line"] if row else "", row["share"] if row else "")
    return message


def _toggle_reason(brain, policy, uid, chat_active):
    if OPEN_ID.fullmatch(uid):
        return "QQ 官方连接不支持主动投递。"
    if not chat_active:
        return "聊天模块已暂停"
    if not brain.reach_on():
        return "主动私聊或私聊总开关已关闭"
    if policy is None:
        return "分流名单暂不可用"
    if not permitted(policy, "people", uid):
        return "分流已关闭此人的私聊"
    if not known_session(brain.db, f"p:{uid}"):
        return "本机暂无此人的私聊记录"
    return ""


def _change_person(brain, policy, book, data, chat_active):
    uid = data.get("uid")
    if not isinstance(uid, str) or not _UID.fullmatch(uid) or not isinstance(book.get(uid), dict):
        raise PanelError("只能修改主动名单里已有的联系人。")
    entry = book[uid]
    if data["action"] == "life_switch":
        on = data.get("on")
        if type(on) is not bool:
            raise PanelError("请选择开启或关闭。")
        if on and (reason := _toggle_reason(brain, policy, uid, chat_active)):
            raise PanelError(reason)
        entry["on"] = on
        if not on:
            entry.pop("skip", None)
        else:   # 之前因为发不出去停掉的，管理员重新打开就再试
            states = reach.load(brain.db, reach.STATE_KEY)
            if isinstance(states.get(uid), dict) and states[uid].pop("fails", None):
                reach.save(brain.db, reach.STATE_KEY, states)
        message = "已允许主动联系，原冷却和未回次数保留。" if on else "已关闭对此人的主动联系。"
    else:
        skip = data.get("skip")
        if type(skip) is not bool:
            raise PanelError("请选择是否跳过。")
        if skip:
            if (not chat_active or not brain.reach_on() or entry.get("on") is not True
                    or not permitted(policy, "people", uid) or uid in brain._reaching):
                raise PanelError("当前不能安排跳过，请刷新后重试。")
            entry["skip"] = True
        else:
            entry.pop("skip", None)
        message = "下次检查将跳过此人，之后照常。" if skip else "已取消跳过。"
    reach.save(brain.db, reach.LIST_KEY, book)
    return message


def _contacts(brain, dt, row, policy, book, budget, data, available, chat_active, events):
    q = redact(data.get("q", "").strip())
    day, now = dt.date().isoformat(), dt.timestamp()
    states = reach.load(brain.db, reach.STATE_KEY)
    enabled = brain.reach_on() and chat_active
    rules = reach.plan(brain, row, dt)
    rules["events"] = agenda.due(events, day, rules["now_min"])
    quiet = str(brain.c("air", "quiet_hours", "") or "")
    gate = reach.gate(dt, quiet, life.load_slots(row) if brain.life_on() else [])[2]
    if not chat_active:
        gate = "聊天模块已暂停"
    elif not getattr(getattr(brain, "connection_scope", None), "is_onebot", True):
        gate = "QQ 官方连接不支持主动投递。"
        enabled = False
    elif not enabled:
        gate = "主动私聊或私聊总开关已关闭"
    elif policy is None:
        gate = "无法核对分流名单，已暂停主动联系"
    elif not gate and budget:
        gate = "今日预算已用完"
    if not available and not brain._umos_loaded:
        available = bool(brain.db._one(
            "SELECT 1 FROM kv WHERE key LIKE 'umo:%' AND instr(value, ':')>0 LIMIT 1"))
    if not gate and not available:
        gate = "还没有可用的私聊通道"
    people = []
    for uid, entry in book.items():
        if (not _UID.fullmatch(uid) or not isinstance(entry, dict)
                or type(entry.get("on")) is not bool):
            continue
        name = redact(entry.get("name"))[:60]
        if q.casefold() in f"{uid} {name}".casefold():
            people.append((not entry["on"], name, uid))
    people.sort()
    total = len(people)
    page = min(data.get("page", 1), max(1, (total + _SIZE - 1) // _SIZE))
    items = []
    for off, name, uid in people[(page - 1) * _SIZE:page * _SIZE]:
        allowed = chat_active and brain.private_allowed() and permitted(policy, "people", uid) is True
        st = states.get(uid) if allowed else None
        st = st if isinstance(st, dict) else {}
        sent, unanswered = float(st.get("last_sent") or 0), int(st.get("unanswered") or 0)
        human = brain.db.last_human_ts(uid) if allowed else 0
        count = int(st.get("count") or 0) if st.get("count_day") == day else 0
        skip = book[uid].get("skip") is True
        checking = allowed and uid in brain._reaching
        toggle = _toggle_reason(brain, policy, uid, chat_active) if off else ""
        stopped = ("未允许主动联系" if off else
                   "分流已关闭此人的私聊" if policy and not permitted(policy, "people", uid) else
                   "正在尝试发送" if checking else
                   "下次检查会跳过" if skip else gate)
        limits = contact(brain, uid, rules)
        if limits["max"] == 0 and not stopped:
            stopped = reach.OFF if rules["max"] == 0 else "此人的专属设置暂停了主动联系"
        if not stopped and brain.db.reach_stop(uid):
            from ..core.outbound import refused
            stopped = refused(brain, uid)
        result, reason, choices = reach.consider(uid, st, day, now, human, limits, stopped)
        last = getattr(brain, "_reach_checks", {}).get(uid, "") if allowed else ""
        for choice in choices:
            choice["reason"] = redact(choice["reason"])
        items.append(dict(
            uid=uid, name=name, on=not off, can_event=allowed and bool(human) and known_session(brain.db, "p:" + uid),
            last_sent=sent, last_human=human, unanswered=unanswered,
            count=count, max=limits["max"], cooldown=sent + limits["gap"] * 3600 * (2 if unanswered else 1)
            if sent else 0, greet_cooldown=sent + limits["greet_gap"] * 3600 if sent else 0,
            eligible=result is not None, reason=redact(reason), choices=choices, checking=checking,
            skip=skip, can_skip=skip or (enabled and allowed and not off and not checking),
            can_toggle=not toggle, toggle_reason=toggle,
            last_check=brain._reach_mark if last else 0, last_reason=redact(last),
        ))
    earliest = max(now, brain._reach_mark + reach.CHECK_SECONDS) if enabled and policy else 0
    return dict(enabled=enabled, next=earliest, reason=redact(gate), total=total, page=page,
                size=_SIZE, q=q, items=items)


async def _queue_view(brain, view):
    """2.4.0 候选队列开着时，联系人按队列口径显示：有效档位、今天几次、连续没回、暂停、他说过别找他、排队条数。
    2.3.2 的「此刻想聊的话题」评分和由头在队列里不起作用，不再给出。队列关着时什么都不加，页面与 2.3.2 相同。"""
    from ..core import behavior, reach_queue
    if not reach_queue.active(brain):
        return
    by = {}
    for row in await reach_queue.admin_targets(brain):
        if row["uid"]:
            by.setdefault(row["uid"], []).append(row)
    view["queue"] = True
    for item in view["items"]:
        mine = by.get(item["uid"]) or []
        umo = brain._private_umo(item["uid"])
        persona = behavior.persona_key(brain, umo) if umo else ""
        row = next((x for x in mine if x["persona"] == persona), mine[0] if mine else None)
        item["queue"] = None if row is None else {k: row[k] for k in (
            "level_label", "effective_label", "dropped", "cap", "today", "misses", "paused", "declined", "broken", "pending")}
        if row is not None and row["broken"]:   # 页面把这个标签接在最前面显示
            item["queue"]["effective_label"] = f"{row['broken']} · {row['effective_label']}"
        item["choices"] = []


@job_settings
async def life_center(brain, data, *, route_ready=True, chat_active=True):
    """与后台共用下一轮的实际设置。所有写入都需当前快照、明确确认和服务端复核。"""
    action = _validate(data)
    db = brain.db
    if brain.closed or db._closing:
        raise PanelError("白饭正在重载，请稍后再试。", "offline")
    budget = await brain.over_budget() if brain.reach_on() else False
    async with brain._reach_lock:
        dt = now_local(brain.tz_hours)
        day = dt.date().isoformat()
        focus = calendar_view.valid_day(day if data.get("date", "") == "" else data["date"], dt.date())
        selected = focus.isoformat()
        now_min = dt.hour * 60 + dt.minute if selected == day else (-1 if selected > day else 1440)
        planning = selected in brain._planning
        regen = action == "life_regenerate"
        writing_day = action in {"life_edit", "life_reorder", "life_add", "life_pin", "life_delete"}
        stamp = brain._life_stamp()
        if (writing_day or regen) and (planning or stamp is None or selected < day):
            raise PanelError("日程已过期、正在生成或生活功能已关闭。")
        if regen and (selected != day or not chat_active or data.get("model_confirm") is not True
                      or not jobs.allowed(brain, "life")):
            raise PanelError("请先核对日期、授权与日程任务状态。")
        if action == "life_diary" and selected > day:
            raise PanelError("未来的日子还不能写日记。")
        available = any(s.umo and ":" in s.umo for s in brain.sess.values())

        def run():
            with db.transaction():
                if brain.closed or db._closing:
                    raise PanelError("白饭正在重载，请稍后再试。", "offline")
                row = db.life_get(selected)
                policy = brain._read_policy(brain._route_path) if route_ready else None
                book = reach.load(db, reach.LIST_KEY)
                events = agenda.read(db)
                journal_key = agenda.JOURNAL + selected
                active = chat_active and brain.private_allowed()

                def revision():
                    return _revision(brain, day, row, book, policy, chat_active, focus=selected,
                                     diary=agenda.read(db, journal_key), events=events,
                                     token=db.kv_get("agenda:attempt", ""))

                message = ""
                if action != "life_get":
                    rev = data.get("revision")
                    section = slice(0, 32) if writing_day or regen or action == "life_diary" else slice(32, 64)
                    if (not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{64}", rev)
                            or not hmac.compare_digest(rev[section], revision()[section])):
                        raise PanelError("日程或主动名单已更新，请刷新后再试。", "conflict")
                    if (regen or writing_day) and stamp != brain._life_stamp():
                        raise PanelError("日程开关已变更，请刷新后再试。", "conflict")
                    if regen:
                        db.kv_set("agenda:attempt", secrets.token_hex(12))
                        return None
                    if writing_day:
                        message = _schedule(db, selected, row, now_min, data)
                        row = db.life_get(selected)
                    elif action.startswith("life_event_"):
                        message = calendar_view.change_event(data, events, db, policy, book, active,
                                                             dt.date(), brain.reach_on())
                    elif action == "life_diary":
                        message = calendar_view.diary(db, selected, data)
                    else:
                        message = _change_person(brain, policy, book, data, chat_active)
                        if action == "life_switch" and data["on"] is False:
                            agenda.revoke(db, {data["uid"]}, events)
                visible = calendar_view.view_events(events, db, policy, book, active, day)
                for item in visible:
                    if item["on"] and item["uid"] and reach.off(brain):
                        item["hold"] = reach.OFF
                date_label, festivals = lunar.labels(focus)
                timeline = _timeline(row, now_min)
                calendar = calendar_view.month_view(db, focus, dt, visible)
                journal = agenda.read(db, journal_key)
                favorites = [r["key"][-10:] for r in db._all(
                    "SELECT key FROM kv WHERE key LIKE 'agenda:journal:%' AND value LIKE ? ORDER BY key DESC LIMIT 90",
                    ('%"favorite": true%',))]
                result = dict(
                    revision=revision(), selected=selected, events=visible, calendar=calendar,
                    diary=dict(note=redact(journal.get("note", "")), favorite=bool(journal.get("favorite")),
                               auto=calendar_view.summary(timeline["slots"]), favorites=favorites),
                    now=dt.timestamp(), tz=brain.tz_hours, today=day,
                    enabled=brain.life_on(), planning=planning, lunar=date_label, festivals=festivals,
                    called_only=brain.cb("air", "called_only", False),
                    share_enabled=brain.life_on() and brain.cb("life", "share", False),
                    reach=_contacts(brain, dt, db.life_get(day), policy, book, budget, data, available,
                                    chat_active, events),
                    message=message, **timeline,
                )
                if writing_day and stamp != brain._life_stamp():
                    raise PanelError("日程开关已变更，请刷新后再试。", "conflict")
                return result

        if writing_day:
            brain._planning.add(selected)
        try:
            result = await db.run(run)
            if writing_day and selected == day and stamp == brain._life_stamp():
                i = result["current"]
                brain._life_sleeping = i >= 0 and life.is_sleep(result["slots"][i])
        finally:
            if writing_day:
                brain._planning.discard(selected)
        if result is not None:
            await _queue_view(brain, result["reach"])
    if regen:
        if stamp != brain._life_stamp() or not await brain.life_generate(dt.timestamp(), dt, day):
            raise PanelError("日程未更新，请检查预算、任务与模型状态。重试前先刷新核对。", "conflict")
        result = await life_center(brain, {"action": "life_get"}, chat_active=chat_active, route_ready=route_ready)
        result["message"] = "已重新安排，保留开始过的活动和锁定安排。"
    return result
