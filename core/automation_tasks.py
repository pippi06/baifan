"""自动化复用原来的业务方法。没有任意 URL、命令、模型提示或接收者输入。"""

from __future__ import annotations

from datetime import datetime, timedelta

from . import automation_hooks as jobs, behavior
from .automation_store import ACTIVE, TASKS


def metrics(db, day, zone):
    start = datetime.fromisoformat(day).replace(tzinfo=zone).timestamp()
    bounds = (start, start + 86400)
    messages = db._one(
        "SELECT count(*) AS n, sum(is_bot) AS sent, max(case when is_bot=0 and sid like 'g:%' then ts end) AS last, sum(case when is_bot=0 and sid like 'g:%' then 1 else 0 end) AS g FROM messages WHERE ts>=? AND ts<?",
        bounds,
    )
    m = db._one(
        "SELECT count(*) AS n FROM memories WHERE created>=? AND created<? AND archived=0",
        bounds,
    )
    usage = db.usage_by_source(day)
    return dict(
        day=day,
        received=messages["n"] - (messages["sent"] or 0),
        sent=messages["sent"] or 0,
        group=messages["g"] or 0,
        last=messages["last"],
        memories=m["n"],
        tokens=sum(db.usage_total(day)),
        calls=sum(int(x["calls"]) for x in usage),
    )


def expired(brain, stamp, expected=None):
    """用相同的截止时间和内容摘要在写事务中复查。"""
    db = brain.db
    keep = max(1, brain.ci("basic", "keep_days", 30))
    counts = []
    import hashlib

    h = hashlib.sha256()
    with db.transaction():
        for name, label, days in (
            ("messages", "聊天", keep),
            ("usage", "用量", 180),
            ("digests", "摘要", 14),
        ):
            total = 0
            h.update(name.encode())
            for row in db._conn.execute(
                f"SELECT rowid,* FROM {name} WHERE ts<? ORDER BY rowid",
                (stamp - days * 86400,),
            ):
                h.update(repr(tuple(row)).encode())
                total += 1
            counts.append(f"{label} {total} 条")
        extra = db.forgotten_excess(stamp - 180 * 86400)
        for row in extra:
            h.update(repr(tuple(row)).encode())
        counts.append(f"遗忘标记 {len(extra)} 条")
        counts += behavior.expired(brain, stamp, keep, h)
        if expected is not None:
            if h.hexdigest() != expected:
                raise ValueError("到期记录变化，请重新预览。")
            db.purge_messages(stamp - keep * 86400)
            db.purge_usage(stamp - 180 * 86400)
            db.purge_digests(stamp - 14 * 86400)
            db.purge_forgotten(stamp - 180 * 86400)
            behavior.purge(brain, stamp, keep)
    return "，".join(counts), h.hexdigest()


def next_at(now, at, days, consumed=False):
    hour, minute = map(int, at.split(":"))
    dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    for i in range(8):
        moment = dt + timedelta(days=i)
        if moment.weekday() in days and (
            i or (not consumed and moment + timedelta(minutes=1) > now)
        ):
            return (
                "今天 " if not i else "明天 " if i == 1 else moment.strftime("%m-%d ")
            ) + at
    return "暂无排期"


class Tasks:
    def plan(self, k, now, life=None):
        name, scope, cost, at, page = TASKS[k]
        b, o = self.brain, self.owner
        modules = o.modules
        enabled = True
        try:
            if k in ("reach", "share", "life", "dream", "summary", "purge"):
                enabled = bool(o.chat_active and b.enabled())
            if k == "life":
                enabled &= b.life_on()
                if life:
                    at = "明天换日后"
            elif k == "reach":
                enabled &= b.reach_on()
                nxt = max(now.timestamp(), getattr(b, "_reach_mark", 0) + 600)
                at = (
                    "约 "
                    + datetime.fromtimestamp(nxt, now.tzinfo).strftime("%H:%M")
                    + " 检查"
                )
            elif k == "share":
                enabled &= b.life_on() and b.cb("life", "share", False)
                at = (
                    "等待日程安排"
                    if not life or not life["share"]
                    else "今天已处理"
                    if life["shared"]
                    else "今天 " + life["share"][:5] + " 起"
                )
            elif k == "dream":
                enabled &= b.dream_on()
                at = f"每日 {min(18, max(0, b.ci('dream', 'hour', 4))):02d}:00 起 6 小时内"
            elif k == "summary":
                enabled &= b.cb("memory", "enabled", True)
            elif k == "purge":
                scope = f"聊天 {max(1, b.ci('basic', 'keep_days', 30))} 天，摘要 14 天，用量与遗忘标记 180 天"
            elif k == "rank":
                f = modules["fun"]
                enabled = f._enabled() and bool(f.c("rank", "daily_report", True))
                at = f"每日 {f.c('rank', 'report_time', '23:30')} 起"
                scope = f"允许播报且发言至少 {max(1, f.ci('rank', 'min_messages', 20))} 条的群"
            elif k in ("zone", "draft"):
                z = modules["qzone"].studio
                cfg = z.cfg
                enabled = z.active() and not cfg["paused"]
                if k == "draft":
                    enabled = (enabled and z.managed and cfg["use_share"] and cfg.get("autowrite", False)
                               and self.allows("zone"))
                else:
                    orders = sorted(
                        r["at"] for r in z.data["drafts"] if r["status"] == "scheduled"
                    )
                    at = (
                        orders[0].replace("T", " ")
                        if orders
                        else "撰文 " + cfg["window"]
                    )
                    scope = f"已排期 {len(orders)} 条，日上限 {cfg['limit']} 条"
                    enabled = enabled and bool(
                        orders or cfg["autowrite"] or cfg["mode"] in ("review", "auto")
                    )
            elif k == "photo":
                studio = modules["paint"].studio
                setting = studio.wardrobe.view()["life"]
                enabled = setting["mode"] != "manual" or bool(
                    modules.get("qzone") and modules["qzone"].studio.cfg["autopaint"]
                )
                at = (
                    "每日 " + setting["at"]
                    if setting["mode"] != "manual"
                    else "随空间草稿"
                )
                if setting["mode"] == "auto":
                    price = studio._models()[0]["price"]
                    if price:
                        cost = f"生活照预计 ¥{price} / 张，受自主额度约束"
        except (AttributeError, KeyError, TypeError, OSError, ValueError):
            enabled = False
        own = k not in self.data["disabled"]
        active = bool(enabled and self.allows(k))
        last = self.last(k)
        return dict(
            key=k,
            name=name,
            scope=scope,
            cost=cost,
            at=at,
            page=page,
            enabled=bool(enabled),
            on=own,
            active=active,
            held=bool(
                (k in ACTIVE and self.paused) or getattr(o, "vault_queued", False)
            ),
            last=last,
            running=any(t[0] == k for t in self.running.values()),
        )

    async def stats(self, day):
        data = await self.brain.db.run(metrics, self.brain.db, day, self.now().tzinfo)
        return data

    async def matches(self, rule, now):
        cond, n = rule["when"], rule["value"]
        today = now.date().isoformat()
        if cond == "always":
            return True
        if cond == "planned":
            from .flow_tasks280 import _planned
            return await self.brain.db.run(_planned,self.brain.db,today)
        if cond in ("photographed", "summarized", "fault"):
            return any(
                r["day"] == today
                and (
                    (cond == "fault" and r["status"] in ("failed", "unknown"))
                    or (
                        r["status"] == "ok"
                        and (
                            (cond == "photographed" and r["key"] == "photo")
                            or (cond == "summarized" and r["key"] == "summary")
                        )
                    )
                )
                for r in self.data["events"]
            )
        if cond == "budget":
            from .flow_tasks280 import _budget
            pct, _ = _budget(self.brain,today)
            return pct is not None and pct >= n
        if cond == "quiet":
            d = self.brain.db
            row = await d.run(
                d._one,
                "SELECT max(ts) AS last FROM messages WHERE is_bot=0 AND sid LIKE 'g:%'",
            )
            return bool(row and row["last"] and now.timestamp() - row["last"] >= 60 * n)
        data = await self.stats(today)
        return data["group" if cond == "busy" else "memories"] >= n

    async def perform(self, k, context, ticket):
        b, o = self.brain, self.owner
        now = self.now()
        stamp, day = now.timestamp(), now.date().isoformat()
        if not self.valid(ticket):
            return "skip", "任务已暂停。"
        if k == "report":
            snapshot = await self.stats(day)
            if not self.valid(ticket) or self.now().date().isoformat() != day:
                return "skip", "任务已暂停或日期变动，未保存旧简报。"
            snapshot.pop("last", None)
            self.data["reports"][day] = snapshot
            return "ok", "已保存本地简报，未外发。"
        if k == "brake":
            self.change("stop")
            return "ok", "主动行为已暂停，请由管理员恢复。"
        if k == "backup":
            from ..panel import vault

            return "ok", await (
                vault.manual(o) if context.get("stamp") else vault.scheduled(o)
            )
        if k == "clean":
            from ..panel import care

            result = await care.scheduled(o, context.get("cleanup"))
            if result["skipped"]:
                return "skip", "维护页尚未授权清理类别。"
            return (
                "failed" if result["failed"] else "ok",
                f"清理 {result['removed']} 项，失败 {result['failed']} 个。",
            )
        if k == "purge":
            counts, _ = await b.db.run(expired, b, context["stamp"], context["purge"])
            return "ok", "已清理" + counts
        if k == "draft":
            # 和工作流共用素材校验、模型提交复查和回执口径。暂停后即使立刻恢复也丢弃旧请求。
            from . import metering
            from .flow_tasks280 import _draft, _materials, _permission, _receipt_result, _result
            zone = self.generations["zone"]
            studio = o.modules["qzone"].studio

            def allowed():
                return (self.valid(ticket) and self.generations["zone"] == zone
                        and self.now().date().isoformat() == day and not _permission(self, "draft"))

            if not allowed() or studio.lock.locked() or await b.over_budget() or not allowed():
                return "skip", "空间工作室正忙、已暂停或预算不足。"
            snap = dict(day=day, materials=await _materials(studio, day))
            with metering.receipts(b, "空间") as rows:
                try:
                    result = await _draft(self, snap, allowed, lambda key: jobs.claim_public_material(self, key))
                except ValueError:
                    result = _result("unknown", "无法确认文案生成或保存结果，请核对空间草稿和账单。")
            result = _receipt_result(k, result, rows)
            return result["status"], result["note"]
        if k == "summary":
            from .flow_tasks280 import _allowed_sid
            await b._restore_backlog(stamp)
            idle = max(1, b.cf("memory", "idle_minutes", 5)) * 60
            for sid, s in list(b.sess.items()):
                if (
                    _allowed_sid(self,sid) and s.pending >= (15 if sid.startswith("g:") else 6)
                    and s.last_msg_ts
                    and stamp - s.last_msg_ts >= idle
                    and self.valid(ticket)
                ):
                    if await b._try_summarize(sid, s, stamp):
                        return "queued", "已交给记忆模块处理一个会话，结果另记。"
            return "skip", "没有达到冷场门槛的待整理会话，或模型暂不可用。"
        if k == "life":
            from . import metering
            from .flow_tasks280 import _permission, _receipt_result, _schedule

            def allowed():
                return (self.valid(ticket) and self.now().date().isoformat() == day
                        and not _permission(self, "life"))

            if not allowed() or await b.over_budget() or not allowed():
                return "skip", "暂停或预算不足。"
            with jobs.recheck(self, allowed), metering.receipts(b, "日程") as rows:
                result = await _schedule(self, day, allowed)
            result = _receipt_result(k, result, rows)
            return result["status"], result["note"]
        if k == "dream":
            if b._dreaming or await b.db.run(b.db.kv_get, "dream_day", "") == day:
                return "skip", "当天已处理或正在做梦。"
            if not self.valid(ticket) or b._dreaming or await b.over_budget():
                return "skip", "已暂停、正在处理或预算不足。"
            await b.db.run(b.db.kv_set, "dream_day", day)
            r = await b.dream_run(day)
            n = len(r["items"])
            status = "failed" if r["failed"] else "ok" if n else "skip"
            return status, f"整理 {n} 个对象，失败 {r['failed']} 个。"
        # 下列任务只运行原模块的到点检查。授权、名单、频次、排期和回执全部由原模块判断。
        if k == "rank":
            await o.modules["fun"]._bg_tick(report_only=True)
        elif k == "reach":
            await b.reach_tick(stamp, now, day)
        elif k == "zone":
            await o.modules["qzone"].bg_tick()
        elif k == "share":
            row = await b.db.run(b.db.life_get, day)
            if row and self.valid(ticket):
                await b._life_share(stamp, now, day, row)
        elif k == "photo":
            studio = o.modules["paint"].studio
            before = studio._attempt
            studio.tick()
            if before != studio._attempt and self.last(k)["id"] == ticket:
                return "queued", "已检查生活照额度及排期，生成回执另记。"
        else:
            raise ValueError("未知动作。")
        r = self.last(k)
        if r and r["id"] != ticket:
            return r["status"], r["note"]
        return "skip", "未到原定时段、已处理或未满足授权条件。没有额外发送。"
