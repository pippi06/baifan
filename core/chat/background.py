"""后台调度、定期清理、向量补算、QQ 状态和签名。"""

from __future__ import annotations

import asyncio
import json
import time

from astrbot.api import logger
from .. import automation_hooks as jobs

from .. import behavior, life, life_state, markers
from ..qq import DEFAULT_STATUSES, parse_table
from ..util import clip, in_window, now_local, parse_hhmm
from .round_settings import job_settings


class BackgroundJobs:
    # ------------------------------------------------------------------
    # 后台循环
    # ------------------------------------------------------------------

    async def _bg_loop(self) -> None:
        while not self.closed:
            try:
                if not self.scheduler.blocked():
                    self._vault_ticking = True
                    try:
                        await self.bg_tick(background=True)
                    finally:
                        self._vault_ticking = False
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[白饭] 后台任务出错：{type(e).__name__}")
            await asyncio.sleep(30)

    async def _job(self, name, fn, *args, background=False):
        await self.scheduler.submit(name, fn, *args, background=background)

    def _purge(self, today, now, keep):
        with self.db.transaction():
            self.db.purge_messages(now - keep * 86400)
            self.db.purge_seen_images(now - 30 * 86400)
            self.db.purge_usage(now - 180 * 86400)
            self.db.purge_digests(now - 14 * 86400)
            self.db.purge_forgotten(now - 180 * 86400)
            behavior.purge(self, now, keep)
            self.db.kv_set("last_purge_day", today)

    @job_settings
    async def bg_tick(self, background=False) -> None:
        await self.meet_self()
        if self.scheduler.blocked() or not self.enabled():
            return
        now = time.time()
        dt = now_local(self.tz_hours)
        today = dt.strftime("%Y-%m-%d")

        # 每小时：过期的短期记忆归档
        if now - self._hour_mark >= 3600:
            n = await self.db.run(self.db.archive_expired, now)
            self._hour_mark = now
            if n:
                logger.info(f"[白饭] {n} 条短期记忆过期归档")

        # 启动后一次：把旧版本下载不完整的坏表情清出去
        if not self._purged:
            await self.stickers.purge_broken()
            self._purged = True

        # 每十分钟：把以前没认出来的表情补认一批
        if now - self._backfill_mark >= 600:
            self._backfill_mark = now
            from ..housekeeping281 import trim
            trim(self,now,today)
            n = await self.stickers.backfill()
            if n:
                logger.info(f"[白饭] 有 {n} 张表情之前没认出来，排队补认")

        # 每天：清理旧的聊天记录
        if jobs.allowed(self, "purge") and (not background or getattr(self, "_purge_done", "") != today):
            if await self.db.run(self.db.kv_get, "last_purge_day") == today:
                self._purge_done = today
            else:
                keep = max(self.ci("basic", "keep_days", 30), 1)
                with jobs.watch(self, "purge") as outcome:
                    if outcome is not None:
                        await self.db.run(self._purge, today, now, keep)
                        self._purge_done = today
                        outcome[:] = ["ok", f"已按保留期清理，聊天保留 {keep} 天。"]

        # 冷场了：趁机把攒着的消息整理掉
        if self.cb("memory", "enabled", True):
            await self._first_person_once()
            await self._restore_backlog(now)
            idle = max(self.cf("memory", "idle_minutes", 5), 1) * 60
            started = 0
            limits = {True: min(20, max(5, (self.ci("memory", "batch", 60) + 2) // 3)),
                      False: min(10, max(5, (self.ci("memory", "private_batch", 24) + 2) // 3))}
            # 只快照达标会话。慢任务完成前不会持有全部在线会话的引用。
            due = [(key, row) for key, row in self.sess.items()
                   if row.pending >= limits[key.startswith("g:")] and row.last_msg_ts
                   and now - row.last_msg_ts >= idle and not row.summarizing]
            for sid, sess in due:
                if self.sess.get(sid) is not sess:
                    continue
                need = limits[sid.startswith("g:")]
                if sess.pending >= need and sess.last_msg_ts and now - sess.last_msg_ts >= idle:
                    if sess.summarizing or sid in self._summing:
                        continue
                    if await self._try_summarize(sid, sess, now):
                        started += 1
                    if started >= 2:  # 一轮最多起两个：重启后好几个会话都有积压时不一拥而上
                        break

        # 日程在前，后续问候需要它。做梦和向量补算可耗时数分钟，各自最多跑一份。
        await self._job("日程", self.life_tick, now, dt, today)
        await self._job("生活状态", life_state.tick, self, now, dt, today)
        await self._job("做梦", self.dream_tick, dt, today, background=background)
        await self._job("向量补算", self.embed_tick, today, background=background)
        await self._job("主动私聊", self.reach_tick, now, dt, today)
        await behavior.tick(self, now, background)
        journey = getattr(self, "journey260", None)
        if journey and journey.scheduled():
            await self._job("成长与阅读", journey.task(), background=background)
        social = getattr(self, "social250", None)
        if social and social.scheduled(dt):
            await self._job("群聊日报", social.tick_job(), background=background)
        await self._job("在线状态", self._update_status, now, dt, today)
        await self._job("签名", self._update_signature, dt, today)

    async def embed_tick(self, today: str) -> None:
        """配了嵌入模型时：给没有向量的记忆补算一批，顺手把今天的日程也算好（回话路上只用现成的）。"""
        if not self.embed.usable():
            return
        await self.embed.backfill()
        stamp = self._life_stamp()
        if stamp is not None:
            row = await self.db.run(self.db.life_get, today)
            if stamp != self._life_stamp():
                return
            items = self._slot_items(today, life.load_slots(row))
            if items and len(self.embed.cached_lines(items)) < len(items):
                await self.embed.lines(items, self.embed.batch_timeout(len(items)), True)

    # ------------------------------------------------------------------
    # QQ 状态和签名
    # ------------------------------------------------------------------

    async def _load_status(self) -> None:
        if self._status_loaded:
            return
        raw = await self.db.run(self.db.kv_get, "qq_status", "")
        self._status_loaded = True
        if raw:
            try:
                self._status.update(json.loads(raw))
            except Exception:
                pass

    def desired_status(self, now: float, dt) -> str:
        """按真实情况决定该挂什么状态，不编造。"""
        quiet = in_window(dt, str(self.c("air", "quiet_hours", "02:00-08:30") or ""))
        active = now - self._last_bot_any < 1200
        if quiet:
            return "熬夜中" if active else "睡觉中"
        if self._life_sleeping and self.life_on() and not active:
            return "睡觉中"
        if sum(1 for t in self._roasts if t >= now - 900) >= 3:
            return "emo中"
        if sum(a.heat(now, 300) for a in self.airs.values()) >= 40:
            return "摸鱼中"
        last_human = max((a.last_human_ts for a in self.airs.values()), default=0.0)
        if last_human and now - last_human > 2 * 3600:
            return "无聊中"
        return "在线"

    async def _update_status(self, now: float, dt, today: str) -> None:
        if not self.cb("status", "enabled", True) or self.qq.client is None:
            return
        connection = self.qq.generation
        await self._load_status()
        if (self.scheduler.blocked()
                or connection != self.qq.generation or not self.cb("status", "enabled", True)):
            return
        table = parse_table(str(self.c("status", "statuses", DEFAULT_STATUSES)), 2)
        name = self.desired_status(now, dt)
        if name not in table or name == self._status.get("name"):
            return
        if self._status.get("day") != today:
            self._status["day"], self._status["count"] = today, 0
        if now - float(self._status.get("ts", 0)) < 1200:
            return  # 别换得太勤
        if int(self._status.get("count", 0)) >= max(self.ci("status", "max_per_day", 8), 1):
            return
        status, ext = table[name]
        if await self.qq.set_status(status, ext):
            self._status.update(name=name, ts=now, count=int(self._status["count"]) + 1)
            await self.db.run(
                self.db.kv_set, "qq_status", json.dumps(self._status, ensure_ascii=False)
            )
            logger.info(f"[白饭] QQ 状态换成「{name}」")

    async def _update_signature(self, dt, today: str) -> None:
        if not self.cb("status", "signature", True) or not self.qq.available(
            "set_self_longnick"
        ):
            return
        connection = self.qq.generation

        def current():
            return (not self.scheduler.blocked()
                    and connection == self.qq.generation and self.cb("status", "signature", True)
                    and self.qq.available("set_self_longnick"))

        hh, mm = parse_hhmm(str(self.c("status", "signature_time", "10:00")), (10, 0))
        if (dt.hour, dt.minute) < (hh, mm):
            return
        if await self.db.run(self.db.kv_get, "last_sig_day") == today:
            return
        selected = min(((sid, s) for sid, s in self.sess.items() if s.umo),
                       key=lambda x: (not x[0].startswith("g:"), -x[1].last_msg_ts), default=None)
        if selected is None or await self.over_budget() or not current():
            return
        await self.db.run(self.db.kv_set, "last_sig_day", today)
        sid, sess = selected
        now = time.time()
        # 只有私聊会话可用时仍能选用模型，但公开签名不使用该私聊的摘要。
        digests = await self.db.run(self._digests, sid, 3, now - 2 * 86400) if sid.startswith("g:") else []
        mood = await self._mood(now)
        material = "\n".join(f"- {d['text']}" for d in digests) or "（最近没什么特别的事）"
        persona = await self.llm.persona_prompt(sess.umo)
        if not current():
            return
        text = await self.llm.chat(
            "签名",
            "给自己写一句新的 QQ 个性签名。最近群里聊过：\n"
            f"{material}\n" + (f"你现在的心情：{mood}\n" if mood else "") +
            "要求：符合你的性格，不超过 20 个字，只输出签名本身，不要引号和解释。",
            persona,
            umo=sess.umo,
        )
        text = clip(markers.strip(text).strip("\"'“”「」 \n"), 30)
        if text and current() and await self.qq.set_signature(text):
            logger.info(f"[白饭] 换了新签名：{text}")
