"""可选图文发布客户端。协议见 IMAGE_BRIDGE.md。读取设置时不联网。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
from dataclasses import dataclass, field

from ...core.identity import QQ_NUMBER
from ..media import _url, model_session
from ..paint.provider import MIB, check
from .core.qzone import RIGHTS, QzoneError, Unconfirmed, post_id

PROTOCOL = "baifan.qzone.images/1"
_LIMIT = 24 * MIB


@dataclass(frozen=True)
class Bridge:
    url: str = field(repr=False)
    token: str = field(repr=False)

    @classmethod
    def configured(cls):
        url = os.getenv("BAIFAN_QZONE_BRIDGE_URL", "").strip()
        token = os.getenv("BAIFAN_QZONE_BRIDGE_TOKEN", "").strip()
        try:
            endpoint = _url(url, admin=True)
            if endpoint.scheme != "https" and endpoint.raw_host not in ("127.0.0.1", "::1"):
                return None
        except (ValueError, TypeError, UnicodeError):
            return None
        if not re.fullmatch(r"[!-~]{1,2048}", token):
            return None
        return cls(url, token)

    async def request(self, payload, timeout, *, allowed=None):
        """不转发 QQ 登录凭据，不跟随跳转，不读取网关错误正文。"""
        headers = {"Authorization": "Bearer " + self.token, "Accept-Encoding": "identity"}
        # 图片编码可能超过 30 MiB，在线程内完成打包，避免阻塞聊天事件循环。
        body = await asyncio.to_thread(lambda: json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        if allowed is not None and not allowed():
            raise QzoneError("授权或账号已变化，图文未提交。")
        headers["Content-Type"] = "application/json"
        async with model_session(self.url, timeout) as session:
            async with session.post(self.url, data=body, headers=headers,
                                    allow_redirects=False, auto_decompress=False) as resp:
                if resp.status != 200 or resp.headers.get("Content-Encoding", "identity") != "identity":
                    raise ValueError("图文接口响应不可用。")
                raw = bytearray()
                async for part in resp.content.iter_chunked(4096):
                    raw.extend(part)
                    check(len(raw) <= 16384, "图文回执过长。")
                reply = json.loads(raw.decode("utf-8"))
                check(type(reply) is dict and all(reply.get(k) == payload[k] for k in
                      ("protocol", "account", "request_id", "action")), "图文回执不匹配。")
                return reply

    async def preflight(self, account, right, count, request_id):
        check(type(account) is str and QQ_NUMBER.fullmatch(account), "空间登录账号无效。")
        check(type(right) is int and right in RIGHTS.values() and 1 <= count <= 9, "请核对图片和可见范围。")
        try:
            reply = await self.request(dict(protocol=PROTOCOL, action="capabilities", request_id=request_id,
                                            account=account), 8)
        except Exception:
            raise ValueError("无法确认图文接口与当前账号匹配，已保留草稿。") from None
        rights = reply.get("rights")
        limit = reply.get("max_images")
        check(type(rights) is list and all(type(r) is int for r in rights) and right in rights
              and type(limit) is int and count <= limit and reply.get("idempotent") is True,
              "图文接口不支持此范围、张数或防重要求，未提交动态。")
        return min(9, limit)

    async def publish(self, account, right, request_id, text, images, allowed):
        payload = dict(protocol=PROTOCOL, action="publish", account=account, right=right,
                       request_id=request_id, text=text, images=images)
        try:
            reply = await self.request(payload, 45, allowed=allowed)
        except QzoneError:
            raise
        except Exception:
            raise Unconfirmed("图文结果未确认。") from None
        if reply.get("status") == "rejected" and reply.get("published") is False and "tid" not in reply:
            raise QzoneError("图文服务明确拒绝了本次发布。")
        tid = post_id(reply.get("tid"))
        if (reply.get("status") != "sent" or reply.get("published") is not True
                or reply.get("error") or reply.get("code", 0) not in (0, "0")
                or type(reply.get("right")) is not int or reply["right"] != right
                or type(reply.get("image_count")) is not int or reply["image_count"] != len(images)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", tid)):
            raise Unconfirmed("图文回执缺少可靠编号、张数或可见范围。")
        return tid


def encode_images(book, ids, digests):
    """仅使用用户标记可公开的画廊文件，移除元数据并限制单张、总量。"""
    from PIL import Image, ImageOps
    check(1 <= len(ids) <= 9 and len(ids) == len(digests), "请重新选择配图。")
    current = {r["id"]: r["digest"] for r in book.public_drafts(ids)}
    data = []
    total = 0
    for key, expected in zip(ids, digests):
        check(current.get(key) == expected, "公开配图已变更，请重新保存草稿。")
        path = book.path(key)
        check(path and not path.is_symlink() and path.stat().st_size <= 32 * MIB, "原图已失效或过大。")
        raw = path.read_bytes()
        check(hashlib.sha256(raw).hexdigest() == expected, "原图内容有变，请重新保存草稿。")
        with Image.open(io.BytesIO(raw)) as original:
            check(original.width * original.height <= 40000000 and not getattr(original, "is_animated", False),
                  "仅支持不超过 4000 万像素的静态配图。")
            im = ImageOps.exif_transpose(original)
            im.thumbnail((4096, 4096))
            if "A" in im.getbands() or "transparency" in im.info:
                rgba = im.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, "white")
                canvas.paste(rgba, mask=rgba.getchannel("A"))
            else:
                canvas = im.convert("RGB")
            buf = io.BytesIO()
            canvas.info.clear()
            canvas.save(buf, "JPEG", quality=94)
            size = buf.tell()
            total += size
            check(size <= 8 * MIB and total <= _LIMIT, "配图过大，请减少图片或缩小尺寸。")
            data.append(dict(mime="image/jpeg", data=base64.b64encode(buf.getbuffer()).decode("ascii")))
    return data
