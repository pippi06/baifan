"""记忆、出处、显式遗忘、向量及卡片权限。与 Database 共用连接、锁及事务。"""

from __future__ import annotations

import json
import sqlite3
import time

from .util import bigrams, echoes, of_other, replaced

# 遗忘名单不按天数清，靠这两个数管住大小：每人（每群）最近几条，合计几条。
FORGOTTEN_EACH, FORGOTTEN_ALL = 300, 20000
MEMORY_FIELDS = {"content", "tier", "kind", "expires", "archived", "day", "cat"}


def _parent_ids(raw):
    try:
        parents = json.loads(raw) if raw else []
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(parents, list) or any(type(i) is not int or not 0 < i < 2**63 for i in parents):
        return None
    return parents


class MemoryStore:
    # ---------- 他让记的 / 他让忘的 ----------

    def pin(self, mem_id: int) -> None:
        self._exec(
            "INSERT OR REPLACE INTO pins (mem_id, ts) SELECT id, ? FROM memories WHERE id = ?",
            (time.time(), int(mem_id)),
        )

    def pinned(self, ids: list[int]) -> set[int]:
        """这些记忆里，哪些是他明确让记的。"""
        out: set[int] = set()
        ids = [int(i) for i in ids]
        for i in range(0, len(ids), 400):
            part = ids[i : i + 400]
            marks = ",".join("?" * len(part))
            out |= {
                int(r["mem_id"])
                for r in self._all(f"SELECT mem_id FROM pins WHERE mem_id IN ({marks})", tuple(part))
            }
        return out

    def add_forgotten(self, subject: str, texts: list[str], keep: int = FORGOTTEN_EACH) -> None:
        """记下他让忘掉的事。每个对象只留最近 keep 条，一样的话只留最新那次。"""
        now = time.time()
        with self.transaction():
            for t in texts:
                self._conn.execute("DELETE FROM forgotten WHERE subject = ? AND text = ?", (subject, str(t)))
            self._conn.executemany(
                "INSERT INTO forgotten (subject, text, ts) VALUES (?, ?, ?)",
                [(subject, t, now) for t in dict.fromkeys(str(t) for t in texts if str(t or "").strip())],
            )
            self._conn.execute(
                "DELETE FROM forgotten WHERE subject = ? AND id NOT IN ("
                " SELECT id FROM forgotten WHERE subject = ? ORDER BY id DESC LIMIT ?)",
                (subject, subject, keep),
            )

    def has_forgotten(self) -> bool:
        return self._one("SELECT 1 FROM forgotten LIMIT 1") is not None

    def forgotten_members(self, sid: str) -> set[str]:
        """摘要不带作者，只找这个群里留有遗忘记录的人。"""
        # 先按遗忘主体去重，再由 (sid,uid) 确认成员资格；不逐条读取群历史。
        rows = self._all(
            "SELECT f.subject FROM (SELECT DISTINCT subject FROM forgotten WHERE subject GLOB 'u:*') f "
            "WHERE EXISTS (SELECT 1 FROM messages m WHERE m.sid = ? AND m.uid = substr(f.subject, 3) "
            "AND m.is_bot = 0)", (sid,)
        )
        return {r["subject"] for r in rows}

    def forgotten_texts(self, subject: str) -> list[str]:
        return [
            r["text"]
            for r in self._all("SELECT text FROM forgotten WHERE subject = ? ORDER BY id DESC", (subject,))
        ]

    def forgotten_rows(self, subject: str) -> list[tuple[str, float]]:
        """同 forgotten_texts，另带是什么时候让忘的。"""
        return [(r["text"], float(r["ts"] or 0)) for r in
                self._all("SELECT text, ts FROM forgotten WHERE subject = ? ORDER BY id DESC", (subject,))]

    def mark_newer(self, mem_id: int, text: str, said: float) -> None:
        """这条和忘掉的某件事很像，但出自让忘之后才说的话：记下原话的时间，取用时好分辨。"""
        rows = self._all("SELECT text FROM forgotten WHERE ts < ?", (said,)) if said else []
        words = bigrams(text)
        if any(len(bigrams(r["text"]) & words) * 2 >= len(bigrams(r["text"])) or echoes(text, r["text"]) for r in rows):
            self.kv_set(f"bf_newer:{int(mem_id)}", str(said))

    def _said_after(self, mem_id: int, ts: float, depth: int = 4) -> bool:
        """这条记忆依据的话，是不是都在 ts 之后才说的。做梦合并出来的看它的每一条来源。"""
        if float(self.kv_get(f"bf_newer:{int(mem_id)}", "0") or 0) > ts:
            return True
        origin = self.origins_for([mem_id]).get(int(mem_id))
        if origin is None or depth <= 0:
            return False
        if origin["from_ids"]:
            return all(self._pinned_after(i, ts) or self._said_after(i, ts, depth - 1) for i in origin["from_ids"])
        row = self._one("SELECT ts FROM messages WHERE id = ? AND sid = ?", (origin["msg_from"], origin["sid"]))
        return row is not None and float(row["ts"] or 0) > ts

    def _pinned_after(self, mem_id: int, ts: float) -> bool:
        row = self._one("SELECT ts FROM pins WHERE mem_id = ?", (int(mem_id),))
        return row is not None and float(row["ts"] or 0) > ts

    def survives(self, row, gone: list[tuple[str, float]]) -> bool:
        """这条记忆过不过得了遗忘名单。gone 是 [(忘掉的话, 什么时候让忘的)]。"""
        hits = [(t, ts) for t, ts in gone if echoes(str(row["content"]), t)]
        if hits:
            names = self.names_of(str(row["subject"]))
            hits = [(t, ts) for t, ts in hits if not of_other(str(row["content"]), t, names)]
        return not hits or self.renewed(row, hits)

    def renewed(self, row, hits: list[tuple[str, float]]) -> bool:
        """撞上了 hits 这几条遗忘记录，但其实是忘掉之后新记的。

        让忘之后他又亲手记的（/记住、/改记忆）照用；之后聊天里新说的、内容也确实换了的（上海改杭州）照用。
        整理旧聊天又记回来的、换个说法讲同一件事的，照旧挡住。"""
        text = str(row["content"])
        latest = max(ts for _, ts in hits)
        if self._pinned_after(row["id"], latest):
            return True
        if not all(replaced(text, t) for t, _ in hits) or not self._said_after(row["id"], latest):
            return False
        names = self.names_of(str(row["subject"]))
        return all(replaced(text, t, names) for t, _ in hits)

    def names_of(self, subject: str) -> list[str]:
        """这个人在聊天记录里用过的称呼。"""
        if not subject.startswith("u:"):
            return []
        return [r["name"] for r in self._all("SELECT DISTINCT name FROM messages WHERE uid = ? LIMIT 20", (subject[2:],))]

    def unforget(self, subject: str, ids_or_texts: list[str]) -> int:
        """他又让记了：把对应的"让忘掉的事"撤掉。"""
        n = 0
        for t in ids_or_texts:
            n += self._exec_count("DELETE FROM forgotten WHERE subject = ? AND text = ?", (subject, t))
        return n

    def forgotten_excess(self, before_ts: float) -> list:
        """只有合计太多时才清最早的。到期就清的话，他让忘的事半年后又会被记回来。"""
        return self._all("SELECT * FROM forgotten WHERE ts < ? AND id NOT IN "
                         "(SELECT id FROM forgotten ORDER BY id DESC LIMIT ?) ORDER BY id", (before_ts, FORGOTTEN_ALL))

    def purge_forgotten(self, before_ts: float) -> int:
        self._exec_count("DELETE FROM kv WHERE key GLOB 'bf_newer:[0-9]*' AND CAST(substr(key, 10) AS INTEGER) "
                         "NOT IN (SELECT id FROM memories)", ())
        old = self.forgotten_excess(before_ts)
        for r in old:
            self._exec_count("DELETE FROM forgotten WHERE id = ?", (r["id"],))
        return len(old)

    def derived_from(self, mem_id: int) -> list[sqlite3.Row]:
        """哪些还有效的记忆是由这一条整理出来的。"""
        rows = self._all(
            "SELECT m.*, o.from_ids AS _from FROM memories m JOIN origins o ON o.mem_id = m.id "
            "WHERE m.archived = 0 AND o.from_ids != ''"
        )
        return [r for r in rows if int(mem_id) in (_parent_ids(r["_from"]) or [])]

    # ---------- 出处 ----------

    def origin_set(
        self, mem_id: int, sid: str = "", msg_from: int = 0, msg_to: int = 0,
        from_ids: list[int] | None = None, derived: int | None = None,
    ) -> None:  # fmt: skip
        """记下一条记忆的出处。from_ids / derived 不给就保留原来的（平时整理只更新"出自哪段聊天"）。"""
        with self.transaction():
            row = self._one("SELECT from_ids, derived FROM origins WHERE mem_id = ?", (mem_id,))
            ids_json = (
                json.dumps(from_ids)
                if from_ids is not None
                else (row["from_ids"] if row else "")
            )
            flag = int(derived) if derived is not None else (int(row["derived"]) if row else 0)
            self._exec(
                "INSERT OR REPLACE INTO origins (mem_id, sid, msg_from, msg_to, from_ids, derived, ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (mem_id, sid, int(msg_from), int(msg_to), ids_json, flag, time.time()),
            )
            if from_ids is not None or derived is not None:
                item = self.get_memory(mem_id)
                if item and item["subject"].startswith("g:"):
                    self._refresh_group_origins(item["subject"])

    @staticmethod
    def _origin(row) -> dict:
        ids = _parent_ids(row["from_ids"]) or []
        return {
            "sid": row["sid"], "msg_from": int(row["msg_from"]), "msg_to": int(row["msg_to"]),
            "from_ids": ids, "derived": int(row["derived"]), "ts": float(row["ts"]),
        }  # fmt: skip

    def origins_for(self, ids: list[int]) -> dict[int, dict]:
        out: dict[int, dict] = {}
        ids = [int(i) for i in ids]
        for i in range(0, len(ids), 400):
            part = ids[i : i + 400]
            marks = ",".join("?" * len(part))
            for r in self._all(f"SELECT * FROM origins WHERE mem_id IN ({marks})", tuple(part)):
                out[int(r["mem_id"])] = self._origin(r)
        return out

    def origin_closure(self, ids: list[int], depth: int = 6) -> set[int]:
        """这些记忆一路往回，是由哪些记忆变来的（不含它们自己）。"""
        seen: set[int] = set()
        frontier = [int(i) for i in ids]
        for _ in range(depth):
            if not frontier:
                break
            nxt: list[int] = []
            for o in self.origins_for(frontier).values():
                for i in o["from_ids"]:
                    if i not in seen:
                        seen.add(i)
                        nxt.append(i)
            frontier = nxt
        return seen

    def origin_clean(self) -> int:
        """记忆真删掉了（/忘记），它的出处也不留。归档的留着：出处就是为了能翻回去。"""
        self._exec_count("DELETE FROM pins WHERE mem_id NOT IN (SELECT id FROM memories)")
        return self._exec_count("DELETE FROM origins WHERE mem_id NOT IN (SELECT id FROM memories)")

    def memories_by_ids(self, ids: list[int]) -> list[sqlite3.Row]:
        ids = [int(i) for i in ids][:400]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return self._all(f"SELECT * FROM memories WHERE id IN ({marks}) ORDER BY id", tuple(ids))

    def archived_events(self, subject: str, since: float, limit: int) -> list[sqlite3.Row]:
        """一个对象已经过期归档的短期记忆（做梦时拿来归纳），新的在前。"""
        return self._all(
            "SELECT * FROM bf_ordinary WHERE subject = ? AND archived = 1 AND tier = 'short' "
            "AND updated >= ? ORDER BY updated DESC, id DESC LIMIT ?",
            (subject, since, limit),
        )

    def dream_subjects(self) -> list[sqlite3.Row]:
        """每个对象有多少条有效记忆、最近一次改动是什么时候（做梦挑对象用）。"""
        return self._all(
            "SELECT subject, COUNT(*) AS n, MAX(updated) AS last FROM bf_ordinary "
            "WHERE archived = 0 GROUP BY subject ORDER BY last DESC"
        )

    def self_said_stat(self) -> sqlite3.Row:
        return self._one(
            "SELECT COUNT(*) AS n, MAX(updated) AS last FROM memories "
            "WHERE subject = 'self' AND cat = 'said' AND archived = 0"
        )

    def dream_latest(self, subject: str) -> tuple[float, int]:
        """按挑做梦对象的范围找最新一条。同一时刻新增时再比编号。"""
        category = "cat = 'said'" if subject == "self" else "1"
        row = self._one(
            f"SELECT updated, id FROM bf_ordinary WHERE subject = ? AND archived = 0 AND {category} "
            "ORDER BY updated DESC, id DESC LIMIT 1", (subject,),
        )
        return (float(row["updated"]), int(row["id"])) if row else (0.0, 0)

    def visible_memories(self, private_subject: str, limit: int, subjects=None) -> list[sqlite3.Row]:
        """翻旧账能看到的有效记忆：公开的，加上这个人私聊里的。subjects 给了就只取这些对象的。"""
        cond, extra = self._in_subjects(subjects)
        out: list[sqlite3.Row] = []
        for i in range(0, max(len(extra), 1), 800):
            part = extra[i : i + 800]
            cond_i = cond if not extra else f" AND subject IN ({','.join('?' * len(part))})"
            out += self._all(
                "SELECT * FROM bf_ordinary WHERE archived = 0 AND subject != 'self' "
                "AND (scope = 'public' OR (scope = 'private' AND subject = ?))" + cond_i
                + " ORDER BY updated DESC, id DESC LIMIT ?",
                (private_subject, *part, limit),
            )
        # 批量导入时可能有相同时间戳。分片内外都按编号打破平局，避免换索引后召回漂移。
        out.sort(key=lambda r: (-float(r["updated"]), -int(r["id"])))
        return out[:limit]

    # ---------- 向量 ----------

    def vec_missing(self, model: str, limit: int) -> list[sqlite3.Row]:
        """还没有向量、或者向量已经作废（换了模型、记忆改了字）的记忆，新的在前。"""
        return self._all(
            "SELECT m.id, m.content FROM bf_ordinary m LEFT JOIN vectors v ON v.mem_id = m.id "
            "WHERE m.archived = 0 AND length(trim(m.content)) >= 2 "
            "AND (v.mem_id IS NULL OR v.model != ? OR v.text != m.content) "
            "ORDER BY m.updated DESC, m.id DESC LIMIT ?",
            (model, limit),
        )

    def vec_put(self, rows: list[tuple]) -> int:
        """rows: [(记忆编号, 模型, 原文, 向量)]"""
        # 在同一条 SQL 内校验模型等待期间的改写、归档和删除，避免把旧内容写回。
        with self.transaction():
            cur = self._conn.executemany(
                "INSERT OR REPLACE INTO vectors (mem_id, model, text, vec) "
                "SELECT id, ?, content, ? FROM bf_ordinary WHERE id = ? AND content = ? AND archived = 0",
                [(model, blob, i, text) for i, model, text, blob in rows],
            )
            return cur.rowcount

    def vec_get(self, ids: list[int], model: str) -> dict[int, bytes]:
        """这些记忆里，有现成可用向量的那些（模型对得上、原文没变）。"""
        out: dict[int, bytes] = {}
        ids = [int(i) for i in ids]
        for i in range(0, len(ids), 400):
            part = ids[i : i + 400]
            marks = ",".join("?" * len(part))
            for r in self._all(
                "SELECT v.mem_id, v.vec FROM vectors v JOIN bf_ordinary m ON m.id = v.mem_id "
                f"WHERE v.model = ? AND v.text = m.content AND v.mem_id IN ({marks})",
                (model, *part),
            ):
                out[int(r["mem_id"])] = r["vec"]
        return out

    def vec_counts(self, model: str) -> tuple[int, int]:
        """(有可用向量的, 一共该有的)。只算没归档的记忆。"""
        total = self._one(
            "SELECT COUNT(*) AS n FROM bf_ordinary WHERE archived = 0 AND length(trim(content)) >= 2"
        )["n"]
        have = self._one(
            "SELECT COUNT(*) AS n FROM vectors v JOIN bf_ordinary m ON m.id = v.mem_id "
            "WHERE m.archived = 0 AND v.model = ? AND v.text = m.content",
            (model,),
        )["n"]
        return int(have), int(total)

    def vec_clean(self) -> int:
        """记忆删了、归档了，它的向量也不留。"""
        return self._exec_count(
            "DELETE FROM vectors WHERE mem_id NOT IN "
            "(SELECT id FROM bf_ordinary WHERE archived = 0)"
        )

    # ---------- 记忆 ----------

    def add_memory(
        self,
        subject: str,
        scope: str,
        cat: str,
        kind: str,
        tier: str,
        content: str,
        day: str = "",
        expires: float = 0,
        src: str = "",
    ) -> int:
        # 如果在等做梦落库，时间戳也要等拿到锁才取，不能让新记忆排在整理进度之前。
        with self.transaction():
            now = time.time()
            mid = self._exec(
                "INSERT INTO memories (subject, scope, cat, kind, tier, content, day, "
                "created, updated, expires, archived, src) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (subject, scope, cat, kind, tier, content, day, now, now, expires, src),
            )
            if src == "dream" and subject.startswith("g:") and cat not in ("meme", "style"):
                # 来源落库前不可用于召回。origin_set 将在同一事务中复核。
                self._exec("INSERT INTO bf_saying_derivatives VALUES (?, 'missing')", (mid,))
            return mid

    def get_memory(self, mem_id: int):
        return self._one("SELECT * FROM memories WHERE id = ?", (mem_id,))

    def update_memory(self, mem_id: int, **fields) -> int:
        """改一条记忆。每次修改都会刷新 updated 时间。"""
        sets, params = ["updated = ?"], []
        for key, value in fields.items():
            if key in MEMORY_FIELDS and value is not None:
                sets.append(f"{key} = ?")
                params.append(value)
        with self.transaction():
            changed = self._exec_count(
                f"UPDATE memories SET {', '.join(sets)} WHERE id = ?", (time.time(), *params, mem_id)
            )
            if changed and "cat" in fields:
                item = self.get_memory(mem_id)
                if item["subject"].startswith("g:"):
                    self._refresh_group_origins(item["subject"])
            return changed

    def rewrite_contents(self, pairs: list[tuple[int, str] | tuple[int, str, str]]) -> int:
        """只换字，不动更新时间。迁移传入 (编号, 新内容, 原内容)，写入时核对原文和钉住状态。"""
        if not pairs:
            return 0
        changed = 0
        sql = ("UPDATE memories SET content = ? WHERE id = ? "
               "AND NOT EXISTS (SELECT 1 FROM pins WHERE mem_id = memories.id)")
        with self.transaction():
            for mem_id, text, *original in pairs:
                changed += self._exec_count(
                    sql + (" AND content = ?" if original else ""), (text, int(mem_id), *original)
                )
        return changed

    def all_memories(self) -> list[sqlite3.Row]:
        return self._all("SELECT id, subject, cat, content FROM memories")

    def delete_memory(self, mem_id: int) -> int:
        with self.transaction():
            item = self.get_memory(mem_id)
            deleted = self._exec_count("DELETE FROM memories WHERE id = ?", (mem_id,))
            self._exec_count("DELETE FROM pins WHERE mem_id = ?", (mem_id,))
            if deleted and item["subject"].startswith("g:"):
                self._exec_count("DELETE FROM bf_saying_derivatives WHERE mid=?", (mem_id,))
                if self._exec_count("DELETE FROM bf_group_parents WHERE mid=?", (mem_id,)):
                    self._refresh_group_origins(item["subject"])
            return deleted

    def card_limited(self, mid):
        return self._one("SELECT 1 FROM bf_card_limited WHERE mid=?", (mid,)) is not None

    def limited_texts(self, subject, scope):
        """仅本地防重用，不把暂停的内容放入模型输入。"""
        return [r["content"] for r in self._all(
            "SELECT content FROM memories WHERE subject=? AND scope=? AND archived=0 "
            "AND id IN (SELECT mid FROM bf_card_limited)", (subject, scope))]

    def card_rows(self, subject, scopes, sid):
        """额外放行本人私聊专用或限群卡片。没有明确场景时一律排除。"""
        return self._all(
            "SELECT m.* FROM memories m LEFT JOIN bf_card_rules a ON a.mid=m.id "
            "WHERE m.subject=? AND m.archived=0 AND (m.scope='public' OR m.scope=?) "
            "AND (a.mid IS NULL OR (a.paused=0 AND (a.only_sid='' OR a.only_sid=?))) "
            "ORDER BY m.updated DESC,m.id DESC LIMIT 100",
            (subject, "private" if "private" in scopes else "public", sid),
        )

    def held_back(self, subject, sid) -> dict:
        """这个人的记忆里，card_rows 按范围不给的各有几条。只数数，不取内容。"""
        row = self._one(
            "SELECT sum(m.scope='private' AND coalesce(a.paused,0)=0 AND coalesce(a.only_sid,'') IN ('',?)) AS private, "
            "sum(coalesce(a.paused,0)) AS paused, "
            "sum(coalesce(a.paused,0)=0 AND coalesce(a.only_sid,'') NOT IN ('',?)) AS elsewhere "
            "FROM memories m LEFT JOIN bf_card_rules a ON a.mid=m.id "
            "WHERE m.subject=? AND m.archived=0 AND m.scope IN ('public','private')", (sid, sid, subject))
        return {k: int(row[k] or 0) for k in ("private", "paused", "elsewhere")}

    def own_memories(self, subject, scopes, limit, here=""):
        """/记忆 给本人看的清单。记忆星图里缩小了范围（限某群、限本人私聊）或暂停召回的也列出来，
        这样他还能找到、改、删。here 是群（"g:群号"）时只多列限这个群、没暂停的；私聊里全列。
        多带两列 rule_paused、rule_sid 供显示。"""
        marks = ",".join("?" * len(scopes))
        sql = ("SELECT m.*, coalesce(a.paused,0) AS rule_paused, coalesce(a.only_sid,'') AS rule_sid "
               "FROM memories m LEFT JOIN bf_card_rules a ON a.mid=m.id "
               f"WHERE m.subject=? AND m.scope IN ({marks}) AND m.archived=0")
        args = [subject, *scopes]
        if here:
            sql += " AND (a.mid IS NULL OR (a.paused=0 AND a.only_sid IN ('', ?)))"
            args.append(here)
        sql += " ORDER BY m.updated DESC, m.id DESC LIMIT ?"
        return self._all(sql, (*args, limit))

    def list_memories(
        self,
        subject: str,
        scopes: tuple[str, ...] = ("public",),
        limit: int = 50,
        include_archived: bool = False,
    ) -> list[sqlite3.Row]:
        """某个人或某个群的记忆，最近更新的在前。"""
        marks = ",".join("?" * len(scopes))
        sql = f"SELECT * FROM memories WHERE subject = ? AND scope IN ({marks})"
        sql += " AND id NOT IN (SELECT mid FROM bf_card_limited)"
        if subject.startswith("g:"):
            sql += " AND id NOT IN (SELECT mid FROM bf_saying_derivatives)"
        if not include_archived:
            sql += " AND archived = 0"
        sql += " ORDER BY updated DESC, id DESC LIMIT ?"
        return self._all(sql, (subject, *scopes, limit))

    @staticmethod
    def _in_subjects(subjects) -> tuple[str, tuple]:
        """把"只在这些对象里找"拼进 SQL。subjects 是 None = 不限。

        先按范围筛、再排序限量：要是先取前 N 条再筛，别处的记忆一多，该找到的就在筛之前被挤掉了。"""
        if subjects is None:
            return "", ()
        subs = sorted({str(x) for x in subjects})
        if not subs:
            return " AND 0", ()
        return f" AND subject IN ({','.join('?' * len(subs))})", tuple(subs)

    def search_memories(
        self, keyword: str, scopes: tuple[str, ...], private_subject: str = "", limit: int = 8,
        subjects=None,
    ) -> list[sqlite3.Row]:  # fmt: skip
        """按关键词翻旧账，归档的也能翻到。私聊记忆只翻 private_subject 这个人的。

        subjects 给了就只在这些对象（"g:群号""u:QQ号"）里找。"""
        cond, extra = self._in_subjects(subjects)
        subject = private_subject if "private" in scopes else ""
        out: list[sqlite3.Row] = []
        for i in range(0, max(len(extra), 1), 800):  # 对象太多时分批查，再合起来排
            part = extra[i : i + 800]
            cond_i = cond if not extra else f" AND subject IN ({','.join('?' * len(part))})"
            out += self._all(
                "SELECT * FROM bf_ordinary WHERE instr(content, ?) > 0 AND "
                "(scope = 'public' OR (scope = 'private' AND subject = ?))" + cond_i
                + " ORDER BY archived ASC, updated DESC, id DESC LIMIT ?",
                (keyword, subject, *part, limit),
            )
        out.sort(key=lambda r: (int(r["archived"]), -float(r["updated"]), -int(r["id"])))
        return out[:limit]

    def archive_expired(self, now: float) -> int:
        return self._exec_count(
            "UPDATE memories SET archived = 1 WHERE archived = 0 AND expires > 0 "
            "AND expires < ?",
            (now,),
        )

    def trim_memories(self, subject: str, scope: str, keep: int) -> int:
        """一个对象的有效记忆太多时，把最久没动的归档（先动短期的，再动长期的）。

        他明确让记的（pins）排在最前面，不会被挤掉。群说法使用独立的审核容量。"""
        return self._exec_count(
            "UPDATE memories SET archived = 1 WHERE subject = ? AND scope = ? "
            "AND id NOT IN (SELECT mid FROM bf_card_limited) "
            "AND cat NOT IN ('meme','style') AND id NOT IN (SELECT mid FROM bf_saying_derivatives) AND archived = 0 AND id NOT IN (SELECT mem_id FROM pins) AND id NOT IN ("
            " SELECT id FROM bf_ordinary WHERE subject = ? AND scope = ? AND archived = 0 "
            " ORDER BY (id IN (SELECT mem_id FROM pins)) DESC, (tier = 'long') DESC, "
            " updated DESC LIMIT ?)",
            (subject, scope, subject, scope, keep),
        )

    def memory_counts(self) -> tuple[int, int]:
        row = self._one(
            "SELECT SUM(archived = 0) AS a, SUM(archived = 1) AS b FROM memories"
        )
        return (int(row["a"] or 0), int(row["b"] or 0)) if row else (0, 0)
