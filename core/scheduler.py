"""后台作业只占一个名称，排队和执行都纳入停机/恢复检查。"""
from __future__ import annotations

import asyncio
from time import monotonic

from astrbot.api import logger

from . import automation_hooks
from .util import now_local


# 这里只做跨任务的过期检查。授权、费用和外发回执仍由原业务在提交前核对。
_GENERATIONS = {"做梦": "dream", "主动私聊": "reach", "群聊日报": "share"}


class JobScheduler:
    def __init__(self, brain, concurrency=3):
        self.brain = brain
        self.slots = asyncio.Semaphore(concurrency)
        self.tickets = {}

    def blocked(self):
        b = self.brain
        owner = getattr(automation_hooks.manager(b), "owner", None)
        return b.closed or getattr(b, "restore_pending", False) or getattr(owner, "_stopping", False)

    def _epoch(self, name):
        service = automation_hooks.manager(self.brain)
        key = _GENERATIONS.get(name)
        if service and key:
            return (id(service), service.generations[key])
        return None

    async def submit(self, name, fn, *args, background=False):
        b = self.brain
        metrics = b.metrics
        if name in b._jobs or self.blocked():
            metrics.job_event(name, "skipped")
            return
        epoch = self._epoch(name)
        date = now_local(b.tz_hours).date() if background else None
        ticket = self.tickets[name] = object()
        b._jobs.add(name)

        def release(_=None):
            # 首次调度前就取消的任务不会进入协程 finally。迟到回调不能清掉下一轮。
            if self.tickets.get(name) is ticket:
                self.tickets.pop(name)
                b._jobs.discard(name)

        async def execute():
            if self.blocked() or (background and (
                date != now_local(b.tz_hours).date() or not b.enabled()
                or self._epoch(name) != epoch
            )):
                metrics.job_event(name, "skipped")
                return
            start = monotonic()
            try:
                await fn(*args)
            except asyncio.CancelledError:
                metrics.job_event(name, "cancelled")
                raise
            except Exception as exc:
                metrics.faults[name] += 1
                metrics.job_event(name, "errors")
                logger.warning("[白饭] %s 出错，类型 %s", name, type(exc).__name__)
            finally:
                metrics.job_event(name, "runs", monotonic() - start)

        async def run():
            try:
                if background:
                    async with self.slots:
                        await execute()
                else:
                    # 日程、问候等有先后关系，调用方内联等待，不争用慢任务名额。
                    await execute()
            finally:
                release()

        if not background:
            await run()
            return
        coro = run()
        try:
            task = b.spawn(coro)
            if task is not None:
                task.add_done_callback(release)
        except BaseException:
            coro.close()
            release()
            raise
