"""按账号隔离的模型账本。只收标识、用量和耗时，不记录请求、回复或异常原文。"""
import asyncio
import hashlib
import json
import logging
import math
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ..panel.common import PanelError
from .finance_prices import DEFAULT, Prices, deserialize, label, require, serialize, validate
from .finance_budget import ALL, LABELS, Month, chat_id as _chat_id, lower
from .balance_watch import BalanceWatch
from .finance_report import detail, legacy_totals, row_detail, summary
from .usage import parse_usage
from .store_schema import enable_incremental_vacuum, reclaim_pages

_SCHEMA = """
CREATE TABLE IF NOT EXISTS config(
    id INTEGER PRIMARY KEY, revision TEXT NOT NULL, settings TEXT NOT NULL,
    legacy_id INTEGER, restored TEXT NOT NULL DEFAULT '', tier_prices TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS ledger(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, day TEXT NOT NULL, hour INTEGER,
    task TEXT, provider TEXT, model TEXT, "group" TEXT, user TEXT, reply TEXT,
    ok INTEGER NOT NULL, latency_ms REAL, input INTEGER, cached INTEGER, write INTEGER,
    output INTEGER, images INTEGER, source TEXT, selected TEXT, reason TEXT,
    configured_model TEXT NOT NULL DEFAULT '', write_5m INTEGER, write_1h INTEGER, write_12h INTEGER, write_30m INTEGER
);
CREATE INDEX IF NOT EXISTS ledger_day ON ledger(day, id);
CREATE INDEX IF NOT EXISTS ledger_reply ON ledger(reply) WHERE reply!='';
CREATE TABLE IF NOT EXISTS actions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, action TEXT NOT NULL,
    task TEXT NOT NULL, provider TEXT NOT NULL, target TEXT NOT NULL
);
"""
_INSERT = """INSERT INTO ledger
    (ts,day,hour,task,provider,model,"group",user,reply,ok,latency_ms,input,cached,write,
     output,images,source,selected,reason,configured_model,write_5m,write_1h,write_12h,write_30m)
    VALUES (:ts,:day,:hour,:task,:provider,:model,:group,:user,:reply,:ok,:latency_ms,
            :input,:cached,:write,:output,:images,:source,:selected,:reason,
            :configured_model,:write_5m,:write_1h,:write_12h,:write_30m)"""
_ACTIONS = {
    "finance_report": {"period", "currency", "filters"},
    "finance_detail": {"id", "currency"},
    "finance_save": {"settings", "revision", "confirm"},
    "finance_resume": {"revision", "confirm"},
}
_ERROR = "无法读取财务账本，请检查本账号的数据目录和写入权限。"
_log = logging.getLogger(__name__)


def _count(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def _who(group, user, umo):
    """仅从确定的 QQ 会话格式补充维度，不留完整会话标识。"""
    if isinstance(umo, str):
        items = umo.split(":")
        if len(items) == 3:
            if items[1] == "GroupMessage" and all(_chat_id(i) for i in items[2].split("_", 1)):
                group = group or items[2].split("_")[-1]
            elif items[1] == "FriendMessage" and _chat_id(items[2]):
                user = user or items[2]
        elif len(items) == 2 and _chat_id(items[1]):
            if items[0] == "g":
                group = group or items[1]
            elif items[0] == "p":
                user = user or items[1]
    if isinstance(group, str) and "_" in group and all(_chat_id(i) for i in group.split("_", 1)):
        group = group.split("_")[-1]
    return label(str(group or "")), label(str(user or ""))


def _loaded(panel):
    """不发请求。只返回线路标识、模型及可查询的服务名称和槽位编号。"""
    from ..panel.arena_balance import choices
    result = {}
    try:
        for p in panel.context.get_all_providers():
            try:
                cfg = p.provider_config
                pid = label(cfg.get("id"))
                keys = cfg.get("key", [])
                secrets = [s for s in [*(keys if isinstance(keys, (list, tuple)) else [keys]), cfg.get("api_key")]
                           if isinstance(s, str) and len(s) >= 6]
                if pid and not any(k in pid for k in secrets):
                    meta = choices(p)
                    result[pid] = dict(id=pid, model="")
                    if meta["service"]:
                        result[pid].update(meta)
                    getter = getattr(p, "get_model", None)
                    name = label(getter() if callable(getter) else cfg.get("model"))
                    if not any(k in name for k in secrets):
                        result[pid]["model"] = name
            except Exception:
                continue
            if len(result) >= 128:
                break
    except Exception:
        pass
    return [result[k] for k in sorted(result)]


def _log_action(db, now, action, task="", provider="", target=""):
    db.execute("INSERT INTO actions(ts,action,task,provider,target) VALUES (?,?,?,?,?)",
               (now.timestamp(), action, label(task), label(provider), label(target)))
    db.execute("DELETE FROM actions WHERE id <= (SELECT MAX(id) FROM actions)-256")


def _month(db, config, month, restored, prices):
    book = Month(config, month, restored)
    for row in db.execute("SELECT * FROM ledger WHERE day>=? AND day<=?", (month+"-01", month+"-31")):
        book.add(row, prices.quote(row))
    return book


class Finance:
    def __init__(self, owner):
        self.brain = owner.brain
        self.balance = BalanceWatch(self.brain)
        self._lock = threading.Lock()
        self._config = None
        self._state = {}
        self._last_action = None
        self._last_cleanup = ""
        self.error = ""
        try:
            self._path = Path(self.brain.data_dir) / "finance.sqlite3"
            if not self._path.parent.is_dir():
                raise OSError()
            with self._connect(create=True) as db:
                enable_incremental_vacuum(db)
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)
                db.execute("BEGIN IMMEDIATE")
                # 在同一事务里升级 1.8 账本。保留既有记录，不用现有配置倒推历史型号。
                if not any(r["name"] == "tier_prices" for r in db.execute("PRAGMA table_info(config)")):
                    db.execute("ALTER TABLE config ADD COLUMN tier_prices TEXT NOT NULL DEFAULT '[]'")
                cols = {r["name"] for r in db.execute("PRAGMA table_info(ledger)")}
                for key, declaration in (("configured_model", "TEXT NOT NULL DEFAULT ''"),
                                         ("write_5m", "INTEGER"), ("write_1h", "INTEGER"),
                                         ("write_12h", "INTEGER"), ("write_30m", "INTEGER")):
                    if key not in cols:
                        db.execute(f"ALTER TABLE ledger ADD COLUMN {key} {declaration}")
                row = db.execute("SELECT * FROM config WHERE id=1").fetchone()
                if row is None:
                    old = getattr(self.brain, "db", None)
                    cutoff = old._one("SELECT coalesce(max(id),0) AS n FROM usage")["n"] if old else None
                    db.execute("INSERT INTO config(id,revision,settings,legacy_id) VALUES(1,?,?,?)",
                               (secrets.token_hex(16), json.dumps(DEFAULT), cutoff))
                    row = db.execute("SELECT * FROM config WHERE id=1").fetchone()
                snapshot = self._snapshot(row, db, self._now())
            self._apply(snapshot)
        except Exception as exc:
            self.error = _ERROR
            _log.warning("白饭财务账本未启用，类型 %s", type(exc).__name__)

    @property
    def enabled(self):
        return bool(not self.error and self._config and self._config["enabled"])

    @property
    def switching(self):
        if not self.enabled:
            return False
        now = self._now()
        month = now.strftime("%Y-%m")
        if self._restored == month:
            return False
        book = self._book
        return bool(self._balance_rules() or (book.active and book.month == month and book.budget["switch"]
                    and (self._state["switch"] or len(book.limits) > 1)))

    @property
    def warning(self):
        state = self._state
        if not self.enabled or state.get("month") != self._now().strftime("%Y-%m"):
            return ""
        notice = ""
        if state["warn"]:
            notice = f"本月预算参考值达到额度的 {state['percent']:.1f}%。估算，以服务商账单为准。"
        if state["incomplete"]:
            notice += f"本月有 {state['unknown']} 笔未完整计价，预算可能不会触发。"
        return notice

    def _now(self):
        return datetime.fromtimestamp(time.time(), timezone(timedelta(hours=getattr(self.brain, "tz_hours", 8))))

    @contextmanager
    def _connect(self, create=False, timeout=1):
        if self._path.is_symlink() or (self._path.exists() and not self._path.is_file()):
            raise OSError()
        uri = self._path.absolute().as_uri() + ("?mode=rwc" if create else "?mode=rw")
        db = sqlite3.connect(uri, uri=True, timeout=timeout)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _snapshot(row, db, now):
        config = deserialize(row)
        prices = Prices(config, config["budget"]["currency"])
        month = now.strftime("%Y-%m")
        book = _month(db, config, month, row["restored"], prices)
        return (row["revision"], row["restored"], config, prices, book, book.state(ALL, now))

    def _apply(self, snapshot):
        # 只在事务成功后替换内存状态。变更授权时清掉旧余额。
        self._revision, self._restored, self._config, self._prices, self._book, self._state = snapshot
        # 日账总是人民币。同一价格版本内直接复用，避免每次美元入账都重建整张价目表。
        self._daily_prices = self._prices if self._prices.currency == "CNY" else Prices(self._config, "CNY")

    def _append(self, moment, row):
        with self._lock:
            if not self.enabled:
                return None
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                conf = db.execute("SELECT * FROM config WHERE id=1").fetchone()
                now = self._now()
                month = now.strftime("%Y-%m")
                if self._revision != conf["revision"] or self._state["month"] != month:
                    self._apply(self._snapshot(conf, db, now))
                if not self._config["enabled"]:
                    return None
                if self._last_cleanup != row["day"]:
                    db.execute("DELETE FROM ledger WHERE day<?",
                               ((moment.date() - timedelta(days=180)).isoformat(),))
                    reclaim_pages(db)
                q = self._prices.quote(row)
                row["id"] = db.execute(_INSERT, row).lastrowid
                book = self._book.add(row, q, incremental=True)
                state = book.state(ALL, now)
                if state["warn"] and not self._state["warn"]:
                    _log_action(db, moment, "预算提醒", row["task"], row["provider"])
            self._last_cleanup = row["day"]
            self._book, self._state = book, state
            if q["currency"] != "CNY":
                q = self._daily_prices.quote(row)
            return row_detail(row, q)

    async def record(self, task, provider, resp=None, *, usage=None, model="", group="", user="", umo="",
                     reply="", latency_ms=None, ok=True, images=None, selected="", reason="", configured_model=""):
        """以一次实际请求为单位；同轮工具、备用或对比请求共享 reply，不重复累计兼容账本。"""
        empty = dict(id=None, cost=None, saved=None, currency="CNY", complete=False, parts={})
        if not self.enabled:
            return empty
        try:
            now = self._now()
            u = usage if isinstance(usage, dict) else parse_usage(resp)
            images = _count(images)
            source = label(u.get("source")) or "unknown"
            if images is not None and u.get("input") is None and u.get("output") is None:
                source = "image"
            if (type(latency_ms) not in (int, float) or not 0 <= latency_ms < 2**53
                    or not math.isfinite(latency_ms)):
                latency_ms = None
            gid, uid = _who(group, user, umo)
            token = hashlib.sha256(str(reply).encode()).hexdigest()[:24] if reply else ""
            row = dict(
                ts=now.timestamp(), day=now.date().isoformat(), hour=now.hour,
                task="聊天" if task == "chat" else label(task) or "未记录",
                provider=label(provider), model=label(u.get("model")) or label(model),
                configured_model=label(configured_model), group=gid, user=uid, reply=token, latency_ms=latency_ms, ok=bool(ok),
                source=source, images=images, selected=label(selected), reason=label(reason),
                **{k: _count(u.get(k)) for k in ("input", "cached", "write", "write_5m", "write_1h", "write_12h", "write_30m", "output")})
            return await asyncio.to_thread(self._append, now, row) or empty
        except Exception as exc:
            _log.warning("白饭财务账本记账失败，类型 %s", type(exc).__name__)
            return empty

    def _balance_rules(self):
        return self._config["budget"].get("smart", {}).get("balances", []) if self.enabled else []

    @property
    def throttling(self):
        return self.enabled and self._book.active and self._book.smart.get("auto", False)

    def adjust_context(self, tokens, *, group="", user=""):
        """当前账期内的临时建议。只缩短本轮可选上下文，不回写预设或历史。"""
        result = dict(original=tokens, tokens=tokens, steps=0, scope="", reason="",
                      limit=0, spent=None, currency="", unknown=0)
        if not self.enabled or not self._config["budget"]["enabled"]:
            return result
        now = self._now()
        book = self._book
        if book.month != now.strftime("%Y-%m"):
            book = Month(self._config, now.strftime("%Y-%m"), self._restored)
        states = book.applicable("chat", group, user, now)
        current = max(reversed(states), key=lambda row: row["steps"])
        value = lower(tokens, current["steps"], book.smart.get("custom"))
        scope = LABELS[current["kind"]] + (" " + current["id"] if current["id"] else "")
        result.update(scope=scope, **{k: current[k] for k in ("limit", "spent", "currency", "unknown")})
        if value < tokens:
            result.update(tokens=value, steps=current["steps"],
                          reason=f"{scope}按已过完整日预计本月花费 {current['forecast']:.2f} {current['currency']}，"
                                 f"超过该范围预算 {(current['forecast'] / current['limit'] - 1) * 100:.1f}%")
        return result

    def decide(self, task, provider="", *, optional=False, auto_paint=False, simulate=False, group="", user=""):
        """主账和命中范围同时有效。余额独立判断，只有真实选路可以安排异步查询。"""
        result = dict(provider=provider, blocked=False, reason="")
        if not self.enabled:
            return result
        now = self._now()
        month = now.strftime("%Y-%m")
        if self._restored == month:
            return result
        book = self._book
        states = (book.applicable(task, group, user, now)
                  if book.active and book.month == month else [])
        if auto_paint and any(s["paint"] for s in states):
            action = "限制自主画图"
            result.update(blocked=True, reason="达到月预算的自主画图门槛")
        elif optional and any(s["pause"] for s in states):
            action = "暂停可选任务"
            result.update(blocked=True, reason="达到月预算的可选任务门槛")
        elif provider:
            target = ""
            if any(s["switch"] for s in states):
                target = next((r["target"] for r in book.budget["rules"] if r["provider"] == provider), "")
            action = "建议切换线路"
            if target:
                result.update(provider=target, reason="月预算触发已授权的降档规则")
            else:
                rule = next((r for r in self._balance_rules() if r["provider"] == provider), None)
                if not rule or not self.balance.check(rule, simulate=simulate)["low"]:
                    return result
                result.update(provider=rule["target"], reason="低余额触发已授权的切换规则", balance=True)
        else:
            return result

        if not simulate:
            key = (action, task, provider, result["provider"], int(now.timestamp() // 60))
            if key != self._last_action:
                try:
                    with self._connect(timeout=.02) as db:
                        _log_action(db, now, action, task, provider, result["provider"] if not result["blocked"] else "")
                    self._last_action = key
                except (OSError, sqlite3.Error):
                    _log.warning("白饭预算动作日志写入失败")
        return result

    def _update(self, data):
        resume = data["action"] == "finance_resume"
        require(data.get("confirm") is True, "请确认要更改财务设置。")
        if not resume:
            validate(data.get("settings"))
        with self._lock:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM config WHERE id=1").fetchone()
                if data.get("revision") != row["revision"]:
                    raise PanelError("其他页面已更新财务设置，请刷新。", "conflict")
                now = self._now()
                month = now.strftime("%Y-%m")
                if resume:
                    require(row["restored"] != month, "当月限制已经解除。")
                revision = secrets.token_hex(16)
                stored = (row["settings"], row["tier_prices"]) if resume else serialize(data["settings"])
                db.execute("UPDATE config SET settings=?, tier_prices=?, revision=?, restored=? WHERE id=1",
                           (*stored, revision, month if resume else ""))
                updated = db.execute("SELECT * FROM config WHERE id=1").fetchone()
                _log_action(db, now, "本月解除限制" if resume else "保存财务设置")
                snapshot = self._snapshot(updated, db, now)
                if not resume and snapshot[-1]["warn"]:
                    _log_action(db, now, "预算提醒")
            self._apply(snapshot)
            return dict(revision=revision, message="本月已解除预算限制。" if resume else "已保存，后续请求采用新设置。")

    def _read(self, data):
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM config WHERE id=1").fetchone()
            cfg = deserialize(row)
            if data["action"] == "finance_detail":
                return detail(db, cfg, data)
            now = self._now()
            result = summary(db, now, cfg, data)
            month = now.strftime("%Y-%m")
            book = _month(db, cfg, month, row["restored"], Prices(cfg, cfg["budget"]["currency"]))
            state = book.report(now)
            actions = [dict(r) for r in db.execute(
                "SELECT ts,action,task,provider,target FROM actions ORDER BY id DESC LIMIT 50")]
        end = (now.date() + timedelta(days=1)).isoformat()
        legacy = legacy_totals(self.brain, row["legacy_id"], result["start"], end)
        return dict(**result, settings=cfg, revision=row["revision"], budgetState=state,
                    actions=actions, tz=now.utcoffset().total_seconds()/3600, legacy=legacy)

    def cache_totals(self, day):
        """按入账日只读汇总。在工作线程执行，仅返回三个固定分组，不读取会话或线路标识。"""
        if not self.enabled or getattr(self.brain, "closed", False):
            return []
        # 同一调用的输入与缓存读取必须均有明确回执。失败重试也可能有用量，
        # 不按 ok 或 reply 去掉已计费的模型调用。网页检索与画图订单另计。
        query = """
            WITH sample AS (
                SELECT CASE
                           WHEN task IN ('聊天','chat','私聊','对话','插话') THEN '主聊天'
                           WHEN task='决策' THEN '插话判断'
                           ELSE '其他'
                       END AS name,
                       input, cached,
                       (typeof(input)='integer' AND input>0 AND typeof(cached)='integer'
                        AND cached BETWEEN 0 AND input) AS valid,
                       CASE WHEN typeof(write)='integer' AND write>=0
                             AND (input IS NULL OR write<=input-COALESCE(cached,0))
                            THEN write END AS written
                FROM ledger
                WHERE day=? AND COALESCE(source,'') NOT IN ('search','image')
                      AND COALESCE(task,'') NOT IN ('网页搜索','画图')
            )
            SELECT name, COUNT(*) AS calls,
                   SUM(valid) AS reported,
                   SUM(CASE WHEN valid THEN input ELSE 0 END) AS input,
                   SUM(CASE WHEN valid THEN cached ELSE 0 END) AS cached,
                   SUM(CASE WHEN valid AND cached=0 THEN 1 ELSE 0 END) AS zero,
                   SUM(CASE WHEN valid AND cached=input THEN 1 ELSE 0 END) AS full,
                   COUNT(written) AS write_calls, SUM(written) AS written
            FROM sample GROUP BY name
        """
        try:
            with self._connect(timeout=0.25) as db:
                return [dict(row) for row in db.execute(query, (day,))]
        except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
            _log.warning("白饭缓存用量暂不可读，类型 %s", type(exc).__name__)
            return []

    def _today_brief(self):
        if self.error or not self._config:
            return dict(enabled=False, currency="CNY", calls=0, spent=None, unknown=0, unreported=0)
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM config WHERE id=1").fetchone()
            cfg = deserialize(row) if row is not None else self._config
            currency = cfg["budget"]["currency"]
            if not cfg["enabled"]:
                return dict(enabled=False, currency=currency, calls=0, spent=None, unknown=0, unreported=0)
            today = self._now().date().isoformat()
            prices = Prices(cfg, currency)
            calls = unknown = unreported = 0
            spent = None
            for r in db.execute("SELECT * FROM ledger WHERE day=?", (today,)):
                calls += 1
                reported = r["input"] is not None or r["output"] is not None or r["images"] is not None
                q = prices.quote(r)
                if q["cost"] is not None:
                    spent = (spent or Decimal(0)) + q["cost"]
                if not reported and r["source"] != "search":
                    unreported += 1
                elif not q["complete"]:
                    unknown += 1
        return dict(
            enabled=True,
            currency=currency,
            calls=calls,
            spent=float(spent) if spent is not None else None,
            unknown=unknown,
            unreported=unreported,
        )

    async def today_brief(self):
        currency = (
            self._config["budget"]["currency"]
            if isinstance(self._config, dict) and isinstance(self._config.get("budget"), dict)
            else "CNY"
        )
        if self.error or not self._config or getattr(self.brain, "closed", False):
            return dict(enabled=False, currency=currency, calls=0, spent=None, unknown=0, unreported=0)
        try:
            return await asyncio.to_thread(self._today_brief)
        except Exception:
            return dict(enabled=False, currency=currency, calls=0, spent=None, unknown=0, unreported=0)

    async def handle(self, panel, data):
        action = data.get("action")
        require(isinstance(action, str) and action in _ACTIONS and
                data.keys() <= _ACTIONS[action] | {"action", "session"})
        if self.error:
            raise PanelError(self.error, "unavailable")
        if getattr(panel, "_closed", False) or getattr(self.brain, "closed", False):
            raise PanelError("白饭正在重载，请稍后重试。", "offline")
        try:
            if action in ("finance_save", "finance_resume"):
                result = await asyncio.to_thread(self._update, data)
                self.balance.clear()
                return result
            result = await asyncio.to_thread(self._read, data)
            if action == "finance_report":
                result["providers"] = _loaded(panel)
                rules = result["settings"]["budget"].get("smart", {}).get("balances", [])
                result["budgetState"]["balances"] = [self.balance.check(r, simulate=True) for r in rules]
            return result
        except (OSError, sqlite3.Error, ValueError):
            raise PanelError(_ERROR, "unavailable") from None
