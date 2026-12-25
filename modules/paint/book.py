"""画图账本。一次生成占一行，生成、投递、付费和原图保留彼此独立。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading

from astrbot.api import logger

_MICRO = 1_000_000
_MIB = 1024 * 1024
_DEFAULT = dict(per_group=0, per_auto=0, rate=0, daily=0, monthly=0, days=0, space=0, protect=True)
_LIMITS = dict(per_group=100_000, per_auto=100_000, rate=10_000, days=36_500, space=1_048_576)
_GUARDS = dict(max_requests=100_000, pause_after=20)
_FILTERS = dict(scope=("group", "private", "public"), purpose=("draw", "edit", "life", "selfie", "test"),
                source=("panel", "qq", "auto"), status=("queued", "running", "done", "failed", "unknown", "cancelled"))
_ID = re.compile(r"[0-9a-f]{32}")
_FILE = re.compile(r"([0-9a-f]{32})\.(png|jpg|webp|gif)")
_OPTIONS = {"mode", "purpose", "prompt", "original", "refs", "look", "outfit", "scene", "style", "scope",
            "engine", "model", "size", "count", "watermark", "portrait_lock", "style_label"}
_PRIVATE = re.compile(r"(?i)(?:https?://|base64://|file://|data:image/|(?:sk|rk)-[a-z0-9_\-]{10,}"
                      r"|(?:api[_\- ]?key|authorization|bearer|access_token)\s*[:= ]\s*)[^\s，。]*")


def _micros(value, ceiling=1_000_000_000):
    if type(value) not in (int, float) or not 0 <= value <= ceiling:
        raise ValueError(f"金额须在 0 到 {ceiling} 元之间。")
    amount = Decimal(str(value)) * _MICRO
    if amount != amount.to_integral_value():
        raise ValueError("金额最多保留六位小数。")
    return int(amount)


def _yuan(amount):
    return amount / _MICRO if amount is not None else None


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"请填写 {low} 到 {high} 之间的整数。")
    return value


def _text(value, maximum=256):
    if not isinstance(value, str) or "\0" in value or len(value) > maximum:
        raise ValueError("画图参数无效或文字过长，请核对。")
    return value


def _day(value):
    value = _text(value, 10)
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("请使用有效日期，例如 2026-12-13。")


def _validate_policy(changes):
    if not isinstance(changes, dict) or changes.keys() - _DEFAULT.keys() - _GUARDS.keys():
        raise ValueError("只能修改画廊、群额度、自动额度、频率与预算。个人和全局张数请到画图设置修改。")
    result = {}
    for k, v in changes.items():
        if k == "protect":
            if type(v) is not bool:
                raise ValueError("请确认是否保护收藏。")
            result[k] = v
        elif k in _LIMITS:
            result[k] = _integer(v, 0, _LIMITS[k])
        elif k in _GUARDS:
            result[k] = _integer(v, 1, _GUARDS[k])
        else:
            result[k] = _yuan(_micros(v))
    return result


_SCHEMA = """
CREATE TABLE IF NOT EXISTS policy(
 id INTEGER PRIMARY KEY CHECK (id=1), document TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_guard(
 id INTEGER PRIMARY KEY CHECK (id=1),
 max_requests INTEGER NOT NULL CHECK(max_requests BETWEEN 1 AND 100000),
 pause_after INTEGER NOT NULL CHECK(pause_after BETWEEN 1 AND 20)
);
CREATE TABLE IF NOT EXISTS request_retry(
 day TEXT NOT NULL, attempted REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS retry_day ON request_retry(day);
CREATE INDEX IF NOT EXISTS retry_time ON request_retry(attempted);
CREATE TABLE IF NOT EXISTS qq_resume(
 day TEXT NOT NULL, uid TEXT NOT NULL, through_row INTEGER NOT NULL, PRIMARY KEY(day, uid)
);
CREATE TABLE IF NOT EXISTS trim_consent(
 id INTEGER PRIMARY KEY CHECK (id=1), space INTEGER NOT NULL, later REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS refused(
 id TEXT NOT NULL PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS receipts(
 day TEXT NOT NULL, uid TEXT NOT NULL, mine INTEGER NOT NULL, total INTEGER NOT NULL,
 PRIMARY KEY(day,uid)
);
CREATE TABLE IF NOT EXISTS art(
 id TEXT NOT NULL PRIMARY KEY, batch TEXT NOT NULL, created REAL NOT NULL, day TEXT NOT NULL,
 uid TEXT NOT NULL, gid TEXT NOT NULL, source TEXT NOT NULL, purpose TEXT NOT NULL,
 scope TEXT NOT NULL, model TEXT NOT NULL, engine TEXT NOT NULL, payload TEXT NOT NULL,
 price INTEGER, managed INTEGER NOT NULL, admin INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued', started REAL, delivery TEXT NOT NULL DEFAULT 'none',
 note TEXT NOT NULL DEFAULT '', elapsed REAL NOT NULL DEFAULT 0, cost INTEGER,
 favorite INTEGER NOT NULL DEFAULT 0, draft INTEGER NOT NULL DEFAULT 0,
 suffix TEXT NOT NULL DEFAULT '', bytes INTEGER NOT NULL DEFAULT 0, digest TEXT NOT NULL DEFAULT '',
 removed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS art_day ON art(day,source);
CREATE INDEX IF NOT EXISTS art_recent ON art(coalesce(started,created));
CREATE INDEX IF NOT EXISTS art_gallery ON art(removed,created);
CREATE INDEX IF NOT EXISTS art_queue ON art(status);
CREATE INDEX IF NOT EXISTS art_qq_user ON art(day,uid) WHERE source='qq';
CREATE INDEX IF NOT EXISTS art_qq_session ON art(uid,gid,scope) WHERE source='qq';
"""


class Book:
    def __init__(self, paint):
        self.paint = paint
        self._lock = getattr(paint, "_quota_lock", None) or threading.RLock()
        self._db = None
        self._settling = set()
        self._trimming = None
        self._trim_told = False
        self._root = Path(paint.data_dir).resolve()
        self._archive = self._root / "archive"
        self._out = self._root / "out"
        try:
            self._archive.mkdir(mode=0o700, parents=True, exist_ok=True)
            file = self._root / "art.sqlite3"
            if file.is_symlink() or self._archive.is_symlink():
                raise ValueError("画图账本和原图目录不能使用符号链接。")
            self._db = sqlite3.connect(file, timeout=0.5, check_same_thread=False, isolation_level=None)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA secure_delete=ON")
            self._db.executescript(_SCHEMA)
            with self._tx(write=True) as db:
                # 独立存放新规则，旧版仍可读取原 policy。升级不重写现有订单或改动送达额度。
                new = db.execute("INSERT OR IGNORE INTO policy VALUES(1,?)", (json.dumps(_DEFAULT),)).rowcount
                old_limit = self.paint.ci("limit", "per_day", 50)
                cap = min(old_limit, 50) if not new and old_limit > 0 else 50
                db.execute("INSERT OR IGNORE INTO request_guard VALUES(1,?,3)", (cap,))
                self._settings(db)
                self._recover(db)
                self._restore_receipts(db)
        except (OSError, sqlite3.Error, ValueError):
            self.close()
            raise ValueError("画图账本初始化失败，请检查数据目录、磁盘和备份。") from None

    @contextmanager
    def _tx(self, write=False):
        with self._lock:
            db = self._db
            if db is None:
                raise ValueError("画图工作室已关闭，请刷新。")
            try:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield db
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            except (OSError, sqlite3.Error, UnicodeError, json.JSONDecodeError, OverflowError):
                raise ValueError("画图记录暂时无法读写，请检查存储并刷新。") from None

    def _recover(self, db):
        # 不把任何旧请求重新发给模型或 QQ。未确认的生成保留预算预估。
        db.execute("UPDATE art SET status='cancelled',note='上一次运行已结束，未开始生成。' WHERE status='queued'")
        db.execute("UPDATE art SET status='unknown',note='生成中断，费用待核对，请勿直接重试。' WHERE status='running'")
        db.execute("UPDATE art SET delivery='unknown',note='投递中断，请先核对原会话。' WHERE delivery='sending'")
        # 清理操作先临时改名再提交账本。进程意外中断时按已提交的账本决定恢复或清除。
        for p in self._archive.iterdir():
            plain = _FILE.fullmatch(p.name)
            if plain and p.is_file() and not p.is_symlink():
                # 文件已换名入档但账本没记上（提交前中断）。有记录的不动；没有的挪到隔离目录，不删除。
                row = db.execute("SELECT suffix FROM art WHERE id=?", (plain[1],)).fetchone()
                if not row or row["suffix"] != plain[2]:
                    away = self._root / "orphan"
                    away.mkdir(mode=0o700, exist_ok=True)
                    os.replace(p, away / p.name)
                continue
            if not p.name.startswith((".remove-", ".part-")):
                continue
            leaf = p.name.split("-", 1)[1]
            match = _FILE.fullmatch(leaf)
            if not match or p.is_symlink() or not p.is_file():
                continue
            row = db.execute("SELECT removed,suffix FROM art WHERE id=?", (match[1],)).fetchone()
            dst = self._archive / leaf
            if row and not row["removed"] and row["suffix"] == match[2] and not dst.exists():
                os.replace(p, dst)
            else:
                p.unlink()

    def _restore_receipts(self, db):
        # 旧 QQ 在确认回执后更新 state.json。若进程恰好停在两次写入之间，
        # 启动时取已确认的当日累计数下界，不把账本张数与旧存档相加。
        day = self.paint.now().date().isoformat()
        rows = db.execute("SELECT uid,mine,total FROM receipts WHERE day=?", (day,)).fetchall()
        if not rows:
            return
        state = self.paint.state
        if state.get("day") != day:
            state.update(day=day, users={}, total=0, generated=0)
        for row in rows:
            uid = row["uid"]
            state["total"] = max(state["total"], row["total"])
            state["users"][uid] = max(state["users"].get(uid, 0), row["mine"])

    def _receipt(self, db, row):
        state = self.paint.state
        day, uid = row["day"], row["uid"]
        if not row["managed"] or day != state.get("day") or day != self.paint.now().date().isoformat():
            return
        if getattr(self.paint, "_reserved", {}).get(uid, day) != day:
            return
        mine, total = int(state["users"].get(uid, 0)) + 1, int(state["total"]) + 1
        db.execute("""INSERT INTO receipts(day,uid,mine,total) VALUES(?,?,?,?)
                      ON CONFLICT(day,uid) DO UPDATE SET mine=max(mine,excluded.mine),total=max(total,excluded.total)""",
                   (day, uid, mine, total))

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def _settings(self, db):
        row = db.execute("SELECT document FROM policy WHERE id=1").fetchone()
        if row is None:
            raise ValueError("未能读取画图额度，请检查账本。")
        cfg = _validate_policy(json.loads(row[0]))
        if cfg.keys() != _DEFAULT.keys():
            raise ValueError("画图额度不完整，请检查备份。")
        guard = db.execute("SELECT max_requests,pause_after FROM request_guard WHERE id=1").fetchone()
        if guard is None:
            raise ValueError("请检查请求上限和暂停设置。")
        cfg.update(_validate_policy(dict(guard)))
        return dict(cfg, per_user=max(0, self.paint.ci("limit", "per_user", 5)),
                    per_day=max(0, self.paint.ci("limit", "per_day", 50)))

    def settings(self):
        with self._tx() as db:
            return self._settings(db)

    def configure(self, changes):
        updates = _validate_policy(changes)
        with self._tx(write=True) as db:
            cfg = self._settings(db)
            cfg.update(updates)
            doc = json.dumps({k: cfg[k] for k in _DEFAULT})
            db.execute("UPDATE policy SET document=? WHERE id=1", (doc,))
            db.execute("UPDATE request_guard SET max_requests=?,pause_after=? WHERE id=1",
                       (cfg["max_requests"], cfg["pause_after"]))
            return cfg

    def _safe(self, text):
        # 只保存可回填的文本。不要把接口凭据、临时图片地址和本地路径放进调试记录。
        for section in ("api", "openai"):
            key = getattr(self.paint, "config", {}).get(section) or {}
            secret = str(key.get("api_key") or "") if isinstance(key, dict) else ""
            if secret and len(secret) >= 6:
                text = text.replace(secret, "〔已隐藏〕")
        return _PRIVATE.sub("〔已隐藏〕", text.replace(str(self._root), "〔本地目录〕"))

    def _refs(self, refs):
        if not isinstance(refs, list) or len(refs) > 32:
            raise ValueError("参考图列表无效。")
        if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", _text(r, 128)) for r in refs):
            raise ValueError("请选择有效参考图，不能保存图片地址。")
        return refs

    def _payload(self, spec):
        options = spec.get("options", {})
        if not isinstance(options, dict) or options.keys() - _OPTIONS:
            raise ValueError("画布参数中含有不支持的选项。")
        clean = {}
        for k, v in options.items():
            if k == "refs":
                clean[k] = self._refs(v)
            elif k == "count":
                clean[k] = _integer(v, 1, 4)
            elif k in ("look", "watermark", "portrait_lock"):
                if type(v) is not bool:
                    raise ValueError("请核对画布开关。")
                clean[k] = v
            else:
                clean[k] = self._safe(_text(v, 32000 if k in ("prompt", "original") else 256))
        if clean and spec.get("scope", "private") != "public":
            clean["scope"] = "private"
        if type(spec.get("watermark", False)) is not bool:
            raise ValueError("请确认水印开关。")
        data = dict(size=_text(spec.get("size", ""), 64), watermark=spec.get("watermark", False),
                    refs=self._refs(spec.get("refs", [])), options=clean,
                    prompt=self._safe(_text(spec.get("prompt", ""), 32000)),
                    final=self._safe(_text(spec.get("final", ""), 64000)))
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def _spec(self, spec, count):
        _integer(count, 1, 4)
        if not isinstance(spec, dict):
            raise ValueError("请核对画图参数。")
        source = spec.get("source", "panel")
        scope = spec.get("scope", "private")
        purpose = spec.get("purpose", "draw")
        engine = spec.get("engine", "ark")
        uid = _text(spec.get("uid", source))
        gid = _text(spec.get("gid", ""))
        model = _text(spec.get("model", ""))
        if (source not in _FILTERS["source"] or scope not in _FILTERS["scope"]
                or purpose not in _FILTERS["purpose"] or engine not in ("ark", "openai")
                or type(spec.get("admin", False)) is not bool or not uid or not model.strip()):
            raise ValueError("画图来源、用途、模型或权限参数无效。")
        if source == "qq" and (scope == "public" or count != 1 or (scope == "group") != bool(gid)):
            raise ValueError("QQ 来图只可在原群或私聊使用，一次一张。")
        if source != "qq" and (gid or scope == "group"):
            raise ValueError("画板不能使用 QQ 群范围。")
        price = spec.get("price")
        return dict(uid=uid, gid=gid, source=source, scope=scope, purpose=purpose, engine=engine,
                    model=self._safe(model), admin=int(source == "qq" and spec.get("admin", False)),
                    price=None if price is None else _micros(price, 10_000))

    def _usage(self, db, day, uid="", gid="", *, own=False):
        """旧 QQ 在取参考图前已预留，送达才累加 state。这里只补独立任务，避免双扣。"""
        state = self.paint.state if self.paint.state.get("day") == day else {}
        reserved = getattr(self.paint, "_reserved", {})
        legacy = {u for u, d in reserved.items() if d == day}
        if own:
            legacy.discard(uid)
        used = int(state.get("total", 0))
        mine = int(state.get("users", {}).get(uid, 0)) + int(uid in legacy)
        total = used + len(legacy - getattr(self.paint, "_admin_holds", set()))
        pending = getattr(self.paint, "_group_holds", {})
        group = sum(1 for u in legacy if gid and pending.get(u) == gid)
        auto = 0
        rows = db.execute("""
            SELECT id,source,uid,gid,status,delivery,managed,admin FROM art WHERE day=?
            AND (status IN ('queued','running','done','unknown'))
        """, (day,))
        for r in rows:
            qq = r["source"] == "qq"
            if r["status"] == "unknown" or r["status"] == "done" and r["delivery"] == "unknown":
                # 多半已经付过费，QQ 也常是送到了只是没回执。算他今天的一张，不然能一直重画。全体张数不占。
                mine += int(qq and uid == r["uid"] and not r["admin"])
                continue
            completed = r["status"] == "done" and (not qq or r["delivery"] == "sent")
            held = (r["status"] in ("queued", "running") or r["delivery"] == "sending"
                    or self._waiting_to_send(r))
            if gid and gid == r["gid"] and (completed or held):
                group += 1
            if qq and r["managed"]:
                if completed and r["admin"]:
                    # 留在生成/投递统计和群硬限额内，不占普通用户的全体张数。
                    total = max(0, total - 1)
                continue
            if completed or held:
                used += int(completed)
                total += 1
                mine += int(qq and uid == r["uid"])
                auto += int(r["source"] == "auto")
        return used, total, mine, group, auto

    def _scope_left(self, db, day, uid, gid, group):
        """专属上限始终与工作室硬额度取较小值。群总数与群内个人分别核算。"""
        suite = getattr(self.paint, "suite", None)
        brain = getattr(suite, "brain", None)
        if not brain:
            return None
        from ...core.scoped import policies
        limit = policies(brain, gid, uid).get("paint.limit")
        collective = policies(brain, gid, "").get("paint.limit") if gid else None
        caps = [collective - group] if collective is not None else []
        if limit is not None:
            count = 0
            for r in db.execute("""SELECT id,source,uid,gid,status,delivery,managed FROM art
                    WHERE day=? AND uid=? AND gid=? AND source='qq'
                    AND status IN ('queued','running','done','unknown')""", (day, uid, gid)):
                if (r["status"] in ("queued", "running", "unknown") or r["delivery"] in ("sent", "sending", "unknown")
                        or self._waiting_to_send(r)):
                    count += 1
            caps.append(limit - count)
        return max(0, min(caps)) if caps else None

    def scope_reason(self, uid, gid):
        with self._tx() as db:
            day = self.paint.now().date().isoformat()
            group = self._usage(db, day, uid, gid)[3]
            cap = self._settings(db)["per_group"]
            if gid and cap and group >= cap:
                return "本群今日画图额度已用完。"
            if self._scope_left(db, day, uid, gid, group) == 0:
                return "已达到本会话的每日画图上限。"
            return ""

    def qq_left(self, uid, gid=""):
        with self._tx() as db:
            cfg = self._settings(db)
            _, total, mine, group, _ = self._usage(db, self.paint.now().date().isoformat(), str(uid), str(gid or ""))
            left = cfg["per_user"] - mine
            local = self._scope_left(db, self.paint.now().date().isoformat(), str(uid), str(gid or ""), group)
            if local is not None:
                left = min(local, left)
            if gid and cfg["per_group"]:
                left = min(left, cfg["per_group"] - group)
            return max(0, left), max(0, cfg["per_day"] - total)

    @staticmethod
    def _requests(db, day):
        # 1.6.0 的 started 已记录首次启动。清理原图不会删单，故不必重新登记或重复计数。
        used, waiting = db.execute("""
            SELECT count(started), count(CASE WHEN status='queued' THEN 1 END) FROM art WHERE day=?
            """, (day,)).fetchone()
        more = db.execute("SELECT count(*) FROM request_retry WHERE day=?", (day,)).fetchone()[0]
        return used + more, waiting

    def _paused(self, db, day, cfg, uid=None):
        """按原订单计算。补发失败不会重复累加，补发成功只重置那一张之前的连续失败。

        只算内容没过审、QQ 明确拒收这两种。密钥、限流、超时、断线是接口的事，不记在人头上。
        管理员的请求（画图测试只有管理员能发）和主人不计。"""
        sql = """
            SELECT a.id,a.uid,a.source,a.status,a.delivery,f.id IS NOT NULL AS refused FROM art a
            LEFT JOIN qq_resume r ON r.day=a.day AND r.uid=a.uid
            LEFT JOIN refused f ON f.id=a.id
            WHERE a.day=? AND a.source='qq' AND a.admin=0 AND a.rowid>coalesce(r.through_row,0)
              AND a.status IN ('done','failed','unknown')
            """
        args = [day]
        if uid is not None:
            sql += " AND a.uid=?"
            args.append(uid)
        # 同一人跨群共用暂停限制。成功送达后重新计数。未开始、仍在上传的任务不判失败。
        failed = {}
        owner = getattr(getattr(getattr(self.paint, "suite", None), "brain", None), "owner", "")
        for row in db.execute(sql + " ORDER BY a.rowid", args):
            user = row["uid"]
            if row["delivery"] == "sent":
                failed.pop(user, None)
            elif user != owner and (row["refused"] or row["delivery"] == "rejected"):
                failed[user] = failed.get(user, 0) + 1
        return {k: v for k, v in failed.items() if v >= cfg["pause_after"]}

    def paused_users(self):
        with self._tx() as db:
            day = self.paint.now().date().isoformat()
            paused = self._paused(db, day, self._settings(db))
            return [dict(uid=uid, count=count) for uid, count in paused.items()]

    def paused_count(self, uid):
        """只在该用户已触发今日暂停时返回失败次数。"""
        user = _text(uid)
        with self._tx() as db:
            day = self.paint.now().date().isoformat()
            return self._paused(db, day, self._settings(db), user).get(user, 0)

    def resume(self, uid):
        user = _text(uid)
        with self._tx(write=True) as db:
            day = self.paint.now().date().isoformat()
            if user not in self._paused(db, day, self._settings(db), user):
                raise ValueError("该用户没有暂停，请刷新后再核对。")
            db.execute("""INSERT INTO qq_resume(day,uid,through_row)
                          SELECT day,uid,max(rowid) FROM art WHERE day=? AND source='qq' AND uid=?
                          AND status IN ('done','failed','unknown') GROUP BY day,uid
                          ON CONFLICT(day,uid) DO UPDATE SET through_row=excluded.through_row""",
                       (day, user))
            return True

    def _request_block(self, db, spec, count, now, cfg):
        day = now.date().isoformat()
        if spec["source"] == "qq" and self._paused(db, day, cfg, spec["uid"]):
            return "你的画图请求连续失败，已暂停至明天。请联系管理员核对画廊后解除。"
        used, waiting = self._requests(db, day)
        if used + waiting + count > cfg["max_requests"]:
            return "今日画图接口请求次数已达上限或已被排队任务预留。"
        if cfg["rate"]:
            cutoff = now.timestamp() - 60
            recent = db.execute("""
                SELECT count(*) FROM art WHERE coalesce(started,created)>? AND status!='cancelled'
                """, (cutoff,)).fetchone()[0]
            retries = db.execute("SELECT count(*) FROM request_retry WHERE attempted>?", (cutoff,)).fetchone()[0]
            if recent + retries + count > cfg["rate"]:
                return "画图过于频繁，请稍后再试。"
        return ""

    def _prices(self):
        """各线路现在的单价。读不出来按没有单价处理，不影响原来的拦法。"""
        try:
            return {(r["engine"], r["model"]): _micros(r["price"], 10_000)
                    for r in self.paint.studio._models() if r["price"] is not None}
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            return {}

    def _money(self, db, day):
        # 费用即使删图也保留。生成状态未知及有单价而无实付回执的任务按报价占预算。
        # 在 SQLite 中按日汇总整数微元，避免每次报价、接单、重试都把整月明细搬进 Python。
        result = dict(day_cost=0, month_cost=0, day_hold=0, month_hold=0, unknown=0, unpriced=0, day_unpriced=0,
                      guessed=0, no_price=set())
        rows = db.execute("""
            SELECT day, COALESCE(SUM(cost), 0) AS paid,
                   SUM(CASE WHEN cost IS NULL AND status!='failed' THEN COALESCE(price, 0) ELSE 0 END) AS held,
                   SUM(cost IS NULL AND status IN ('unknown', 'done')) AS unknown
            FROM art WHERE day>=? AND day<=? AND status!='cancelled'
            GROUP BY day""", (day[:7] + "-01", day))
        for row in rows:
            result["month_cost"] += row["paid"]
            result["month_hold"] += row["held"]
            if row["day"] == day:
                result.update(day_cost=row["paid"], day_hold=row["held"], unknown=row["unknown"])
        # 当时没填单价的旧记录按这条线路现在的单价估算，记录本身不改。现在也没有单价的才算「未定价」。
        blank = db.execute("""
            SELECT day, engine, model, count(*) AS n FROM art WHERE day>=? AND day<=?
            AND status NOT IN ('cancelled','failed') AND cost IS NULL AND price IS NULL
            GROUP BY day, engine, model""", (day[:7] + "-01", day)).fetchall()
        prices = self._prices() if blank else {}
        for row in blank:
            price, today = prices.get((row["engine"], row["model"])), row["day"] == day
            if price is None:
                result["unpriced"] += row["n"]
                result["day_unpriced"] += row["n"] if today else 0
                result["no_price"].add((today, row["model"]))
            else:
                result["guessed"] += row["n"]
                result["month_hold"] += price * row["n"]
                result["day_hold"] += price * row["n"] if today else 0
        return result

    def _budget_block(self, db, day, cfg, estimate):
        if not (cfg["daily"] or cfg["monthly"]):
            return ""
        if estimate is None:
            return "设置了金额预算，请先配置此模型的单价。"
        money = self._money(db, day)
        for k, span, label in (("daily", "day", "今日"), ("monthly", "month", "本月")):
            if not cfg[k]:
                continue
            if money["day_unpriced" if span == "day" else "unpriced"]:
                names = "、".join(sorted({m[:40] for today, m in money["no_price"] if today or span == "month"})[:3])
                return (f"{label}用 {names} 画过图但没填单价，算不出花了多少，先停下。"
                        f"管理员到控制台「画图 → 额度」的画图模型里给它填上单价（列表里没有就添加），或把每{label[-1]}预算改成 0，就能继续画。")
            if money[span + "_cost"] + money[span + "_hold"] + estimate > _micros(cfg[k]):
                return f"{label}画图预算不足。"
        return ""

    def _quote(self, db, spec, count, now):
        cfg = self._settings(db)
        day = now.date().isoformat()
        qq, auto = spec["source"] == "qq", spec["source"] == "auto"
        _, total, mine, group, autonomous = self._usage(db, day, spec["uid"], spec["gid"], own=qq)
        remaining = max(0, cfg["per_day"] - total)
        estimate = None if spec["price"] is None else spec["price"] * count
        reason = ""
        local = self._scope_left(db, day, spec["uid"], spec["gid"], group) if qq else None
        if local is not None and count > local:
            reason = "已达到本会话的每日画图上限。"
        elif not spec["admin"] and count > remaining:
            reason = "今日全局画图额度不足。"
        elif qq and not spec["admin"] and mine + count > cfg["per_user"]:
            reason = "今日个人画图额度不足。"
        elif qq and spec["gid"] and cfg["per_group"] and group + count > cfg["per_group"]:
            reason = "本群今日画图额度已用完。"
        elif auto and (autonomous + count > cfg["per_auto"] or not cfg["daily"] or not estimate):
            reason = "自动画图需要剩余额度、每日预算和有效单价。"
        else:
            reason = self._request_block(db, spec, count, now, cfg)
        if not reason:
            reason = self._budget_block(db, day, cfg, estimate)
        return dict(remaining=remaining, estimate=_yuan(estimate), reason=reason)

    def quote(self, spec, count=1):
        request = self._spec(spec, count)
        with self._tx() as db:
            return self._quote(db, request, count, self.paint.now())

    def reserve(self, spec, count=1):
        request = self._spec(spec, count)
        payload = self._payload(spec)
        with self._tx(write=True) as db:
            now = self.paint.now()
            quote = self._quote(db, request, count, now)
            if quote["reason"]:
                raise ValueError(quote["reason"])
            identifiers = [secrets.token_hex(16) for _ in range(count)]
            request.update(batch=secrets.token_hex(16), created=now.timestamp(), day=now.date().isoformat(),
                           managed=int(request["source"] == "qq" and request["uid"] in getattr(self.paint, "_reserved", {})),
                           payload=payload)
            db.executemany("""INSERT INTO art
                (id,batch,created,day,uid,gid,source,purpose,scope,model,engine,price,managed,admin,payload)
                VALUES (:id,:batch,:created,:day,:uid,:gid,:source,:purpose,:scope,:model,:engine,:price,:managed,:admin,:payload)
                """, [dict(request, id=key) for key in identifiers])
            return [self._record(self._get(db, key)) for key in identifiers]

    def selfie_state(self, uid, gid):
        """限当前用户、会话和最近五分钟的最后一单。只读状态及是否带图。"""
        with self._tx() as db:
            row = db.execute(
                """SELECT purpose, status, delivery, created, removed, cost, payload FROM art
                   WHERE source='qq' AND uid=? AND gid=? AND scope=? ORDER BY rowid DESC LIMIT 1""",
                (uid, gid, "group" if gid else "private"),
            ).fetchone()
        if (not row or row["removed"] or row["purpose"] != "selfie"
                or not 0 <= self.paint.now().timestamp() - row["created"] <= 300):
            return "absent", False
        if row["status"] == "done" and row["delivery"] == "sent":
            return "sent", False
        if row["status"] == "failed" and not row["cost"]:
            return "failed", bool(json.loads(row["payload"]).get("refs"))
        return "check", False

    def recent_selfie(self, uid, gid):
        return self.selfie_state(uid, gid)[0] == "sent"

    def public_drafts(self, selected=()):
        """仅返回已明确加入空间草稿的可公开成图，摘要用于检查不同编号的同一原图。"""
        args = tuple(selected)
        sql = """SELECT * FROM art WHERE removed=0 AND draft=1 AND scope='public'
                 AND source!='qq' AND purpose!='life' AND status='done'"""
        params = ()
        if args:
            sql += " AND id IN (" + ",".join("?" for _ in args) + ")"
            params = args
        else:
            sql += " ORDER BY created DESC, rowid DESC LIMIT 120"
        with self._tx() as db:
            return [dict(id=r["id"], digest=r["digest"], title=json.loads(r["payload"])["prompt"] or r["day"])
                    for r in db.execute(sql, params) if self._path(r, verify=bool(args))]

    def recent_auto(self, day):
        with self._tx() as db:
            return bool(db.execute("SELECT 1 FROM art WHERE source='auto' AND uid!='qzone' AND day=? LIMIT 1", (_day(day),)).fetchone())

    @staticmethod
    def _get(db, identifier):
        if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
            raise ValueError("图片记录编号无效。")
        row = db.execute("SELECT * FROM art WHERE id=? AND removed=0", (identifier,)).fetchone()
        if row is None:
            raise ValueError("找不到画图记录，可能已被清理。")
        return row

    def start(self, id):
        with self._tx(write=True) as db:
            row = self._get(db, id)
            if row["status"] != "queued":
                return False
            # 同一事务内先释放本张占位。等候期间可能调低预算、撤掉自动额度或跨日。
            db.execute("UPDATE art SET status='cancelled' WHERE id=?", (id,))
            now = self.paint.now()
            if row["source"] == "auto" and row["day"] != now.date().isoformat():
                reason = "生活照已跨日，不再补跑。"
            else:
                reason = self._quote(db, row, 1, now)["reason"]
            if reason:
                db.execute("UPDATE art SET note=? WHERE id=?", (reason, id))
                return False
            db.execute("UPDATE art SET status='running',day=?,started=? WHERE id=?",
                       (now.date().isoformat(), now.timestamp(), id))
            return True

    def cancel(self, id):
        with self._tx(write=True) as db:
            if self._get(db, id)["status"] != "queued":
                return False
            db.execute("UPDATE art SET status='cancelled',note='未开始，已取消。' WHERE id=?", (id,))
            return True

    def retry(self, id):
        """仅兼容 QQ 接口明确拒绝可选参数后的下一次请求，重用原订单的张数和预算。"""
        with self._tx(write=True) as db:
            row = self._get(db, id)
            if row["source"] != "qq" or row["status"] != "running":
                raise ValueError("此任务不能再次请求画图接口。")
            now = self.paint.now()
            if row["day"] != now.date().isoformat():
                raise ValueError("画图请求已跨日，已停止兼容重试。")
            cfg = self._settings(db)
            reason = self._request_block(db, row, 1, now, cfg)
            if not reason:
                # 单价已包含在运行中任务的预留里。只复核发生变动的预算，不重复预留。
                reason = self._budget_block(db, row["day"], cfg, 0 if row["price"] is not None else None)
            if reason:
                raise ValueError(reason)
            db.execute("INSERT INTO request_retry(day,attempted) VALUES(?,?)", (row["day"], now.timestamp()))
            return True

    @staticmethod
    def _suffix(head):
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "png"
        if head.startswith(b"\xff\xd8"):
            return "jpg"
        if head.startswith((b"GIF87a", b"GIF89a")):
            return "gif"
        if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            return "webp"
        raise ValueError("不支持的图片格式。")

    def _copy(self, identifier, source):
        src = Path(source)
        if self._archive.is_symlink() or self._out.is_symlink() or src.is_symlink() or src.resolve().parent != self._out:
            raise ValueError("只能归档本次画图的本地原件。")
        mode = src.lstat()
        if not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1 or not 0 < mode.st_size <= 32 * _MIB:
            raise ValueError("图片无效或体积超过限制。")
        with src.open("rb") as inp:
            current = os.fstat(inp.fileno())
            if (mode.st_dev, mode.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError("原图已变动，请重新核对。")
            suffix = self._suffix(inp.read(16))
            inp.seek(0)
            dst = self._archive / f"{identifier}.{suffix}"
            tmp = self._archive / (".part-" + dst.name)
            length, digest = 0, hashlib.sha256()
            out = tmp.open("xb")
            try:
                with out:
                    while chunk := inp.read(256 * 1024):
                        length += len(chunk)
                        if length > mode.st_size:
                            raise ValueError("原图已变动，请重新核对。")
                        digest.update(chunk)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                if length != mode.st_size or src.stat().st_mtime_ns != mode.st_mtime_ns:
                    raise ValueError("未能保存完整原图。")
                return tmp, dst, suffix, length, digest.hexdigest()
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

    async def finish_async(self, *args, **kwargs):
        """原图复制和落盘交给工作线程。注销或取消时等本笔结算结束再释放预约。"""
        task = asyncio.create_task(asyncio.to_thread(self.finish, *args, **kwargs))
        try:
            result = await asyncio.shield(task)
            self._trim_soon()
            return result
        except asyncio.CancelledError:
            # 可能同时收到用户取消与插件停用，重复取消也必须等磁盘线程收尾。
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    def finish(self, id, status, *, path="", note="", elapsed=0, cost=None, refused=False):
        if status not in ("done", "failed", "unknown"):
            raise ValueError("请核对生成状态。")
        if type(elapsed) not in (int, float) or not 0 <= elapsed < 1e12 or not math.isfinite(elapsed):
            raise ValueError("请核对生成耗时。")
        actual = _micros(cost) if cost is not None else None
        note = self._safe(_text(note, 8192))[:512]
        # 大文件复制、哈希与同步发生在锁外。运行中订单仍占预算，不可清理或重复结算。
        with self._lock:
            with self._tx() as db:
                if self._get(db, id)["status"] != "running" or id in self._settling:
                    raise ValueError("此任务没有在生成，不能重复记账。")
            self._settling.add(id)
        staged = None
        try:
            if status == "done" and path:
                try:
                    staged = self._copy(id, path)
                except (TypeError, OSError, ValueError, RuntimeError):
                    note = "图片已生成，原件归档失败。请勿重复付费生成。"
            elif status == "done" and not note:
                note = "图片已生成，未保存原图。"
            with self._tx(write=True) as db:
                if self._get(db, id)["status"] != "running":
                    raise ValueError("此任务没有在生成，不能重复记账。")
                suffix, length, digest = "", 0, ""
                if staged:
                    tmp, dst, *details = staged
                    try:
                        os.replace(tmp, dst)
                    except OSError:
                        # 已经发生的计费不能随磁盘错误一同回滚。
                        note = "图片已生成，原件归档失败。请勿重复付费生成。"
                    else:
                        suffix, length, digest = details
                        staged = None
                db.execute("""UPDATE art SET status=?,note=?,elapsed=?,cost=?,suffix=?,bytes=?,digest=?
                              WHERE id=?""", (status, note, elapsed, actual, suffix, length, digest, id))
                if refused:
                    db.execute("INSERT OR IGNORE INTO refused(id) VALUES(?)", (id,))
                return self._record(self._get(db, id))
        finally:
            try:
                if staged:
                    staged[0].unlink(missing_ok=True)
            except OSError:
                pass  # 启动恢复负责再次清理未提交的 .part 原件。
            finally:
                with self._lock:
                    self._settling.discard(id)

    def delivery(self, id, state, note=""):
        if state not in ("sent", "unknown", "rejected", "sending"):
            raise ValueError("请核对投递状态。")
        note = self._safe(_text(note, 8192))[:512]
        with self._tx(write=True) as db:
            row = self._get(db, id)
            old = row["delivery"]
            if row["source"] != "qq" or row["status"] != "done":
                raise ValueError("只能记录 QQ 原会话中已生成图片的投递结果。")
            if old == "sent" or old == state or (old == "rejected" and state != "sending"):
                raise ValueError("投递已处理，请先核对原会话。")
            if not note and not row["bytes"]:
                note = "图片已生成，未保存原图。"
            if state == "sent":
                self._receipt(db, row)
            db.execute("UPDATE art SET delivery=?,note=? WHERE id=?", (state, note, id))
            return self._record(self._get(db, id))

    def _path(self, row, verify=False):
        if not row["suffix"] or not row["bytes"] or row["removed"]:
            return None
        name = row["id"] + "." + row["suffix"]
        if not _FILE.fullmatch(name) or self._archive.is_symlink():
            return None
        p = self._archive / name
        try:
            info = p.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != row["bytes"]:
                return None
            if verify:
                with p.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != row["digest"]:
                        return None
            return p
        except OSError:
            return None

    def path(self, id):
        with self._tx() as db:
            return self._path(self._get(db, id), verify=True)

    def _record(self, row):
        data = {k: row[k] for k in (
            "id", "batch", "created", "day", "uid", "gid", "source", "purpose", "scope",
            "model", "engine", "status", "delivery", "note", "elapsed", "bytes")}
        data.update(json.loads(row["payload"]))
        data.update(price=_yuan(row["price"]), cost=_yuan(row["cost"]), favorite=bool(row["favorite"]),
                    draft=bool(row["draft"]), has_file=self._path(row) is not None)
        return data

    def get(self, id):
        with self._tx() as db:
            return self._record(self._get(db, id))

    def listing(self, filters):
        allowed = {"page", "day", "session", "model", "favorite", "draft", *_FILTERS}
        if not isinstance(filters, dict) or filters.keys() - allowed:
            raise ValueError("画廊筛选条件无效。")
        page = _integer(filters.get("page", 1), 1, 100_000_000)
        clauses = ["removed=0"]
        args = []
        for k, value in filters.items():
            if k == "page" or value is None or value == "":
                continue
            if k == "session":
                value = _text(value).strip()
                if value.startswith(("g:", "p:", "u:")):
                    clauses.append("gid=?" if value.startswith("g:") else "uid=?")
                    args.append(value[2:])
                else:
                    clauses.append("(uid=? OR gid=?)")
                    args.extend((value, value))
                continue
            if k == "day":
                value = _day(value)
            elif k == "model":
                value = _text(value)
            elif k in _FILTERS:
                if value == "all":
                    continue
                if value not in _FILTERS[k]:
                    raise ValueError("请检查画廊筛选条件。")
            elif type(value) is not bool:
                raise ValueError("收藏和草稿筛选只能使用开关。")
            clauses.append(k + "=?")
            args.append(value)
        where = " FROM art WHERE " + " AND ".join(clauses)
        with self._tx() as db:
            total = db.execute("SELECT COUNT(*)" + where, args).fetchone()[0]
            pages = max(1, (total + 11) // 12)
            page = min(page, pages)
            rows = db.execute("SELECT *" + where + " ORDER BY created DESC,rowid DESC LIMIT 12 OFFSET ?",
                              [*args, (page - 1) * 12])
            return dict(items=[self._record(r) for r in rows], total=total, page=page, pages=pages)

    def jobs(self):
        with self._tx() as db:
            rows = db.execute("""SELECT * FROM art WHERE removed=0
                ORDER BY status IN ('queued','running') DESC, created DESC,rowid DESC LIMIT 20""")
            return [self._record(r) for r in rows]

    def today_counts(self):
        """旧 QQ 计数和面板生成合并，归档删除不减少当天实际生成数。"""
        with self._tx() as db:
            day = self.paint.now().date().isoformat()
            state = self.paint.state
            chat = int(state.get("generated", 0)) if state.get("day") == day else 0
            panel = db.execute("SELECT COUNT(*) FROM art WHERE day=? AND source!='qq' AND status='done'",
                               (day,)).fetchone()[0]
            return self._usage(db, day)[0], chat + panel

    def stats(self):
        with self._tx() as db:
            day = self.paint.now().date().isoformat()
            cfg = self._settings(db)
            used, total, *_ = self._usage(db, day)
            money = self._money(db, day)
            requests, waiting = self._requests(db, day)
            paused = [dict(uid=uid, count=n) for uid, n in self._paused(db, day, cfg).items()]
            rows = db.execute("""
                SELECT model, COUNT(*) AS n, SUM(status='done') AS done, AVG(elapsed) AS seconds,
                    SUM(cost) AS cost,
                    SUM(status IN ('unknown','done') AND cost IS NULL) AS unknown,
                    SUM(CASE WHEN cost IS NULL AND status!='failed' THEN price END) AS estimate
                FROM art WHERE status IN ('done','failed','unknown')
                GROUP BY model ORDER BY n DESC,model
            """)
            models = [dict(model=r["model"], total=r["n"], done=r["done"], avg_seconds=round(r["seconds"], 3),
                           cost=_yuan(r["cost"]), unknown=r["unknown"], estimated=_yuan(r["estimate"])) for r in rows]
            space = db.execute("SELECT COALESCE(SUM(bytes),0) FROM art WHERE removed=0").fetchone()[0]
            return dict(used=used, remaining=max(0, cfg["per_day"] - total), space_bytes=space, models=models,
                        requests=requests, waiting_requests=waiting, paused=paused,
                        unknown=money["unknown"], unpriced=money["unpriced"], guessed=money["guessed"],
                        **{k: _yuan(money[k]) for k in ("day_cost", "day_hold", "month_cost", "month_hold")})

    def mark(self, id, field, value):
        if field not in ("favorite", "draft") or type(value) is not bool:
            raise ValueError("请确认收藏或草稿开关。")
        with self._tx(write=True) as db:
            row = self._get(db, id)
            if value and (row["status"] != "done" or self._path(row, verify=True) is None):
                raise ValueError("原图不可用，暂时不能收藏或加入草稿。")
            if value and field == "draft" and (row["scope"] != "public" or row["source"] == "qq"):
                raise ValueError("只允许将公开画板成图加入本地草稿。")
            db.execute(f"UPDATE art SET {field}=? WHERE id=?", (int(value), id))
            return self._record(self._get(db, id))

    def _waiting_to_send(self, row):
        # 画图测试会在生成后先交还文本提示，此时原图仍等待异步发送。
        return (row["delivery"] == "none" and row["source"] == "qq" and row["status"] == "done"
                and row["id"] in getattr(self.paint, "_pending_delivery", ()))

    def _protected(self, row, cfg, protected):
        return (row["id"] in protected or row["status"] in ("queued", "running")
                or row["delivery"] == "sending" or self._waiting_to_send(row)
                or row["draft"] or (cfg["protect"] and row["favorite"]))

    def _trim_soon(self):
        """原图只在画完时变多，所以存好一张就看一眼有没有超过主人设的空间上限。没设上限就什么都不做。"""
        if self._trimming is None or self._trimming.done():
            self._trimming = asyncio.create_task(asyncio.to_thread(self.trim))

    def trim(self):
        """超过空间上限时从最旧的清起。收藏（不管保护开关）、草稿、正被引用的、一小时内的新图都不动。"""
        try:
            if not self.settings()["space"]:
                return 0
            protected = self.paint.studio.wardrobe.protected()
            rows = [r["id"] for r in self.clean_plan(protected, auto=True)]
            if rows and not self.trim_allowed():
                if not self._trim_told:
                    self._trim_told = True
                    logger.warning(f"[白饭·画图] 原图超过空间上限，按设置该清最旧的 {len(rows)} 张。删掉的原图找不回来，"
                                   "所以第一次要在控制台「画图 → 额度 → 画廊空间」看过清单再确认，确认前一张都不删。")
                return 0
            if rows:
                self.remove(rows, protected)
                logger.info(f"[白饭·画图] 原图超过空间上限，自动清了最旧的 {len(rows)} 张，费用和统计保留。")
            return len(rows)
        except Exception as exc:  # noqa: BLE001 - 清不掉不影响画图，下次画完再试
            logger.warning(f"[白饭·画图] 自动清理原图没做成，类型 {type(exc).__name__}")
            return 0

    def trim_allowed(self):
        """主人看过清单、点过确认才自动清。后来把上限改得更小的，要重新确认。"""
        with self._tx() as db:
            row = db.execute("SELECT space FROM trim_consent WHERE id=1").fetchone()
            return bool(row and row[0] and self._settings(db)["space"] >= row[0])

    def trim_waiting(self, protected):
        """等主人确认的那一批：几张、多大、有多少张受保护不会动、什么时候说过先不清。没有就返回 None。"""
        if not self.settings()["space"] or self.trim_allowed():
            return None
        rows = self.clean_plan(protected, auto=True)
        if not rows:
            return None
        with self._tx() as db:
            cfg = dict(self._settings(db), protect=True)
            keep = [r["bytes"] for r in db.execute("SELECT * FROM art WHERE removed=0 AND bytes>0")
                    if self._protected(r, cfg, protected)]
            row = db.execute("SELECT later FROM trim_consent WHERE id=1").fetchone()
        return dict(count=len(rows), bytes=sum(r["bytes"] for r in rows), kept=len(keep), kept_bytes=sum(keep),
                    later=row[0] if row and row[0] > self.paint.now().timestamp() else 0)

    def trim_answer(self, agree):
        """agree 为真：以后超出上限就自动清。为假：先不清，七天内不再提醒。"""
        with self._tx(write=True) as db:
            db.execute("INSERT INTO trim_consent VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET space=excluded.space,"
                       "later=excluded.later",
                       (self._settings(db)["space"] if agree else 0,
                        0 if agree else self.paint.now().timestamp() + 7 * 86400))

    def clean_plan(self, protected, auto=False):
        if not isinstance(protected, (set, frozenset)):
            raise ValueError("请核对引用中的原图。")
        with self._tx() as db:
            cfg = self._settings(db)
            if auto:
                cfg = dict(cfg, days=0, protect=True)
            if not cfg["days"] and not cfg["space"]:
                return []
            space = db.execute("SELECT COALESCE(SUM(bytes),0) FROM art WHERE removed=0").fetchone()[0]
            cap = cfg["space"] * _MIB
            earliest = (self.paint.now().date() - timedelta(days=cfg["days"])).isoformat()
            rows = db.execute("SELECT * FROM art WHERE removed=0 AND bytes>0 ORDER BY created,rowid")
            result = []
            for r in rows:
                old = cfg["days"] and r["day"] <= earliest
                if not old and (not cap or space <= cap):
                    continue
                if auto and r["created"] > self.paint.now().timestamp() - 3600:
                    continue
                if not self._protected(r, cfg, protected):
                    result.append(self._record(r))
                    space -= r["bytes"]
            return result

    def remove(self, ids, protected):
        if (not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids)
                or len(set(ids)) != len(ids) or not isinstance(protected, (set, frozenset))):
            raise ValueError("请核对清理列表。")
        staged = []
        with self._lock:
            try:
                with self._tx(write=True) as db:
                    cfg = self._settings(db)
                    rows = [self._get(db, k) for k in ids]
                    if any(self._protected(r, cfg, protected) for r in rows):
                        raise ValueError("包含未结束、已引用、受保护的收藏或草稿，请重新预览。")
                    for row in rows:
                        if not row["suffix"]:
                            continue
                        p = self._path(row)
                        if p is None:
                            # 原件已经丢失时允许只移除画廊卡片。遇到异常文件保留现场。
                            name = row["id"] + "." + row["suffix"]
                            if (not _FILE.fullmatch(name) or self._archive.is_symlink()
                                    or os.path.lexists(self._archive / name)):
                                raise ValueError("发现无法验证的原图，请先核对画廊存储。")
                            continue
                        temp = p.with_name(".remove-" + p.name)
                        os.replace(p, temp)
                        staged.append((p, temp))
                    # 保留用量、群限额、自动任务日期和成本，避免清理画廊即可腾出付费额度。
                    db.executemany("""UPDATE art SET removed=1, bytes=0, favorite=0, draft=0,
                                     suffix='', digest='', payload='{}', note='' WHERE id=?""",
                                   [(i,) for i in ids])
            except BaseException:
                for p, temp in reversed(staged):
                    try:
                        os.replace(temp, p)
                    except OSError:
                        pass  # 下次打开账本按已提交的记录恢复。
                raise
            for _, temp in staged:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass  # 清理已提交，下次重载时继续删除暂存文件。
            return len(ids)
