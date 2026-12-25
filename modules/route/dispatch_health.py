"""仅记录线路结果。冷却到期后借正常请求试探，不定时发送或补跑对话。"""
from __future__ import annotations

import asyncio
import json
import math
import time
from pathlib import Path

from ...core.usage import safe_id
from ...panel.configuration import _replace_bytes
from .dispatch_rules import CHAT, SCOPES, TASKS, classify, label, retryable

_COUNT = 96
# 最近线路记录不是关键数据：短时间内的多次更新合并成一次落盘，且在线程里写，不占用事件循环。
_GAP = 5.0
_FIELDS = {"time", "task", "scope", "configured", "provider", "model", "error", "reason", "elapsed_ms"}
_ERRORS = {"", "鉴权失败", "提供商不存在", "余额不足", "请求限流", "请求超时", "临时故障", "调用失败"}


def _ms(value):
    return round(value) if type(value) in (int, float) and 0 <= value < 86_400_000 and math.isfinite(value) else None


def _new():
    return dict(ok=0, failed=0, last_ok=None, error="", until=0, wait=0, trials=0, total_ms=0, timed=0)


class Health:
    """按每个已确认的提供商计算成功率和平均耗时。未知线路保留记录但不计入猜测线路。"""

    def __init__(self, brain):
        self.path = Path(brain.data_dir) / "dispatch_recent.json"
        self.rows = []
        self.stats = {}
        # 只在内存保存到期时间和占用本次验证的本地轮次，不存会话和用户。
        self.probes = {}
        self.warning = ""
        self._dirty = False
        self._last = 0.0
        self._task = None
        self._writing = None
        self._closed = False
        if self.path.exists() or self.path.is_symlink():
            try:
                if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_size > 512 * 1024:
                    raise ValueError
                rows = json.loads(self.path.read_bytes())
                if not isinstance(rows, list) or len(rows) > _COUNT:
                    raise ValueError
                for row in reversed(rows):
                    if (not isinstance(row, dict) or set(row) != _FIELDS
                            or row["task"] not in (*TASKS, CHAT)
                            or row["scope"] not in ("", *SCOPES)
                            or row["error"] not in _ERRORS
                            or type(row["time"]) is not int or not 0 < row["time"] < 253402300799
                            or not all(row[k] == "" or label(row[k]) for k in ("provider", "model", "configured"))
                            or not label(row["reason"])
                            or _ms(row["elapsed_ms"]) != row["elapsed_ms"]):
                        continue  # 只丢认不出的这一行，别的照用，以后也照常存盘
                    self._add(row)
            except Exception:
                self.rows.clear()
                self.stats.clear()
                self.warning = "最近线路记录无法读取，本次仅作内存统计。"

    def _add(self, row):
        self.rows.insert(0, row)
        if len(self.rows) > _COUNT:
            old = self.rows.pop()
            name = old["provider"]
            old_stats = self.stats.get(name)
            if old_stats:
                old_stats["failed" if old["error"] else "ok"] -= 1
                if old["elapsed_ms"] is not None:
                    old_stats["total_ms"] -= old["elapsed_ms"]
                    old_stats["timed"] -= 1
                if not old_stats["ok"]:
                    old_stats["last_ok"] = None
                # 窗口外仍处在冷却期的线路不能提前放行。
                if (not old_stats["ok"] and not old_stats["failed"]
                        and not self.cooled(name, row["time"])):
                    self.stats.pop(name, None)
        pid = row["provider"]
        if not pid:
            return
        stat = self.stats.setdefault(pid, _new())
        at, ms, error = row["time"], row["elapsed_ms"], row["error"]
        self.probes.pop(pid, None)
        if ms is not None:
            stat["total_ms"] += ms
            stat["timed"] += 1
        if error:
            stat["failed"] += 1
            stat["error"] = error
            if retryable(error):
                wait = min(600, max(stat["wait"] * 2, 30))
                stat.update(wait=wait, until=at + wait, trials=0)
            else:
                stat.update(wait=0, until=0, trials=0)
            return
        stat["ok"] += 1
        stat.update(last_ok=at, error="")
        if stat["wait"] and not stat["trials"]:
            stat.update(until=at + 15, trials=1)
        else:
            stat.update(wait=0, until=0, trials=0)

    def cooled(self, provider, now):
        s = self.stats.get(provider)
        return bool(s and (s["until"] > now or self.probes.get(provider, (0, ""))[0] > now))

    def probe(self, provider, now, simulate, round_id=""):
        stat = self.stats.get(provider)
        if stat and stat["wait"] and not self.cooled(provider, now):
            if not simulate:
                self.probes[provider] = (now + 60, round_id)
            return True
        return False

    def claim_chat(self, provider, round_id, now):
        """同一事件循环内无挂起点。多次 waiting 和正式请求共用同一个名额。"""
        stat = self.stats.get(provider)
        if not stat or not stat["wait"]:
            return True
        until, holder = self.probes.get(provider, (0, ""))
        if until > now:
            return bool(round_id and holder == round_id)
        return self.probe(provider, now, False, round_id)

    def release_chat(self, provider, round_id):
        if round_id and self.probes.get(provider, (0, ""))[1] == round_id:
            self.probes.pop(provider, None)

    def view(self):
        now = time.time()
        result = {}
        for pid, s in self.stats.items():
            until = self.probes.get(pid, (0, ""))[0]
            if s["error"] in ("鉴权失败", "提供商不存在"):
                status = "请修正"
            elif s["trials"] or until > now:
                status = "观察中"
            elif s["wait"]:
                status = "冷却中" if s["until"] > now else "待验证"
            elif s["error"]:
                status = "本轮失败"
            else:
                status = "正常"
            result[pid] = dict(ok=s["ok"], failed=s["failed"], last_ok=s["last_ok"], error=s["error"],
                               status=status, until=max(s["until"], until),
                               avg_ms=round(s["total_ms"] / s["timed"]) if s["timed"] else None)
        return result

    def record(self, plan, provider, model, elapsed_ms, error, switched):
        if plan.get("task") not in (*TASKS, CHAT):
            return
        reason = plan.get("reason") or "未知"
        if switched:
            reason += " · " + (switched if switched in ("备用接管", "宿主切换", "本轮失败", "备用模型", "切换成功")
                               else "线路切换")
        elif provider and plan.get("provider") and provider != plan["provider"]:
            reason += " · 实际线路不同，原因未知"
        row = dict(time=int(time.time()), task=plan["task"],
                   scope=plan.get("scope") if plan.get("scope") in SCOPES else "",
                   configured=safe_id(plan.get("configured")) if label(plan.get("configured")) else "",
                   provider=safe_id(provider) if label(provider) else "",
                   model=safe_id(model) if label(model) else "", error=classify(error),
                   reason=reason if label(reason) else "未知", elapsed_ms=_ms(elapsed_ms))
        self._add(row)
        if self._closed:
            # 停用之后还有迟到的调用回报：只留在内存里，不再写盘，免得盖住随后恢复的数据。
            return
        self._dirty = True
        if self._task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 没有事件循环（脱机调用）时直接写。
            self.flush()
            return
        self._task = loop.create_task(self._later())

    def _snapshot(self):
        self._dirty = False
        self._last = time.monotonic()
        return json.dumps(self.rows, ensure_ascii=False, separators=(",", ":")).encode()

    def _save(self, raw):
        if self.warning:
            return
        try:
            if self.path.is_symlink():
                raise ValueError
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _replace_bytes(self.path, raw)
        except Exception:
            self.warning = "最近线路记录写入失败，本次仅作内存统计。"

    def flush(self):
        if self._dirty:
            self._save(self._snapshot())

    async def _later(self):
        try:
            while self._dirty:
                wait = self._last + _GAP - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                await self._write_pending()
        finally:
            self._task = None

    async def _write_pending(self):
        # 写盘线程一旦开始就等它写完。停用取消的只是上面的等待，不留下迟到的写入。
        writing = asyncio.ensure_future(asyncio.to_thread(self._save, self._snapshot()))
        self._writing = writing
        writing.add_done_callback(
            lambda fut, w=writing: setattr(self, "_writing", None) if self._writing is w else None
        )
        await asyncio.shield(writing)

    async def close(self):
        """停用时取消等待中的任务并补写最后一批。"""
        self._closed = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # 由完成回调撤销写盘标记。备份预览也要能看到尚未完成的写入。
        writing = self._writing
        if writing is not None:
            await asyncio.gather(writing, return_exceptions=True)
        if self._dirty:
            await self._write_pending()
