"""白饭·画图：让机器人画图、改图，也能按她当天的日程画她自己的生活照。

内置模块，支持方舟和 OpenAI 兼容图片生成接口。
聊天模块开着日常生活时，画她自己会带上她此刻在哪、在做什么；关闭后也能正常画图。

注意：这个文件不要加 `from __future__ import annotations`，
AstrBot 靠读取函数签名里的真实类型来解析指令参数。
"""

import asyncio
import base64
import io
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

from ..media import decodes, fetch_bytes
from .core import ark, scene, selfie as selfie_prompt
from ...runtime import configure_tool

from ...access import is_admin, module_data_dir
from ...core import zone
from ...core.platform_adapter import event_adapter, is_onebot

from .delivery import PaintDelivery
from .generation import CHAT_PLUGIN, DEFAULT_MODEL, PaintGeneration
from .jobs import PaintOrders
# 旧调用方使用 main.POV / main.is_selfie 等模块级入口。
from .portrait import POV, SELFIE, current_text, is_selfie, requested_selfie, self_prompt

try:
    from astrbot.core.star.filter.command import GreedyStr
except Exception:  # pragma: no cover
    GreedyStr = str

PLUGIN_NAME = "astrbot_plugin_baifan_paint"
TOOL_NAME = "draw_picture"
TEST_PROMPT = "一只橘白色的小猫趴在木地板上晒太阳，暖色调，随手拍"
DEFAULT_STYLE = "手机随手拍的生活照，自然光，不摆拍，画面里不要出现文字"
AVATAR_URL = "https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640"
MAX_REF_BYTES = 8 * 1024 * 1024
SEND_FAIL = "图画好了，但是发不出去，试过缩小重发也不行。这张不算你的额度，稍后再试试。"
MINE_CANCELLED = "对方自己取消了这张图"
NO_IMAGE = "这张图我没拿到，没有画，也没扣额度。请把图重新发一次，或引用原图再发。"
SEND_UNKNOWN = "图画好了，但 QQ 没有确认是否送达。为避免重复发送，已停止补发，请先查看聊天记录。这张算在你今天的画图额度里。"

HELP_TEXT = """🎨 白饭·画图
/画 描述　画一张图，比如：/画 一只在书堆上睡觉的橘猫
/画 ⟨白饭⟩自拍　只画我自己，不带日程（写「/画 你自己」也行）。可追加本次画风，如 /画 ⟨白饭⟩自拍 写实
/改图 描述　引用一张图（或 @ 某人用他的头像）再发，按描述改
/取消画图　不想要正在画的那张了
/画图额度　看今天还能画几张
也可以直接跟⟨她⟩说「画一只猫」「看看你晚饭」，⟨她⟩自己会画
管理员：/取消画图 @某人 或 QQ号　/画图测试（检查接口通不通）　/发图测试（检查图发不发得出去，不花钱）　/设形象（引用一张图，作为⟨她⟩自己的长相参考；/设形象 上一张 用⟨她⟩刚画的那张；/设形象 清除）　/画图记录（私聊查看提示词）
/画图记录 补发 [编号]　管理员在原会话核对记录后再次确认，仅发送已保存原图"""


def is_complete(data: bytes) -> bool:
    """这张图是不是下载完整了（看文件结尾对不对）。只下到一半的图 QQ 不收，也没法处理。"""
    if data.startswith(b"\x89PNG"):
        return b"IEND" in data[-16:]
    if data.startswith(b"\xff\xd8"):
        return b"\xff\xd9" in data[-64:]
    if data.startswith(b"GIF8"):
        return data.rstrip(b"\x00")[-1:] == b";"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return int.from_bytes(data[4:8], "little") + 8 <= len(data)
    return False


def sniff_mime(head: bytes) -> str:
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


class BaifanPaint(PaintOrders, PaintGeneration, PaintDelivery):
    def __init__(self, context: Context, config: dict | None = None):
        self.context = context
        self.config = config if config is not None else {}
        self.data_dir = self._data_dir()
        self.out_dir = self.data_dir / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.state = self._load_state()
        self.busy: set[str] = set()
        self._quota_lock = threading.RLock()
        self._reserved: dict[str, str] = {}  # 用户 -> 接单日期，只在请求存活期间占位
        self.post = ark.http_post  # 测试时换成假的
        self._closed = False
        self._inflight = set()
        self._confirmations = {}
        self._ordered = {}
        self._work = {}  # 用户 -> 这一单走到哪了，取消画图用
        # 下载参考图前先占群名额，账本接单后交由数据库计数。
        self._group_holds = {}
        self._admin_holds = set()
        self._pending_delivery = {}
        self._recent_orders = OrderedDict()
        from .studio import Studio
        self.studio = Studio(self)

    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------

    @staticmethod
    def _data_dir() -> Path:
        return module_data_dir(PLUGIN_NAME)

    def c(self, section: str, key: str, default):
        try:
            value = (self.config.get(section) or {}).get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def ci(self, section: str, key: str, default: int) -> int:
        try:
            return int(self.c(section, key, default))
        except (TypeError, ValueError):
            return default

    def _load_state(self) -> dict:
        state = {"day": "", "users": {}, "total": 0, "generated": 0}
        try:
            state.update(json.loads(self.state_path.read_text(encoding="utf-8")))
        except Exception:
            pass
        # 旧档没有会话归属，不从它恢复提示词、私图或过期的临时地址。
        if not isinstance(state.get("last"), dict) or not state["last"].get("id"):
            state.pop("last", None)
        return state

    def _save_state(self) -> None:
        try:
            from .provider import store
            store(self.state_path, self.state)
        except Exception as e:
            logger.warning("[白饭·画图] 保存状态失败，类型 %s", type(e).__name__)

    def now(self) -> datetime:
        return datetime.now(timezone(timedelta(hours=zone.hours())))

    async def initialize(self):
        configure_tool(self.context, TOOL_NAME, self.c("basic", "tool_enabled", True))

    async def terminate(self):
        self._closed = True
        self._confirmations.clear()
        tasks = tuple(t for t in self._inflight if t is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.studio.close()

    @staticmethod
    def _identity(event):
        return (str(event.get_sender_id() or ""), str(event.get_group_id() or ""))

    def _allowed(self, event) -> bool:
        try:
            uid, gid = self._identity(event)
            return bool(not self._closed and uid and bool(gid) != bool(event.is_private_chat())
                        and self.studio.allow_qq(event))
        except Exception:
            return False

    @staticmethod
    def is_admin(event) -> bool:
        return is_admin(event)

    # ------------------------------------------------------------------
    # 取图、存图
    # ------------------------------------------------------------------

    async def _download(self, url: str, limit: int = MAX_REF_BYTES, result_endpoint=None) -> bytes:
        return await fetch_bytes(url, limit, result_endpoint=result_endpoint)

    async def download_image(self, url: str, limit: int = MAX_REF_BYTES, *, result_endpoint=None) -> bytes:
        """下载一张图并确认它是完整的；不完整就再下一次，还不行就报错。"""
        data = b""
        for _ in range(2):
            data = await self._download(url, limit, result_endpoint)
            if await asyncio.to_thread(decodes, data):
                return data
        raise RuntimeError(f"图片没下载完整（只拿到 {len(data)} 字节）")

    async def _reference(self, source):
        """先在本地核实图片。远程模型不直接获取 QQ 链接。"""
        try:
            if source.startswith(("http://", "https://")):
                data = await self.download_image(source)
            else:
                from .wardrobe_media import read_image
                data = await asyncio.to_thread(read_image, Path(source))
                if not await asyncio.to_thread(decodes, data):
                    return None
            mime = sniff_mime(data[:16])
            if mime and len(data) <= MAX_REF_BYTES:
                return mime, data
        except Exception as exc:
            logger.debug("[白饭·画图] 参考图读取失败，类型 %s", type(exc).__name__)
        return None

    async def as_input(self, source: str) -> str:
        ref = await self._reference(source)
        if not ref:
            return ""
        mime, data = ref
        return await asyncio.to_thread(lambda: f"data:{mime};base64,{base64.b64encode(data).decode()}")

    async def _prepare_inputs(self, sources, engine):
        from .provider import checked_image, MAX_FILE
        used, inputs = 0, []
        for source in sources:
            ref = await self._reference(source)
            if not ref:
                raise ark.ArkError("param", "参考图读取失败，已停止生成")
            mime, data = ref
            used += len(data)
            if used > MAX_FILE:
                raise ark.ArkError("param", "参考图合计不能超过 32 MB，已停止生成")
            if engine == "openai":
                try:
                    inputs.append(await asyncio.to_thread(checked_image, data))
                except (ValueError, OSError):
                    raise ark.ArkError("param", "参考图解析失败，未发送") from None
            else:
                encoded = await asyncio.to_thread(base64.b64encode, data)
                inputs.append(f"data:{mime};base64,{encoded.decode()}")
        return inputs

    @staticmethod
    def _image_source(comp) -> str:
        """消息里一张图的来处：网址，或宿主已存到本机的那份。认不出来返回空。

        AstrBot 4.30 会先把图下载好，再把 url、file、path 都改成本机路径。本机文件只认它临时目录里的。
        这里只看图片组件，文字里写的路径到不了这一步。"""
        source = str(getattr(comp, "url", "") or getattr(comp, "file", "") or "")
        if source.startswith(("http://", "https://")):
            return source
        if not source or len(source) > 4096 or source.startswith(("base64:", "data:")):
            return ""
        try:
            if source.startswith("file:"):
                from astrbot.core.utils.media_utils import file_uri_to_path
                source = file_uri_to_path(source)
            path = Path(source)
            if not path.is_absolute() or path.is_symlink() or not path.is_file():
                return ""
            real = path.resolve()
            from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
            if real.is_relative_to(Path(get_astrbot_temp_path()).resolve()):
                return str(real)
        except (ImportError, OSError, ValueError, RuntimeError):
            pass
        return ""

    def _pointed(self, event) -> tuple[list[str], list[str], bool]:
        """这条消息带的或引用的图、@ 到的人的头像、有没有哪张图明明在却读不到。"""
        found: list[str] = []
        ats: list[str] = []
        lost = False
        self_id = str(event.get_self_id() or "")
        try:
            comps = list(event.get_messages() or [])
        except Exception:
            comps = []
        for comp in comps:
            if isinstance(comp, Comp.At):
                qq = str(getattr(comp, "qq", "") or "")
                if is_onebot(event) and qq.isdigit() and qq != self_id:
                    ats.append(AVATAR_URL.format(qq=qq))
                continue
            for image in (getattr(comp, "chain", None) or []) if isinstance(comp, Comp.Reply) else [comp]:
                if isinstance(image, Comp.Image):
                    source = self._image_source(image)
                    lost = lost or not source
                    if source:
                        found.append(source)
        return found, ats, lost

    def refs(self, event) -> list[str]:
        """这条消息指向哪些参考图：引用的图、自己带的图，都没有再看 @ 了谁（用头像）。"""
        found, ats, lost = self._pointed(event)
        # 发了图却读不到时，不能拿 @ 的人的头像顶替，那样改错了还照样花钱。
        return found or ([] if lost else ats)

    async def quoted_images(self, event) -> list[str]:
        """引用的那条消息里的图。AstrBot 没带过来时（常见于引用她自己发的图），拿消息号去问 QQ 要原消息。"""
        try:
            comps = list(event.get_messages() or [])
        except Exception:
            comps = []
        reply = next((c for c in comps if isinstance(c, Comp.Reply)), None)
        return await event_adapter(self, event).quoted_images(event, reply) if reply else []

    async def refs_deep(self, event) -> list[str]:
        """和 refs 一样，但消息里没有现成的图时，会再去查一次被引用的那条消息。"""
        sources = self.refs(event)
        if any("qlogo.cn" not in s for s in sources):
            return sources
        return await self.quoted_images(event) or sources

    def look_path(self) -> Path | None:
        for path in sorted(self.data_dir.glob("look.*")):
            if path.suffix.lower() in {".png", ".webp", ".gif", ".jpeg", ".jpg"} and not path.is_symlink():
                return path
        return None

    async def keep(self, url: str) -> str:
        """把画好的图存到本地再发（接口给的地址有时效）。存不下来就停止投递。"""
        try:
            if url.startswith("base64://"):
                data = await asyncio.to_thread(base64.b64decode, url[len("base64://"):], validate=True)
                if len(data) > 30 * 1024 * 1024 or not await asyncio.to_thread(decodes, data):
                    raise ValueError("图片数据不完整或过大")
            else:
                from .provider import endpoint
                data = await self.download_image(url, 30 * 1024 * 1024, result_endpoint=endpoint(self))
            ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(
                sniff_mime(data[:16]), ".jpg"
            )
            path = self.out_dir / f"{time.time_ns()}_{secrets.token_hex(5)}{ext}"
            await asyncio.to_thread(path.write_bytes, data)
            return str(path)
        except Exception as e:
            logger.warning("[白饭·画图] 结果无法保存到本地，类型 %s", type(e).__name__)
            return ""

    def shrink(self, where: str, max_side: int, quality: int) -> str:
        """发之前把图压小：转成 JPEG，长边不超过 max_side。

        模型给的 2K 图是好几兆的 PNG，NapCat 上传这么大的图容易超时发不出去。
        原图留着不动；压不了（比如不是本地文件）就原样返回。
        """
        if where.startswith(("http://", "https://")):
            return where
        try:
            from PIL import Image as PILImage

            src = Path(where)
            if not src.exists():
                return where
            if src.is_symlink() or not src.is_file():
                return ""
            with src.open("rb") as f:
                raw = f.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024 or not decodes(raw):
                return ""
            with PILImage.open(io.BytesIO(raw)) as im:
                if im.mode in ("RGBA", "LA", "P"):
                    rgba = im.convert("RGBA")
                    canvas = PILImage.new("RGB", rgba.size, (255, 255, 255))
                    canvas.paste(rgba, mask=rgba.split()[-1])
                    im2 = canvas
                else:
                    im2 = im.convert("RGB")
                if max(im2.size) > max_side:
                    im2.thumbnail((max_side, max_side), PILImage.LANCZOS)
                out = src.with_name(f"{src.stem}_{max_side}.jpg")
                im2.save(out, "JPEG", quality=quality, optimize=True)
            return str(out)
        except ImportError:
            logger.warning("[白饭·画图] 缺少 Pillow，请安装后再试。")
            return ""
        except Exception as e:
            logger.debug("[白饭·画图] 图片压缩失败，类型 %s", type(e).__name__)
            return where

    def _tidy(self) -> None:
        """本地只留最近的 60 个文件（原图和压过的各算一个）。"""
        try:
            for old in sorted(self.out_dir.iterdir(), key=lambda p: p.stat().st_mtime)[:-60]:
                old.unlink(missing_ok=True)
        except Exception:
            pass

    @staticmethod
    def plain_hint(text: str) -> str:
        """群友没有账单可查，「请核对账单」换成找管理员。"""
        return re.sub(r"请先?(?:核对|查|检查)(?:服务商的?账单|服务商记录|账单|生成记录|画廊和账单)", "请找管理员看一下", text)

    @staticmethod
    def fail_text(e: ark.ArkError, detail: bool = False) -> str:
        hint = e.hint if detail else BaifanPaint.plain_hint(e.hint)
        text = ("" if e.kind == "unknown" else "没画出来：") + hint.rstrip("。") + "。"
        code = BaifanPaint._raw_code(e)
        if detail and code and not e.hint.startswith(code):
            text += f"\n接口原话：{code}"
        return text

    # ------------------------------------------------------------------
    # 指令
    # ------------------------------------------------------------------

    async def cmd_help(self, event: AstrMessageEvent):
        """画图插件的指令列表"""
        yield event.plain_result(HELP_TEXT)

    async def cmd_draw(self, event: AstrMessageEvent, prompt: GreedyStr):
        """画一张图。/画 一只在书堆上睡觉的橘猫"""
        prompt = str(prompt or "").strip()
        if not prompt:
            yield event.plain_result("要画什么？比如：/画 一只在书堆上睡觉的橘猫")
            return
        with self._reserve(event) as reason:
            if not reason:
                async with aclosing(self._told(event, "在画了，等一下。", prompt, [])) as told:
                    async for result in told:
                        yield result
        if reason:
            yield event.plain_result(reason)

    async def _told(self, event, words: str, prompt: str, sources: list[str]):
        """各项检查都过了才说「在画了」，画不了的只回原因。说完这句再请求接口，图不会跑到前面。"""
        event.should_call_llm(True)  # 取消、撤回时这里什么都不回，别让 AstrBot 再拿这句去问模型
        ready, told = asyncio.Event(), asyncio.Event()

        async def before():
            ready.set()
            await told.wait()

        job = asyncio.create_task(self._draw_and_send(
            event, prompt, sources, before if self.c("basic", "ack", True) else None))
        flag = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait({job, flag}, return_when=asyncio.FIRST_COMPLETED)
            if ready.is_set() and not job.done():
                yield event.plain_result(words)
            told.set()
            reason = await job
        finally:
            flag.cancel()
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        if reason:
            yield event.plain_result(reason)

    async def cmd_cancel(self, event: AstrMessageEvent, target: GreedyStr = ""):
        """取消正在画的图。自己的谁都能取消，别人的只有管理员能取消。"""
        if not self._allowed(event):
            yield event.plain_result("当前会话暂时不能使用画图，请检查连接和名单。")
            return
        mine, gid = self._identity(event)
        self_id = str(event.get_self_id() or "")
        at = [str(c.qq) for c in event.get_messages() or [] if isinstance(c, Comp.At) and str(c.qq) not in (self_id, "all")]
        named = (at + re.findall(r"[0-9]{5,}", str(target or "")) + [mine])[0]
        if named != mine and not self.is_admin(event):
            yield event.plain_result("只能取消你自己的，别人的要管理员来。")
            return
        if named == mine and mine not in self._work and self.is_admin(event):
            # 管理员没写是谁：本会话只有一张在画就是它，有几张就列出来。别处的不在这里提。
            here = [u for u, order in self._ordered.items()
                    if order[1][1] == gid and (gid or u == mine)]
            if len(here) > 1:
                yield event.plain_result("有几张在画，要取消谁的？\n" + "\n".join(f"/取消画图 {u}" for u in here[:10]))
                return
            named = here[0] if here else mine
        yield event.plain_result(await self.cancel_order(
            named, MINE_CANCELLED if named == mine else "这张图被管理员取消了"))

    async def cmd_edit(self, event: AstrMessageEvent, prompt: GreedyStr):
        """按描述改一张图。先引用一张图（或 @ 某人用他的头像）再发 /改图 描述"""
        prompt = str(prompt or "").strip()
        usage = "先引用一张图，或者 @ 一个人用他的头像，再发：/改图 换成水墨风"
        if not prompt:
            yield event.plain_result(usage)
            return
        with self._reserve(event) as reason:
            if not reason:
                sources = await self.refs_deep(event)
                if not sources:
                    reason = NO_IMAGE if self._pointed(event)[2] else usage
                else:
                    async with aclosing(self._told(event, "在改了，等一下。", prompt, sources)) as told:
                        async for result in told:
                            yield result
        if reason:
            yield event.plain_result(reason)

    async def _draw_and_send(self, event, prompt: str, sources: list[str], before=None) -> str:
        """已预留额度的画图和改图指令共用，返回空字符串表示成功。"""
        try:
            where, rid = await self.paint(event, prompt, sources, before=before)
        except ark.ArkError as e:
            if e.kind == "cancelled":
                return self._cancel_note(e)
            logger.warning("[白饭·画图] 生成未完成，类型 %s %s", e.kind, self._raw_code(e))
            if self._withdrawn(event):
                return ""
            return self.fail_text(e, self.is_admin(event))
        sent = await self.deliver(event, where, rid)
        if self._withdrawn(event):
            return ""
        if sent is None:
            return SEND_UNKNOWN
        return "" if sent else SEND_FAIL

    @staticmethod
    def _cancel_note(e) -> str:
        """自己取消的，/取消画图 已经回过话，不再说第二遍。"""
        return "" if e.hint == MINE_CANCELLED else e.hint + "。"

    async def cmd_quota(self, event: AstrMessageEvent):
        """看今天还能画几张"""
        mine, total = self.quota_left(*self._identity(event))
        used, generated = self.studio.book.today_counts()
        if self.is_admin(event):
            text = f"你是管理员，原有额度不限张数，仍受工作室预算和限额约束。今天大家一共画了 {used} 张。"
        else:
            text = f"你今天还能画 {min(mine, total)} 张，全体还剩 {total} 张。"
        stats = self.studio.book.stats()
        cap = self.studio.book.settings()["max_requests"]
        left = max(0, cap - stats["requests"] - stats["waiting_requests"])
        paused = "你因连续失败已暂停到明天。" if self.studio.book.paused_count(self._identity(event)[0]) else ""
        yield event.plain_result(f"{text}今天全体实际生成次数：{generated}。全体可再请求 {left} 次。{paused}")

    async def cmd_test(self, event: AstrMessageEvent):
        """检查画图接口通不通（管理员）"""
        if not self.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        with self._reserve(event) as reason:
            if not reason:
                yield event.plain_result(f"用模型 {self._redact(self.studio.model)} 试画一张，稍等……")
                started = time.time()
                try:
                    where, rid = await self.paint(event, TEST_PROMPT, [], test=True)
                except ark.ArkError as e:
                    code = self._raw_code(e)
                    reason = f"❌ {e.hint}" + (f"\n接口原话：{code}" if code and not e.hint.startswith(code) else "")
                    if e.kind == "cancelled":
                        reason = self._cancel_note(e)
                else:
                    yield event.plain_result(f"✅ 接口通了，出图用时 {time.time() - started:.0f} 秒。")
                    sent = await self.deliver(event, where, rid)
                    if sent is None:
                        reason = "⚠️ " + SEND_UNKNOWN
                    elif not sent:
                        reason = "❌ 但是图发不到 QQ（试过缩小重发）。"
                        if self.studio.owner is not None and self._allowed(event):
                            reason += f"可前往画廊核对，编号 {rid}。"
                        elif self.studio.owner is None and not where.startswith(("http://", "https://")):
                            # 旧版独立运行没有管理面板，保留管理员的本机排错入口。
                            reason += f"原图在服务器上：{where}"
        if reason:
            yield event.plain_result(reason)

    async def cmd_probe(self, event: AstrMessageEvent):
        """查发图这一步卡在哪：本地现做几张全新的图依次发出来，不调画图接口、不花钱（管理员）"""
        if not self.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        try:
            images = await asyncio.to_thread(self.probe_images)
        except ValueError:
            yield event.plain_result("无法制作测试图，请检查 Pillow 是否已正确安装。")
            return
        except Exception:
            yield event.plain_result("测试图做不出来，请检查图片处理组件。")
            return
        lines = ["发图测试（全是本地现做的新图，QQ 没见过）："]
        middle_unknown = False
        for label, path in images:
            size = Path(path).stat().st_size
            kb = f"{size / 1024:.0f}KB" if size < 1024 * 1024 else f"{size / 1024 / 1024:.1f}MB"
            started = time.time()
            sent, reason = await self._send_image(event, path)
            if sent:
                lines.append(f"✅ {label}（{kb}）发出去了，{time.time() - started:.1f} 秒")
            else:
                desc = "送达不明" if sent is None else "失败"
                lines.append(f"❌ {label}（{kb}）{desc}，{time.time() - started:.1f} 秒：{reason}")
                if sent is None and path == images[1][1]:
                    middle_unknown = True
        if middle_unknown:
            lines.append("❌ 中图送达不明，为避免重复发送，跳过文件测试")
        else:
            ok_file = await self.send_as_file(event, images[1][1])
            if ok_file is None:
                lines.append("❌ 把中图当成文件发，送达不明，请先查看聊天记录")
            else:
                lines.append(("✅" if ok_file else "❌") + " 把中图当成文件发" + ("成功" if ok_file else "也失败"))
        self._tidy()
        yield event.plain_result("\n".join(lines))

    async def cmd_look(self, event: AstrMessageEvent, action: str = ""):
        """管理员在当前会话设置形象。私聊参考图仅限原私聊，群聊图片仅限原群。"""
        if not self.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if not self._allowed(event):
            yield event.plain_result("当前连接或会话无法使用画图。")
            return
        uid, gid = self._identity(event)
        action = action.strip()
        origin = ""
        try:
            if action == "清除":
                self.studio.wardrobe.set_legacy(None, uid, gid)
                yield event.plain_result("长相参考图清掉了。")
                return
            if action in ("上一张", "上张", "刚才那张"):
                last = self.last_picture(event)
                if last is None:
                    yield event.plain_result("找不到当前会话的上一张原图。请把图和 /设形象 一起发。")
                    return
                if last.stat().st_size > MAX_REF_BYTES:
                    yield event.plain_result("这张图太大，请缩小到 8 MB 以内再上传。")
                    return
                data = await asyncio.to_thread(last.read_bytes)
                origin = last.stem
            else:
                sources = [s for s in await self.refs_deep(event) if "qlogo.cn" not in s]
                if not sources:
                    yield event.plain_result(
                        "没拿到图。引用一张图再发 /设形象，或者把图和指令一起发；想用⟨她⟩刚画的那张就发：/设形象 上一张"
                    )
                    return
                try:
                    if sources[0].startswith(("http://", "https://")):
                        data = await self.download_image(sources[0])
                    else:
                        from .wardrobe_media import read_image
                        data = await asyncio.to_thread(read_image, Path(sources[0]))
                except Exception:
                    yield event.plain_result("这张图取不下来，请换一张完整图片。")
                    return
            if (len(data) > MAX_REF_BYTES or not sniff_mime(data[:16]) or not is_complete(data)
                    or not await asyncio.to_thread(decodes, data)):
                yield event.plain_result("请提供 8 MB 以内的完整图片。")
                return
            if (not self._allowed(event) or not self.is_admin(event)
                    or self._identity(event) != (uid, gid)):
                yield event.plain_result("会话或权限已变动，请重新确认。")
                return
            self.studio.wardrobe.set_legacy(data, uid, gid, origin=origin)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        except OSError:
            yield event.plain_result("读写形象图失败，请管理员检查存储空间。")
            return
        yield event.plain_result("好，以后在这个会话画⟨她⟩自己就照这张的样子来。")

    async def _resend(self, event, action: str) -> str:
        """管理员在原会话核对一次，再用短时单次码确认。只重用本地归档。"""
        if not self._allowed(event) or not self.is_admin(event):
            return "当前会话暂时无法补发。"
        uid, gid = self._identity(event)
        target = (str(event.unified_msg_origin), str(event.get_self_id()), uid, gid)
        now = time.monotonic()
        for key, (_, _, deadline) in tuple(self._confirmations.items()):
            if deadline <= now:
                self._confirmations.pop(key, None)
        args = action.split()
        confirm = args[0] == "确认补发"
        if confirm:
            entry = self._confirmations.pop(target, None)
            if (len(args) != 2 or not entry or not re.fullmatch("[0-9a-f]{8}", args[1])
                    or not secrets.compare_digest(entry[0], args[1])):
                return "确认码无效或已过期，请重新核对原会话。"
            rid = entry[1]
        elif args[0] == "补发" and len(args) <= 2:
            rid = args[1] if len(args) == 2 else (self.state.get("last") or {}).get("id")
        else:
            return "用法：/画图记录 补发 [编号]。请先核对是否已经收到。"
        item = self._record(rid)
        if (not self._same_session(event, item) or item["delivery"] not in ("none", "unknown", "rejected")
                or not item["has_file"]):
            return "当前会话找不到可补发的记录。已确认送达、投递中或没有原图的记录不可补发。"
        original = self.studio.book.path(rid)
        if original is None:
            return "原图已不可用，无法补发。"
        if not confirm:
            token = secrets.token_hex(4)
            if len(self._confirmations) >= 100:
                self._confirmations.pop(next(iter(self._confirmations)), None)
            self._confirmations[target] = (token, rid, now+120)
            return (f"待补发编号 {rid}，仅在当前会话发送原图一次，不会重新生成。"
                    "请先检查聊天记录，避免重复。确认送达后会记入原申请人的画图张数。"
                    f"确认要补发，请在两分钟内发送：\n/画图记录 确认补发 {token}")
        # 其他管理员可能也已拿到验证码。一次尝试后须重新查看结果，不能沿用旧码。
        for actor, (_, current, _) in tuple(self._confirmations.items()):
            if current == rid:
                self._confirmations.pop(actor, None)
        owner = item["uid"]
        with self._quota_lock:
            if owner in self.busy:
                return "原申请人还有画图任务在进行，请稍后再核对。"
            self.busy.add(owner)
            self._reserved[owner] = item["day"]
        try:
            sent = await self.deliver(event, str(original), rid, resend=True)
        finally:
            with self._quota_lock:
                self._reserved.pop(owner, None)
                self.busy.discard(owner)
        if sent is None:
            return "QQ 未确认补发结果，请先查看聊天记录。已停止补发。"
        return "已补发原图，没有重新生成。" if sent else "原图未能送达，已停止补发。"

    async def cmd_last(self, event: AstrMessageEvent, action: GreedyStr = ""):
        """管理员私聊查看上次提示词。补发只能由原会话管理员二次确认。"""
        if not self.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if action and action.strip():
            yield event.plain_result(await self._resend(event, action.strip()))
            return
        if not event.is_private_chat():
            yield event.plain_result("这个指令请在私聊里用")
            return
        last = self.state.get("last") or {}
        item = self._record(last.get("id"))
        if item:
            # 原有群聊提示可由管理员私聊审阅，私聊内容必须同时匹配原申请人。
            prompt = item["final"] if item["scope"] == "group" or self._same_session(event, item) else ""
        else:
            # 仅兼容进程内的旧提示词接口。磁盘上没有归属的记录不再读入。
            prompt = self._redact(last["prompt"]) if set(last) == {"prompt"} else ""
        if not prompt:
            yield event.plain_result("还没有可查看的记录，等⟨她⟩在当前会话画过一张再看。")
            return
        kind = "画⟨她⟩自己的生活" if last.get("self") else "普通画图"
        if item and item["purpose"] == "selfie":
            kind = "自拍"
        if item and item["options"].get("style_label"):
            kind += "，画风 " + item["options"]["style_label"]
        refs = f"带了 {last.get('refs')} 张参考图" if last.get("refs") else "没带参考图"
        if item and "portrait_lock" in item["options"]:
            refs += "，专属形象已锁定" if item["options"]["portrait_lock"] else "，专属形象未锁定"
        yield event.plain_result(f"上一张（{last.get('time', '')}，{kind}，{refs}）的提示词：\n{prompt}")

    # ------------------------------------------------------------------
    # 她自己决定画
    # ------------------------------------------------------------------

    async def draw_picture(self, event: AstrMessageEvent, prompt: str, about_self: bool = False) -> str:
        """画一张图发到当前聊天里。只有对方明确要你画画、要看照片、要你发自拍或看看你那边的时候才用。

        Args:
            prompt(string): 自拍只写「自拍」，不要从日程、历史或上一张照片添加场景、活动、宠物、道具或穿着。对方要你的换装照也算自拍。刚发过自拍，对方说「真人风的」表示要一张写实自拍。本次明确指定的服装、取景、背景和画风由工具从原句提取。明确要画生活场景或其他内容时才写相应描述
            about_self(boolean): 对方想看你本人、你的自拍或你的日常时填 true。仅拍身边的物品、晚饭、宠物时描述画面主体，不写自拍。普通创作、其他人的照片填 false
        """
        if not self.c("basic", "tool_enabled", True):
            return "画图功能没有开启。"
        prompt = str(prompt or "").strip()
        if not prompt:
            return "没说要画什么，没画。"
        with self._reserve(event) as reason:
            if reason:
                return f"没画：{reason}（把这个意思用你自己的话告诉对方）"
            try:
                about_self = about_self is True or (isinstance(about_self, str) and about_self.lower() == "true")
                require_face = False
                if selfie_prompt.retry(current_text(event)):
                    state, require_face = self.studio.book.selfie_state(*self._identity(event))
                    if state == "absent":
                        return "没有找到本会话最近五分钟内可重试的自拍。请对方明确要画什么，不要自行重画。"
                    if state == "sent":
                        return "上一张自拍已经发出。请对方确认是要补发原图，还是再拍一张。不要自行重画。"
                    if state != "failed":
                        return ("上次自拍可能已扣费或仍在处理，"
                                + ("请先核对画廊和账单" if self.is_admin(event) else "让对方找管理员看一下") + "。不要再次调用画图。")
                    selfie = True
                elif selfie_prompt.realism_followup(current_text(event)):
                    if not self.studio.book.recent_selfie(*self._identity(event)):
                        return "没有可承接的近期自拍，请对方说清楚想画什么，未调用画图接口。"
                    selfie = True
                else:
                    selfie = requested_selfie(event, prompt, about_self) or self._repeat_selfie(event)
                sources = []
                if not about_self and not selfie:
                    # 明确改图才主动向 QQ 查询未展开的引用，不上传无关的引用内容。
                    needs_ref = re.search(
                        r"改图|修图|重绘这|这张图|这幅图|原图|参考图|引用[的图]|上[一面]张|上面那张|"
                        r"(?:这张|照片|图片|图里|图中).{0,12}(?:改|换|修|变|转|去掉|加上)",
                        current_text(event) + " " + prompt)
                    sources = await self.refs_deep(event) if needs_ref else self.refs(event)
                    if re.search(r"这张图|这幅图|原图|参考图|上[一面]张|上面那张", current_text(event)) and "头像" not in current_text(event):
                        # 说的是眼前那张图，@ 的人只是顺带提到，头像不能顶替。
                        sources = [s for s in sources if "qlogo.cn" not in s]
                    if (needs_ref or self._pointed(event)[2]) and not sources:
                        return "没拿到参考图，请对方重新发图或引用原图。未调用画图接口，不要改成无图生成。"
                where, rid = await self.paint(event, prompt, sources, about_self, selfie=selfie, require_face=require_face)
            except ark.ArkError as e:
                if e.kind == "cancelled":
                    return e.hint + "，没有画。简短回应就行，不要再次调用画图。"
                if not self.is_admin(event):
                    e.hint = self.plain_hint(e.hint)
                logger.warning("[白饭·画图] 工具生成未完成，类型 %s %s", e.kind, self._raw_code(e) or (e.hint[:8] if e.hint.startswith("HTTP ") else ""))
                if e.kind == "unknown":
                    return e.hint + "（请告诉对方，不要再次调用画图。）"
                code = self._raw_code(e)
                detail = f"（{code}）" if code and not e.hint.startswith(code) else ""
                return f"没画出来：{e.hint}{detail}（把这个意思用你自己的话告诉对方）"
            sent = await self.deliver(event, where, rid)
            if sent is None:
                return SEND_UNKNOWN + "（请告诉对方，不要再次调用画图。）"
            if not sent:
                return "图画好了，但是发到聊天里失败了（把这个意思用你自己的话告诉对方，别说会再发，也别让对方马上重试）。"
        if selfie:
            return "自拍已发送。简短回应即可，不要再画，不要编造画面细节、地点、日程、物品或宠物。"
        if about_self:
            return (
                f"照片已经发出去了，对方看得到。这是你用手机拍的照片，拍的是：{prompt}。"
                "别人问起照片里的东西就照这个说，这就是你拍的，别说是画的。"
                "接着像平时那样说一句就行，不用再把照片内容讲一遍。"
            )
        return f"图已经发出去了，对方看得到，画的是：{prompt}。接着像平时那样说一句就行，不用再把图里的内容讲一遍。"
