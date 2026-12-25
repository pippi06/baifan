"""「她的判断对照」的存取：每次词表和她的标记各说了什么。只存编号、时间和两边的结论，不存正文。

混入 Database，方法名统一以 tell_ 开头。归 core/tells.py 维护。旧版不认识这张表，留着也不影响它。
"""

from __future__ import annotations

import json

KEEP_DAYS = 14
MOST = 3000            # 条数上限。编号只增不减，插入时顺手删掉这么多条以前的
CONF, DAYS = "tells:conf", "tells:days"

TELL_DDL = (
    "CREATE TABLE IF NOT EXISTS bf_tells ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, word INTEGER NOT NULL, "
    "hers INTEGER NOT NULL, sid TEXT NOT NULL, uid TEXT NOT NULL, msg_ids TEXT NOT NULL DEFAULT '[]', "
    "verdict TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS bf_tells_kind ON bf_tells (kind, id)",
    "CREATE INDEX IF NOT EXISTS bf_tells_ts ON bf_tells (ts)",
)


class TellStore:
    def tell_note(self, now: float, day: str, rows, sid: str, uid: str, ids, marked: int, planted: bool) -> None:
        """一轮记一次。rows 是 [(哪种, 词表认没认出, 她标没标)]，两边都没认出的不进表，只算进当天的轮数。"""
        ids = json.dumps([int(i) for i in ids][-8:])
        with self.transaction():
            last = 0
            for kind, word, hers in rows:
                last = self._exec("INSERT INTO bf_tells (ts, kind, word, hers, sid, uid, msg_ids) VALUES (?,?,?,?,?,?,?)",
                                  (now, kind, int(word), int(hers), sid, uid, ids))
            if last:
                self._exec("DELETE FROM bf_tells WHERE id <= ?", (last - MOST,))
            days = self.tell_days()
            row = days.setdefault(day, [0, 0, 0])
            for i, n in enumerate((1, marked, int(planted))):
                row[i] += n
            self.kv_set(DAYS, json.dumps({d: days[d] for d in sorted(days)[-KEEP_DAYS:]}))

    def tell_days(self) -> dict:
        """{日期: [回了几轮, 标了几个, 因为聊天里有人写过记号而不认的几轮]}"""
        try:
            data = json.loads(self.kv_get(DAYS, "") or "{}")
            return {str(d): [int(x) for x in v] for d, v in data.items() if len(v) == 3}
        except (ValueError, TypeError, AttributeError):
            return {}

    def tell_counts(self, since: float) -> list:
        return self._all("SELECT kind, word, hers, verdict, COUNT(*) AS n FROM bf_tells WHERE ts >= ? "
                         "GROUP BY kind, word, hers, verdict", (since,))

    def tell_split(self, kind: str, since: float, before: int = 0, limit: int = 20) -> list:
        """两边不一样的，新的在前。"""
        return self._all("SELECT * FROM bf_tells WHERE kind = ? AND word != hers AND ts >= ? AND (? = 0 OR id < ?) "
                         "ORDER BY id DESC LIMIT ?", (kind, since, before, before, limit))

    def tell_get(self, ident: int, since: float):
        return self._one("SELECT * FROM bf_tells WHERE id = ? AND ts >= ?", (int(ident), since))

    def tell_judge(self, ident: int, verdict: str) -> int:
        return self._exec_count("UPDATE bf_tells SET verdict = ? WHERE id = ? AND word != hers", (verdict, int(ident)))
