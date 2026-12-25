"""QQ 图片投递。仅在收到明确拒收时缩图重发，订单和原会话保持绑定。"""
import asyncio
import base64
import os
import re
import time
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain

from ...core import recall
from ...core.platform_adapter import ActionError, event_adapter
from .jobs import _tracked


class PaintDelivery:
    def _record(self, rid):
        if not rid:
            return None
        try:
            item = self.studio.book.get(rid)
        except (ValueError, KeyError):
            return None
        if item and item.get("source") == "qq" and item.get("status") == "done":
            return item
        return None

    def _same_session(self, event, item) -> bool:
        if not item:
            return False
        uid, gid = self._identity(event)
        if item["scope"] == "group":
            return bool(gid and gid == item["gid"] and not event.is_private_chat())
        return bool(item["scope"] == "private" and not gid and not item["gid"]
                    and uid and uid == item["uid"] and event.is_private_chat())

    def last_picture(self, event) -> Path | None:
        """只从原会话可见的画廊记录取图，不信任状态文件中的路径。"""
        item = self._record((self.state.get("last") or {}).get("id"))
        return self.studio.book.path(item["id"]) if self._same_session(event, item) else None

    @staticmethod
    def _send_status(result, *, upload: bool = False) -> bool | None:
        """True 正常返回，False 明确拒收，None 送达不明。只有明确拒收才可换方式补发。"""
        # AstrBot 4.30.4 的 event.send 正常结束时没有返回值；文件上传也可能返回空字典。
        if result is None or isinstance(result, bool):
            return result is not False
        if not isinstance(result, (dict, Exception)) or isinstance(result, OSError):
            return None
        if isinstance(result, Exception) and (result.__cause__ or result.__context__):
            return None  # 外层报错可能掩盖底层超时或断开
        text = str(result).lower()
        # NapCat 可能把超时包装成 ActionFailed，不能只看 retcode 或 failed。
        if re.search(r"timed?\s*out|超时|断开|断连|网络|回执|不明|未知|unknown|connect|network|pending|socket|closed", text):
            return None
        if isinstance(result, dict):
            status = str(result.get("status", "")).lower()
            if status == "failed":
                return False
            if status not in ("", "ok") or str(result.get("retcode", 0)) != "0":
                return None
            if status == "ok" or "retcode" in result or result.get("message_id"):
                return True
            if upload and (not result or result.get("file_id")):
                return True
        # 其余异常只在能确认图片被拒收时重试，传输中断等一律停下。
        rejected = ("rich media transfer failed", "image too large", "file too large", "图片过大", "文件过大", "拒收")
        if any(reason in text for reason in rejected):
            return False
        return None

    async def _send_image(self, event, path: str) -> tuple[bool | None, str]:
        try:
            result = await event.send(MessageChain([self.image_comp(path)]))
        except Exception as e:
            return self._send_status(e), self.why(e)
        sent = self._send_status(result)
        return sent, "明确拒收" if sent is False else "没有有效回执" if sent is None else ""

    def _withdrawn(self, event) -> bool:
        """要图的人把那句话撤回了。"""
        brain = getattr(getattr(self, "suite", None), "brain", None)
        return brain is not None and recall.gone(brain, event)

    @_tracked
    async def deliver(self, event, where: str, rid: str, *, resend=False) -> bool | None:
        """生成和送达分开记录。补发只发一次原图，绝不请求生成。"""
        book = self.studio.book
        item = self._record(rid)
        if not self._same_session(event, item) or item["delivery"] in ("sent", "sending"):
            return False
        uid = item["uid"]
        if not resend and uid != self._identity(event)[0]:
            return False
        if resend:
            original = book.path(rid)
            if not original or str(original) != where or not self.is_admin(event):
                return False
        book.delivery(rid, "sending")
        result = None
        try:
            if not self._allowed(event):
                result = False
            elif not resend and self._withdrawn(event):
                result = None  # 钱已经花了：算他今天的一张，不然能反复要图再撤回
            elif resend:
                result, _ = await self._send_image(event, where)
            else:
                result = await self._upload(event, where, item)
            return result
        finally:
            try:
                if result:
                    with self._quota_lock:
                        book.delivery(rid, "sent")
                        if item["day"] == self.now().date().isoformat():
                            self._count(uid)
                elif result is None:
                    book.delivery(rid, "unknown", "对方撤回了消息，图没有发。" if not resend and self._withdrawn(event)
                                  else "QQ 送达不明，请先核对原会话。")
                else:
                    book.delivery(rid, "rejected", "QQ 未接收图片。")
            finally:
                self._tidy()

    async def _upload(self, event, where: str, item) -> bool | None:
        """QQ 明确拒收才缩小或改发文件，重试前核对原会话和权限。"""
        original_scale = ""
        for max_side, quality in ((2048, 88), (1280, 82)):
            if not self._allowed(event) or not self._same_session(event, item):
                return False
            scaled = await asyncio.to_thread(self.shrink, where, max_side, quality)
            if not scaled or not self._allowed(event) or not self._same_session(event, item):
                return False
            if max_side == 2048:
                original_scale = scaled
            sent, reason = await self._send_image(event, scaled)
            if sent is None:
                logger.warning(f"[白饭·画图] 图片送达不明，停止补发（长边 {max_side}）：{reason}")
                return None
            if sent:
                return True
            logger.warning(f"[白饭·画图] 图片被拒收（长边 {max_side}）：{reason}")
        if not self._allowed(event) or not self._same_session(event, item):
            return False
        # 两种尺寸都被明确拒收。改发文件时复用第一轮的压缩文件，不重复解码压缩。
        return await self.send_as_file(event, original_scale)

    async def send_as_file(self, event, where: str) -> bool | None:
        if where.startswith(("http://", "https://")) or not self.c("basic", "file_fallback", True):
            return False
        adapter = event_adapter(self, event)
        if adapter.client is None:
            return False
        try:
            uid, gid = self._identity(event)
            path = Path(where)
            if path.is_symlink() or not path.is_file():
                return False
            # 用内嵌数据而不是路径：NapCat 和 AstrBot 不一定装在同一个地方，路径它不一定读得到
            data = await asyncio.to_thread(lambda: "base64://" + base64.b64encode(path.read_bytes()).decode())
            if not self._allowed(event) or (uid, gid) != self._identity(event):
                return False
            name = "画好了_" + path.stem[-6:] + path.suffix
            target = {"group_id": int(gid)} if gid else {"user_id": int(uid)}
        except Exception as e:
            logger.warning("[白饭·画图] 准备文件失败，类型 %s", type(e).__name__)
            return False
        try:
            action = "upload_group_file" if gid else "upload_private_file"
            result = await adapter.request(action, **target, file=data, name=name, timeout=45)
        except ActionError as e:
            logger.warning("[白饭·画图] 文件上传异常，类型 %s", type(e).__name__)
            return False if e.code in ("unavailable", "unsupported", "paused", "failed") else None
        return self._send_status(result, upload=True)

    @staticmethod
    def why(e: Exception) -> str:
        """从 NapCat 的报错里摘出最要紧的那句。"""
        text = str(e)
        m = re.search(r'errMsg\W+([^"\\\n]+)', text)
        if m and m.group(1).strip().lower() in {"rich media transfer failed", "image too large", "file too large"}:
            return m.group(1).strip()
        if isinstance(e, TimeoutError) or re.search(r"timed?\s*out|超时", text, re.I):
            return "超时，没等到回执"
        return "未收到有效回执"

    def probe_images(self) -> list[tuple[str, str]]:
        """本地现做几张 QQ 肯定没见过的图，用来查"发图"这一步到底卡在哪。不花画图的钱。"""
        try:
            from PIL import Image as PILImage
        except ImportError:
            raise ValueError("缺少 Pillow，请安装后再试。") from None

        made = []
        for label, side in (("小图", 200), ("中图", 560), ("大图", 1100)):
            # 满屏随机噪点：压不小，体积主要由边长决定
            im = PILImage.frombytes("RGB", (side, side), os.urandom(side * side * 3))
            path = self.out_dir / f"probe_{side}_{int(time.time() * 1000)}.jpg"
            im.save(path, "JPEG", quality=85)
            made.append((label, str(path)))
        # 边长很大但体积很小的一张（随机颜色的渐变），用来分清是"尺寸"还是"体积"的问题
        r, g, b = os.urandom(3)
        im = PILImage.new("RGB", (2, 2))
        im.putdata([(0, 0, b), (r, 0, b), (0, g, b), (r, g, b)])
        im = im.resize((2048, 2048), PILImage.Resampling.BILINEAR)
        path = self.out_dir / f"probe_flat_{int(time.time() * 1000)}.jpg"
        im.save(path, "JPEG", quality=85)
        made.append(("边长 2048 但体积很小的图", str(path)))
        return made

    @staticmethod
    def image_comp(where: str):
        if where.startswith(("http://", "https://")):
            raise ValueError("只能发送已核验的本地图片")
        return Comp.Image.fromFileSystem(where)
