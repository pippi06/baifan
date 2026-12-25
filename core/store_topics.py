"""未完话题和话题事件的存取。归「未完话题」（core/topics.py）维护，其他模块只通过 topics 的对外接口用。

混入 Database，方法名统一以 topic_ 开头。引用记忆一律写 bf_mem_links（owner='topic'），
删话题的级联由 db.py 的临时触发器处理；用户让忘的记忆在 ON_FORGET 里级联，别的删除只解除关联。来自私聊的行 scope='private'，查询都带 persona。
"""

from __future__ import annotations

import json
import time

TOPIC_DDL = (
    "CREATE TABLE IF NOT EXISTS bf_open_topics ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, persona TEXT NOT NULL DEFAULT '', "
    "uid TEXT NOT NULL, sid TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'public', "
    "summary TEXT NOT NULL, kind TEXT NOT NULL, "
    "created REAL NOT NULL, updated REAL NOT NULL, due_at REAL NOT NULL DEFAULT 0, follow_after REAL NOT NULL DEFAULT 0, "
    "importance INTEGER NOT NULL DEFAULT 2, asked INTEGER NOT NULL DEFAULT 0, last_asked REAL NOT NULL DEFAULT 0, "
    "unanswered INTEGER NOT NULL DEFAULT 0, sensitive INTEGER NOT NULL DEFAULT 0, "
    "status TEXT NOT NULL DEFAULT 'open', "
    "src_msg_id INTEGER NOT NULL DEFAULT 0, expires_at REAL NOT NULL DEFAULT 0, "
    "match_key TEXT NOT NULL DEFAULT '', close_reason TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS bf_topics_due ON bf_open_topics (persona, status, follow_after)",
    "CREATE INDEX IF NOT EXISTS bf_topics_user ON bf_open_topics (uid, persona, status)",
    "CREATE INDEX IF NOT EXISTS bf_topics_sid ON bf_open_topics (sid, status)",
    "CREATE TABLE IF NOT EXISTS bf_topic_events ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, topic_id INTEGER NOT NULL, ts REAL NOT NULL, "
    "kind TEXT NOT NULL, actor TEXT NOT NULL DEFAULT 'auto', msg_id INTEGER NOT NULL DEFAULT 0, "
    "detail TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS bf_topic_events_t ON bf_topic_events (topic_id, id)",
)

LIVE = ("open", "waiting")
# 领取和暂缓的标记放 kv（表里没有这两列）：bhv:topic:<编号> = {"claim", "claim_ts", "boot", "hold", "hold_sid", "hold_ts"}
MARK = "bhv:topic:"
EVENT_KEEP = 50
_FIELDS = {"summary", "kind", "due_at", "follow_after", "importance", "asked", "last_asked", "unanswered",
           "sensitive", "status", "src_msg_id", "expires_at", "match_key", "close_reason", "scope", "sid"}


def _marks(*placeholders) -> str:
    return ",".join("?" * len(placeholders))


class TopicStore:
    """bf_open_topics、bf_topic_events。事件只写字段名和短值，不写对方原话；每个话题最多留 50 条。"""

    # ---------- 读 ----------

    def topic_get(self, tid: int):
        return self._one("SELECT * FROM bf_open_topics WHERE id = ?", (int(tid),))

    def topic_live(self, persona: str, uids, scopes=("public", "private"), limit: int = 50, *, sid=None):
        """这些人还没了结的话题，最近更新的在前。"""
        uids = [str(u) for u in uids]
        if not uids:
            return []
        # 先按来源群限域再取前几条，避免其他群的话题挤掉本群记录。
        clause, params = (" AND sid = ?", (sid,)) if sid is not None else ("", ())
        return self._all(
            f"SELECT * FROM bf_open_topics WHERE persona = ? AND uid IN ({_marks(*uids)}) "
            f"AND status IN ('open','waiting') AND scope IN ({_marks(*scopes)}){clause} "
            "ORDER BY updated DESC, id DESC LIMIT ?",
            (persona, *uids, *scopes, *params, int(limit)),
        )

    def topic_ignored(self, persona: str, uid: str):
        return self._all("SELECT * FROM bf_open_topics WHERE persona = ? AND uid = ? AND status = 'ignored'",
                         (persona, str(uid)))

    def topic_due_rows(self, persona: str, now: float, uid: str | None, max_asks: int, quiet_asks: int,
                       strict: bool, limit: int, *, group_sid=None, offset=0):
        """到了跟进时间、还能再问的 open 话题（领取和暂缓另看标记）。"""
        sql = ("SELECT * FROM bf_open_topics WHERE persona = ? AND status = 'open' AND follow_after > 0 "
               "AND follow_after <= ? AND asked < ? AND unanswered < ? "
               "AND (expires_at = 0 OR expires_at > ?)")
        args = [persona, now, int(max_asks), int(quiet_asks), now]
        if strict:
            sql += " AND sensitive = 0"
        if uid:
            sql += " AND uid = ?"
            args.append(str(uid))
        if group_sid is not None:
            # 只查询本群公开话题。别的群或私聊不能占掉本群的前几个名额。
            sql += " AND scope = 'public' AND sid = ?"
            args.append(group_sid)
        sql += " ORDER BY importance DESC, follow_after ASC, id ASC LIMIT ? OFFSET ?"
        return self._all(sql, (*args, int(limit), int(offset)))

    def topic_user_state(self, persona: str, uid: str):
        """None 无话题，0 有话题，1 正在等回复。使用按用户与人格的索引。"""
        return self._one("SELECT MAX(status = 'waiting') AS waiting FROM bf_open_topics "
                         "WHERE uid = ? AND persona = ? AND status IN ('open','waiting')",
                         (str(uid), persona))["waiting"]

    def topic_users(self):
        """有没了结话题的人：(persona, uid, 有没有在等回应)。"""
        return self._all("SELECT persona, uid, MAX(status = 'waiting') AS waiting FROM bf_open_topics "
                         "WHERE status IN ('open','waiting') GROUP BY persona, uid")

    def topic_marks(self, ids=None) -> dict[int, dict]:
        if ids is None:
            rows = self._all("SELECT key, value FROM kv WHERE key >= ? AND key < ?", (MARK, MARK + "\uffff"))
        else:
            keys = [MARK + str(int(i)) for i in ids]
            rows = []
            for i in range(0, len(keys), 400):
                part = keys[i:i + 400]
                rows += self._all(f"SELECT key, value FROM kv WHERE key IN ({_marks(*part)})", tuple(part))
        out = {}
        for r in rows:
            try:
                value = json.loads(r["value"])
                tid = int(r["key"][len(MARK):])
            except ValueError:
                continue
            if isinstance(value, dict):
                out[tid] = value
        return out

    def topic_events(self, tid: int):
        return self._all("SELECT * FROM bf_topic_events WHERE topic_id = ? ORDER BY id", (int(tid),))

    def topic_links(self, tid: int) -> list[int]:
        """关联的、还在库里的记忆（整理模型删掉的，链接要到每日清理才清，这里先不给）。"""
        return [int(r["mid"]) for r in self._all(
            "SELECT l.mid FROM bf_mem_links l JOIN memories m ON m.id = l.mid WHERE l.owner = 'topic' AND l.oid = ? "
            "ORDER BY l.mid", (int(tid),))]

    def topic_ask_sid(self, tid: int) -> str:
        """最近一次追问发在哪个会话。"""
        row = self._one("SELECT m.sid FROM bf_topic_events e JOIN messages m ON m.id = e.msg_id "
                        "WHERE e.topic_id = ? AND e.kind = 'ask' AND e.msg_id > 0 ORDER BY e.id DESC LIMIT 1",
                        (int(tid),))
        return str(row["sid"]) if row else ""

    def topic_line(self, sid: str, first: int, last: int, line: int):
        """整理页第 line 行对应的消息（页里的消息是这个会话编号连续的一段）。"""
        return self._one("SELECT id, ts, uid FROM messages WHERE sid = ? AND id BETWEEN ? AND ? "
                         "ORDER BY id LIMIT 1 OFFSET ?", (sid, int(first), int(last), max(int(line) - 1, 0)))

    def topic_page_speakers(self, sid: str, limit: int = 150) -> list[str]:
        """还没整理的那一页里说过话的人（整理提示词只列这些人的话题）。"""
        ptr = int(self.kv_get(f"sum_ptr:{sid}", "0") or 0)
        rows = self._all("SELECT uid FROM messages WHERE sid = ? AND id > ? AND is_bot = 0 ORDER BY id LIMIT ?",
                         (sid, ptr, int(limit)))
        return list(dict.fromkeys(str(r["uid"]) for r in rows))

    def topic_user_times(self, uid: str, since: float, limit: int = 400) -> list[float]:
        return [float(r["ts"]) for r in self._all(
            "SELECT ts FROM messages WHERE uid = ? AND is_bot = 0 AND ts > ? ORDER BY id DESC LIMIT ?",
            (str(uid), since, int(limit)))]

    def topic_backlog(self, uid: str, since: float, limit: int = 200):
        """这个人最近说的、还没整理进记忆的话：[(sid, id, text)]。"""
        rows = self._all("SELECT sid, id, text FROM messages WHERE uid = ? AND is_bot = 0 AND ts > ? "
                         "ORDER BY id DESC LIMIT ?", (str(uid), since, int(limit)))
        ptrs: dict[str, int] = {}
        out = []
        for r in rows:
            sid = str(r["sid"])
            if sid not in ptrs:
                ptrs[sid] = int(self.kv_get(f"sum_ptr:{sid}", "0") or 0)
            if int(r["id"]) > ptrs[sid]:
                out.append((sid, int(r["id"]), str(r["text"] or "")))
        return out

    def topic_rows_after(self, sid: str) -> int:
        """sid 整理进度之后一共多少条（含她自己的），用来让整理不足一页也照做。"""
        ptr = int(self.kv_get(f"sum_ptr:{sid}", "0") or 0)
        row = self._one("SELECT COUNT(*) AS n FROM messages WHERE sid = ? AND id > ?", (sid, ptr))
        return int(row["n"]) if row else 0

    def topic_message_text(self, msg_id: int) -> str:
        row = self._one("SELECT text FROM messages WHERE id = ?", (int(msg_id),))
        return str(row["text"] or "") if row else ""

    def topic_origin_memories(self, subject: str, sid: str, msg_id: int):
        """出处覆盖这条来源消息的记忆（同一页整理出来的）。"""
        return self._all(
            "SELECT m.* FROM memories m JOIN origins o ON o.mem_id = m.id WHERE m.subject = ? AND m.archived = 0 "
            "AND o.sid = ? AND o.msg_from <= ? AND o.msg_to >= ?", (subject, sid, int(msg_id), int(msg_id)))

    def topic_unlinked(self, since: float, limit: int = 40):
        return self._all(
            "SELECT * FROM bf_open_topics t WHERE status IN ('open','waiting') AND created >= ? AND NOT EXISTS "
            "(SELECT 1 FROM bf_mem_links l WHERE l.owner = 'topic' AND l.oid = t.id) ORDER BY id DESC LIMIT ?",
            (since, int(limit)))

    def topic_for_forget(self, uid: str = "", sid: str = ""):
        """遗忘时要比对的话题：除已作废、永久忽略外都看（已结束的正文里也可能带着那件事）。"""
        sql = "SELECT * FROM bf_open_topics WHERE status NOT IN ('forgotten','ignored')"
        if uid:
            return self._all(sql + " AND uid = ?", (uid,))
        return self._all(sql + " AND sid = ? AND scope = 'public'", (sid,))

    def topic_forgotten_with_text(self):
        return self._all("SELECT * FROM bf_open_topics WHERE status = 'forgotten' AND close_reason != ''")

    def topic_only_from(self, msg_id: int):
        """只由这条消息产生、还没了结的话题（撤回时作废，core/recall.py 用）：来源是它，也没有别的消息更新或并入过。"""
        return self._all(
            "SELECT * FROM bf_open_topics t WHERE src_msg_id = ? AND status IN ('open','waiting') AND NOT EXISTS ("
            "SELECT 1 FROM bf_topic_events e WHERE e.topic_id = t.id AND e.kind IN ('create','update','merge') "
            "AND e.msg_id NOT IN (0, ?))", (int(msg_id), int(msg_id)))

    def topic_due_count(self, now: float, max_asks: int, quiet_asks: int) -> int:
        return int(self._one("SELECT COUNT(*) AS n FROM bf_open_topics WHERE status = 'open' AND follow_after > 0 "
                             "AND follow_after <= ? AND asked < ? AND unanswered < ?",
                             (now, int(max_asks), int(quiet_asks)))["n"])

    def topic_page(self, where: list[str], args: list, page: int, size: int):
        cond = " WHERE " + " AND ".join(where) if where else ""
        total = int(self._one(f"SELECT COUNT(*) AS n FROM bf_open_topics{cond}", tuple(args))["n"])
        rows = self._all(
            f"SELECT * FROM bf_open_topics{cond} ORDER BY status IN ('open','waiting') DESC, updated DESC, id DESC "
            "LIMIT ? OFFSET ?", (*args, int(size), (int(page) - 1) * int(size)))
        return total, rows

    def topic_day_counts(self, start: float) -> dict[str, int]:
        return {r["kind"]: int(r["n"]) for r in self._all(
            "SELECT kind, COUNT(*) AS n FROM bf_topic_events WHERE ts >= ? GROUP BY kind", (start,))}

    def topic_status_counts(self) -> dict[str, int]:
        return {r["status"]: int(r["n"]) for r in self._all(
            "SELECT status, COUNT(*) AS n FROM bf_open_topics GROUP BY status")}

    # ---------- 写 ----------

    def topic_add(self, *, persona, uid, sid, scope, summary, kind, now, due_at, follow_after, importance,
                  sensitive, src_msg_id, expires_at, match_key) -> int:
        return self._exec(
            "INSERT INTO bf_open_topics (persona, uid, sid, scope, summary, kind, created, updated, due_at, "
            "follow_after, importance, sensitive, src_msg_id, expires_at, match_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (persona, str(uid), sid, scope, summary, kind, now, now, due_at, follow_after, int(importance),
             int(sensitive), int(src_msg_id), expires_at, match_key))

    def topic_set(self, tid: int, now: float | None = None, **fields) -> int:
        """改一个话题，每次都刷新 updated、revision 加一。"""
        sets, args = ["updated = ?", "revision = revision + 1"], [time.time() if now is None else now]
        for key, value in fields.items():
            if key not in _FIELDS:
                raise KeyError(key)
            sets.append(f"{key} = ?")
            args.append(value)
        return self._exec_count(f"UPDATE bf_open_topics SET {', '.join(sets)} WHERE id = ?", (*args, int(tid)))

    def topic_log(self, tid: int, kind: str, *, actor: str = "auto", msg_id: int = 0, detail: str = "",
                  ts: float | None = None) -> None:
        with self.transaction():
            self._exec("INSERT INTO bf_topic_events (topic_id, ts, kind, actor, msg_id, detail) VALUES (?,?,?,?,?,?)",
                       (int(tid), time.time() if ts is None else ts, kind, actor, int(msg_id), detail[:120]))
            self._exec("DELETE FROM bf_topic_events WHERE topic_id = ? AND id <= (SELECT id FROM bf_topic_events "
                       "WHERE topic_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?)", (int(tid), int(tid), EVENT_KEEP))

    def topic_mark(self, tid: int, **fields) -> dict:
        """合并改标记；值为 None 的键删掉，删空了就把整条 kv 去掉。返回改后的标记。"""
        key = MARK + str(int(tid))
        with self.transaction():
            try:
                mark = json.loads(self.kv_get(key) or "{}")
            except ValueError:
                mark = {}
            mark = mark if isinstance(mark, dict) else {}
            before = dict(mark)
            for name, value in fields.items():
                if value is None:
                    mark.pop(name, None)
                else:
                    mark[name] = value
            if mark == before:
                return mark
            if mark:
                self.kv_set(key, json.dumps(mark, ensure_ascii=False, sort_keys=True))
            else:
                self._exec("DELETE FROM kv WHERE key = ?", (key,))
            return mark

    def topic_unmark(self, tid: int) -> None:
        self._exec("DELETE FROM kv WHERE key = ?", (MARK + str(int(tid)),))

    def topic_unmark_stale(self) -> int:
        """话题已结束或已删掉的标记。"""
        n = 0
        for tid in self.topic_marks():
            row = self.topic_get(tid)
            if row is None or row["status"] not in LIVE:
                self.topic_unmark(tid)
                n += 1
        return n

    def topic_link(self, tid: int, mids) -> int:
        n = 0
        for mid in mids:
            n += self._exec_count("INSERT OR IGNORE INTO bf_mem_links (owner, oid, mid) "
                                  "SELECT 'topic', ?, id FROM memories WHERE id = ?", (int(tid), int(mid)))
        return n

    def topic_delete(self, tid: int) -> int:
        with self.transaction():
            n = self._exec_count("DELETE FROM bf_open_topics WHERE id = ?", (int(tid),))
            self.topic_unmark(tid)
            return n

    def topic_expired(self, now: float):
        return self._all("SELECT * FROM bf_open_topics WHERE status IN ('open','waiting') AND expires_at > 0 "
                         "AND expires_at < ?", (now,))

    def topic_waiting_since(self, before: float):
        return self._all("SELECT * FROM bf_open_topics WHERE status = 'waiting' AND last_asked < ?", (before,))

    def topic_drop_sid(self, sid: str) -> int:
        with self.transaction():
            ids = [int(r["id"]) for r in self._all("SELECT id FROM bf_open_topics WHERE sid = ?", (sid,))]
            for tid in ids:
                self.topic_delete(tid)
            return len(ids)
