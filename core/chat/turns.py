"""群聊和私聊的连续输入合并、排队、超时与释放。"""

from __future__ import annotations

import asyncio
from .state import acquire_queued
import time

import astrbot.api.message_components as Comp
from astrbot.api import logger

from .. import outgoing
from ..metering import ROUND
from .state import (
    EXTRA_CHIME, EXTRA_GROUP_WAIT, EXTRA_IDS, EXTRA_MERGE_TEXT, EXTRA_POKED, EXTRA_TURN, FOLLOW_REASON,
    GroupInput, GroupWait, Parsed, PrivateWait, is_chime,
)


class ConversationTurns:
    # 前面那条还在正常写，后面的就一直排着。提前放开的话，宿主会把后来的消息塞进正在写的那次请求，
    # 几个人只剩一条回复，还引用错人。所以只有下面两种情况才中止前面那条，而且得真有人在等。
    TURN_HOLD = 180.0  # 这么久（秒）没有一点动静，当成模型卡死
    TURN_AGAIN = 60.0  # 连着卡死两条、还没恢复的会话，只再等这么久
    TURN_LIMIT = 420.0  # 一直有动静（反复用工具）的，一轮最多占这么久
    TURN_WAIT = 900.0  # 排队的人最多等这么久
    TURN_WAIT_CHIME = 95.0  # 她自己想插的话，等这么久就算了
    TURN_CONFIRM = 10.0  # 占了轮次却一直没去请求模型（被别的插件接走了）：这么久后放开

    async def _queue_turn(self, event, sid: str, action):
        """同一个会话里她一次只写一条回复。

        以前对方隔几秒连发几条，每条各回一次，这几次是同时写的、互相看不见，
        于是同一句话说好几遍。现在后来的先排队：等前一条发完再写（这时能看到自己刚说了什么）；
        排队期间同一个人又发的图文并进来，只回一次。
        """
        kind = action[0] if action else ""
        # 内置 runner 在 on_llm_request 之前已经选择输出方式。只覆盖白饭自己的 QQ 轮次。
        handled = kind == "llm" or (
            action is None and event.get_extra(EXTRA_IDS) and event.is_at_or_wake_command
            and not event.get_extra(EXTRA_POKED)  # 戳一下是空消息，没决定回就不会有回复，别占着位子
        )
        if handled:
            outgoing.guard(self, event)
            if event.get_platform_name() == "aiocqhttp":
                event.set_extra("enable_streaming", False)
        if not self.cb("context", "one_at_a_time", True) or (action is not None and kind != "llm"):
            return action
        ids = list(event.get_extra(EXTRA_IDS) or [])
        if kind != "llm":
            # 没有动作＝交给 AstrBot：只有它真会去请求模型的消息才排队
            try:
                goes = bool(event.is_at_or_wake_command) and not event.is_stopped()
            except Exception:
                goes = False
            if not goes or not ids or not handled:
                return action
        text = action[1] if kind == "llm" else str(event.message_str or "")
        uid = str(event.get_sender_id() or "")
        key = (sid, uid)
        lock = self._turns.setdefault(sid, asyncio.Lock())
        mine = None
        if sid.startswith("g:"):
            # 群消息在 _gwait 中持续接收追加，直到本轮真正取得锁。
            mine = event.get_extra(EXTRA_GROUP_WAIT)
            if mine is not None and lock.locked():
                self._twait[key] = mine
        elif lock.locked():
            ahead = self._twait.get(key)
            images = self._direct_images(event)
            mergeable = (kind != "llm" and self._private_mergeable(event)
                         and bool(text.strip() or images) and (not images or self.private_merge_base() > 0))
            if ahead is not None and not ahead.closed and mergeable and ahead.origin == event.unified_msg_origin:
                ahead.images.extend(images)
                ahead.texts.append(str(event.get_extra(EXTRA_MERGE_TEXT) or text))
                ahead.ids.extend(ids)
                if sid.startswith("p:"):
                    self._private_done(event, "排队时并进他前一条消息里一起回")
                self._note_diag(event, "并进别的消息", code="joined")
                return ("skip", "")
            if ahead is not None:
                ahead.closed = True
            # 独立转发和引用图片必须保留宿主的完整消息链。
            if mergeable:
                now = time.monotonic()
                mine = self._twait[key] = PrivateWait([], [], now, now, origin=event.unified_msg_origin)
        try:
            got = await self._take_turn(event, sid, uid)
        finally:
            if mine is not None:
                mine.closed = True
                if self._twait.get(key) is mine:
                    del self._twait[key]
        if not got:
            return self._turn_missed(event, sid)
        if mine is None or isinstance(mine, GroupWait) or not mine.texts:
            return action
        self._append_private(event, text, mine.texts, mine.images, ids + mine.ids)
        logger.info(f"[白饭] {sid} 等前一条回复时对方又发了 {len(mine.texts)} 条，合成一次回复")
        return action

    async def _take_turn(self, event, sid: str, uid: str) -> bool:
        """排到这个会话的轮次为止。等得太久返回 False。"""
        lock = self._turns.setdefault(sid, asyncio.Lock())
        chime = is_chime(event) and event.get_extra(EXTRA_CHIME) != FOLLOW_REASON
        # 只有真在等她回的人才算数：为了插一句闲话，不值得中止别人那条
        lock.baifan_asking = getattr(lock, "baifan_asking", 0) + (not chime)
        try:
            await acquire_queued(lock, self.TURN_WAIT_CHIME if chime else self.TURN_WAIT)
        except asyncio.TimeoutError:
            return False
        finally:
            lock.baifan_asking -= not chime
        token = object()
        self._turn_owner[sid] = token
        if sid.startswith("g:"):
            self.get_air(sid[2:]).active_speaker = (
                uid, event.unified_msg_origin, time.time(), event.get_extra("bf_pending_seq")
            )
        event.set_extra(EXTRA_TURN, (sid, token))
        loop = asyncio.get_running_loop()
        # 模型接口报错时 AstrBot 直接把错误信息发出去，不经过我们放开轮次的那两个环节，
        # 以前要干等很久。AstrBot 给每条消息单开一个任务从头处理到尾，
        # 这个任务一结束（发完了、出错了、被取消了）就放开，后面排队的人不用等。
        task = asyncio.current_task()
        self._watch_turn(event, sid, token, task, time.monotonic())
        loop.call_later(self.TURN_CONFIRM, self._turn_unused, event)
        if task is not None:
            task.add_done_callback(lambda t, e=event, s=sid, k=token: self._turn_task_done(e, s, k, t))
        return True

    def _watch_turn(self, event, sid: str, token, task, began: float, seen=None, alive: float = 0.0) -> None:
        """隔几秒看一眼占着轮次的这条还有没有动静。没人在等就不管它，慢一点也让它写完。"""
        if self._turn_owner.get(sid) is not token:
            return
        now = time.monotonic()
        round_ = event.get_extra(ROUND) or {}
        bill = round_.get("billing") or {}
        delivery = event.get_extra("baifan_delivery")
        # 模型每成功返回一次、工具跑完接着问、查完一次、发出去一段，都算有动静。反复失败重试不算。
        mark = (event.get_extra("baifan_turn_used"), event.get_extra("baifan_llm_back"),
                bill.get("models", 0) - bill.get("failed", 0), bill.get("searches", 0),
                round_.get("steps", 0),
                delivery.successes if delivery else 0)
        if mark != seen:
            seen, alive = mark, now
        hold = min(self.TURN_HOLD, self.TURN_AGAIN) if self._turn_stuck.get(sid, 0) >= 2 else self.TURN_HOLD
        if getattr(self._turns.get(sid), "baifan_asking", 0) and (now - alive >= hold or now - began >= self.TURN_LIMIT):
            self._turn_stuck[sid] = self._turn_stuck.get(sid, 0) + 1
            self._abort_turn(event, sid, token, task, int(now - began))
            return
        asyncio.get_running_loop().call_later(
            min(5.0, self.TURN_HOLD / 4), self._watch_turn, event, sid, token, task, began, seen, alive)

    def _abort_turn(self, event, sid: str, token, task, spent: int) -> None:
        """这一轮卡死了，后面还有人等。模型没回来的连请求一起停掉：只放开轮次的话，下一个人会被宿主并进这次卡死的请求。"""
        logger.warning(f"[白饭] {sid} 有一条回复 {spent} 秒了还没写完，后面有人在等，先跳过它")
        if (task is None or task.done() or event.get_extra("baifan_llm_back")
                or not event.get_extra("baifan_turn_used")):
            self._give_turn(sid, token)
            return
        task.cancel()
        asyncio.get_running_loop().call_later(10.0, self._give_turn, sid, token)  # 停不下来也不能一直堵着
        self.metrics.finish(event, "模型一直没返回，已跳过")
        outgoing.report(self, event, f"模型 {spent} 秒没有返回内容，后面还有人在等，这条先跳过了。")
        if not event.get_group_id():
            self._private_done(event, "模型一直没返回，已跳过")
        if not outgoing.hush(event):
            self.spawn(outgoing.apologize(self, event))

    def _turn_missed(self, event, sid: str):
        """排了很久还没轮到。这时再去请求只会被并进别人那轮，不如请他再说一遍。"""
        logger.warning(f"[白饭] {sid} 排队太久，这条没有回")
        if not outgoing.hush(event):
            self.spawn(outgoing.apologize(self, event, outgoing.CROWDED if event.get_group_id() else None))
        if not event.get_group_id():
            self._private_done(event, "排队太久，没有回")
        self._note_diag(event, "排队太久", "前面的一直没写完，这条没有回", code="queue")
        return ("skip", "")

    def _turn_over(self, event) -> bool:
        """这一轮是不是真写完了。用工具前先说的半句也会走发送，那时放开轮次，下一个人的话就被并进来了。"""
        return bool(event.get_extra("baifan_llm_back") or event.get_extra(outgoing.EXTRA_FAULT)
                    or not event.get_extra("baifan_turn_used"))

    async def queue_bare_call(self, event) -> bool:
        """只 @ 不说话的由宿主直接发起回复，不经过 handle_group。她正在回别人时，在宿主动手之前先排队，
        不然会被并进别人那一轮：别人的问题作废重写，两个人只得一条。返回 False 表示这条不回了。"""
        gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
        if not (self.group_allowed(gid) if gid else self.private_allowed()) or not self._bare_call_goes(event):
            return True
        outgoing.guard(self, event)
        if not self.cb("context", "one_at_a_time", True):
            return True
        sid = f"g:{gid}" if gid else f"p:{uid}"
        lock = self._turns.get(sid)
        if lock is not None and lock.locked():
            event.set_extra("bf_bare_queued", True)
            event.set_extra("bf_bare_since", time.time())
        event.set_extra("bf_bare_turn", True)
        if await self._take_turn(event, sid, uid):
            return True
        self._turn_missed(event, sid)
        return False

    def _bare_call_goes(self, event) -> bool:
        """是不是宿主会替她应一声的那种消息：只有一个 @ 她，或者只有唤醒前缀。"""
        parts = [c for c in event.get_messages() or [] if not (isinstance(c, Comp.Plain) and not str(c.text or "").strip())]
        if len(parts) != 1:
            return False
        try:
            settings = self.context.get_config(umo=event.unified_msg_origin).get("platform_settings") or {}
        except Exception:
            settings = {}
        if not settings.get("empty_mention_waiting_need_reply", True):
            return False
        part = parts[0]
        if isinstance(part, Comp.At):
            return str(part.qq) == str(event.get_self_id()) and bool(settings.get("empty_mention_waiting", True))
        return isinstance(part, Comp.Plain) and part.text.strip() in self._wake_prefixes(event)

    @staticmethod
    def _append_private(event, first, texts, images, ids):
        """合并后仍交给宿主处理图片，保留首条引用，后来的纯文字引用已写进 texts。"""
        merged = "\n".join(t for t in [first, *texts] if t)
        event.message_str = event.message_obj.message_str = merged
        event.set_extra(EXTRA_IDS, list(ids))
        comps = list(event.get_messages() or [])
        if all(isinstance(c, Comp.Plain) for c in comps):
            comps = [Comp.Plain(text=merged)] if merged else []
        elif tail := "\n".join(t for t in texts if t):
            comps.append(Comp.Plain(text=("\n" if first else "") + tail))
        event.message_obj.message = comps + images

    def _give_turn(self, sid: str, token) -> None:
        if self._turn_owner.get(sid) is token:
            self._turn_owner.pop(sid, None)
            if sid.startswith("g:") and (st := self.airs.get(sid[2:])) is not None:
                st.active_speaker = ()
            lock = self._turns.get(sid)
            if lock is not None and lock.locked():
                lock.release()

    def release_turn(self, event) -> None:
        held = event.get_extra(EXTRA_TURN)
        if held:
            event.set_extra(EXTRA_TURN, None)
            self._give_turn(*held)

    def _hold_pending(self, event, st, until: float) -> None:
        """她要开口了：在回完之前，这个群先不再主动插话、接话。

        正常是 after_llm 清掉。模型接口报错时可能走不到该钩子，以前要干等到 until；
        现在处理这条消息的任务一结束就清——只清自己设的这一个，别的消息后来设的不碰；
        只在已经去请求过模型或任务被取消时清（取消等待不能让群内两分钟无法接话）。"""
        st.hold_pending(event, until)

        def done(_t) -> None:
            try:
                aborted = _t.cancelled() or _t.exception() is not None
                if event.get_extra("baifan_turn_used") or aborted:
                    st.release_pending(event)
                if aborted and not event.get_extra("baifan_turn_used"):
                    st.refund_chime(event)
            except Exception:
                pass

        task = asyncio.current_task()
        if task is not None:
            task.add_done_callback(done)

    def _turn_task_done(self, event, sid: str, token, task=None) -> None:
        """处理这条消息的任务结束了。已经去请求过模型的，这时候不管成没成都放开轮次。

        还没请求模型就正常结束的不在这里放（交给 _turn_unused 那 10 秒）：万一哪个版本的 AstrBot
        是在另一个任务里才去请求模型的，这里放早了会让两条回复同时写；
        但若本任务自身因取消或未捕获异常终止，后续不会再进入 inject，立即释放 _turn_owner。"""
        try:
            aborted = task is not None and (task.cancelled() or task.exception() is not None)
            # 有发送结果时由收尾任务在入库后释放，下一轮才能看见本轮已经说了什么。
            if ((event.get_extra("baifan_turn_used") or aborted or event.get_extra("bf_bare_turn"))
                    and not self._settling(event)):
                self._give_turn(sid, token)
        except Exception:
            pass

    def _turn_unused(self, event) -> None:
        if not event.get_extra("baifan_turn_used"):
            self.release_turn(event)
            gid = str(event.get_group_id() or "")
            if gid and (st := self.airs.get(gid)) is not None:
                st.release_pending(event)
                st.refund_chime(event)

    async def _debounce(self, w: GroupWait, base: float, chime: bool):
        """有新消息时重新计算等待时间，图片打断时立即结束。"""
        deadline = w.last + (12.0 if chime else base * 3)
        while base > 0 and not w.closed:
            wait = base if chime else self._merge_wait(w.parts[-1].text, base)
            left = min(w.last + wait, deadline) - time.monotonic()
            if left <= 0:
                break
            w.changed.clear()
            try:
                await asyncio.wait_for(w.changed.wait(), left)
            except asyncio.TimeoutError:
                break

    def _merge_wait(self, text: str, base: float | None = None) -> float:
        """这条之后再等多久。话像是说完了（有句末标点）就少等一会儿。"""
        if base is None:
            base = max(self.cf("context", "private_merge_wait", 2.0), 0.0)
        last = str(text or "").rstrip()[-1:]
        return base * (0.6 if last and last in "。？！?!~～" else 1.0)

    @staticmethod
    def _group_mergeable(event) -> bool:
        """这条群消息能不能和前后几条并在一起回：只合并文字、图片和 @ 机器人，引用另起一轮。"""
        try:
            return all(isinstance(c, (Comp.Plain, Comp.Image)) or
                       (isinstance(c, Comp.At) and str(c.qq) == str(event.get_self_id()))
                       for c in (event.get_messages() or []))
        except Exception:
            return False

    def _group_wait_open(self, gid: str, uid: str) -> GroupWait | None:
        w = self._gwait.get((gid, uid))
        return w if w is not None and not w.closed else None

    async def _group_wait(self, gid, uid, event, part: GroupInput, *, chime=False) -> GroupWait | None:
        # 决策期间有查库等异步步骤。在同一段同步代码中复查、加入或建立唯一窗口。
        w = self._group_wait_open(gid, uid)
        if w is not None:
            if w.origin == event.unified_msg_origin and (not part.images or w.accepting_images):
                w.add(part)
                return None
            w.interrupt()
        w = self._gwait[gid, uid] = GroupWait(part.mid, origin=event.unified_msg_origin)
        event.set_extra(EXTRA_GROUP_WAIT, w)
        w.add(part)
        base = (
            self.cf("air", "debounce_sec", 4.0, gid=gid, uid=uid) if chime
            else self.cf("context", "group_merge_wait", 4.0, gid=gid, uid=uid)
        )
        w.accepting_images = bool(part.images and part.rank and base > 0)
        await self._debounce(w, max(base, 0.0), chime)
        w.accepting_images = False
        return w

    @staticmethod
    def _private_mergeable(event) -> bool:
        """保留来图。引用图或只有引用编号的消息单独交给宿主解析。"""
        for c in event.get_messages() or []:
            if isinstance(c, Comp.Reply):
                if not c.chain and not c.message_str:
                    return False
                if any(isinstance(i, Comp.Image) for i in c.chain or []):
                    return False
            elif not isinstance(c, (Comp.Plain, Comp.Face, Comp.Image)):
                return False
        return True

    def private_merge_base(self) -> float:
        return self.cf("context", "private_merge_wait", 4.0)

    async def _interrupt_private(self, uid: str) -> None:
        waiting = self._pwait.get(uid)
        if waiting is not None:
            # 先让更早的图文进入轮次队列，避免引用或转发先拿锁。
            waiting.closed = True
            waiting.changed.set()
            await waiting.advanced.wait()

    async def _merge_private(self, event, uid: str, p: Parsed, msg_id: int):
        """私聊窗口内连续发的图片和问题合成一轮，返回 skip 的后续事件不单独回复。"""
        base = self.private_merge_base()
        waiting = self._pwait.get(uid)
        if (base <= 0 or not self._private_mergeable(event) or not (p.text or p.images)
                or not event.is_at_or_wake_command):
            await self._interrupt_private(uid)
            return None
        now = time.monotonic()
        if waiting is not None and not waiting.closed and waiting.origin == event.unified_msg_origin:
            waiting.images.extend(self._direct_images(event))
            waiting.texts.append(str(event.get_extra(EXTRA_MERGE_TEXT) or p.text))
            waiting.ids.append(msg_id)
            waiting.last = now
            waiting.changed.set()
            return ("skip", "")

        w = self._pwait[uid] = PrivateWait([p.text], [msg_id], now, now, origin=event.unified_msg_origin)
        limit = base * 4  # 对方一直在发也不能无限等
        try:
            while not w.closed:
                deadline = min(w.last + self._merge_wait(w.texts[-1], base), w.start + limit)
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                w.changed.clear()
                try:
                    await asyncio.wait_for(w.changed.wait(), left)
                except asyncio.TimeoutError:
                    break
        finally:
            w.closed = True
            if self._pwait.get(uid) is w:
                del self._pwait[uid]
            w.advanced.set()
        if len(w.texts) > 1:
            self._append_private(event, w.texts[0], w.texts[1:], w.images, w.ids)
            # 这条之后要是又排队并进别的消息里，带过去的得是合并后的全部，不能只剩第一句
            event.set_extra(
                EXTRA_MERGE_TEXT,
                "\n".join(filter(None, [str(event.get_extra(EXTRA_MERGE_TEXT) or w.texts[0])] + w.texts[1:])),
            )
            logger.info(f"[白饭] 私聊 {uid} 连发 {len(w.texts)} 条，合成一次回复")
        return None
