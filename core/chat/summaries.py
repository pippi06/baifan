"""历史称谓迁移、记忆积压、分页整理与失败重试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

from astrbot.api import logger
from .. import automation_hooks as jobs

from .. import behavior, learning, life, memory, recall
from ..util import day_str

from .state import Sess
from .round_settings import job_settings


class _PageChanged(Exception):
    """本页在整理期间发生撤回，整页回滚，不记为解析失败。"""


class _PermissionChanged(Exception):
    """排队或写库期间管理设置变化，保留原页，不登记失败。"""


class MemorySummaries:
    # ------------------------------------------------------------------
    # 记忆整理
    # ------------------------------------------------------------------

    async def _first_person_once(self) -> None:
        """升级后做一次：把旧记忆里指她自己的「机器人」「她」换成「我」（0.8.21 起记忆用她自己的口吻写）。

        只换看得出是指她的，拿不准的留着；他亲口让记的不动。换过的记忆向量会自动重算。"""
        if self._voice_checked:
            return
        self._voice_checked = True

        def run() -> int:
            if self.db.kv_get("voice_first_person") == "1":
                return -1
            rows = self.db.all_memories()
            pinned = self.db.pinned([int(r["id"]) for r in rows])
            pairs = []
            for r in rows:
                if int(r["id"]) in pinned:
                    continue
                own = r["subject"] == life.SELF and r["cat"] != life.CAT_WORLD
                if r["subject"] == life.SELF and not own:
                    continue  # 小世界是设定，不是她记的话
                new = memory.first_person(r["content"], own)
                if new != r["content"]:
                    pairs.append((int(r["id"]), new, r["content"]))
            n = self.db.rewrite_contents(pairs)
            self.db.kv_set("voice_first_person", "1")
            return n

        try:
            n = await self.db.run(run)
            if n > 0:
                logger.info(f"[白饭] 记忆改用她自己的口吻：{n} 条里指她的称呼换成了「我」")
        except Exception as e:
            self._voice_checked = False
            logger.warning(f"[白饭] 给旧记忆换称呼时出错，下次再试：{type(e).__name__}")

    async def _restore_backlog(self, now: float) -> None:
        """重启后做一次：把还有消息没整理的会话找回来（积压了多少、最后一句是什么时候说的）。

        这两样平时是来一条消息记一笔，只在内存里。不找回来的话，重启后一直没人说话的群，
        之前攒着没整理的消息就一直放着，等有人开口才接上。以库里的整理进度为准，不会重复整理。"""
        if self._backlog_restored:
            return
        keep = max(self.ci("basic", "keep_days", 30), 1)
        # 在同一 SQLite 读快照里一次找齐游标和待整理数。保留窗口只筛选活跃会话，
        # 计算积压仍从已提交游标开始，避免误丢跨窗口的未处理消息。
        rows = await self.db.run(self.db._all, """
            WITH recent AS (
                SELECT sid, MAX(id) AS last_id, MAX(ts) AS last_ts FROM messages
                WHERE is_bot=0 AND ts>=? GROUP BY sid
            )
            SELECT r.sid, r.last_ts,
                (SELECT count(*) FROM messages AS m WHERE m.sid=r.sid
                 AND m.is_bot=0 AND m.id>CAST(COALESCE(k.value,'0') AS INTEGER)) AS pending
            FROM recent AS r LEFT JOIN kv AS k ON k.key='sum_ptr:' || r.sid
            WHERE r.last_id>CAST(COALESCE(k.value,'0') AS INTEGER)
            """, (now - keep * 86400,))
        for r in rows:
            sess = self.get_sess(str(r["sid"]))
            if sess.pending < 0:
                sess.pending = r["pending"]
            if not sess.last_msg_ts:
                sess.last_msg_ts = float(r["last_ts"] or 0)

        self._backlog_restored = True

    async def _count_message(self, sid: str, now: float) -> None:
        sess = self.get_sess(sid)
        sess.last_msg_ts = now
        if not self.cb("memory", "enabled", True):
            return
        if sess.pending < 0:
            ptr = int(await self.db.run(self.db.kv_get, f"sum_ptr:{sid}", "0") or 0)
            sess.pending = await self.db.run(self.db.count_after, sid, ptr)
        else:
            sess.pending += 1
        key = "batch" if sid.startswith("g:") else "private_batch"
        batch = max(self.ci("memory", key, 60 if sid.startswith("g:") else 24), 10)
        if sess.pending >= batch:
            await self._try_summarize(sid, sess, now)

    async def _try_summarize(self, sid: str, sess: Sess, now: float) -> bool:
        gap = max(self.ci("memory", "min_interval_min", 20), 1) * 60
        service = jobs.manager(self)
        generation = service.generations["summary"] if service else None

        def permitted():
            if self.closed or not self.cb("memory", "enabled", True):
                return False
            if not service:
                # 保留旧宿主的手动或独立调度模式。
                return True
            from ..flow_tasks280 import _allowed_sid
            return (jobs.manager(self) is service and service.generations["summary"] == generation
                    and service.allows("summary") and _allowed_sid(service, sid))

        async def authorize():
            return permitted() and jobs.allowed(self, "summary")

        if not await authorize() or sess.summarizing or now - sess.last_summary_ts < gap:
            return False
        # 鉴权暂停时不读页、不拼提示，也不占用自动整理名额。手动整理仍由网关核对。
        pid = str(self.c("memory", "provider_id", "") or "").strip()
        if await self.llm.is_paused(sess.umo or None, pid):
            return False
        # 同一页内容类失败满三次后限时退避，保留原始进度，管理员仍可手动重试。不让一个坏回包反复耗费额度。
        if await self.db.run(self._summary_paused, sid):
            sess.last_summary_ts = now
            return False
        if await self.over_budget():
            return False
        # 查提供商和预算可能让出执行权，再确认没有同会话的任务抢先开始。
        if (not await authorize() or sess.summarizing or sid in self._summing
                or len(self._auto_summaries) >= 2 or now - sess.last_summary_ts < gap):
            return False
        sess.summarizing = True
        self._auto_summaries.add(sid)

        async def work():
            try:
                if not await authorize():
                    return
                with jobs.watch(self, "summary") as outcome:
                    if outcome is not None:
                        n = await self.summarize(sid, authorize=authorize, commit_allowed=permitted)
                        if n == self.BUSY:
                            outcome[:] = ["skip", "会话被占用或授权已变更，保留原进度。"]
                        elif isinstance(n, int) and n >= 0:
                            outcome[:] = ["ok", f"已整理，更新 {n} 条记忆。"]
                        else:
                            outcome[:] = ["failed", "本轮未完成，保留整理进度。"]
            finally:
                self._auto_summaries.discard(sid)
                if sid not in self._summing:
                    sess.summarizing = False

        self.spawn(work())
        return True

    BACKLOG_JUMP = 10  # 积压超过这么多页才跳着整理
    NO_BACKLOG = -3  # 本会话已没有可回补的原文
    BUSY = -2  # summarize 的返回值：这个会话正在整理，这次没做
    # 同一页连续失败满三次后限时退避，到点自动再试，之后逐次加倍。
    RETRY_PAUSE = 6 * 3600  # 内容出错、服务商拒绝、写库失败：6、12、24 小时
    RETRY_PAUSE_MAX = 24 * 3600
    TEMP_PAUSE = 40 * 60  # 限流、超时、过载这类临时故障：40、80 分钟……最长 6 小时
    RETRY_LIMIT = 6  # 模型输出本身不可用累计到这么多次，就登记为未整理区间，继续整理后面的
    # 没有真正发出请求、不花额度的失败：只登记待处理，不计次。
    NOT_SENT = ("预算已暂停可选任务", "任务线路不可用", "任务授权已变更", "自动化任务已暂停", "线路不可用")

    def _retry_wait(self, sid, count):
        steps = 2 ** min(max(count - 3, 0), 8)
        if self.db.summary_retry_extra(sid)[1]:
            return min(self.TEMP_PAUSE * steps, self.RETRY_PAUSE)
        return min(self.RETRY_PAUSE * steps, self.RETRY_PAUSE_MAX)

    def _summary_paused(self, sid):
        """同一页连续失败满三次后按退避暂停自动整理。升级前没有时间戳的旧暂停视为可立即再试一次。"""
        first, count, ts = self.db.summary_retry(sid)
        if count < 3 or ts is None:
            return False
        if time.time() >= ts + self._retry_wait(sid, count):
            return False
        rows, _ = self.db.summary_page(sid, 150, self.BACKLOG_JUMP, readonly=True)
        return bool(rows and int(rows[0]["id"]) == first)

    def _mark_page(self, sid, start, end, why, kind):
        """登记待处理区间并按失败的性质计次。

        auth、unsent：鉴权失败、请求没发出去，不计次。
        temporary：限流、超时、过载、断网，计次并短退避，供应商恢复后自己接上，永不跳页。
        provider、local：服务商拒绝（余额、型号等）或本机写库失败，计次并长退避，永不跳页。
        content：这一页本身过不去（输出无法解析、来源全部不合格、空回包、被服务商按内容拒绝、
        处理时出错），计次并长退避；这一类单独累计到 RETRY_LIMIT 次后，把这一页登记为未整理区间，
        后面的聊天照常整理。别的失败再多也不算进这个数。"""
        with self.db.transaction():
            self.db.summary_range(sid, start, end, why, retry=kind != "auth")
            if kind in ("auth", "unsent"):
                return
            first, count, since = self.db.summary_retry(sid)
            # 2.1.2 留下的计数没有时间，也分不清当时是哪类失败，升级后从头计。
            same = first == start and since is not None
            failures = (count if same else 0) + 1
            bad = (self.db.summary_retry_extra(sid)[0] if same else 0) + (kind == "content")
            if kind == "content" and bad >= self.RETRY_LIMIT:
                # 一页坏内容只影响这一页：不再反复花额度，也不悄悄丢掉。
                self.db.summary_range(sid, start, end, "积压")
                self.db.kv_set(f"sum_fail:{sid}", "")
                self.db.kv_set(f"sum_retry211:{sid}", "")
                logger.warning(
                    f"[白饭] {sid} 编号 {start}～{end} 这一页整理已有 {bad} 次过不去（{why}），"
                    "登记为未整理区间，先继续整理后面的聊天。"
                )
                return
            mark = ":t" if kind == "temporary" else ""
            self.db.kv_set(f"sum_retry211:{sid}", f"{start}:{failures}:{int(time.time())}:{bad}{mark}")
            if failures >= 3:
                minutes = self._retry_wait(sid, failures) // 60
                wait = f"{minutes / 60:g} 小时" if minutes >= 120 and minutes % 30 == 0 else f"{minutes} 分钟"
                logger.warning(
                    f"[白饭] 同一页整理已连续失败 {failures} 次，{wait}后再自动重试，"
                    "可用 /整理记忆 立即重试。"
                )

    async def _page_retry(self, sid: str, rows, why: str, kind: str = "content") -> None:
        """只登记失败范围。即使重复失败也不把它当成已经整理的消息。"""
        start, end = int(rows[0]["id"]), int(rows[-1]["id"])
        logger.warning(f"[白饭] {sid} 记忆整理失败，编号 {start}～{end} 待处理，进度不变（{why}）")
        await self.db.run(self._mark_page, sid, start, end, why, kind)

    def _commit_page(self, sid: str, ops: list, kwargs: dict, digest: str, mood: str, new_ptr: int,
                     *, quiet: bool = False, backfill: bool = False, visible_ids: set[int] | None = None,
                     commit_allowed=None) -> dict:
        """把一页整理的结果一次写进去：记忆的改动、出处、这段的概括、心情、整理进度，是一个事务。

        哪一步写不进去就整页撤回、进度不动（异常往外抛），不会出现"内容没记上、进度却过去了"。
        来源不合格的操作只拒绝那一条；全部操作都来源不合格时才整页撤回，按内容错误重试。
        quiet=True 是没请求模型的快进（纯机器人页），不覆盖面板上的“最近一次整理”。
        （同步，放线程里跑。模型已经在外面回完了，这里只做数据库的事。）"""
        with self.db.transaction():
            if commit_allowed is not None and not commit_allowed():
                raise _PermissionChanged()
            if visible_ids and recall.page_changed(self, sid, visible_ids):
                raise _PageChanged()
            ops = behavior.summary_commit(self, sid, ops, kwargs, backfill)
            candidates = []
            if sid.startswith("g:"):
                # 根据整理时实际可见的编号限定原有更新。学习候选不能通过常规记忆写入绕过审核。
                ops = ops[:kwargs.get("max_ops", 12)]
                candidates = [op for op in ops if str(op.get("cat", "")).strip().lower() in learning.KINDS]
                ops = [op for op in ops if op not in candidates]
            stats = memory.apply_ops(self.db, ops, strict=True, **kwargs)
            checked = len(ops[:kwargs.get("max_ops", 12)])
            if not candidates and checked and stats.get("mismatch", 0) >= checked:
                raise memory.SourceMismatch()  # 一条可用的都没有：整页撤回，摘要和心情也不提前写
            if candidates and not backfill:
                stats["add"] += learning.collect_page(self, sid, candidates, kwargs.get("msg_range"))
            # 补老消息只补记忆，不把旧心情、旧话题当作当前状态。
            if digest and not backfill:
                self.db.add_digest(sid, digest)
            if mood and not backfill:
                self.db.kv_set(
                    "mood", json.dumps({"text": mood, "ts": time.time(), "sid": sid}, ensure_ascii=False)
                )
            if kwargs.get("msg_range"):
                self.db.summary_range(sid, *kwargs["msg_range"])
            if backfill:
                # 旧页可能还在主进度之前（后续页已成功），也可能刚被跳过。
                ptr = int(self.db.kv_get(f"sum_ptr:{sid}") or 0)
                if new_ptr > ptr:
                    self.db.kv_set(f"sum_ptr:{sid}", str(new_ptr))
            else:
                self.db.kv_set(f"sum_ptr:{sid}", str(new_ptr))
                self.db.kv_set(f"sum_fail:{sid}", "")
                self.db.kv_set(f"sum_retry211:{sid}", "")
            # 只保留最近一次成功提交的计数。与整理进度一起提交，不复制会话、姓名或原文。
            if not quiet:
                counts = {k: stats.get(k, 0) for k in ("add", "update", "delete", "stale")}
                self.db.kv_set("summary_last", json.dumps(dict(ts=time.time(), **counts)))
            # 写入在工作线程执行，若此时收到撤回，清理任务还在等锁，最后再核对一次内存标记。
            if visible_ids and recall.page_recalled(self, visible_ids):
                raise _PageChanged()
            if commit_allowed is not None and not commit_allowed():
                raise _PermissionChanged()
        return stats

    @job_settings
    async def summarize(self, sid: str, limit: int = 150, *, backfill: bool = False, authorize=None, commit_allowed=None) -> int:
        """整理一个会话里还没消化的消息。返回改动的记忆条数，-1 表示没成。"""
        # 先占位再干活，查和占之间没有等待：手动 /整理记忆 和后台自动整理撞上时，后到的直接退出，
        # 不会两边各调一次模型、各推一次进度
        if sid in self._summing:
            return self.BUSY
        self._summing.add(sid)
        sess = self.get_sess(sid)
        sess.summarizing = True
        rows = []
        committed = False
        requested = False

        async def retry(reason, kind="content"):
            if backfill:
                logger.warning(f"[白饭] {sid} 补整理失败，积压记录保留（{reason}）")
            else:
                await self._page_retry(sid, rows, reason, kind)

        try:
            if authorize is not None and not await authorize():
                return self.BUSY
            if backfill:
                rows = await self.db.run(self.db.summary_backlog_page, sid, limit)
                if not rows:
                    return self.NO_BACKLOG
                skipped = None
            else:
                rows, skipped = await self.db.run(self.db.summary_page, sid, limit, self.BACKLOG_JUMP)
            if skipped:
                backlog, first, last = skipped
                logger.warning(
                    f"[白饭] {sid} 积压 {backlog} 条，跳过编号 {first}～{last}，已登记待处理。"
                    f"从最近 {len(rows)} 条接着整理"
                )
            rows = await self.db.run(self._visible_history, rows, redact=True)
            rows = recall.redact(self, rows)
            # 已遗忘而略去的人话不算可整理的发言，只保留页边界。
            humans = [r for r in rows if not r["is_bot"] and str(r["text"] or "").strip() != "[已略去]"]
            if not backfill and len(humans) < 4 and len(rows) < limit:
                return 0  # 只让未满页的零星发言等待下一批
            if not humans:
                # 满页全是机器人播报或已略去的话，不请求模型。仅核销本页，保留之前已登记的积压区间。
                if rows:
                    if authorize is not None and not await authorize():
                        return self.BUSY
                    new_ptr = int(rows[-1]["id"])
                    await self.db.run(
                        self._commit_page, sid, [], dict(scope="public" if sid.startswith("g:") else "private",
                            src=sid, today="", allowed_ids=set(), valid_uids=set(),
                            msg_range=(int(rows[0]["id"]), new_ptr)), "", "", new_ptr, quiet=True, backfill=backfill,
                        commit_allowed=commit_allowed,
                    )
                    committed = True
                    if not backfill:
                        sess.pending = await self.db.run(self.db.count_after, sid, new_ptr)
                return 0
            visible_ids = {int(r["id"]) for r in humans} if recall.on(self) else None
            await self.stickers.load()
            await self._load_people()
            today = day_str(rows[-1]["ts"] if backfill else time.time(), self.tz_hours)
            ttl = max(self.cf("memory", "ttl_days", 5), 0.5)
            common = dict(
                src=sid, today=today, ttl_days=ttl,
                speakers={i: "bot" if row["is_bot"] else str(row["uid"])
                          for i, row in enumerate(rows, 1)
                          if str(row["text"] or "").strip() not in ("", "[已略去]")},
                stamps={i: float(row["ts"] or 0) for i, row in enumerate(rows, 1)},
                keep_user=max(self.ci("memory", "max_per_person", 40), 10),
                keep_group=max(self.ci("memory", "max_group", 80), 10),
            )  # fmt: skip

            # 只有本页确有机器人发言时，才提示模型提取自己的生活经历。
            record_life = not backfill and "bot" in common["speakers"].values() and self.life_on()
            if sid.startswith("g:"):
                gid = sid[2:]
                counts: dict[str, int] = {}
                for r in humans:
                    counts[r["uid"]] = counts.get(r["uid"], 0) + 1
                top = sorted(counts, key=counts.get, reverse=True)[:8]
                cards = []
                for uid in top:
                    mem = await self.db.run(self.db.list_memories, f"u:{uid}", ("public",), 12)
                    cards.append((uid, self.names.get(uid, uid), mem))
                group_rows = await self.db.run(
                    self.db.list_memories, f"g:{gid}", ("public",), 125
                )
                group_rows = [row for row in group_rows if row["cat"] not in learning.KINDS][:25]
                settings = await self.db.run(learning.load, self.db, sid)
                prompt, allowed = memory.build_group_prompt(
                    rows, cards, group_rows, self.names, self.stickers.display, today,
                    life=record_life, backfill=backfill, collect=settings["collect"],
                )  # fmt: skip
                if not backfill and settings["collect"] and settings["excluded"]:
                    omit = sorted(set(counts).intersection(settings["excluded"]))
                    if omit:
                        prompt += "\n以下群友已退出学习，不把他们的话提取为群梗或句式：" + "、".join(omit)
                shown = [r for _, _, mem in cards for r in mem] + list(group_rows)
                kwargs = dict(
                    scope="public", allowed_ids=allowed, valid_uids=set(counts),
                    group_subject=f"g:{gid}", max_ops=12, life=record_life,
                    **common,
                )  # fmt: skip
            else:
                uid = sid[2:]
                private_rows = await self.db.run(
                    self.db.list_memories, f"u:{uid}", ("private",), 20
                )
                public_rows = await self.db.run(
                    self.db.list_memories, f"u:{uid}", ("public",), 12
                )
                prompt, allowed = memory.build_private_prompt(
                    rows, self.names.get(uid, uid), private_rows, public_rows,
                    self.stickers.display, today, life=record_life, backfill=backfill,
                )  # fmt: skip
                shown = list(private_rows) + list(public_rows)
                kwargs = dict(
                    scope="private", allowed_ids=allowed, valid_uids={uid},
                    default_uid=uid, max_ops=8, life=record_life, **common,
                )  # fmt: skip
            # 给模型看的时候每条记忆的样子：等它回话的这会儿被别处（做梦、指令）改过的，回来不照旧决定动它
            stamp = self._life_stamp()
            kwargs["read_at"] = time.time()
            kwargs["snapshot"] = {
                int(r["id"]): (float(r["updated"]), int(r["archived"])) for r in shown
            }

            if backfill:
                kwargs.update(allowed_ids=set(), add_only=True, life=False)
            prompt = await behavior.summary_rules(self, sid, sess, prompt, backfill)
            if authorize is not None and not await authorize():
                return self.BUSY
            requested = True
            text = await self.llm.chat(
                "记忆整理",
                prompt,
                memory.SUMMARY_SYSTEM,
                umo=sess.umo or None,
                provider_id=str(self.c("memory", "provider_id", "") or "").strip(),
                **({"authorize": authorize} if authorize is not None else {}),
            )
            if authorize is not None and not await authorize():
                return self.BUSY
            if not text:
                from ...modules.route.dispatch_rules import retryable
                kind = getattr(text, "error_kind", "")
                if getattr(text, "auth_error", False):
                    nature = "auth"
                elif kind in self.NOT_SENT:
                    nature = "unsent"
                elif kind and retryable(kind):
                    nature = "temporary"
                elif kind in ("", "响应为空", "内容被拒"):
                    # 什么都没回，或者这一页的内容被服务商拒收：换个时间重发多半还是一样，算这一页的问题。
                    nature = "content"
                else:
                    # 其余有明确报错的是服务商那边的问题（余额、型号等），修好之前哪一页都一样。
                    nature = "provider"
                await retry(kind or "模型未返回内容", nature)
                return -1
            parsed = memory.parse_ops(text, behavior.summary_cats(self, backfill))
            if not parsed["ok"]:
                # 错误回包可能含有密钥或聊天内容，只保留固定分类。
                if hasattr(self.llm, "note_failure"):
                    self.llm.note_failure("记忆整理", "输出无法解析")
                await retry("输出无法解析")
                return -1
            # 停用生活不影响正常的聊天记忆整理，仅放弃这次生活线索的写回。
            kwargs["life"] = kwargs["life"] and stamp is not None and stamp == self._life_stamp()
            kwargs["msg_range"] = (int(rows[0]["id"]), int(rows[-1]["id"]))
            new_ptr = int(rows[-1]["id"])
            try:
                stats = await self.db.run(
                    self._commit_page, sid, parsed["ops"], kwargs, parsed["digest"], parsed["mood"],
                    new_ptr, backfill=backfill, visible_ids=visible_ids, commit_allowed=commit_allowed,
                )  # fmt: skip
            except _PermissionChanged:
                return self.BUSY
            except _PageChanged:
                logger.info(f"[白饭] {sid} 整理期间有消息撤回或过期，本页留待下一轮重新读取")
                return 0
            except memory.SourceMismatch:
                # 所有操作的来源都不合格时整页已回滚，下一次仍按原边界尝试，连续失败三次后限时退避。
                await retry("整理结果来源行号缺失或不匹配")
                return -1
            except Exception as e:
                reason = f"写库失败（{type(e).__name__}）"
                if hasattr(self.llm, "note_failure"):
                    self.llm.note_failure("记忆整理", reason)
                # 写不进库是本机的问题，不是这一页的问题：照样限时退避，但不把这页登记成积压跳过。
                await retry(reason, "local")
                return -1
            committed = True
            if not backfill:
                sess.pending = await self.db.run(self.db.count_after, sid, new_ptr)
            changed = stats["add"] + stats["update"] + stats["delete"]
            logger.info(
                f"[白饭] {sid} 整理了 {len(rows)} 条消息：新增 {stats['add']}、"
                f"更新 {stats['update']}、删除 {stats['delete']}"
                + (f"；有 {stats['stale']} 处因为记忆刚被别处改过没动" if stats.get("stale") else "")
            )
            return changed
        except _PermissionChanged:
            return self.BUSY
        except asyncio.CancelledError:
            raise
        except Exception as e:
            reason = f"整理异常（{type(e).__name__}）"
            if hasattr(self.llm, "note_failure"):
                self.llm.note_failure("记忆整理", reason)
            if rows and not committed:
                try:
                    # 磁盘、数据库出错是本机的问题，不跳页；别的异常多半是这一页的数据触发的。
                    local = isinstance(e, (OSError, sqlite3.Error))
                    await retry(reason, "local" if local else "content")
                except Exception as exc:
                    logger.warning(f"[白饭] {sid} 无法登记待处理区间（{type(exc).__name__}）")
            else:
                logger.warning(f"[白饭] {sid} {reason}")
            return -1
        finally:
            self._summing.discard(sid)
            sess.summarizing = False
            if not backfill and (requested or not committed):
                sess.last_summary_ts = time.time()  # 没请求模型的快进（纯机器人页）不占用自动整理的冷却
