"""群聊和私聊入口，判断是否开口、接话、跟读或回应动作。"""

from __future__ import annotations

import asyncio
import hashlib
import random
import time
from collections import OrderedDict

import astrbot.api.message_components as Comp
from astrbot.api import logger

from .. import air, behavior, learning, life_state, memory, myself, recall, why
from .. import decision as judge
from ..util import clip, in_window, now_local

from .state import (
    DIRECT_REASONS, EXTRA_CHIME, EXTRA_GROUP_INPUT, EXTRA_GROUP_WAIT, EXTRA_IDS,
    EXTRA_MERGE_TEXT, EXTRA_POKED, EXTRA_PRIVATE_DONE, EXTRA_QUOTE_TS, FOLLOW_REASON,
    GroupInput, Parsed,
)
from .language import DEFAULT_ROAST_WORDS
from .round_settings import message_settings


class IncomingMessages:
    # ------------------------------------------------------------------
    # 群消息
    # ------------------------------------------------------------------

    def _quiet_multiplier(self) -> float:
        """安静时段（比如半夜）它不怎么想说话；刚说过话说明被吵醒了，不打折。"""
        factor = life_state.chime_factor(self)  # 此刻状态（忙时少插话），没开时为 1.0
        return 0.25 * factor if self._quiet_now() else factor

    def _quiet_now(self) -> bool:
        window = str(self.c("air", "quiet_hours", "02:00-08:30") or "")
        return in_window(now_local(self.tz_hours), window) and time.time() - self._last_bot_any >= 1200

    @message_settings
    async def handle_group(self, event, commands: set[str]):
        """返回 None（什么都不做）、("say", 文字)、("llm", 提示词) 或 ("skip", "")。"""
        self.metrics.begin(event)
        gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
        try:
            action = await self._handle_group(event, commands)
            action = await life_state.hold(self, event, action)  # 睡着时被叫到、晚点再回：在排队前等着
            if event.get_extra("bf_learning_receipt"):
                return action
            fw = event.get_extra("baifan_forward")
            if fw and not event.is_at_or_wake_command and (not action or action[0] != "llm"):
                # 未被叫到的合并转发只留本群短摘录，追问时才读取。
                ids = event.get_extra(EXTRA_IDS) or ()
                mid = ids[0] if ids else None
                if not recall.recalled(self, mid):
                    self.get_sess(f"g:{gid}").forwards.append({"ts": fw["ts"], "text": fw["text"][:512], "mid": mid})
                event.set_extra("baifan_forward", None)
            action = await self._queue_turn(event, f"g:{gid}", action)
            action = recall.settle(self, event, action)
            w = event.get_extra(EXTRA_GROUP_WAIT)
            if w is not None and (not action or action[0] == "llm"):
                action = self._take_group(event, w, action)
            if action and action[0] == "skip" and (st := self.airs.get(gid)) is not None:
                st.release_pending(event)
                st.refund_chime(event)
            return action
        except BaseException:
            self._forget_push(event)
            # 框架可能捕获上层异常后继续处理同一任务，不能只依赖任务结束回调。
            if (st := self.airs.get(gid)) is not None:
                st.release_pending(event)
                st.refund_chime(event)
            self.release_turn(event)
            raise
        finally:
            w = event.get_extra(EXTRA_GROUP_WAIT)
            if w is not None:
                w.closed = True
                if self._gwait.get((gid, uid)) is w:
                    del self._gwait[gid, uid]
                event.set_extra(EXTRA_GROUP_WAIT, None)

    def _take_group(self, event, w, action):
        # 排队时其他轮次可能已接手，取锁后只消费仍归本轮、还未消费的消息。
        parts = [part for part in w.parts if part.owner == w.owner and not part.taken]
        if not parts:
            self._note_diag(event, "并进别的消息", code="joined")
            self.release_turn(event)
            return ("skip", "")
        for part in parts:
            part.taken = True
        event.set_extra(EXTRA_IDS, [part.mid for part in parts])
        rank = max(part.rank for part in parts)
        if rank:
            self.get_air(str(event.get_group_id())).refund_chime(event)
        if rank == 2:
            event.set_extra(EXTRA_CHIME, None)
        elif rank == 1 and event.get_extra(EXTRA_CHIME) not in DIRECT_REASONS:
            event.set_extra(EXTRA_CHIME, "有人提到我")
        if len(parts) == 1 and parts[0].mid == w.owner:
            return action
        texts = [part.text for part in parts if part.text]
        merged = "\n".join(texts)
        event.message_str = merged
        try:
            event.message_obj.message_str = merged
            event.message_obj.message = [img for part in parts for img in part.images]
            if merged:
                event.message_obj.message.append(Comp.Plain(text=merged))
        except Exception:
            pass
        logger.info(f"[白饭] 群消息合并 {len(parts)} 条，首条 #{w.owner}")
        return ("llm", merged) if action else None

    def answer_bare_call(self, event) -> bool:
        """只 @ 不说话的消息由宿主直接发起回复，不经过 handle_group。睡觉和防机器人循环的规矩在这里补上。"""
        gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
        if not life_state.bare_call(self, event, uid, bool(gid)):
            self._note_diag(event, "睡眠策略跳过", "只叫了一声，⟨她⟩在睡觉", gid=gid, uid=uid, code="asleep",
                            mode=life_state.sleep_mode(self))
            return False
        if gid and judge.mode(self) != "off" and judge.loop_block(self, gid, uid, time.time()):
            self._note_diag(event, "智能决策跳过", "对方是机器人，已经回过几次", gid=gid, uid=uid, code="bot_loop")
            return False
        return True

    async def _handle_group(self, event, commands: set[str]):
        gid = str(event.get_group_id() or "")
        if not self.group_allowed(gid):
            if event.is_at_or_wake_command:
                self._note_diag(event, "没交给白饭", code="group_off" if self.enabled() else "off")
            else:
                self._note_diag(event, "没交给白饭", code="notice")
            return None
        uid = str(event.get_sender_id() or "")
        self_id = str(event.get_self_id() or "")
        if not uid or uid == self_id:
            self._note_diag(event, "⟨她⟩自己发的", code="notice")  # 有的客户端会把她发的话也报上来
            return None
        self.ensure_background()
        self.qq.capture(event)
        if await recall.notice(self, event):
            self._note_diag(event, "撤回通知", code="notice")
            return None

        p = self.parse_event(event)
        called_only = self.cb("air", "called_only", False, gid=gid, uid=uid)
        if p.poke_target:
            if called_only or life_state.poke(self, event, gid, uid):
                if p.poke_target != self_id:
                    self._note_diag(event, "群友互相戳", code="notice")
                elif called_only:
                    self._note_diag(event, "仅被叫未点名", "⟨白饭⟩当时在「只在被叫时回复」模式，戳一戳不算叫到⟨她⟩",
                                    gid=gid, uid=uid, key="air.called_only", code="called_only")
                event.should_call_llm(True)
                return ("skip", "")
            return await self._handle_poke(event, gid, uid, self_id, p)
        # 仅处理发言者本人在群里单独说的短语，不将回复引用、转发或代他人操作视为选择。
        # 宿主会先剥掉唤醒前缀的斜杠，所以看这条算不算叫到她。前后的标点不影响意思；「可以学我？」像在问，不算。
        phrase = p.text.strip()
        opt = phrase.strip("/ \t\n，,。.！!~～…、；;：:")
        opt = "别学我" if opt.rstrip("？? ") == "别学我" else opt
        if (opt in ("别学我", "可以学我")
                and (phrase.startswith("/") or p.at_bot or event.is_at_or_wake_command)
                and not p.at_targets and not p.images and not p.forward_ids
                and not p.reply_uid and not p.reply_text):
            result = await self.db.run(learning.self_choice, self.db, "g:" + gid, uid, opt == "别学我")
            event.should_call_llm(True)
            event.set_extra("bf_learning_receipt", True)
            self._note_diag(event, "已答复", code="receipt")
            return "say", result
        if self.is_command(event, p.text, commands) or not (p.outline or self._quote_only(event)):
            self._note_diag(event, "命令" if p.text else "通知", code="command" if p.text else "notice")
            return None

        if p.at_bot and not p.at_targets and event.is_at_or_wake_command and (note := self.wordless(event)):
            self._speak_for(event, p, note)
        sid = f"g:{gid}"
        name = memory.display_name(event.get_sender_name() or uid)
        await self._read_forward(event, p, sid, name)
        now = time.time()
        lowered = p.text.lower()
        # 明确 @ 白饭并引用图片，引用作者是图片来源。
        quoted_image = p.at_bot and any(
            isinstance(c, Comp.Reply) and any(isinstance(part, Comp.Image) for part in c.chain or ())
            for c in event.get_messages() or ())
        directed_elsewhere = bool((p.reply_uid and not p.reply_is_bot and not quoted_image) or p.at_targets)
        if directed_elsewhere and p.outline:  # 引用一条再只 @ 她，就是让她看那条，不算说给别人听的
            event.set_extra("bf_addressed_others", True)
        await self.meet_self()
        named, unsure = (False, False) if directed_elsewhere else self.name_called(lowered)
        wake = bool(event.is_at_or_wake_command)
        if unsure and (wake or p.at_bot or p.reply_is_bot):
            unsure = False  # 已经 @ 了、引用了，不用再看名字
        elif unsure and (self.cb("air", "called_only", False, gid=gid, uid=uid) or not self.unsure_allowed(gid)):
            # 只在被叫时才回的群、这一小时已经问过好几回的：不再多花钱，按规则算
            named, unsure = any(n and myself.called(n, lowered) for n in self.bot_names()), False
        elif unsure and (meant := await self.name_meant(sid, p.text)) is not None:
            # 「判断」线路单独选了模型：它先看过了。说不是在叫，这句就当平常的群聊；说是，就照被叫到的回
            named, unsure = meant, False
        to_bot = wake or p.at_bot or p.reply_is_bot or named
        if unsure and not (wake or p.at_bot or p.reply_is_bot):
            event.set_extra("bf_name_unsure", True)  # 话里有她的名字，但可能只是碰巧带上：让她自己看
        to_other = not to_bot and directed_elsewhere
        why.mark(event, "seen", called=to_bot)
        reply_to = ""
        if not to_bot:
            reply_to = p.reply_uid or (p.at_targets[0][0] if p.at_targets else "")

        await self._remember_umo(sid, event.unified_msg_origin)
        msg_id = await self.db.run(
            self.db.add_message, sid, uid, name, clip(self.with_quote(p) or "[引用了一条消息]", 500), False, reply_to, to_bot
        )
        event.set_extra(EXTRA_IDS, [msg_id])
        behavior.on_message(self, sid, uid, p, msg_id, now, event.unified_msg_origin)
        recall.note(self, event, sid, uid, msg_id, now, p.text)
        if p.reply_is_bot and p.reply_time:
            event.set_extra(EXTRA_QUOTE_TS, p.reply_time)
        # "和它聊过几次"在它真的回了话之后才加，这里只记发言
        await self._touch(uid, name, False)
        for key, url, is_sticker in p.images:
            await self.stickers.note(key, url, is_sticker, event.unified_msg_origin)

        st = self.get_air(gid)
        gap_before = now - st.last_human_ts if st.last_human_ts else 0.0
        st.recent.append((now, uid, p.outline))
        st.last_by_user[uid] = now
        st.since_bot += 1
        deciding = judge.mode(self) != "off"
        if deciding:
            judge.observe(self, gid, st, uid, p.text, to_bot, to_other, now)
        await self._count_message(sid, now)
        if gid in self._members:
            self._members[gid][1].add(uid)  # 刚开口的新人马上算这个群的

        if to_bot and any(w and w.lower() in lowered for w in self._roast_words()):
            self._roasts.append(now)

        # 带图的明确提问另开一轮。其后只在同人同群的等待时间内接收补图和补问。
        rank = 2 if wake or p.at_bot else int(named or p.reply_is_bot)
        part = GroupInput(msg_id, msg_id, p.text, rank, images=self._direct_images(event))
        event.set_extra(EXTRA_GROUP_INPUT, part)
        mergeable = self._group_mergeable(event) and not directed_elsewhere
        waiting = self._group_wait_open(gid, uid)
        if waiting is not None:
            if (mergeable and waiting.origin == event.unified_msg_origin
                    and (not part.images or waiting.accepting_images)):
                waiting.add(part)
                st.last_human_ts = now
                self._note_diag(event, "并进别的消息", code="joined")
                return ("skip", "")
            waiting.interrupt()
        if part.images and not to_bot:
            mergeable = False

        # 新轮开始时独立拦截，避免已积累的插话意愿、补答或续聊绕过临时安静。
        if called_only and not to_bot:
            st.last_human_ts = now
            self._note_diag(event, "仅被叫未点名", "⟨白饭⟩当时在「只在被叫时回复」模式，本条未叫到⟨她⟩", gid=gid, uid=uid,
                            key="air.called_only", code="called_only")
            return None
        if (held := life_state.gate(self, event, sid, uid, to_bot, p.text)) is not None:
            st.last_human_ts = now  # 她在睡觉，按睡眠策略这条不回
            return held

        # 被 @ 或用了唤醒词：仍由 AstrBot 发起模型请求。
        if wake:
            st.last_human_ts = now
            if deciding:
                if judge.loop_block(self, gid, uid, now):
                    self._note_diag(event, "智能决策跳过", "对方是机器人，已经回过几次", gid=gid, uid=uid, code="bot_loop")
                    return ("skip", "")
                judge.note_direct(self, event, gid=gid, sid=sid, uid=uid, msg_id=msg_id, text=p.text, now=now)
            if mergeable and not await self._group_wait(gid, uid, event, part):
                self._note_diag(event, "并进别的消息", code="joined")
                return ("skip", "")
            return None

        # 明确结束对话的短句不自动续聊。有人直接叫她、提问或转向另一个话题时仍正常处理。
        if not to_bot and not to_other and not p.images and not p.forward_ids:
            from .turn_cues import ended
            if ended(p.text):
                st.last_human_ts = now
                st.recent_targets.pop(uid, None)
                self._note_diag(event, "对方收尾", "像是在结束对话，没有接着说", gid=gid, uid=uid, code="closing")
                return None

        # 她刚回过这个人：一会儿之内他没 @ 接着说的话，也当成在跟她说（是不是，交给她自己判断）
        st_cfg = air.AirConfig.from_dict(self.resolve_config("air", gid=gid, uid=uid))
        stay = max(self.cf("context", "stay_seconds", 120.0, gid=gid, uid=uid), 0.0)
        # 续聊和复读比决策入口更早。对机器人跳过两条捷径，统一交给决策处理点名与防循环。
        automated = deciding and judge.is_bot(self, judge.mind(self, gid), uid, now)
        # 点名后首条回复尚在生成，recent_targets 还没来得及写。只给当前轮次
        # 的同一发言者及同一来源排队，不能把别人的话接到这轮后面。
        active = st.active_speaker
        queued = self.cb("context", "one_at_a_time", True)
        same_turn = (queued and active and active[:2] == (uid, event.unified_msg_origin)
                     and now - active[2] <= stay)
        if (
            stay > 0
            and not automated
            and not to_bot
            and mergeable
            and p.text
            and (same_turn or now - st.recent_targets.get(uid, 0.0) <= stay)
            and now >= st.muted_until
            and (st.pending_until <= now or st.pending_uid == uid and queued)
            and st.can_follow(now, st_cfg.max_per_hour)
            and not air.is_filler(p.text)
            and all(is_sticker for _, _, is_sticker in p.images)
            and not await self.over_budget(gid, uid)
            and (st.pending_until <= time.time() or st.pending_uid == uid and queued)
            and time.time() >= st.muted_until
        ):
            st.last_human_ts = now
            source = why.origin(self, gid, uid, "context.stay_seconds")
            waiting = await self._group_wait(gid, uid, event, part)
            if not waiting:
                self._note_diag(event, "并进别的消息", code="joined")
                return ("skip", "")
            # 等待期间可能已被其他消息占用，也可能合并了新的点名。
            after = time.time()
            direct = any(x.rank and not recall.recalled(self, x.mid) for x in waiting.parts)
            if after < st.muted_until or self.closed or getattr(self, "restore_pending", False):
                self._note_held(event, st, st_cfg, gid, uid)
                return ("skip", "")
            if not direct and (not st.can_follow(after, st_cfg.max_per_hour)
                               or st.pending_until > after and not (queued and st.pending_uid == uid)):
                self._note_held(event, st, st_cfg, gid, uid)
                return ("skip", "")
            if not direct:
                st.reserve_chime(event, after, st_cfg.max_per_hour, follow=True)
            self._hold_pending(event, st, after + 120)
            event.set_extra(EXTRA_CHIME, FOLLOW_REASON)
            why.mark(event, "go", code="follow", **source)
            logger.info(f"[白饭] 群 {gid} {uid} 接着刚才的话说")
            return ("llm", p.text)

        # 复读：三个人发了一样的话，零成本跟一句
        repeat = air.find_repeat(st, self_id)
        if not automated and not called_only and not to_bot and repeat and st_cfg.enabled and now >= st.muted_until:
            st.repeated = repeat
            st.last_human_ts = now
            if random.random() < self.cf("air", "repeat_prob", 0.5, gid=gid, uid=uid):
                breakers = [
                    str(x) for x in (self.c("air", "repeat_breakers", [], gid=gid, uid=uid) or []) if str(x).strip()
                ]
                say = repeat
                if breakers and random.random() < 0.2:
                    say = random.choice(breakers)
                # 复读和模型回复一样，等适配器确认发送后再记录。
                self._note_diag(event, "跟了一句复读", code="echo")
                return ("say", say)
            self._note_diag(event, "没跟复读", gid=gid, uid=uid, code="echo_skip")
            return None

        feat = air.Features(
            text=p.text,
            uid=uid,
            is_owner=bool(self.owner) and uid == self.owner,
            named=named,
            reply_to_bot=p.reply_is_bot or p.at_bot,
            to_other=to_other,
            familiar=await self._familiarity(uid) >= 15,
            meme_score=0.0,  # 沾到群梗不再加插话意愿：她接梗常接不准
            multiplier=self._quiet_multiplier(),
        )
        verdict = None
        # evaluate 里要用"上一条人话是什么时候"来判断冷场，所以这时还没更新 last_human_ts
        decision = air.evaluate(st_cfg, st, feat, now)
        st.last_human_ts = now
        if deciding:
            # 读空气算完之后再过一道决策。passthrough 的结论照下面原来的路走。
            verdict = await judge.decide(self, event, st, st_cfg, feat, decision, gid=gid, sid=sid, msg_id=msg_id, now=now)
            event.set_extra("baifan_decision", verdict)
            if not verdict.passthrough:
                if not verdict.speaks:
                    reacted = verdict.action == "REACT" and judge.react(self, event, st, p.text, time.time(), verdict.target_msg, msg_id, sid)
                    code = why.JUDGE.get(verdict.reason, "judge") if verdict.via != "model" or verdict.reason in (
                        "等的时候情况变了", "已经有人接话了") else "judge"
                    self._note_diag(event, "智能决策跳过", verdict.reason, gid=gid, uid=uid, code=code,
                                    will=verdict.will, bar=st_cfg.threshold, reacted=reacted)
                    return None
                now = time.time()
                decision = air.Decision(True, verdict.chime_reason, st.will)

        if not decision.speak:
            if decision.reason:
                self._note_air(event, st, st_cfg, decision, feat.multiplier, verdict, gid, uid)
            if called_only:
                return None
            await self._maybe_react(event, st, p.text, decision.will, now)
            if not await self._wait_for_unanswered(st, st_cfg, sid, msg_id, p, to_other, now):
                return None
            now = time.time()
            decision = air.Decision(True, "这个问题没人理", st.will)
            verdict = None
        # 大家在聊一张她看不到的图：这时插话只能瞎附和，干脆不插
        recent = (
            []
            if decision.reason in DIRECT_REASONS
            else await self.db.run(self.db.recent_messages, sid, 8)
        )
        if any(
            "[图片]" in memory.resolve_images(r["text"], self.stickers.display) for r in recent
        ):
            logger.info(f"[白饭] 群 {gid} 刚才有她看不到的图，不插话")
            self._note_diag(event, "没插话", "刚才有⟨她⟩看不到的图", gid=gid, uid=uid, code="picture")
            return None
        if await self.over_budget(gid, uid):
            logger.info(f"[白饭] 群 {gid} 已达预算暂停门槛，不插话")
            self._note_diag(event, "没插话", "预算到了暂停门槛", gid=gid, uid=uid, code="budget")
            return None
        if recall.recalled(self, msg_id):
            self._note_diag(event, "对方撤回了", code="recalled")
            return None  # 等判断、等没人接的这会儿，对方撤回了

        logger.info(
            f"[白饭] 群 {gid} 开口（{decision.reason}，冷场 {int(gap_before)}s）"
        )
        if decision.reason not in DIRECT_REASONS:
            if not self._can_chime(st, st_cfg, time.time()):
                self._note_held(event, st, st_cfg, gid, uid)
                return None
            code = "unanswered" if decision.reason == "这个问题没人理" else "chime"
            by_model = verdict is not None and verdict.via == "model"
            why.mark(event, "go", code=code, model=by_model, will=verdict.will if by_model else decision.will,
                     bar=st_cfg.threshold,
                     **why.origin(self, gid, uid, "air.question_prob" if code == "unanswered" else "air.talkativeness"))
        self._hold_pending(event, st, now + 120)
        st.will = 0.0

        text = memory.resolve_images(self.with_quote(p), self.stickers.display)
        if mergeable:
            part.text = text
            w = await self._group_wait(gid, uid, event, part, chime=True)
            if w is None:
                st.release_pending(event)
                self._note_diag(event, "并进别的消息", code="joined")
                return ("skip", "")
            if st.last_bot_ts > now and not any(item.rank for item in w.parts):
                st.release_pending(event)
                self._note_diag(event, "没插话", "等的时候⟨她⟩刚说过话", gid=gid, uid=uid, code="cooldown")
                return None
        if decision.reason not in DIRECT_REASONS:
            st.reserve_chime(event, time.time(), st_cfg.max_per_hour)
        event.set_extra(EXTRA_CHIME, decision.reason)
        return ("llm", text or p.outline)

    def _note_air(self, event, st, cfg, decision, factor, verdict, gid, uid) -> None:
        """读空气说不开口。意愿没到门槛的，记下当时多少、要多少、打了几折。"""
        code = why.AIR.get(decision.reason) or ("quiet" if self._quiet_now() else "will")
        data = {}
        if code in ("will", "quiet"):
            data.update(will=decision.will, bar=cfg.threshold, factor=factor)
        elif code == "muted":
            data["minutes"] = max(round((st.muted_until - time.time()) / 60), 1)
        elif code == "cooldown":
            data["bar"] = cfg.cooldown
        elif code == "hourly":
            data["bar"] = cfg.max_per_hour
        # 规则本来就不开口，又撞上防刷屏的闸：真正的原因是闸
        if verdict is not None and verdict.reason in why.JUDGE:
            code, data = why.JUDGE[verdict.reason], {}
        self._note_diag(event, "读空气跳过", decision.reason, gid=gid, uid=uid, code=code,
                        backup=verdict is not None and verdict.via == "fallback", **data)

    def _note_held(self, event, st, cfg, gid, uid) -> None:
        """想接话了，动手前又被拦下：闭嘴、上一句没说完，或者这小时说够了。"""
        now = time.time()
        if now < st.muted_until:
            self._note_diag(event, "没插话", "被闭嘴了", gid=gid, uid=uid, code="muted",
                            minutes=max(round((st.muted_until - now) / 60), 1))
        elif st.pending_until > now:
            self._note_diag(event, "没插话", "上一句还没说完", gid=gid, uid=uid, code="busy")
        elif not (self.closed or getattr(self, "restore_pending", False)):
            self._note_diag(event, "没插话", "这小时说够了", gid=gid, uid=uid, code="hourly", bar=cfg.max_per_hour)

    @staticmethod
    def _can_chime(st, cfg, now):
        return (now >= st.muted_until and st.pending_until <= now
                and (cfg.max_per_hour <= 0 or st.hourly_chimes(now) < cfg.max_per_hour))

    async def _handle_poke(self, event, gid: str, uid: str, self_id: str, p: Parsed, asleep=False):
        """有人戳了一下。只管戳它自己的；回一句、戳回去或装没看见，按概率来。"""
        if not p.poke_target or not self.cb("poke", "enabled", True, gid=gid, uid=uid):
            self._note_diag(event, "戳一戳", gid=gid, uid=uid, code="poke_off" if p.poke_target == self_id else "notice")
            return None
        await self._load_people()
        # 戳一戳这种通知里没有昵称，用之前记住的
        name = memory.display_name(self.names.get(uid, uid))
        now = time.time()
        if p.poke_target != self_id:
            # 群友之间互相戳：只记一笔"谁戳了谁"，它自己不掺和
            if gid and p.poke_target != uid:
                target_name = memory.display_name(self.names.get(p.poke_target, p.poke_target))
                await self.db.run(
                    self.db.add_message, f"g:{gid}", uid, name,
                    f"[戳了戳 {target_name}]", False, p.poke_target, False,
                )  # fmt: skip
            self._note_diag(event, "群友互相戳", code="notice")
            return None
        if gid:
            sid, store = f"g:{gid}", self.get_air(gid).pokes
        else:
            sid, store = f"p:{uid}", self._private_pokes
        times = [t for t in store.get(uid, []) if t >= now - 60]
        gap = now - times[-1] if times else 999.0
        times.append(now)
        store[uid] = times[-10:]

        await self._remember_umo(sid, event.unified_msg_origin)
        msg_id = await self.db.run(
            self.db.add_message, sid, uid, name, "[戳了戳你]", False, "", True
        )
        event.set_extra(EXTRA_IDS, [msg_id])
        event.set_extra(EXTRA_POKED, True)
        why.mark(event, "seen", called=True)
        skip = lambda code, **data: self._note_diag(event, "戳一戳没回", gid=gid, uid=uid, code=code, **data)
        if gap < 8:
            skip("poke_fast")
            return None  # 连着戳：不用每一下都理

        roll = random.random()
        reply_p = self.cf("poke", "reply_prob", 0.6, gid=gid, uid=uid)
        back_p = self.cf("poke", "back_prob", 0.3, gid=gid, uid=uid)
        if not gid:
            # 戳一下是条空消息，宿主不会替她回。她正在回他别的话时就不另外理了
            turn = self._turns.get(sid)
            if asleep or turn is not None and turn.locked() or uid in self._pwait:
                if not asleep:
                    skip("poke_busy")
                return None
            if roll < reply_p:
                if await self.over_budget(uid=uid):
                    skip("budget")
                    return None
                why.mark(event, "go", code="poke", **why.origin(self, gid, uid, "poke.reply_prob"))
                return ("llm", "（对方戳了戳你）")
            if roll < reply_p + back_p:
                self.spawn(self._poke("", uid, self_id))
            skip("poke_back" if roll < reply_p + back_p else "poke_skip")
            return None
        st = self.get_air(gid)
        cfg = air.AirConfig.from_dict(self.resolve_config("air", gid=gid, uid=uid))
        if now < st.muted_until:
            self._note_held(event, st, cfg, gid, uid)
            return None
        if roll < reply_p:
            if not self._can_chime(st, cfg, now) or await self.over_budget(gid, uid) or not self._can_chime(st, cfg, time.time()):
                if self._can_chime(st, cfg, time.time()):
                    skip("budget")
                else:
                    self._note_held(event, st, cfg, gid, uid)
                return None
            why.mark(event, "go", code="poke", **why.origin(self, gid, uid, "poke.reply_prob"))
            st.reserve_chime(event, time.time(), cfg.max_per_hour)
            self._hold_pending(event, st, now + 60)
            more = f"，这是 TA 一分钟内第 {len(times)} 次戳你" if len(times) >= 2 else ""
            return ("llm", f"（{name} 戳了戳你{more}）")
        if roll < reply_p + back_p:
            self.spawn(self._poke(gid, uid, self_id))
        skip("poke_back" if roll < reply_p + back_p else "poke_skip")
        return None

    async def _poke(self, gid: str, uid: str, self_id: str) -> bool:
        """戳某人一下，成功的话在聊天记录里记上"它戳了谁"。"""
        ok = await self.qq.poke(gid, uid)
        if ok:
            await self._load_people()
            sid = f"g:{gid}" if gid else f"p:{uid}"
            await self.db.run(
                self.db.add_message, sid, self_id or "bot", "我",
                f"[戳了戳 {memory.display_name(self.names.get(uid, uid))}]", True,
            )  # fmt: skip
        return ok

    def _roast_words(self) -> list[str]:
        return [str(w) for w in (self.c("status", "roast_words", DEFAULT_ROAST_WORDS) or [])]

    async def _wait_for_unanswered(
        self, st, cfg: air.AirConfig, sid: str, msg_id: int, p: Parsed, to_other: bool, now: float
    ) -> bool:
        """有人问了个问题却没人理：等一会儿，还是没人接就由它来接。"""
        wait = self.cf("air", "question_wait", 40.0)
        if (
            wait <= 0
            or not cfg.enabled
            or to_other
            or st.waiting_question
            or now < st.muted_until
            or st.pending_until > now
            or not air.is_question(p.text)
            or (cfg.max_per_hour > 0 and st.hourly_chimes(now) >= cfg.max_per_hour)
        ):
            return False
        st.waiting_question = True
        try:
            await asyncio.sleep(wait)
        finally:
            st.waiting_question = False
        # 等待期间开始了恢复暂停：这条消息早已收下，不再借它在停收期间开口。
        if (self.closed or getattr(self, "restore_pending", False) or st.last_bot_ts > now
                or not self._can_chime(st, cfg, time.time())):
            return False
        if await self.db.run(self.db.count_after, sid, msg_id) > 0:
            return False  # 已经有人接话了
        # 等待期间可能关闭插话或变更权限，重新核对门禁；概率仍沿用本轮快照。
        from .round_settings import ReplySettings, current_settings, use_settings
        snapshot = current_settings(self)
        gid = sid[2:]
        fresh = ReplySettings.capture(self, gid, snapshot.uid if snapshot else None)
        with use_settings(fresh):
            policy = air.AirConfig.from_dict(self.resolve_config("air", gid=gid, uid=fresh.uid))
            if (self.closed or not self.group_allowed(gid) or st.last_bot_ts > now
                    or not self._can_chime(st, policy, time.time())
                    or not policy.enabled or self.cb("air", "called_only", False)):
                return False
            if fresh.uid and judge.mode(self) != "off" and judge.is_bot(self, judge.mind(self, gid), fresh.uid, time.time()):
                return False  # 等待期间可能把提问者加入了机器人名单
        chance = self.cf("air", "question_prob", 0.5) * self._quiet_multiplier()
        return random.random() < chance

    async def _maybe_react(self, event, st, text: str, will: float, now: float) -> None:
        """没打算说话，但可以给好笑的消息贴个表情冒个泡。不花钱。"""
        if not self.cb("air", "react_enabled", True) or not self.qq.available(
            "set_msg_emoji_like"
        ):
            return
        if now < st.muted_until or now - st.last_react_ts < 90:
            return
        funny = air.is_funny(text)
        if not funny and will < 0.5:
            return
        if random.random() >= self.cf("air", "react_prob", 0.1) * self._quiet_multiplier():
            return
        table = self.reactions()
        pool = ["笑哭", "斜眼笑", "捂脸"] if funny else ["吃瓜", "赞"]
        choices = [table[n] for n in pool if n in table] or list(table.values())
        if not choices:
            return
        st.last_react_ts = now
        self.spawn(self.qq.react(event.message_obj.message_id, random.choice(choices)))

    # ------------------------------------------------------------------
    # 私聊消息
    # ------------------------------------------------------------------

    @staticmethod
    def _quote_only(event) -> bool:
        """叫了她、引用了一条消息，但一个字没打。宿主照样会去问模型，所以也要入库、排队、看睡眠策略。"""
        return bool(event.is_at_or_wake_command) and any(isinstance(c, Comp.Reply) for c in event.get_messages() or ())

    def repeated_push(self, event) -> bool:
        """同一条群消息被 QQ 又推了一遍。群号、发言人、编号、时间和内容都一样才算，编号缺失的不管。"""
        gid = str(event.get_group_id() or "")
        mid = str(getattr(event.message_obj, "message_id", "") or "").strip()
        if not gid or not self.group_allowed(gid) or mid.lower() in ("", "0", "-1", "none", "null") or len(mid) > 128:
            return False
        if event.get_extra("bf_push_claim"):
            return False  # 宿主或别的插件把同一条改过再放回来的
        raw = getattr(event.message_obj, "raw_message", None)
        sent = raw.get("time") if hasattr(raw, "get") else None
        body = repr((event.message_str, event.get_message_outline(), sent)).encode("utf-8", "replace")
        key = (str(event.unified_msg_origin), str(event.get_self_id()), gid, str(event.get_sender_id() or ""), mid,
               hashlib.blake2s(body, digest_size=16).digest())
        # 挂在宿主的上下文上：重载插件会换一个新的 Brain，推送却可能正好跨过重载。
        seen = getattr(self.context, "_baifan_group_seen", None)
        if not isinstance(seen, OrderedDict):
            seen = OrderedDict()
            try:
                self.context._baifan_group_seen = seen
            except Exception:
                return False
        now = time.monotonic()
        while seen and next(iter(seen.values())) < now - 180:
            seen.popitem(last=False)
        if key in seen:
            self.metrics.outcomes["群聊重复投递已跳过"] += 1
            return True
        if len(seen) >= 4096:
            seen.popitem(last=False)
        seen[key] = now
        event.set_extra("bf_push_claim", key)
        return False

    def _forget_push(self, event) -> None:
        """这条处理到一半出错了，QQ 再推一次时还能重新处理。"""
        seen, key = getattr(self.context, "_baifan_group_seen", None), event.get_extra("bf_push_claim")
        if key and isinstance(seen, OrderedDict):
            seen.pop(key, None)

    def _duplicate_private(self, event, uid: str, p: Parsed) -> bool:
        """在第一次异步读写前认领一条平台消息。只拦重投，不按文本猜用户是否重复发言。"""
        mid = str(getattr(event.message_obj, "message_id", "") or "").strip()
        if mid.lower() in ("", "0", "-1", "none", "null") or len(mid) > 128:
            return False
        # 有些适配器复用占位编号。正文、引用或转发有变化时照常处理；不在缓存里保存原话。
        body = repr((p.outline, p.reply_uid, p.reply_text, p.forward_ids)).encode("utf-8", "replace")
        key = (str(event.unified_msg_origin), str(event.get_self_id()), uid, mid,
               hashlib.blake2s(body, digest_size=16).digest())
        now = time.monotonic()
        seen = getattr(self, "_private_seen", None)
        if seen is None:
            seen = self._private_seen = OrderedDict()
        while seen and next(iter(seen.values())) < now - 180:
            seen.popitem(last=False)
        if key in seen:
            self.metrics.outcomes["私聊重复投递已跳过"] += 1
            return True
        if len(seen) >= 2048:
            seen.popitem(last=False)
        seen[key] = now
        event.set_extra("bf_private_claim", (key, now))
        return False

    @message_settings
    async def handle_private(self, event, commands: set[str]):
        """返回 None，("llm", 提示词) 表示要替 AstrBot 发起一次回复，或 ("skip", "")。"""
        self.metrics.begin(event)
        try:
            action = await self._handle_private(event, commands)
            action = await life_state.hold(self, event, action)
            return recall.settle(self, event, await self._queue_turn(event, f"p:{event.get_sender_id() or ''}", action))
        except BaseException:
            claim = event.get_extra("bf_private_claim")
            if claim and self._private_seen.get(claim[0]) == claim[1]:
                self._private_seen.pop(claim[0])
            raise

    async def _handle_private(self, event, commands: set[str]):
        if not self.private_allowed():
            self._note_diag(event, "没交给白饭", code="private_off" if self.enabled() else "off")
            return None
        uid = str(event.get_sender_id() or "")
        if not uid or uid == str(event.get_self_id() or ""):
            self._note_diag(event, "⟨她⟩自己发的", code="notice")
            return None
        self.ensure_background()
        self.qq.capture(event)
        if await recall.notice(self, event):
            self._note_diag(event, "撤回通知", code="notice")
            return None
        p = self.parse_event(event)
        if p.poke_target:
            asleep = life_state.poke(self, event, "", uid)
            action = await self._handle_poke(event, "", uid, str(event.get_self_id() or ""), p, bool(asleep))
            return asleep or action
        quote_only = not p.outline and self._quote_only(event)
        if self.is_command(event, p.text, commands) or not (p.outline or quote_only):
            self._note_diag(event, "命令" if p.text else "通知", code="command" if p.text else "notice")
            return
        if quote_only:
            p.outline = self.with_quote(p) or "[引用了一条消息]"
        if self._duplicate_private(event, uid, p):
            self._note_diag(event, "重复推送", code="repush")
            return ("skip", "")
        extra = self.wordless(event)
        if extra:
            self._speak_for(event, p, extra)
        # 先让正在分段的主动问候收住。读转发、写库期间用户的回复已经到达。
        self._reach_waiting.discard(uid)
        sid = f"p:{uid}"
        # 读转发可能耗时数秒。同一人的追问不能抢先写库或发起回复，其他人互不等待。
        # 合并等待和模型请求必须放在锁外，后来的文字才能进入同一个窗口。
        async with self.get_sess(sid).private_prepare:
            msg_id = await self._prepare_private(event, uid, sid, p)
            turn = self._turns.get(sid)
            if extra.startswith("（发来") and turn is not None and turn.locked():
                # 她正写着上一句的回复，跟着来的 QQ 表情多半是那句话的尾巴，不为它单独再回一次
                self._private_done(event, "⟨她⟩正在回上一句，跟着来的表情不单独回")
                self._note_diag(event, "没单独回", "⟨她⟩正在回上一句，跟着来的表情不单独回", gid="", uid=uid, code="tail")
                return ("skip", "")
            if (held := life_state.gate(self, event, sid, uid, True, p.text)) is not None:
                return held
            if event.get_extra("baifan_forward") and not p.text:
                await self._interrupt_private(uid)
                if await self.over_budget(uid=uid):
                    self._note_diag(event, "没回", "预算到了暂停门槛", gid="", uid=uid, code="budget")
                    return ("skip", "")
                return ("llm", "（对方转发了一段聊天记录给你）")
        action = await self._merge_private(event, uid, p, msg_id)
        if action and action[0] == "skip":
            self._private_done(event, "并进他前一条消息里一起回")
            self._note_diag(event, "并进别的消息", code="joined")
        return action

    async def _prepare_private(self, event, uid: str, sid: str, p: Parsed) -> int:
        name = memory.display_name(event.get_sender_name() or uid)
        await self._read_forward(event, p, sid, name)
        await self._remember_umo(sid, event.unified_msg_origin)
        msg_id = await self.db.run(
            self.db.add_message, sid, uid, name, clip(p.outline, 800), False, "", True
        )
        event.set_extra(EXTRA_IDS, [msg_id])
        behavior.on_message(self, sid, uid, p, msg_id, time.time(), event.unified_msg_origin)
        if p.reply_is_bot and p.reply_time:
            event.set_extra(EXTRA_QUOTE_TS, p.reply_time)
        await self._touch(uid, name, False)
        for key, url, is_sticker in p.images:
            await self.stickers.note_private(key, is_sticker)
        await self._count_message(sid, time.time())
        await self._reach_heard(uid)
        event.set_extra(
            EXTRA_MERGE_TEXT, (f"〔回「{p.reply_text}」〕" if p.reply_text else "") + p.text
        )
        recall.note(self, event, sid, uid, msg_id, time.time())
        self._watch_private(event, uid, msg_id)
        return msg_id

    PRIVATE_WATCH = 120.0  # 一条私聊这么久还没着落，就在日志里留一行（秒）

    @staticmethod
    def _private_done(event, why: str) -> None:
        event.set_extra(EXTRA_PRIVATE_DONE, why)
        timer = event.get_extra("baifan_private_timer")
        if timer is not None:
            timer.cancel()
            event.set_extra("baifan_private_timer", None)

    def _watch_private(self, event, uid: str, msg_id: int) -> None:
        """每条私聊都要有个着落：回了、并进别的消息了、决定不回，都会记下来。

        过了两分钟还没有的，在日志里留一行，说清卡在哪一步。「有时候不回消息」以后就能对着日志查。"""

        def check() -> None:
            try:
                if event.get_extra(EXTRA_PRIVATE_DONE):
                    return
                if not event.get_extra("baifan_turn_used"):
                    why = "一直没去请求模型（没被唤醒、被别的插件接走了，或者还在排队）"
                elif not event.get_extra("baifan_llm_back"):
                    why = "请求了模型但没等到回话（模型报错或超时，看这条前面有没有 AstrBot 的报错）"
                elif event.get_extra("baifan_delivery"):
                    delivery = event.get_extra("baifan_delivery")
                    why = f"还没收到发送完成回调（已返回 {delivery.successes} 次，失败 {delivery.failures} 次）"
                else:
                    why = "模型回了话，但没走到发送这一步"
                self.metrics.faults["私聊超过两分钟"] += 1
                logger.warning(f"[白饭] 私聊 {uid} 的消息 #{msg_id} 两分钟了还没回：{why}")
            except Exception:
                pass

        try:
            timer = asyncio.get_running_loop().call_later(self.PRIVATE_WATCH, check)
            event.set_extra("baifan_private_timer", timer)
        except RuntimeError:
            pass

    def _note_diag(self, event, outcome: str, detail: str = "", *, gid: str = "", uid: str = "", key: str = "",
                   code: str = "", **data) -> None:
        """记下这条为什么没回。code 是 why.py 里的原因码，data 只放数字和固定标记。"""
        traces = getattr(self, "_traces", None)
        if traces is None or not hasattr(traces, "note_arrival"):
            return
        rule_source, rule_until = "", ""
        if key and (gid or uid):
            try:
                from .. import scoped as sc
                store = sc.attach(self)
                if store is not None and not store.error:
                    from ...panel.scopes import _resolve, _rule_ends
                    t = sc.target(gid, uid) if (gid and uid) else (sc.target(gid) if gid else sc.target("", uid))
                    now_ts = int(time.time())
                    eff = _resolve(self, t, store.state["items"], now_ts)
                    rule_source = str(eff.get("sources", {}).get(key, "") or "")
                    rule_until = str(_rule_ends(self, t, store.state["items"], now_ts).get(key, "") or "")
            except Exception:
                pass
        try:
            reason = why.refuse(self, event, code, gid=gid, uid=uid, **data) if code else None
            traces.note_arrival(event, outcome, detail=detail, rule_source=rule_source, rule_until=rule_until, why=reason)
        except Exception as exc:
            logger.debug("[白饭] 没记下这条的原因。类型 %s", type(exc).__name__)
