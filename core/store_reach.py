"""主动联系候选和联系记录的存取。归「主动联系」功能模块维护（core/reach_queue.py）。

混入 Database，方法名统一以 reach_ 开头。先在事务里把候选改成 claimed 再发；重启后遇到 claimed 一律转
uncertain，不自动补发。每日次数和连续未回仍以 kv reach:state 为准，与 bf_reach_log 同一事务更新。
scope='private' 的候选强制 allow_group=0。
"""

from __future__ import annotations

import json
import time

REACH_DDL = (
    "CREATE TABLE IF NOT EXISTS bf_reach_queue ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, persona TEXT NOT NULL DEFAULT '', "
    "target TEXT NOT NULL, uid TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT 'private', "
    "source TEXT NOT NULL, reason TEXT NOT NULL, topic_id INTEGER NOT NULL DEFAULT 0, "
    "suggest_at REAL NOT NULL, latest_at REAL NOT NULL, priority INTEGER NOT NULL DEFAULT 2, "
    "value REAL NOT NULL DEFAULT 0, allow_group INTEGER NOT NULL DEFAULT 0, "
    "status TEXT NOT NULL DEFAULT 'pending', claim TEXT NOT NULL DEFAULT '', claimed_at REAL NOT NULL DEFAULT 0, "
    "merged_into INTEGER NOT NULL DEFAULT 0, match_key TEXT NOT NULL DEFAULT '', "
    "created REAL NOT NULL, updated REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS bf_reach_due ON bf_reach_queue (persona, status, suggest_at)",
    "CREATE INDEX IF NOT EXISTS bf_reach_target ON bf_reach_queue (target, status)",
    "CREATE INDEX IF NOT EXISTS bf_reach_match ON bf_reach_queue (persona, match_key, target)",
    "CREATE INDEX IF NOT EXISTS bf_reach_pending ON bf_reach_queue (target, value DESC, priority, id) "
    "WHERE status='pending'",
    "CREATE TABLE IF NOT EXISTS bf_reach_log ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, persona TEXT NOT NULL DEFAULT '', ts REAL NOT NULL, day TEXT NOT NULL, "
    "target TEXT NOT NULL, uid TEXT NOT NULL DEFAULT '', candidate_id INTEGER NOT NULL DEFAULT 0, "
    "topic_id INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL, msg_id INTEGER NOT NULL DEFAULT 0, "
    "status TEXT NOT NULL, answered INTEGER, answered_at REAL NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS bf_reach_log_t ON bf_reach_log (target, ts)",
    "CREATE INDEX IF NOT EXISTS bf_reach_log_day ON bf_reach_log (day)",
    "CREATE INDEX IF NOT EXISTS bf_reach_log_ts ON bf_reach_log (ts)",
)

LIVE = ("pending", "claimed")
# 候选的终态：sent 已发、uncertain 待核对（领了没确认）、dropped 放弃、merged 并进同一对象更有价值的那条、
# expired 过了最晚有效时间、hinted 他来聊天时已经当轮提给她了。
DONE = ("sent", "uncertain", "dropped", "merged", "expired", "hinted")
# kv：退避状态按人设和对象（值里带 persona、target）；明确拒绝按人，不分人设；发送前决策的结论按候选。
STATE = "bhv:reach:s:"
STOP = "bhv:reach:stop:"
WHY = "bhv:reach:why:"
_FIELDS = {"status", "claim", "claimed_at", "merged_into", "suggest_at", "latest_at", "value", "reason", "priority"}


def _marks(items) -> str:
    return ",".join("?" * len(items))


def _load(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _lapsed(data: dict) -> bool:
    until = data.get("until") if data else None
    return isinstance(until, (int, float)) and not isinstance(until, bool) and 0 < until <= time.time()


def state_key(persona: str, target: str) -> str:
    return STATE + json.dumps([persona, target], ensure_ascii=False)


class ReachStore:
    """bf_reach_queue、bf_reach_log。候选引用的记忆写 bf_mem_links（owner='reach'）。"""

    # ---------- 候选：读 ----------

    def reach_get(self, cid: int):
        return self._one("SELECT * FROM bf_reach_queue WHERE id = ?", (int(cid),))

    def reach_pending(self):
        """所有还没了结的候选（pending），按对象、价值排好。"""
        return self._all("SELECT * FROM bf_reach_queue WHERE status = 'pending' "
                         "ORDER BY target, value DESC, priority, id")

    def reach_for(self, persona: str, target: str, now: float, sources=None):
        """这个对象此刻到了建议时间、还没了结的候选（给聊天里顺口提用）。"""
        sql = ("SELECT * FROM bf_reach_queue WHERE persona = ? AND target = ? AND status = 'pending' "
               "AND suggest_at <= ? AND latest_at >= ?")
        args = [persona, target, now, now]
        if sources:
            sql += f" AND source IN ({_marks(sources)})"
            args += list(sources)
        return self._all(sql + " ORDER BY value DESC, id", tuple(args))

    def reach_links(self, cid: int) -> list[int]:
        return [int(r["mid"]) for r in self._all(
            "SELECT mid FROM bf_mem_links WHERE owner = 'reach' AND oid = ? ORDER BY mid", (int(cid),))]

    def reach_seen(self, persona: str, target: str, match_key: str, since: float, any_target: bool = False) -> bool:
        """同一件事是否已有没了结的候选，或者 since 之后处理过（过期的不算）。"""
        where = "persona = ? AND match_key = ?" + ("" if any_target else " AND target = ?")
        args = [persona, match_key] + ([] if any_target else [target])
        return self._one(
            f"SELECT 1 FROM bf_reach_queue WHERE {where} AND (status IN ('pending','claimed','uncertain') "
            "OR (status != 'expired' AND updated >= ?)) LIMIT 1", (*args, since)) is not None

    def reach_sent_key(self, persona: str, match_key: str, target: str = "") -> bool:
        """发给当前对象的重复由头才拦截。省略 target 的旧查询仍可跨对象检索。"""
        cond = " AND target = ?" if target else ""
        args = (persona, match_key, target) if target else (persona, match_key)
        return self._one("SELECT 1 FROM bf_reach_queue WHERE persona = ? AND match_key = ? AND status = 'sent'"
                         + cond + " LIMIT 1", args) is not None

    def reach_page(self, where: list[str], args: list, page: int, size: int):
        cond = " WHERE " + " AND ".join(where) if where else ""
        total = int(self._one(f"SELECT COUNT(*) AS n FROM bf_reach_queue{cond}", tuple(args))["n"])
        rows = self._all(
            f"SELECT * FROM bf_reach_queue{cond} ORDER BY status IN ('pending','claimed','uncertain') DESC, "
            "updated DESC, id DESC LIMIT ? OFFSET ?", (*args, int(size), (int(page) - 1) * int(size)))
        return total, rows

    def reach_status_counts(self) -> dict[str, int]:
        return {r["status"]: int(r["n"]) for r in self._all(
            "SELECT status, COUNT(*) AS n FROM bf_reach_queue GROUP BY status")}

    def reach_day_counts(self, start: float) -> dict[str, int]:
        """今天新建的候选数和今天了结的各状态数。"""
        out = {"created": int(self._one("SELECT COUNT(*) AS n FROM bf_reach_queue WHERE created >= ?",
                                        (start,))["n"])}
        for r in self._all("SELECT status, COUNT(*) AS n FROM bf_reach_queue WHERE updated >= ? "
                           "AND status NOT IN ('pending','claimed') GROUP BY status", (start,)):
            out[r["status"]] = int(r["n"])
        return out

    # ---------- 候选：写 ----------

    def reach_add(self, *, persona: str, target: str, uid: str, scope: str, source: str, reason: str,
                  topic_id: int = 0, suggest_at: float, latest_at: float, priority: int = 2, value: float = 0.0,
                  allow_group: bool = False, match_key: str, now: float, cooldown: float = 0.0,
                  any_target: bool = False, links=()) -> int:
        """新候选，返回编号。同一件事已有没了结的、冷却期内处理过的、引用的记忆已不在的，不加，返回 0。

        私聊来的（scope 不是 public）一律不许群发；发到群里的必须是公开且允许群发的。"""
        scope = "public" if scope == "public" else "private"
        allow = 1 if allow_group and scope == "public" else 0
        if target.startswith("g:") and not allow:
            return 0
        mids = sorted({int(m) for m in links})
        with self.transaction():
            if self.reach_seen(persona, target, match_key, now - cooldown, any_target):
                return 0
            if mids and int(self._one(f"SELECT COUNT(*) AS n FROM memories WHERE id IN ({_marks(mids)})",
                                      tuple(mids))["n"]) != len(mids):
                return 0
            cid = self._exec(
                "INSERT INTO bf_reach_queue (persona, target, uid, scope, source, reason, topic_id, suggest_at, "
                "latest_at, priority, value, allow_group, match_key, created, updated) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (persona, target, str(uid or ""), scope, source, reason, int(topic_id), suggest_at, latest_at,
                 int(priority), float(value), allow, match_key, now, now))
            for mid in mids:
                self._exec("INSERT OR IGNORE INTO bf_mem_links (owner, oid, mid) VALUES ('reach', ?, ?)", (cid, mid))
            return cid

    def reach_set(self, cid: int, now: float, **fields) -> int:
        sets, args = ["updated = ?"], [now]
        for key, value in fields.items():
            if key not in _FIELDS:
                raise KeyError(key)
            sets.append(f"{key} = ?")
            args.append(value)
        return self._exec_count(f"UPDATE bf_reach_queue SET {', '.join(sets)} WHERE id = ?", (*args, int(cid)))

    def reach_claim(self, cid: int, claim: str, now: float) -> bool:
        """事务内领取：只有 pending 能领，领到才能去生成和发送。"""
        return self._exec_count(
            "UPDATE bf_reach_queue SET status = 'claimed', claim = ?, claimed_at = ?, updated = ? "
            "WHERE id = ? AND status = 'pending'", (claim, now, now, int(cid))) == 1

    def reach_holds(self, cid: int, claim: str) -> bool:
        """还是自己领着（没被遗忘级联作废、没被面板放弃）。"""
        return self._one("SELECT 1 FROM bf_reach_queue WHERE id = ? AND status = 'claimed' AND claim = ?",
                         (int(cid), claim)) is not None

    def reach_release(self, cid: int, claim: str, now: float, status: str = "pending", **fields) -> bool:
        """放开自己领的那一次：回到 pending（可改建议时间），或直接了结。"""
        sets, args = ["status = ?", "claim = ''", "claimed_at = 0", "updated = ?"], [status, now]
        for key, value in fields.items():
            if key not in _FIELDS:
                raise KeyError(key)
            sets.append(f"{key} = ?")
            args.append(value)
        return self._exec_count(f"UPDATE bf_reach_queue SET {', '.join(sets)} WHERE id = ? AND status = 'claimed' "
                                "AND claim = ?", (*args, int(cid), claim)) == 1

    def reach_expire(self, now: float) -> list[int]:
        # 选中和更新之间不能让别的任务领取。复用同一条件，不按候选数生成占位符。
        with self.transaction():
            condition = "status = 'pending' AND latest_at < ?"
            ids = [int(r["id"]) for r in self._all(
                f"SELECT id FROM bf_reach_queue WHERE {condition} ORDER BY id", (now,))]
            if ids:
                self._exec(f"UPDATE bf_reach_queue SET status = 'expired', updated = ? WHERE {condition}",
                           (now, now))
            return ids

    def reach_unsure(self, boot: str, now: float, stale: float, day: str) -> list:
        """领了没下文的：别的进程（重启前）领的，或本进程领了太久的。转 uncertain，联系记录留一笔，不补发。"""
        with self.transaction():
            return self._mark_unsure(boot, now, stale, day)

    def _mark_unsure(self, boot: str, now: float, stale: float, day: str) -> list:
        rows = self._all("SELECT * FROM bf_reach_queue WHERE status = 'claimed' AND (substr(claim, 1, ?) != ? "
                         "OR claimed_at < ?)", (len(boot) + 1, boot + ":", stale))
        for r in rows:
            self._exec("UPDATE bf_reach_queue SET status = 'uncertain', updated = ? WHERE id = ?", (now, r["id"]))
            self.reach_why_put(r["id"], "send", "领取后没有确认发出（多半是中途重启），转待核对，不会自动补发", now)
            self.reach_log_add(persona=r["persona"], ts=now, day=day, target=r["target"], uid=r["uid"],
                               candidate_id=r["id"], topic_id=r["topic_id"], kind=r["source"], status="uncertain")
        return rows

    def reach_scrub(self) -> int:
        """遗忘级联作废的（dropped 且 updated=0）：原因里可能带着被忘的原话，先抹掉，等每日清理删行。"""
        return self._exec_count("UPDATE bf_reach_queue SET reason = '' WHERE status = 'dropped' AND updated = 0 "
                                "AND reason != ''")

    def reach_forget(self, ids, now: float) -> int:
        """按原文比对出的、引用了被忘内容的候选：没了结的作废并抹掉原因；已发、待核对的只抹原因，
        行和 match_key 留着继续防重（这两种要留 90 天，见 db.behavior_expiry）。"""
        ids = [int(i) for i in ids]
        if not ids:
            return 0
        n = self._exec_count(f"UPDATE bf_reach_queue SET status = 'dropped', reason = '', updated = 0 "
                             f"WHERE id IN ({_marks(ids)}) AND status IN ('pending','claimed')", tuple(ids))
        return n + self._exec_count(f"UPDATE bf_reach_queue SET reason = '' WHERE id IN ({_marks(ids)}) "
                                    "AND reason != ''", tuple(ids))

    def reach_for_topics(self, topic_ids) -> list[int]:
        """还在排队或领取中、由这些话题产生的候选（话题因撤回作废时一起放弃，core/recall.py 用）。"""
        ids = [int(i) for i in topic_ids]
        if not ids:
            return []
        return [int(r["id"]) for r in self._all(
            f"SELECT id FROM bf_reach_queue WHERE topic_id IN ({_marks(ids)}) AND status IN ('pending','claimed')",
            tuple(ids))]

    def reach_live_texts(self, subject: str):
        """未发送和已结束的候选都可能展示在面板上。没有明确主体时不按文本推断。"""
        sql = "SELECT id, reason FROM bf_reach_queue WHERE reason != '' AND "
        if subject.startswith("u:") and subject[2:]:
            return self._all(sql + "(uid = ? OR (uid = '' AND target = ?))", (subject[2:], "p:" + subject[2:]))
        if subject.startswith("g:") and subject[2:]:
            return self._all(sql + "target = ?", (subject,))
        return []

    def reach_delete(self, cid: int) -> int:
        return self._exec_count("DELETE FROM bf_reach_queue WHERE id = ?", (int(cid),))

    # ---------- 联系记录 ----------

    def reach_log_add(self, *, persona: str, ts: float, day: str, target: str, uid: str = "", candidate_id: int = 0,
                      topic_id: int = 0, kind: str, msg_id: int = 0, status: str, answered=None) -> int:
        return self._exec(
            "INSERT INTO bf_reach_log (persona, ts, day, target, uid, candidate_id, topic_id, kind, msg_id, status, "
            "answered, answered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (persona, ts, day, target, str(uid or ""), int(candidate_id), int(topic_id), kind, int(msg_id), status,
             answered, ts if answered else 0))

    def reach_log_open(self, since: float):
        """还在等回应的发送：(persona, target)。平台没给回执的（uncertain）多半也送到了，一样等、一样算没回。"""
        return self._all("SELECT DISTINCT persona, target FROM bf_reach_log WHERE status IN ('sent','uncertain') "
                         "AND (answered IS NULL OR answered = 0) AND ts >= ?", (since,))

    def reach_log_due(self, private_before: float, group_before: float):
        """过了等回应的时间还没回的（只取，不改）。"""
        return self._all("SELECT * FROM bf_reach_log WHERE status IN ('sent','uncertain') AND answered IS NULL AND "
                         "((target LIKE 'p:%' AND ts < ?) OR (target LIKE 'g:%' AND ts < ?)) ORDER BY id",
                         (private_before, group_before))

    def reach_log_answered(self, ids, value: int, now: float) -> int:
        ids = [int(i) for i in ids]
        if not ids:
            return 0
        return self._exec_count(f"UPDATE bf_reach_log SET answered = ?, answered_at = ? WHERE id IN ({_marks(ids)})",
                                (int(value), now if value else 0, *ids))

    def reach_log_waiting(self, persona: str, target: str, since: float, uid: str = ""):
        """这个对象还没算回应的发送（含已判没回、但还在补认期内的）。uid 给了只认发给这个人的。"""
        sql = ("SELECT * FROM bf_reach_log WHERE persona = ? AND target = ? AND status IN ('sent','uncertain') "
               "AND (answered IS NULL OR answered = 0) AND ts >= ?")
        args = [persona, target, since]
        if uid:
            sql += " AND uid = ?"
            args.append(uid)
        return self._all(sql + " ORDER BY id", tuple(args))

    def reach_log_count(self, target: str, day: str, skip=("agenda",)) -> int:
        """今天对这个对象主动了几次（不分人设；日历提醒不算进档位上限）。"""
        return int(self._one(
            f"SELECT COUNT(*) AS n FROM bf_reach_log WHERE target = ? AND day = ? AND status IN ('sent','uncertain') "
            f"AND kind NOT IN ({_marks(skip)})", (target, day, *skip))["n"])

    def reach_log_last(self, target: str) -> float:
        row = self._one("SELECT MAX(ts) AS t FROM bf_reach_log WHERE target = ? AND status IN ('sent','uncertain')",
                        (target,))
        return float(row["t"] or 0) if row is not None else 0.0

    def reach_log_recent_kind(self, target: str, kind: str, since: float) -> bool:
        return self._one("SELECT 1 FROM bf_reach_log WHERE target = ? AND kind = ? AND status = 'sent' AND ts >= ? "
                         "LIMIT 1", (target, kind, since)) is not None

    def reach_log_page(self, where: list[str], args: list, page: int, size: int):
        """where 里的列名都写成 l.列名。带上候选的来源和原因（候选已被清理的为空）。"""
        cond = " WHERE " + " AND ".join(where) if where else ""
        total = int(self._one(f"SELECT COUNT(*) AS n FROM bf_reach_log l{cond}", tuple(args))["n"])
        rows = self._all(f"SELECT l.*, q.reason AS reason, q.source AS source FROM bf_reach_log l "
                         f"LEFT JOIN bf_reach_queue q ON q.id = l.candidate_id{cond} "
                         "ORDER BY l.id DESC LIMIT ? OFFSET ?", (*args, int(size), (int(page) - 1) * int(size)))
        return total, rows

    def reach_log_day(self, day: str) -> dict[str, int]:
        out = {}
        for r in self._all("SELECT target, status, answered, kind FROM bf_reach_log WHERE day = ?", (day,)):
            group = str(r["target"]).startswith("g:")
            if r["status"] == "sent":
                key = "group" if group else "private"
                out[key] = out.get(key, 0) + 1
                if r["kind"] == "agenda":
                    out["agenda"] = out.get("agenda", 0) + 1
                if r["answered"] == 1:
                    out["answered"] = out.get("answered", 0) + 1
            else:
                out[r["status"]] = out.get(r["status"], 0) + 1
        return out

    # ---------- 他最近有没有找过她 ----------

    def reach_heard_at(self, sid: str, uid: str) -> float:
        """他最后一次在这个会话里说话的时间。"""
        row = self._one("SELECT MAX(ts) AS t FROM messages WHERE sid = ? AND uid = ? AND is_bot = 0", (sid, str(uid)))
        return float(row["t"] or 0) if row is not None else 0.0

    # ---------- kv：退避状态、明确拒绝、发送前决策 ----------

    def reach_state(self, persona: str, target: str) -> dict:
        return _load(self.kv_get(state_key(persona, target)))

    def reach_state_put(self, persona: str, target: str, data: dict) -> None:
        key = state_key(persona, target)
        if data:
            self.kv_set(key, json.dumps(dict(data, persona=persona, target=target), ensure_ascii=False,
                                        sort_keys=True))
        else:
            self._exec("DELETE FROM kv WHERE key = ?", (key,))

    def reach_states(self) -> list[dict]:
        rows = self._all("SELECT value FROM kv WHERE key >= ? AND key < ?", (STATE, STATE + "\uffff"))
        return [v for v in (_load(r["value"]) for r in rows) if v.get("target")]

    def reach_stop(self, uid: str) -> dict:
        """他说过别主动找他的记录。带期限的（「今晚别找我」）过了点就不算了。"""
        data = _load(self.kv_get(STOP + str(uid)))
        return {} if _lapsed(data) else data

    def reach_stop_put(self, uid: str, data: dict | None) -> None:
        if data:
            self.kv_set(STOP + str(uid), json.dumps(data, ensure_ascii=False, sort_keys=True))
        else:
            self._exec("DELETE FROM kv WHERE key = ?", (STOP + str(uid),))

    def said_after(self, uid: str, msg_id: int) -> list[str]:
        """他在这条之后又说的话，新的在前。"""
        return [r["text"] for r in self._all("SELECT text FROM messages WHERE id > ? AND uid = ? AND is_bot = 0 "
                                             "ORDER BY id DESC LIMIT 20", (int(msg_id), str(uid)))]

    def reach_stops(self) -> dict[str, dict]:
        rows = self._all("SELECT key, value FROM kv WHERE key >= ? AND key < ?", (STOP, STOP + "\uffff"))
        return {r["key"][len(STOP):]: v for r in rows if not _lapsed(v := _load(r["value"]))}

    def reach_why(self, ids) -> dict[int, list]:
        keys = [WHY + str(int(i)) for i in ids]
        out = {}
        for i in range(0, len(keys), 400):
            part = keys[i:i + 400]
            for r in self._all(f"SELECT key, value FROM kv WHERE key IN ({_marks(part)})", tuple(part)):
                try:
                    value = json.loads(r["value"])
                except ValueError:
                    continue
                if isinstance(value, list) and len(value) == 3:
                    out[int(r["key"][len(WHY):])] = value
        return out

    def reach_why_put(self, cid: int, verdict: str, why: str, ts: float, old=None) -> bool:
        """记下这条候选最近一次的发送前决策。结论和理由都没变就不写。"""
        if old is not None and old[:2] == [verdict, why]:
            return False
        self.kv_set(WHY + str(int(cid)), json.dumps([verdict, why, ts], ensure_ascii=False))
        return True

    def reach_why_clean(self) -> int:
        """候选行已删（每日清理）的决策记录。"""
        self._exec_count("DELETE FROM kv WHERE key GLOB 'bf_retry281:[0-9]*' AND CAST(substr(key,13) AS INTEGER) NOT IN (SELECT id FROM bf_reach_queue)",())
        return self._exec_count(
            "DELETE FROM kv WHERE key >= ? AND key < ? AND CAST(substr(key, ?) AS INTEGER) NOT IN "
            "(SELECT id FROM bf_reach_queue)", (WHY, WHY + "\uffff", len(WHY) + 1))
