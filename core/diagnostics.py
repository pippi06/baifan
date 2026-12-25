"""仅存数值，区分群聊和私聊，重载即清空。"""
from collections import Counter, deque
from statistics import median
from time import monotonic
from weakref import ref


def history_chars(contexts):
    total = 0
    for message in contexts or ():
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            total += sum(len(p["text"]) for p in content
                         if isinstance(p, dict) and isinstance(p.get("text"), str))
    return total


class Diagnostics:
    def __init__(self):
        self.started = monotonic()
        self.detail = False
        self.jobs = {}
        self.samples = {k: deque(maxlen=100) for k in ("群聊", "私聊")}
        self.outcomes = Counter()
        self.faults = Counter()

    def set_detail(self, enabled):
        self.detail = enabled
        if not enabled:
            self.jobs.clear()

    def job_event(self, name, key, seconds=None):
        if not self.detail:
            return
        # 只使用插件自身固定任务名；不保存参数、错误正文、群号或用户标识。
        if name not in self.jobs and len(self.jobs) >= 32:
            return
        row = self.jobs.setdefault(name, dict(name=name, runs=0, errors=0, skipped=0,
                                              cancelled=0, last_ms=None))
        row[key] += 1
        if seconds is not None:
            row["last_ms"] = round(seconds * 1000, 2)

    def durations(self):
        def midpoint(values):
            return round(median(values) * 1000, 2) if values else None

        groups = []
        for name, rows in self.samples.items():
            # 各阶段用已有样本，端到端只统计已结束的请求。
            totals = sorted(r["pre"] + r["model"] + r["post"] for r in rows if "post" in r)
            group = dict(name=name, count=len(rows), completed=len(totals), total_ms=midpoint(totals),
                         p95_ms=round(totals[(95 * len(totals) - 1) // 100] * 1000, 2) if totals else None)
            for key in ("pre", "model", "post"):
                group[key + "_ms"] = midpoint([r[key] for r in rows if key in r])
            groups.append(group)
        return groups

    def begin(self, event):
        event.set_extra("bf_start", monotonic())

    def request(self, event, req, dynamic):
        now = monotonic()
        rec = dict(pre=now - (event.get_extra("bf_start") or now), start=now,
                   history=history_chars(getattr(req, "contexts", None)),
                   dynamic=len(dynamic), system=len(req.system_prompt or ""))
        event.set_extra("bf_sample", rec)
        self.samples["群聊" if event.get_group_id() else "私聊"].append(rec)

    @staticmethod
    def memory_refs(event, req, attached):
        """临时块已挂上后，只向本次事件传递编号。无效数据整轮按未采集处理。"""
        try:
            refs, counts = [], Counter()
            for kind, rows in attached:
                counts[kind] += len(rows)
                for row in rows[:64 - len(refs)]:
                    mid = row["id"]
                    if type(mid) is not int or not 0 < mid < 2**53:
                        return
                    refs.append((kind, mid))
            event.set_extra("bf_memory_refs", (
                ref(req), event.get_extra("bf_sample")["start"], tuple(refs), dict(counts)
            ))
        except Exception:
            # 诊断异常不能中断聊天。
            return

    def response(self, event):
        rec = event.get_extra("bf_sample")
        if rec:
            rec["model"] = monotonic() - rec["start"]

    def finish(self, event, outcome):
        if event.get_extra("bf_finished"):
            return
        event.set_extra("bf_finished", True)
        self.outcomes[outcome] += 1
        rec = event.get_extra("bf_sample")
        if rec and "model" in rec:
            rec["post"] = monotonic() - rec["start"] - rec["model"]

    def render(self):
        lines = ["🍚 白饭诊断（重载后）", "各取最近 100 次请求，耗时为中位数"]
        for name, rows in self.samples.items():
            if not rows:
                continue
            def seconds(key):
                vals = [r[key] for r in rows if key in r]
                return f"{median(vals):.2f}s" if vals else "—"
            sizes = [round(sum(r[k] for r in rows) / len(rows)) for k in ("system", "history", "dynamic")]
            lines.extend([f"{name} {len(rows)} 次：准备 {seconds('pre')}，模型 {seconds('model')}，后处理 {seconds('post')}",
                          f"平均字符：系统 {sizes[0]}，历史 {sizes[1]}，白饭背景 {sizes[2]}"])
        if self.outcomes:
            lines.append("累计：" + "，".join(f"{k} {n}" for k, n in self.outcomes.items()))
        if self.faults:
            lines.append("后台异常：" + "，".join(f"{k} {n}" for k, n in self.faults.items()))
        return lines
