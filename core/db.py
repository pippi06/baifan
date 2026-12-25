"""底座：一个 SQLite 文件装下所有东西。

表：
  messages  聊天记录（群和私聊都在这，sid 区分会话）
  people    见过的人（昵称、和机器人聊过多少次）
  memories  记忆（印象卡的每一条、群里的梗和旧事）
  digests   每段对话整理时顺手写的一两句概括
  images    见过的图片/表情包（描述、分类、是否入库）
  usage     模型用量
  kv        零碎状态
  vectors   记忆的向量（按意思找记忆用；没配嵌入模型时是空的）
  origins   记忆的出处（出自哪段聊天；做梦时由哪几条合并、归纳而来）
  pins      他明确让记的记忆（/记住、/改记忆）：模型不能改、不能删、不会被挤掉
  forgotten 他让忘掉的事：之后聊天里再出现也不重新记

所有方法都是同步的，主程序通过 `await db.run(db.xxx, ...)` 丢到线程里跑。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path

from .store_decision import DECISION_DDL, DecisionStore
from .store_growth import GROWTH_DDL, GrowthStore
from .store_media import IMAGE_FIELDS as IMAGE_FIELDS, MediaStore
from .store_memory import MEMORY_FIELDS as MEMORY_FIELDS, MemoryStore, _parent_ids
from .store_messages import MessageStore
from .store_reach import REACH_DDL, ReachStore
from .store_schema import SCHEMA, enable_incremental_vacuum
from .store_tells import KEEP_DAYS, TELL_DDL, TellStore
from .store_topics import TOPIC_DDL, TopicStore
from .store_usage import UsageStore

# 2.4.0 新功能的表。话题、成长、候选引用记忆都写这张关联表。用户让忘的（/忘记、面板遗忘）在 ON_FORGET 里
# 按记忆编号级联作废（behavior_unlink）；整理模型、做梦删掉的只解除关联（behavior_sweep，每日清理和启动时）。
MEM_LINKS_DDL = (
    "CREATE TABLE IF NOT EXISTS bf_mem_links (owner TEXT NOT NULL, oid INTEGER NOT NULL, mid INTEGER NOT NULL, "
    "PRIMARY KEY (owner, oid, mid))",
    "CREATE INDEX IF NOT EXISTS bf_mem_links_mid ON bf_mem_links (mid)",
)
BEHAVIOR_DDL = MEM_LINKS_DDL + DECISION_DDL + TOPIC_DDL + GROWTH_DDL + REACH_DDL + TELL_DDL
# 升级前整库备份没做成的库：路径 → 原因。只在本进程有效，下次启动重新备份后再建表。
BEHAVIOR_HOLD: dict[str, str] = {}
# 明确关联的派生记录在遗忘事务里立即抹去原文。终态候选保留原状态，用于防重和人工核对。
_LINKED = (
    ("topic", "bf_open_topics", "status='forgotten', close_reason='', summary='', match_key=''",
     "status NOT IN ('ignored','forgotten')"),
    ("reach", "bf_reach_queue", "reason='', updated=CASE WHEN status IN ('pending','claimed') THEN 0 ELSE updated END, "
     "status=CASE WHEN status IN ('pending','claimed') THEN 'dropped' ELSE status END",
     "status IN ('pending','claimed') OR reason != ''"),
    ("growth", "bf_growth", "status='reverted', decided_by='forgotten', before='', after='', reason=''",
     "decided_by != 'forgotten'"),
)


def origin_graph(rows):
    """在调用方允许的记录内核对归纳链。返回不能使用的编号及原因、被引用的父编号。

    先走完所有来源明确的分支，未能走完的环和下游也一并隔离。旧记录的编号
    顺序不一定等于整理顺序，不能靠编号大小猜测先后，也不需要递归深度上限。
    """
    domains, blocked, refs = {}, {}, {}
    for row in rows:
        mid = row["id"]
        domains[mid] = row["subject"], row["scope"]
        if row["cat"] in ("style", "meme"):
            blocked[mid] = "seed"
            continue
        parents = _parent_ids(row["from_ids"])
        if parents is None or (not parents and (row["src"] == "dream" or row["derived"])):
            blocked[mid] = "missing"
        elif parents:
            refs[mid] = set(parents)
    children, waiting = {}, {}
    for child, parents in refs.items():
        if any(domains.get(i) != domains[child] for i in parents):
            blocked[child] = "missing"
            continue
        waiting[child] = len(parents)
        for parent in parents:
            children.setdefault(parent, []).append(child)
    ready = [mid for mid in children if mid not in waiting]
    while ready:
        parent = ready.pop()
        for child in children.get(parent, ()):
            if blocked.get(parent) in ("seed", "saying"):
                blocked[child] = "saying"
            elif parent in blocked:
                blocked.setdefault(child, "missing")
            waiting[child] -= 1
            if not waiting[child]:
                del waiting[child]
                ready.append(child)
    for mid in waiting:
        blocked[mid] = "missing"
    return blocked, children.keys()


class Database(DecisionStore, TopicStore, GrowthStore, ReachStore, TellStore,
               MessageStore, MemoryStore, MediaStore, UsageStore):
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()  # 可重入：事务里还要调下面那些各自加锁的方法
        # 只有事件循环改动此集合。取消等待者不会停掉已经提交给线程的操作。
        self._pending: set[asyncio.Task] = set()
        # 单连接只有一个数据库锁。让多余的操作在事件循环里等，不占满宿主线程池。
        self._slots = asyncio.Semaphore(4)
        self._closing = False
        self._drain: asyncio.Task | None = None
        self._metrics_lock = threading.Lock()
        self._running = self._calls = self._errors = self._slow = 0
        self._work_ns = self._queue_ns = self._max_ns = 0
        self._detail: deque[int] | None = None
        self._on_commit = []  # 只发布真正提交的快照，回滚到保存点时一并撤销登记
        self._tx = 0  # 事务嵌套了几层；大于 0 时各方法不自己提交，等事务结束一起提交
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        try:
            self._initialize()
        except BaseException:
            # 初始化中断时构造者拿不到实例，不能把连接与写锁留给垃圾回收。
            self._conn.close()
            raise

    def _initialize(self):
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            enable_incremental_vacuum(self._conn)
            self._conn.execute("PRAGMA journal_mode=WAL")
            # WAL 下用 NORMAL 是安全的（断电最多丢最后一次提交，不会坏库），每次提交不用完整刷盘
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
            self._conn.isolation_level = None
        with self.transaction():
            # 保留旧库的原状态和文件。来源未知的已通过图片仍可用，管理员可私聊复查。
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(images)")}
            if "origin" not in columns:
                self._conn.execute("ALTER TABLE images ADD COLUMN origin TEXT NOT NULL DEFAULT 'unknown'")
            if "vision_ok" not in columns:
                self._conn.execute("ALTER TABLE images ADD COLUMN vision_ok INTEGER NOT NULL DEFAULT 0")
            # 必须先补齐旧图片库缺失的 origin 列。
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_bf_seen_expiry ON images(last_ts) "
                               "WHERE status='seen' AND origin='group' AND path=''")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_bf_forgotten_ts ON forgotten(ts)")
            # 旧版里 /改记忆 和 /忘记 撞车时，已删的记忆可能留下钉住标记。
            self._conn.execute("DELETE FROM pins WHERE mem_id NOT IN (SELECT id FROM memories)")
            # 他明确让记的（/记住、/改记忆）不该过期：早先手改过的短期记忆还带着旧的到期时间，补上
            self._conn.execute(
                "UPDATE memories SET tier = 'long', expires = 0, archived = 0 "
                "WHERE id IN (SELECT mem_id FROM pins) AND (tier != 'long' OR expires != 0)"
            )
            self._index_group_origins()
            self._ensure_behavior()
            # 只保留回答连续生活时的消息编号，不复制任何正文。随原消息清理。
            self._living_turns = self._conn.execute(
                "SELECT 1 FROM kv WHERE key GLOB 'living:turn:*' LIMIT 1").fetchone() is not None
            self._conn.execute("""CREATE TEMP TRIGGER IF NOT EXISTS bf_living_turn_cleanup
                AFTER DELETE ON messages BEGIN
                    DELETE FROM kv WHERE key = 'living:turn:' || OLD.id;
                END""")

    def _ensure_behavior(self) -> None:
        """建 2.4.0 新表、临时触发器并清孤儿。失败只撤回这一段，库和其余功能保持 2.3.2 原样。

        不用 executescript：它会先提交外层事务。全部是普通表和索引，持久触发器、视图会让整库备份失败。"""
        self.behavior_ready = False
        self.behavior_note = BEHAVIOR_HOLD.get(str(self.path.resolve()), "")
        if self.behavior_note:
            return
        try:
            with self.transaction():
                for sql in BEHAVIOR_DDL:
                    self._conn.execute(sql)
                self._behavior_triggers()
                self._behavior_orphans()
                if self.kv_get("bhv:schema") != "1":
                    self.kv_set("bhv:schema", "1")
        except sqlite3.Error as exc:
            self.behavior_note = f"新功能数据表未建成（{type(exc).__name__}），新功能保持关闭。"
            return
        self.behavior_ready = True

    def _behavior_triggers(self) -> None:
        # 与 bf_card_erase 同样随连接重建，不进备份。删记忆不在这里级联：删的来源分不清（用户遗忘还是整理模型删），
        # 由 ON_FORGET（behavior_unlink）和每日清理、启动时的 behavior_sweep 分别处理。
        self._conn.execute("CREATE TEMP TRIGGER IF NOT EXISTS bf_topic_erase AFTER DELETE ON main.bf_open_topics BEGIN "
                           "DELETE FROM bf_topic_events WHERE topic_id=OLD.id; "
                           "DELETE FROM bf_mem_links WHERE owner='topic' AND oid=OLD.id; END")
        for owner, table, _, _ in _LINKED[1:]:
            self._conn.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS bf_{owner}_erase AFTER DELETE ON main.{table} BEGIN "
                               f"DELETE FROM bf_mem_links WHERE owner='{owner}' AND oid=OLD.id; END")

    def _behavior_orphans(self) -> None:
        """启动时：清掉失主的链接和事件；指向已不存在记忆的链接（降回 2.3.2 期间删的、整理模型删的）按
        behavior_sweep 处理，是用户让忘的那件事才作废。"""
        for owner, table, _, _ in _LINKED:
            self._conn.execute(f"DELETE FROM bf_mem_links WHERE owner='{owner}' AND oid NOT IN (SELECT id FROM {table})")
        self._conn.execute("DELETE FROM bf_mem_links WHERE owner NOT IN ('topic','reach','growth')")
        self._conn.execute("DELETE FROM bf_topic_events WHERE topic_id NOT IN (SELECT id FROM bf_open_topics)")
        from .behavior import link_gone  # 功能模块导入时登记了各自的比对方法
        self.behavior_sweep(lambda owner, oid: link_gone(self, owner, oid))

    def _void_linked(self, owner: str, ids) -> int:
        table, mark, live = next((t, m, lv) for o, t, m, lv in _LINKED if o == owner)
        n = 0
        ids = sorted({int(i) for i in ids})
        for i in range(0, len(ids), 400):
            part = ids[i:i + 400]
            n += self._exec_count(f"UPDATE {table} SET {mark} WHERE ({live}) AND id IN ({','.join('?' * len(part))})",
                                  tuple(part))
        return n

    def behavior_unlink(self, mids) -> int:
        """用户让忘的记忆（/忘记、面板遗忘，ON_FORGET 里调用）：引用了它们的话题、候选、成长条目作废，链接清掉。"""
        mids = sorted({int(m) for m in mids})
        if not mids:
            return 0
        n = 0
        with self.transaction():
            marks = ",".join("?" * len(mids))
            for owner, _, _, _ in _LINKED:
                ids = [r["oid"] for r in self._all(f"SELECT DISTINCT oid FROM bf_mem_links WHERE owner = ? "
                                                    f"AND mid IN ({marks})", (owner, *mids))]
                n += self._void_linked(owner, ids)
            self._exec_count(f"DELETE FROM bf_mem_links WHERE mid IN ({marks})", tuple(mids))
        return n

    def behavior_sweep(self, gone) -> int:
        """指向已不存在记忆的链接：gone(owner, oid) 认定这条的内容就是用户让忘掉的事（比对 forgotten_texts，
        盖住降回 2.3.2 期间 /忘记 的情况）才作废；整理模型、做梦删掉的只解除关联，条目照旧。没有这种链接时只读不写。"""
        rows = self._all("SELECT DISTINCT owner, oid FROM bf_mem_links WHERE mid NOT IN (SELECT id FROM memories)")
        if not rows:
            return 0
        n = 0
        with self.transaction():
            for owner, _, _, _ in _LINKED:
                n += self._void_linked(owner, [r["oid"] for r in rows if r["owner"] == owner and gone(owner, r["oid"])])
            self._exec_count("DELETE FROM bf_mem_links WHERE mid NOT IN (SELECT id FROM memories)")
        return n

    def behavior_expiry(self, now: float, log_days: int, cutoff_day: str) -> list[tuple[str, str, str, tuple]]:
        """每日清理的范围：(表, 名称, 条件, 参数)。后台清理和自动化面板的预览、执行共用这一份。"""
        day = 86400
        if not self.behavior_ready:
            return []
        return [
            ("bf_decision_logs", "决策日志", "ts < ? OR id <= (SELECT id FROM bf_decision_logs ORDER BY id DESC "
             "LIMIT 1 OFFSET 20000)", (now - log_days * day,)),
            ("bf_open_topics", "未完话题", "status = 'forgotten' OR (status IN ('done','stopped','expired') "
             "AND updated < ?) OR (status = 'ignored' AND updated < ?)", (now - 90 * day, now - 365 * day)),
            ("bf_growth", "成长记录", "(status IN ('rejected','reverted') AND decided_at < ?) OR decided_by = 'forgotten'",
             (now - 180 * day,)),
            # 各人格只排名一次。快照按时间与编号，反思按编号；保留旧版的 AND/OR 区别。
            ("bf_growth_snapshots", "成长快照", "ts < ? AND id IN (SELECT id FROM ("
             "SELECT id, ROW_NUMBER() OVER (PARTITION BY persona ORDER BY ts DESC, id DESC) AS pos "
             "FROM bf_growth_snapshots) WHERE pos > 30)", (now - 7 * day,)),
            ("bf_reflections", "反思记录", "ts < ? OR id IN (SELECT id FROM ("
             "SELECT id, ROW_NUMBER() OVER (PARTITION BY persona ORDER BY id DESC) AS pos "
             "FROM bf_reflections) WHERE pos > 500)", (now - 90 * day,)),
            # 已发、待核对的候选和联系记录一样留 90 天：「这件事说过了」的防重和待核对挡同一件事都靠这些行。
            ("bf_reach_queue", "联系候选", "(status NOT IN ('pending','claimed','sent','uncertain') AND updated < ?) "
             "OR (status IN ('sent','uncertain') AND updated < ?)", (now - 7 * day, now - 90 * day)),
            ("bf_reach_log", "联系记录", "ts < ?", (now - 90 * day,)),
            ("bf_tells", "判断对照", "ts < ?", (now - KEEP_DAYS * day,)),
            ("kv", "行为统计", "key >= 'bhv:day:' AND key < ?", ("bhv:day:" + cutoff_day,)),
        ]

    def behavior_purge(self, now: float, log_days: int, cutoff_day: str) -> int:
        n = 0
        with self.transaction():
            for table, _, where, args in self.behavior_expiry(now, log_days, cutoff_day):
                n += self._exec_count(f"DELETE FROM {table} WHERE {where}", args)
        return n

    def _index_group_origins(self) -> None:
        """旧版的梦境可能由群梗归纳出普通事件。在当前连接隔离它们，不改原始记录。

        只沿原库已有的编号关系走。父记录缺失时不再把它的衍生内容用于聊天。
        本版梦境输入已经排除这些记录。回退后再升级会重建临时索引。
        """
        self._conn.execute("CREATE TEMP TABLE bf_saying_derivatives (mid INTEGER PRIMARY KEY, reason TEXT NOT NULL)")
        # 批量拒绝时多数旧说法没有衍生条目。先按主键查有无后代，避免每删一条就重扫整群。
        self._conn.execute("CREATE TEMP TABLE bf_group_parents (mid INTEGER PRIMARY KEY)")
        # 临时视图和触发器随数据库连接重建，备份不携带代码。删除正文时同步销毁标识和轨迹。
        self._conn.execute("CREATE TEMP VIEW bf_card_limited AS "
                           "SELECT mid FROM bf_card_rules WHERE paused<>0 OR only_sid<>''")
        self._conn.execute("CREATE TEMP TRIGGER IF NOT EXISTS bf_card_erase AFTER DELETE ON main.memories "
                           "BEGIN DELETE FROM bf_card_rules WHERE mid=OLD.id; "
                           "DELETE FROM bf_card_stats WHERE mid=OLD.id; "
                           "DELETE FROM bf_card_events WHERE mid=OLD.id; END")
        for table in ("bf_card_rules", "bf_card_stats", "bf_card_events"):
            self._conn.execute(f"DELETE FROM {table} WHERE mid NOT IN (SELECT id FROM memories)")
        self._conn.execute(
            "CREATE TEMP VIEW bf_ordinary AS SELECT * FROM memories "
            "WHERE id NOT IN (SELECT mid FROM bf_card_limited) AND "
            "cat NOT IN ('style','meme') AND id NOT IN (SELECT mid FROM bf_saying_derivatives)"
        )
        self._refresh_group_origins()

    def _refresh_group_origins(self, subject=None) -> None:
        """只更新本次变动的群，和原记录同事务回滚。"""
        with self.transaction():
            self._rebuild_group_origins(subject)

    def _rebuild_group_origins(self, subject):
        where, args = "m.subject LIKE 'g:%'", ()
        if subject is None:
            self._conn.execute("DELETE FROM bf_saying_derivatives")
            self._conn.execute("DELETE FROM bf_group_parents")
        else:
            where, args = "m.subject=?", (subject,)
            self._conn.execute("DELETE FROM bf_saying_derivatives WHERE mid IN "
                               "(SELECT id FROM memories WHERE subject=?)", args)
            self._conn.execute("DELETE FROM bf_group_parents WHERE mid IN "
                               "(SELECT id FROM memories WHERE subject=?)", args)
        sql = ("SELECT m.id,m.subject,m.scope,m.cat,m.src,o.from_ids,o.derived FROM memories m "
               "LEFT JOIN origins o ON m.id=o.mem_id WHERE " + where)
        blocked, referenced = origin_graph(self._conn.execute(sql, args))
        isolated = ((mid, reason) for mid, reason in blocked.items() if reason != "seed")
        self._conn.executemany("INSERT INTO bf_saying_derivatives VALUES (?,?)", isolated)
        self._conn.executemany("INSERT INTO bf_group_parents VALUES (?)", ((i,) for i in referenced))

    @contextmanager
    def serialized(self):
        """让一组同步数据库操作连续执行，各条事务仍可独立提交和回滚。"""
        with self._lock:
            yield self

    @contextmanager
    def transaction(self):
        """把几步写入包成一件事：要么全成，要么全不成。

        里面照常调用 add_memory、update_memory 这些方法，它们在事务里不各自提交。
        中途抛异常就全部撤回，再把异常抛出去。可以嵌套，最外层结束时才提交。
        整个事务期间占着锁，别的线程的读写等它结束；所以里面只做数据库的事，不要等模型、等网络。"""
        with self._lock:
            nested = self._tx > 0
            point = f"baifan_{self._tx}"
            self._conn.execute(f"SAVEPOINT {point}" if nested else "BEGIN IMMEDIATE")
            self._tx += 1
            callbacks = len(self._on_commit)
            try:
                yield self
                if nested:
                    self._conn.execute(f"RELEASE {point}")
                else:
                    self._conn.commit()
            except BaseException:
                del self._on_commit[callbacks:]
                if self._conn.in_transaction:
                    if nested:
                        self._conn.execute(f"ROLLBACK TO {point}")
                        self._conn.execute(f"RELEASE {point}")
                    else:
                        self._conn.rollback()
                raise
            finally:
                self._tx -= 1
            if not nested and self._on_commit:
                ready, self._on_commit = self._on_commit, []
                for publish in ready:
                    publish()

    def after_commit(self, publish):
        """供事务内登记纯内存快照赋值，外层提交成功后、释放库锁前执行。"""
        if not self._tx:
            raise RuntimeError("只能在事务中登记快照")
        self._on_commit.append(publish)

    async def run(self, fn, *args, **kwargs):
        """已接收的操作包括排队中的写入。取消等待者不会取消写入或关闭。"""
        if fn == self.close:
            self._closing = True
            if self._drain is None:
                self._drain = asyncio.create_task(self._drain_and_close())
                self._drain.add_done_callback(self._finished)
            return await asyncio.shield(self._drain)
        if self._closing:
            raise RuntimeError("白饭数据库正在关闭")

        task = asyncio.create_task(self._dispatch(time.perf_counter_ns(), fn, args, kwargs))
        self._pending.add(task)
        task.add_done_callback(self._finished)
        return await asyncio.shield(task)

    async def _drain_and_close(self):
        if self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)
        await asyncio.to_thread(self.close)

    async def _dispatch(self, queued, fn, args, kwargs):
        async with self._slots:
            return await asyncio.to_thread(self._measure, queued, fn, args, kwargs)

    def _measure(self, queued, fn, args, kwargs):
        started = time.perf_counter_ns()
        with self._metrics_lock:
            self._running += 1
        failed = True
        try:
            result = fn(*args, **kwargs)
            failed = False
            return result
        finally:
            elapsed = time.perf_counter_ns() - started
            with self._metrics_lock:
                self._running -= 1
                self._calls += 1
                self._errors += int(failed)
                self._queue_ns += started - queued
                self._work_ns += elapsed
                self._slow += int(elapsed >= 100_000_000)
                self._max_ns = max(self._max_ns, elapsed)
                if self._detail is not None:
                    self._detail.append(elapsed)

    def set_performance_detail(self, enabled: bool) -> None:
        """只保留耗时。关闭即清空样本，重复开启不会重置窗口。"""
        with self._metrics_lock:
            if enabled and self._detail is None:
                self._detail = deque(maxlen=100)
            elif not enabled:
                self._detail = None

    def performance_snapshot(self) -> dict:
        """按 db.run 调用统计。执行耗时包含等待库锁，单次调用可能包括多条 SQL。"""
        with self._metrics_lock:
            values = sorted(self._detail or ())
            n = self._calls
            return {
                "calls": n, "errors": self._errors, "pending": len(self._pending),
                "running": self._running, "slow": self._slow,
                "queue_ms": round(self._queue_ns / n / 1e6, 2) if n else None,
                "work_ms": round(self._work_ns / n / 1e6, 2) if n else None,
                "max_ms": round(self._max_ns / 1e6, 2) if n else None,
                "detail": self._detail is not None, "samples": len(values),
                "p95_ms": round(values[(len(values) * 95 - 1) // 100] / 1e6, 2) if values else None,
            }

    def _finished(self, task: asyncio.Task) -> None:
        self._pending.discard(task)
        # 即使外层等待者已经取消也取走异常。其它调用者仍会收到相同的异常。
        failed = task.cancelled() or task.exception() is not None
        if failed and task is self._drain:
            # 允许再次明确请求关闭，但不接纳新操作。
            self._drain = None

    def close(self) -> None:
        """同步使用者自行确保没有在途任务；异步使用 await db.run(db.close)。"""
        self._closing = True
        with self._lock:
            self._conn.close()

    # ---------- 内部 ----------

    def _exec(self, sql: str, params: tuple = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.lastrowid or 0

    def _exec_count(self, sql: str, params: tuple = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.rowcount or 0

    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()):
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    # ---------- kv ----------

    def kv_get(self, key: str, default: str = "") -> str:
        row = self._one("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def kv_delete(self, keys) -> None:
        with self.transaction():
            for key in keys:
                self._exec("DELETE FROM kv WHERE key = ?", (key,))

    def kv_prefix(self, prefix: str) -> dict[str, str]:
        rows = self._all(
            "SELECT key, value FROM kv WHERE key >= ? AND key < ?",
            (prefix, prefix + "￿"),
        )
        return {r["key"]: r["value"] for r in rows}
