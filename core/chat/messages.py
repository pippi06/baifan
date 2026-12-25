"""识别人和会话，解析引用、图片和转发。"""

from __future__ import annotations

import asyncio
import re
import time

import astrbot.api.message_components as Comp
from astrbot.api import logger

from .. import forward, memory, recall
from ..stickers import image_key
from ..util import clip

from .state import DIRECT_REASONS, EXTRA_CHIME, Parsed, is_chime

# 文字和图片以外的消息，在聊天记录里写成什么
OTHER_LABELS = [
    (getattr(Comp, name, None), label)
    for name, label in (
        ("Record", "[语音消息]"), ("Video", "[视频]"), ("File", "[文件]"),
        ("Forward", "[聊天记录]"), ("Nodes", "[聊天记录]"), ("Node", "[聊天记录]"),
    )
]  # fmt: skip


class MessageParsing:
    # ------------------------------------------------------------------
    # 认人、记会话
    # ------------------------------------------------------------------

    async def _load_people(self) -> None:
        if self._people_loaded:
            return
        async with self._people_lock:
            if self._people_loaded:
                return
            for r in await self.db.run(self.db.all_people):
                self.names.setdefault(r["uid"], r["name"])
            self._people_loaded = True

    async def _touch(self, uid: str, name: str, with_bot: bool) -> None:
        await self._load_people()
        self.names[uid] = name
        if with_bot:
            # 先把库里累计的次数读进来再加一。重启后直接从 0 加的话，聊过几百次的熟人会被当成新人
            self.with_bot[uid] = await self._familiarity(uid) + 1
        await self.db.run(self.db.touch_person, uid, name, with_bot)

    async def _familiarity(self, uid: str) -> int:
        if uid not in self.with_bot:
            row = await self.db.run(self.db.get_person, uid)
            self.with_bot.setdefault(uid, int(row["with_bot"]) if row else 0)
        return self.with_bot[uid]

    async def _load_umos(self) -> None:
        """重启后把以前见过的会话找回来，后台任务不用等有人说话才知道往哪发、用哪个模型。"""
        if self._umos_loaded:
            return
        async with self._umo_lock:
            if self._umos_loaded:
                return
            saved = await self.db.run(self.db.kv_prefix, "umo:")
            scope = getattr(self, "connection_scope", None)
            for key, value in saved.items():
                self.get_sess(key[len("umo:") :]).umo = scope.session_address(value) if scope else value
            self._umos_loaded = True

    async def _remember_umo(self, sid: str, umo: str) -> None:
        await self._load_umos()
        sess = self.get_sess(sid)
        if umo and sess.umo != umo:
            sess.umo = umo
            await self.db.run(self.db.kv_set, f"umo:{sid}", umo)

    # ------------------------------------------------------------------
    # 拆消息
    # ------------------------------------------------------------------

    @classmethod
    def _raw_images(cls, event) -> list[dict]:
        """从 NapCat 的原始消息里取图片段，里面有"是不是表情包"的标志。"""
        return cls._raw_segments(event, "image")

    @staticmethod
    def _raw_segments(event, kind: str) -> list[dict]:
        try:
            raw = event.message_obj.raw_message
            segs = raw.get("message") if hasattr(raw, "get") else None
            out = []
            for seg in segs or []:
                if (seg.get("type") if hasattr(seg, "get") else None) == kind:
                    out.append(dict(seg.get("data") or {}))
            return out
        except Exception:
            return []

    @staticmethod
    def _raw_forwards(event) -> list:
        """有的实现会把转发的内容直接带在消息里，有就先用它，省一次请求。"""
        try:
            raw = event.message_obj.raw_message
            segs = raw.get("message") if hasattr(raw, "get") else None
            out = []
            for seg in segs or []:
                if (seg.get("type") if hasattr(seg, "get") else None) == "forward":
                    content = (seg.get("data") or {}).get("content")
                    if isinstance(content, list) and content:
                        out.append(content)
            return out
        except Exception:
            return []

    async def _read_forward(self, event, p: Parsed, sid: str, name: str) -> None:
        """有人转发了一段聊天记录：把内容取回来。

        全文绑定到事件，群里没有唤醒时仅暂存短摘录，留给后续明确追问；
        聊天记录里只存一个带开头几句的简短版，免得每次回复都把整段再带一遍。
        """
        if not p.forward_ids or not self.cb("context", "read_forward", True):
            return
        embedded = self._raw_forwards(event)
        adapter = self.qq if self.qq.matches(event) else None
        if adapter is None and not embedded:
            return
        try:
            lines = await asyncio.wait_for(forward.read(
                adapter, p.forward_ids, embedded,
                max(self.ci("context", "forward_lines", 200), 1),
            ), 8.0)
        except Exception as e:
            logger.warning(f"[白饭] 取转发的聊天记录失败：{type(e).__name__}")
            return
        if not lines:
            logger.info("[白饭] 转发的聊天记录取回来是空的")
            return
        who = "对方" if sid.startswith("p:") else name
        text = (
            f"〔{who}转发来一段聊天记录，共 {len(lines)} 条〕\n"
            + "\n".join(lines)
            + "\n〔聊天记录结束〕"
        )
        event.set_extra("baifan_forward", {"ts": time.time(), "text": text})
        short = f"[转发了一段聊天记录，共{len(lines)}条：{clip(' / '.join(lines[:3]), 200)}]"
        p.outline = p.outline.replace("[聊天记录]", short, 1)
        logger.info(f"[白饭] 读到一段转发的聊天记录，{len(lines)} 条（{sid}）")

    @staticmethod
    def _image_components(event, *, quotes=False):
        read = getattr(event, "get_messages", None)
        chain = (read() or ()) if read else ()
        yield from (c for c in chain if isinstance(c, Comp.Image))
        if quotes:
            for reply in chain:
                if isinstance(reply, Comp.Reply):
                    yield from (part for part in reply.chain or () if isinstance(part, Comp.Image))

    def _direct_images(self, event) -> tuple:
        return tuple(self._image_components(event))

    def _has_image(self, event) -> bool:
        return next(self._image_components(event, quotes=True), None) is not None

    def chat_image_refs(self, event) -> list[str]:
        """仅用于白饭自建请求。宿主正常唤醒时会自行收集原图和引用图。"""
        if event.get_group_id() and is_chime(event):
            return []
        refs = (c.url or c.file for c in self._image_components(event, quotes=True))
        return list(dict.fromkeys(ref for ref in refs if ref))

    async def group_image_refs(self, event) -> list[str]:
        """群里点名或回复白饭时，引用只有编号或图片占位才补取一次。"""
        refs = self.chat_image_refs(event)
        if event.get_extra(EXTRA_CHIME) not in DIRECT_REASONS or not event.get_group_id():
            return refs
        reply = next((c for c in event.get_messages() or () if isinstance(c, Comp.Reply)), None)
        if reply is None or any(not isinstance(c, Comp.Plain) for c in reply.chain or ()):
            return refs
        text = self._quoted_text(reply) or (reply.text or "").strip()
        if text and text.lower() not in ("[图片]", "[image]", "[动画表情]"):
            return refs
        try:
            cfg = self.context.get_config(umo=event.unified_msg_origin)
            limit = int(cfg.get("provider_settings", {}).get("max_quoted_fallback_images", 20))
        except (AttributeError, TypeError, ValueError, KeyError):
            return refs
        if limit > 0:
            quoted = await self.qq.quoted_images(event, reply, require_source=True)
            refs.extend(list(dict.fromkeys(url for url in quoted if url not in refs))[:limit])
        return refs

    def take_forward(self, sid: str, now: float) -> str:
        """取出还没给它看过的转发摘录（15 分钟内的），取过就不再重复给。"""
        pending = self.get_sess(sid).forwards
        fresh = [f["text"] for f in pending if now - f["ts"] <= 900 and not recall.recalled(self, f.get("mid"))]
        pending.clear()
        return "\n".join(fresh)

    def parse_event(self, event) -> Parsed:
        self_id = str(event.get_self_id() or "")
        p = Parsed(
            text=str(event.message_str or "").strip(), outline="", at_targets=[], images=[],
            forward_ids=[],
        )
        raw_images = self._raw_images(event)
        parts: list[str] = []
        img_i = 0
        try:
            comps = event.get_messages() or []
        except Exception:
            comps = []
        for comp in comps:
            if isinstance(comp, Comp.Plain):
                parts.append(str(comp.text or ""))
            elif isinstance(comp, Comp.At):
                qq = str(comp.qq)
                name = memory.display_name(getattr(comp, "name", "") or self.names.get(qq, qq))
                if qq == self_id:
                    p.at_bot = True
                elif qq == "all":
                    parts.append("@全体成员")
                else:
                    p.at_targets.append((qq, name or self.names.get(qq, qq)))
                    parts.append(f"@{name or self.names.get(qq, qq)}")
            elif isinstance(comp, Comp.Image):
                data = raw_images[img_i] if img_i < len(raw_images) else {}
                img_i += 1
                file = str(data.get("file") or getattr(comp, "file", "") or "")
                url = str(data.get("url") or getattr(comp, "url", "") or "")
                if not url and file.startswith(("http://", "https://")):
                    url = file
                sub = str(data.get("sub_type", "0") or "0")
                summary = str(data.get("summary", "") or "")
                is_sticker = sub not in ("0", "None") or "表情" in summary
                key = image_key(file, url)
                # 宿主预处理会把 url 换成本地路径。原图只随事件传递，表情库仅接受网络地址。
                p.images.append((key, url if url.startswith(("http://", "https://")) else "", is_sticker))
                parts.append(f"[img:{key}]")
            elif isinstance(comp, Comp.Face):
                parts.append("[表情]")
            elif isinstance(comp, Comp.Reply):
                p.reply_uid = str(getattr(comp, "sender_id", "") or "")
                if p.reply_uid in ("0", "None"):
                    p.reply_uid = ""
                p.reply_is_bot = bool(p.reply_uid) and p.reply_uid == self_id
                p.reply_text = self._quoted_text(comp)
                try:
                    p.reply_time = float(getattr(comp, "time", 0) or 0)
                except (TypeError, ValueError):
                    p.reply_time = 0.0
            elif isinstance(comp, Comp.Poke):
                try:
                    target = str(comp.target_id() or "")
                except Exception:
                    target = str(getattr(comp, "id", "") or getattr(comp, "qq", "") or "")
                p.poke_target = "" if target in ("0", "None") else target
            else:
                label = next(
                    (lb for cls, lb in OTHER_LABELS if cls and isinstance(comp, cls)),
                    "[其他消息]",
                )
                if type(comp).__name__ == "Forward" and getattr(comp, "id", None):
                    p.forward_ids.append(str(comp.id))
                parts.append(label)
        p.outline = " ".join(x.strip() for x in parts if x and x.strip())
        return p

    def wordless(self, event) -> str:
        """对方只发了 QQ 表情或分享卡片：宿主认不出这也是在说话，不会去问模型。
        返回替他写明的一句，别的情况是空的。"""
        if str(event.message_str or "").strip():
            return ""
        faces, cards = 0, []
        for comp in event.get_messages() or ():
            if isinstance(comp, Comp.At) or isinstance(comp, Comp.Plain) and not str(comp.text or "").strip():
                continue
            if isinstance(comp, Comp.Face):
                faces += 1
            elif type(comp).__name__ in ("Json", "Share", "Music", "Location", "Contact"):
                cards.append(self._card_title(comp))
            else:
                return ""
        if cards:
            title = "；".join(t for t in cards if t)
            return f"（分享了一张卡片：{title}）" if title else "（分享了一张卡片，看不到内容）"
        if not faces:
            return ""
        names = {str(number): name for name, number in self.reactions().items()}
        shown = []
        for seg in self._raw_segments(event, "face"):
            raw = seg.get("raw")
            text = str(raw.get("faceText") or "") if isinstance(raw, dict) else ""
            shown.append(re.sub(r"[^\w\u4e00-\u9fff]", "", text)[:12] or names.get(str(seg.get("id")), ""))
        shown = "、".join(dict.fromkeys(x for x in shown if x))
        return f"（发来 QQ 表情：{shown}）" if shown else "（发来一个 QQ 表情）"

    @staticmethod
    def _card_title(comp) -> str:
        """分享卡片上写的标题和简介。"""
        data = getattr(comp, "data", None)
        if isinstance(data, dict):
            meta = data.get("meta")
            info = next((v for v in meta.values() if isinstance(v, dict)), {}) if isinstance(meta, dict) else {}
            bits = [info.get("title"), info.get("desc")]
            if not any(bits):
                bits = [data.get("prompt")]
        else:
            bits = [getattr(comp, "title", ""), getattr(comp, "content", "")]
        bits = [clip(re.sub(r"[\s<>\[\]（）]+", " ", str(b)).strip(), 60) for b in bits if isinstance(b, str)]
        return "，".join(dict.fromkeys(b for b in bits if b))

    @staticmethod
    def _speak_for(event, p: "Parsed", note: str) -> None:
        """把这句当成他说的话，后面的合并、排队、预算都照普通消息走。"""
        kept = [c for c in event.get_messages() or () if isinstance(c, Comp.At)]
        event.message_str = event.message_obj.message_str = p.text = p.outline = note
        event.message_obj.message = [*kept, Comp.Plain(text=note)]
        event.set_extra("bf_wordless", note)

    @staticmethod
    def _quoted_text(comp) -> str:
        """被引用的那条消息说了什么（只要开头一小段，图片写成 [图片]）。拿不到就是空的。"""
        bits: list[str] = []
        for inner in getattr(comp, "chain", None) or []:
            if isinstance(inner, Comp.Plain):
                bits.append(str(inner.text or ""))
            elif isinstance(inner, Comp.Image):
                bits.append("[图片]")
        text = "".join(bits).strip() or str(getattr(comp, "message_str", "") or "").strip()
        text = re.sub(r"\s+", " ", text).replace("「", "“").replace("」", "”")
        return clip(text, 24)

    @staticmethod
    def with_quote(p: "Parsed") -> str:
        """存进聊天记录的那一行：引用了别人的话，就把那句话的开头标在前面，好看出是在回哪一句。"""
        if not p.reply_text:
            return p.outline
        return f"〔回「{p.reply_text}」〕{p.outline}"
