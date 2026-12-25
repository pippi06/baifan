"""一个白饭实例只打开一套数据。已有库原地保留，换号使用独立的模块目录树。"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import time

ONEBOT = "aiocqhttp"
OFFICIAL = ("qq_official", "qq_official_webhook")
PLATFORMS = (ONEBOT, *OFFICIAL)
LEGACY = "original"
_ID = re.compile(r"[1-9][0-9]{0,23}")
_INSTANCE = re.compile(r"[^:\s\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]{1,128}")
_SLOT = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Endpoint:
    platform: str
    instance: str
    account: str

    @property
    def identity(self):
        # 官方长连接和 Webhook 使用同一应用的 OpenID，绝不和个人 QQ 数字号匹配。
        return ("qq" if self.platform == ONEBOT else "app", self.account)

    def valid(self):
        return (self.platform in PLATFORMS and isinstance(self.instance, str)
                and bool(_INSTANCE.fullmatch(self.instance)) and isinstance(self.account, str)
                and bool(_ID.fullmatch(self.account)))

    @classmethod
    def from_event(cls, event):
        try:
            platform = event.get_platform_name()
            instance = event.get_platform_id()
            if platform == ONEBOT:
                account = event.get_self_id()
            elif platform in OFFICIAL:
                # 群聊和私聊的 self_id 可能不同，取自当前适配器，不读消息中的 mention。
                account = event.bot.platform.appid
            else:
                return None
            endpoint = cls(platform, instance, str(account))
            if (endpoint.valid() and str(event.unified_msg_origin).partition(":")[0] == instance):
                return endpoint
        except (AttributeError, TypeError, ValueError, RuntimeError):
            pass
        return None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复键")
        result[key] = value
    return result


def _legacy_owner(path: Path):
    """仅查看机器人自己发言的 ID，不从用户、主人、最后一条或名单猜测归属。"""
    if not path.exists():
        return "", False
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "messages" not in tables:
            return "", bool(tables)
        rows = db.execute("SELECT DISTINCT uid FROM messages WHERE is_bot=1 AND uid NOT IN ('bot','note','') LIMIT 2").fetchall()
        if len(rows) == 1 and _ID.fullmatch(rows[0][0]):
            return rows[0][0], True
        return "", bool(rows) or any(
            db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            # self 是她自己的小世界，启动时按设置写进去的，没聊过也有，不算旧数据。
            for table in ("messages", "people", "memories WHERE subject<>'self'", "digests", "images")
            if table.split()[0] in tables)
    finally:
        db.close()


def _other_legacy_data(root):
    # 辅助库可能来自更早版本或尚未建表。无法判空时保留认领步骤，绝不自动接管。
    try:
        return _probe_legacy_data(root)
    except (sqlite3.DatabaseError, ValueError, OSError):
        # 半写损坏的 json 或读不了的文件无法确认是否有旧数据，按有数据处理，不删不覆盖。
        return True


def _probe_legacy_data(root):
    """不能让只保留了旧名单、语录或图库的安装被第一位来信账号接走。"""
    return _probe_own_data(root) or _probe_module_data(root)


def _probe_own_data(root, *, unbound=False):
    """unbound 表示只问有没有聊过的痕迹。没绑定账号时后台也会排日程、记线路，那些记录不算旧数据。"""
    if any((root / s).exists() for s in ("personas.json", "scope_persona.json", "private_hint.json", "laboratory.json", "presets.json",
                                         "cache_profiles.json", "cache_routes.json", "dispatch.json")):
        return True
    if not unbound and (root / "dispatch_recent.json").exists():
        return True
    state=root / "automation.json"
    if state.exists():
        cfg=json.loads(state.read_text("utf-8"))
        if not isinstance(cfg,dict) or cfg.get("revision"):
            return True
    if (root / "care.json").exists():
        return True
    finance = root / "finance.sqlite3"
    if finance.is_file():
        db = sqlite3.connect(finance.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            talked = """ WHERE coalesce("group",'')<>'' OR coalesce(user,'')<>''""" if unbound else ""
            if db.execute(f"SELECT 1 FROM ledger{talked} UNION ALL SELECT 1 FROM actions LIMIT 1").fetchone():
                return True
        finally:
            db.close()
    return False


def _probe_module_data(root):
    if root.name != "astrbot_plugin_baifan":
        return False
    for key in ("paint", "qzone"):
        state = root.parent / ("astrbot_plugin_baifan_" + key) / "state.json"
        if state.is_file() and state.stat().st_size:
            return True
    # 单独恢复画廊、形象或旧版参考图时，仍须先由管理员认领档案。
    paint = root.parent / "astrbot_plugin_baifan_paint"
    if (any((paint / name).exists() for name in ("wardrobe.json", "studio-auto.json", "studio-models.json"))
            or any(p.is_file() for pattern in ("look.*", "archive/*", "references/*", "out/*")
                   for p in paint.glob(pattern))):
        return True
    ledger = paint / "art.sqlite3"
    if ledger.exists():
        db = sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            if db.execute("SELECT 1 FROM art LIMIT 1").fetchone():
                return True
        finally:
            db.close()
    route = root.parent / "astrbot_plugin_baifan_route"
    for suffix in ("", ".bak", ".pending"):
        lists = route / ("lists.json" + suffix)
        if lists.exists():
            try:
                data = json.loads(lists.read_bytes())
                if data["people"] or data["groups"]:
                    return True
            except (KeyError, ValueError, TypeError):
                return True
    fun = root.parent / "astrbot_plugin_baifan_fun" / "baifan_fun.db"
    if fun.exists():
        db = sqlite3.connect(fun.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            return any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                       for table in ("counts", "gacha", "quotes"))
        finally:
            db.close()
    return False


def _owner_note(root):
    """名单目录里留一份首个账号，卸载时删主数据删不到它，重装后靠它认主人。"""
    return root.parent / "astrbot_plugin_baifan_route" / "owner.json"


def _leave_note(root, account):
    """只有名单目录已经在用时才写。写不进不影响使用，重装时照旧请主人确认。"""
    path = _owner_note(root)
    if root.name != "astrbot_plugin_baifan" or not path.parent.is_dir() or path.is_symlink():
        return
    raw = json.dumps({"account": account}).encode()
    try:
        if not path.exists() or path.read_bytes() != raw:
            with tempfile.TemporaryDirectory(dir=path.parent) as folder:
                staged = Path(folder) / "owner.json"
                staged.write_bytes(raw)
                os.replace(staged, path)
    except OSError:
        pass


def _module_owners(root):
    """卸载时删了主数据、只剩旁边几个模块目录时，从里面找归属线索。

    返回（用过的宿主实例，空间登录过的账号，出现过的群友）。这几个目录只存首个账号的数据，
    换号的数据在主目录里、已经一起删了。读不出来就抛错，交给主人确认。"""
    base = root.parent / "astrbot_plugin_baifan"
    instances, accounts, people = set(), set(), set()
    fun = Path(f"{base}_fun") / "baifan_fun.db"
    if fun.exists():
        db = sqlite3.connect(fun.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            instances.update(str(v).partition(":")[0] for (v,) in db.execute("SELECT value FROM kv WHERE key LIKE 'umo:%'"))
            people.update(str(v) for (v,) in db.execute("SELECT DISTINCT uid FROM counts"))
        finally:
            db.close()
    lists = Path(f"{base}_route") / "lists.json"
    if lists.exists():
        people.update(json.loads(lists.read_bytes())["people"])
    zone = Path(f"{base}_qzone") / "qstudio.json"
    if zone.exists():
        for row in json.loads(zone.read_bytes()).get("history") or ():
            if row.get("image_account"):
                accounts.add(str(row["image_account"]))
    return instances, accounts, people


def _legacy_instances(path):
    """保留旧会话使用过的宿主实例，防止同名宿主历史跨账号复用。"""
    if not path.exists():
        return set()
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv'").fetchone():
            return set()
        values = db.execute("SELECT DISTINCT substr(value,1,instr(value,':')-1) FROM kv WHERE key LIKE 'umo:%' LIMIT 257")
        return {v for (v,) in values if isinstance(v, str) and _INSTANCE.fullmatch(v)}
    finally:
        db.close()


class ConnectionScope:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / "connections.json"
        self._disk = None
        self._slots: dict[str, Endpoint] = {}
        self._slot = LEGACY
        self._instances = {}
        self._legacy_ids = set()
        self._reserved = False
        self._previous = ""
        self._has_history = False
        self._orphan, self._clues = False, None
        self.crowded = True  # 宿主接了不止一个 QQ。由主程序在绑定前填写，不确定按有
        self._seen = OrderedDict()
        self._shared = False
        self._warnings = {}
        self.verified = False
        self.pending = None
        self.error = ""
        self.blocked = 0
        try:
            self._disk = self._read()
            if self._disk is not None:
                self._load(self._disk)
            if LEGACY not in self._slots:
                self._previous, self._has_history = _legacy_owner(self.root / "baifan_chat.db")
                self._legacy_ids = _legacy_instances(self.root / "baifan_chat.db")
                if len(self._legacy_ids) > 256:
                    raise ValueError("旧实例过多")
                own = self._has_history or bool(self._legacy_ids)
                self._has_history = own or _other_legacy_data(self.root)
                self._orphan = self._has_history and not own and not self._previous and self._only_modules()
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RecursionError):
            self.error = "连接档案或旧库无法核对。请检查 connections.json 和数据备份，修复后重载。"

    def leave_note(self):
        """首个账号已经定下来时，记到名单目录里。"""
        if ep := self._slots.get(LEGACY):
            _leave_note(self.root, ep.account)

    def _only_modules(self):
        """主数据是空的，有旧数据的只是旁边几个模块目录：卸载时勾了「删除数据」再重装就是这样。"""
        try:
            return self._disk is None and not (self.root / "profiles").exists() and not _probe_own_data(self.root, unbound=True)
        except (sqlite3.DatabaseError, ValueError, OSError):
            return False

    def _same_owner(self, ep):
        """剩下的模块数据看得出就是这个号的，才自动沿用。有一点对不上就照旧请主人确认。"""
        if not self._orphan or self.crowded:
            return False
        try:
            if self._clues is None:  # 没绑定前每条消息都会问到，只读一次
                note = _owner_note(self.root)
                self._clues = (*_module_owners(self.root), _probe_module_data(self.root),
                               str(json.loads(note.read_bytes())["account"]) if note.is_file() else "")
            instances, accounts, people, leftover, noted = self._clues
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OSError):
            self._orphan = False
            return False
        if noted and noted != ep.account:
            return False
        # 连接名没改也可能换了 QQ。留着旧数据时，要有写明账号的记录才算数；什么都没留下就是全新安装。
        proved = noted == ep.account or accounts == {ep.account} or not leftover
        return proved and instances <= {ep.instance} and accounts <= {ep.account} and ep.account not in people

    def _read(self):
        if self.path.is_symlink():
            raise ValueError("不接受链接")
        try:
            with self.path.open("rb") as f:
                raw = f.read(65537)
        except FileNotFoundError:
            return None
        if len(raw) > 65536:
            raise ValueError("档案过大")
        return raw

    def _load(self, raw):
        data = json.loads(raw, object_pairs_hook=_unique)
        if (not isinstance(data, dict) or set(data) != {"version", "active", "profiles", "instances"}
                or type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["profiles"], dict)
                or not 1 <= len(data["profiles"]) <= 64 or data["active"] not in data["profiles"]):
            raise ValueError("无效档案")
        profiles = {}
        for slot, fields in data["profiles"].items():
            ep = Endpoint(**fields)
            if (not ep.valid() or (slot != LEGACY and not _SLOT.fullmatch(slot))
                    or (slot == LEGACY and ep.platform != ONEBOT)
                    or any(v.identity == ep.identity for v in profiles.values())):
                raise ValueError("无效绑定")
            profiles[slot] = ep
        owners = data["instances"]
        if (not isinstance(owners, dict) or len(owners) > 512
                or any(not _INSTANCE.fullmatch(k) or v not in profiles for k, v in owners.items())
                or any(owners.get(v.instance) != k for k, v in profiles.items())):
            raise ValueError("实例归属不一致")
        self._instances = owners
        self._slots, self._slot = profiles, data["active"]

    @property
    def active(self):
        return self._slots.get(self._slot)

    @property
    def is_onebot(self):
        return not self.active or self.active.platform == ONEBOT

    @property
    def module_root(self):
        if self._slot == LEGACY:
            return None
        return self.root / "profiles" / self._slot

    def _write(self, slot, ep):
        profiles = {**self._slots, slot: ep}
        if len(profiles) > 64:
            raise ValueError("已达到档案上限")
        owners = dict(self._instances)
        if slot == LEGACY:
            if any(owners.get(k, LEGACY) != LEGACY for k in self._legacy_ids):
                raise ValueError("旧实例归属冲突")
            owners.update(dict.fromkeys(self._legacy_ids, LEGACY))
        if owners.get(ep.instance, slot) != slot or len(owners) >= 512 and ep.instance not in owners:
            raise ValueError("实例归属冲突")
        owners[ep.instance] = slot
        raw = json.dumps({"version": 1, "active": slot, "instances": owners, "profiles": {k: asdict(v) for k, v in profiles.items()}},
                         ensure_ascii=False, indent=2).encode()
        if len(raw) > 65536:
            raise ValueError("档案过大")
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as folder:
            staged = Path(folder) / "next.json"
            with staged.open("xb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            if self._read() != self._disk:
                raise ValueError("档案已变动")
            os.replace(staged, self.path)
        self._disk = raw
        self._instances = owners
        self._seen.clear()

    def _modes(self, ep):
        owner = self._instances.get(ep.instance)
        if owner and self._slots[owner].identity != ep.identity:
            return []
        if ep.instance in self._legacy_ids:
            if ep.platform != ONEBOT or self._previous and self._previous != ep.account:
                return []
            if not any(v.identity == ep.identity for v in self._slots.values()):
                return [("adopt", LEGACY)]
            return []
        for slot, value in self._slots.items():
            if value.identity == ep.identity:
                return [("resume" if slot != self._slot else "move", slot)]
        if (LEGACY not in self._slots and ep.platform == ONEBOT
                and (not self._previous or self._previous == ep.account)):
            return [("adopt", LEGACY)] + ([("new", "")] if not self._previous and self._has_history else [])
        return [("new", "")]

    def observe(self, event):
        ep = Endpoint.from_event(event)
        if ep is None or self.error:
            if ep is None:
                try:
                    qq_event = event.get_platform_name() in PLATFORMS
                except (AttributeError, TypeError, ValueError, RuntimeError):
                    qq_event = False
                if qq_event:
                    self.blocked += 1
            return False
        if not self.active and ep.platform == ONEBOT and not self.pending and (
                self._previous == ep.account or not self._has_history or self._same_owner(ep)):
            try:
                self._write(LEGACY, ep)
                self._slots[LEGACY] = ep
            except (ValueError, OSError):
                self.error = "无法保存连接档案。请检查文件权限和磁盘状态后重载。"
                return False
        if ep == self.active:
            self.verified = True
            return True
        if self.active and ep.instance == self.active.instance:
            self._shared = True
        if not self.pending:
            now = time.monotonic()
            modes = self._modes(ep)
            if not modes:
                self._reserved = True
            for mode, slot in modes:
                pair = ep, mode
                old = self._seen.pop(pair, None)
                token = old[0] if old and now - old[2] < 1800 else secrets.token_urlsafe(18)
                self._seen[pair] = token, slot, now
            while len(self._seen) > 24:
                self._seen.popitem(last=False)
        self.blocked += 1
        return False

    def session_address(self, umo):
        """仅同账号已知实例的白饭会话跟随迁移，宿主自己的聊天记录保持原状。"""
        fields = str(umo or "").split(":", 2)
        if (self.error or len(fields) != 3 or not fields[2]
                or fields[1] not in ("GroupMessage", "FriendMessage")):
            return ""
        if self.active is None:
            return umo if fields[0] in self._legacy_ids and self._previous else ""
        if self._instances.get(fields[0]) != self._slot:
            return ""
        return ":".join([self.active.instance, *fields[1:]])

    def can_use_api(self):
        return bool(self.verified and not self.pending and not self.error and not self._shared and self.is_onebot)

    def can_send(self, umo):
        """宿主主动发送只携带实例名。多号共用同一实例时无法可靠区分，停止群发和主动私信。"""
        if not self.can_use_api():
            return False
        fields = str(umo or "").split(":", 2)
        return bool(len(fields) == 3 and fields[0] == self.active.instance and
                    fields[1] in ("GroupMessage", "FriendMessage") and fields[2])

    def select(self, token):
        if self.error or self.pending or type(token) is not str or not token.isascii():
            raise ValueError("不可用")
        for (ep, mode), (key, slot, ts) in self._seen.items():
            if secrets.compare_digest(token, key) and time.monotonic() - ts < 1800:
                if (mode, slot) not in self._modes(ep):
                    break
                self._write(slot or secrets.token_hex(16), ep)
                self.pending = ep
                return
        raise ValueError("候选已变化")

    def attention(self):
        """只向后台说明原因。归属未确认前不借陌生连接传递提示。"""
        if self.error:
            return "error", "连接档案异常，消息已暂停"
        if self.pending:
            return "pending", "已保存连接选择，等待重载"
        if self._shared or self._reserved:
            return "shared", "连接实例与账号不匹配，请核对实例 ID"
        if not self.active and self._has_history and not self._previous:
            return "legacy", "旧数据归属待确认，白饭暂不回复"
        if not self.active and self.blocked:
            return "unbound", "当前连接尚未确认，白饭暂不回复"
        if self.active and any(time.monotonic() - row[2] < 1800 for row in self._seen.values()):
            return "other", "另有连接未接管，原档案保持不变"
        return "", ""

    def warning_due(self):
        code, text = self.attention()
        now = time.monotonic()
        if not code or now < self._warnings.get(code, -1):
            return ""
        self._warnings[code] = now + 600
        return text + "。请在白饭控制台的「运行状态 → 平台兼容与迁移」中核对。"

    def report(self, adapter):
        current = self.active
        state = "error" if self.error else "pending" if self.pending else "active" if current else "waiting"
        if self.error:
            message = self.error
        elif self.pending:
            message = "已保存。请停止旧连接并重载白饭，确认新连接收到消息后再启用主动功能。"
        elif self._shared:
            message = "同一实例出现不同账号，主动发送已暂停。请为每个账号设置不同实例 ID 后重载。"
        elif current:
            message = "当前只使用这一个连接。" if self.verified else "已保留绑定。等待这个账号发来消息，主动发送暂缓。"
        else:
            message = "旧数据无法自动确定归属，请确认账号后接管。" if self._has_history and not self._previous else "等待匹配的 QQ 消息。"
        if self._reserved and not self._shared and not self.error and not self.pending:
            message += " 该实例 ID 曾用于其他账号，请为新号设置全新的实例 ID。"
        if self.blocked and not self.error and not self.pending:
            message += " 其他连接的消息未进入本档案。"
        choices = [dict(**asdict(ep), mode=mode, key=key) for (ep, mode), (key, slot, ts) in self._seen.items()
                   if time.monotonic() - ts < 1800 and not self.error]
        return dict(status=state, message=message, attention=self.attention()[1], active=asdict(current) if current else None,
                    verified=self.verified, shared=self._shared or self._reserved, pending=asdict(self.pending) if self.pending else None,
                    choices=choices, features=adapter.report()["features"])
