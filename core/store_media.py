"""表情审核与生活日程。与 Database 共用连接、锁及事务。"""

from __future__ import annotations

import sqlite3
import time

IMAGE_FIELDS = {
    "url", "path", "is_sticker", "descr", "category", "status", "tried", "origin", "vision_ok", "seen",
}


class MediaStore:
    # ---------- 图片 / 表情包 ----------

    def see_image(self, key: str, url: str, is_sticker: bool):
        """仅记录群里的图片。旧库已收录的图片重遇时保留原有审核结果。"""
        now = time.time()
        with self.transaction():
            # 尚未收录的旧记录，从新版本首次公开出现时重新起算。
            self._exec(
                "UPDATE images SET seen=0, url='', path='', descr='', category='', "
                "tried=0, vision_ok=0, is_sticker=0, first_ts=?, origin='group' "
                "WHERE key=? AND origin='unknown' AND status='seen'",
                (now, key),
            )
            self._exec(
                "INSERT INTO images (key, url, is_sticker, seen, first_ts, last_ts, origin) "
                "VALUES (?, ?, ?, 1, ?, ?, 'group') ON CONFLICT(key) DO UPDATE SET "
                "seen = seen + 1, last_ts = excluded.last_ts, "
                "url = CASE WHEN excluded.url != '' THEN excluded.url ELSE url END, "
                "is_sticker = MAX(is_sticker, excluded.is_sticker) "
                "WHERE origin IN ('group', 'manual')",
                (key, url, int(is_sticker), now, now),
            )
            return self.get_image(key)

    def get_image(self, key: str):
        return self._one("SELECT * FROM images WHERE key = ?", (key,))

    def get_image_by_id(self, image_id: int):
        return self._one("SELECT * FROM images WHERE id = ?", (image_id,))

    def set_image(self, key: str, **fields) -> int:
        sets, params = [], []
        for k, v in fields.items():
            if k in IMAGE_FIELDS and v is not None:
                sets.append(f"{k} = ?")
                params.append(v)
        if not sets:
            return 0
        params.append(key)
        return self._exec_count(
            f"UPDATE images SET {', '.join(sets)} WHERE key = ?", tuple(params)
        )

    def retire_image(self, row, *, broken: bool = False) -> int:
        """仅撤回仍对应这份快照的失效文件，不覆盖后续的删除、审核或换图。"""
        return self._exec_count(
            "UPDATE images SET status='seen', path='', tried=CASE WHEN ? THEN 0 ELSE tried END "
            "WHERE id=? AND key=? AND status=? AND origin=? AND path=? "
            "AND status IN ('approved','pending') AND origin IN ('group','manual')",
            (int(broken), row["id"], row["key"], row["status"], row["origin"], row["path"]),
        )

    @staticmethod
    def _image_filter(status: str):
        # review 只给管理员私聊浏览，不能用于批量通过或选图。
        if status == "review":
            return "(status='pending' OR (status='approved' AND origin='unknown'))", ()
        if status == "approved":
            # 0.8.23 没有来源列。沿用已通过的结果，不把旧图伪标为群聊来源。
            return "status=? AND origin IN ('group','manual','unknown')", (status,)
        if status == "pending":
            return "status=? AND origin IN ('group','manual')", (status,)
        return "status=?", (status,)

    def list_images(self, status: str, limit: int = 20, category: str = "", *, offset: int = 0):
        where, params = self._image_filter(status)
        if category:
            where += " AND category=?"
            params += (category,)
        return self._all(
            f"SELECT * FROM images WHERE {where} ORDER BY id ASC LIMIT ? OFFSET ?", (*params, limit, offset)
        )

    def count_images(self, status: str) -> int:
        where, params = self._image_filter(status)
        row = self._one(f"SELECT COUNT(*) AS c FROM images WHERE {where}", params)
        return int(row["c"]) if row else 0

    def sticker_categories(self) -> list[sqlite3.Row]:
        where, params = self._image_filter("approved")
        return self._all(
            f"SELECT category, COUNT(*) AS c FROM images WHERE {where} "
            "AND category != '' GROUP BY category ORDER BY c DESC", params
        )

    def undescribed_stickers(self, limit: int = 20) -> list[sqlite3.Row]:
        """还没认出来是什么的表情，已经在库里用着的排前面。"""
        return self._all(
            "SELECT * FROM images WHERE is_sticker = 1 AND descr = '' AND tried < 2 "
            "AND status IN ('approved', 'pending') AND origin IN ('group','manual') "
            "ORDER BY (status = 'approved') DESC, id DESC LIMIT ?",
            (limit,),
        )

    def purge_seen_images(self, before_ts: float) -> int:
        """只清理过期未入库、无文件的记录。保留审核、拒绝和来源未知的旧记录。"""
        return self._exec_count(
            "DELETE FROM images WHERE status='seen' AND origin='group' AND path='' AND last_ts<?",
            (before_ts,),
        )

    def described_images(self) -> list[sqlite3.Row]:
        return self._all(
            "SELECT key, is_sticker, descr, category FROM images WHERE origin IN ('group','manual') "
            "ORDER BY (status='approved') DESC, last_ts DESC, id DESC LIMIT 4096"
        )

    # ---------- 她自己的日子 ----------

    def life_get(self, day: str):
        return self._one("SELECT * FROM life_days WHERE day = ?", (day,))

    def life_put(self, day: str, slots: str, line: str, share: str) -> None:
        # 重排只改日程内容，当天已经用过的分享机会不能恢复。
        self._exec(
            "INSERT INTO life_days (day, slots, line, share, shared, compressed, created) "
            "VALUES (?, ?, ?, ?, 0, 0, ?) "
            "ON CONFLICT(day) DO UPDATE SET slots = excluded.slots, line = excluded.line, "
            "share = excluded.share",
            (day, slots, line, share, time.time()),
        )

    def life_claim_share(self, day: str, share: str) -> bool:
        """同一天只允许一次尝试，重排前取出的旧分享也不能抢占新日程。"""
        return self._exec_count(
            "UPDATE life_days SET shared = 1 WHERE day = ? AND shared = 0 AND share = ?",
            (day, share),
        ) == 1

    def life_share_back(self, day: str, share: str) -> None:
        """领了又被别的主动消息抢先占了群：放回去，隔一会儿再说。"""
        self._exec("UPDATE life_days SET shared = 0 WHERE day = ? AND shared = 1 AND share = ?", (day, share))

    def life_recent(self, before_day: str, limit: int) -> list[sqlite3.Row]:
        """before_day 之前、还没压缩的日子，新的在前。"""
        return self._all(
            "SELECT * FROM life_days WHERE day < ? AND compressed = 0 ORDER BY day DESC LIMIT ?",
            (before_day, limit),
        )

    def life_mark(self, days: list[str], field: str) -> None:
        if field not in ("shared", "compressed") or not days:
            return
        marks = ",".join("?" for _ in days)
        self._exec(f"UPDATE life_days SET {field} = 1 WHERE day IN ({marks})", tuple(days))
