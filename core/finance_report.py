"""财务中心的日、周、月汇总。按入账日对齐老账本，旧账不参加新账汇总。"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from .finance_prices import Prices, label, require

DIMENSIONS = ("group", "user", "task", "provider", "model")
COUNTS = ("input", "cached", "write", "write_5m", "write_1h", "write_30m", "write_12h", "output", "images")
NOTICE = "估算，以服务商账单为准"


def _amount(n):
    return float(n) if n is not None else None


def row_detail(row, quote):
    return {
        **row, **quote, "ok": bool(row["ok"]),
        "cost": _amount(quote["cost"]), "saved": _amount(quote["saved"]),
        "upper": _amount(quote["upper"]), "guard": _amount(quote["guard"]),
        "parts": {k: _amount(n) for k, n in quote["parts"].items()},
        "writeParts": {k: _amount(n) for k, n in quote["writeParts"].items()},
    }


class Stats:
    def __init__(self):
        self.calls = self.success = self.complete = self.unreported = 0
        self.duration = self.timed = 0
        self.sums = dict.fromkeys(COUNTS, 0)
        self.known = dict.fromkeys(COUNTS, 0)
        self.cost = self.saved = None
        self.upper = Decimal(0)
        self.by_config = 0

    def add(self, row, quote):
        self.calls += 1
        self.by_config += int(quote["byConfig"])
        if self.upper is not None:
            self.upper = None if quote["upper"] is None else self.upper + quote["upper"]
        self.success += int(row["ok"])
        self.complete += int(quote["complete"])
        # 网页工具已执行但不报金额，归入缺价，不占用量未上报笔数。
        if row["source"] != "search" and all(row[k] is None for k in ("input", "output", "images")):
            self.unreported += 1
        if row["ok"] and row["latency_ms"] is not None:
            self.duration += row["latency_ms"]
            self.timed += 1
        if quote["cost"] is not None:
            self.cost = (self.cost or Decimal(0)) + quote["cost"]
        if quote["saved"] is not None:
            self.saved = (self.saved or Decimal(0)) + quote["saved"]
        if row["write"] is None and row["source"] in ("openai", "responses"):
            # 没报写入总量、只报了其中一档：小计至少有这么多，不然分项会比小计还大。
            parts = [row[k] for k in ("write_30m", "write_12h") if row[k] is not None]
            if parts:
                self.known["write"] += 1
                self.sums["write"] += sum(parts)
        for k in COUNTS:
            if row[k] is not None:
                self.known[k] += 1
                self.sums[k] += row[k]

    def pack(self):
        return dict(calls=self.calls, success=self.success, failed=self.calls - self.success,
                    avgMs=round(self.duration / self.timed, 1) if self.timed else None,
                    rate=round(self.success / self.calls * 100, 2) if self.calls else None,
                    complete=self.complete, unknown=self.calls - self.complete - self.unreported,
                    unreported=self.unreported, cost=_amount(self.cost), saved=_amount(self.saved),
                    upper=_amount(self.upper) if self.calls else None, byConfig=self.by_config,
                    readKnown=self.known["cached"], known=self.known,
                    **{k: self.sums[k] if self.known[k] else None for k in COUNTS})


def _next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def _period(day, period):
    month = day.replace(day=1)
    if period == "day":
        return day - timedelta(days=1), day, day + timedelta(days=1), [f"{i:02}时" for i in range(24)]
    if period == "week":
        monday = day - timedelta(days=day.weekday())
        return monday - timedelta(days=7), monday, monday + timedelta(days=7), ["周" + c for c in "一二三四五六日"]
    require(period == "month", "请选择本日、本周或本月。")
    end = _next_month(month)
    return ((month - timedelta(days=1)).replace(day=1), month, end,
            [f"{i+1:02}日" for i in range((end-month).days)])


def legacy_totals(brain, cutoff_id, day, end):
    # 只纳入第一次启用 1.8 时已经存在的行。升级后兼容写入旧表的行不会再算一次。
    if cutoff_id is None:
        return None
    row = brain.db._one(
        """SELECT count(*) AS calls, sum(input_other + input_cached) AS input,
           sum(input_cached) AS cached, sum(output) AS output
           FROM usage WHERE id<=? AND day>=? AND day<?""", (cutoff_id, day, end))
    return dict(row)


class Change:
    """同一个维度内每条调用只计一次。分期保存已知金额与用量，不把零和未知混为一谈。"""
    __slots__ = ("amount", "count", "failed", "inputs", "observed", "pictures", "priced", "reads")

    def __init__(self):
        self.count = self.priced = self.reads = self.inputs = self.observed = self.failed = 0
        self.amount = self.pictures = None

    def add(self, row, quote):
        self.count += 1
        self.priced += int(quote["complete"])
        self.failed += int(not row["ok"])
        if quote["cost"] is not None:
            self.amount = (self.amount or Decimal(0)) + quote["cost"]
        if row["images"] is not None:
            self.pictures = (self.pictures or 0) + row["images"]
        if row["cached"] is not None and row["input"] is not None and row["input"] >= row["cached"]:
            self.reads += row["cached"]
            self.inputs += row["input"]
            self.observed += 1

    def pack(self):
        return dict(calls=self.count, complete=self.priced, cost=_amount(self.amount), failed=self.failed,
                    images=self.pictures, observed=self.observed,
                    hit=round(100 * self.reads / self.inputs, 2) if self.inputs else None)


def _compare(groups):
    rows = []
    for key, (before, current) in groups.items():
        # 两期都完整计价且有样本时才给出差额。新增记录和缺失记录单独展示。
        diff = (current.amount - before.amount if before.count and current.count
                and before.count == before.priced and current.count == current.priced else None)
        rows.append(dict(key=key, delta=_amount(diff), before=before.pack(), current=current.pack()))
    rows.sort(key=lambda x: (x["delta"] is not None, x["delta"] or 0,
                             x["current"]["cost"] or 0, x["current"]["calls"]), reverse=True)
    return dict(rows=rows[:50], other=max(0, len(rows)-50))


def summary(db, now, settings, args):
    period = args.get("period", "month")
    currency = args.get("currency", "CNY")
    filters = args.get("filters", {})
    require(type(filters) is dict and filters.keys() <= set(DIMENSIONS)
            and all(isinstance(v, str) and label(v) == v for v in filters.values()))
    today = now.date()
    before, start, end, labels = _period(today, period)
    month = today.replace(day=1)
    first = min(before, month)
    prices = Prices(settings, currency)
    lower = start.isoformat()
    previous_start = before.isoformat()
    current_month = month.isoformat()
    today_key = today.isoformat()
    series = [Stats() for _ in labels]
    prev, total = Stats(), Stats()
    forecast_cost = None
    forecast_incomplete = 0
    recent = []
    rankings, tasks = defaultdict(Stats), defaultdict(Stats)
    options = {k: set() for k in DIMENSIONS}
    buckets = {key: {} for key in DIMENSIONS}
    selected = [(k, v) for k, v in filters.items() if v]
    rows = db.execute(
        "SELECT * FROM ledger WHERE day>=? AND day<=? ORDER BY day DESC, id DESC",
        (first.isoformat(), today.isoformat()))
    for row in rows:
        day = row["day"]
        model = row["model"] or row["configured_model"]
        if day >= lower:
            for key in DIMENSIONS:
                value = model if key == "model" else row[key]
                if value and len(options[key]) < 500:
                    options[key].add(value)
        if any((model if k == "model" else row[k]) != v for k, v in selected):
            continue
        q = prices.quote(row)
        if current_month <= day < today_key:
            if q["cost"] is not None:
                forecast_cost = (forecast_cost or Decimal(0)) + q["cost"]
            if not q["complete"]:
                forecast_incomplete += 1
        if day >= previous_start:
            for field, groups in buckets.items():
                key = model if field == "model" else row[field]
                if not key:
                    continue
                if key not in groups:
                    groups[key] = Change(), Change()
                groups[key][int(day >= lower)].add(row, q)
        if day < lower:
            if day >= previous_start:
                prev.add(row, q)
            continue
        if len(recent) < 50:
            recent.append(row_detail(dict(row), q))
        index = (row["hour"] if period == "day" else date.fromisoformat(day).weekday()
                 if period == "week" else int(day[-2:]) - 1)
        if type(index) is int and 0 <= index < len(series):
            series[index].add(row, q)
        total.add(row, q)
        rankings[(row["provider"], model)].add(row, q)
        tasks[row["task"]].add(row, q)
    # 只用本月已经过完的自然日，含零支出日。首日和没有已知费用时不预测。
    days = today.day - 1
    forecast = None
    if days and forecast_cost is not None:
        forecast = float(forecast_cost * (_next_month(month) - month).days / days)
    for k, v in selected:
        options[k].add(v)
    return dict(
        period=period, currency=currency, filters=filters, today=today.isoformat(), start=lower,
        comparison={field: _compare(groups) for field, groups in buckets.items()},
        end=(end - timedelta(days=1)).isoformat(), previousStart=previous_start,
        previousEnd=(start - timedelta(days=1)).isoformat(),
        options={k: sorted(v) for k, v in options.items()}, total=total.pack(), previous=prev.pack(),
        trend=[dict(label=key, **part.pack()) for key, part in zip(labels, series)],
        forecast=forecast, forecastIncomplete=forecast_incomplete, recent=recent, note=NOTICE,
        rank=[dict(provider=p, model=m, **s.pack()) for (p, m), s in sorted(
            rankings.items(), key=lambda pair: -pair[1].calls)[:500]],
        byTask=[dict(task=k, **v.pack()) for k, v in sorted(tasks.items())],
    )


def detail(db, settings, args):
    request_id = args.get("id")
    require(type(request_id) is int and 0 < request_id < 2**53)
    currency = args.get("currency", "CNY")
    prices = Prices(settings, currency)
    selected = db.execute("SELECT * FROM ledger WHERE id=?", (request_id,)).fetchone()
    require(selected is not None, "未查到这笔调用，请刷新。")
    rows = (db.execute("SELECT * FROM ledger WHERE reply=? ORDER BY id LIMIT 501", (selected["reply"],))
            if selected["reply"] else [selected])
    total, result = Stats(), []
    for row in rows:
        require(len(result) < 500, "同一回复的调用超过 500 条，请核对回复编号。")
        q = prices.quote(row)
        total.add(row, q)
        result.append(row_detail(dict(row), q))
    return dict(rows=result, total=total.pack(), currency=currency, note=NOTICE)
