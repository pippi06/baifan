"""白饭任务中心。原计划照旧，新增规则必须在管理面板明确启用。"""

from __future__ import annotations

import asyncio
import secrets
import time
from datetime import date
from astrbot.api import logger

from . import reach
from .flow_service280 import Workflow
from .automation_store import Journal, TASKS, ACTIVE, digest, validate
from .automation_tasks import Tasks, expired, next_at

_STALE = "预览已失效或执行范围有变化，请刷新后重新核对。"


class Automation(Workflow, Journal, Tasks):
    def __init__(self, owner):
        super().__init__(owner)
        self.clock = None
        self._tick_lock = asyncio.Lock()
        self._workers = set()
        self._flow_busy = set()

    def start(self):
        if self.clock is None and not self.error:
            # 生活档案加载完成后，只监听本次启动之后的新完成，不追发旧事件。
            for row in self.data.get("flows", {}).get("items", []):
                if row["enabled"] and row["live"]["trigger"]["type"] == "living":
                    row["seen"] = self.flow_baseline(row["live"])
                    row["after"] = max(row["after"], self.now().timestamp())
            self.clock = asyncio.create_task(self._loop())

    async def stop(self):
        self.closing = True
        if self.clock:
            self.clock.cancel()
            await asyncio.gather(self.clock, return_exceptions=True)
            self.clock = None
        active = [w for w in self._workers if w is not asyncio.current_task()]
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    async def _loop(self):
        while not self.closing and not self.error:
            try:
                if self.unsaved:
                    self.persist()
            except ValueError:
                pass
            try:
                if self.data["rules"] or self.data.get("flows", {}).get("items"):
                    await self.tick()
            except Exception as exc:
                logger.warning("[白饭] 自动化检查失败，类型 %s", type(exc).__name__)
            await asyncio.sleep(20)

    def badge(self):
        return dict(
            paused=self.paused,
            error=self.error,
            queued=bool(getattr(self.owner, "vault_queued", False)),
            running=sorted({TASKS[t[0]][0] for t in self.running.values()}),
            **self.flow_badge(),
        )

    async def execute(self, k, context=None, source="手动", claim=""):
        if not self.allows(k):
            raise ValueError("该任务已暂停，请核对自动化开关。")
        if any(job[0] == k for job in self.running.values()):
            raise ValueError("已有相同任务正在运行。")
        previous = self.last(k)
        token = self.begin(k, source, claim)
        if not token:
            raise ValueError("本次已经处理过。")
        status, note = "unknown", "上次工作中断，请核对实际结果，不会重发。"
        try:
            status, note = await self.perform(k, context or {}, token)
        except Exception as exc:
            logger.warning(
                "[白饭] %s 执行异常，类型 %s", TASKS[k][0], type(exc).__name__
            )
            status = (
                "unknown"
                if k in ACTIVE or k in ("backup", "clean", "purge")
                else "failed"
            )
            note = "未能确认完成，请检查对应模块的授权、执行记录和账单。"
        finally:
            # 原模块已经记录实际回执时，只留一份。
            row = self.last(k)
            if (
                row
                and row is not previous
                and row["id"] != token
                and row["status"] == status
                and row["note"] == note
            ):
                self.data["events"].remove(row)
            self.finish(token, status, note)
        return note

    async def _run_rule(self, k, claim):
        try:
            await self.execute(k, source="自定义", claim=claim)
        except Exception as exc:
            logger.warning("[白饭] 规则未启动，类型 %s", type(exc).__name__)

    async def tick(self, *, wait=False):
        if (
            self._tick_lock.locked()
            or self.error
            or self.closing
            or getattr(self.owner, "vault_queued", False)
        ):
            return
        async with self._tick_lock:
            now = self.now()
            day = now.date().isoformat()
            minute = now.hour * 60 + now.minute
            for r in sorted(
                self.data["rules"], key=lambda x: (x["action"] != "brake", x["at"])
            ):
                if not r["enabled"] or now.weekday() not in r["days"]:
                    continue
                claim = "rule-" + r["id"]
                if self.data["claims"].get(claim, "") >= day:
                    continue
                h, m = map(int, r["at"].split(":"))
                age = minute - h * 60 - m
                if age < 0:
                    continue
                k = r["action"]
                reason = ""
                status = "skip"
                limit = 0 if r["late"] == "skip" else 119
                generation = self.generations[k]
                try:
                    if age > limit:
                        reason = "错过执行时段，未补跑。"
                    elif not self.plan(k, now)["active"]:
                        reason = "任务已暂停、模块未启用或缺少授权。"
                    elif not await self.matches(r, now):
                        reason = "本次未满足规则条件。"
                    elif any(t[0] == k for t in self.running.values()):
                        reason = "已有同类任务在运行，未重复启动。"
                except Exception as exc:
                    logger.warning(
                        "[白饭] 规则条件检查失败，类型 %s", type(exc).__name__
                    )
                    status, reason = "failed", "条件检查失败，已跳过本次执行。"
                checked = self.now()
                if (
                    r not in self.data["rules"]
                    or self.closing
                    or checked.date() != now.date()
                ):
                    continue
                if not self.allows(k) or generation != self.generations[k]:
                    status, reason = "skip", "已暂停，未执行。"
                elif not 0 <= checked.hour * 60 + checked.minute - h * 60 - m <= limit:
                    status, reason = "skip", "错过执行时段，未补跑。"
                if reason:
                    self.put(k, status, reason, source="自定义", claim=claim)
                elif wait or k == "brake":
                    await self._run_rule(k, claim)
                else:
                    work = asyncio.create_task(self._run_rule(k, claim))
                    self._workers.add(work)
                    work.add_done_callback(self._workers.discard)
                    await asyncio.sleep(0)

            if self.data.get("flows", {}).get("items"):
                await self.flow_tick(wait=wait)

    def _binding(self, panel):
        name = panel.context.get_config().get("dashboard", {}).get("username")
        if (
            not isinstance(name, str)
            or not name.strip()
            or panel._closed
            or self.closing
            or not panel._session
        ):
            raise ValueError(_STALE)
        scope = self.owner.connection_scope
        return digest(
            [
                name,
                panel._session,
                panel._revision,
                str(self.path),
                repr(scope.active),
                scope.verified,
                self.data["revision"],
                self.owner.config,
                self.now().date().isoformat(),
                self.paused,
            ]
        )

    async def view(self, selected=""):
        now = self.now()
        day = now.date().isoformat()
        try:
            chosen = date.fromisoformat(selected or day)
        except (TypeError, ValueError):
            raise ValueError("日期格式无效。") from None
        if not 0 <= (now.date() - chosen).days <= 60:
            raise ValueError("仅可查看最近 61 天。")
        datekey = chosen.isoformat()
        life = await self.brain.db.run(self.brain.db.life_get, day)
        tasks = [self.plan(k, now, life) for k in TASKS if k != "brake"]
        events = []
        cal = {}
        for e in self.data["events"]:
            item = cal.setdefault(e["day"], dict(n=0, bad=0))
            item["n"] += 1
            item["bad"] += int(e["status"] in ("unknown", "failed"))
            if e["day"] == datekey:
                events.append(
                    dict(
                        e,
                        clock=now.fromtimestamp(e["ts"], now.tzinfo).strftime("%H:%M"),
                    )
                )
        for t in tasks:
            last = t["last"]
            if last:
                t["last"] = dict(
                    last,
                    clock=now.fromtimestamp(last["ts"], now.tzinfo).strftime(
                        "%m-%d %H:%M"
                    ),
                )
        rules = []
        for r in self.data["rules"]:
            consumed = self.data["claims"].get("rule-" + r["id"]) == day
            nxt = next_at(now, r["at"], r["days"], consumed)
            rules.append(dict(r, next=nxt if r["enabled"] else "已停用"))
        report = await self.stats(datekey)
        report.pop("last", None)
        return dict(
            **self.badge(),
            tasks=tasks,
            rules=rules,
            today=day,
            day=datekey,
            clock=now.strftime("%H:%M"),
            offset=self.brain.tz_hours,
            revision=self.data["revision"],
            calendar=cal,
            events=events,
            report=report,
            saved=self.data["reports"].get(datekey),
        )

    async def _impact(self, k, stamp):
        now = self.now()
        day = now.date().isoformat()
        b = self.brain
        t = self.plan(k, now)
        args = {"stamp": stamp}
        scopes = []
        details = []
        if k in ACTIVE or k == "draft":
            route = b._route_path
            scopes.append(await asyncio.to_thread(lambda: digest(route.read_bytes().hex()) if route.is_file() else ""))
            details.append(
                "只检查原有授权、时段与次数，未到时间或已处理会跳过。"
                if k in ACTIVE
                else "不读取群聊原文，不发布。"
            )
        if k == "clean":
            from ..panel import care

            plan = await care.preview(self.owner)
            args["cleanup"] = plan["digest"]
            scopes.append(plan["digest"])
            details.extend(
                f"{r['label']} · {r['count']} 个，{r['bytes']} 字节"
                for r in plan["rows"]
            )
            if not plan["allowed"]:
                details.append("维护页尚未授权自动清理。")
        elif k == "purge":
            counts, args["purge"] = await b.db.run(expired, b, stamp)
            scopes.append(args["purge"])
            details.append(counts)
        elif k == "reach":
            book = await b.db.run(reach.load, b.db, reach.LIST_KEY)
            scopes.append(book)
            details.append(
                f"名单中开启主动联系的有 {sum(1 for v in book.values() if isinstance(v, dict) and v.get('on'))} 人。本次至多联系一人。"
            )
        elif k in ("share", "rank"):
            if k == "rank" and "fun" in self.owner.modules:
                fun = self.owner.modules["fun"]
                await fun._load_umos()
                targets = sorted(
                    g for g, u in list(fun.umos.items()) if fun._allowed(g)
                )
                scopes.append([targets, fun.group_rules])
            else:
                targets = sorted(
                    x[2:]
                    for x, s in b.sess.items()
                    if x.startswith("g:")
                    and s.umo
                    and b.group_allowed(x[2:])
                    and stamp - s.last_msg_ts <= 21600
                )
                row = await b.db.run(b.db.life_get, day)
                scopes.append([targets, dict(row) if row else {}])
            details.append(
                "候选群号尾号 "
                + ("、".join("…" + str(x)[-4:] for x in targets[:30]) or "暂无")
                + f"（共 {len(targets)} 个），发送前再核对名单与门槛。"
            )
        elif k in ("zone", "draft") and "qzone" in self.owner.modules:
            s = self.owner.modules["qzone"].studio
            scopes.append(s._revision())
            if k == "draft":
                scopes.append(
                    [
                        m["id"]
                        for m in (await s.materials())[0]
                        if m["id"].startswith("d:")
                    ]
                )
            details.append(
                "仅使用获准的生活分享素材。"
                if k == "draft"
                else "按空间管理中已确认的可见范围处理。已提交的发布无法撤回。"
            )
        elif k == "photo" and "paint" in self.owner.modules:
            s = self.owner.modules["paint"].studio
            scopes.append(s._stamp())
        elif k == "backup":
            details.append(
                "备份全部白饭账号，含聊天、记忆、配置及相册。本次为手动副本，不轮换已有备份。"
            )
        elif k == "dream":
            details.append("每个本地日最多一次，可能归并和归档记忆。")
        elif k == "summary":
            details.append("只处理一个达到冷场门槛的会话。")
        elif k == "life":
            details.append("只在今天没有日程时生成。")
        can = t["active"] and not t["running"]
        if not can:
            details.append("任务已停用、未获授权或正在运行，需先处理。")
        return (
            dict(
                task=t["name"],
                scope=t["scope"],
                cost=t["cost"],
                details=details,
                can=can,
            ),
            args,
            digest([scopes, can, t["scope"], t["cost"]]),
        )

    async def handle(self, panel, data):
        op = data["action"].removeprefix("automation_")
        keys = set(data) - {"action", "session"}
        if op == "get" and keys <= {"day"}:
            return await self.view(data.get("day", ""))
        if op == "stop" and not keys:
            self.change("stop")
            return dict(
                **self.badge(), message="已暂停新的主动行为。已提交的请求无法撤回。"
            )
        if self.error or getattr(self.owner, "vault_queued", False):
            raise ValueError(self.error or "正在等待恢复，当前操作已暂停。")
        if (
            type(data.get("revision")) is not int
            or data["revision"] != self.data["revision"]
        ):
            raise ValueError(_STALE)
        k = data.get("key")
        if type(k) is not str or k not in TASKS or k == "brake":
            raise ValueError("任务不存在。")
        ticket = self._binding(panel)
        pool = panel.__dict__.setdefault("_automation_previews", {})
        if op == "preview" and keys == {"revision", "key"}:
            stamp = time.time()
            info, _, signature = await self._impact(k, stamp)
            if ticket != self._binding(panel):
                raise ValueError(_STALE)
            token = secrets.token_urlsafe(24)
            while len(pool) >= 24:
                pool.pop(next(iter(pool)))
            pool[token] = (ticket, k, time.monotonic() + 120, signature, stamp)
            return dict(**info, token=token)
        if data.get("confirm") is not True:
            raise ValueError("请先核对执行影响。")
        common = {"revision", "key", "confirm"}
        if op == "run" and keys == common | {"token"} and type(data["token"]) is str:
            entry = pool.pop(data["token"], None)
            if not entry or entry[:2] != (ticket, k) or entry[2] <= time.monotonic():
                raise ValueError(_STALE)
            info, ctx, sig = await self._impact(k, entry[4])
            if (
                not info["can"]
                or sig != entry[3]
                or ticket != self._binding(panel)
                or entry[2] <= time.monotonic()
            ):
                raise ValueError(_STALE)
            worker = asyncio.create_task(self.execute(k, ctx))
            self._workers.add(worker)
            worker.add_done_callback(self._workers.discard)
            return dict(message=await asyncio.shield(worker))
        if op in ("disable", "enable", "resume") and keys == common:
            self.change(op, k)
            return dict(
                message="已恢复主动行为，单独停用的任务保持停用。"
                if op == "resume"
                else "任务开关已保存。"
            )
        if op in ("save", "remove") and keys == common | {"rule"}:
            r = validate(data["rule"])
            claims = dict(self.data["claims"])
            saved = self.data["rules"]
            others = [x for x in saved if x["id"] != r["id"]]
            if r["id"] and len(others) == len(saved):
                raise ValueError(_STALE)
            if op == "save":
                if r["enabled"] and self.flow_has_rule(r):
                    raise ValueError("已启用的工作流在同一时段执行相同动作，请先暂停其中一项。")
                if len(others) >= 32:
                    raise ValueError("最多保留 32 条规则。")
                if any(
                    r["enabled"]
                    and x["enabled"]
                    and x["at"] == r["at"]
                    and x["action"] == r["action"]
                    and set(r["days"]) & set(x["days"])
                    for x in others
                ):
                    raise ValueError("同一时间已安排相同动作，请调整星期或时间。")
                r["id"] = r["id"] or secrets.token_hex(8)
                if r["enabled"]:
                    self.flow_share_claim(r)
                others.append(r)
            elif not r["id"]:
                raise ValueError(_STALE)
            self.data["rules"] = others
            self.data["revision"] += 1
            try:
                self.persist()
            except Exception:
                self.data["rules"] = saved
                self.data["claims"] = claims
                self.data["revision"] -= 1
                raise
            return dict(
                message="规则已删除。"
                if op == "remove"
                else "规则已保存。每条规则每天最多执行一次。"
            )
        raise ValueError("无效的操作。")
