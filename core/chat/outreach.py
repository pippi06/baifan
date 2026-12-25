"""主动私聊的计划、发送、回复计数和名单管理。"""

from __future__ import annotations

import asyncio
import json
import random
import time

from astrbot.api import logger
from .. import automation_hooks as jobs

from .. import agenda, life, markers, memory, outbound, reach, reach_queue
from ..identity import OPEN_ID
from ..metering import receipts
from ..route_policy import permitted
from ..platform_adapter import send_text
from ..util import clip, day_bounds, now_local

from .language import BASE_RULES, SPEAKABLE, WEEKDAYS
from ..scoped import contact, contact_block
from .round_settings import job_settings, use_settings


def _release_attempt(db, uid, reason, today, event, previous, claimed, submitted, current):
    """仅在进入发送前调用。真实请求失败沿用日历退避，未提交只恢复本轮占用的标记。"""
    with db.transaction():
        saved = reach.load(db, reach.STATE_KEY)
        state = saved.get(uid)
        if submitted:
            if current.date().isoformat() != today or not agenda.retry_generation(
                    db, reason[1], today, event["token"], current.hour * 60 + current.minute):
                return False
            saved.setdefault(uid, {})["retry_event"] = reason[1]
        else:
            if event:
                agenda.release_unsubmitted(db, reason[1], today, event["token"])
            if state is None:
                return False
            for key in ("day", "retry_event", "greet", "share_day"):
                if claimed.get(key) != previous.get(key) and state.get(key) == claimed.get(key):
                    if key in previous:
                        state[key] = previous[key]
                    else:
                        state.pop(key, None)
        reach.save(db, reach.STATE_KEY, saved)
        return True


def _kind(reason) -> str:
    """由头对应规则表里的哪一种。"""
    return {"event": "agenda", "manual": "manual"}.get(reason[0], "dm")


class PrivateOutreach:
    # ------------------------------------------------------------------
    # 主动私聊
    # ------------------------------------------------------------------

    def reach_on(self) -> bool:
        return self.cb("reach", "enabled", True) and self.private_allowed()

    def _private_umo(self, uid: str) -> str:
        """往这个人的私聊发消息用的会话标识。他私聊过就用记下的，没有就照别的会话拼一个。"""
        scope = getattr(self, "connection_scope", None)
        if (scope is not None and not scope.is_onebot) or OPEN_ID.fullmatch(uid):
            return ""
        sess = self.sess.get(f"p:{uid}")
        if sess is not None and sess.umo:
            return sess.umo
        for other in self.sess.values():
            if other.umo and ":" in other.umo:
                return f"{other.umo.split(':', 1)[0]}:FriendMessage:{uid}"
        return ""

    async def _reach_gate_info(self, dt, today: str) -> tuple[bool, str, str]:
        """她这会儿方不方便主动找人。返回 (行不行, 此刻的短状态, 不行的原因)。"""
        quiet = str(self.c("air", "quiet_hours", "") or "")
        row = await self.db.run(self.db.life_get, today) if self.life_on() else None
        return reach.gate(dt, quiet, life.load_slots(row) if self.life_on() else [])

    async def _reach_gate(self, dt, today: str) -> tuple[bool, str]:
        """她这会儿方不方便主动找人。返回 (行不行, 此刻的短状态)。睡着、忙着、太晚都不行。"""
        ok, state, _ = await self._reach_gate_info(dt, today)
        return ok, state

    def _private_contact_gate(self, uid, umo, reason, today):
        """旧版候选只做减法。对同一天、同一人和同类由头复用同一个概率样本。"""
        if reason[0] == "event":
            return None, ""
        journey = getattr(self, "journey260", None)
        if not journey or not any(
                p["features"]["bonds"] and f"p:{uid}|{uid}" in p["bonds"]["items"]
                for p in journey.profiles.values()):
            return None, ""
        if not umo:
            return None, "尚无可用的私聊通道"
        key = journey.live_key(umo)
        if key is None:
            return None, "暂时无法确认私聊人格"
        weight = journey.contact(key, "p:" + uid, uid)
        if weight <= 0:
            return key, "对方希望暂停联系，或当前关系设置已暂停联系"
        if weight < 1 and reason[0] != "manual":
            slot = reason[1] if reason[0] == "greet" else ""
            sample = random.Random(f"bond:{today}:{uid}:{key}:{reason[0]}:{slot}").random()
            if sample >= weight:
                return key, "按当前互动意愿，今天跳过这次问候"
        return key, ""

    @jobs.guard("reach")
    async def reach_tick(self, now: float, dt, today: str) -> None:
        """每十分钟看一眼：有没有该主动找的人。一轮最多找一个。"""
        if (scope := getattr(self, "connection_scope", None)) is not None and not scope.can_use_api():
            return
        if not self.reach_on() and reach_queue.groups_on(self):  # 2.4.0 私聊关着时群聊主动联系照常跑，私聊一路不跑
            return await reach_queue.tick_groups(self, now, dt, today)
        if not jobs.allowed(self,"reach") or not self.reach_on() or now - self._reach_mark < reach.CHECK_SECONDS:
            return
        # 与面板共用名单锁。跳过标记先消费，再做繁忙、预算等判断。手动私聊不经过这里。
        async with self._reach_lock:
            if (scope := getattr(self, "connection_scope", None)) is not None and not scope.can_use_api():
                return
            if not self.reach_on() or now - self._reach_mark < reach.CHECK_SECONDS:
                return
            book = await self.db.run(reach.load, self.db, reach.LIST_KEY)
            off = await asyncio.to_thread(self._route_private_off, book)
            targets = []
            checks = {}
            skipped = False
            for uid, entry in book.items():
                if not isinstance(entry, dict) or not entry.get("on") or uid in off:
                    continue
                if entry.pop("skip", False) is True:
                    skipped = True
                    checks[uid] = "按设置跳过了这次检查"
                else:
                    targets.append(uid)
                    checks[uid] = "正在核对"
            if skipped:
                await self.db.run(reach.save, self.db, reach.LIST_KEY, book)
            self._reach_mark = now
            # 只留本次检查的简短说明，不保存任何人的私聊原文。
            self._reach_checks = checks
        if reach_queue.active(self):  # 2.4.0 候选队列：由头先进队列，发送前再决定（群聊主动联系也在这里）
            return await reach_queue.tick(self, now, dt, today, book, targets, checks)
        if not targets:
            if book:
                jobs.note(self,"reach","skip","没有获准且处于开启状态的联系对象。")
            return
        await self._load_umos()
        share_stamp = self._life_stamp("reach")
        ok, state_text = await self._reach_gate(dt, today)
        if not ok or await self.over_budget():
            problem = (await self._reach_gate_info(dt, today))[2] if not ok else "今日预算已用完"
            jobs.note(self,"reach","skip","当前时段不适合主动联系。" if not ok else "今日预算已用完。")
            checks.update(dict.fromkeys(targets, problem or "当时不方便主动联系"))
            try:
                due = agenda.due(await self.db.run(agenda.read, self.db), today, dt.hour * 60 + dt.minute)
            except (ValueError, TypeError, KeyError):
                due = {}
            for uid in due:   # 定好时间的到点没发成，账本里留个原因；平常想找人的不用记，本来也没定要找谁
                if uid in targets:
                    await outbound.check(self, "agenda", uid=uid)
            return
        row = await self.db.run(self.db.life_get, today) if self.life_on() else None
        rules = reach.plan(self, row, dt)
        try:
            rules["events"] = agenda.due(await self.db.run(agenda.read, self.db), today, rules["now_min"])
        except (ValueError, TypeError, KeyError):
            # 坏数据不能触发外发，也不影响旧的问候。
            rules["events"] = {}
        states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
        random.shuffle(targets)
        if rules["events"]:
            targets.sort(key=lambda uid: uid not in rules["events"])
        await self._load_people()
        for index, uid in enumerate(targets):
            last_human = await self.db.run(self.db.last_human_ts, uid)
            if rules["share"] and share_stamp != self._life_stamp("reach"):
                rules["share"] = ""
            local_rules = contact(self, uid, rules)
            if local_rules["max"] == 0:
                checks[uid] = reach.OFF if reach.off(self) else "个人设置暂停主动联系"
                continue
            reason, checks[uid], choices = reach.consider(
                uid, states.get(uid) or {}, today, now, last_human, local_rules
            )
            if reason is None:
                if choices:
                    checks[uid] = f"{choices[0]['label']} · {checks[uid]}"
                continue
            kind = _kind(reason)
            found = await outbound.check(self, kind, uid=uid, skip=("budget",))   # 日历跟进也一样，他说过别找就不私聊
            if not found.ok:
                checks[uid] = found.why
                continue
            _, hold = self._private_contact_gate(uid, self._private_umo(uid), reason, today)
            if hold:
                checks[uid] = hold
                continue
            label = next(item["label"] for item in choices if item["eligible"])
            checks.update(dict.fromkeys(targets[index + 1:], "本轮只考虑发送一人，未轮到"))
            name = str(book[uid].get("name") or "") or self.names.get(uid, uid)
            checks[uid] = "正在尝试主动联系"
            if uid in self._reaching:
                checks[uid] = "已有私聊正在发送"
                return
            try:
                sent = await self._auto_contact(uid, name, reason, state_text, last_human, now, dt, today)
                if sent:
                    checks[uid] = "已发送"
                elif checks[uid] == "正在尝试主动联系":
                    checks[uid] = "没有发出"
            except BaseException:
                checks[uid] = "本轮尝试中断"
                raise
            finally:
                checks[uid] = f"{label} · {checks[uid]}"
            return

        jobs.note(self,"reach","skip","未到问候时段，或没有人满足联系间隔。")

    @jobs.monitored("reach")
    async def _auto_contact(self,*args):
        return await self._reach_send(*args)

    async def _reach_send(
        self, uid: str, name: str, reason: tuple[str, str], state_text: str,
        last_human: float, now: float, dt, today: str,
    ) -> bool:  # fmt: skip
        if uid in self._reaching:
            return False
        self._reaching.add(uid)
        try:
            return await self._reach_once(uid, name, reason, state_text, last_human, now, dt, today)
        finally:
            sess = self.sess.get("p:" + uid)
            if sess is not None and sess.outreach_pending is not None:
                sess.outreach_pending.set()
                sess.outreach_pending = None
            self._reach_waiting.discard(uid)
            self._reaching.discard(uid)

    async def _send_proactive(self, umo, text, label, kind, *, gid="", uid="", still_allowed=None,
                              recheck=None, trouble=None):
        """主动消息没有 event。平台找不到返回 False；只记录成功发出的前缀。每一段发出前都按规则表再核对一次。
        一段都没成时往 trouble（列表）里放原因：failed 明确被拒，unknown 提交了但结果不明；没提交过就不放。"""
        parts = [self._tidy(x) for x in self.split_lines(text)] or [self._tidy(text)]
        sent, result = [], ""
        try:
            for part in filter(None, parts):
                if sent:
                    await asyncio.sleep(self.LINE_PAUSE)
                # 生成中或相邻分段之间关群，剩余段不再投递。已确认的段仍正常入库。
                if recheck is not None and await recheck():
                    break
                if (scope := getattr(self, "connection_scope", None)) is not None and not scope.can_send(umo):
                    break
                # 对方在第一段发出去后接话，后面的旧开场不再抢在正常回复前后发送。
                if not gid and uid not in self._reach_waiting:
                    break
                if still_allowed is not None and not still_allowed():
                    break
                if not (await outbound.check(self, kind, gid=gid, uid=uid, stage="send",
                                             later=kind != "life_share" and reach_queue.active(self))).ok:
                    break
                # 直接进入投递，避免核对授权后再创建任务、排队等待调度。
                async with asyncio.timeout(20.0):
                    ok = await send_text(self, umo, part, uid="" if gid else uid, gid=gid, strict=True)
                if ok is False:
                    raise RuntimeError("没有匹配的平台")
                sent.append(part)
        except Exception as exc:
            jobs.uncertain(self)
            result = outbound.status_of(exc)
            if trouble is not None and not sent and result != "failed":
                trouble.append("failed" if result == "refused" else "unknown")
            why = "部分发送失败" if sent else "发送失败"
            self.metrics.faults[label + why] += 1
            logger.warning(f"[白饭] {label}{why}，已发 {len(sent)} 段：{type(exc).__name__}")
        if sent or result:
            await outbound.sent(self, kind, "sent" if sent else result, gid=gid, uid=uid)
        return " ".join(sent)

    @job_settings
    async def _reach_once(self, uid, name, reason, state_text, last_human, now, dt, today):
        manual = reason[0] == "manual"
        event = reason[0] == "event"
        kind, event_row = _kind(reason), None
        sharing = reason[0] == "share"
        channel = "reach" if sharing else ""
        stamp = self._life_stamp(channel)
        if stamp is None:
            state_text = ""

        def allowed():
            return stamp is not None and stamp == self._life_stamp(channel)

        def failed(message):
            if not manual and now == self._reach_mark:
                getattr(self, "_reach_checks", {})[uid] = message
            return False

        umo = self._private_umo(uid)
        scope = getattr(self, "connection_scope", None)
        if not umo or (scope is not None and not scope.can_send(umo)):
            return failed("尚无可用的私聊通道")
        found = await outbound.check(self, kind, uid=uid, skip=() if manual else ("budget",))
        if not found.ok:
            return failed(found.why)
        initial_key, hold = self._private_contact_gate(uid, umo, reason, today)
        if hold:
            return failed(hold)

        async with self._reach_lock:
            states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
            st = states.setdefault(uid, {})
            if sharing and not allowed():
                return failed("已停用私聊分享日常")
            if not manual and contact_block(self, uid, st, now, today):
                return failed("个人联系上限或间隔限制")
            if event:
                book = await self.db.run(reach.load, self.db, reach.LIST_KEY)
                who = book.get(uid) or {}
                if who.get("skip") or not outbound.look(self, kind, uid=uid, stage="send").ok:
                    return failed("跟进授权已变更")
                event_row = await self.db.run(agenda.pending, self.db, uid, reason[1], today,
                                              dt.hour * 60 + dt.minute, claim=True)
                if event_row is None:
                    return failed("这件事已改期、取消或尝试过了")
            previous = dict(st)
            if reason[0] == "manual":
                pass  # 主人让她去找的：不占今天"试过了"的名额
            elif reason[0] == "greet":
                # 这个时段今天只试这一次
                greeted = st.get("greet") if (st.get("greet") or {}).get("day") == today else None
                greeted = dict(greeted or {"day": today, "done": []})
                greeted["done"] = list(dict.fromkeys([*greeted["done"], reason[1]]))
                st["greet"] = greeted
            else:
                st["day"] = today
                st.pop("retry_event", None)
            if reason[0] == "share":
                st["share_day"] = today
            await self.db.run(reach.save, self.db, reach.STATE_KEY, states)

        async def check_now():
            # 手动联系不看名单、安静时间，日历提醒单独核对事件授权。
            found = await outbound.check(self, kind, uid=uid, stage="send", later=event and not attempts)
            if not found.ok:
                return found.why
            if not manual:
                if await self.db.run(self.db.last_human_ts, uid) > last_human:
                    return "对方已经先发了消息"
                latest = await self.db.run(reach.load, self.db, reach.STATE_KEY)
                if contact_block(self, uid, latest.get(uid) or {}, time.time(), today):
                    return "个人主动联系设置已改变"
            if event:
                current = now_local(self.tz_hours)
                if (current.date().isoformat() != today or not (await self._reach_gate(current, today))[0]
                        or not await self.db.run(agenda.pending, self.db, uid, reason[1], today,
                                                 current.hour * 60 + current.minute, token=event_row["token"])):
                    return "这件事已取消、条件已变或日期已过"
            else:
                key, problem = self._private_contact_gate(uid, umo, reason, today)
                if problem:
                    return problem
                if key != initial_key:
                    return "私聊人格或关系开关已切换，丢弃旧草稿"
            live = getattr(self, "connection_scope", None)
            if live is not None and not live.can_send(umo):
                return "尚无可用的私聊通道"
            if check and not check():
                return "日程开关已变更"
            return ""

        async def declined():
            nonlocal hold
            with use_settings(None):
                hold = await check_now()
            return bool(hold)

        async def authorize():
            return not await declined()

        async def release_attempt(submitted):
            if manual or (submitted and not event):
                return False
            async with self._reach_lock:
                return await self.db.run(_release_attempt, self.db, uid, reason, today, event_row, previous, st,
                                         submitted, now_local(self.tz_hours))

        attempts, reply = [], None
        try:
            hours = (now - last_human) / 3600
            ago = f"{int(hours // 24)} 天" if hours >= 24 else f"{max(int(hours), 1)} 个小时"
            rows = await self.db.run(self.db.recent_messages, f"p:{uid}", 10)
            rows = await self.db.run(self._visible_history, rows, uid)
            transcript = memory.build_transcript(rows, self.names, self.stickers.display, self.tz_hours)
            mem = await self.db.run(self.db.list_memories, f"u:{uid}", ("public", "private"), 6)
            lines = [
                f"现在是周{WEEKDAYS[dt.weekday()]} {dt.strftime('%H:%M')}"
                + (f"，你这会儿：{state_text}" if state_text else ""),
                f"你想主动给{memory.display_name(name)}发条私聊。"
                + (f"你们上次说话是 {ago}前。" if last_human else "你们还没怎么说过话。"),
            ]
            if manual:
                lines.append(f"由头：{reason[1]}" if reason[1] else "由头：想找他说句话。")
            elif event:
                lines.append("由头：管理员允许你向这位联系人私下关心一下这件事：" + event_row["title"] +
                             "。只把它当作话题，别往下编。如果对方已说过结果、拒绝再提或话题不合适，就只发 "
                             + markers.PASS_TOKEN + "。")
            elif reason[0] == "share":
                lines.append(f"由头：你自己有件事有了新情况——{reason[1]}")
            elif reason[0] == "greet":
                lines.append(f"由头：{reach.GREETS.get(reason[1], '')}，想跟他说一声。")
            else:
                lines.append("由头：有几天没聊了，想找他说句话。")
            if st.get("unanswered"):
                lines.append("你上次主动找他，他没回。")
            facts = await self._reach_facts(uid, states, dt, today) if allowed() else []
            if facts:
                lines.append(
                    "你自己今天的实际情况（不用特意讲；但只要提到你在哪、在干嘛，就以这些为准，"
                    "跟你今天对别人说过的话不能对不上）：\n" + "\n".join(facts)
                )
            if mem:
                lines.append("关于他你记得：\n" + "\n".join(memory.format_card(mem)))
            if transcript:
                lines.append("你们最近的私聊：\n" + transcript)
            lines.append(
                "像平时给朋友发消息那样，只写你要发的那一两句。"
                + ("" if manual else f"没什么想说的，或者觉得这会儿不合适，就只发 {markers.PASS_TOKEN}。")
            )
            system = "\n\n".join(x for x in (await self.llm.persona_prompt(umo), BASE_RULES, self.talk_habits("", uid)) if x)
            check = allowed if sharing or state_text or facts else None
            if not await declined():
                with receipts(self, "主动私聊", workflow=False) as attempts:
                    reply = await self.llm.chat("主动私聊", "\n".join(lines), system, umo=umo, authorize=authorize)
        except BaseException:
            await release_attempt(bool(attempts))
            raise
        if reply is None or getattr(reply, "error_kind", ""):
            retry = await release_attempt(bool(attempts))
            if not attempts:
                return failed(hold or "请求未提交，等待权限、预算或线路可用")
            if event:
                return failed("未生成提醒，稍后再试" if retry else "未生成提醒，今天不再尝试")
            return failed(hold or "本轮未能生成主动联系内容")
        parsed = markers.parse(str(reply or ""))
        text = str(parsed.text or "").strip()
        if parsed.passed or not text or not SPEAKABLE.search(text):
            logger.info(f"[白饭] 想主动找 {uid}，她觉得没什么可说的，今天不找了")
            return failed("本轮没有生成适合发送的内容")
        if await declined():
            return failed(hold)
        # 发送回执或写聊天记录可能慢于对方秒回。只在发送开始后追踪，不跨网络持锁。
        self.get_sess("p:" + uid).outreach_pending = asyncio.Event()
        self._reach_waiting.add(uid)
        trouble = []
        text = await self._send_proactive(
            umo, text, "主动私聊", kind, uid=uid,
            still_allowed=check, recheck=declined, trouble=trouble,
        )
        if trouble:
            await self._reach_trouble(uid, trouble[0], reason[0], now, today)
        if not text:
            return failed(hold or "平台未确认发送或分流已关闭")
        await self._record_bot(f"p:{uid}", "", text, "", uid)
        async with self._reach_lock:
            states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
            st = states.setdefault(uid, {})
            st.update(
                last_sent=now, last_kind=reason[0],
                unanswered=int(st.get("unanswered", 0) or 0) + 1 if uid in self._reach_waiting else 0,
                last_text=clip(text, 200), note=True, count_day=today,
                count=(int(st.get("count", 0) or 0) if st.get("count_day") == today else 0) + 1,
            )  # fmt: skip
            st.pop("fails", None)
            await self.db.run(reach.save, self.db, reach.STATE_KEY, states)
        logger.info(f"[白饭] 主动私聊了 {uid}（{reason[0]}）")
        return True

    async def _reach_trouble(self, uid: str, code: str, kind: str, now: float, today: str) -> None:
        """没确认发出去的也要记账，不然每日上限和「没回就停」都不起作用。结果不明当作发过、没回（QQ 常是送到了
        只是没给回执）；明确被拒只数次数，数够了就停这个人，见 reach.broken。"""
        async with self._reach_lock:
            states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
            st = states.setdefault(uid, {})
            if code == "failed":
                st.update(fails=int(st.get("fails", 0) or 0) + 1, fail_at=now)
            else:
                same_day = st.get("count_day") == today
                st.update(last_sent=now, last_kind=kind, note=False, count_day=today,
                          unanswered=int(st.get("unanswered", 0) or 0) + 1 if uid in self._reach_waiting else 0,
                          count=(int(st.get("count", 0) or 0) if same_day else 0) + 1)
            await self.db.run(reach.save, self.db, reach.STATE_KEY, states)

    async def _reach_facts(self, uid: str, states: dict, dt, today: str) -> list[str]:
        """只提供白饭自己的日程。对他人的主动原话和汇总的聊天摘录均不带入。"""
        if not self.life_on():
            return []
        return await self.db.run(
            life.reach_lines, self.db, today, dt.hour * 60 + dt.minute,
            day_bounds(self.tz_hours, 0)[0],
        )

    async def _reach_heard(self, uid: str) -> None:
        """对方私聊开口了：之前"没回"和发不出去的账清掉。"""
        async with self._reach_lock:
            self._reach_waiting.discard(uid)
            states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
            st = states.get(uid)
            if st and (st.get("unanswered") or st.get("fails")):
                st["unanswered"] = 0
                st.pop("fails", None)
                await self.db.run(reach.save, self.db, reach.STATE_KEY, states)

    async def _reach_note(self, uid: str, now: float, *, event=None, prompt="") -> str:
        """她主动找过他、他现在回了：告诉她自己当时说了什么（那句不在 AstrBot 的对话历史里）。只提一次。"""
        pending = self.get_sess("p:" + uid).outreach_pending
        if pending is not None:
            # 对方秒回时，上一条的发送结果可能还在路上。短等一次，不持名单锁，不猜测未确认内容。
            try:
                await asyncio.wait_for(pending.wait(), 1.0)
            except asyncio.TimeoutError:
                return ""
        async with self._reach_lock:
            states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
            st = states.get(uid)
            if not st or not st.get("last_text"):
                return ""
            # 仅同一事件且请求正文一致时视为重试。同事件改用新问题也不复用提醒。
            # 不存正文，每次从库中复查可见性。
            stamp = (uid, st.get("last_sent"), hash(prompt))
            if st.get("note"):
                st["note"] = False
                await self.db.run(reach.save, self.db, reach.STATE_KEY, states)
                if event is not None:
                    event.set_extra("bf_reach_consumed", stamp)
            elif event is None or event.get_extra("bf_reach_consumed") != stamp:
                return ""
        hours = (now - float(st.get("last_sent", 0) or 0)) / 3600
        if hours > 72 or not await self.db.run(
            self._visible_history, [{"sid": "p:" + uid, "text": st["last_text"]}], uid
        ):
            return ""
        ago = f"{int(hours // 24)} 天" if hours >= 24 else (f"{int(hours)} 个小时" if hours >= 1 else "刚才")
        when = ago if ago == "刚才" else f"{ago}前"
        return f"{when}你主动给他发过：「{st['last_text']}」。他现在说的话是在那之后。"

    async def _reach_order_now(self) -> list[str]:
        """上次 /主动名单 列出来的顺序。内存里没有（刚重启）就从库里取回来。"""
        if not self._reach_order:
            try:
                raw = await self.db.run(self.db.kv_get, "reach_order", "")
                self._reach_order = [str(u) for u in json.loads(raw or "[]")]
            except (TypeError, ValueError):
                self._reach_order = []
        return self._reach_order

    async def cmd_reach_list(self, self_id: str = "") -> str:
        await self._load_people()
        await self._load_umos()
        friends = await self.qq.fetch("get_friend_list")
        async with self._reach_lock:
            book = await self.db.run(reach.load, self.db, reach.LIST_KEY)
            for r in friends if isinstance(friends, list) else []:
                uid = str((r or {}).get("user_id") or "")
                if not uid or uid == self_id:
                    continue
                entry = book.setdefault(uid, {"name": "", "on": False})
                entry["name"] = str(r.get("remark") or r.get("nickname") or entry.get("name") or "")
            for sid in list(self.sess):
                if sid.startswith("p:") and sid[2:] != self_id:
                    book.setdefault(sid[2:], {"name": "", "on": False})
            for uid, entry in book.items():
                if not entry.get("name"):
                    entry["name"] = self.names.get(uid, "")
            await self.db.run(reach.save, self.db, reach.LIST_KEY, book)
        if not book:
            return "名单还是空的：没拿到⟨她⟩的 QQ 好友列表，也还没有人私聊过⟨她⟩。"
        order = sorted(book, key=lambda u: (not book[u].get("on"), str(book[u].get("name") or u)))
        self._reach_order = order
        await self.db.run(self.db.kv_set, "reach_order", json.dumps(order))  # 重启后序号还认得
        policy = await asyncio.to_thread(self._read_policy, self._route_path)
        now = time.time()
        dt = now_local(self.tz_hours)
        today = dt.strftime("%Y-%m-%d")
        ok, state_text, why = await self._reach_gate_info(dt, today)
        states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
        lines = ["📮 主动私聊名单（开着的人，⟨她⟩才会主动去找）"]
        if policy is None:
            lines.append("⚠ 无法确认分流名单，已暂停自动投递。请检查分流版本及名单。")
        if self.reach_on():
            lines.append(
                f"此刻：{why}，谁都不找" if not ok
                else "此刻：⟨她⟩方便找人" + (f"（{state_text}）" if state_text else "")
            )
        for i, uid in enumerate(order[:80], 1):
            entry = book[uid]
            line = f"{i}. {entry.get('name') or uid}（{uid}）{'开' if entry.get('on') else '关'}"
            if entry.get("on") and permitted(policy, "people", uid) is False:
                line += "　⚠ 分流里这个人的私聊是关的，对方回了⟨她⟩也不会理"
            lines.append(line)
            if entry.get("on"):
                lines.append("　→ " + await self._reach_status(uid, states.get(uid) or {}, now, today))
        if len(order) > 80:
            lines.append(f"……还有 {len(order) - 80} 个没列出来，可以直接用 QQ 号开关")
        scope = getattr(self, "connection_scope", None)
        if scope is not None and not scope.is_onebot:
            lines.append("QQ 官方连接不支持主动投递。可用 /主动关 序号 或完整标识取消原有授权。")
            return "\n".join(lines)
        lines.append("改：/主动开 1 3　/主动关 2（也可以直接写 QQ 号）")
        lines.append("让⟨她⟩现在就去找某个人：/主动找 1 [想让⟨她⟩说的事]")
        if not self.reach_on():
            lines.append("注意：主动私聊的总开关或者私聊开关现在是关的，勾了也不会发。")
        return "\n".join(lines)

    async def _reach_status(self, uid: str, st: dict, now: float, today: str) -> str:
        """这个人现在轮不轮得到她去找（不算她自己睡没睡、忙不忙）。"""
        if reach_queue.active(self):  # 2.4.0 候选队列开着时按队列口径说明
            return await reach_queue.status_line(self, uid)
        last_human = await self.db.run(self.db.last_human_ts, uid)
        if not last_human:
            return "对方还没跟⟨她⟩说过话，⟨她⟩不会凭空去找"
        if await self.db.run(self.db.reach_stop, uid):
            return "对方说过别主动找，等对方说可以"
        if problem := reach.broken(st, now):
            return problem
        gap = self.cf("reach", "min_gap_hours", 20.0)
        idle = self.cf("reach", "idle_days", 3.0)
        args = (self.cf("reach", "greet_gap_hours", 4.0), self.ci("reach", "daily_max", 2))
        hours = (now - last_human) / 3600
        ago = f"{hours / 24:.1f} 天" if hours >= 24 else (f"{hours:.1f} 小时" if hours >= 1 else f"{int(hours * 60)} 分钟")
        other = reach.why_not(st, today, now, gap, "other", *args)
        greet = reach.why_not(st, today, now, gap, "greet", *args)
        if other:
            first = other
        elif idle > 0 and now - last_human >= idle * 86400:
            first = f"好久没聊（上次说话 {ago}前），可以找了，等下一次检查"
        elif idle > 0:
            first = f"上次说话是 {ago}前，还没到 {idle:g} 天"
        else:
            first = "「好久没聊」关着"
        return first + ("；问候：" + (greet or "到点按概率发"))

    async def cmd_reach_now(self, text: str) -> str:
        """主人让她现在就主动找某个人。不看她睡没睡、隔了多久，但照样记一笔。"""
        target, _, hint = str(text or "").strip().partition(" ")
        uids = reach.parse_targets(target, await self._reach_order_now())
        if not uids:
            return "用法：/主动找 序号或QQ号 [想让⟨她⟩说的事]。先发 /主动名单 看序号。"
        uid = uids[0]
        if OPEN_ID.fullmatch(uid) or not getattr(getattr(self, "connection_scope", None), "is_onebot", True):
            return "QQ 官方连接不支持主动投递。"
        if not self.private_allowed():
            return "「私聊也启用记忆」关着，⟨她⟩现在不管私聊。"
        await self._load_people()
        await self._load_umos()
        book = await self.db.run(reach.load, self.db, reach.LIST_KEY)
        name = str((book.get(uid) or {}).get("name") or "") or self.names.get(uid, uid)
        if not self._private_umo(uid):
            return "还不知道往哪发：⟨她⟩还没收到过任何消息。先在群里或私聊里跟⟨她⟩说句话再试。"
        now = time.time()
        dt = now_local(self.tz_hours)
        today = dt.strftime("%Y-%m-%d")
        _, state_text, _ = await self._reach_gate_info(dt, today)
        last_human = await self.db.run(self.db.last_human_ts, uid)
        ok = await self._reach_send(
            uid, name, ("manual", hint.strip()), state_text, last_human, now, dt, today
        )
        allowed = await self._route_allowed("people", uid)
        notice = ""
        if allowed is False:
            notice = "\n此人私聊处于关闭状态"
        elif allowed is None:
            notice = "\n无法确认分流名单，本次由管理员手动指定。"
        if not ok:
            return f"没发出去：⟨她⟩没写出能发的话，或者 QQ 那边没发成功（{name} 得是⟨她⟩的好友）。看看日志。" + notice
        st = (await self.db.run(reach.load, self.db, reach.STATE_KEY)).get(uid) or {}
        return f"已经主动找了{name}（{uid}）：「{st.get('last_text', '')}」" + notice

    async def cmd_reach_switch(self, targets: str, on: bool) -> str:
        uids = reach.parse_targets(targets, await self._reach_order_now())
        scope = getattr(self, "connection_scope", None)
        if on and ((scope is not None and not scope.is_onebot) or any(OPEN_ID.fullmatch(uid) for uid in uids)):
            return "QQ 官方连接不支持主动投递，本次名单未改动。"
        if not uids:
            return "没看懂要改谁。先发 /主动名单 看序号，再发 /主动开 1 3 这样的；也可以直接写 QQ 号。"
        await self._load_people()
        async with self._reach_lock:
            book = await self.db.run(reach.load, self.db, reach.LIST_KEY)
            states = await self.db.run(reach.load, self.db, reach.STATE_KEY)
            done = []
            for uid in uids:
                entry = book.setdefault(uid, {"name": self.names.get(uid, ""), "on": False})
                entry["on"] = on
                if not on:
                    entry.pop("skip", None)
                if on and uid in states:
                    states[uid]["unanswered"] = 0  # 重新打开：之前"没回"和发不出去的账不算了
                    states[uid].pop("fails", None)
                done.append(f"{entry.get('name') or uid}（{uid}）")
            if not on:
                await self.db.run(agenda.revoke, self.db, set(uids))
            await self.db.run(reach.save, self.db, reach.LIST_KEY, book)
            await self.db.run(reach.save, self.db, reach.STATE_KEY, states)
        return ("已打开：" if on else "已关掉：") + "、".join(done)
