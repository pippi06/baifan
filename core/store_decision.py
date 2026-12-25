"""决策日志的存取。归「智能决策」（core/decision.py）维护，其他模块只读。

混入 Database，和其他存取类共用同一连接、锁和事务。方法名统一以 decision_ 开头，
免得几个混入类重名。只记非平凡的判断；本地过滤掉的消息只在内存计数（behavior.count）。
"""

from __future__ import annotations

DECISION_DDL = (
    "CREATE TABLE IF NOT EXISTS bf_decision_logs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, day TEXT NOT NULL, persona TEXT NOT NULL DEFAULT '', "
    "sid TEXT NOT NULL, uid TEXT NOT NULL DEFAULT '', msg_id INTEGER NOT NULL DEFAULT 0, msg_ids TEXT NOT NULL DEFAULT '[]', "
    "excerpt TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL, verdict TEXT NOT NULL, will REAL, confidence REAL, "
    "target TEXT NOT NULL DEFAULT '', wait_s REAL NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', "
    "topic_id INTEGER NOT NULL DEFAULT 0, via TEXT NOT NULL DEFAULT 'rule', reply TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS bf_decision_day ON bf_decision_logs (day, id)",
    "CREATE INDEX IF NOT EXISTS bf_decision_sid ON bf_decision_logs (sid, id)",
    "CREATE INDEX IF NOT EXISTS bf_decision_ts ON bf_decision_logs (ts)",
)


FIELDS = ("ts", "day", "persona", "sid", "uid", "msg_id", "msg_ids", "excerpt", "mode", "verdict", "will",
          "confidence", "target", "wait_s", "reason", "topic_id", "via", "reply")


class DecisionStore:
    """bf_decision_logs。excerpt 截 40 字，私聊的判断不给群看。"""

    def decision_log_add(self, row: dict) -> int:
        cols = [k for k in FIELDS if k in row]
        return self._exec(
            f"INSERT INTO bf_decision_logs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            tuple(row[k] for k in cols),
        )

    def decision_logs(self, *, day: str = "", sid: str = "", verdict: str = "", query: str = "",
                      before_id: int = 0, limit: int = 50) -> list[dict]:
        """决策日志，新的在前。query 在摘录和原因里找。"""
        where, args = [], []
        for col, value in (("day", day), ("sid", sid), ("verdict", verdict)):
            if value:
                where.append(f"{col} = ?")
                args.append(value)
        if query:
            where.append("(excerpt LIKE ? OR reason LIKE ?)")
            args += [f"%{query}%"] * 2
        if before_id:
            where.append("id < ?")
            args.append(int(before_id))
        sql = "SELECT * FROM bf_decision_logs" + (" WHERE " + " AND ".join(where) if where else "")
        rows = self._all(sql + " ORDER BY id DESC LIMIT ?", (*args, max(1, min(int(limit), 500))))
        return [dict(r) for r in rows]

    def decision_log_stats(self, day: str) -> dict:
        """某一天各种结论的条数，和其中多少条是模型判的。"""
        rows = self._all(
            "SELECT verdict, via, COUNT(*) AS n FROM bf_decision_logs WHERE day = ? GROUP BY verdict, via", (day,)
        )
        out = {"verdicts": {}, "via": {}}
        for r in rows:
            out["verdicts"][r["verdict"]] = out["verdicts"].get(r["verdict"], 0) + r["n"]
            out["via"][r["via"]] = out["via"].get(r["via"], 0) + r["n"]
        return out

    def decision_log_scrub(self, msg_id: int, text: str) -> int:
        """这条消息撤回了：它的摘录换成占位（core/recall.py 用，只在撤回取消开着时调用）。"""
        return self._exec_count("UPDATE bf_decision_logs SET excerpt = ? WHERE msg_id = ? AND excerpt != ?",
                                (text, int(msg_id), text))

    def decision_log_clear(self, sid: str = "") -> int:
        """清空决策日志（面板上的「清理」）。给了 sid 只清那个会话的。"""
        if sid:
            return self._exec_count("DELETE FROM bf_decision_logs WHERE sid = ?", (sid,))
        return self._exec_count("DELETE FROM bf_decision_logs")
