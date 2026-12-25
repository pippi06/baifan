"""只读白饭聊天的历史用量。按入账日统计，不从消息长度或重载后的临时记录猜测。"""
import math
import re
from collections import Counter, defaultdict
from datetime import timedelta

from ..core.usage import unpriced
from ..core.util import now_local
from .common import PanelError, redact

# 服务商可自行指定模型名。只展示短标识，避免把地址、凭据和异常正文带出数据库。
_LABEL = re.compile(r"[\w\u4e00-\u9fff][\w./: ()+\-]{0,95}")
_SENSITIVE = re.compile(r"(?i)://|sk[-_]|bearer|api[-_]?key|password|access[-_]?token|[a-z0-9_]{48,}")
_MAX_LABELS = 24


def _label(value):
    if not isinstance(value, str) or not value.strip():
        return "未记录"
    value = value.strip()
    if not _LABEL.fullmatch(value) or _SENSITIVE.search(value) or redact(value) != value:
        return "已隐藏"
    return value


def _stats(counts):
    cached = counts["cached"]
    inputs = counts["other"] + cached
    tokens = inputs + counts["output"]
    if tokens >= 2**53:
        raise PanelError("用量超出可准确展示的范围。")
    # 旧库没有上报标志，0 可能是未命中，也可能是模型没提供这一项。
    return dict(calls=counts["calls"], unknownCalls=counts["unknownCalls"],
                tokens=tokens, input=inputs, cached=cached, output=counts["output"],
                cachePercent=100 * cached / inputs if cached else None)


def _ranked(groups):
    ranked = sorted(groups.items(), key=lambda pair: (
        -sum(pair[1][k] for k in ("other", "cached", "output")), -pair[1]["calls"], pair[0]))
    rows = [dict(name=name, **_stats(counts)) for name, counts in ranked[:_MAX_LABELS]]
    if len(ranked) > _MAX_LABELS:
        rest = Counter()
        for _, counts in ranked[_MAX_LABELS:]:
            rest.update(counts)
        rows.append(dict(name=f"其余 {len(ranked) - _MAX_LABELS} 项", **_stats(rest)))
    return rows


def _budget(brain, today, notes, day):
    """和聊天的预算使用相同的算法：按线路计过价的用当时的金额，剩下的按统一单价。只计算今天。"""
    token_limit = max(0, brain.ci("bill", "daily_token_budget", 0)) * 10_000
    cost_limit = brain.cf("bill", "daily_cost_budget", 0)
    rates = [brain.cf("bill", key, 0) for key in ("price_in_miss", "price_in_hit", "price_out")]
    if token_limit >= 2**53 or not math.isfinite(cost_limit):
        raise PanelError("每日预算设置异常，请检查账单配置。")
    cost_limit = max(0, cost_limit)
    *parts, known = unpriced(today["input"] - today["cached"], today["cached"], today["output"], brain.db.priced_totals(day))
    cost = known + brain.cost(*parts)
    # 和聊天实际执行门槛一致。即便只设了部分单价，已计入的金额也可能达到预算。
    reached = ((token_limit > 0 and today["tokens"] >= token_limit)
               or (cost_limit > 0 and math.isfinite(cost) and cost >= cost_limit))
    priced = (math.isfinite(cost) and all(math.isfinite(rate) and rate >= 0 for rate in rates)
              and all(rate > 0 for qty, rate in zip(parts, rates) if qty))
    estimate = None
    if today["tokens"] and not today["unknownCalls"] and priced:
        estimate = cost
        notes.append("今日金额按已记录的用量和单价估算，实际扣费请以服务商账单为准。")
    elif cost_limit or any(rate > 0 for rate in rates):
        notes.append("今日用量或单价不完整，暂不估算费用。金额预算只对已计价的部分生效。")
    if reached:
        notes.append("按今日账单已达到预算，白饭会限制部分可选调用，仍可正常回应 @。")
    return dict(tokens=today["tokens"], tokenLimit=token_limit, costLimit=cost_limit,
                estimatedCost=estimate, reached=reached)


def _report(brain, days):
    if brain.closed or brain.db._closing:
        raise PanelError("白饭正在重载，请稍后刷新。", "offline")
    offset = brain.tz_hours
    if not -24 < offset < 24:
        raise PanelError("时区设置异常，请检查聊天插件的时区。")
    today = now_local(offset).date()
    dates = [(today - timedelta(days=i)).isoformat() for i in reversed(range(days * 2))]
    start = dates[days]
    # 一次聚合保证日期、模型、来源和总数来自同一份快照。仅统计明确落在两段内的入账日。
    marks = ",".join("?" * len(dates))
    rows = brain.db._all(
        f"""SELECT day, model, source, COUNT(*) AS calls, SUM(input_other) AS other,
                   SUM(input_cached) AS cached, SUM(output) AS output,
                   SUM(input_other=0 AND input_cached=0 AND output=0) AS unknownCalls
            FROM usage WHERE day IN ({marks}) GROUP BY day, model, source""", tuple(dates))
    previous, total = Counter(), Counter()
    daily, models, sources = (defaultdict(Counter) for _ in range(3))
    for row in rows:
        counts = {k: row[k] for k in ("calls", "other", "cached", "output", "unknownCalls")}
        if any(type(n) is not int or n < 0 for n in counts.values()):
            raise PanelError("用量记录异常，无法准确统计。")
        if row["day"] < start:
            previous.update(counts)
            continue
        total.update(counts)
        daily[row["day"]].update(counts)
        models[_label(row["model"])].update(counts)
        sources[_label(row["source"])].update(counts)
    points = [dict(day=day, **_stats(daily[day])) for day in dates[days:]]
    notes = [
        "只统计白饭聊天记下的模型调用，按当时的入账日期汇总。今天尚未结束，空白日期按零条记录显示。",
        "缓存占比为已记录的缓存输入除以全部已记录输入。缓存为零时，无法区分未命中和服务商未上报。",
    ]
    if total["unknownCalls"] or previous["unknownCalls"]:
        notes.append("两期内有调用未记录有效 token 数，只计入调用次数，实际用量可能更高。")
    return dict(days=days, tz=offset, today=dates[-1], start=start, end=dates[-1],
                previousStart=dates[0], previousEnd=dates[days - 1],
                total=_stats(total), previous=_stats(previous), daily=points,
                models=_ranked(models), sources=_ranked(sources),
                budget=_budget(brain, points[-1], notes, dates[-1]), notes=notes)


async def analytics(brain, data: dict) -> dict:
    """入口负责管理员身份和面板会话。这里不接受自定义查询或筛选拼接。"""
    if not isinstance(data, dict) or set(data) - {"days", "session"}:
        raise PanelError("用量查询只支持选择统计天数。")
    days = data.get("days", 7)
    if type(days) is not int or days not in (1, 7, 30):
        raise PanelError("请选择 1 天、7 天或 30 天。")
    if brain.closed or brain.db._closing:
        raise PanelError("白饭正在重载，请稍后刷新。", "offline")
    return await brain.db.run(_report, brain, days)
