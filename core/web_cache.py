"""单个白饭实例的网页检索复用。先校验工具权限，每轮都做；这里只接收过滤后的公开资料。"""

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import re
from time import monotonic
from unicodedata import normalize

from .web_results import Source

_ENTRY_BYTES = 32 * 1024
_TOTAL_BYTES = 1024 * 1024


def _payload_bytes(result):
    """统计公开摘录的 UTF-8 载荷。超限结果照常返回本轮，不截断也不入缓存。"""
    if not isinstance(result, tuple) or len(result) > 6:
        return 0
    total = 0
    for source in result:
        if isinstance(source, str):
            fields = (source,)
        elif isinstance(source, tuple) and len(source) == 4:
            fields = source
        elif isinstance(source, Source):
            fields = (source.title, source.url, source.snippet, source.date)
        else:
            return 0
        for value in fields:
            if not isinstance(value, str) or len(value) > _ENTRY_BYTES - total:
                return 0
            total += len(value.encode("utf-8", "surrogatepass"))
            if total > _ENTRY_BYTES:
                return 0
    return total


def _ttl(query: str) -> int:
    if re.search(r"天气|气温|降雨|下雨|台风|预警|汇率|行情|大盘|指数|股价|币价|金价|油价|实时|报价|weather|forecast|exchange rate|stock price", query):
        return 300
    if re.search(r"新闻|快讯|突发|要闻|头条|news", query):
        return 900
    if re.search(r"热点|热搜|热榜|版本|发布|更新|最新|今天|今日|现状|现在|version|release|latest|today|\bv?\d+\.\d+\.\d+", query):
        return 3600
    if re.search(r"参数|规格|价格|多少钱|售价|定价|费用|配置|price|specs", query):
        return 21600
    return 604800


@dataclass
class _Topic:
    expires: float
    query: str = field(default="", repr=False)
    replies: int = 0


class WebCache:
    """同一事件循环内共享正在进行的查询。日期由调用方按当前账号的本地时区生成。"""

    def __init__(self):
        self._entries = {}
        self._topics = {}
        self._pending = {}
        self._hits = self._misses = self._coalesced = self._bytes = 0

    def _drop(self, key):
        entry = self._entries.pop(key, None)
        if entry:
            self._bytes -= entry[2]

    def _expire(self):
        now = monotonic()
        for key, (expires, _, _) in list(self._entries.items()):
            if expires <= now:
                self._drop(key)

    def maintain(self):
        self._expire()
        self._expire_topics(monotonic())

    def _expire_topics(self, now):
        for k, state in list(self._topics.items()):
            if state.expires <= now:
                del self._topics[k]

    def begin_turn(self, key, remember):
        """只有最新一轮能写回主题。清空缓存、切题或新请求均让在途写入失效。"""
        now = monotonic()
        self._expire_topics(now)
        previous = self._topics.pop(key, None)
        if not remember:
            return previous, None
        if len(self._topics) >= 128:
            self._topics.pop(next(iter(self._topics)))
        slot = _Topic(now + 300)
        self._topics[key] = slot
        return previous, slot

    def stats(self):
        self._expire()
        return {"hits": self._hits, "size": len(self._entries)}

    def diagnostics(self):
        # 性能页只读取，不触发清扫，也不把查询或摘录交给面板。
        now = monotonic()
        count = size = 0
        for expires, _, n in self._entries.values():
            if expires > now:
                count += 1
                size += n
        return dict(hits=self._hits, size=count, misses=self._misses, coalesced=self._coalesced,
                    bytes=size, pending=len(self._pending))

    def clear(self):
        count = self.stats()["size"]
        self._entries.clear()
        self._topics.clear()
        self._pending.clear()  # 不打断已在回复的人，也不让旧请求重新写回。
        self._hits = self._misses = self._coalesced = self._bytes = 0
        return count

    async def get_or_fetch(self, query, fetch, *, account, session, backend, day,
                           locale="", filters=None, enabled=False, refresh=False, private=False):
        """fetch() 返回公开来源元组或空元组。第二个返回值表示本次是否省掉了一次检索。"""
        if not enabled or private or not (account and session and backend and day and query.strip()):
            return await fetch(), False

        # 只折叠空白和大小写。保留型号、版本点号、否定词、引号和搜索运算符。
        q = " ".join(normalize("NFC", query).lower().split())
        key = hashlib.sha256(json.dumps(
            [account, session, backend, day, locale, filters, q],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()).digest()
        self._expire()
        if refresh:
            self._drop(key)
        elif key in self._entries:
            self._hits += 1
            self._entries[key] = self._entries.pop(key)
            return self._entries[key][1], True
        elif key in self._pending:
            # 等待者自己被取消时，原来的检索仍应正常完成。
            self._coalesced += 1
            result = await asyncio.shield(self._pending[key])
            if result and key in self._entries:
                self._hits += 1
            return result, bool(result)

        self._misses += 1
        flight = asyncio.get_running_loop().create_future()
        self._pending[key] = flight
        try:
            result = await fetch()
            if result and self._pending.get(key) is flight:
                size = _payload_bytes(result)
                if 0 < size <= _TOTAL_BYTES:
                    while len(self._entries) >= 128 or self._bytes + size > _TOTAL_BYTES:
                        self._drop(next(iter(self._entries)))
                    self._entries[key] = (monotonic() + _ttl(q), result, size)
                    self._bytes += size
            flight.set_result(result)
            return result, False
        except (asyncio.CancelledError, Exception):
            # 请求方保留原异常，其他轮次只得知检索未完成，不能连带取消。
            flight.set_exception(RuntimeError("共享检索未完成"))
            flight.exception()  # 没有等待者时也消费异常。
            raise
        finally:
            if self._pending.get(key) is flight:
                del self._pending[key]
