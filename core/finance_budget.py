"""月账本的内存汇总。每笔只有一个归属，父级只合计，不生成第二笔流水。"""

from calendar import monthrange
from copy import copy
from dataclasses import dataclass, field, replace
from decimal import Decimal
import re

TIERS = (1000, 3000, 5000, 10000, 30000)
LABELS = {"all": "全局", "group": "群聊", "private": "私聊", "background": "后台任务", "other": "未归类"}
# 同一份清单用于网关默认策略和无会话时的预算归属。手动请求仍可明确指定 optional=False。
OPTIONAL_TASKS = frozenset({
    "记忆整理", "做梦", "日程", "分享", "签名", "识图", "主动私聊",
    "吐槽", "决策", "反思", "解签", "绘图润色", "点歌", "空间",
})
BACKGROUND = OPTIONAL_TASKS | {"画图", "后台任务"}
ALL = ("all", "")


def chat_id(value):
    return bool(re.fullmatch(r"(?:[0-9]{1,24}|[a-zA-Z0-9]{32})", value))


def origin(task, group, user):
    if group:
        return ("group", group) if chat_id(group) else ("other", "")
    if user and chat_id(user):
        return "private", user
    return ("background" if task in BACKGROUND else "other"), ""


def lower(original, steps, custom):
    """只基于用户原值降档。自定义预算从小于当前值的第一档开始，绝不反向加大。"""
    if not steps or original <= TIERS[0] or (original not in TIERS and not custom):
        return original
    below = [n for n in TIERS if n < original]
    return below[max(0, len(below) - steps)]


def plus(total, item):
    return total if item is None else (total or Decimal(0)) + item


@dataclass
class Totals:
    spent: Decimal | None = None
    guard: Decimal | None = None
    upper: Decimal | None = Decimal(0)
    unknown: int = 0
    daily: dict = field(default_factory=dict)

    def add(self, day, quote):
        self.spent = plus(self.spent, quote["cost"])
        self.guard = plus(self.guard, quote["guard"])
        self.unknown += int(not quote["complete"])
        self.upper = None if self.upper is None or quote["upper"] is None else self.upper + quote["upper"]
        if quote["cost"] is not None:
            self.daily[day] = plus(self.daily.get(day), quote["cost"])

    def brief(self):
        return dict(spent=float(self.spent) if self.spent is not None else None, unknown=self.unknown)

    def forecast(self, today):
        if today.day == 1:
            return None
        past = [n for d, n in self.daily.items() if d < today.day]
        if past:
            return sum(past) * monthrange(today.year, today.month)[1] / (today.day - 1)


class Month:
    def __init__(self, settings, month, restored):
        self.budget = settings["budget"]
        self.smart = self.budget.get("smart", {})
        self.month = month
        self.restored = restored == month
        self.active = settings["enabled"] and self.budget["enabled"] and not self.restored
        self.limits = {ALL: self.budget["limit"]}
        self.limits.update({(x["kind"], x["id"]): x["limit"] for x in self.smart.get("scopes", [])})
        self.data = {key: Totals() for key in self.limits}
        for kind in LABELS:
            self.data.setdefault((kind, ""), Totals())

    def keys(self, task, group, user):
        kind, ident = origin(task, group, user)
        yield ALL
        yield kind, ""
        if ident and (kind, ident) in self.limits:
            yield kind, ident

    def add(self, row, quote, *, incremental=False):
        # 启动/改价时从原流水重算。实时写入只复制受影响的汇总，提交成功后再替换。
        if row["day"][:7] != self.month:
            return self
        obj = self
        if incremental:
            obj = copy(self)
            obj.data = self.data.copy()
        for key in self.keys(row["task"], row["group"], row["user"]):
            total = self.data[key]
            if incremental:
                total = replace(total, daily=total.daily.copy())
                obj.data[key] = total
            total.add(int(row["day"][-2:]), quote)
        return obj

    def state(self, key, today):
        current = self.data[key]
        limit = Decimal(str(self.limits[key]))
        percent = current.guard * 100 / limit if limit and current.guard is not None else None
        flags = {k: bool(self.active and self.budget[k] and percent is not None and percent >= self.budget[k])
                 for k in ("warn", "pause", "paint", "switch")}
        forecast = current.forecast(today)
        steps = 0
        if self.active and self.smart.get("auto") and forecast is not None:
            steps = int(forecast * 100 > limit * 110) + int(forecast * 100 > limit * 130)
        return dict(kind=key[0], id=key[1], limit=float(limit), currency=self.budget["currency"],
                    month=self.month, restored=self.restored, days=today.day-1,
                    guard=float(current.guard) if current.guard is not None else None,
                    upper=float(current.upper) if current.upper is not None and current.spent is not None else None,
                    incomplete=bool(self.active and current.unknown),
                    percent=float(percent) if percent is not None else None,
                    forecast=float(forecast) if forecast is not None else None,
                    steps=steps, **current.brief(), **flags)

    def applicable(self, task, group, user, today):
        return [self.state(key, today) for key in self.keys(task, group, user) if key in self.limits]

    def report(self, today):
        return dict(**self.state(ALL, today),
                    scopes=[self.state(key, today) for key in self.limits if key != ALL],
                    totals={kind: self.data[kind, ""].brief() for kind in ("group", "private", "background")},
                    uncategorized=self.data["other", ""].brief())

