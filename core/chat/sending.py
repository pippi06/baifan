"""发送顺序、分段、适配器回执与已送达内容入库。"""

from __future__ import annotations

import asyncio
from .state import acquire_queued
import time
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain

from .. import behavior, markers, recall, tells
from ..delivery import Delivery
from ..gallery import used as sticker_used
from ..util import clip

from .state import EXTRA_BOT_MSG, EXTRA_GATE, EXTRA_IDS, EXTRA_TOOL_STEP
from .round_settings import message_settings


class ReplyDelivery:
    async def _take_gate(self, event) -> None:
        """同一个群里同一时间只发一个人的回复：前一个说完，下一个才开口。"""
        gid = str(event.get_group_id() or "")
        if not gid:
            return
        lock = self._gates.setdefault(gid, asyncio.Lock())
        try:
            await acquire_queued(lock, self.GATE_HOLD)
        except asyncio.TimeoutError:
            return  # 等太久就不排了，直接发
        token = object()
        self._gate_owner[gid] = token
        event.set_extra(EXTRA_GATE, (gid, token))
        asyncio.get_running_loop().call_later(self.GATE_HOLD, self._give_gate, gid, token)
        # 和轮次一样：处理这条消息的任务一结束（发完、分条发到一半出错、被取消）就放开，
        # 不用让这个群后面的回复干等 GATE_HOLD 秒
        task = asyncio.current_task()
        if task is not None:
            def done(_t):
                if not self._settling(event):
                    self._give_gate(gid, token)
            task.add_done_callback(done)

    def _give_gate(self, gid: str, token) -> None:
        if self._gate_owner.get(gid) is token:
            self._gate_owner.pop(gid, None)
            lock = self._gates.get(gid)
            if lock is not None and lock.locked():
                lock.release()

    def release_gate(self, event) -> None:
        held = event.get_extra(EXTRA_GATE)
        if held:
            event.set_extra(EXTRA_GATE, None)
            self._give_gate(*held)

    LINE_PAUSE = 0.5  # 两条之间隔多久（秒）：只为了保证先后顺序，不模拟打字

    def _observe_delivery(self, event, delivery: Delivery) -> None:
        key = id(event)
        already = self._observed.get(key)
        self._observed[key] = (event, delivery)
        if already is not None and already[1] is delivery:
            return
        try:
            owner = asyncio.current_task()
        except RuntimeError:
            owner = None
        if owner is not None:
            def _cleanup(_task):
                cur = self._observed.get(key)
                if cur is not None and cur[1] is delivery and getattr(delivery, "observer", None) is None:
                    self._observed.pop(key, None)
            owner.add_done_callback(_cleanup)

    async def _send_lines(self, event, kept: list, quote=None) -> list:
        """把一段话分成几条消息：前几条这里直接发，最后一条（连同表情包）留给 AstrBot 照常发。

        quote 是要引用的消息编号：只加在第一条上。"""
        if any(not isinstance(c, (Comp.Plain, Comp.Image)) for c in kept):
            return kept  # 有语音等其他内容时不拆
        plains = [c for c in kept if isinstance(c, Comp.Plain)]
        if not plains:
            return kept
        others = [c for c in kept if not isinstance(c, Comp.Plain)]
        said = "".join(str(c.text) for c in plains)
        whole = await self._drop_said(event, said, bool(others))
        if recall.void(self, event):
            return []
        if not whole:
            if not others and event.get_extra("baifan_silent_why") and self.stickers.enabled():
                # 私聊里要说的都刚说过：话不重复了，看这句的语气配不配得上一张表情包，配得上就只发它
                row = await self.stickers.auto_pick(said, gid=str(event.get_group_id() or ""))
                if row is not None and Path(str(row["path"])).exists():
                    self._note_sticker(event, row)
                    event.set_extra("baifan_silent_why", None)
                    image = Comp.Image.fromFileSystem(str(row["path"]))
                    event.set_extra("baifan_gallery_image", image)
                    return [image]
            return others  # 话都刚说过，只发表情包
        plains = [Comp.Plain(text=whole)]
        # 对方主动要的出处跟随正文，不把网址单独发成另一条 QQ 消息。
        if event.get_extra("bf_search_links") and "\n来源：http" in whole:
            return plains + others
        parts = [self._tidy(x) for x in self.split_lines(whole)]
        parts = [x for x in parts if x]
        if len(parts) < 2:
            # 不拆：换行压平了就用压平的，再按设置去掉句末句号
            text = parts[0] if parts else self._tidy("".join(str(c.text) for c in plains))
            return ([Comp.Plain(text=text)] if text else []) + others
        sent = 0  # 前面已经确认发出去几条
        if self.closed:
            return []
        delivery = event.get_extra("baifan_delivery")
        if delivery:
            # 两条之间的停顿也可能遇到插件卸载，让收尾能找到已确认的前段，同时绑定任务完成兜底清理。
            self._observe_delivery(event, delivery)
        try:
            for i, part in enumerate(parts[:-1]):
                if self.closed or recall.void(self, event):
                    return []
                head = [Comp.Reply(id=quote)] if quote is not None and i == 0 else []
                result = await event.send(MessageChain(head + [Comp.Plain(text=part)]))
                if result is False:
                    # 明确拒收的这段不入库也不补发，仅把尚未尝试的余段交还框架。
                    if delivery:
                        delivery.failures += 1
                    if recall.void(self, event):
                        return []
                    return [Comp.Plain(text="\n".join(parts[i + 1:]))] + others
                sent = i + 1
                if delivery:
                    delivery.parts.append(part)
                    delivery.successes += 1
                if head:
                    event.set_extra("baifan_quoted", True)
                await asyncio.sleep(self.LINE_PAUSE)
        except Exception as e:
            # 发到一半出错：已经发出去的不再发，剩下的（去过重的那一版）合成一条交给 AstrBot 发。
            # 以前这里把整段原文交回去，前面发过的会再出现一遍，去掉的重复句也回来了
            logger.warning(f"[白饭] 分条发送到第 {sent + 1} 条时失败，剩下的合成一条发：{type(e).__name__}")
            if recall.void(self, event):
                return []
            return [Comp.Plain(text="\n".join(parts[sent:]))] + others
        if recall.void(self, event):
            return []
        return [Comp.Plain(text=parts[-1])] + others

    def _settling(self, event) -> bool:
        return id(event) in self._observed or id(event) in self._delivery_jobs

    def _watch_delivery(self, event, delivery: Delivery) -> None:
        """4.30.4 在最后一次交给框架的发送失败时，可能不调用发送后钩子。"""
        if self.closed:
            self.release_gate(event)
            self.release_turn(event)
            event.set_extra("baifan_delivery", None)
            return
        # 装饰结束后宿主还可能做语音合成、分段和等待。每次交给适配器前重新核对。
        delivery.watch(event, cancelled=(lambda: recall.void(self, event)) if recall.on(self) else None)
        self._observe_delivery(event, delivery)
        owner = asyncio.current_task()
        if owner is not None:
            prefix = delivery.successes

            def done(task):
                if event.get_extra("baifan_delivery") is delivery:
                    unfinished = task.cancelled() or (prefix > 0 and delivery.successes == prefix)
                    self._finish_delivery(event, delivery, interrupted=unfinished)
            owner.add_done_callback(done)

    def _finish_delivery(self, event, delivery: Delivery, *, interrupted=False) -> asyncio.Task:
        # 同步认领，两个入口谁先到都共用同一份结果。绝不重新投递。
        key = id(event)
        job = self._delivery_jobs.get(key)
        if job is not None:
            return job
        self._observed.pop(key, None)
        event.set_extra("baifan_delivery", None)
        delivery.detach(event)
        if interrupted and not delivery.failures:
            # 例如前段已发，等待下一段期间被取消，发送观察器还没见到最后一段。
            delivery.failures += 1
        job = asyncio.create_task(self._commit_delivery(event, delivery))
        self._delivery_jobs[key] = job

        def done(t):
            self._delivery_jobs.pop(key, None)
            if not t.cancelled() and (err := t.exception()) is not None:
                self.metrics.faults["发送收尾"] += 1
                logger.warning(f"[白饭] 记录发送结果失败：{type(err).__name__}")
        job.add_done_callback(done)
        return job

    async def drain_deliveries(self) -> None:
        """等任务结束回调和收尾写库完成。停用时只结算已经确认的部分。"""
        await asyncio.sleep(0)
        if self.closed:
            for event, delivery in list(self._observed.values()):
                self._finish_delivery(event, delivery, interrupted=True)
        while self._delivery_jobs:
            await asyncio.gather(*(asyncio.shield(j) for j in tuple(self._delivery_jobs.values())),
                                 return_exceptions=True)

    @message_settings
    async def after_sent(self, event) -> None:
        """正常钩子也走同一份收尾。外层事件被取消时，已经确认的结果仍要落库。"""
        if event.get_extra(EXTRA_TOOL_STEP) is True:
            return
        delivery = event.get_extra("baifan_delivery")
        job = self._delivery_jobs.get(id(event))
        if delivery is not None and not self.closed:
            job = self._finish_delivery(event, delivery)
        if job is not None:
            await asyncio.shield(job)
        elif not self._settling(event):
            self.release_gate(event)
            if self._turn_over(event):
                self.release_turn(event)

        social = getattr(self, "social250", None)
        if (social and delivery is not None and not self.closed and not delivery.repeat
                and delivery.outcome == "回了" and event.get_extra(EXTRA_BOT_MSG)
                and not event.get_extra("bf_social250_done") and delivery.transcript()):
            event.set_extra("bf_social250_done", True)
            journey = getattr(self, "journey260", None)
            if journey and journey.profiles:
                try:
                    await journey.after_reply(event, delivery.transcript(), event.get_extra(EXTRA_BOT_MSG))
                except Exception as exc:
                    logger.warning("[白饭] 本轮成长未记录：%s", type(exc).__name__)
            try:
                await social.after_reply(event, delivery.transcript())
            except Exception as exc:
                logger.warning("[白饭] 娱乐分享已跳过：%s", type(exc).__name__)

    async def _commit_delivery(self, event, delivery: Delivery) -> None:
        try:
            self.metrics.finish(event, delivery.outcome)
            gid = str(event.get_group_id() or "")
            uid = "" if delivery.repeat else str(event.get_sender_id() or "")
            sid = f"g:{gid}" if gid else f"p:{uid}"
            if not gid:
                self._private_done(event, delivery.outcome)
            if delivery.outcome != "回了":
                logger.warning(f"[白饭] {sid} 消息 {event.get_extra(EXTRA_IDS)} {delivery.outcome}")
            said = delivery.transcript()
            if not said:
                return
            args=(sid, str(event.get_self_id() or "bot"), said, gid, uid)
            if event.get_extra("bf_living"):
                msg_id=await self._record_bot(*args,living=tuple(event.get_extra(EXTRA_IDS) or ()))
            else:
                msg_id=await self._record_bot(*args)
            event.set_extra(EXTRA_BOT_MSG, msg_id)
            recall.answered(self, event)
            if gid and tells.obeyed(event, "end"):  # 他收尾了，她回完这句就不再自己接着跟他聊
                self.get_air(gid).recent_targets.pop(uid, None)
            if gid and uid and delivery.outcome == "回了":
                try:
                    from . import pictures
                    pictures.remember(self, event, sid, uid, said, msg_id)
                except Exception as exc:
                    logger.debug("[白饭] 图片追问未记录：%s", type(exc).__name__)
            if not gid:
                identity = event.get_extra("bf_private_context")
                self.get_sess(sid).last_private_reply = (msg_id, identity, bool(delivery.failures)) if identity else None
            selected = event.get_extra("baifan_gallery_item")
            if selected and delivery.sticker_confirmed:
                await self.db.run(sticker_used, self.db, selected[0])
            if uid:
                self.with_bot[uid] = await self._familiarity(uid) + 1
                await self.db.run(self.db.bump_with_bot, uid)
        finally:
            self.release_gate(event)
            self.release_turn(event)

    async def note_sent(self, gid: str, what: str) -> None:
        """榜单、日报、见闻、点歌是功能发的，不是她说的话：只在群记录里留一句短的，问起来她知道就行。
        不动接话状态；uid 写 markers.NOTE，统计她说过什么、反思、算开口时间的地方都不算它。"""
        if self.closed or not gid or not self.group_allowed(gid):
            return
        try:
            await self.db.run(self.db.add_message, "g:" + gid, markers.NOTE, "我", f"[{clip(what, 60)}]", True)
        except Exception as exc:  # noqa: BLE001 - 东西已经发出去了，记不下不算失败
            logger.warning("[白饭] 发送备注没记下：%s", type(exc).__name__)

    async def _record_bot(self, sid: str, bot_id: str, text: str, gid: str, target: str, *, living=None) -> int:
        """把机器人自己说的话存进聊天记录，并更新它在这个群的状态。"""
        now = time.time()
        # reply_to 记下这句是回谁的：之后"他在别处聊过什么"要靠它配对，不然会把回乙的话接到甲头上
        args=(sid,bot_id or "bot","我",clip(text,500),True,str(target or ""))
        if living is None:
            msg_id=await self.db.run(self.db.add_message,*args)
        else:
            msg_id=await self.db.run(self.db.add_living_reply,*args,living)
        self._last_bot_any = now
        if gid:
            st = self.get_air(gid)
            st.last_bot_ts = now
            st.last_bot_target = target
            if target:
                st.recent_targets[target] = now
                for u in [u for u, t in st.recent_targets.items() if now - t > 900]:
                    del st.recent_targets[u]
            st.will = 0.0
            st.since_bot = 0  # 此时下一轮可能已在排队，不在这里清除在途占位。
            st.bot_said.append((now, text))
        behavior.bot_sent(self, sid, msg_id, "reply" if bot_id else ("reach" if target else "share"), now)
        return msg_id
