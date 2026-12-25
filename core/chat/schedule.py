"""生活日程、群分享和日程指令。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

from astrbot.api import logger
from .. import automation_hooks as jobs

from .. import agenda, behavior, life, life_owner, markers, memory, myself, outbound
from ..llm import ModelFailure
from ..metering import receipts, workflow_request
from ..util import now_local

from .language import SPEAKABLE, WEEKDAYS
from .round_settings import ReplySettings, job_settings


def _mentioned_people(db, text):
    """仅在准备群分享时扫描持久化昵称，避免内存回收或改名导致跨群分享。"""
    found = set()
    for row in db.all_people():
        aliases = json.loads(row["aliases"]) if row["aliases"] != "[]" else []
        if not isinstance(aliases, list) or not all(isinstance(x, str) for x in aliases):
            raise ValueError("联系人旧昵称格式异常")
        if any(len(name) >= 2 and name in text for name in (row["name"], *aliases)):
            found.add(row["uid"])
    return found


def _flow_session_ok(brain, sid):
    """工作流补日程只可借用当前仍获准的会话。没有合适会话时用原默认人格。"""
    if not sid or not workflow_request(brain, "日程"):
        return True
    from ..flow_tasks280 import _allowed_sid
    service = jobs.manager(brain)
    return bool(service and _allowed_sid(service, sid))


async def automatic_day(brain, now, dt, today, generate, allowed):
    """定时检查、旧规则和工作流共用每日失败上限。手动重排仍直接走 life_generate。"""
    fails = getattr(brain, "_life_fails", {})
    key = "life_fail281:" + today

    def ready():
        day, ts = getattr(brain, "_life_try", ("", 0))
        return (fails.get(today, 0) < 3 and (day != today or now - ts >= 600)
                and today not in getattr(brain, "_planning", ()) and allowed())

    if not ready():
        return False
    # 管理员重启后可能先手动排过一次，因此内存已有计数也要和持久化次数取较大值。
    saved = await brain.db.run(brain.db.kv_get, key, "0")
    if saved in ("1", "2", "3"):
        fails[today] = max(fails.get(today, 0), int(saved))
    # 读取期间另一个入口可能已开始或完成安排。
    if not ready():
        return False
    before = fails.get(today, 0)
    success = False
    with receipts(brain, "日程", workflow=False) as rows:
        try:
            success = await generate(now, dt, today)
            return success
        finally:
            # 已提交后被取消或停用也可能计费。预算、授权拦截和鉴权错误不消耗重试。
            if not success and rows and (rows[-1]["ok"] or rows[-1]["uncertain"]):
                fails[today] = max(fails.get(today, 0), before + 1)
            count = fails.get(today, 0)
            if count > before:
                await brain.db.run(brain.db.kv_set, key, str(min(count, 3)))


class DailyLife:
    # ------------------------------------------------------------------
    # 她自己的日子
    # ------------------------------------------------------------------

    def life_on(self) -> bool:
        return self.cb("life", "enabled", True)

    def _life_stamp(self, channel=""):
        """暂停即废弃在途结果。群、私聊单独切换时，不影响对方或正在安排的日程。"""
        if not self.life_on() or (channel and not self.cb(channel, "share", channel == "reach")):
            return None
        epochs = getattr(self, "_life_epochs", {})
        return epochs.get("life.enabled", 0), epochs.get(channel + ".share", 0) if channel else 0

    def _life_authorizer(self, stamp, channel="", *, sid=None):
        """网关在解析线路后以及尝试备用模型前再次核对开关。"""
        async def authorize():
            return stamp is not None and stamp == self._life_stamp(channel) and _flow_session_ok(self, sid)

        return authorize

    def _life_session(self, now: float, need_recent: float = 0.0):
        """挑一个会话来取人设、找模型：优先最近有人说话的群。"""
        return min(((sid, s) for sid, s in self.sess.items()
                    if s.umo and (not need_recent or now - s.last_msg_ts <= need_recent)
                    and _flow_session_ok(self, sid)),
                   key=lambda pair: (not pair[0].startswith("g:"), -pair[1].last_msg_ts),
                   default=(None, None))

    async def life_tick(self, now: float, dt, today: str) -> None:
        stamp = self._life_stamp()
        if stamp is None:
            self._life_sleeping = False
            return
        await self._settle_owner(now, today)
        await self._sync_world()
        row = await self.db.run(self.db.life_get, today)
        if row is None or await self.db.run(self.db.kv_get, agenda.PENDING + today) == "1":
            await automatic_day(self, now, dt, today, self._auto_day,
                                lambda: stamp == self._life_stamp() and jobs.allowed(self, "life"))
            row = await self.db.run(self.db.life_get, today)
            if stamp == self._life_stamp():
                current, _ = life.split_slots(life.load_slots(row), dt.hour * 60 + dt.minute)
                self._life_sleeping = bool(current and life.is_sleep(current))
            return
        if stamp == self._life_stamp():
            current, _ = life.split_slots(life.load_slots(row), dt.hour * 60 + dt.minute)
            self._life_sleeping = bool(current and life.is_sleep(current))
            await self._life_share(now, dt, today, row)

    async def _auto_day(self, now, dt, today):
        from ..flow_tasks280 import _receipt_result, _result
        with jobs.watch(self, "life") as outcome, receipts(self, "日程", workflow=False) as rows:
            if outcome is None:
                return False
            ok = await self.life_generate(now, dt, today)
            result = _result("ok", "今日计划已保存。") if ok else _result("skip", "日程未生成，请检查可用会话、模型与预算。")
            result = _receipt_result("life", result, rows)
            outcome[:] = [result["status"], result["note"]]
            return ok

    async def _settle_owner(self, now: float, today: str) -> None:
        """换了人格就把旧人格的小世界和日程收起来。几个会话各用各的人格时分不清算谁的，不动。"""
        if today in self._planning:
            return
        await self._load_umos()
        umos = {s.umo for s in list(self.sess.values()) if s.umo} or {None}
        names = {behavior._persona_now(self, umo, strict=True) for umo in umos}
        name = names.pop() if len(names) == 1 else None
        if not name:
            self._owner_seen = ("", 0.0)
            return
        if self._owner_seen[0] != name:
            self._owner_seen = (name, now)
            return
        if name == self._owner_ok and now - self._owner_seen[1] < 3600:
            return
        # 连着两次核对都是它才算数，宿主正在重载时读到的不作准。
        umo = sorted(str(u) for u in umos if u)[:1]
        prompt = await self.llm.persona_prompt(umo[0] if umo else None)
        mark = life_owner.digest(prompt) if prompt.strip() else ""
        fixed = [str(x) for x in (self.c("life", "world", list(life.DEFAULT_WORLD)) or [])]
        if self.reading_soon(prompt):
            return  # 模型正在读这份人设：等读出来再比是不是换了人，这回什么都不记
        if await self.db.run(life_owner.settle, self.db, name, mark, fixed, now, myself.who(prompt), prompt):
            self._world_synced = None
            self._life_try = ("", 0.0)
            self._life_sleeping = False
            logger.info("[白饭] 换了人格，小世界和日程已分开，原来的留着")
        self._owner_ok, self._owner_seen = name, (name, now)
        self._owner_note = await self.db.run(life_owner.note, self.db, now)

    def life_world(self):
        """眼下该用的小世界：平时就是设置里那份；换过人格、那份还是别人的时，用库里新人格自己的。"""
        return self.c("life", "world", life.DEFAULT_WORLD) if self._world_own is None else self._world_own

    async def _sync_world(self) -> None:
        """后台的小世界列表改了：同步进库里。"""
        fixed = tuple(str(x) for x in (self.c("life", "world", list(life.DEFAULT_WORLD)) or []))
        if fixed == self._world_synced and self._world_own is None:
            return
        changed, self._world_own = await self.db.run(life_owner.sync, self.db, list(fixed))
        self._world_synced = fixed
        myself.around(self.life_world())
        if changed:
            logger.info(f"[白饭] 小世界按后台的设置更新了，共 {len(fixed)} 项")

    @job_settings
    async def life_generate(self, now: float, dt, today: str) -> bool:
        if not self.life_on() or today in self._planning:
            return False
        self._planning.add(today)
        try:
            return await self._generate_day(now, dt, today)
        finally:
            self._planning.discard(today)

    async def _generate_day(self, now: float, dt, today: str) -> bool:
        """安排今天这一天。成功返回 True。

        不等有人说话：刚装上时还不知道任何会话，就用默认的人设和对话模型来排。
        """
        stamp = self._life_stamp()
        if stamp is None:
            return False
        if await self.over_budget():
            self._life_try = (today, now)
            return False
        await self._load_umos()
        if stamp != self._life_stamp():
            return False
        await self._sync_world()
        sid, sess = self._life_session(now)
        umo = sess.umo if sess is not None else None
        self._life_try = (today, now)
        chatter = []
        if sid and sid.startswith("g:"):
            digests = await self.db.run(self._digests, sid, 3, now - 2 * 86400)
            chatter = [d["text"] for d in digests]
        persona = await self.llm.persona_prompt(umo)
        journey = getattr(self, "journey260", None)
        prompt, ctx = await self.db.run(
            life.build_prompt, self.db, persona, today, dt.weekday(), chatter,
            bool(journey and journey.profiles and journey.wants_ideas(umo)),
        )
        if journey and journey.profiles:
            if plan := journey.daily(umo):
                prompt += "\n以下仅供安排空档，不覆盖已有约定或当天已固定的日程。\n" + plan
        previous = life.load_slots(await self.db.run(self.db.life_get, today))
        minute = dt.hour * 60 + dt.minute
        ctx["minute"] = minute
        preplanned = await self.db.run(self.db.kv_get, agenda.PENDING + today) == "1"
        fixed = [life.slot_text(s) for s in previous
                 if preplanned or s.get("locked") or life.minutes(s["start"]) <= minute]
        if fixed:
            prompt += "\n以下公开日程已确定，只安排其他空档，不改动这些内容：\n" + "\n".join(fixed)
        authorize = self._life_authorizer(stamp, sid=sid)
        if not await authorize():
            return False
        text = await self.llm.chat(
            "日程", prompt, life.GEN_SYSTEM, umo=umo,
            provider_id=str(self.c("life", "provider_id", "") or "").strip(),
            authorize=authorize,
        )  # fmt: skip
        if stamp != self._life_stamp():
            return False
        if isinstance(text, ModelFailure) or getattr(text, "auth_error", False):
            if not getattr(text,"auth_error",False) and not any(t in getattr(text,"error_kind","") for t in ("暂停","授权","线路不可用")):
                self._life_fails[today] = self._life_fails.get(today, 0) + 1
            return False
        data = life.parse_day(text, partial=bool(fixed)) if text else None
        if data is None:
            if text:
                self.llm.note_failure("日程", "输出无法解析")
            self._life_fails[today] = self._life_fails.get(today, 0) + 1
            logger.warning(f"[白饭] 今天的日程没排出来（第 {self._life_fails[today]} 次）")
            return False

        def save_day():
            # 排队等待数据库期间也可能关掉总开关。中途停用则回滚本次日程及关联记录。
            with self.db.transaction():
                if stamp != self._life_stamp():
                    return None
                result = life.apply_day(self.db, today, data, ctx)
                if stamp != self._life_stamp():
                    raise RuntimeError("日程开关已变更")
                return result

        try:
            stats = await self.db.run(save_day)
            if not stats:
                return False
            if stats["world"]:
                self._world_synced = None  # 小世界刚按人设定好，马上用起来
                await self._sync_world()
        except Exception as exc:
            if stamp != self._life_stamp():
                return False
            self._life_fails[today] = self._life_fails.get(today, 0) + 1
            logger.warning(
                f"[白饭] {today} 日程保存失败（第 {self._life_fails[today]} 次，{type(exc).__name__}）"
            )
            return False
        logger.info(
            f"[白饭] 排好了 {today} 的日程：{stats['slots']} 段，"
            f"没做完的事动了 {stats['thread']} 件，小世界新增 {stats['world']} 个"
            + (f"，把更早的 {stats['week']} 天压成了一句" if stats["week"] else "")
        )
        return True

    @job_settings
    @jobs.guard("share")
    async def _life_share(self, now: float, dt, today: str, row) -> None:
        """她的事有了进展、想跟群友说一声：到点了在最近活跃的群里说一句。一天最多一次。"""
        scope = getattr(self, "connection_scope", None)
        if scope is not None and not scope.can_use_api():
            return
        stamp = self._life_stamp("life")
        if stamp is None or not jobs.allowed(self,"share") or row["shared"] or not row["share"]:
            return
        hhmm, _, thing = str(row["share"]).partition(" ")
        due, now_min = life.minutes(hhmm), dt.hour * 60 + dt.minute
        if due < 0 or now_min < due:
            return
        near = max(((s.last_msg_ts, sid[2:]) for sid, s in self.sess.items() if sid.startswith("g:") and s.umo
                    and now - s.last_msg_ts <= 6 * 3600 and self.group_allowed(sid[2:])), default=(0, ""))[1]
        # 限时或定时的点名模式可能刚刚生效。先核对，暂停期间不消耗今天的机会。
        if ReplySettings.capture(self).get("air", "called_only", False):
            if near and now_min - due <= 180:
                outbound.held(self, "life_share", outbound.Verdict(False, "called", "设了只在被叫时回复"), gid=near)
            return
        if near and now_min - due <= 180 and not (await outbound.check(self, "life_share", gid=near, only=("gap",))).ok:
            return  # 别的主动功能刚在那个群发过：先等着，不把今天这次用掉
        if not await self.db.run(self.db.life_claim_share, today, row["share"]):
            return
        return await self._claimed_share(now, dt, row["share"], thing, scope, now_min, due, stamp)

    @jobs.monitored("share")
    async def _claimed_share(self, now, dt, share, thing, scope, now_min, due, stamp):
        def allowed():
            return stamp == self._life_stamp("life")

        if not allowed():
            return
        if now_min - due > 180:
            return
        policy = await asyncio.to_thread(self._read_policy, self._route_path)
        near = sorted(((sid, s) for sid, s in self.sess.items()
                       if sid.startswith("g:") and s.umo and now - s.last_msg_ts <= 6 * 3600
                       and (scope is None or scope.can_send(s.umo))), key=lambda x: -x[1].last_msg_ts)
        groups = [g for g in near if outbound.look(self, "life_share", gid=g[0][2:], policy=policy).ok]
        groups = groups or near[:1]   # 都不行就拿最近活跃的那个去核对，好把原因记进账本
        if not groups:
            return
        found = await outbound.check(self, "life_share", gid=groups[0][0][2:], later=False)
        if not found.ok:
            if found.code == "gap":
                await self.db.run(self.db.life_share_back, dt.strftime("%Y-%m-%d"), share)
            return
        # 这件事牵涉到谁：只去他们都在的群说。不然会在这个群喊一个那个群的人
        try:
            involved = await self.db.run(_mentioned_people, self.db, thing)
        except (sqlite3.Error, ValueError, OSError, TypeError, RecursionError, RuntimeError) as exc:
            logger.warning("[白饭] 无法核对分享涉及的联系人，已跳过群分享。类型 %s", type(exc).__name__)
            return
        involved.update(u for u, n in self.names.items() if len(n) >= 2 and n in thing)
        if involved:
            fit = []
            for g in groups:
                if involved <= await self._members_of(g[0][2:]):
                    fit.append(g)
            if not fit:
                logger.info("[白饭] 想说的事牵涉到的人不在最近活跃的群里，不说了")
                return
            groups = fit
        sid, sess = max(groups, key=lambda x: x[1].last_msg_ts)
        if not outbound.look(self, "life_share", gid=sid[2:], only=("gap",)).ok or not outbound.claim(
                self, "life_share", sid[2:]):
            await self.db.run(self.db.life_share_back, dt.strftime("%Y-%m-%d"), share)
            return
        try:
            return await self._share_in(sid, sess, thing, stamp, allowed)
        finally:
            outbound.release(self, "life_share", sid[2:])

    async def _share_in(self, sid, sess, thing, stamp, allowed):
        gname = await self._group_name(sid[2:])
        rows = await self.db.run(self.db.recent_messages, sid, 8)
        rows = await self.db.run(self._visible_history, rows)
        transcript = memory.build_transcript(
            rows, self.names, self.stickers.display, self.tz_hours
        )
        persona = await self.llm.persona_prompt(sess.umo)
        if not (await outbound.check(self, "life_share", gid=sid[2:], stage="send", later=False)).ok or not allowed():
            return
        reply = await self.llm.chat(
            "分享",
            f"你自己的一件事有了新情况，想在{f'「{gname}」' if gname else ''}群里说一声：{thing}\n"
            + (f"群里刚才：\n{transcript}\n" if transcript else "")
            + "像平时在群里说话那样说出来，只输出你要发的话。",
            "\n\n".join(x for x in (persona, self.talk_habits(sid[2:], "")) if x),
            umo=sess.umo,
            authorize=self._life_authorizer(stamp, "life"),
        )
        reply = markers.strip(reply).strip()
        if not reply or not SPEAKABLE.search(reply):
            return
        if not (await outbound.check(self, "life_share", gid=sid[2:], stage="send", later=False)).ok or not allowed():
            return
        reply = await self._send_proactive(sess.umo, reply, "主动分享", "life_share", gid=sid[2:], still_allowed=allowed)
        if not reply:
            return
        await self._record_bot(sid, "", reply, sid[2:], "")
        logger.info(f"[白饭] 在 {sid} 主动说了自己的事")

        return True

    async def cmd_schedule(self, redo: bool = False) -> str:
        if not self.life_on():
            return "日常生活没开。"
        now = time.time()
        dt = now_local(self.tz_hours)
        today = dt.strftime("%Y-%m-%d")
        if redo or await self.db.run(self.db.life_get, today) is None:
            if today in self._planning:
                return "今天的日程正在安排，稍后再看。"
            if not await self.life_generate(now, dt, today):
                return "今天的日程没排出来，看看日志里的原因，稍后再试。"
        row = await self.db.run(self.db.life_get, today)
        if not self.life_on() or row is None:
            return "当前没有可用的日程。"
        slots = life.load_slots(row)
        current, _ = life.split_slots(slots, dt.hour * 60 + dt.minute)
        lines = [f"📅 {today} 周{WEEKDAYS[dt.weekday()]}"]
        for s in slots:
            lines.append(("▶ " if s is current else "· ") + life.slot_text(s))
        if row["line"]:
            lines.append(f"一句话：{row['line']}")
        if row["share"]:
            lines.append(f"想跟群友说的：{row['share']}" + ("（今天已尝试分享）" if row["shared"] else ""))
        return "\n".join(lines)

    async def cmd_life(self) -> str:
        if not self.life_on():
            return "日常生活没开。"
        text = await self.db.run(
            life.overview, self.db, now_local(self.tz_hours).strftime("%Y-%m-%d")
        )
        if not self.life_on():
            return "日常生活没开。"
        return text or "⟨她⟩的日子还没开始，等今天的日程排出来就有了。发 /日程 可以马上排。"
