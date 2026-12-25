"""原模块保留自己的时段和授权。协程执行期间即使先暂停再恢复，旧请求也不能继续发。"""

import asyncio
from contextvars import ContextVar, copy_context
from contextlib import contextmanager
from functools import wraps

from astrbot.api import logger

_epochs = ContextVar("baifan_automation_epochs", default=())

_work = ContextVar("baifan_automation", default=())
_checks = ContextVar("baifan_automation_checks", default=())


@contextmanager
def recheck(service, check, inputs=None):
    """让原模型网关在真正请求前复查当前流程与已授权输入。"""
    ctx = _checks.set((*_checks.get(), (service, check, inputs)))
    try:
        yield
    finally:
        _checks.reset(ctx)


def manager(obj):
    obj = getattr(obj, "suite", None) or obj
    return getattr(getattr(obj, "brain", obj), "automation", None)


def workflow_current(obj):
    """原模块独立使用时不附加任何工作流条件。"""
    checks = _checks.get()
    if not checks:
        return True
    service = manager(obj)
    return all(check() for s, check, _ in checks if s is service)


async def workflow_ready(obj):
    """人格或模型线路解析可能耗时。跨过这些等待后，先重新取数核对再交给模型。"""
    service = manager(obj)
    for s, _, inputs in _checks.get():
        if s is service and inputs is not None and not await inputs():
            return False
    return workflow_current(obj)


def claim_public_material(service, key):
    """仅与已启用撰文流程共享公开日程指纹。未启用此类流程时沿用原任务语义。"""
    if not service or not key.startswith("d:"):
        return True
    from .automation_store import digest
    data = getattr(service, "data", {})
    # 已提交后，即使管理员立即停用或删除流程，同一日程素材也不能重发。
    if "flow-src-" + digest(key) in data.get("claims", {}):
        return False
    items = data.get("flows", {}).get("items", ())
    if not any(item["enabled"] and any(node["kind"] == "draft" for node in item["live"]["nodes"])
               for item in items):
        return True
    return service._mark_source(key)


def current(obj):
    """仅检查本协程已加入的自动化任务。普通对话和没有自动化上下文的操作照常。"""
    service = manager(obj)
    if not service:
        return True
    return all(
        s.allows(key) and s.generations[key] == generation
        for s, key, generation in _epochs.get()
        if s is service
    ) and all(s.valid(token) for s, token in _work.get() if s is service) and workflow_current(obj)


def allowed(obj, k):
    service = manager(obj)
    return not service or (service.allows(k) and current(obj))


def queue_worker(obj, coro):
    """独立队列按每个任务自己入队的代次核权，不继承发起者即将关闭的任务。"""
    service = manager(obj)
    ctx = copy_context()
    # 只移除这一个实例的自动化上下文。保留宿主、账号隔离及其它 ContextVar。
    for key in (_work, _epochs, _checks):
        ctx.run(key.set, tuple(item for item in key.get() if item[0] is not service))
    return ctx.run(asyncio.create_task, coro)


def guard(k):
    """把检查起点的运行代次传给下游。暂停后立刻恢复也不会放行旧协程。"""

    def wrap(fn):
        @wraps(fn)
        async def run(self, *a, **kw):
            obj = self.owner if k == "zone" and hasattr(self, "zone") else self
            service = manager(obj)
            if not service:
                return await fn(self, *a, **kw)
            if not allowed(obj, k):
                return
            ctx = _epochs.set((*_epochs.get(), (service, k, service.generations[k])))
            try:
                return await fn(self, *a, **kw)
            finally:
                _epochs.reset(ctx)

        return run

    return wrap


def uncertain(obj):
    service = manager(obj)
    for s, token in _work.get():
        if s is service and token in s.running:
            s.uncertain.add(token)


def note(obj, k, status, reason):
    service = manager(obj)
    if service and not service.error:
        service.put(k, status, reason)


@contextmanager
def watch(obj, k, source="原计划"):
    service = manager(obj)
    result = ["skip", "本轮未达到执行条件。"]
    if not service:
        yield result
        return
    if not allowed(obj, k):
        yield None
        return
    token = service.begin(k, source)
    if not token:
        yield None
        return
    ctx = _work.set((*_work.get(), (service, token)))
    try:
        yield result
    except BaseException:
        result[:] = ["unknown", "任务被中断或未收到回执，请先核对。"]
        raise
    finally:
        _work.reset(ctx)
        try:
            service.finish(token, *result)
        except Exception as exc:
            # 记录失败不能盖掉任务本身的返回值或异常。
            logger.warning("[白饭] 自动化回执未能记录，类型 %s", type(exc).__name__)


def monitored(k):
    """只跟踪通过模块前置检查的真实工作，空轮不会刷掉上次回执。"""

    def wrap(fn):
        @wraps(fn)
        async def run(self, *a, **kw):
            obj = (
                getattr(self, "owner", None)
                if k == "zone" and hasattr(self, "zone")
                else self
            )
            if not manager(obj):
                return await fn(self, *a, **kw)
            with watch(obj, k) as outcome:
                if outcome is None:
                    if k == "zone":
                        # 管理端及 QQ 指令都需要可读的拒绝原因，不能把 False 当作发布回执。
                        raise ValueError("空间发布已暂停。")
                    return False
                r = await fn(self, *a, **kw)
                if k == "dream" and r:
                    size = len(r.get("items", []))
                    outcome[:] = [
                        "failed" if r.get("failed") else "ok" if size else "skip",
                        f"整理 {size} 个对象，失败 {r.get('failed', 0)} 个。"
                        if size or r.get("failed")
                        else "无可整理对象或预算已用尽。",
                    ]
                elif k == "zone" and isinstance(r, str):
                    if "未确认" in r:
                        outcome[:] = ["unknown", "发布回执未确认，不会自动重发。"]
                    elif "失败" in r:
                        outcome[:] = ["failed", "发布失败，请查看空间记录。"]
                    else:
                        outcome[:] = ["ok", "空间返回发布回执。"]
                elif r:
                    outcome[:] = [
                        "ok",
                        {
                            "reach": "平台已确认主动私聊。",
                            "life": "今日计划已保存。",
                            "share": "群聊已收到生活分享。",
                            "zone": "已保存空间草稿。",
                        }.get(k, "已完成。"),
                    ]
                elif k == "life":
                    outcome[:] = ["skip", "日程未生成，请检查可用会话、模型与预算。"]
                elif k == "reach":
                    outcome[:] = ["skip", "没有发出，请核对联系条件和平台状态。"]
                elif k == "share":
                    outcome[:] = [
                        "skip",
                        "无匹配的活跃群、处于安静时段或未通过预算及名单检查。",
                    ]
                return r

        return run

    return wrap
