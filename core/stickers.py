"""表情包：看懂别人发的、从群里偷、自己发。

- 每张图用一个指纹（QQ 给的文件名）当身份，描述和分类只识别一次，之后直接查表。
- 识图要另配一个能看图的模型；没配的话偷来的表情没有分类，等人手动归类。
- 偷来的默认进"待审"，管理员通过了才会被拿出来用。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import random
import threading
import re
import time
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from astrbot.api import logger

from ..modules import media
from ..modules.media import fetch_bytes
from . import gallery
from .llm import ModelFailure
from .metering import split_scope
from .util import bigrams, md5_hex, parse_json_loose, relevance

DEFAULT_CATEGORIES = (
    "开心", "嘲讽", "无语", "生气", "委屈", "疑惑", "震惊", "摆烂", "得意", "赞同", "拒绝", "其他",
)  # fmt: skip

PICTURE_PROMPT = """这是 QQ 群里有人发的一张图片。用一两句中文客观说清画面里有什么，不超过 80 个字。
图里有文字就把关键的文字原样写出来。不要猜测图中真人的姓名或身份。只输出描述本身，不要加引号或前缀。"""
PICTURE_CHARS = 90
PICTURE_EDGE = 1024
PICTURE_BYTES = 8 * 1024 * 1024

VISION_PROMPT = """这是 QQ 群里有人发的一张图。请只输出 JSON：
{{"desc":"不超过15个字，说清画面和它想表达的意思","category":"从这些里选一个最贴切的：{cats}","ok":true或false}}
ok 填 false 的情况：它不是表情包（是照片、聊天截图、广告、二维码）；或者含色情、血腥内容；或者带着真人的姓名、电话等隐私。"""

# 没等它自己要表情时，按这句话的语气猜一个类别。从上往下，先对上的算数
MOOD_WORDS = (
    ("开心", r"哈哈|笑死|嘿嘿|好耶|开心|太好了|恭喜|真好"),
    ("生气", r"气死|烦死|闭嘴|生气|过分"),
    ("委屈", r"呜|委屈|凭什么|欺负|难过"),
    ("震惊", r"卧槽|我去|真的假的|离谱|居然|啊[？?]"),
    ("嘲讽", r"就这|可真行|不会吧|笑了"),
    ("无语", r"无语|服了|行吧|算了|懒得"),
    ("摆烂", r"摆烂|躺平|随便吧|不想动|累了|好困|困死"),
    ("得意", r"那当然|哼哼|也不看看|厉害吧"),
    ("拒绝", r"不要|不行|不去|别想|才不|免谈"),
    ("赞同", r"确实|对对|没错|有道理|好呀|嗯嗯"),
    ("疑惑", r"什么意思|怎么回事|为什么|[？?]$"),
)

_PLAIN_BRACKETS = str.maketrans("[]【】", "（）（）")
SAFE_KEY = re.compile(r"[^A-Za-z0-9._-]")
_FINGERPRINT = re.compile(r"[0-9A-Fa-f]{32}|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")  # QQ 自己起的文件名


def image_key(file: str, url: str) -> str:
    """给一张图算个稳定的身份。QQ 的文件名本身就是图片指纹，优先用它。"""
    file = str(file or "").strip()
    url = str(url or "")
    number = _picture_number(url)
    if file and not file.startswith(("http://", "https://", "base64://", "file://")):
        name = SAFE_KEY.sub("", file.replace("\\", "/").rsplit("/", 1)[-1])
        if 8 <= len(name) <= 64:
            # 「screenshot.png」这种名字谁都能有，光看它会把别人那张图的描述用到这张上
            path = url.split("?", 1)[0] if url.startswith(("http://", "https://")) else ""
            if not number and path and name.lower() not in path.lower():
                number = path  # 商城表情的文件名全都一样，只有网址不同
            if number and not _FINGERPRINT.search(name):
                return (name[:47] + "-" + md5_hex(number)[:16]).upper()
            return name.upper()
    base = (url or file).split("?", 1)[0]
    if number.upper() not in base.upper():
        base += number
    return md5_hex(base or str(time.time())).upper()


def _picture_number(url: str) -> str:
    """QQ 图片网址里认图用的编号。每次都变的签名（rkey）不看，没有编号时是空的。"""
    found = re.search(r"[?&]fileid=([\w%-]+)", url)
    if not found:
        found = _FINGERPRINT.search(url.split("?", 1)[0]) if url.startswith(("http://", "https://")) else None
        return found[0].upper() if found else ""
    number = found[1]
    try:
        raw = base64.urlsafe_b64decode(number + "=" * (-len(number) % 4))
        if raw[:2] == b"\x12\x14" and len(raw) >= 22:
            return raw[2:22].hex()  # 编号开头这 20 字节是图片内容的指纹，同一张图再发一次也一样
    except ValueError:
        pass
    return number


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


def decodes(data: bytes) -> bool:
    return media.decodes(data, sticker=True)


class _Recent(OrderedDict):
    """面板线程可清除条目，聊天线程同时读写，限制常驻的分类和描述。"""

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()

    def __setitem__(self, key, value):
        with self._lock:
            super().__setitem__(key, value)
            self.move_to_end(key)
            if len(self) > 4096:
                self.popitem(last=False)

    def get(self, key, default=None):
        with self._lock:
            if key in self:
                self.move_to_end(key)
            return super().get(key, default)

    def setdefault(self, key, default=None):
        with self._lock:
            if key not in self:
                self[key] = default
            return self.get(key)

    def pop(self, key, *args):
        with self._lock:
            return super().pop(key, *args)


def sniff_ext(head: bytes) -> str:
    if head.startswith(b"GIF8"):
        return ".gif"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return ""


class StickerLib:
    def __init__(self, db, data_dir: Path, llm, cfg, over_budget) -> None:
        """cfg(key, default) 读表情包那一节的配置；over_budget() 判断今天是否超预算。"""
        self.db = db
        self.dir = Path(data_dir) / "stickers"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.llm = llm
        self.cfg = cfg
        self.over_budget = over_budget
        self.cache: dict[str, tuple[bool, str]] = _Recent()
        self.cats: dict[str, str] = _Recent()  # 每张图的类别（开心、无语……），认过的才有
        self._gid = ContextVar("baifan_sticker_gid", default=None)
        self._loaded = False
        self._load_lock = asyncio.Lock()
        # 下载、识图和管理员操作按图片互斥；分桶避免长期持有所有图片的锁。
        self._locks = [asyncio.Lock() for _ in range(64)]
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=60)
        self._queued: set[str] = set()
        self._recog_times: deque = deque(maxlen=500)
        self._sources: dict[str, str] = _Recent()  # 重试时只借这张图自己的来源会话
        self._retry_vision_at = 0.0
        self._chat_fails = 0
        self._vision_route = None
        self._picture_tasks: set = set()
        self._picture_dead: set = set()  # 试过两次或不该识别的图，这次运行里不再排队

    # ---------- 配置 ----------

    def enabled(self) -> bool:
        return bool(self.cfg("enabled", True))

    def vision_id(self) -> str:
        return str(self.cfg("vision_provider_id", "") or "").strip()

    def can_see(self, umo: str = "") -> bool:
        """专用识图与借用聊天模型都要限流。切换线路后放行新模型。"""
        route = self.vision_id()
        if self._vision_route != route:
            self._vision_route = route
            self._retry_vision_at = 0.0
            self._chat_fails = 0
        if time.monotonic() < self._retry_vision_at:
            return False
        if self._chat_fails >= 3:
            self._chat_fails = 0
        return bool(route) or (bool(self.cfg("use_chat_model", True)) and bool(umo))

    def picture_ready(self) -> bool:
        """普通图片只交给单独指定的识图模型，不借用对话模型。"""
        return (bool(self.vision_id()) and bool(self.cfg("understand", True)) and self.can_see()
                and self._can_recognize() and not getattr(self, "restore_pending", False))

    def _recognition_result(self, route, good):
        if route != self._vision_route:
            return
        self._chat_fails = 0 if good else self._chat_fails + 1
        if self._chat_fails == 3:
            self._retry_vision_at = time.monotonic() + 1800
            logger.warning("[白饭] 连续 3 次无法识别表情，暂停识图 30 分钟，请核对识图模型。")

    def categories(self) -> tuple[str, ...]:
        cats = [str(c).strip() for c in (self.cfg("categories", []) or []) if str(c).strip()]
        return tuple(cats) or DEFAULT_CATEGORIES

    # ---------- 看懂别人发的 ----------

    async def load(self) -> None:
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            for r in await self.db.run(self.db.described_images):
                self.cache[r["key"]] = (bool(r["is_sticker"]), r["descr"])
                if r["category"]:
                    self.cats[r["key"]] = r["category"]

            self._loaded = True

    def display(self, key: str) -> str:
        """聊天记录里这张图该怎么写。"""
        is_sticker, descr = self.cache.get(key, (False, ""))
        if descr:
            return f"[表情:{descr}]" if is_sticker else f"[图片:{descr}]"
        return "[表情]" if is_sticker else "[图片]"

    def tag(self, key: str) -> str:
        """别人发来的这张图，给对话模型看时怎么写。

        表情包只写它大概的语气（[表情包:无语]），不写画面：表情包是个态度，不是让她看图说话的。
        给了画面她就会念（"这只小熊穿着围裙缩在角落"）。普通图片照旧带描述。"""
        is_sticker, _descr = self.cache.get(key, (False, ""))
        if not is_sticker:
            return self.display(key)
        cat = self.cats.get(key, "")
        return f"[表情包:{cat}]" if cat and cat != "其他" else "[表情包]"

    async def note_private(self, key: str, is_sticker: bool) -> None:
        """私聊只复用已知的公开分类或标注为表情包，不记录地址、次数或排队收录。"""
        if is_sticker:
            await self.load()
            self.cache.setdefault(key, (True, ""))

    async def note(self, key: str, url: str, is_sticker: bool, umo: str = "") -> None:
        """群里出现了一张图：记一笔，需要的话排队去识别或偷。"""
        await self.load()
        row = await self.db.run(self.db.see_image, key, url, is_sticker)
        if row["origin"] not in ("group", "manual") or row["status"] == "rejected":
            return
        self.cache[key] = (bool(row["is_sticker"]), row["descr"])
        if row["category"]:
            self.cats[key] = row["category"]
        if not self.enabled() or not row["is_sticker"]:
            return
        if umo and not row["descr"] and key not in self._queued:
            self._sources[key] = umo
        if any(self._wants(row, umo)):
            self._enqueue(key, umo)

    def _wants(self, row, umo="") -> tuple[bool, bool]:
        """(要不要识别, 要不要偷)"""
        if row["status"] == "rejected" or row["origin"] not in ("group", "manual"):
            return False, False
        describe = (
            bool(self.cfg("understand", True))
            and self.can_see(umo)
            and not row["descr"]
            and row["tried"] < 2
        )
        steal = (
            bool(self.cfg("steal", True))
            and row["status"] == "seen"
            and row["seen"] >= max(int(self.cfg("steal_min_seen", 2) or 1), 1)
        )
        return describe, steal

    def _enqueue(self, key: str, umo: str = "") -> bool:
        if key in self._queued:
            return False
        try:
            self.queue.put_nowait((key, umo))
            self._queued.add(key)
            return True
        except asyncio.QueueFull:
            return False

    async def purge_broken(self) -> int:
        """把库里下载不完整的坏表情清出去（旧版本下载大一点的图会被截断）。返回清了几张。

        清出去的只是文件，记录还在；以后群里再有人发同一张，会重新偷一份完整的。
        """

        def broken(row) -> bool:
            if row["origin"] == "unknown" or not row["path"]:
                return False
            try:
                data = Path(row["path"]).read_bytes()
            except OSError:
                return False  # 暂时读不到不能当成坏图。
            return not (is_complete(data) or decodes(data))

        def scan() -> list:
            return [
                row for status in ("approved", "pending")
                for row in self.db.list_images(status, 2000) if broken(row)
            ]

        def clean(row) -> int:
            # 扫描期间可能已删除或在同一路径换了好图。锁内复查，撤回成功才删文件。
            if not broken(row) or not self.db.retire_image(row, broken=True):
                return 0
            self._remove(Path(row["path"]))
            return 1

        count = 0
        for row in await self.db.run(scan):
            async with self._lock(row["key"]):
                count += await self.db.run(clean, row)
        if count:
            logger.info(f"[白饭] 清掉了 {count} 张下载不完整的坏表情，以后遇到会重新偷")
        return count

    async def backfill(self, limit: int = 20) -> int:
        """把以前没认出来的表情重新排队去认（比如之前没有能看图的模型）。返回排了几张。"""
        if not self.enabled() or not bool(self.cfg("understand", True)):
            return 0
        n = 0
        for row in await self.db.run(self.db.undescribed_stickers, limit):
            # 重启前的旧图没有来源，只有指定了独立识图模型才能补认。
            umo = self._sources.get(row["key"], "")
            if self.can_see(umo) and self._enqueue(row["key"], umo):
                n += 1
        return n

    # ---------- 后台处理 ----------

    async def worker(self) -> None:
        """一张一张处理排队的图，避免同时下载和识别一大堆。"""
        while True:
            key, umo = await self.queue.get()
            try:
                while getattr(self, "restore_pending", False):
                    await asyncio.sleep(.25)
                self._vault_busy = True
                await self._process(key, umo)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[白饭] 处理表情 {key[:12]} 出错：{e}")
            finally:
                self._vault_busy = False
                self._queued.discard(key)
                self.queue.task_done()

    def _lock(self, key):
        return self._locks[hash(key) % len(self._locks)]

    async def _process(self, key: str, umo: str = "") -> None:
        async with self._lock(key):
            await self._process_locked(key, umo)

    async def _process_locked(self, key: str, umo: str) -> None:
        row = await self.db.run(self.db.get_image, key)
        if row is None or row["status"] == "rejected" or row["origin"] == "unknown":
            return
        describe, steal = self._wants(row, umo)
        if steal:
            total = await self.db.run(gallery.count, self)
            if total >= max(int(self.cfg("max_count", 300) or 0), 0):
                steal = False
        # 识图额度用完或今天超预算时就先不识别，免得白下载一趟
        if describe:
            scope = split_scope(umo) if umo else ()
            describe = self._can_recognize() and not await self.over_budget(*scope)
        if not describe and not steal:
            return

        path = Path(row["path"]) if row["path"] else None
        if path is None or not path.exists():
            path = await self.download(row["url"], key)
            if path is None:
                await self.db.run(self.db.set_image, key, tried=row["tried"] + 1)
                return
            await self.db.run(self.db.set_image, key, path=str(path))

        descr, category = row["descr"], row["category"]
        vision_ok = bool(row["vision_ok"])
        ok = None
        if describe:
            result = await self.recognize(path, umo)
            if not isinstance(result, ModelFailure):
                await self.db.run(self.db.set_image, key, tried=row["tried"] + 1)
            if result:
                descr, category, ok = result
                # 识图与收录可能分两次进行。描述、分类都不能代替审核结论。
                vision_ok = ok is True
                await self.db.run(
                    self.db.set_image, key, descr=descr, category=category, vision_ok=int(vision_ok)
                )
                self.cache[key] = (True, descr)
                if category:
                    self.cats[key] = category

        if ok is False:
            # 识图模型认为不适合当表情包：不入库，文件也不留
            await self.db.run(self.db.set_image, key, status="rejected", path="")
            self._remove(path)
            return
        if steal:
            auto = bool(self.cfg("auto_approve", True))
            # 未选专用模型时，对话模型也须给出明确的审核结论。
            if auto and not vision_ok:
                auto = False
            status = "approved" if auto else "pending"
            if status == "approved" and not category:
                category = "其他"
                await self.db.run(self.db.set_image, key, category=category)
            status = await self.db.run(gallery.admit, self, key, status)
            if status in ("full", "rejected"):
                self._remove(path)
                return
            logger.info(f"[白饭] 偷到一张表情（{descr or '未识别'}），状态：{status}")
        elif ok and row["status"] == "pending" and row["origin"] == "group" and self.cfg("auto_approve", True):
            # 收的时候识图用不了（额度或预算用完），只好先放待审。现在认出来了，补上当时没走完的自动通过。
            if not (await self.db.run(gallery.layout, self))["inbox"]:
                await self.db.run(gallery.admit, self, key, "approved")
                logger.info(f"[白饭] 补认了一张表情（{descr}），已通过")
        elif row["status"] not in ("approved", "pending"):
            # 仅临时识图时清理；补识别不能删掉已经收进库里的原图。
            await self.db.run(self.db.set_image, key, path="")
            self._remove(path)

    # ---------- 普通图片：有人点名她时才补一句描述 ----------

    def picture_given_up(self, key: str) -> bool:
        return key in self._picture_dead

    def _give_up(self, key: str) -> None:
        if len(self._picture_dead) > 4096:
            self._picture_dead.clear()
        self._picture_dead.add(key)

    async def describe_pictures(self, keys, umo: str, wait: float) -> None:
        """同时识别几张，最多等 wait 秒。没等到的继续在后台做完，下次直接用结果。"""
        if not keys or await self.over_budget(*(split_scope(umo) if umo else ())):
            return
        tasks = [asyncio.create_task(self._describe_picture(key, umo)) for key in keys]
        for task in tasks:
            self._picture_tasks.add(task)
            task.add_done_callback(self._picture_tasks.discard)
        await asyncio.wait(tasks, timeout=wait)

    async def _describe_picture(self, key: str, umo: str) -> None:
        try:
            async with self._lock(key):
                await self._describe_picture_locked(key, umo)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[白饭] 识别图片 {key[:12]} 出错，类型 {type(e).__name__}")

    async def _describe_picture_locked(self, key: str, umo: str) -> None:
        row = await self.db.run(self.db.get_image, key)
        if row is not None and row["descr"]:
            return
        if (row is None or row["origin"] not in ("group", "manual") or row["status"] == "rejected"
                or row["is_sticker"] or row["tried"] >= 2 or not str(row["url"] or "").startswith(("http://", "https://"))):
            self._give_up(key)
            return
        tried = row["tried"] + 1
        route = self.vision_id()
        if not route or not self._can_recognize():
            return
        kept = Path(row["path"]) if row["path"] else None
        path = kept if kept is not None and kept.exists() else await self.download(row["url"], key, PICTURE_BYTES)
        if path is None:
            await self._picture_tried(key, tried)
            return
        send_path = await asyncio.to_thread(self._prepare_for_vision, path, PICTURE_EDGE)
        try:
            text = await self.llm.chat(
                "识图", PICTURE_PROMPT, umo=umo or None, provider_id=route, image_paths=[send_path])
        finally:
            if send_path != str(path):
                self._remove(Path(send_path))
            if path != kept:
                self._remove(path)
        if isinstance(text, ModelFailure):
            kind = text.error_kind
            pause = 60
            if text.auth_error or any(x in kind for x in ("暂停", "授权", "线路不可用", "未找到可用的识图线路")):
                # 线路本身有问题：不算这张图的次数，但先歇一阵，免得每次点名都白等一轮。
                pause = 60 if "暂停" in kind and not text.auth_error else 900
            else:
                self._recog_times.append(time.time())
                if kind in ("响应为空", "内容被拒", "请求无效", "BadRequestError"):
                    await self._picture_tried(key, tried)
                    self._recognition_result(route, False)
                    return
                if "余额不足" in kind:
                    pause = 900
            if route == self._vision_route:
                self._retry_vision_at = max(self._retry_vision_at, time.monotonic() + pause)
            return
        self._recog_times.append(time.time())
        # 描述会以 [图片:……] 的样子进聊天记录，里面不能再有方括号。
        descr = " ".join(str(text or "").translate(_PLAIN_BRACKETS).split()).strip("\"“”「」 ")[:PICTURE_CHARS]
        self._recognition_result(route, bool(descr))
        if descr:
            await self.db.run(self.db.set_image, key, tried=tried, descr=descr)
            self.cache[key] = (False, descr)
        else:
            await self._picture_tried(key, tried)

    async def _picture_tried(self, key: str, tried: int) -> None:
        await self.db.run(self.db.set_image, key, tried=tried)
        if tried >= 2:
            self._give_up(key)

    def _can_recognize(self) -> bool:
        limit = int(self.cfg("recognize_per_hour", 40) or 0)
        now = time.time()
        recent = sum(1 for t in self._recog_times if t >= now - 3600)
        return limit <= 0 or recent < limit

    @staticmethod
    def _remove(path: Path | None) -> None:
        try:
            if path and path.exists():
                path.unlink()
        except Exception:
            pass

    async def download(self, url: str, key: str, max_bytes: int = 0) -> Path | None:
        """把图片存到插件数据目录。太大的、不是图片的不要。"""
        if not url or not url.startswith(("http://", "https://")):
            return None
        max_bytes = max_bytes or max(int(self.cfg("max_kb", 2048) or 2048), 64) * 1024
        try:
            data = await fetch_bytes(url, max_bytes, 25)
        except Exception as e:
            logger.debug("[白饭] 下载表情失败，类型 %s", type(e).__name__)
            return None
        ext = sniff_ext(data[:16])
        if not ext or not await asyncio.to_thread(decodes, data):
            return None
        digest = await asyncio.to_thread(hashlib.sha256, data)
        if await self.db.run(gallery.blocked, self.db, digest.hexdigest()):
            return None
        path = self.dir / f"{md5_hex(key)[:20]}{ext}"
        if self.dir.is_symlink() or path.is_symlink():
            return None
        from ..modules.paint.wardrobe_media import put
        await asyncio.to_thread(put, path, data)
        return path

    def _prepare_for_vision(self, path: Path, edge: int = 512) -> str:
        """动图取第一帧、太大的缩小，省钱也避免模型不认格式。失败就用原图。"""
        try:
            from PIL import Image

            with Image.open(path) as im:
                try:
                    im.seek(0)
                except Exception:
                    pass
                frame = im.convert("RGB")
                frame.thumbnail((edge, edge))
                out = self.dir / f"_vision_{path.stem}.jpg"
                frame.save(out, "JPEG", quality=85)
                return str(out)
        except Exception:
            return str(path)

    async def recognize(self, path: Path, umo: str) -> tuple[str, str, bool | None] | ModelFailure | None:
        """让识图模型看一眼，返回 (描述, 分类, 是否适合入库)。失败返回 None。"""
        cats = [c["name"] for c in (await self.db.run(gallery.layout, self))["categories"]]
        send_path = await asyncio.to_thread(self._prepare_for_vision, path)
        route = self.vision_id()
        try:
            text = await self.llm.chat(
                "识图",
                VISION_PROMPT.format(cats="、".join(cats)),
                umo=umo or None,
                provider_id=route,
                image_paths=[send_path],
            )
        finally:
            if send_path != str(path):
                self._remove(Path(send_path))
        if isinstance(text, ModelFailure):
            kind = text.error_kind
            if text.auth_error or any(x in kind for x in ("暂停", "授权", "线路不可用", "未找到可用的识图线路")):
                return text
            self._recog_times.append(time.time())
            if kind in ("响应为空", "内容被拒", "请求无效", "BadRequestError"):
                # 重发同一张图很可能仍然失败。计入单图两次上限以及连续失败次数。
                self._recognition_result(route, False)
                return None
            # 临时错误不耗尽这张图的重试次数，也不让后面的队列立即撞同一条线路。
            if route == self._vision_route:
                self._retry_vision_at = time.monotonic() + (900 if "余额不足" in kind else 60)
            return text
        self._recog_times.append(time.time())
        data = parse_json_loose(text)
        good = isinstance(data, dict) and bool(str(data.get("desc", "") or "").strip())
        if text and not good:
            self.llm.note_failure("识图", "输出无法解析")
        self._recognition_result(route, good)
        if not isinstance(data, dict):
            return None
        descr = " ".join(str(data.get("desc", "") or "").split())[:20]
        category = str(data.get("category", "") or "").strip()
        if category not in cats:
            category = next((c for c in cats if c in category), "其他")
        ok = data.get("ok")
        if not isinstance(ok, bool):
            ok = None
        if ok is True and not all(
            isinstance(data.get(k), str) and data[k].strip() for k in ("desc", "category")
        ):
            ok = None
        if not descr:
            return None
        return descr, category, ok

    # ---------- 自己发 ----------

    @contextmanager
    def audience(self, gid):
        """当前挑图调用链独立绑定群号，避免同时群聊与私聊串用。"""
        token = self._gid.set(gid)
        try:
            yield
        finally:
            self._gid.reset(token)

    async def _pool(self, gid=None):
        from .chat.round_settings import scope_album
        gid = gid if gid is not None else self._gid.get()
        return await self.db.run(gallery.eligible, self, gid, None, scope_album(self, gid))

    async def category_counts(self, gid):
        rows, _ = await self._pool(gid)
        counts = Counter(r["category"] or "其他" for r in rows)
        return [dict(category=key, c=n) for key, n in counts.most_common()]

    async def available_categories(self, gid=None) -> list[str]:
        rows, order = await self._pool(gid)
        cats = dict.fromkeys(r["category"] or "其他" for r in rows)
        return sorted(cats, key=lambda c: order.index(c) if c in order else len(order))

    async def review_rows(self, gid, *, review=False):
        return await self.db.run(gallery.review_rows, self, gid, review)

    async def may_review(self, row, gid):
        if row["path"] and Path(row["path"]).exists() and not gallery.owned_file(self, row["path"]):
            return False
        return await self.db.run(gallery.may_review, self, row, gid)

    async def still_allowed(self, image_id, path, gid):
        from .chat.round_settings import scope_album
        pool, _ = await self.db.run(gallery.eligible, self, gid, image_id, scope_album(self, gid))
        return bool(pool and pool[0]["path"] == path and gallery.owned_file(self, path))

    @staticmethod
    def _choose(rows, avoid_id):
        if not rows:
            return None
        priority = min(r["priority"] for r in rows)
        first = [r for r in rows if r["priority"] == priority]
        fresh = [r for r in first if int(r["id"]) != int(avoid_id or 0)] or first
        weights = [r["weight"] for r in fresh]
        if len(set(weights)) == 1:
            return random.choice(fresh)
        return random.choices(fresh, weights=weights, k=1)[0]

    async def retire_missing(self, row) -> None:
        """复查群图或手动收录的文件，避免用列表里的旧记录覆盖管理员的操作。"""
        if row["origin"] == "unknown":
            return
        async with self._lock(row["key"]):
            if not row["path"] or not Path(row["path"]).exists():
                await self.db.run(self.db.retire_image, row)

    async def _usable(self, rows) -> list:
        """去掉文件已经没了的（顺手从库里撤下来）。"""
        def partition():
            valid, missing = [], []
            for row in rows:
                (valid if gallery.owned_file(self, row["path"]) else missing).append(row)
            return valid, missing

        valid, missing = await asyncio.to_thread(partition)
        for row in missing:
            await self.retire_missing(row)
        return valid

    async def pick(self, wanted: str, hint: str = "", avoid_id: int = 0, *, gid=None):
        """先查有权使用的同类别图片，优先图库里没有合适的候选再看下一套。"""
        wanted = str(wanted or "").strip()
        pool, order = await self._pool(gid)
        rows = await self._usable(pool)
        available = {r["category"] or "其他" for r in rows}
        category = wanted if wanted in available else next(
            (c for c in dict.fromkeys([*order, *sorted(available)])
             if c in available and (c in wanted or (wanted and wanted in c))), ""
        )
        query = bigrams(f"{wanted} {hint}")
        for priority in sorted({r["priority"] for r in rows}):
            pool = [r for r in rows if r["priority"] == priority and
                    (not category or category == (r["category"] or "其他"))]
            scored = [(relevance(query, r["descr"]) if r["descr"] else 0.0, r) for r in pool]
            best = max((s for s, _ in scored), default=0)
            if pool and (category or best > 0):
                return self._choose([r for s, r in scored if s >= best * 0.7], avoid_id)
        return None

    async def any_one(self, avoid_id: int = 0, *, gid=None):
        """兜底也只在当前获准图库内抽取，没权限或全停用时允许不发。"""
        rows, _ = await self._pool(gid)
        return self._choose(await self._usable(rows), avoid_id)

    async def auto_pick(self, text: str, avoid_id: int = 0, *, gid=None):
        """先查语义、再看语气。当前图库没有合适的图才进下一套。"""
        text = str(text or "").strip()
        if len(text) < 2:
            return None
        pool, _ = await self._pool(gid)
        rows = await self._usable(pool)
        query = bigrams(text)
        for priority in sorted({r["priority"] for r in rows}):
            subset = [r for r in rows if r["priority"] == priority]
            scored = [(relevance(query, r["descr"]), r) for r in subset if r["descr"]]
            best = max((s for s, _ in scored), default=0.0)
            if best >= 0.8:
                return self._choose([r for s, r in scored if s >= best * 0.8], avoid_id)
            for category, pattern in MOOD_WORDS:
                if re.search(pattern, text):
                    matches = [r for r in subset if r["category"] == category]
                    if matches:
                        return self._choose(matches, avoid_id)
        return None

    async def add_manual(self, key: str, url: str, category: str, umo: str = "") -> tuple[bool, str]:
        """管理员在群里收图。配置了独立识图时仍需审核。"""
        async with self._lock(key):
            return await self._add_manual(key, url, category, umo)

    async def _add_manual(self, key, url, category, umo):
        await self.load()
        row = await self.db.run(self.db.see_image, key, url, True)
        if row["status"] == "rejected":
            return False, "这张表情已经被删除或拒绝。"
        if row["origin"] == "gallery" or await self.db.run(gallery.meta, self.db, row["id"]):
            return False, "这张图已经由图库管理，请在控制台中审核。"
        if row["origin"] == "unknown":
            return False, f"#{row['id']} 来源不明，请在管理员私聊里按编号审核。"
        path = Path(row["path"]) if row["path"] else None
        if path is None or not path.exists():
            path = await self.download(row["url"] or url, key)
            if path is None:
                return False, "图片下载失败（可能过期了，或者文件太大）。"
        descr = row["descr"]
        if self.vision_id() and not row["vision_ok"]:
            result = await self.recognize(path, umo)
            ok = None
            if result:
                descr, suggested, ok = result
                category = category or suggested
            if ok is False:
                await self.db.run(self.db.set_image, key, status="rejected", path="", vision_ok=0)
                self._remove(path)
                self.cache.pop(key, None)
                self.cats.pop(key, None)
                return False, "这张表情没有通过审核。"
            if ok is not True:
                status = await self.db.run(
                    gallery.admit, self, key, "pending", path=str(path), vision_ok=0,
                    descr=descr, category=category or row["category"] or "其他", is_sticker=1,
                )
                if status in ("full", "rejected"):
                    self._remove(path)
                    return False, "图库已满，请先清理。" if status == "full" else "这张图已被删除或拒绝。"
                return False, f"审核结果不明确，已放入待审（#{row['id']}）。"
            await self.db.run(self.db.set_image, key, vision_ok=1)
        category = category or row["category"] or "其他"
        status = await self.db.run(
            gallery.admit, self, key, "approved",
            path=str(path), category=category, descr=descr, is_sticker=1,
        )
        if status in ("full", "rejected"):
            self._remove(path)
            return False, "图库已满，请先清理。" if status == "full" else "这张图已被删除或拒绝。"
        if status == "pending":
            return False, f"已放入图库待审入口（#{row['id']}）。"
        self.cache[key] = (True, descr)
        self.cats[key] = category
        return True, f"收下了，归到「{category}」（#{row['id']}）。"

    async def set_status(
        self, image_id: int, status: str, category: str = "", *, allow_unknown: bool = False, gid=None
    ) -> str:
        """通过 / 删除一张。返回空字符串表示没找到。"""
        row = await self.db.run(self.db.get_image_by_id, image_id)
        if row is None or (row["origin"] == "unknown" and not allow_unknown):
            return ""
        async with self._lock(row["key"]):
            return await self.db.run(self._set_status, image_id, status, category, gid, allow_unknown)

    def _set_status(self, image_id, status, category, gid, allow_unknown):
        row = self.db.get_image_by_id(image_id)
        if row is None or row["status"] == "rejected":
            return ""
        path = Path(row["path"]) if gallery.owned_file(self, row["path"]) else None
        digest = gallery.digest_file(path)
        with self.db.transaction():
            if row["origin"] == "unknown" and not allow_unknown:
                return ""
            if not gallery.may_review(self, row, gid):
                return ""
            if status == "approved":
                if not path or not path.is_file():
                    self.db.retire_image(row)
                    return "文件已经不在了，没法通过"
                if not digest or gallery.blocked(self.db, digest):
                    return "表情已被删除或文件不可用，无法通过"
                category = category or row["category"] or "其他"
                reset = {"origin": "manual", "url": "", "seen": 0} if row["origin"] == "unknown" else {}
                self.db.set_image(row["key"], status="approved", category=category, **reset)
                if row["origin"] != "gallery":
                    self.cache[row["key"]] = (True, row["descr"])
                    self.cats[row["key"]] = category
                return f"#{image_id} 已通过（{category}）"
            gallery.reject(self, row, "已删除", digest)
        if path and not self.db._one("SELECT id FROM images WHERE path=? LIMIT 1", (str(path),)):
            self._remove(path)
        return f"#{image_id} 已删除"
