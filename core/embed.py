"""按意思找记忆：把一句话变成向量，跟存下来的记忆比像不像。

嵌入模型用 AstrBot 后台配的"嵌入提供商"，这里不自己接接口。几条原则：

- 向量和记忆存在同一个 SQLite 文件里（vectors 表），不装向量数据库。几百条记忆，纯 Python 算一遍不到几毫秒。
- 每条向量记着是哪个模型算的、算的时候那条记忆的原文。换了模型或者记忆改了字，旧向量自动作废，后台重算。
- 回话路上的请求卡死短超时：超时、报错都当作"这次没有向量"，调用方退回字面匹配，照常回话。
  连着失败几次就先停几分钟，免得接口挂着的时候每条消息都白等。
- 没配嵌入提供商时整个模块等于不存在。
- 有的提供商一次请求只能算一句（AstrBot 的火山引擎适配器走图文向量接口，批量是一句一句排队发的）。
  对这种，这里自己把几句同时发出去，不排队；后台补算的等待时间也按条数放宽。
- 后台补算失败不算进"连着失败"：它慢或者不通，只是补算自己歇几分钟，不拖累回话。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from array import array
from collections import OrderedDict
from dataclasses import dataclass

from astrbot.api import logger

from .util import clip
from .usage import safe_id

QUERY_TIMEOUT = 2.0  # 回话路上等嵌入接口的上限，秒
BATCH_TIMEOUT = 25.0  # 后台补算一批的上限
FAIL_LIMIT = 3  # 连着失败这么多次就先停用
PAUSE = 300.0  # 停用多久再试，秒
BATCH = 24  # 后台一批算几条
PARALLEL = 16  # 一次只能算一句的提供商：最多同时发几个请求（回话路上最多也就十几句）
BG_PAUSE = 300.0  # 后台补算失败后歇多久
MAX_CHARS = 300  # 一条文本最多送这么多字去算


# 自动校准用的几对话：左边是平时聊天会说的，右边是对得上的那条记忆。每句和别的几对配起来就是不相干的。
_PAIRS = (
    ("周末要不要去爬山", "喜欢户外徒步，常去爬山"), ("最近胃又不舒服了", "胃不好，吃不了辣的"),
    ("新工作找得怎么样了", "正在准备换工作，投了几家公司"), ("你家毛孩子呢", "家里养了一只小狗"),
    ("驾照考得如何", "这个月在学车，准备考科目二"), ("推荐首歌听听", "平时爱听民谣"),
    ("今晚吃什么好", "最喜欢吃火锅"), ("孩子上学了没", "女儿今年五岁，在上幼儿园"),
)
CALIBRATED = "embed_thr:"  # kv：按模型记着算出来的两个门槛


def fit(vecs) -> tuple[float, float]:
    """vecs 是 _PAIRS 左右两列的向量。返回（取记忆的门槛, 判断在问她的事的门槛）。"""
    n = len(_PAIRS)
    left, right = vecs[:n], vecs[n:]
    near = sorted(dot(left[i], right[i]) for i in range(n))
    far = sorted(dot(left[i], right[j]) for i in range(n) for j in range(n) if i != j)
    noise = far[int(len(far) * 0.95)]
    low, middle = near[n // 4], near[n // 2]
    # 取两堆分数中间。分不开的模型宁可严一点，不然什么都会带出来
    thr = (noise + low) / 2 if low > noise else noise + 0.01
    thr = max(thr, 0.05)
    return round(min(thr, 0.98), 3), round(min(thr + max(middle - thr, 0.02) * 0.6, 0.99), 3)


# 只对能定位到输入内容或批大小的问题缩批。超时、限流、鉴权和服务错误仍按原策略退避。
_BATCH_ERRORS = frozenset({"400", "413", "422", "向量无效"})
_UNCERTAIN_ERRORS = frozenset({"RuntimeError", "ValueError"})
_RECHECK_AFTER = 30 * 60  # 未标状态码的错误可能来自暂时故障，半小时后重试


class _InvalidEmbedding(ValueError):
    pass


def _reason(error):
    """保留标准状态码或异常类型，不把异常正文、地址和凭据写到聊天与日志。"""
    if isinstance(error, _InvalidEmbedding):
        return "向量无效"
    if isinstance(error, asyncio.TimeoutError):
        return "超时"
    code = (getattr(error, "status_code", None) or getattr(error, "status", None)
            or getattr(getattr(error, "response", None), "status_code", None))  # httpx.HTTPStatusError
    if not code:
        match = re.search(
            r"(?i)(?:^|\bhttp(?:/[0-9.]+)?[ ]+|\berror code: *|\b(?:client|server) error ')([45][0-9]{2})\b",
            str(error))
        code = match.group(1) if match else None
    return str(code) if re.fullmatch(r"[45][0-9]{2}", str(code)) else type(error).__name__


def normalize(vec) -> list[float]:
    """化成长度为 1 的向量，之后点积就是余弦相似度。全零或不是数的返回空。"""
    try:
        v = [float(x) for x in vec]
    except (TypeError, ValueError):
        return []
    n = math.sqrt(sum(x * x for x in v))
    if not n or not math.isfinite(n):
        return []
    return [x / n for x in v]


def pack(vec: list[float]) -> bytes:
    return array("f", vec).tobytes()


def _packed_vector(blob) -> array:
    # 数据库存的是 float32。相似度计算直接迭代紧凑数组，不构造整条 Python 浮点列表。
    try:
        return array("f", bytes(blob))
    except (TypeError, ValueError):
        return array("f")


def unpack(blob) -> list[float]:
    return _packed_vector(blob).tolist()


def dot(a, b) -> float:
    """两条已经化成单位长度的向量有多像（-1~1）。维度对不上算不像。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    return math.sumprod(a, b)  # Python 3.12 起可用；1500 条 × 1536 维实测约快 2.4 倍，结果一致


@dataclass
class Probe:
    """这一轮对方那句话的向量，连同门槛。带着它去取记忆，就是"按意思"取。"""

    vec: list[float]
    model: str
    thr: float

    def sims(self, db, rows) -> dict[int, float]:
        """这句话和这些记忆各有多像。没算过向量的记忆不在结果里。"""
        ids = [int(r["id"]) for r in rows]
        if not ids or not self.vec:
            return {}
        got = db.vec_get(ids, self.model)
        return {i: dot(self.vec, _packed_vector(blob)) for i, blob in got.items()}

    def hit(self, sim: float) -> bool:
        return sim >= self.thr


class Embedder:
    def __init__(self, context, conf, db) -> None:
        self.context = context
        self.conf = conf  # conf(key, default) 读 embed 这一段的设置
        self.db = db
        self.fails = 0
        self.paused_until = 0.0
        self.last_error = ""
        self.calls = 0
        self.hits = 0
        self._inflight = {}
        self._gate = asyncio.Semaphore(PARALLEL)
        self._cache: OrderedDict = OrderedDict()  # 文本 / 消息 → 向量，省得同一句算两遍
        self._clean_mark = 0.0
        self._announced = ""
        self._backfill_lock = asyncio.Lock()
        self._bg_until = 0.0  # 后台补算歇到什么时候
        self.bg_error = self.soft_error = ""
        self._bg_batch = BATCH
        self._bg_good = 0
        self._bg_over = None  # 刚放大就失败的批量，视为服务商的单批上限，本次运行内不再放大到它
        self._bg_grown = None  # 最近一次放大到的批量，还没有成功过
        self._bg_single = None
        self._bg_skipped = OrderedDict()  # 只保存进程内指纹，不保留正文。
        self._bg_failures = 0
        self._fits: dict = {}  # 模型 → 校准出来的两个门槛
        self._fit_wait = ("", 0.0)  # 哪个模型校准没成、什么时候再试

    # ---------- 用哪个模型 ----------

    def provider(self):
        """后台配的嵌入提供商。设置里点了名就用那个，没点名用第一个；没有返回 None。"""
        if not self.conf("enabled", True):
            return None
        try:
            insts = list(self.context.get_all_embedding_providers() or [])
        except Exception:
            return None
        if not insts:
            return None
        want = str(self.conf("provider", "") or "").strip()
        if want:
            for p in insts:
                if self._pid(p) == want:
                    return p
            return None
        return insts[0]

    @staticmethod
    def _pid(p) -> str:
        cfg = getattr(p, "provider_config", None) or {}
        return str(cfg.get("id") or "")

    def model_key(self, p=None) -> str:
        """认模型用的名字：提供商 + 模型 + 维度。换了哪一样，旧向量都不能再比。"""
        p = p or self.provider()
        if p is None:
            return ""
        cfg = getattr(p, "provider_config", None) or {}
        return "|".join(
            str(x or "")
            for x in (cfg.get("id"), cfg.get("embedding_model"), cfg.get("embedding_dimensions"))
        )

    def on(self) -> bool:
        return self.provider() is not None

    @staticmethod
    def one_by_one(p) -> bool:
        """这个提供商是不是一次请求只能算一句（它的"批量"其实是排队一句句发）。"""
        cfg = getattr(p, "provider_config", None) or {}
        return "volcengine" in str(cfg.get("type") or "").lower()

    def usable(self, now: float | None = None) -> bool:
        """这会儿能不能发请求（配了，而且没在停用期）。"""
        return self.on() and (now or time.time()) >= self.paused_until

    # ---------- 请求 ----------

    async def _request(self, p, texts: list[str]) -> list:
        """向提供商要这几句的向量。一次只能算一句的，几句同时发。"""
        if len(texts) <= 1 or not self.one_by_one(p):
            return await p.get_embeddings(texts)
        gate = self._gate

        async def one(t: str):
            async with gate:
                result = await p.get_embeddings([t])
                if result is None or len(result) != 1:
                    raise _InvalidEmbedding()
                return result[0]

        tasks = [asyncio.create_task(one(t)) for t in texts]
        try:
            return await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _embed(
        self, texts: list[str], timeout: float, background: bool = False, soft: bool = False,
        *, splittable: bool = False,
    ) -> list[list[float]] | None:
        """background=True 是后台补算：失败了只让补算自己歇一会儿，不算进回话路上的"连着失败"。
        soft=True 是可有可无的一次（回话路上的第二次请求，给的时间本来就短）：没成就算了，哪边都不记。"""
        p = self.provider()
        now = time.time()
        if p is None or not texts or now < self.paused_until:
            return None
        if background and now < self._bg_until:
            return None
        self.calls += 1
        try:
            raw = await asyncio.wait_for(
                self._request(p, [clip(t, MAX_CHARS) for t in texts]), timeout
            )
            vecs = [normalize(v) for v in raw] if raw is not None else []
            if len(vecs) != len(texts) or not all(vecs) or len({len(v) for v in vecs}) != 1:
                raise _InvalidEmbedding("接口返回的向量数量或内容不对")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            err = _reason(e)
            if soft:
                self.soft_error = err
                return None
            if background:
                self.bg_error = err
                if splittable and len(texts) > 1 and err in _BATCH_ERRORS:
                    # 只在补算调用者批准的轮数内折半，不为二分中的每一层累加退避。
                    logger.warning(f"[白饭] 补算遇到{err}，将缩小批次重试（本批 {len(texts)} 条）")
                    return None
                self._bg_failures = min(self._bg_failures + 1, 5)
                self._bg_until = time.time() + BG_PAUSE * 2 ** (self._bg_failures - 1)
                logger.warning(
                    f"[白饭] 后台补算向量没成（{err}，这批 {len(texts)} 条），"
                    f"{int((self._bg_until - time.time() + 1) // 60)} 分钟后再试；不影响回话"
                )
                return None
            self.fails += 1
            self.last_error = err
            if self.fails >= FAIL_LIMIT:
                self.paused_until = time.time() + PAUSE
                logger.warning(
                    f"[白饭] 嵌入接口连着 {self.fails} 次不通（{self.last_error}），"
                    f"先按字面匹配，{int(PAUSE // 60)} 分钟后再试"
                )
            return None
        if background:
            self.bg_error = ""
            self._bg_failures = 0
        elif not soft:
            self.fails = 0
            self.last_error = ""
        return vecs

    def batch_timeout(self, n: int) -> float:
        """后台算一批最多等多久。一次只能算一句的要发 n 个请求，按条数放宽。"""
        p = self.provider()
        return BATCH_TIMEOUT + (1.5 * n if p is not None and self.one_by_one(p) else 0)

    def _remember(self, key, vec) -> None:
        # 保留查询向量的原始精度，避免命中和未命中时阈值附近的判定不同。
        self._cache[key] = array("d", vec)
        self._cache.move_to_end(key)
        while len(self._cache) > 600:
            self._cache.popitem(last=False)

    def diagnostics(self):
        return dict(hits=self.hits, size=len(self._cache), pending=len(self._inflight), calls=self.calls,
                    bytes=sum(len(v) * v.itemsize for v in self._cache.values()),
                    paused=time.time() < self.paused_until)

    async def close(self):
        tasks = list(self._inflight.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _cached(self, key, *, compact=False):
        if key in self._cache:
            self._cache.move_to_end(key)
            self.hits += 1
            value = self._cache[key]
            return value[:] if compact else value.tolist()
        return None

    async def _query_once(self, key, timeout):
        try:
            if self.model_key() != key[0]:
                return None
            vecs = await self._embed([key[1]], timeout)
            if not vecs or self.model_key() != key[0]:
                return None
            self._remember(key, vecs[0])
            return vecs[0]
        finally:
            self._inflight.pop(key, None)

    async def query(self, text: str, timeout: float | None = None) -> list[float] | None:
        """同一个模型的相同输入只发一次。单个等待者取消不影响其他会话。"""
        text = clip(text, MAX_CHARS)
        if len(text) < 2 or not self.usable():
            return None
        key = (self.model_key(), text)
        value = self._cached(key)
        if value is not None:
            return value
        budget = timeout or QUERY_TIMEOUT
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._query_once(key, budget))
            self._inflight[key] = task
            return await asyncio.shield(task)
        self.hits += 1
        try:
            return await asyncio.wait_for(asyncio.shield(task), budget)
        except asyncio.TimeoutError:
            return None

    async def lines(
        self, items: list[tuple], timeout: float | None = None, background: bool = False,
        soft: bool = False,
    ) -> dict:
        """缓存键与 query 一致，按真正提交的文本去重；相同输入按标识分发。"""
        model = self.model_key()
        out, todo = {}, {}
        for ident, raw in items:
            text = clip(raw, MAX_CHARS)
            if len(text) < 2:
                continue
            value = self._cached((model, text))
            if value is not None:
                out[ident] = value
            else:
                todo.setdefault(text, []).append(ident)
        if todo and self.usable():
            vecs = await self._embed(list(todo), timeout or QUERY_TIMEOUT, background, soft)
            if self.model_key() != model:
                return {}
            if vecs:
                for (text, ids), vec in zip(todo.items(), vecs):
                    self._remember((model, text), vec)
                    self.hits += len(ids) - 1
                    for ident in ids:
                        out[ident] = vec
        return out

    def cached_lines(self, items: list[tuple]) -> dict:
        model = self.model_key()
        return {i: v for i, text in items
                if (v := self._cached((model, clip(text, MAX_CHARS)), compact=True)) is not None}

    # ---------- 门槛 ----------

    def thresholds(self) -> tuple[float, float] | None:
        """这个模型校准过的两个门槛。关掉自动校准、还没算过时返回 None。"""
        model = self.model_key()
        if not model or not self.conf("auto", True):
            return None
        if model not in self._fits:
            found = None
            try:
                saved = json.loads(self.db.kv_get(self._fit_key(model), "") or "null")
                if isinstance(saved, list) and len(saved) == 2 and all(type(x) is float and 0 < x < 1 for x in saved):
                    found = tuple(saved)
            except (TypeError, ValueError):
                pass
            self._fits[model] = found
        return self._fits[model]

    @staticmethod
    def _fit_key(model: str) -> str:
        return CALIBRATED + hashlib.sha256(model.encode()).hexdigest()[:16]

    async def calibrate(self) -> None:
        """每个模型只算一次。没成就下次补算时再试，这期间用设置里填的数。"""
        model = self.model_key()
        if not self.conf("auto", True) or self.thresholds() or not self.usable() or time.time() < self._bg_until:
            return
        if self._fit_wait[0] == model and time.time() < self._fit_wait[1] or await self.db.run(self.db.kv_get, "atlas:pause") == "1":
            return
        texts = [a for a, _ in _PAIRS] + [b for _, b in _PAIRS]
        vecs, size = [], 8
        while len(vecs) < len(texts) and self.model_key() == model:
            part = texts[len(vecs):len(vecs) + size]
            # 单批上限各家不同，不成就折半；没成也不耽误后面给记忆补算
            got = await self._embed(part, self.batch_timeout(len(part)), soft=True)
            if got:
                vecs += got
            elif size > 1 and self.soft_error in _BATCH_ERRORS | _UNCERTAIN_ERRORS:
                size //= 2
            else:
                self._fit_wait = (model, time.time() + _RECHECK_AFTER)
                return
        if self.model_key() == model and len({len(v) for v in vecs}) == 1:
            self._fits[model] = fit(vecs)
            await self.db.run(self.db.kv_set, self._fit_key(model), json.dumps(self._fits[model]))
            logger.info("[白饭] 向量门槛已按当前模型校准：%s、%s", *self._fits[model])

    # ---------- 后台补算 ----------

    async def backfill(self, rounds: int = 3) -> int:
        """给还没有向量的记忆（新记的、改过字的、换模型之前算的）补算。返回这次算了几条。"""
        if not self.usable() or self._backfill_lock.locked():
            return 0
        async with self._backfill_lock:
            await self.calibrate()
            return await self._fill(rounds)

    def _skip_version(self, key, *, uncertain=False):
        self._bg_skipped[key] = time.monotonic() + _RECHECK_AFTER if uncertain else None
        if len(self._bg_skipped) > 256:
            self._bg_skipped.popitem(last=False)
        self._bg_single = None
        self._bg_failures = self._bg_good = 0
        self._bg_over = self._bg_grown = None  # 失败已归因于这一条，不是批量上限
        self._bg_batch = min(BATCH, self._bg_batch * 2)

    async def _fill(self, rounds):
        model, done = self.model_key(), 0
        if model != self._announced:
            self._announced = model
            self._bg_batch, self._bg_until, self._bg_failures = BATCH, 0, 0
            self._bg_single = None
            self._bg_good = 0
            self._bg_over = self._bg_grown = None
            self._bg_skipped.clear()
            have, total = await self.db.run(self.db.vec_counts, model)
            if have < total:
                logger.info(f"[白饭] 开始给记忆补算向量：{total} 条里还差 {total - have} 条")
        now = time.monotonic()
        for key, until in list(self._bg_skipped.items()):
            if until is not None and now >= until:
                del self._bg_skipped[key]
        for _ in range(max(rounds, 1)):
            if await self.db.run(self.db.kv_get, "atlas:pause") == "1":
                break
            if not self.usable() or time.time() < self._bg_until:
                break
            limit = self._bg_batch
            # 通用异常无法区分输入问题和提供商故障。连续多次只在同一条失败后，
            # 借用下一轮的名额试算另一条。没有其他条目时照常重试原条目。
            prior = self._bg_single
            candidate = prior[0] if prior and prior[1] >= FAIL_LIMIT else None
            rows = await self.db.run(self.db.vec_missing, model, limit + len(self._bg_skipped) + int(bool(candidate)))
            rows = [r for r in rows if (r["id"], hash(r["content"])) not in self._bg_skipped]
            if not rows or self.model_key() != model:
                break
            first = (rows[0]["id"], hash(rows[0]["content"]))
            checking = candidate == first and len(rows) > 1
            rows = rows[1:2] if checking else rows[:limit]
            vecs = await self._embed(
                [str(r["content"]) for r in rows], self.batch_timeout(len(rows)), True, splittable=True
            )
            if self.model_key() != model:
                break
            if not vecs:
                # 按实际请求大小缩批。单条反复失败时跳过该版本，避免堵住后面所有记忆。
                self._bg_good = 0
                if checking or self.bg_error not in _BATCH_ERRORS | _UNCERTAIN_ERRORS:
                    # 对照也失败，或已明确是服务错误。保留整体退避，不隔离任何条目。
                    self._bg_single = None
                    break
                uncertain = self.bg_error in _UNCERTAIN_ERRORS
                if len(rows) > 1:
                    self._bg_batch = max(1, len(rows) // 2)
                    if not uncertain and len(rows) == self._bg_grown:
                        self._bg_over = len(rows)  # 整体故障时不会恰好在刚放大的批量上才失败
                    self._bg_grown = None
                    if uncertain:
                        break  # 普通异常仍需等待冷却
                    continue
                retries = 1 + (prior[1] if prior and prior[0] == first and prior[2] == uncertain else 0)
                self._bg_single = (first, retries, uncertain)
                if uncertain:
                    self._bg_batch = 1
                elif retries >= FAIL_LIMIT:
                    self._skip_version(first)
                    self._bg_until = time.time() + BG_PAUSE
                    logger.warning("[白饭] 同一条向量连续失败，暂时跳过该版本；5 分钟后补算其他记忆")
                break
            self._bg_single = None
            written = await self.db.run(
                self.db.vec_put,
                [(int(r["id"]), model, str(r["content"]), pack(v)) for r, v in zip(rows, vecs)],
            )
            done += written
            if checking and written:
                self._skip_version(first, uncertain=True)
                logger.warning("[白饭] 其他记忆补算成功，暂时跳过反复失败的条目，30 分钟后再尝试")
            elif written and limit < BATCH and len(rows) == limit:
                # 满批连续两次正常才扩大（尾部不足一批的单条补算不算）。
                # 扩大后的大小若已知失败过，就停在当前大小，本次运行内不再去撞。
                self._bg_good += 1
                self._bg_grown = None if limit >= (self._bg_grown or 0) else self._bg_grown
                if self._bg_good >= 2:
                    grown = min(BATCH, limit * 2)
                    if self._bg_over is None or grown < self._bg_over:
                        self._bg_batch = self._bg_grown = grown
                    self._bg_good = 0
            if len(rows) < limit:
                break
        now = time.time()
        if now - self._clean_mark >= 3600:
            self._clean_mark = now
            await self.db.run(self.db.vec_clean)
        if done:
            have, total = await self.db.run(self.db.vec_counts, model)
            logger.info(f"[白饭] 给 {done} 条记忆算了向量（{have}/{total}）")
        return done

    async def status(self) -> str:
        """给 /白饭状态 看的一行。"""
        if not self.conf("enabled", True):
            return "按意思找记忆：已在设置里关闭，按字面匹配"
        p = self.provider()
        if p is None:
            want = str(self.conf("provider", "") or "").strip()
            return "按意思找记忆：" + (
                f"设置里填的嵌入提供商「{safe_id(want)}」没找到，按字面匹配"
                if want
                else "还没配嵌入模型，按字面匹配（要用就到 AstrBot 的「模型提供商」加一个「嵌入」类型的）"
            )
        model = self.model_key(p)
        have, total = await self.db.run(self.db.vec_counts, model)
        cfg = getattr(p, "provider_config", None) or {}
        line = f"按意思找记忆：在用（{safe_id(cfg.get('embedding_model') or cfg.get('id')) or '嵌入模型'}），已算 {have}/{total} 条"
        now = time.time()
        if now < self.paused_until:
            line += f"；接口不通（{self.last_error}），先按字面匹配，{int((self.paused_until - now) // 60) + 1} 分钟后再试"
        elif self.last_error:
            line += f"；上次请求没成（{self.last_error}）"
        if have < total and now < self._bg_until:
            line += f"；后台补算上次没成（{self.bg_error}），{int((self._bg_until - now) // 60) + 1} 分钟后接着算"
        if self._bg_skipped:
            line += f"；本次运行跳过 {len(self._bg_skipped)} 个反复失败的版本，编辑内容或重载后可重试"
        return line
