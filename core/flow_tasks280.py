"""工作流的真实数据与动作。取数不占用名额，执行只走现有模块的授权入口。"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import math
import re
import sqlite3

from . import agenda, automation_hooks as jobs, metering
from .automation_store import TASKS, digest
from .flow_graph280 import test_key

_MODEL = {"summary": "记忆整理", "life": "日程", "draft": "空间"}
_KINDS = {*_MODEL, "brake", "report", "photo"}
_UNAVAILABLE = "暂时无法核对模块设置，请检查数据和授权。"
_CHANGED = "已暂停或授权、账号、日期发生变化，未继续执行。"
_ERRORS = (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error)


def _result(status, note, *, ref="", cost=""):
    return dict(status=status, note=note, cost=cost, ref=ref)


def _budget(brain, day):
    finance = getattr(brain, "finance", None)
    if not finance or not finance.enabled:
        return None, "财务统计未启用。"
    cfg = (finance._config or {}).get("budget", {})
    state = finance._state or {}
    if not cfg.get("enabled") or state.get("restored"):
        return None, "未启用月预算或已临时解除本月限制。"
    if state.get("month") != day[:7]:
        return None, "预算数据不是当前月份。"
    if not cfg.get("currency") or cfg["currency"] != state.get("currency") or state.get("incomplete"):
        return None, "存在未计价请求或预算币种无法对照。"
    value = state.get("percent")
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        return None, "没有可核对的月预算比例。"
    return value, ""


def _allowed_sid(auto, sid):
    from .identity import SESSION_ID
    if not SESSION_ID.fullmatch(sid):
        return False
    b, group, key = auto.brain, sid.startswith("g:"), sid[2:]
    route = auto.owner.modules.get("route")
    return bool(auto.owner.chat_active and route and not getattr(route, "_save_error", False)
                and not getattr(route, "_readonly", False) and route.allowed("groups" if group else "people", key)
                and (b.group_allowed(key) if group else b.private_allowed()))


def _permission(auto, kind, sid=""):
    if kind in _KINDS and (not auto.allows(kind) or kind in auto.data["disabled"]):
        return TASKS[kind][0] + "已在自动化中心停用。"
    b, owner = auto.brain, auto.owner
    if kind == "life" and not (owner.chat_active and b.enabled() and b.life_on()):
        return "请在日程与生活开启日程，并确认聊天模块已启用。"
    if kind == "summary":
        if not _allowed_sid(auto, sid):
            return "该会话不在聊天或分流允许范围，请核对群聊或私聊权限。"
        if not b.cb("memory", "enabled", True):
            return "请在记忆设置启用记忆整理。"
    if kind in ("draft", "materials"):
        zone = getattr(owner.modules.get("qzone"), "studio", None)
        if not zone or not zone.active() or not zone.managed or zone.cfg["paused"] or not auto.allows("zone"):
            return "空间工作室未接管、已暂停或连接不可用。"
        if not zone.cfg["use_share"]:
            return "请在空间工作室授权使用公开日程素材。"
        if kind == "draft" and not zone.cfg["autowrite"]:
            return "请在空间工作室开启「定时调用模型写文案」。"
    return ""


def _session(db, sid):
    """只查这一会话。计数与最后一条人话使用同一次读取，不恢复整个积压队列。"""
    with db.serialized():
        ptr = int(db.kv_get(f"sum_ptr:{sid}", "0") or 0)
        row = db._one("SELECT COUNT(CASE WHEN id>? THEN 1 END) AS n, MAX(id) AS last, MAX(ts) AS ts "
                      "FROM messages WHERE sid=? AND is_bot=0", (ptr, sid))
    return dict(sid=sid, ptr=ptr, count=row["n"], last=row["last"], ts=row["ts"])


def _planned(db, day):
    # 单有管理员提前锁定的安排仍须补齐其余时段。与原日程生成器共用预排标记。
    with db.serialized():
        return bool(db.life_get(day) and db.kv_get(agenda.PENDING + day) != "1")


def _minutes(now, stamp):
    if stamp is None or stamp > now.timestamp():
        return None
    return int((now.timestamp() - stamp) // 60)


def _count(db, now, key, group):
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if key == "memories":
        return db._one("SELECT COUNT(*) AS n FROM memories WHERE created>=? AND created<? AND archived=0",
                       (start, start + 86400))["n"]
    scope, args = ("sid=?", ("g:" + group,)) if group else ("sid LIKE 'g:%'", ())
    sql = " FROM messages WHERE is_bot=0 AND " + scope
    if key == "busy":
        return db._one("SELECT COUNT(*) AS n" + sql + " AND ts>=? AND ts<?",
                       (*args, start, start + 86400))["n"]
    return _minutes(now, db._one("SELECT MAX(ts) AS ts" + sql, args)["ts"])


async def _materials(studio, day):
    # 公开日程的素材编号已经包含指纹。群摘要、个人经历及手写日记都不在此入口。
    rows, _, _ = await studio.materials()
    return sorted({m["id"] for m in rows if m["group"] == "" and m.get("recent", True)
                   and re.fullmatch("d:" + day + ":[a-f0-9]{20}", m["id"])})


def _photo_setup(studio):
    """试演不打开懒加载的写账本，也不调用会生成财务动作日志的 _auto_ready。"""
    view = studio.wardrobe.view()
    life = view["life"]
    setup = dict(mode=life["mode"], at=life["at"], rev=view.get("rev", ""))
    if not studio._active() or life["mode"] not in ("auto", "draft"):
        return setup, "请在画图工作室设置生活照排期。"
    if life["mode"] == "draft":
        return setup, ""
    scope = studio.owner.connection_scope
    consent = studio._consent
    note = "请在画图工作室重新确认生活照的账号、额度、默认模型和自主画图授权。"
    if not (scope.active and scope.verified and not getattr(scope, "_shared", False)
            and studio._configured() and consent.is_file() and not consent.is_symlink()):
        return setup, note
    book = studio._book
    if book is not None:
        cfg = book.settings()
    else:
        from ..modules.paint.book import _validate_policy

        path = studio.paint.data_dir / "art.sqlite3"
        if path.is_symlink() or not path.is_file():
            return setup, note
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
            cfg = _validate_policy(json.loads(db.execute("SELECT document FROM policy WHERE id=1").fetchone()[0]))
    price = studio._models()[0]["price"]
    setup.update(price=price, stamp=studio._auto_stamp(life, cfg=cfg))
    if (not price or not cfg["per_auto"] or not cfg["daily"]
            or json.loads(consent.read_text("utf-8")) != setup["stamp"]):
        return setup, note
    return setup, ""


async def snapshot(auto, g):
    """只查图上需要的数值，不把素材、记忆正文、凭证或聊天内容带到图上。"""
    now, db = auto.now(), auto.brain.db
    day = now.date().isoformat()
    facts, issues, reasons = {}, [], {}
    costs = {k: "可能调用一次模型，价格未知" for k in _MODEL}
    blocked = {}
    snap = dict(day=day, trigger=g.get("trigger", {}), facts=facts, issues=issues, costs=costs, reasons=reasons,
                blocked=blocked)
    permissions = {}

    async def read(node, test):
        key = test["key"]
        if key in ("previous", "completed", "issues"):
            return
        label = test_key(test)
        group, sid = test.get("group", ""), test.get("sid", "")
        kind = {"pending": "summary", "idle": "summary"}.get(key, key)
        note = _permission(auto, kind, sid)
        if group and not _allowed_sid(auto, "g:" + group):
            note = "指定群不在聊天或分流允许范围。"
        if note:
            issues.append(dict(id=node["id"], note=note))
            reasons[label] = note
            facts[label] = None
            return
        if kind in _KINDS:
            permissions[kind] = auto.generations[kind]
        if label in facts:
            return
        if key in ("quiet", "busy", "memories"):
            value = await db.run(_count, db, now, key, group)
        elif key in ("pending", "idle", "summary"):
            if "session" not in snap:
                snap["session"] = await db.run(_session, db, sid)
            row = snap["session"]
            facts.update(pending=row["count"], idle=_minutes(now, row["ts"]))
            if facts["idle"] is None:
                reasons["idle"] = "该会话没有可核对的最后发言时间。"
            if (row["count"] < (15 if sid.startswith("g:") else 6)
                    or (facts["idle"] or 0) < max(1, auto.brain.cf("memory", "idle_minutes", 5))):
                blocked["summary"] = "该会话尚未达到原记忆整理的积压或空闲门槛。"
            return
        elif key in ("materials", "draft"):
            if "materials" not in snap:
                studio = auto.owner.modules["qzone"].studio
                snap["materials"] = await _materials(studio, day)
                snap["zone"] = digest([studio.cfg, auto.generations["zone"]])
                facts["materials"] = len(snap["materials"])
                if any(set(snap["materials"]).intersection(d["materials"]) for d in studio.data["drafts"]):
                    blocked["draft"] = "同一素材已有草稿。"
                elif any("flow-src-" + digest(k) in auto.data["claims"] for k in snap["materials"]):
                    blocked["draft"] = "该素材已有工作流领取。"
                elif len(studio.data["drafts"]) >= 80:
                    blocked["draft"] = "空间草稿箱已满。"
            return
        elif key in ("planned", "life"):
            facts["planned"] = await db.run(_planned, db, day)
            return
        elif key in ("photographed", "summarized", "fault"):
            today = [e for e in auto.data["events"] if e["day"] == day]
            if key == "fault":
                value = sum(e["status"] in ("unknown", "failed") for e in today)
            else:
                task = "photo" if key == "photographed" else "summary"
                value = any(e["key"] == task and e["status"] == "ok" for e in today)
        elif key == "budget":
            value, note = _budget(auto.brain, day)
        elif key == "photo":
            studio = getattr(auto.owner.modules.get("paint"), "studio", None)
            setup, note = _photo_setup(studio) if studio else ({}, "请先启用画图工作室。")
            snap["photo"] = setup
            price = setup.get("price")
            costs[key] = ("只生成文字方案，不调用画图接口" if setup.get("mode") == "draft" else
                          f"预计 1 张，¥{price}" if price else "预计 1 张，价格未知")
            if note:
                issues.append(dict(id=node["id"], note=note))
            elif (studio.paint.now().strftime("%H:%M") != setup["at"]
                  or now.strftime("%H:%M") != snap["trigger"].get("at")
                  or now.weekday() not in snap["trigger"].get("days", ())):
                blocked["photo"] = "当前不是生活照和流程的原定分钟。"
            return
        else:
            return
        facts[label] = value
        if value is None:
            reasons[label] = note or "没有可核对的最近发言时间。"

    for node in g["nodes"]:
        kind = node["kind"]
        for test in (node["tests"] if kind == "if" else [dict(key=kind, sid=node.get("sid", ""))]):
            try:
                await read(node, test)
            except _ERRORS:
                issues.append(dict(id=node["id"], note=_UNAVAILABLE))
                if kind == "if":
                    label = test_key(test)
                    reasons[label] = _UNAVAILABLE
                    facts[label] = None
    # 与执行路径共用本地预算判断。over_budget 只读用量和内存月账，使用 simulate=True。
    paid = {n["kind"] for n in g["nodes"] if n["kind"] in _MODEL and n["kind"] in permissions}
    if paid and await auto.brain.over_budget():
        blocked.update({k: "预算不足，未提交模型请求。" for k in paid})
    snap["permissions"] = permissions
    snap["signature"] = digest([day, permissions, issues, snap.get("zone"), snap.get("session"),
                                snap.get("materials"), snap.get("photo"), facts.get("planned"), blocked,
                                getattr(getattr(auto.brain, "finance", None), "_revision", None)])
    return snap


async def _summary(auto, node, snap, allowed):
    b, sid = auto.brain, node["sid"]
    sample = snap.get("session")
    if not sample or sample["sid"] != sid:
        return _result("skip", "未锁定同一会话，未提交整理。")
    minimum = 15 if sid.startswith("g:") else 6
    idle = max(1, b.cf("memory", "idle_minutes", 5)) * 60
    gap = max(1, b.ci("memory", "min_interval_min", 20)) * 60

    async def ready():
        if not allowed():
            return False
        current = await b.db.run(_session, b.db, sid)
        sess = b.sess.get(sid)
        stamp = max(current["ts"] or 0, getattr(sess, "last_msg_ts", 0))
        return (sample == current and current["count"] >= minimum and stamp
                and auto.now().timestamp() - stamp >= idle and allowed())

    if not await ready():
        return _result("skip", "会话已变化或未达到原记忆整理的积压、空闲门槛。")
    sess = b.sess.get(sid)
    pid = str(b.c("memory", "provider_id", "") or "").strip()
    if await b.llm.is_paused(getattr(sess, "umo", "") or None, pid) or await b.db.run(b._summary_paused, sid):
        return _result("skip", "模型线路或此页整理正在退避。")
    if not await ready():
        return _result("skip", "会话或授权发生变化，没有改选其他会话。")
    sess = b.sess.get(sid)
    if (sid in b._summing or sid in b._auto_summaries or len(b._auto_summaries) >= 2
            or (sess and (sess.summarizing or auto.now().timestamp() - sess.last_summary_ts < gap))):
        return _result("skip", "该会话仍在冷却或整理任务已占用。")
    # 用实际协程返回值与同一会话的提交指针作回执，不读取全局最后一条整理事件。
    b._auto_summaries.add(sid)
    try:
        count = await b.summarize(sid, authorize=ready, commit_allowed=allowed)
        if count == b.BUSY:
            return _result("skip", "会话恢复发言、被占用或授权已变化，未提交整理结果。")
        if type(count) is not int or count < 0:
            return _result("failed", "该会话整理未成功，请核对模型记录和积压页。")
        ptr = int(await b.db.run(b.db.kv_get, "sum_ptr:" + sid, "0"))
        if ptr <= sample["ptr"]:
            return _result("skip", "该页未提交，尚未形成有效进度。")
        return _result("ok", f"已提交指定会话的一段整理，更新 {count} 条记忆。")
    finally:
        b._auto_summaries.discard(sid)


async def _draft(auto, snap, allowed, claim):
    studio = auto.owner.modules["qzone"].studio
    if studio.lock.locked():
        return _result("skip", "空间工作室正忙。")
    async with studio.lock:
        ids = await _materials(studio, snap["day"])
        if not ids:
            return _result("skip", "今天没有已授权的公开日程素材。")
        if ids != snap.get("materials"):
            return _result("skip", "公开日程素材已变化，请重新预览。")
        key = ids[0]
        drafts = studio.data["drafts"]
        if any(key in row["materials"] for row in drafts):
            return _result("skip", "同一素材已有草稿，未重复撰文。")
        if len(drafts) >= 80:
            return _result("skip", "空间草稿箱已满。")
        if not allowed():
            return _result("skip", _CHANGED)
        if not claim(key):
            return _result("skip", "当天该素材已领取，未重复撰文。")
        if not allowed():
            return _result("skip", _CHANGED)
        row = dict(images=[], materials=[key])
        revoked = False

        async def same_material():
            nonlocal revoked
            revoked = not allowed() or ids != await _materials(studio, snap["day"]) or not allowed()
            return not revoked

        try:
            with jobs.recheck(auto, allowed, same_material):
                row["text"] = await studio._write(row)
        except ValueError as exc:
            if revoked:
                return _result("skip", "素材或授权已变动，未提交撰文请求。")
            if str(exc) == "本次没有合适的文案。":
                return _result("skip", "模型没有给出可保存的空间文案。")
            raise
        if not allowed() or ids != await _materials(studio, snap["day"]) or not allowed():
            return _result("skip", "撰文后授权或素材变化，未保存草稿。")
        # _save 默认创建待审核草稿。绝不调用排期、配图或发布入口。
        stored = await studio._save(row)
        if (stored.get("status") != "draft" or stored.get("at") or stored.get("materials") != [key]
                or not stored.get("id")):
            return _result("unknown", "草稿回执不匹配，请在空间工作室核对。")
        return _result("ok", "已保存待审核的文字草稿，未排期、未发布。", ref=stored["id"])


async def _photo(auto, snap, allowed):
    studio = auto.owner.modules["paint"].studio
    setup, note = _photo_setup(studio)
    if note or setup != snap.get("photo"):
        return _result("skip", note or "生活照排期或授权已改变。")
    trigger = snap.get("trigger", {})

    def on_time():
        now = studio.paint.now()
        return (allowed() and now.date().isoformat() == snap["day"] and now.strftime("%H:%M") == setup["at"]
                and trigger.get("type") == "clock" and trigger.get("late") == "skip"
                and trigger.get("at") == auto.now().strftime("%H:%M")
                and auto.now().weekday() in trigger.get("days", ()))

    if not on_time():
        return _result("skip", "当前不是生活照和流程原定分钟，不补跑。")
    before = studio._draft_day
    loop = asyncio.get_running_loop()
    receipt = loop.create_future()
    ticket = studio.tick(flow_guard=on_time, flow_receipt=receipt)
    if setup["mode"] == "draft" and before != studio._draft_day == snap["day"]:
        return _result("ok", "原排期已创建生活照文字方案，未调用画图接口。")
    if not ticket:
        return _result("skip", "生活照已处理或未通过原排期、授权和用量检查。")
    # 只跟踪本次入队单号。独立队列的其它画图任务不能替本步确认。
    rid = ticket["items"][0]["id"]
    end = loop.time() + 120
    while True:
        row = studio.book.get(rid)
        if (row["id"] != rid or row["source"] != "auto" or row["purpose"] != "life"
                or row["day"] != snap["day"]):
            return _result("unknown", "生活照回执与本次排期不匹配，请核对画图账本。", ref=rid)
        state, cost = row["status"], row.get("cost")
        amount = "画图账本价格未知" if cost is None else f"画图账本 ¥{cost}"
        if state == "done":
            # 画图账本先完成，全局月预算稍后才更新。等本单结算后才能启动下一步付费动作。
            if not receipt.done() and studio._worker:
                await asyncio.wait((receipt, studio._worker), timeout=max(0, end - loop.time()),
                                   return_when=asyncio.FIRST_COMPLETED)
            if not receipt.done() or receipt.result() != (rid, True):
                return _result("unknown", "图片已生成，财务回执未确认，请核对账单，不自动重发。", ref=rid, cost=amount)
            return _result("ok", "画图账本已确认本次生活照。", ref=rid, cost=amount)
        if state == "cancelled":
            return _result("skip", "排期或授权已变化，生活照已取消。", ref=rid)
        if state not in ("queued", "running"):
            return _result("failed" if state == "failed" else "unknown",
                           "生活照未确认成功，请核对画图账本。", ref=rid, cost=amount)
        if not studio._worker or studio._worker.done() or loop.time() >= end:
            return _result("queued", "本次排期仍待画图回执，不继续后续步骤。", ref=rid)
        await asyncio.wait((studio._worker,), timeout=.25)


async def _run(auto, node, snap, allowed, claim):
    kind, day, b = node["kind"], snap["day"], auto.brain
    if kind == "brake":
        auto.change("stop")
        return _result("ok", "已紧急暂停主动行为与工作流，需管理员恢复。")
    if kind == "report":
        stats = await auto.stats(day)
        if not allowed():
            return _result("skip", _CHANGED)
        stats.pop("last", None)
        auto.data["reports"][day] = stats
        return _result("ok", "已保存本账号当日本地简报，未外发。", ref=day)
    if kind == "photo":
        return await _photo(auto, snap, allowed)
    if await b.over_budget():
        return _result("skip", "预算不足，未提交模型请求。")
    if not allowed():
        return _result("skip", _CHANGED)
    if kind == "summary":
        return await _summary(auto, node, snap, allowed)
    if kind == "draft":
        return await _draft(auto, snap, allowed, claim)
    return await _schedule(auto, day, allowed)


async def _schedule(auto, day, allowed):
    from .chat.schedule import automatic_day
    b = auto.brain
    if await b.db.run(_planned, b.db, day):
        return _result("skip", "今天已有日程，未覆盖。")
    if not allowed():
        return _result("skip", _CHANGED)
    now = auto.now()
    stamp = b._life_stamp()
    if stamp is None or not await automatic_day(
        b, now.timestamp(), now, day, b.life_generate, lambda: allowed() and stamp == b._life_stamp()
    ):
        return _result("skip", "日程未生成，请核对重试间隔、次数、线路或预算。")
    if not await b.db.run(_planned, b.db, day):
        return _result("unknown", "未找到对应日期的日程回执，请核对。")
    return _result("ok", "今天的日程已保存。", ref=day)


def _cost(rows):
    ids = [str(row["id"]) for row in rows if type(row["id"]) is int]
    tag = "原财务流水 " + "、".join(ids) + "，" if ids else ""
    if (rows and all(row["complete"] and row["currency"] == "CNY"
                     and type(row["cost"]) in (int, float) for row in rows)):
        return tag + f"计价 ¥{sum(r['cost'] for r in rows):.6f}"
    return tag + "价格未知"


def _receipt_result(kind, result, rows):
    """按本次实际模型请求的回执判断，避免把已提交且可能计费的任务写成未执行。"""
    if any(r.get("needs_ledger") and type(r["id"]) is not int for r in rows):
        return _result("unknown", "模型已提交，财务流水未确认，请核对账单，不自动重发。", ref=result.get("ref", ""))
    if rows and not rows[-1]["ok"]:
        return (_result("unknown", "模型请求超时或回执不明，不自动重发，请核对账单。")
                if rows[-1]["uncertain"] else _result("failed", "模型未返回有效结果，请核对原任务记录。"))
    if rows and kind in ("life", "draft", "summary") and result["status"] == "skip":
        return _result("unknown", f"已提交{_MODEL[kind]}请求但未确认成功保存，不自动重发，请核对原记录。")
    return result


async def perform(auto, node, snap, guard, claim):
    """先领取原任务的持久化票据。外部请求发生中断时不重试，也不把排队算作完成。"""
    kind, sid = node["kind"], node.get("sid", "")
    if kind not in _KINDS:
        raise ValueError("未知的工作流动作。")
    ticket = ""

    def allowed():
        if (not guard() or auto.paused or not auto.allows(kind)
                or auto.now().date().isoformat() != snap["day"]
                or auto.generations[kind] != snap["permissions"].get(kind)
                or ticket and not auto.valid(ticket) or _permission(auto, kind, sid)):
            return False
        if kind == "draft":
            studio = auto.owner.modules["qzone"].studio
            return digest([studio.cfg, auto.generations["zone"]]) == snap.get("zone")
        return True

    if not allowed():
        return _result("skip", _CHANGED)
    if any(job[0] == kind for job in auto.running.values()):
        return _result("skip", "同类任务已在运行，未重复提交。")
    ticket = auto.begin(kind, "工作流")
    if not ticket:
        return _result("skip", "未领取原任务执行凭据。")
    result = _result("unknown", "动作被中断或回执不完整，请核对原任务记录。")
    with jobs.recheck(auto, allowed), metering.receipts(auto.brain, _MODEL.get(kind)) as rows:
        try:
            if allowed():
                result = await _run(auto, node, snap, allowed, claim)
            else:
                result = _result("skip", _CHANGED)
        except Exception:
            # 第三方异常可能包含素材、凭证和消息原文，日志只保存固定分类。
            if kind not in _MODEL and kind != "photo":
                result = _result("failed", "本地操作失败，请检查存储。")
        finally:
            result = _receipt_result(kind, result, rows)
            status = result["status"]
            if kind == "photo" and status == "ok" and snap["photo"]["mode"] == "draft":
                status = "draft"
            auto.finish(ticket, status, result["note"])
    if kind in _MODEL and (rows or result["status"] in ("ok", "unknown", "failed")):
        result["cost"] = _cost(rows)
    return result
