"""每个回复共用一枚随机编号。只传统计和本地编号，不收集消息、密钥或提示词。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import secrets
import time

from astrbot.api import logger

from .usage import parse_usage, safe_id

ROUND = "baifan_dispatch_turn"


local_sender = ContextVar("baifan_local_sender", default="")
_receipt = ContextVar("baifan_workflow_receipt", default=None)


@contextmanager
def receipts(brain, task, *, workflow=True):
    """仅观察当前动作原有账单中的编号和金额，不按时间窗猜测关联请求。"""
    outer = _receipt.get()
    if not workflow and outer and outer[0] is brain and outer[1] == task:
        # 复用外层工作流的回执，嵌套观察不能解除原有的授权限制。
        yield outer[2]
        return
    rows = []
    # 普通定时任务只观察是否已提交，不启用工作流专属的授权与禁止备用规则。
    token = _receipt.set((brain, task, rows, workflow))
    try:
        yield rows
    finally:
        _receipt.reset(token)


def workflow_request(brain, task):
    scope = _receipt.get()
    return bool(scope and scope[0] is brain and scope[1] == task and scope[3])


@contextmanager
def bill_to(uid):
    """本地关联单次消费。模型接口看不到用户编号。"""
    token = local_sender.set(str(uid or ""))
    try:
        yield
    finally:
        local_sender.reset(token)


def split_scope(umo):
    parts = str(umo or "").rsplit(":", 2)
    # 与财务账本的 _who 同步，避免短会话标识在触发检查时落入后台预算。
    if len(parts) == 2 and parts[0] in ("g", "p"):
        from .finance_budget import chat_id
        if chat_id(parts[1]):
            return (parts[1], "") if parts[0] == "g" else ("", parts[1])
    if len(parts) == 3:
        if parts[-2] == "GroupMessage":
            return parts[-1].rsplit("_", 1)[-1], ""
        if parts[-2] == "FriendMessage":
            return "", parts[-1]
    return "", ""


def elapsed(start):
    return max(0, round(1000 * (time.monotonic() - start)))


def turn_id():
    return secrets.token_hex(12)


async def record(
    brain,
    task,
    pid,
    resp=None,
    *,
    plan=None,
    reply="",
    group="",
    user="",
    umo="",
    duration=None,
    error="",
    switched="",
    images=None,
    model="",
    configured_model="",
    selected="",
):
    """账本或路线日志损坏不能触发重发。配置名和实际回包的模型名分开。"""
    stats = {"source": "search"} if task == "网页搜索" else parse_usage(resp)
    actual = safe_id(model or stats.get("model") or "")
    pid = safe_id(pid)
    if plan is not None:
        try:
            brain.router.report(
                plan,
                provider=pid,
                model=actual,
                elapsed_ms=duration,
                error=error,
                switched=switched,
            )
        except Exception as exc:
            logger.warning("[白饭] 未更新线路状态。类型 %s", type(exc).__name__)
    item = None
    finance = getattr(brain, "finance", None)
    scope = _receipt.get()
    if scope and scope[0] is brain and scope[1] == task:
        # 先标记已提交。即使财务未开启或落账失败，超时也不能当作未请求。
        item = dict(id=None, cost=None, currency=None, complete=False, ok=not error,
                    needs_ledger=bool(getattr(finance, "enabled", False)),
                    uncertain=error in ("请求超时", "临时故障", "响应为空", "调用失败", "请求取消"))
        scope[2].append(item)
    if finance is not None:
        try:
            g, u = split_scope(umo)
            plan = plan or {}
            result = await finance.record(
                task,
                pid,
                resp,
                usage=stats,
                model=actual,
                configured_model=safe_id(configured_model),
                group=group or g,
                user=user or u,
                umo=umo or "",
                reply=reply or turn_id(),
                latency_ms=duration,
                ok=not error,
                images=images,
                selected=selected or plan.get("configured", ""),
                reason=" · ".join(
                    filter(None, [plan.get("reason", ""), switched, error])
                ),
            )
            if item is not None and isinstance(result, dict):
                item.update({k: result.get(k) for k in ("id", "cost", "currency", "complete")})
            return result
        except Exception as exc:
            logger.warning("[白饭] 财务记录未写入。类型 %s", type(exc).__name__)


async def settle_model(brain, source, resp, monthly, *, callback=None):
    """同一请求先记月流水，再按对应价格记日账。外层取消时等待这次写入结束，绝不重发。"""
    async def settle():
        quote = await monthly if monthly is not None else None
        # 月账用 None 保留未上报状态。日账即使无回包也要记调用次数，不能绕过次数限制。
        daily = resp if resp is not None else {}
        try:
            owned = callback is None or getattr(callback, "__self__", None) is brain
            if brain is not None and owned and hasattr(brain, "record_quoted"):
                await brain.record_quoted(source, daily, quote)
            elif callback is not None:
                await callback(source, daily)
            elif hasattr(brain, "record_usage"):
                await brain.record_usage(source, daily)
            else:
                return quote, False
        except Exception as exc:
            logger.warning("[白饭] 当日用量同步失败 %s", type(exc).__name__)
            return quote, False
        return quote, True

    pending = asyncio.create_task(settle())
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        await asyncio.shield(pending)
        raise


def auto_blocked(owner, *, group="", user=""):
    finance = getattr(getattr(owner, "brain", None), "finance", None)
    scope = dict(group=group, user=user) if group or user else {}
    return bool(finance and finance.decide("画图", auto_paint=True, **scope)["blocked"])


async def image_receipt(owner, spec, rid, status, start, *, reply="", cost=None):
    brain = getattr(owner, "brain", None)
    if brain is None:
        return
    ok = status == "done"
    # provider._receipt 只接受明确的人民币金额。不能让未知/报错冒充一张成功图。
    paid = type(cost) in (int, float) and 0 <= cost <= 10000 and abs(round(cost, 6) - cost) < 1e-10
    price = spec.get("price")
    reason = "按提交的绘图型号与张数估算"
    # 原等号格式会被财务中心的凭据过滤器丢弃，保留安全的固定前缀和六位小数。
    if paid:
        reason = f"画图回执CNY {cost:.6f}"
    elif ok and type(price) in (int, float) and 0 <= price <= 10000:
        reason = f"工作室估价CNY {price:.6f}"
    finance = getattr(brain, "finance", None)
    enabled = getattr(finance, "enabled", False)
    result = await record(
        brain,
        "画图",
        spec.get("engine") or "ark",
        group=spec.get("gid", ""),
        user=spec.get("uid", "") if spec.get("source") == "qq" else "",
        reply=reply or "art-" + str(rid),
        images=1 if ok else (0 if paid else None),
        switched=reason,
        selected=spec.get("model", ""),
        model=spec.get("model", "") if ok or paid else "",
        duration=elapsed(start),
        error="" if ok else "结果未确认" if status == "unknown" else "生成失败",
    )
    return not enabled or (isinstance(result, dict) and type(result.get("id")) is int)
