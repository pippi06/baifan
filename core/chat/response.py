"""解析模型动作，处理语音、表情、引用、复读和回复分段。"""

from __future__ import annotations

import asyncio
import random
import re
import time
from difflib import SequenceMatcher
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import ResultContentType

from .. import markers, myself, outgoing, recall, tells, voice250
from ..delivery import Delivery
from ..live_audio import LiveError
from ..util import clip, fact_conflict, model_body

from .state import (
    EXTRA_BOT_MSG, EXTRA_CHIME, EXTRA_TOOL_STEP, EXTRA_IDS, EXTRA_PASS, EXTRA_POKE_BACK, EXTRA_REACT,
    EXTRA_STICKER, EXTRA_VOICE, EXTRA_PRIVATE_DONE, FOLLOW_REASON, is_chime,
)
from .language import (
    ASK_STICKER, ASK_VOICE, BRACKETS, CANT_LISTEN, EMOJI, HEAVY, NO_STICKER, NO_VOICE, PUNCT_REPLY, SHORT_NOISE,
    SPEAKABLE, raw_sentences, same_key, strip_last_period,
)
from .round_settings import message_settings


def _clean_chain(chain) -> bool:
    """按整段判断开头，允许标签跨文字组件，保留图片和正文的相对位置。"""
    parts = [c for c in chain if isinstance(c, Comp.Plain)]
    raw = "".join(c.text or "" for c in parts)
    remaining = len(raw) - len(model_body(raw))
    if not remaining:
        return False
    for part in parts:
        text = part.text or ""
        part.text = text[remaining:]
        remaining -= len(text)
        if remaining <= 0:
            break
    return True


class ResponseHandling:
    # ------------------------------------------------------------------
    # 模型回完之后
    # ------------------------------------------------------------------

    @message_settings
    async def after_llm(self, event, resp) -> None:
        # 白饭接管的 QQ 对话已禁用流式发送，仅在完整响应上识别动作。
        if getattr(resp, "is_chunk", False):
            return
        self.metrics.response(event)
        event.set_extra("baifan_llm_back", True)
        if not self.enabled():
            return
        gid = str(event.get_group_id() or "")
        chime = event.get_extra(EXTRA_CHIME)
        try:
            source = "插话" if chime else ("对话" if gid else "私聊")
            from ..metering import ROUND
            if (event.get_extra(ROUND) or {}).get("daily_saved") is not True:
                await self.record_usage(source, resp)
        except Exception as e:
            logger.debug(f"[白饭] 记账失败：{type(e).__name__}")

        # 工具中间步仍记账，回复状态与发送锁只由最终答复更新。
        tool_step = bool(getattr(resp, "tools_call_name", None))
        event.set_extra(EXTRA_TOOL_STEP, tool_step)
        if not (self.group_allowed(gid) if gid else self.private_allowed()):
            lab = getattr(self, "voice_lab", None)
            if lab and lab.active and not tool_step and ASK_VOICE.search(str(event.message_str or "")):
                lab.note_channel("group" if gid else "private", "未由白饭接管，请检查群聊私聊范围")
            return
        if getattr(resp, "role", "assistant") != "assistant":
            return
        tells.take(event, resp)  # 多半在 chat_meter 里已经摘过，这里接住没绑上宿主运行器的
        chain = getattr(getattr(resp, "result_chain", None), "chain", None)
        if chain:
            removed = _clean_chain(chain)
        else:
            raw = str(getattr(resp, "completion_text", "") or "")
            body = model_body(raw)
            removed = body != raw
            if removed:
                resp.completion_text = body
        if tool_step:
            return
        tells.settle(self, event)
        self._turn_stuck.pop(f"g:{gid}" if gid else f"p:{event.get_sender_id() or ''}", None)
        text = str(getattr(resp, "completion_text", "") or "").strip()
        declined = markers.passed(text)
        if text and all(isinstance(c, Comp.Plain) for c in (chain or [])):
            tidy = outgoing.clean(text, event.message_str)
            if tidy != text:
                resp.completion_text = text = tidy
                chain = getattr(getattr(resp, "result_chain", None), "chain", None)

        sources = event.get_extra("bf_prequery_sources")
        links = bool(event.get_extra("bf_search_links"))
        if (sources or (event.get_extra("bf_search_function") and not links)) and text and all(
            isinstance(c, Comp.Plain) for c in (chain or [])
        ):
            from ..search_reply import for_qq
            cleaned = for_qq(text, links, sources if isinstance(sources, tuple) else (),
                             wanted=str(event.message_str or ""))
            if cleaned != text:
                resp.completion_text = text = cleaned
                chain = getattr(getattr(resp, "result_chain", None), "chain", None)
        uid = str(event.get_sender_id() or "")
        sid = f"g:{gid}" if gid else f"p:{uid}"
        if gid:
            st_ = self.get_air(gid)
            st_.release_pending(event)
        if not text:
            if all(isinstance(c, Comp.Plain) for c in (chain or [])):
                # 空答可能根本不会进入装饰钩子，在这里结束私聊等待并留下原因。
                why = "模型只返回了思考草稿" if removed else "模型回复为空"
                event.set_extra("baifan_silent_why", why)
                self.metrics.finish(event, why)
                self._private_silence(event)
                if declined and chime:
                    event.set_extra(EXTRA_PASS, True)
                if event.get_extra("bf_bare_turn"):
                    self.release_turn(event)  # 空 @ 的任务还要等他下一句，不会马上结束
            return
        event.set_extra(outgoing.EXTRA_SAID, text)
        lab = getattr(self, "voice_lab", None)
        if lab and lab.active:
            event.set_extra("baifan_voice250_handled", True)
            event.set_extra("bf_live_rev", lab.rev)
            event.set_extra("bf_live_tone", markers.voice_tone(text))
        parsed = markers.parse(text)
        # 没人叫她时，选了不说话就整条不发，后面跟着的解释也是写给插件看的。
        if event.get_extra("bf_name_unsure") and parsed.passed:
            declined = True  # 她看了觉得不是在叫她：后面跟着的解释也不发
            parsed = markers.parse(markers.PASS_TOKEN)
        if (is_chime(event) and declined) or (chime and parsed.passed and not parsed.text) or (
                event.get_extra("bf_name_unsure") and declined):
            if chime == FOLLOW_REASON and gid:
                # 她看出来这句不是对她说的：对这个人就算离开了，之后他要再叫她才理（别人不受影响）
                st_ = self.get_air(gid)
                st_.recent_targets.pop(uid, None)
                if st_.last_bot_target == uid:
                    st_.last_bot_target = ""
            event.set_extra(EXTRA_PASS, True)
            logger.info(f"[白饭] 群 {gid}：它选择不说话")
            return

        sess = self.get_sess(sid)
        note = ""
        # 语音：只给短句用，而且和表情包二选一（QQ 的语音只能单独发）
        # 对方明说了要语音：这一句直接转语音，不看它写没写标记、间隔到没到，长度也放宽一倍
        said = str(event.message_str or "")
        max_len = max(self.ci("voice", "max_len", 40, gid=gid, uid=uid), 5)
        length = len(voice250.part_links(parsed.text)[0])  # 网址不念，也不算字数
        deaf = self.__dict__.setdefault("_cant_listen", {})
        if event.get_extra("bf_wordless") == event.message_str:
            said = ""  # 表情、卡片的说明是白饭写的，标题里有「语音」不算他要语音
        if NO_VOICE.search(said):
            use_voice = False
            event.set_extra("baifan_voice250_handled", True)  # 宿主设成每条都念的，这句也别念
            event.set_extra(EXTRA_VOICE, None)
            if self._says_cant_listen(said):
                if len(deaf) >= 500:
                    deaf.clear()
                deaf[sid, uid] = time.monotonic() + 3600
        elif not is_chime(event) and ASK_VOICE.search(said):
            use_voice = not parsed.passed and 2 <= length <= max_len * 2
            deaf.pop((sid, uid), None)
        else:
            use_voice = (
                parsed.voice
                and self.cb("voice", "self_decide", False, gid=gid, uid=uid)
                and deaf.get((sid, uid), 0) <= time.monotonic()
                and 2 <= length <= max_len
                and sess.since_voice >= max(self.ci("voice", "gap", 2, gid=gid, uid=uid), 0)
            )
        if use_voice and lab and lab.active:
            from ..voice_lab import eligible
            auto = is_chime(event) or not ASK_VOICE.search(said)
            if (not eligible(parsed.text) or lab.cfg["limit"] < 5 or
                    (auto and lab.cfg["probability"] < 100 and random.randrange(100) >= lab.cfg["probability"])):
                use_voice = False
                event.set_extra(EXTRA_VOICE, None)
        if (use_voice and (is_chime(event) or not ASK_VOICE.search(said))
                and voice250.options(self, event).emotion and voice250.prefer_text(self, parsed.text)):
            # 自主语音在夜间或回复含链接等内容时改用文字；不影响手动点播。
            event.set_extra("baifan_voice250_handled", True)
            event.set_extra(EXTRA_VOICE, None)
            use_voice = False
        rested = False
        if deaf.get((sid, uid), 0) > time.monotonic() or not use_voice and await self.voice_spent(event):
            event.set_extra("baifan_voice250_handled", True)  # 听不了、没预算：宿主那边也别念
        if use_voice or self.__dict__.get("_voice_rest"):
            provider, voice_key = await voice250.provider_of(self, event)
            if rested := voice250.resting(self, voice_key):
                # 刚失败过：这会儿不再试，也不让宿主接着去等同一个接口
                event.set_extra("baifan_voice250_handled", True)
                if use_voice and lab and lab.active:
                    lab.note_channel("group" if gid else "private", "刚合成失败过，这会儿先发文字")
            if provider is None or rested:
                use_voice = False
                event.set_extra(EXTRA_VOICE, None)
        if (not rested and lab and lab.active and not use_voice and ASK_VOICE.search(said)
                and not NO_VOICE.search(said) and not parsed.passed):
            lab.note_channel("group" if gid else "private", "点播未触发，请核对字数、内容和语音规则")
        if use_voice:
            event.set_extra(EXTRA_VOICE, True)
            sess.since_voice = 0
        else:
            sess.since_voice += 1
        if parsed.poke and self.cb("poke", "enabled", True, gid=gid, uid=uid):
            event.set_extra(EXTRA_POKE_BACK, True)
        gap_ok = sess.since_sticker >= max(self.ci("sticker", "gap", 2, gid=gid, uid=uid), 0)
        heard = str(event.message_str or "")
        refused = not is_chime(event) and bool(NO_STICKER.search(heard))  # 明说了别发表情：这一条一张都不配
        asked = not is_chime(event) and not refused and bool(ASK_STICKER.search(heard))
        row = None
        if not parsed.passed and not use_voice and not refused and self.stickers.enabled():
            with self.stickers.audience(gid):
                last = sess.last_sticker_id
                if asked:
                    # 对方明说了要表情包：这一条必定配一张，不看间隔，也不看它写没写标记
                    row = (
                        (await self.stickers.pick(parsed.sticker, parsed.text, last) if parsed.sticker else None)
                        or await self.stickers.auto_pick(parsed.text, last)
                        or await self.stickers.any_one(last)
                    )
                elif parsed.sticker and gap_ok:
                    # 它自己要了表情：类别对不上也挑一张发，别让它那句"给你这张"落空
                    row = await self.stickers.pick(
                        parsed.sticker, parsed.text, last
                    ) or await self.stickers.any_one(last)
                elif (
                    not parsed.sticker
                    and gap_ok
                    and random.random() < self.cf("sticker", "auto_rate", 0.3, gid=gid, uid=uid)
                ):
                    # 它没要表情：插件看这句话配不配得上一张（模型很少主动用可选的标记）
                    row = await self.stickers.auto_pick(parsed.text, last)
        if row is not None:
            event.set_extra(EXTRA_STICKER, row["path"])
            event.set_extra("baifan_gallery_item", (row["id"], row["path"]))
            sess.since_sticker = 0
            sess.last_sticker_id = int(row["id"])
            note = f"[表情:{row['descr'] or row['category']}]"
        if not note:
            sess.since_sticker += 1
        if parsed.react and gid and self.cb("air", "react_enabled", True, gid=gid, uid=uid):
            emoji_id = self.reactions().get(parsed.react)
            if emoji_id is not None:
                event.set_extra(EXTRA_REACT, emoji_id)

        # 生成不等于发送。草稿不写入聊天记录，也不参与下一轮去重。
        event.set_extra("baifan_delivery", Delivery(sticker=note))

    @message_settings
    async def decorate(self, event) -> None:
        """消息发出去之前：摘掉标记，附上表情包，贴小表情；选择不说话就清空。"""
        gid = str(event.get_group_id() or "")
        if not (self.group_allowed(gid) if gid else self.private_allowed()):
            return
        if event.get_extra(EXTRA_TOOL_STEP) is True:
            return
        cancelled = False
        try:
            await self._decorate(event)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            try:
                result = event.get_result()
                empty = result is None or not getattr(result, "chain", None)
                if cancelled or self.closed:
                    # 4.30.4 可能捕获装饰钩子的取消异常后继续发送。不能把未拆分的原文留给它。
                    delivery = event.get_extra("baifan_delivery")
                    stray = not cancelled and event.get_extra("bf_voice_stray")  # 合成到一半重载，留了要发的文字
                    if result and not stray and (delivery or result.is_llm_result() or result is event.get_extra("baifan_repeat_result")):
                        result.chain.clear()
                    if delivery and (not self.closed or id(event) in self._observed):
                        self._finish_delivery(event, delivery, interrupted=True)
                    elif not self._settling(event):
                        event.set_extra("baifan_delivery", None)
                        self.release_gate(event)
                        self.release_turn(event)
                elif empty and id(event) in self._observed and self._observed[id(event)][1].successes:
                    # 中途撤回或最后的图库项失效，只记录已经确认发出的前段。
                    await asyncio.shield(self._finish_delivery(event, self._observed[id(event)][1]))
                elif empty:
                    self._observed.pop(id(event), None)
                    self.release_gate(event)
                    if self._turn_over(event):
                        self.release_turn(event)
                    event.set_extra("baifan_delivery", None)
                    if event.get_extra("baifan_llm_back"):
                        self.metrics.finish(event, "无消息正文")
                    self._private_silence(event)
                elif result.is_llm_result() or result is event.get_extra("baifan_repeat_result"):
                    if result is event.get_extra("baifan_repeat_result"):
                        event.set_extra("baifan_repeat_result", None)
                        event.set_extra("baifan_delivery", Delivery(repeat=True))
                    delivery = event.get_extra("baifan_delivery")
                    # 宿主会在此钩子后按会话再次尝试 TTS。即使本轮未建好投递记录也要隔离。
                    lab = getattr(self, "voice_lab", None)
                    live_owned = (lab and lab.active and
                                  (event.get_extra("baifan_llm_back") or event.get_extra(EXTRA_IDS)))
                    if (live_owned or event.get_extra("baifan_voice250_handled")
                            or (delivery and not delivery.repeat and NO_VOICE.search(str(event.message_str or "")))):
                        result.set_result_content_type(ResultContentType.GENERAL_RESULT)
                    if delivery and delivery.observer is None:
                        if not delivery.voice:
                            delivery.voice = "".join(str(c.text) for c in result.chain if isinstance(c, Comp.Plain))
                        self._watch_delivery(event, delivery)
            except BaseException:
                delivery = event.get_extra("baifan_delivery")
                if getattr(delivery, "observer", None) is None:
                    self._observed.pop(id(event), None)
                if not self._settling(event):
                    self.release_gate(event)
                    self.release_turn(event)
                raise

    def _private_silence(self, event) -> None:
        """主动不发和发送失败分开记录。"""
        try:
            if event.get_group_id() or event.get_extra(EXTRA_PRIVATE_DONE) or not event.get_extra("baifan_llm_back"):
                return
            uid = str(event.get_sender_id() or "")
            ids = "、".join(f"#{i}" for i in (event.get_extra(EXTRA_IDS) or []))
            why = str(
                event.get_extra("baifan_silent_why")
                or ("⟨她⟩自己选了这次不说话" if event.get_extra(EXTRA_PASS) else "模型回的内容里没有能发的话")
            )
            self._private_done(event, why)
            logger.info(f"[白饭] 私聊 {uid} 的消息 {ids} 这次没回：{myself.say(why)}")
        except Exception:
            pass

    async def _decorate(self, event) -> None:
        result = event.get_result()
        if result is None or not getattr(result, "chain", None):
            return
        # 宿主把模型报错的原文当普通回复交过来。没人叫她就不出声，叫了她就换成一句人话，其他插件的普通结果不动。
        failed = getattr(result, "result_content_type", None) == ResultContentType.AGENT_RUNNER_ERROR
        try:
            if not failed and not result.is_llm_result():
                return
        except Exception:
            return
        if detail := outgoing.fault(event, result.get_plain_text()) or (failed and result.get_plain_text()):
            outgoing.report(self, event, detail)
            if outgoing.hush(event):
                result.chain.clear()
                event.stop_event()
            elif not detail.startswith(outgoing.OWN_REPLY):
                kept = [Comp.Plain(text=outgoing.sorry(self, event, detail))]
                quote = await self._quote_target(event, kept)
                result.chain[:] = ([Comp.Reply(id=quote)] if quote is not None else []) + kept
            return
        if event.get_extra(EXTRA_PASS) or recall.void(self, event):
            result.chain.clear()
            event.stop_event()
            return

        if _clean_chain(result.chain) and not result.get_plain_text().strip():
            event.set_extra("baifan_silent_why", "模型只返回了思考草稿")
        if is_chime(event) and markers.passed(result.get_plain_text()):
            result.chain.clear()
            event.stop_event()
            return
        outgoing.clean_chain(result.chain, event.message_str)
        # 情绪标记可能被宿主拆到两个连续文字组件中。
        plain = [part for part in result.chain if isinstance(part, Comp.Plain)]
        combined = "".join(str(part.text or "") for part in plain)
        spans = [match.span() for match in markers.TONE_RE.finditer(combined)]
        if spans:
            pos = 0
            for part in plain:
                value = str(part.text or "")
                for start, end in reversed(spans):
                    if start < pos + len(value) and end > pos:
                        value = value[:max(0, start-pos)] + value[end-pos:]
                pos += len(str(part.text or ""))
                part.text = value
        no_emoji = self.cb("context", "strip_emoji", False)
        kept = []
        for comp in result.chain:
            if isinstance(comp, Comp.Plain):
                cleaned = markers.strip_actions(str(comp.text or ""))
                if no_emoji:
                    cleaned = EMOJI.sub("", cleaned).strip()
                if cleaned:
                    comp.text = cleaned
                    kept.append(comp)
            else:
                kept.append(comp)

        sticker = event.get_extra(EXTRA_STICKER)
        if sticker and Path(str(sticker)).exists():
            kept.append(Comp.Image.fromFileSystem(str(sticker)))
            event.set_extra("baifan_gallery_image", kept[-1])

        before_voice = None
        if event.get_extra(EXTRA_VOICE):
            # 转语音之前先把刚说过的话去掉：语音发出去就不走后面文字那道查重了
            spoken = "".join(str(c.text) for c in kept if isinstance(c, Comp.Plain))
            if spoken:
                others = [c for c in kept if not isinstance(c, Comp.Plain)]
                left = await self._drop_said(event, spoken, bool(others))
                if left != spoken:
                    kept = ([Comp.Plain(text=left)] if left else []) + others
            delivery = event.get_extra("baifan_delivery")
            if delivery:
                delivery.voice = "".join(str(c.text) for c in kept if isinstance(c, Comp.Plain))
            before_voice = kept
            kept = await self._to_voice(event, kept)
            if self.closed:  # 合成到一半插件重载：数据库已经关了，后面几步做不了，把这句文字直接交给宿主发
                result.chain[:] = before_voice
                event.set_extra("bf_voice_stray", True)
                return

        reacted = False
        emoji_id = event.get_extra(EXTRA_REACT)
        if emoji_id is not None:
            reacted = await self.qq.react(event.message_obj.message_id, int(emoji_id))
        if event.get_extra(EXTRA_POKE_BACK):
            gid = str(event.get_group_id() or "")
            if await self._poke(
                gid, str(event.get_sender_id() or ""), str(event.get_self_id() or "")
            ):
                reacted = True

        # 只剩省略号、问号这类"念不出来"的内容时，文字不发：
        #   有表情包就只发表情包；被叫到又什么都没有 → 随机贴个小表情或发一张表情包；主动插话 → 不发
        plains = [c for c in kept if isinstance(c, Comp.Plain)]
        text = "".join(str(c.text) for c in plains)
        # 被叫到时回一个"？"本身就是一句回应，留着；省略号和别的念不出来的内容照旧不发（没话说 → 下面换成表情）
        if plains and not SPEAKABLE.search(text) and (
            is_chime(event) or not PUNCT_REPLY.fullmatch(text.strip())
        ):
            kept = [c for c in kept if not isinstance(c, Comp.Plain)]

        if not kept and not reacted and not is_chime(event) and not event.get_extra("baifan_silent_why"):
            how = await self._wordless(event)
            if how == "sticker":
                kept = [Comp.Image.fromFileSystem(str(event.get_extra("baifan_wordless_sticker")))]
                event.set_extra("baifan_gallery_image", kept[0])
            elif how == "react":
                reacted = True
        if not kept:
            result.chain.clear()
            event.stop_event()
            return
        quote = await self._quote_target(event, kept)
        await self._take_gate(event)
        if recall.void(self, event):  # 排队等发送的时候对方撤回了
            result.chain.clear()
            event.stop_event()
            return
        # 群聊会在合成后等待上一条发送。期间切换音色时，不把旧音频交给 QQ。
        if before_voice is not None and any(isinstance(c, Comp.Record) for c in kept):
            lab = getattr(self, "voice_lab", None)
            current = lab.rev if lab and lab.active else None
            if event.get_extra("bf_live_rev") != current:
                event.set_extra("baifan_voice250_handled", True)
                kept = before_voice
                if delivery:
                    delivery.voice = ""
                if lab and lab.active:
                    lab.note_channel("group" if event.get_group_id() else "private", "排队时设置已变化，保留文字")
        kept = await self._send_lines(event, kept, quote)
        # 排队和分段期间可能撤回审核、切换图库或改群限制。仅滤除本次挑选的组件。
        selected = event.get_extra("baifan_gallery_item")
        image = event.get_extra("baifan_gallery_image")
        if selected and image is not None:
            gid = str(event.get_group_id() or "")
            if not await self.stickers.still_allowed(*selected, gid):
                kept = [part for part in kept if part is not image]
                event.set_extra("baifan_gallery_item", None)
                if not kept:
                    result.chain.clear()
                    event.stop_event()
                    return
        if not kept or recall.void(self, event):  # 去重、分段和图库复核期间也可能收到撤回
            result.chain.clear()
            event.stop_event()
            return
        if quote is not None and not event.get_extra("baifan_quoted"):
            kept = [Comp.Reply(id=quote)] + kept
        result.chain[:] = kept

    @staticmethod
    def _note_sticker(event, row):
        event.set_extra("baifan_gallery_item", (row["id"], row["path"]))
        delivery = event.get_extra("baifan_delivery")
        if delivery:
            delivery.sticker = f"[表情:{row['descr'] or row['category'] or '其他'}]"

    async def _wordless(self, event) -> str:
        """被叫到却没话说：贴个小表情或发一张表情包，一种用不了就用另一种。返回 "react" / "sticker" / ""。

        表情包先按对方这句话的语气挑；挑不出来才随便拿一张。对方说的是不好的事时不随便贴、不随便发：
        挑得出合语气的才发，挑不出就什么都不发（笑脸回坏消息比不回更糟）。"""
        heard = BRACKETS.sub("", str(event.message_str or ""))
        heavy = bool(HEAVY.search(heard))
        ways = ["react", "sticker"]
        random.shuffle(ways)
        for way in ways:
            if way == "react":
                if heavy or not event.get_group_id() or not self.cb("air", "react_enabled", True):
                    continue
                ids = list(self.reactions().values())
                msg_id = getattr(event.message_obj, "message_id", None)
                if ids and msg_id not in (None, "") and await self.qq.react(msg_id, int(random.choice(ids))):
                    return "react"
            else:
                if not self.stickers.enabled():
                    continue
                with self.stickers.audience(str(event.get_group_id() or "")):
                    row = await self.stickers.auto_pick(heard) if heard.strip() else None
                    if row is None and not heavy:
                        row = await self.stickers.any_one()
                if row is not None and Path(str(row["path"])).exists():
                    self._note_sticker(event, row)
                    event.set_extra("baifan_wordless_sticker", row["path"])
                    return "sticker"
        if heavy:
            event.set_extra("baifan_silent_why", "没话说，对方说的又是不好的事，没有合适的表情可发")
        return ""

    # ---------- 回谁就引用谁、一个说完再说下一个 ----------

    GATE_HOLD = 40.0  # 一次回复最多占着发送顺序多久（秒）；发送出了岔子也不会一直卡着

    async def _quote_target(self, event, kept: list):
        """回复要引用的那条消息的编号；不引用就是 None。

        只在会搞混的时候引：她要回的那条已经不是群里最新的了，或者这会儿还有别人也在等她回。
        一对一、对方说完她就回的时候不引，真人也不会句句引用。
        """
        if not self.cb("context", "quote_reply", True):
            return None
        gid = str(event.get_group_id() or "")
        if not gid or (is_chime(event) and event.get_extra(EXTRA_CHIME) != FOLLOW_REASON):
            return None
        if any(isinstance(c, Comp.Record) for c in kept):
            return None  # 语音不能和引用放在一条里
        msg_id = getattr(event.message_obj, "message_id", None)
        if msg_id in (None, ""):
            return None
        ids = [int(i) for i in (event.get_extra(EXTRA_IDS) or []) if str(i).isdigit()]
        newer = bool(ids) and await self.db.run(self.db.human_after, f"g:{gid}", max(ids))
        lock = self._gates.get(gid)
        busy = (lock is not None and lock.locked()) or any(
            g == gid and not w.closed for (g, _), w in self._gwait.items()
        )
        return str(msg_id) if (newer or busy or event.get_extra("bf_bare_queued")) else None

    def _tidy(self, text: str) -> str:
        return strip_last_period(text) if self.cb("context", "strip_period", False) else text

    SAID_WINDOW = 300.0  # 多久之内说过的话算"刚说过"（秒）
    SAID_WINDOW_PRIVATE = 900.0  # 私聊里只有她和对方两个人，同一句话隔一刻钟内再说都算重复
    ASKING = re.compile(r"[?？]|吗|呢|么|啥|谁|哪|怎|几|多少|是不是|有没有|能不能|可不可以|为什么|为啥|咋|对吧|是吧|对不对|行不|好不好|来着|再说一遍|说错了|记错了|^不对")

    @staticmethod
    def _said_before(key: str, seen: list[str]) -> bool:
        """这句话是不是刚说过。整句包含，或者字面很像（短句放宽一点："练完再说"/"练完再跟我说"）；
        但数字、否定的东西对不上的不算（"十点"/"十一点"、"喜欢"/"不喜欢"）。"""
        need = 0.85 if len(key) >= 8 else 0.78
        for old in seen:
            if key not in old:
                if abs(len(key) - len(old)) > max(len(key), len(old)) * 0.5:
                    continue
                match = SequenceMatcher(None, key, old)
                # 只换一个字也可能是更正（东门/西门、早班/晚班）。
                if match.ratio() < need or any(op == "replace" for op, *_ in match.get_opcodes()):
                    continue
            if not fact_conflict(key, old):
                return True
        return False

    async def _drop_said(self, event, text: str, has_other: bool) -> str:
        """要发的话里，和她几分钟内刚说过的几乎一样的那句去掉。返回剩下的话。

        全都是说过的：群里有表情包就只发表情包，否则留第一句，
        私聊里对方在问她才留第一句，否则这次就不说了（刚说过的话再说一遍，就是"一句话一直说"）。
        长篇、代码、列表、带链接的不动。
        """
        sents = raw_sentences(text)
        if not sents or not self.cb("context", "drop_repeat", True):
            return text
        gid = str(event.get_group_id() or "")
        sid = f"g:{gid}" if gid else f"p:{event.get_sender_id() or ''}"
        own = str(event.get_extra(EXTRA_BOT_MSG) or "")
        since = time.time() - (self.SAID_WINDOW if gid else self.SAID_WINDOW_PRIVATE)
        try:
            rows = await self.db.run(self.db.recent_messages, sid, 30)
        except Exception:
            return text
        seen = []
        for r in rows:
            if r["is_bot"] and r["uid"] != markers.NOTE and float(r["ts"] or 0) >= since and str(r["id"]) != own:
                for whole in re.split(r"[。！？!?\s]+", str(r["text"] or "")):
                    seen.append(same_key(whole))
                    # 半句也算：她刚说过"练完再说，别玩手机"，再说"练完再跟我说"也是重复
                    parts = re.split(r"[，,、；;]+", whole)
                    if len(parts) > 1:
                        seen += [same_key(x) for x in parts]
        seen = [x for x in seen if len(x) >= 4]
        # 按原位置删除，避免 replace 误删前面一句中相同的片段。
        pieces, cursor, dropped = [], 0, 0
        for sent in sents:
            start = text.index(sent, cursor)
            pieces.append(text[cursor:start])
            cursor = start + len(sent)
            key = same_key(sent)
            if len(key) >= 4 and not SHORT_NOISE.fullmatch(key) and self._said_before(key, seen):
                logger.info(f"[白饭] 这句刚说过，不再发：{clip(sent, 30)}")
                dropped += 1
            else:
                pieces.append(sent)
                seen.append(key)
        left = "".join(pieces) + text[cursor:]
        if not dropped:
            return text
        if dropped == len(sents):
            asked = BRACKETS.sub("", str(event.message_str or "")).strip()
            keep_first = (bool(gid) and not has_other) or (not gid and bool(self.ASKING.search(asked)))
            if not keep_first and not has_other:
                event.set_extra("baifan_silent_why", "要说的话都是刚说过的，对方也没在问⟨她⟩")
            return sents[0] if keep_first else ""
        return "\n".join(x.strip() for x in left.split("\n") if x.strip())

    async def _to_voice(self, event, chain: list) -> list:
        """按本轮选择交给 Live 或宿主，合成失败则保留文字。"""
        cfg = voice250.options(self, event)
        lab = getattr(self, "voice_lab", None)
        rev = event.get_extra("bf_live_rev")
        channel = "group" if event.get_group_id() else "private"
        if rev or (lab and lab.active):
            event.set_extra("baifan_voice250_handled", True)
            if not rev or not lab or not lab.active or lab.rev != rev:
                if lab and lab.active:
                    lab.note_channel(channel, "本轮缺少有效的 Live 设置，保留文字")
                return chain
        elif cfg.active:
            # 有配文或合成失败的文字回退时，宿主不能再次自动合成。
            event.set_extra("baifan_voice250_handled", True)
        provider, key = await voice250.provider_of(self, event)
        text = "".join(str(c.text) for c in chain if isinstance(c, Comp.Plain)).strip()
        if provider is None or len(text) < 2:
            return chain
        if await self.voice_spent(event):
            event.set_extra("baifan_voice250_handled", True)  # 宿主也别接着合成
            if lab and lab.active:
                lab.note_channel(channel, "预算用完了，改发文字")
            return chain
        spoken, linked = voice250.part_links(text)
        if linked:
            event.set_extra("baifan_voice250_handled", True)  # 另发的网址，宿主也别去念
            if len(spoken) < 2 or not SPEAKABLE.search(spoken):
                return chain
        began = time.monotonic()
        try:
            if linked:
                caption = linked
            else:
                spoken, caption = voice250.split(text, str(event.message_str or ""), cfg.mix)
            if rev:
                mood, power = event.get_extra("bf_live_tone") or ("自然", 2)
                path = None
                cached = await voice250.patiently(self, event, key, lab.generate(
                    spoken, lab.cfg, mood, power, rev=rev, channel=channel))
                if lab.rev != rev or lab.closing:
                    return chain
            else:
                path, cached = await voice250.patiently(
                    self, event, key, voice250.render(self, event, provider, spoken, cfg))
            if not path and not cached:
                return chain
            if path or rev:
                voice250.worked(self, key, time.monotonic() - began)
            if not rev and lab:
                if lab.active:
                    # 旧服务仍在合成时启用了 Live，丢弃旧音频。
                    event.set_extra("baifan_voice250_handled", True)
                    return chain
                lab.note_channel(channel, "AstrBot 会话语音")
            record = (Comp.Record.fromBase64(cached, text=spoken) if cached
                      else Comp.Record.fromFileSystem(str(path), text=spoken))
            delivery = event.get_extra("baifan_delivery")
            if delivery:
                delivery.voice = spoken
            if linked or caption and voice250.options(self, event).mix:
                return [record, Comp.Plain(text=caption)]
            # 合成中途关掉配文，仍要保留未朗读的后半句。
            if caption and spoken != text:
                return chain
            return [record]
        except LiveError as e:
            # LiveError 只包含本地可公开提示。其它异常仍不输出上游正文。
            scope = "群聊" if channel == "group" else "私聊"
            logger.warning(f"[白饭] {scope} Live 语音合成失败，改发文字：{e}")
            if re.search("超时|时限|未开口|连接|密钥|权限|额度不足或请求过快", str(e)):  # 接口的事，不是这句话的事
                voice250.failed(self, key, time.monotonic() - began)
            return chain
        except Exception as e:
            if self.closed:
                return chain
            event.set_extra("baifan_voice250_handled", True)
            wait = voice250.failed(self, key, time.monotonic() - began)
            if rev:
                lab.note_channel(channel, "Live 合成太慢，改发文字")
            logger.warning(f"[白饭] 语音合成失败，改发文字" + (f"，{wait} 秒内要语音也先发文字" if wait else "") + f"：{type(e).__name__}")
            return chain

    def _says_cant_listen(self, said: str) -> bool:
        """整句都在说自己这会儿听不了语音。"""
        for name in self.bot_names():
            if name and said.startswith(name):
                said = said[len(name):].lstrip(" ，,：:")
                break
        return len(said) <= 40 and bool(CANT_LISTEN.fullmatch(said.strip()))
