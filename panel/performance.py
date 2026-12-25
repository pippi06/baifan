"""仅管理员主动打开时读取。诊断复用聊天指标，不轮询，不调用模型，不发送数据。"""
import asyncio
from collections import Counter
from time import monotonic

from ..core.util import now_local
from .common import PanelError


def _resident():
    try:
        import psutil
    except ImportError:
        return None
    try:
        return round(psutil.Process().memory_info().rss / (1024 ** 2), 1)
    except (OSError, psutil.Error):
        return None


def cache_notes(cache):
    if cache is None or not cache.config.get("enabled", True):
        return ["缓存统计已关闭。"]
    rows = cache.recent
    if not rows:
        return ["尚未收到模型回执。"]
    reasons = {"new": "首次观测", "system": "系统提示变化", "tools": "工具变化",
               "history": "历史窗口变化", "multiple": "多处变化", "unknown": "前缀信息不足",
               "stable": "前缀稳定，仍需核对模型缓存门槛和有效期"}
    # 这里的样本只覆盖最近的回执，不能与账本按日加总。部分命中同时可能含有正常追加的内容。
    zero, partial = Counter(), Counter()
    unknown = full = 0
    for row in rows:
        read, size = row.get("cached"), row.get("input")
        if type(size) is not int or type(read) is not int or size <= 0 or not 0 <= read <= size:
            unknown += 1
        elif read == size:
            full += 1
        else:
            state = (row.get("prefix") or {}).get("state", "unknown")
            counts = zero if read == 0 else partial
            counts[state if state in reasons else "unknown"] += 1
    notes = [f"最近 {len(rows)} 次调用，零读取 {sum(zero.values())} 次，部分命中 {sum(partial.values())} 次，"
             f"全部命中 {full} 次，{unknown} 次缺少可比用量。"]
    for title, counts in (("零读取", zero), ("部分命中", partial)):
        notes.extend(f"{title} · {reasons[state]} · {n} 次" for state, n in counts.most_common())
    if zero or partial:
        notes.append("新增内容也会产生未命中输入。前缀特征只供排查，不能据此判定服务商未命中的原因。")
    return notes


def _cache_today(rows):
    """只把同一笔的可比数值相加，再计算加权占比。无明细时不把旧日账占位值当成实测。"""
    def summarize(records):
        def total(key):
            return sum(row[key] or 0 for row in records)
        calls, reported = total("calls"), total("reported")
        tokens, read = total("input"), total("cached")
        zero, full, writes = total("zero"), total("full"), total("write_calls")
        return dict(calls=calls, reported=reported, unknown=calls-reported,
                    zero=zero, full=full, partial=reported-zero-full, input=tokens, cached=read,
                    missed=tokens-read if tokens else None, hit_rate=read/tokens if tokens else None,
                    write_calls=writes, write=total("written") if writes else None)

    by_name = {row["name"]: row for row in rows}
    breakdown = [dict(name=name, **summarize([by_name[name]]))
                 for name in ("主聊天", "插话判断", "其他") if name in by_name]
    return dict(source="finance" if rows else "unavailable", breakdown=breakdown, **summarize(rows))


def _local_caches(panel):
    """只读各缓存的内存计数。音频只展示最近巡检的快照，打开本页不扫描目录。"""
    b = panel.brain
    music = getattr(panel.owner.modules.get("fun"), "music", None)
    result = {}
    for name, cache, keys in (
        ("web", getattr(b, "web_cache", None), ("hits", "size", "misses", "coalesced", "bytes", "pending")),
        ("embed", getattr(b, "embed", None), ("hits", "size", "bytes", "calls", "pending", "paused")),
        ("audio", getattr(music, "cache", None), ("hits", "misses", "count", "bytes")),
    ):
        diagnostics = getattr(cache, "diagnostics", None)
        if diagnostics is None:
            continue
        sample = diagnostics()
        fields = {}
        for key in keys:
            value = sample.get(key)
            if key == "paused" and type(value) is bool:
                fields[key] = value
            elif (type(value) is int and value >= 0) or (
                name == "audio" and key in ("count", "bytes") and value is None
            ):
                fields["size" if key == "count" else key] = value
        result[name] = fields
    return result


def _additional_metrics(finance, day):
    read_cache = getattr(finance, "cache_totals", None)
    return _resident(), _cache_today(read_cache(day) if read_cache else [])


async def performance(panel, data):
    change = data.get("action") == "performance_detail"
    expected = {"session", "action", "enabled"} if change else {"session", "action"}
    if set(data) != expected or (change and type(data["enabled"]) is not bool):
        raise PanelError("性能诊断参数无效。")
    b = panel.brain
    metrics = b.metrics
    day = now_local(b.tz_hours).date().isoformat()
    rows, (rss, today) = await asyncio.gather(
        b.db.run(b.db.usage_by_source, day),
        asyncio.to_thread(_additional_metrics, getattr(b, "finance", None), day),
    )
    if panel._closed or panel._session != data["session"] or b.closed:
        raise PanelError("插件已重载，请刷新页面。", "conflict")
    if change:
        panel._check_restore("config", data["action"])
        b.db.set_performance_detail(data["enabled"])
        metrics.set_detail(data["enabled"])
    db = b.db.performance_snapshot()
    runtime = dict(rss_mb=rss, sessions=len(b.sess), pending=sum(max(0, s.pending) for s in b.sess.values()),
                   active_jobs=len(b._jobs), db_count=db["calls"], db_avg_ms=db["work_ms"],
                   db_queue_ms=db["queue_ms"], db_pending=max(0, db["pending"] - db["running"]), db_slow=db["slow"],
                   db_p95_ms=db["p95_ms"], db_errors=db["errors"])
    def totals(records):
        calls = other = cached = out = 0
        for row in records:
            calls += row["calls"]
            other += row["io"] or 0
            cached += row["ic"] or 0
            out += row["o"] or 0
        return dict(calls=calls, input=other + cached, cached=cached, output=out)

    usage = totals(rows)
    labels = {"对话": "主聊天", "私聊": "主聊天", "插话": "主聊天", "决策": "插话判断"}
    breakdown = []
    for label in ("主聊天", "插话判断", "其他"):
        item = totals(r for r in rows if labels.get(r["source"], "其他") == label)
        if item["calls"]:
            breakdown.append(dict(name=label, **item))
    return dict(detail=metrics.detail, uptime_s=int(monotonic() - metrics.started),
                groups=metrics.durations(), runtime=runtime, usage=usage, breakdown=breakdown,
                cache_today=today, local_caches=_local_caches(panel),
                cache_notes=cache_notes(panel.owner.modules.get("cache")),
                jobs=[dict(j) for j in metrics.jobs.values()])
