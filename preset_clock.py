"""白饭预设的时间规则。只读传入的时刻和设置，预览与聊天共用同一套区间。"""

import math
import re
from datetime import datetime, timedelta, timezone


_DAY = 24 * 3600
_HHMM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def valid_period(days, start, end):
    """按起始日选择星期，周一为 1。不接受相同起止时间、重复星期或宽松时间格式。"""
    return (
        type(days) is list and 1 <= len(days) <= 7
        and all(type(d) is int and 1 <= d <= 7 for d in days)
        and len(set(days)) == len(days)
        and all(type(t) is str and _HHMM.fullmatch(t) is not None for t in (start, end))
        and start != end
    )


def _clock(offset, now):
    if type(offset) is not int or not -24 < offset < 24 or type(now) not in (int, float):
        raise ValueError("请核对白饭时区和当前时间。")
    try:
        stamp = math.floor(now)
        local = datetime.fromtimestamp(stamp, timezone(timedelta(hours=offset)))
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("当前时间超出范围。") from exc
    midnight = stamp - local.hour * 3600 - local.minute * 60 - local.second
    return stamp, midnight, local.isoweekday()


def deadline(duration, offset, now):
    """返回绝对截止秒。即便刚好是当地零点，选择今晚结束也覆盖到次日零点。"""
    stamp, midnight, _ = _clock(offset, now)
    if duration == "midnight":
        return midnight + _DAY
    if type(duration) is not int or not 1 <= duration <= 10080:
        raise ValueError("临时使用时长应为 1 到 10080 分钟，或选择今晚十二点。")
    return stamp + duration * 60


def _seconds(hhmm):
    return int(hhmm[:2]) * 3600 + int(hhmm[3:]) * 60


def _windows(rules, temporary, clock, span):
    """按优先级从高到低给出与查询区间相交的 [起点, 终点)，查询最多一天。"""
    now, midnight, weekday = clock
    stop = now + span
    if temporary is not None and temporary["until"] > now:
        yield now, min(stop, temporary["until"]), temporary
    for rule in rules:
        if rule["enabled"] is not True:
            continue
        if not valid_period(rule["days"], rule["start"], rule["end"]):
            continue
        start, end = _seconds(rule["start"]), _seconds(rule["end"])
        if end < start:
            end += _DAY
        # 跨午夜的规则可能在昨天开始。固定 UTC 偏移下每个自然日均为 86400 秒。
        for shift in (-1, 0, 1):
            base = midnight + shift * _DAY
            if base + start >= stop:
                break
            if base + end <= now or (weekday - 1 + shift) % 7 + 1 not in rule["days"]:
                continue
            yield max(now, base + start), min(stop, base + end), rule


def _values(active):
    # 后面的规则只补空缺，临时设置始终排在最前。未覆盖的字段由调用方取常规值。
    return {key: value for row in reversed(active) for key, value in row["values"].items()}


def resolve(rules, temporary, offset, now):
    """新一轮只查当前秒，无需计时器或在到期时覆盖常规配置。"""
    if not rules and temporary is None:
        return {}
    return _values([row for _, _, row in _windows(rules, temporary, _clock(offset, now), 1)])


def describe(rules, temporary, offset, now):
    """给出当前的逐项来源以及未来 24 小时的连续预览，含无预设的区间。"""
    clock = _clock(offset, now)
    stamp = clock[0]
    windows = list(_windows(rules, temporary, clock, _DAY))
    active = [row for start, _, row in windows if start == stamp]
    points = {stamp, stamp + _DAY}
    for start, end, _ in windows:
        points.update((start, end))
    points = sorted(points)
    timeline = [
        dict(start=a, end=b, names=[row["name"] for start, end, row in windows if start <= a < end])
        for a, b in zip(points, points[1:])
    ]
    return dict(
        values=_values(active),
        sources={key: row["name"] for row in reversed(active) for key in row["values"]},
        active=[row["name"] for row in active if row is not temporary],
        timeline=timeline,
    )
