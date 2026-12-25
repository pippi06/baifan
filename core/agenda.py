"""本机日历。私人跟进事件只交给对应私聊，不进入公开日程。"""
from __future__ import annotations

import json
import secrets
from datetime import date

from . import life

EVENTS = "agenda:events"
JOURNAL = "agenda:journal:"
PENDING = "agenda:plan:"


def read(db, key=EVENTS):
    raw = db.kv_get(key, "") or "{}"
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise TypeError("日历数据损坏")
    if key == EVENTS:
        # 2.8.1 释放失败的候选时可能删除了此字段，面板按固定格式读取。
        for item in obj.values():
            if isinstance(item, dict):
                item.setdefault("attempt", "")
    return obj


def write(db, value, key=EVENTS):
    db.kv_set(key, json.dumps(value, ensure_ascii=False))


def revoke(db, uids, items=None):
    """关闭联系人时同时撤销逐项授权。之后重新开启联系人不会复活旧事项。"""
    if items is None:
        items = read(db)
    changed = False
    for item in items.values():
        if item["uid"] in uids and item["on"]:
            item.update(on=False, token=secrets.token_hex(10))
            changed = True
    if changed:
        write(db, items)


def occurs(item, day):
    if day == item["date"]:
        return True
    return item["annual"] and day > item["date"] and day[5:] == item["date"][5:]


def next_day(item, today):
    if item["date"] >= today:
        return item["date"]
    if item["annual"]:
        year = int(today[:4])
        for y in range(year, year + 9):
            try:
                day = date.fromisoformat(str(y) + item["date"][4:]).isoformat()
            except ValueError:  # 2/29 只在闰年出现
                continue
            if day >= today:
                return day
    return ""


def _retry(row, today):
    """退避记录随当次日历事项保存，切换队列或重载都不会绕过它。"""
    retry = row.get("retry")
    if not isinstance(retry, dict) or retry.get("day") != today or retry.get("token") != row.get("token"):
        return 0, 0
    count, minute = retry.get("count"), retry.get("minute")
    if type(count) is not int or not 1 <= count <= 3 or type(minute) is not int or minute < 0:
        return 3, 1440
    return count, minute


def release_unsubmitted(db, key, today, token):
    """没有提交模型请求时撤销本次领取，不重置此前的真实失败次数。"""
    with db.transaction():
        items = read(db)
        item = items.get(key)
        if not token or not item or item.get("attempt") != today or item.get("token") != token:
            return False
        item["attempt"] = ""
        write(db, items)
        return True


def retry_generation(db, key, today, token, minute, *, minimum=0):
    """只在确定没有进入消息发送时释放。返回下一次允许重试的本地分钟，无重试返回 0。"""
    with db.transaction():
        items = read(db)
        item = items.get(key)
        if (not token or not item or item.get("attempt") != today or item.get("token") != token
                or item.get("done") or not item.get("on")):
            return 0
        count = min(3, max(_retry(item, today)[0], minimum) + 1)
        when = minute + count * 60 if count < 3 else 1440
        item["retry"] = dict(day=today, token=token, count=count, minute=when)
        if when < 1440:
            item["attempt"] = ""
        write(db, items)
        return when if when < 1440 else 0


def due(events, today, minute):
    by_user = {}
    for key, row in sorted(events.items(), key=lambda v: v[1]["time"]):
        if (row["uid"] and row["on"] and occurs(row, today) and not row["done"]
                and row.get("attempt") != today and life.minutes(row["time"]) <= minute
                and _retry(row, today)[1] <= minute):
            by_user.setdefault(row["uid"], key)
    return by_user


def pending(db, uid, key, today, minute, *, claim=False, token=""):
    """在事务内领取一次。断连、重启或回执不明时都不会重复外发。"""
    with db.transaction():
        items = read(db)
        item = items.get(key)
        if (not item or item["uid"] != uid or item["done"] or not item["on"]
                or not occurs(item, today) or life.minutes(item["time"]) > minute):
            return None
        # 仅使用实际存在的对应私聊，不以群聊发言、群卡片或名单推测该会话。
        if not db._one("SELECT 1 FROM messages WHERE sid=? AND is_bot=0 AND uid=? LIMIT 1",
                       ("p:" + uid, uid)):
            return None
        if claim:
            if item.get("attempt") == today or _retry(item, today)[1] > minute:
                return None
            item["attempt"] = today
            write(db, items)
        elif not token or item["token"] != token or item.get("attempt") != today:
            return None
        return item


def hhmm(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def insert_fixed(slots, fixed, threshold=-1):
    """生成日程与手动活动相撞时，只截去冲突段，完整保留锁定内容和已开始的活动。"""
    out = list(fixed)
    for row in slots:
        start = max(life.minutes(row["start"]), threshold + 1)
        end = life.minutes(row["end"])
        if end <= start:
            continue
        intervals = [(start, end)]
        for held in out:
            left, right = life.minutes(held["start"]), life.minutes(held["end"])
            intervals = [(x, y) for a, b in intervals
                         for x, y in ((a, min(left, b)), (max(right, a), b)) if y > x]
        out.extend(dict(row, start=hhmm(a), end=hhmm(b)) for a, b in intervals)
    return sorted(out, key=lambda row: row["start"])


def daily_merge(db, day, proposed, threshold):
    row = db.life_get(day)
    existing = life.load_slots(row)
    if not existing:
        return proposed
    early = db.kv_get(PENDING + day, "") == "1"
    keep = [s for s in existing if early or s.get("locked") or life.minutes(s["start"]) <= threshold]
    if not keep:
        return proposed
    out = dict(proposed)
    out["slots"] = insert_fixed(proposed["slots"], keep, -1 if early else threshold)
    # 重排不把已被锁定内容挤掉的虚构分享发出去。
    out["line"] = "、".join(x["doing"] for x in out["slots"] if not life.is_sleep(x))[:60]
    out["share"] = ""
    return out
