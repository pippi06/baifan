"""生活中心的月历、日记和私密跟进。只读取当前机器人档案。"""
import re
import secrets
from datetime import date, timedelta

from ..core import agenda, life, lunar
from ..core.identity import ACCOUNT_ID, OPEN_ID
from ..core.route_policy import permitted
from .common import PanelError, redact
from .probe import known_session


def valid_day(value, today, *, annual=False):
    try:
        if isinstance(value, str) and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            d = date.fromisoformat(value)
            if (1900 if annual else 2000) <= d.year <= 2099 and d <= today + timedelta(days=366 * 10):
                return d
    except ValueError:
        pass
    raise PanelError("请选择有效日期，最多提前十年安排。")


def plain(value, size, required=False):
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > size:
        raise PanelError(f"请检查文字，最长 {size} 字。")
    if re.search(r"[\x00-\x1f\x7f]", value) or "〔已隐藏〕" in value or redact(value) != value:
        raise PanelError("请填写单行内容，不能含凭据。")
    return value.strip()


def can_view(uid, db, policy, book, active):
    return bool(not uid or (
        active and uid in book and permitted(policy, "people", uid)
        and known_session(db, "p:" + uid)
    ))


def view_events(events, db, policy, book, active, today):
    out = []
    for key, v in events.items():
        uid = v["uid"]
        if not can_view(uid, db, policy, book, active):
            continue
        row = {k: v[k] for k in ("date", "time", "annual", "done", "uid", "on", "kind", "attempt")}
        row.update(id=key, title=redact(v["title"]), next=agenda.next_day(v, today),
                   contact=redact((book.get(uid) or {}).get("name") or uid),
                   hold="对方说过别主动找，到时不会私聊" if uid and v["on"] and db.reach_stop(uid) else "")
        out.append(row)
    return sorted(out, key=lambda e: (e["done"], e["next"] or "9999", e["time"]))


def change_event(data, events, db, policy, book, active, today, reach_on):
    key = data.get("id", "")
    if not isinstance(key, str) or key and key not in events:
        raise PanelError("事件已不存在，请刷新。")
    old = events.get(key, {})
    if old and not can_view(old["uid"], db, policy, book, active):
        raise PanelError("请先检查联系权限。")
    action = data["action"]
    if action == "life_event_save":
        fields = {"title", "date", "time", "kind", "uid", "annual", "on"}
        item = data.get("event")
        if not isinstance(item, dict) or item.keys() != fields:
            raise PanelError("请完整填写事件。")
        if not key and len(events) >= 200:
            raise PanelError("已达到 200 件，请先清理旧事件。")
        item = item.copy()
        item["title"] = plain(item["title"], 60, True)
        target = valid_day(item["date"], today, annual=item["annual"] is True)
        if target < today and not item["annual"]:
            raise PanelError("请把跟进安排在今天或以后。")
        if not isinstance(item["time"], str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", item["time"]):
            raise PanelError("请填写有效时间。")
        if item["kind"] not in ("跟进", "生日", "纪念日") or any(type(item[k]) is not bool for k in ("on", "annual")):
            raise PanelError("请核对类型和开关。")
        uid = item["uid"]
        if not isinstance(uid, str) or uid and (not ACCOUNT_ID.fullmatch(uid)
                                                or not can_view(uid, db, policy, book, active)):
            raise PanelError("请选择获准的联系人。")
        if old.get("uid") and uid != old["uid"]:
            raise PanelError("不能把已有私人事项改给他人，请新建。")
        if item["on"] and OPEN_ID.fullmatch(uid):
            raise PanelError("QQ 官方连接不支持主动投递。可关闭跟进后保存日历事项。")
        if item["on"] and (not uid or not reach_on or book[uid].get("on") is not True):
            raise PanelError("请先到主动私聊确认开启，并选择一个已获准的联系人。")
        item.update(token=secrets.token_hex(10), done=False, attempt=old.get("attempt", ""))
        events[key or secrets.token_hex(10)] = item
        message = ("已记下。对方说过别主动找，到时不会私聊，等说可以找了才发。" if item["on"] and db.reach_stop(uid)
                   else "已安排按条件跟进。" if item["on"] else "已记下，不会自动发送。")
    elif not old:
        raise PanelError("请选择一件事。")
    elif action == "life_event_done":
        old.update(on=False, done=True, token=secrets.token_hex(10))
        message = "已结束跟进。"
    else:
        del events[key]
        message = "已移除事件。"
    agenda.write(db, events)
    return message


def diary(db, day, data):
    favorite = data.get("favorite")
    if type(favorite) is not bool:
        raise PanelError("请核对收藏状态。")
    entry = dict(note=plain(data.get("note"), 500), favorite=favorite)
    agenda.write(db, entry, agenda.JOURNAL + day)
    return "已保存到本机日记，不会发布。"


def month_view(db, focus, today, events):
    first = focus.replace(day=1) - timedelta(days=focus.replace(day=1).weekday())
    start = min(focus - timedelta(days=29), first)
    end = first + timedelta(days=41)
    records = db._all("SELECT day,slots FROM life_days WHERE day BETWEEN ? AND ? ORDER BY day",
                      (start.isoformat(), end.isoformat()))
    slots = {r["day"]: life.load_slots(r) for r in records}
    days = []
    for i in range(42):
        d = first + timedelta(days=i)
        key = d.isoformat()
        rows = slots.get(key, [])
        dates = [e for e in events if not e["done"] and agenda.occurs(e, key)]
        dates.sort(key=lambda e: e["time"])
        awake = next((x for x in rows if not life.is_sleep(x)), rows[0] if rows else {})
        days.append(dict(day=key, count=len(rows), title=redact(awake.get("doing", ""))[:30],
                         tags=[e["kind"] for e in dates], festivals=lunar.labels(d)[1]))
    history = []
    for key, rows in slots.items():
        if not focus.isoformat() >= key >= (focus - timedelta(days=29)).isoformat() or key > today.date().isoformat():
            continue
        for r in rows:
            if not r.get("mood") or (key == today.date().isoformat() and r["start"] > today.strftime("%H:%M")):
                continue
            history.append(dict(day=key, time=r["start"], mood=redact(r["mood"])[:12],
                                note=redact(r.get("detail") or r["doing"])[:60]))
    return dict(days=days, history=history)


def summary(rows):
    bits = []
    for s in rows:
        if s["phase"] == "future" or life.is_sleep(s):
            continue
        part = s["start"] + " " + s["doing"]
        if s["place"]:
            part += "（" + s["place"] + "）"
        if s["mood"]:
            part += "，心情" + s["mood"]
        if s["detail"]:
            part += "。" + s["detail"]
        bits.append(part.rstrip("。"))
    return ("。".join(bits) + "。")[:500] if bits else ""
