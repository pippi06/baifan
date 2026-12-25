"""娱乐插件自己的小数据库：发言计数、语录、抽卡记录。

只记"谁在哪天发了几条"，不存聊天内容。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path

from . import fun

SCHEMA = """
CREATE TABLE IF NOT EXISTS counts (
    gid   TEXT NOT NULL,
    day   TEXT NOT NULL,
    uid   TEXT NOT NULL,
    name  TEXT NOT NULL,
    c     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (gid, day, uid)
);
CREATE TABLE IF NOT EXISTS hours (
    gid   TEXT NOT NULL,
    day   TEXT NOT NULL,
    hour  INTEGER NOT NULL,
    c     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (gid, day, hour)
);
CREATE TABLE IF NOT EXISTS quotes (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    gid     TEXT NOT NULL,
    uid     TEXT NOT NULL,
    name    TEXT NOT NULL,
    text    TEXT NOT NULL,
    saver   TEXT NOT NULL,
    ts      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quotes_gid ON quotes (gid);
CREATE TABLE IF NOT EXISTS gacha (
    gid     TEXT NOT NULL,
    uid     TEXT NOT NULL,
    name    TEXT NOT NULL,
    pulls   INTEGER NOT NULL DEFAULT 0,
    tops    INTEGER NOT NULL DEFAULT 0,
    pity    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (gid, uid)
);
CREATE TABLE IF NOT EXISTS collection (
    gid TEXT NOT NULL, uid TEXT NOT NULL, card TEXT NOT NULL,
    copies INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(gid, uid, card)
);
CREATE TABLE IF NOT EXISTS pending_quotes (
    id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    async def run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _exec(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(sql, params)
            return cur.lastrowid or 0

    def _count(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(sql, params)
            return cur.rowcount or 0

    def _all(self, sql: str, params: tuple = ()):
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

    def kv_prefix(self, prefix: str) -> dict[str, str]:
        rows = self._all(
            "SELECT key, value FROM kv WHERE key >= ? AND key < ?",
            (prefix, prefix + "￿"),
        )
        return {r["key"]: r["value"] for r in rows}

    # ---------- 发言计数 ----------

    def bump(self, gid: str, day: str, hour: int, uid: str, name: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO counts (gid, day, uid, name, c) VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT(gid, day, uid) DO UPDATE SET c = c + 1, name = excluded.name",
                (gid, day, uid, name),
            )
            self._conn.execute(
                "INSERT INTO hours (gid, day, hour, c) VALUES (?, ?, ?, 1) "
                "ON CONFLICT(gid, day, hour) DO UPDATE SET c = c + 1",
                (gid, day, hour),
            )

    def rank(self, gid: str, days: list[str], limit: int = 10):
        marks = ",".join("?" * len(days))
        return self._all(
            f"SELECT uid, SUM(c) AS c, "
            f"(SELECT name FROM counts c2 WHERE c2.gid = c1.gid AND c2.uid = c1.uid "
            f" ORDER BY c2.day DESC LIMIT 1) AS name "
            f"FROM counts c1 WHERE gid = ? AND day IN ({marks}) "
            f"GROUP BY uid ORDER BY c DESC, uid ASC LIMIT ?",
            (gid, *days, limit),
        )

    def totals(self, gid: str, days: list[str]) -> tuple[int, int]:
        marks = ",".join("?" * len(days))
        row = self._one(
            f"SELECT COALESCE(SUM(c), 0) AS c, COUNT(DISTINCT uid) AS u FROM counts "
            f"WHERE gid = ? AND day IN ({marks})",
            (gid, *days),
        )
        return (int(row["c"]), int(row["u"])) if row else (0, 0)

    def busiest_hour(self, gid: str, days: list[str]):
        marks = ",".join("?" * len(days))
        row = self._one(
            f"SELECT hour, SUM(c) AS c FROM hours WHERE gid = ? AND day IN ({marks}) "
            f"GROUP BY hour ORDER BY c DESC, hour ASC LIMIT 1",
            (gid, *days),
        )
        return int(row["hour"]) if row else None

    def purge_counts(self, before_day: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM counts WHERE day < ?", (before_day,))
            self._conn.execute("DELETE FROM hours WHERE day < ?", (before_day,))

    # ---------- 语录 ----------

    def add_quote(self, gid: str, uid: str, name: str, text: str, saver: str, pending: bool = False) -> int:
        """用一条写语句判重并保存。重复返回 0，旧库已有的重复项原样保留。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO quotes (gid, uid, name, text, saver, ts) "
                "SELECT ?, ?, ?, ?, ?, ? WHERE NOT EXISTS "
                "(SELECT 1 FROM quotes WHERE gid = ? AND uid = ? AND text = ?)",
                (gid, uid, name, text, saver, time.time(), gid, uid, text),
            )
            if not cur.rowcount:
                return 0
            qid = cur.lastrowid
            if pending:
                self._conn.execute("INSERT INTO pending_quotes VALUES (?)", (qid,))
            return qid

    def quote_exists(self, gid: str, uid: str, text: str) -> bool:
        return (
            self._one(
                "SELECT 1 FROM quotes WHERE gid = ? AND uid = ? AND text = ? LIMIT 1",
                (gid, uid, text),
            )
            is not None
        )

    def random_quote(self, gid: str, uid: str = "", keyword: str = ""):
        where, params = ["gid = ?", "id NOT IN (SELECT id FROM pending_quotes)"], [gid]
        if uid:
            where.append("uid = ?")
            params.append(uid)
        if keyword:
            where.append("(instr(text, ?) > 0 OR instr(name, ?) > 0)")
            params.extend([keyword, keyword])
        return self._one(
            f"SELECT * FROM quotes WHERE {' AND '.join(where)} ORDER BY RANDOM() LIMIT 1",
            tuple(params),
        )

    def get_quote(self, quote_id: int):
        return self._one("SELECT * FROM quotes WHERE id = ?", (quote_id,))

    def delete_quote(self, quote_id: int) -> int:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM pending_quotes WHERE id = ?", (quote_id,))
            return self._conn.execute("DELETE FROM quotes WHERE id = ?", (quote_id,)).rowcount

    def quote_count(self, gid: str) -> int:
        row = self._one("SELECT COUNT(*) AS c FROM quotes WHERE gid = ? AND id NOT IN (SELECT id FROM pending_quotes)", (gid,))
        return int(row["c"]) if row else 0

    # ---------- 抽卡 ----------

    def gacha_get(self, gid: str, uid: str) -> tuple[int, int, int]:
        with self._lock:
            return self._gacha_get(gid, uid)

    def _gacha_get(self, gid: str, uid: str) -> tuple[int, int, int]:
        row = self._conn.execute(
            "SELECT pulls, tops, pity FROM gacha WHERE gid = ? AND uid = ?", (gid, uid)
        ).fetchone()
        return (int(row["pulls"]), int(row["tops"]), int(row["pity"])) if row else (0, 0, 0)

    def gacha_set(self, gid: str, uid: str, name: str, pulls: int, tops: int, pity: int):
        with self._lock, self._conn:
            self._gacha_set(gid, uid, name, pulls, tops, pity)

    def _gacha_set(self, gid: str, uid: str, name: str, pulls: int, tops: int, pity: int):
        self._conn.execute(
            "INSERT INTO gacha (gid, uid, name, pulls, tops, pity) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(gid, uid) DO UPDATE SET name = excluded.name, "
            "pulls = excluded.pulls, tops = excluded.tops, pity = excluded.pity",
            (gid, uid, name, pulls, tops, pity),
        )

    def gacha_pull(
        self, gid: str, uid: str, name: str, pool: list[tuple[str, float]],
        count: int, pity_limit: int,
    ) -> tuple[list[str], int, int, int]:
        # 先取得写锁再读取保底进度，多个连接同时十连也按实际先后结算。
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            pulls, tops, pity = self._gacha_get(gid, uid)
            results, got, pity = fun.pull(pool, count, pity, pity_limit)
            pulls, tops = pulls + count, tops + got
            self._gacha_set(gid, uid, name, pulls, tops, pity)
            self._conn.executemany(
                "INSERT INTO collection VALUES(?, ?, ?, 1) ON CONFLICT(gid, uid, card) "
                "DO UPDATE SET copies=copies+1",
                ((gid, uid, card) for card in results),
            )
            return results, pulls, tops, pity

    def gacha_all(self, gid: str, min_pulls: int):
        return self._all("SELECT * FROM gacha WHERE gid = ? AND pulls >= ?", (gid, min_pulls))

    def collection(self, gid: str, uid: str):
        return {r["card"]: int(r["copies"]) for r in self._all(
            "SELECT card, copies FROM collection WHERE gid=? AND uid=?", (gid, uid)
        )}

    def moderate(self, gid: str, qid: int, action: str):
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if not self._conn.execute("SELECT 1 FROM quotes WHERE gid=? AND id=?", (gid, qid)).fetchone():
                raise ValueError("语录已删除或不在本群。")
            if action == "hide":
                self._conn.execute("INSERT OR IGNORE INTO pending_quotes VALUES (?)", (qid,))
            elif action in ("approve", "delete"):
                self._conn.execute("DELETE FROM pending_quotes WHERE id=?", (qid,))
                if action == "delete":
                    self._conn.execute("DELETE FROM quotes WHERE gid=? AND id=?", (gid, qid))
            else:
                raise ValueError("无效的语录操作。")
