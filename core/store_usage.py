"""用量流水和计价汇总。与 Database 共用连接、锁及事务。"""

from __future__ import annotations

import json
import sqlite3
import time

from .store_schema import reclaim_pages


class UsageStore:
    # ---------- 用量 ----------

    @staticmethod
    def _priced_key(day, source):
        return "daily281:" + day if source is None else "daily282:" + day + ":" + source

    def priced_totals(self, day, source=None):
        # 按线路计价的部分单独存，兜底价调整后也不重算已知的历史费用。
        try:
            values = json.loads(self.kv_get(self._priced_key(day, source), "[]"))
            if (isinstance(values, list) and len(values) == 4
                    and all(type(n) is int and n >= 0 for n in values[:3])
                    and type(values[3]) in (int, float) and 0 <= values[3] < 1e20):
                return values
        except (TypeError, ValueError):
            pass
        return [0, 0, 0, 0.0]

    def quoted_usage(self, day, source, model, io, ic, out, amount):
        # 两份摘要和用量明细在同一事务中提交。保留 2.8.1 的日合计以便平滑升级。
        with self.transaction():
            for scope in (None, source):
                priced = self.priced_totals(day, scope)
                totals = [a + b for a, b in zip(priced, (io, ic, out, amount))]
                self.kv_set(self._priced_key(day, scope), json.dumps(totals, allow_nan=False))
            self.add_usage(day, source, model, io, ic, out, amount=amount)

    def add_usage(
        self, day: str, source: str, model: str, io: int, ic: int, out: int, *, amount=None
    ) -> None:
        with self._lock:
            self._exec(
                "INSERT INTO usage (ts, day, source, model, input_other, input_cached, output) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (time.time(), day, source, model, io, ic, out),
            )
            # 事务提交后再发布不可变的来源统计。已按线路计价的 token 不再套用兜底价。
            def publish():
                tally = self.__dict__.get("_usage_tally")
                if tally is not None and tally["day"] == day:
                    row = tally["rows"].get(source, (0, 0, 0, 0, 0.0))
                    add = (1, io, ic, out, 0.0) if amount is None else (1, 0, 0, 0, amount)
                    tally["rows"][source] = tuple(a + b for a, b in zip(row, add))

            if self._tx:
                self.after_commit(publish)
            else:
                publish()

    def day_totals(self, day):
        with self._lock:
            return self.usage_total(day), self.priced_totals(day)

    def usage_report(self, days):
        with self._lock:
            rows = self.usage_by_source(days[0]) if len(days) == 1 else self.usage_by_day(days)
            return rows, {day: self.priced_totals(day) for day in days}

    def usage_by_source(self, day: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT source, COUNT(*) AS calls, SUM(input_other) AS io, "
            "SUM(input_cached) AS ic, SUM(output) AS o FROM usage WHERE day = ? "
            "GROUP BY source ORDER BY calls DESC",
            (day,),
        )

    def usage_by_day(self, days: list[str]) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(days))
        return self._all(
            f"SELECT day, COUNT(*) AS calls, SUM(input_other) AS io, "
            f"SUM(input_cached) AS ic, SUM(output) AS o FROM usage "
            f"WHERE day IN ({marks}) GROUP BY day ORDER BY day DESC",
            tuple(days),
        )

    def usage_total(self, day: str) -> tuple[int, int, int]:
        row = self._one(
            "SELECT SUM(input_other) AS io, SUM(input_cached) AS ic, SUM(output) AS o "
            "FROM usage WHERE day = ?",
            (day,),
        )
        if not row:
            return 0, 0, 0
        return int(row["io"] or 0), int(row["ic"] or 0), int(row["o"] or 0)

    def purge_usage(self, before_ts: float) -> int:
        with self.transaction():
            removed = self._exec_count("DELETE FROM usage WHERE ts < ?", (before_ts,))
            # 日摘要要等该日期的明细全部过期后才删除，避免跨时区和半天清理误删。
            self._exec("DELETE FROM kv WHERE (key GLOB 'daily281:*' OR key GLOB 'daily282:*') "
                       "AND NOT EXISTS (SELECT 1 FROM usage WHERE day=substr(kv.key,10,10))")
            if removed:
                self.after_commit(lambda: self.__dict__.pop("_usage_tally", None))
            reclaim_pages(self._conn)
            return removed
