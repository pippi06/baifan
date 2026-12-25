"""成长条目、成长快照和反思记录的存取。归「角色成长与自我反思」功能模块维护。

混入 Database，方法名统一以 growth_ 开头（反思记录用 reflect_）。证据里的记忆写 bf_mem_links（owner='growth'）；
快照只存条目编号和状态，不存正文，删掉的记忆不会因按时间恢复而回来。核心人设和 personas.json 不在这里改。
"""

from __future__ import annotations

import hashlib
import json

GROWTH_DDL = (
    "CREATE TABLE IF NOT EXISTS bf_growth ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, persona TEXT NOT NULL DEFAULT '', "
    "scope_kind TEXT NOT NULL DEFAULT 'global', scope_id TEXT NOT NULL DEFAULT '', "
    "category TEXT NOT NULL, before TEXT NOT NULL DEFAULT '', after TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', "
    "evidence TEXT NOT NULL DEFAULT '[]', evidence_n INTEGER NOT NULL DEFAULT 1, confidence REAL NOT NULL DEFAULT 0, "
    "risk TEXT NOT NULL DEFAULT 'low', status TEXT NOT NULL DEFAULT 'proposed', review TEXT NOT NULL DEFAULT 'manual', "
    "weight REAL NOT NULL DEFAULT 1, last_seen REAL NOT NULL DEFAULT 0, reflection_id INTEGER NOT NULL DEFAULT 0, "
    "created REAL NOT NULL, decided_at REAL NOT NULL DEFAULT 0, decided_by TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS bf_growth_live ON bf_growth (persona, status, scope_kind, scope_id)",
    "CREATE TABLE IF NOT EXISTS bf_growth_snapshots ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, persona TEXT NOT NULL DEFAULT '', ts REAL NOT NULL, "
    "reason TEXT NOT NULL, items TEXT NOT NULL, digest TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS bf_growth_snap ON bf_growth_snapshots (persona, ts)",
    "CREATE TABLE IF NOT EXISTS bf_reflections ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, persona TEXT NOT NULL DEFAULT '', ts REAL NOT NULL, "
    "trigger TEXT NOT NULL, sid TEXT NOT NULL DEFAULT '', msg_from INTEGER NOT NULL DEFAULT 0, "
    "msg_to INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, findings TEXT NOT NULL DEFAULT '[]', "
    "proposed INTEGER NOT NULL DEFAULT 0, applied INTEGER NOT NULL DEFAULT 0, "
    "model TEXT NOT NULL DEFAULT '', reply TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS bf_reflections_p ON bf_reflections (persona, ts)",
    "CREATE INDEX IF NOT EXISTS bf_reflections_ts ON bf_reflections (ts)",
    "CREATE INDEX IF NOT EXISTS bf_reflections_recent ON bf_reflections (persona, id DESC)",
)

_GROWTH_FIELDS = {"before", "after", "reason", "evidence", "evidence_n", "confidence", "risk", "status", "weight",
                  "last_seen", "reflection_id", "decided_at", "decided_by"}
# 快照记下的是「还活着的」条目：生效中、待审核、已降权。拒绝和撤销的不用记，恢复时也不会让它们回来。
_LIVE = ("proposed", "applied", "decayed")
_PTR = "bhv:reflect_ptr:"


def evidence_of(raw) -> dict:
    """evidence 列：{"msgs": 消息编号, "refl": 反思编号, "mems": 记忆编号, "private": 0/1, "conflict": 冲突条目}。

    旧写法或别人插的 '[]' 按只有消息编号处理。"""
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError, RecursionError):
        data = {}
    if isinstance(data, list):
        data = {"msgs": data}
    if not isinstance(data, dict):
        data = {}
    out = {}
    for key in ("msgs", "refl", "mems", "conflict"):
        value = data.get(key)
        out[key] = [int(i) for i in value if type(i) is int] if isinstance(value, list) else []
    out["private"] = 1 if data.get("private") else 0
    if isinstance(data.get("check"), str):
        out["check"] = data["check"]
    return out


def evidence_json(ev: dict) -> str:
    keep = {k: v for k, v in ev.items() if v or k == "msgs"}
    return json.dumps(keep, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class GrowthStore:
    """bf_growth、bf_growth_snapshots、bf_reflections。反思进度指针用 kv bhv:reflect_ptr:<persona>:<sid>。"""

    # ---------- 成长条目 ----------

    def growth_insert(self, persona: str, scope_kind: str, scope_id: str, category: str, after: str, *,
                      created: float, **fields) -> int:
        cols = {k: v for k, v in fields.items() if k in _GROWTH_FIELDS}
        names = ["persona", "scope_kind", "scope_id", "category", "after", "created", *cols]
        values = [persona, scope_kind, scope_id, category, after, created, *cols.values()]
        return self._exec(
            f"INSERT INTO bf_growth ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", tuple(values)
        )

    def growth_get(self, gid: int):
        return self._one("SELECT * FROM bf_growth WHERE id = ?", (int(gid),))

    def growth_update(self, gid: int, **fields) -> int:
        cols = {k: v for k, v in fields.items() if k in _GROWTH_FIELDS}
        if not cols:
            return 0
        sets = ", ".join(f"{k} = ?" for k in cols)
        return self._exec_count(f"UPDATE bf_growth SET {sets} WHERE id = ?", (*cols.values(), int(gid)))

    def growth_rows(self, persona: str, statuses=(), *, scope_kind: str | None = None, scope_id: str | None = None,
                    category: str | None = None, limit: int = 200, offset: int = 0) -> list:
        sql, args = "SELECT * FROM bf_growth WHERE persona = ?", [persona]
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args += list(statuses)
        for column, value in (("scope_kind", scope_kind), ("scope_id", scope_id), ("category", category)):
            if value is not None:
                sql += f" AND {column} = ?"
                args.append(value)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        return self._all(sql, (*args, int(limit), int(offset)))

    def growth_applied(self, persona: str, scope_kind: str, scope_id: str = "") -> list:
        """生效中的条目，按编号排：同一组条目每次读出来顺序都一样。"""
        return self._all(
            "SELECT * FROM bf_growth WHERE persona = ? AND status = 'applied' AND scope_kind = ? AND scope_id = ? "
            "ORDER BY id", (persona, scope_kind, scope_id),
        )

    def growth_for_turn(self, persona: str, gid: str, uid: str) -> list:
        """这一轮能用的单群、单人条目：当前群的、当前这个人的。"""
        return self._all(
            "SELECT * FROM bf_growth WHERE persona = ? AND status = 'applied' AND ("
            "(scope_kind = 'group' AND scope_id = ?) OR (scope_kind = 'user' AND scope_id = ?)) ORDER BY id",
            (persona, f"g:{gid}" if gid else "", f"u:{uid}" if uid else ""),
        )

    def growth_count(self, persona: str, status: str) -> int:
        row = self._one("SELECT count(*) AS n FROM bf_growth WHERE persona = ? AND status = ?", (persona, status))
        return int(row["n"]) if row else 0

    def growth_personas(self) -> list[str]:
        return [r["persona"] for r in self._all(
            "SELECT DISTINCT persona FROM bf_growth WHERE status IN ('applied','proposed','decayed') ORDER BY persona")]

    def growth_link(self, gid: int, mids) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO bf_mem_links (owner, oid, mid) VALUES ('growth', ?, ?)",
                [(int(gid), int(m)) for m in mids],
            )

    def growth_missing_memories(self, mids) -> set[int]:
        """这些记忆里已经不在库里的（被忘了、被删了）。"""
        ids = sorted({int(m) for m in mids})
        if not ids:
            return set()
        found = {int(r["id"]) for r in self._all(
            f"SELECT id FROM memories WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))}
        return set(ids) - found

    # ---------- 快照 ----------

    def growth_snapshot(self, persona: str, reason: str, now: float) -> int:
        """存一份当时的条目编号和状态。和上一份一模一样就不重复存，返回上一份的编号。"""
        rows = self._all(
            f"SELECT id, status FROM bf_growth WHERE persona = ? AND status IN ({','.join('?' * len(_LIVE))}) "
            "ORDER BY id", (persona, *_LIVE),
        )
        items = json.dumps([[int(r["id"]), r["status"]] for r in rows], separators=(",", ":"))
        digest = hashlib.sha1(items.encode()).hexdigest()[:16]
        last = self._one(
            "SELECT id, digest FROM bf_growth_snapshots WHERE persona = ? ORDER BY ts DESC, id DESC LIMIT 1", (persona,)
        )
        if last is not None and last["digest"] == digest:
            return int(last["id"])
        return self._exec(
            "INSERT INTO bf_growth_snapshots (persona, ts, reason, items, digest) VALUES (?, ?, ?, ?, ?)",
            (persona, now, reason, items, digest),
        )

    def growth_snapshots(self, persona: str, limit: int = 30) -> list:
        return self._all(
            "SELECT * FROM bf_growth_snapshots WHERE persona = ? ORDER BY ts DESC, id DESC LIMIT ?", (persona, int(limit))
        )

    def growth_snapshot_get(self, snap_id: int):
        return self._one("SELECT * FROM bf_growth_snapshots WHERE id = ?", (int(snap_id),))

    # ---------- 反思记录与进度 ----------

    def reflect_insert(self, persona: str, ts: float, trigger: str, status: str, **fields) -> int:
        allowed = ("sid", "msg_from", "msg_to", "findings", "proposed", "applied", "model", "reply")
        cols = {k: v for k, v in fields.items() if k in allowed}
        names = ["persona", "ts", "trigger", "status", *cols]
        values = [persona, ts, trigger, status, *cols.values()]
        return self._exec(
            f"INSERT INTO bf_reflections ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", tuple(values)
        )

    def reflect_update(self, rid: int, **fields) -> int:
        allowed = ("status", "findings", "proposed", "applied")
        cols = {k: v for k, v in fields.items() if k in allowed}
        if not cols:
            return 0
        sets = ", ".join(f"{k} = ?" for k in cols)
        return self._exec_count(f"UPDATE bf_reflections SET {sets} WHERE id = ?", (*cols.values(), int(rid)))

    def reflect_scrub(self, rid: int, findings: str, reply: str) -> int:
        """遗忘时把反思记录里同一件事的建议正文、原因和模型原文换成占位（core/reflect.py 的 ON_FORGET 用）。"""
        return self._exec_count("UPDATE bf_reflections SET findings = ?, reply = ? WHERE id = ?",
                                (findings, reply, int(rid)))

    def reflect_rows(self, persona: str, limit: int = 50, offset: int = 0) -> list:
        return self._all(
            "SELECT id, persona, ts, trigger, sid, msg_from, msg_to, status, proposed, applied, model "
            "FROM bf_reflections WHERE persona = ? ORDER BY id DESC LIMIT ? OFFSET ?", (persona, int(limit), int(offset))
        )

    def reflect_get(self, rid: int):
        return self._one("SELECT * FROM bf_reflections WHERE id = ?", (int(rid),))

    def reflect_ptrs(self, persona: str) -> dict[str, int]:
        prefix = f"{_PTR}{persona}:"
        out = {}
        for key, value in self.kv_prefix(prefix).items():
            sid = key[len(prefix):]
            if sid[:2] in ("g:", "p:") and ":" not in sid[2:]:
                try:
                    out[sid] = int(value)
                except ValueError:
                    continue
        return out

    def reflect_set_ptr(self, persona: str, sid: str, msg_id: int) -> None:
        self.kv_set(f"{_PTR}{persona}:{sid}", str(int(msg_id)))

    def reflect_sessions(self, since: float) -> list:
        """保留期内说过话的会话和各自最新的消息编号。"""
        return self._all("SELECT sid, MAX(id) AS last_id FROM messages WHERE ts >= ? GROUP BY sid", (since,))

    def reflect_tail(self, sid: str, after_id: int, limit: int, since: float = 0.0) -> list:
        """指针之后、since 以来最近的 limit 条，按时间正序。积压太多时只看最近的。"""
        rows = self._all(
            "SELECT * FROM messages WHERE sid = ? AND id > ? AND ts >= ? AND uid <> 'note' ORDER BY id DESC LIMIT ?",
            (sid, int(after_id), float(since), int(limit)),
        )
        return list(reversed(rows))

    def reflect_messages(self, ids) -> dict[int, object]:
        ids = sorted({int(i) for i in ids})
        out = {}
        for i in range(0, len(ids), 400):
            part = ids[i:i + 400]
            for r in self._all(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(part))})", tuple(part)):
                out[int(r["id"])] = r
        return out
