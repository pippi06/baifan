"""会话记录、摘要进度、成员和对话统计。与 Database 共用连接、锁及事务。"""

from __future__ import annotations

import json
import sqlite3
import time


class MessageStore:
    # ---------- 消息 ----------

    def add_message(
        self,
        sid: str,
        uid: str,
        name: str,
        text: str,
        is_bot: bool = False,
        reply_to: str = "",
        to_bot: bool = False,
    ) -> int:
        return self._exec(
            "INSERT INTO messages (ts, sid, uid, name, text, is_bot, reply_to, to_bot) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), sid, uid, name, text, int(is_bot), reply_to, int(to_bot)),
        )

    def add_living_reply(self,sid,uid,name,text,is_bot,reply_to,question_ids):
        """一次性记入原始对话和使用范围。人格专属经历不送去生成共用的生活摘要。"""
        with self.transaction():
            mid=self.add_message(sid,uid,name,text,is_bot,reply_to)
            ids=[i for i in question_ids if type(i) is int and i>0]
            for i in [mid,*ids]:
                self._exec("INSERT OR IGNORE INTO kv(key,value) SELECT 'living:turn:' || id,'1' "
                           "FROM messages WHERE id=? AND sid=?",(i,sid))
            self.after_commit(lambda: setattr(self,"_living_turns",True))
            return mid

    def living_ids(self,rows):
        if not self._living_turns:
            return set()
        keys=["living:turn:"+str(r["id"]) for r in rows if "is_bot" in r.keys() and "id" in r.keys()]
        hidden=set()
        for start in range(0,len(keys),500):
            part=keys[start:start+500]
            sql="SELECT key FROM kv WHERE key IN ("+",".join("?" for _ in part)+")"
            hidden.update(int(r["key"].split(":")[-1]) for r in self._all(sql,tuple(part)))
        return hidden

    def recent_messages(
        self, sid: str, limit: int, before_id: int | None = None
    ) -> list[sqlite3.Row]:
        """最近 limit 条，按时间正序返回。"""
        if before_id:
            rows = self._all(
                "SELECT * FROM messages WHERE sid = ? AND id < ? ORDER BY id DESC LIMIT ?",
                (sid, before_id, limit),
            )
        else:
            rows = self._all(
                "SELECT * FROM messages WHERE sid = ? ORDER BY id DESC LIMIT ?",
                (sid, limit),
            )
        return list(reversed(rows))

    def bot_times(self, since: float, limit: int = 4000) -> list[sqlite3.Row]:
        """她最近几天在各会话开口的时间，只有会话和时间，没有正文。"""
        rows = self._all(
            "SELECT sid, ts FROM messages WHERE is_bot = 1 AND uid <> 'note' AND ts >= ? ORDER BY id DESC LIMIT ?", (since, limit))
        return list(reversed(rows))

    def recent_bot_messages(self, sid: str, limit: int, since: float = 0.0) -> list[sqlite3.Row]:
        """机器人自己最近说的 limit 句，按时间正序返回。"""
        rows = self._all(
            "SELECT * FROM messages WHERE sid = ? AND is_bot = 1 AND uid <> 'note' AND ts >= ? "
            "ORDER BY id DESC LIMIT ?",
            (sid, since, limit),
        )
        return list(reversed(rows))

    def messages_after(self, sid: str, after_id: int, limit: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM messages WHERE sid = ? AND id > ? ORDER BY id ASC LIMIT ?",
            (sid, after_id, limit),
        )

    def count_after(self, sid: str, after_id: int) -> int:
        """after_id 之后有多少条人发的消息。"""
        row = self._one(
            "SELECT COUNT(*) AS c FROM messages WHERE sid = ? AND id > ? AND is_bot = 0",
            (sid, after_id),
        )
        return int(row["c"]) if row else 0

    def messages_between(self, sid: str, first: int, last: int, limit: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM messages WHERE sid = ? AND id >= ? AND id <= ? ORDER BY id ASC LIMIT ?",
            (sid, first, last, limit),
        )

    def search_messages(self, sid: str, keyword: str, limit: int) -> list[sqlite3.Row]:
        """在一个会话还留着的原始聊天记录里按关键词找，新的在前。指令不算。"""
        return self._all(
            "SELECT * FROM messages WHERE sid = ? AND instr(text, ?) > 0 "
            "AND substr(text, 1, 1) != '/' ORDER BY id DESC LIMIT ?",
            (sid, keyword, limit),
        )

    def summary_pending(self, sid: str) -> list[dict]:
        """尚未整理的区间，含首尾编号。历史缺口只作记录，不自动回补。"""
        return json.loads(self.kv_get(f"sum_pending:{sid}") or "[]")

    def summary_backlog_count(self, sid: str) -> int:
        """按实际保留的原文计数，不能用全库消息编号之差估算。"""
        return sum(self._one(
            "SELECT COUNT(*) AS n FROM messages WHERE sid = ? AND id BETWEEN ? AND ?",
            (sid, item["start"], item["end"]),
        )["n"] for item in self.summary_pending(sid) if item["reason"] == "积压")

    def summary_backlog_page(self, sid: str, limit: int):
        """按需只取最旧的一页，过期无原文的区间仍保留记录。"""
        for item in self.summary_pending(sid):
            if item["reason"] == "积压":
                rows = self.messages_between(sid, item["start"], item["end"], limit)
                if rows:
                    return rows
        return []

    def summary_range(self, sid: str, start: int, end: int, reason: str = "", *, retry=False):
        """登记缺口，或仅核销实际成功的一页。重复失败覆盖原区间，不累计重复记录。"""
        with self.transaction():
            pending = self.summary_pending(sid)
            keep = []
            for item in pending:
                if item["end"] < start or item["start"] > end:
                    keep.append(item)
                    continue
                # 读到的页宽或保留期发生变化时，不能把页外的缺口一起清掉。
                if item["start"] < start:
                    keep.append(dict(item, end=start - 1))
                if item["end"] > end:
                    next_id = end + 1
                    if not reason and item["reason"] == "积压":
                        # 编号全库共享，补完一页后按本会话的下一条续，避免留下别的会话的空区间。
                        tail = self.messages_between(sid, next_id, item["end"], 1)
                        if not tail:
                            continue
                        next_id = tail[0]["id"]
                    keep.append(dict(item, start=next_id))
            if reason:
                keep.append({"start": start, "end": end, "reason": reason})
            keep.sort(key=lambda item: item["start"])
            if keep != pending:
                self.kv_set(f"sum_pending:{sid}", json.dumps(keep, ensure_ascii=False))
            if retry:
                self.kv_set(f"sum_fail:{sid}", f"{start}-{end}")

    def summary_retry(self, sid: str) -> tuple[int | None, int, float | None]:
        """同一页失败的计数：(首条编号, 次数, 最近一次失败时间)。

        格式为 "首条编号:次数:时间:内容类次数[:t]"，末尾的 t 表示最近一次是限流、超时这类临时故障。
        2.1.2 留下的 "首条编号:次数" 没有时间，返回 None。"""
        first, count, ts = ((self.kv_get(f"sum_retry211:{sid}") or "").split(":") + ["", "", ""])[:3]
        if not first.isdigit() or not count.isdigit():
            return None, 0, None
        return int(first), int(count), float(ts) if ts.isdigit() else None

    def summary_retry_extra(self, sid: str) -> tuple[int, bool]:
        """(其中模型输出不可用的次数, 最近一次是不是临时故障)。只有前者决定要不要放弃这一页。"""
        parts = (self.kv_get(f"sum_retry211:{sid}") or "").split(":")
        content = parts[3] if len(parts) > 3 and parts[3].isdigit() else "0"
        return int(content), parts[-1] == "t"

    def summary_page(self, sid: str, limit: int, jump: int, *, readonly=False):
        """一次读出当前页和跳过的真实区间。暂停探针不申请写锁、不登记积压。"""
        with self.serialized() if readonly else self.transaction():
            ptr = int(self.kv_get(f"sum_ptr:{sid}", "0") or 0)
            # 上次跳到最新页却未提交时，已登记的积压区间仍在进度之后。
            # 先从它后面恢复固定失败页。只移动这次读取的起点，成功提交才写 sum_ptr。
            pending = self.summary_pending(sid)
            after = ptr
            for item in pending:
                if item["end"] <= after:
                    continue
                if item["reason"] == "积压":
                    after = item["end"]
                    continue
                # 即使等重试时积压已超过阈值，也先处理失败页，不能用新一轮跳页覆盖它。
                # 例外：这页已按内容错误失败满三次（进入退避），后面又积压超过跳页阈值时，
                # 按积压规则把它并入登记的积压区间，不让一页长期挡住整个会话。
                head = self.messages_after(sid, after, 1)
                failed, count, failed_at = self.summary_retry(sid)
                if (failed == item["start"] and count >= 3 and failed_at is not None
                        and self.count_after(sid, after) > limit * jump):
                    break
                if head and head[0]["id"] == item["start"]:
                    first, last = item["start"], item["end"]
                    retry = self.messages_between(sid, first, last, limit)
                    if retry and retry[0]["id"] == first and retry[-1]["id"] == last:
                        return retry, None
                break
            ptr = after
            backlog = self.count_after(sid, ptr)
            if backlog > limit * jump:
                rows = self.recent_messages(sid, limit)
                if rows and any(not r["is_bot"] for r in rows):
                    first = self.messages_after(sid, ptr, 1)
                    last = self.recent_messages(sid, 1, before_id=rows[0]["id"])
                    if first and last and first[0]["id"] <= last[0]["id"]:
                        start, end = first[0]["id"], last[0]["id"]
                        if not readonly:
                            self.summary_range(sid, start, end, "积压")
                        return rows, (backlog, start, end)
                # 尾页全是播报时，仍从旧进度读取，不能为了跳过播报漏掉积压的人话。
            rows = self.messages_after(sid, ptr, limit)
            if rows:
                # 重试时按原边界读取，不把之后新来的话混进去。兼容升级前的失败标记。
                start = rows[0]["id"]
                first, _, last = self.kv_get(f"sum_fail:{sid}").partition("-")
                if first == str(start) and last.isdigit() and int(last) >= start:
                    rows = [r for r in rows if r["id"] <= int(last)]
                else:
                    # 鉴权失败只登记区间，不占一次普通重试。
                    for item in pending:
                        if item["start"] == start and item["reason"] != "积压":
                            rows = [r for r in rows if r["id"] <= item["end"]]
                            break
            return rows, None

    def last_messages(self, since: float) -> list[sqlite3.Row]:
        """最近有人说过话的每个会话：最后一条人话的编号和时间（重启后找回没整理完的会话用）。"""
        return self._all(
            "SELECT sid, MAX(id) AS last_id, MAX(ts) AS last_ts FROM messages "
            "WHERE is_bot = 0 AND ts >= ? GROUP BY sid",
            (since,),
        )

    def groups_of(self, uid: str) -> set[str]:
        """这个人在哪些群里说过话（返回群号）。"""
        rows = self._all(
            "SELECT DISTINCT sid FROM messages WHERE uid = ? AND is_bot = 0 AND sid LIKE 'g:%'", (uid,)
        )
        return {str(r["sid"])[2:] for r in rows}

    def members_of(self, sid: str) -> set[str]:
        """在这个会话里说过话的人。"""
        rows = self._all("SELECT DISTINCT uid FROM messages WHERE sid = ? AND is_bot = 0", (sid,))
        return {str(r["uid"]) for r in rows}

    def last_human_ts(self, uid: str) -> float:
        """这个人最后一次说话是什么时候（群里、私聊都算）；没说过返回 0。"""
        row = self._one("SELECT MAX(ts) AS t FROM messages WHERE uid = ? AND is_bot = 0", (uid,))
        return float(row["t"] or 0) if row is not None else 0.0

    def talks_elsewhere(
        self, uid: str, here: str, since: float, limit: int, with_private: bool
    ) -> list[sqlite3.Row]:
        """这个人最近在别的会话里跟她说过的话，连同她紧接着回的那句。按时间正序。

        群里只算冲着她说的（to_bot），私聊里的都算。with_private=False 时不带私聊的。
        """
        own = f"p:{uid}"
        rows = self._all(
            "SELECT * FROM messages WHERE uid = ? AND is_bot = 0 AND sid != ? AND ts >= ? "
            "AND (to_bot = 1 OR sid = ?) ORDER BY id DESC LIMIT ?",
            (uid, here, since, own, limit * 3),
        )
        if not with_private:
            rows = [r for r in rows if r["sid"] != own]
        rows = rows[:limit]
        out: dict[int, sqlite3.Row] = {}
        for r in rows:
            out[int(r["id"])] = r
            reply = self._reply_to(r, uid)
            if reply is not None:
                out[int(reply["id"])] = reply
        return [out[k] for k in sorted(out)]

    def _reply_to(self, r, uid: str):
        """她对这句话的回话。只认确实是回这个人的：

        新数据里她的每句话都记着是回谁的（reply_to），按这个精确配对；
        旧数据没记，就取紧跟着的那句，但中间要是有别人也在跟她说话，分不清是回谁的，宁可不带。"""
        cands = self._all(
            "SELECT * FROM messages WHERE sid = ? AND id > ? AND is_bot = 1 AND uid <> 'note' AND ts <= ? "
            "ORDER BY id LIMIT 4",
            (r["sid"], r["id"], float(r["ts"]) + 180),
        )
        for c in cands:
            if c["reply_to"] == uid:
                return c
        for c in cands:
            if c["reply_to"]:
                continue  # 明确是回别人的
            other = self._one(
                "SELECT 1 AS x FROM messages WHERE sid = ? AND id > ? AND id < ? AND is_bot = 0 "
                "AND uid != ? AND (to_bot = 1 OR sid LIKE 'p:%') LIMIT 1",
                (r["sid"], r["id"], c["id"], uid),
            )
            return None if other is not None else c
        return None

    def human_after(self, sid: str, msg_id: int) -> bool:
        """这条之后，这个会话里又有人说话了吗。"""
        row = self._one(
            "SELECT 1 AS x FROM messages WHERE sid = ? AND id > ? AND is_bot = 0 LIMIT 1",
            (sid, msg_id),
        )
        return row is not None

    def user_messages_from(self, sid: str, uid: str, from_id: int) -> list[sqlite3.Row]:
        """某个人从 from_id 这条开始连着发的消息（防抖合并用）。"""
        return self._all(
            "SELECT * FROM messages WHERE sid = ? AND uid = ? AND id >= ? "
            "AND is_bot = 0 ORDER BY id ASC LIMIT 8",
            (sid, uid, from_id),
        )

    def get_message(self, msg_id: int):
        return self._one("SELECT * FROM messages WHERE id = ?", (msg_id,))

    def bot_message_near(self, sid: str, ts: float, window: float = 90.0):
        """找机器人在某个时刻发出的那条消息（别人引用它的话时用来对上号）。

        旧数据时间在发送前，新数据在发送返回后；保留原有两秒时差容忍。
        """
        return self._one(
            "SELECT * FROM messages WHERE sid = ? AND is_bot = 1 AND ts BETWEEN ? AND ? "
            "ORDER BY ts DESC, id DESC LIMIT 1",
            (sid, ts - window, ts + 2),
        )

    def message_stats(self, sid: str, start: float, end: float) -> tuple[int, int]:
        row = self._one(
            "SELECT COUNT(*) AS c, COUNT(DISTINCT uid) AS u FROM messages "
            "WHERE sid = ? AND ts >= ? AND ts < ? AND is_bot = 0",
            (sid, start, end),
        )
        return (int(row["c"]), int(row["u"])) if row else (0, 0)

    def purge_messages(self, before_ts: float) -> int:
        return self._exec_count("DELETE FROM messages WHERE ts < ?", (before_ts,))

    # ---------- 人 ----------

    def touch_person(self, uid: str, name: str, with_bot: bool = False) -> None:
        """记一笔"这个人说话了"。昵称变了会把旧昵称留在 aliases 里。"""
        with self.transaction():
            self._touch_person(uid, name, with_bot)

    def _touch_person(self, uid, name, with_bot):
        now = time.time()
        row = self._one("SELECT name, aliases FROM people WHERE uid = ?", (uid,))
        if row is None:
            self._exec(
                "INSERT INTO people (uid, name, aliases, msgs, with_bot, last_seen, "
                "last_with_bot) VALUES (?, ?, '[]', 1, ?, ?, ?)",
                (uid, name, int(with_bot), now, now if with_bot else 0),
            )
            return
        aliases = row["aliases"]
        if name and name != row["name"]:
            try:
                names = [n for n in json.loads(aliases) if n != name]
            except Exception:
                names = []
            if row["name"]:
                names.append(row["name"])
            aliases = json.dumps(names[-4:], ensure_ascii=False)
        if with_bot:
            self._exec(
                "UPDATE people SET name = ?, aliases = ?, msgs = msgs + 1, "
                "with_bot = with_bot + 1, last_seen = ?, last_with_bot = ? WHERE uid = ?",
                (name or row["name"], aliases, now, now, uid),
            )
        else:
            self._exec(
                "UPDATE people SET name = ?, aliases = ?, msgs = msgs + 1, "
                "last_seen = ? WHERE uid = ?",
                (name or row["name"], aliases, now, uid),
            )

    def bump_with_bot(self, uid: str) -> None:
        self._exec(
            "UPDATE people SET with_bot = with_bot + 1, last_with_bot = ? WHERE uid = ?",
            (time.time(), uid),
        )

    def get_person(self, uid: str):
        return self._one("SELECT * FROM people WHERE uid = ?", (uid,))

    def all_people(self) -> list[sqlite3.Row]:
        return self._all("SELECT uid, name, aliases FROM people")

    # ---------- 对话概括 ----------

    def add_digest(self, sid: str, text: str) -> int:
        return self._exec(
            "INSERT INTO digests (sid, ts, text) VALUES (?, ?, ?)",
            (sid, time.time(), text),
        )

    def recent_digests(self, sid: str, limit: int, since: float = 0) -> list[sqlite3.Row]:
        rows = self._all(
            "SELECT * FROM digests WHERE sid = ? AND ts >= ? ORDER BY id DESC LIMIT ?",
            (sid, since, limit),
        )
        return list(reversed(rows))

    def purge_digests(self, before_ts: float) -> int:
        return self._exec_count("DELETE FROM digests WHERE ts < ?", (before_ts,))
