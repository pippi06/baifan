"""按机器人档案存放群、群内个人、私聊的行为差异。热路径只读一个快照。"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import time
from collections import Counter
from copy import deepcopy
from pathlib import Path
from threading import RLock

from ..live_settings import NEXT_KEYS as _NEXT_ALL, _REGISTRY
from ..panel.common import PanelError, redact, worker_inputs
from ..preset_clock import resolve, valid_period
from ..settings import _unique

# 2.4.0 的新功能设置也能下一轮生效，但只有全局值，不能按群或按人覆盖，也不进定时和临时预设。
NEXT_KEYS = frozenset(k for k in _NEXT_ALL if _REGISTRY[k]["override_candidate"])
_MAX = 2 * 1024 * 1024
_ID = r"(?:[1-9][0-9]{0,23}|[A-Za-z0-9]{32})"
_VALID = re.compile(rf"(?:g:{_ID}(?::{_ID})?|p:{_ID})")
TONES = {
    "tone.length": (
        "回复长度",
        {"简短": "闲聊优先只接一句。", "适中": "用一小段说清楚。", "详细": "适合时可以展开说明。"},
    ),
    "tone.banter": (
        "玩梗程度",
        {"少": "少玩梗，直接回应。", "适中": "遇到合适的话头才接梗。", "多": "闲聊时可以多接梗，不强行找梗。"},
    ),
    "tone.warmth": (
        "亲近程度",
        {
            "克制": "称呼与表达稍微克制。",
            "自然": "用自然随和的口吻交流。",
            "亲切": "语气亲切些，避免无端套近乎。",
        },
    ),
}
MODELS = ("chat.model", "chat.fallback")
EXTRA = frozenset(TONES) | frozenset(MODELS) | {"paint.limit", "reach.cap", "reach.gap", "sticker.album"}
GROUP_ONLY = frozenset(k for k in NEXT_KEYS if k.startswith(("air.", "poke."))) | {
    "context.stay_seconds",
    "context.quote_reply",
    "context.transcript_lines",
    "context.group_merge_wait",
    "memory.group_limit",
    "memory.style_limit",
}


def validate(condition, message="请核对会话设置。"):
    if not condition:
        raise PanelError(message)


def target(gid="", uid=""):
    return ("g:" + str(gid) + (":" + str(uid) if uid else "")) if gid else ("p:" + str(uid) if uid else "")


def valid_target(key):
    return type(key) is str and _VALID.fullmatch(key) is not None


def applicable(key):
    validate(valid_target(key), "请填写有效的群号或 QQ 号。")
    return (NEXT_KEYS | EXTRA) - (GROUP_ONLY if key.startswith("p:") else {"reach.cap", "reach.gap"})


def tone_hints(values):
    return "".join(phrases.get(values.get(key), "") for key, (_, phrases) in TONES.items())


def _validate_values(key, values, providers=None):
    from ..panel.presets import _values

    validate(type(values) is dict and values.keys() <= applicable(key), "包含不适用于此会话的设置。")
    base = {k: v for k, v in values.items() if k in NEXT_KEYS}
    if base:
        _values(base, live=True)
    for k, v in values.items():
        if k in TONES:
            validate(type(v) is str and v in TONES[k][1])
        elif k in MODELS:
            validate(
                type(v) is str
                and 1 <= len(v) <= 256
                and not any(ord(c) < 32 for c in v)
                and redact(v) == v
                and "://" not in v,
                "请使用有效的模型线路。",
            )
            if providers is not None:
                validate(v in providers, "所选模型未加载，请重新选择。")
        elif k == "sticker.album":
            validate(type(v) is str and re.fullmatch(r"default|a[0-9]{1,20}", v), "请核对图库。")
        elif k in ("reach.cap", "reach.gap"):
            validate(type(v) is int and 0 <= v <= 168)
        elif k == "paint.limit":
            validate(type(v) is int and 0 <= v <= 10000, "会话画图上限请填 0 到 10000 的整数。")


def empty():
    return {"values": {}, "rules": [], "temporary": None}


def validate_item(key, item):
    validate(valid_target(key) and type(item) is dict and set(item) == set(empty()))
    _validate_values(key, item["values"])
    temp = item["temporary"]
    if temp is not None:
        validate(
            type(temp) is dict
            and temp.keys() == {"values", "until", "name"}
            and temp["name"] == "临时"
            and type(temp["until"]) is int
            and 0 < temp["until"] <= 253402300799
            and temp["values"]
        )
        _validate_values(key, temp["values"])
    rules = item["rules"]
    validate(type(rules) is list and len(rules) <= 16, "每个范围最多 16 条定时规则。")
    for i, rule in enumerate(rules):
        validate(
            type(rule) is dict
            and rule.keys() == {"values", "days", "start", "end", "enabled", "name"}
            and type(rule["enabled"]) is bool
            and rule["name"] == f"定时 {i + 1}"
            and rule["values"]
            and valid_period(rule["days"], rule["start"], rule["end"]),
            "请检查星期及起止时间。",
        )
        _validate_values(key, rule["values"])


def _validate(state):
    validate(
        type(state) is dict and set(state) == {"format", "items", "undo", "history"} and state["format"] == 1
    )
    for name, maximum in (("items", 2048), ("undo", 50)):
        validate(
            type(state[name]) is dict and len(state[name]) <= maximum,
            "会话数量超过上限，请清理不再使用的设置。",
        )
        for key, item in state[name].items():
            validate_item(key, item)
    validate(type(state["history"]) is list and len(state["history"]) <= 50)
    for event in state["history"]:
        validate(
            type(event) is dict
            and {"ts", "op", "keys", "fields"}
            <= event.keys()
            <= {"ts", "op", "keys", "fields", "actor", "details"}
            and re.fullmatch(r"(?:[0-9a-f]{40})?", event.get("actor", ""))
            and type(event.get("details", {})) is dict
            and all(
                k in event["keys"] and type(v) is list and set(v) <= set(event["fields"])
                for k, v in event.get("details", {}).items()
            )
            and type(event["ts"]) is int
            and 0 <= event["ts"] <= 253402300799
            and type(event["keys"]) is list
            and len(event["keys"]) <= 50
            and all(valid_target(k) for k in event["keys"])
            and type(event["fields"]) is list
            and set(event["fields"]) <= NEXT_KEYS | EXTRA
            and event["op"] in ("常规", "临时", "定时", "清除", "撤销", "更换线路")
        )


def _read(path):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise OSError
    try:
        with path.open("rb") as fd:
            data = fd.read(_MAX + 1)
    except FileNotFoundError:
        return None
    if len(data) > _MAX:
        raise OSError
    return data


class Store:
    def __init__(self, brain):
        self.lock = RLock()
        self.state = {"format": 1, "items": {}, "undo": {}, "history": []}
        self.path = Path(brain.data_dir) / "scopes.json"
        self.raw, self.error = None, ""
        try:
            self.raw = _read(self.path)
            if self.raw is not None:
                state = json.loads(self.raw.decode("utf-8-sig"), object_pairs_hook=_unique)
                _validate(state)
                self.state = state
        except (OSError, PanelError, ValueError, TypeError, RecursionError, OverflowError, KeyError):
            self.error = "会话设置文件无法核对，已保留原件。请恢复备份后重载。"

    def commit(self, state):
        from ..panel.configuration import _encoded, _replace_bytes

        validate(not self.error, self.error)
        _validate(state)
        raw = _encoded(state)
        validate(len(raw) <= _MAX, "会话设置超过 2 MB，请清理不常用的规则。")
        try:
            if _read(self.path) != self.raw:
                raise PanelError("会话文件已变化，请重新载入白饭。", "conflict")
            _replace_bytes(self.path, raw)
        except OSError:
            raise PanelError("无法保存会话设置，请检查存储空间与权限。") from None
        self.state, self.raw = state, raw


_LOCK = RLock()


def attach(brain):
    if getattr(brain, "data_dir", None) is None:
        return None
    store = getattr(brain, "_scope_store", None)
    if store is None:
        with _LOCK:
            store = getattr(brain, "_scope_store", None)
            if store is None:
                store = brain._scope_store = Store(brain)
    return store


def offset(brain):
    n = getattr(brain, "tz_hours", 8)
    return n if type(n) is int and -12 <= n <= 14 else 8


def keys(gid, uid):
    if gid and uid:
        yield target(gid, "")
    yield target(gid, uid)


def lookup(brain, gid, uid):
    if (not gid and not uid) or any(v and not re.fullmatch(_ID, str(v)) for v in (gid, uid)):
        return {}
    store = attach(brain)
    if not store:
        return {}
    if store.error:
        return {"paint.limit": 0, "air.called_only": True} if gid else {"paint.limit": 0, "reach.cap": 0}
    items = store.state["items"]
    if not items:
        return {}
    values, now = {}, time.time()
    for key in keys(gid, uid):
        if row := items.get(key):
            values.update(row["values"])
            if row["rules"] or row["temporary"]:
                values.update(resolve(row["rules"], row["temporary"], offset(brain), now))
    return values


def steady(brain, gid):
    """这个群长期设置的值，不含定时规则和临时预设。读不到时为空。"""
    store = attach(brain)
    if not store or store.error or not re.fullmatch(_ID, str(gid)):
        return {}
    values, items = {}, store.state["items"]
    for key in keys(gid, ""):
        if row := items.get(key):
            values.update(row["values"])
    return values


def overrides(brain, gid="", uid=""):
    return {k: v for k, v in lookup(brain, gid, uid).items() if k in NEXT_KEYS}


def policies(brain, gid="", uid=""):
    return {k: v for k, v in lookup(brain, gid, uid).items() if k in EXTRA}


def _rows(row):
    return [
        row["values"],
        *(t["values"] for t in row["rules"]),
        *([row["temporary"]["values"]] if row["temporary"] else []),
    ]


def dependencies(brain):
    store = attach(brain)
    if not store:
        return {}
    counts = Counter()
    for row in store.state["items"].values():
        counts.update({v[k] for v in _rows(row) for k in MODELS if k in v})
    return dict(counts)


def _operator(salt):
    """控制器已验证宿主身份。只保留本档案内的短标识，读取不到请求时不猜测账号。"""
    try:
        snapshot = worker_inputs.get()
        if snapshot is None:
            from astrbot.api.web import request
            name = request.username
        else:
            name = snapshot.get("actor")
        if isinstance(name, str) and name.strip():
            return salt + hmac.digest(bytes.fromhex(salt), name.encode(), "sha256").hex()[:16]
    except (AttributeError, RuntimeError, LookupError, ImportError, UnicodeError):
        pass
    return ""


def public_history(state):
    result = []
    for event in state["history"]:
        label = "后台管理员"
        account = event.get("actor")
        if account:
            current = _operator(account[:24])
            if current and hmac.compare_digest(current, account):
                label = "当前后台管理员"
            label += " · 编号 " + account[-6:]
        result.append({**event, "actor": label})
    return result


def log(state, op, targets, fields, details=None):
    keys = list(targets)
    salt = next((event["actor"][:24] for event in state["history"] if event.get("actor")), None)
    actor = _operator(salt or secrets.token_hex(12))
    for position in range(0, len(keys), 50):
        group = keys[position : position + 50]
        event = {"ts": int(time.time()), "op": op, "keys": group, "fields": sorted(set(fields)), "actor": actor}
        if details:
            event["details"] = {k: sorted(details[k]) for k in group if set(details[k]) != set(fields)}
        state["history"] = [event] + state["history"][:49]


def remap(brain, old, new, commit):
    """同一事件循环内更新线路引用。另一事务失败时恢复原会话快照。"""
    store = attach(brain)
    if not store:
        return commit()
    with store.lock:
        validate(not store.error, store.error)
        previous = store.state
        state = deepcopy(previous)
        affected = {}
        for data in ("items", "undo"):
            for key, row in state[data].items():
                for values in _rows(row):
                    for field in MODELS:
                        if values.get(field) == old:
                            values[field] = new
                            affected.setdefault(key, set()).add(field)
        if not affected:
            return commit()
        validate(new in brain.router._providers(), "找不到替换后的模型线路。")
        log(state, "更换线路", sorted(affected), set().union(*affected.values()), affected)
        store.commit(state)
        try:
            return commit()
        except BaseException:
            store.commit(previous)
            raise


def contact(brain, uid, rules):
    values = policies(brain, "", uid)
    out = dict(rules)
    if "reach.cap" in values:
        out["max"] = min(out["max"], values["reach.cap"])
    if "reach.gap" in values:
        for field in ("gap", "greet_gap"):
            out[field] = max(out[field], values["reach.gap"])
    return out


def contact_block(brain, uid, st, now, today):
    values = policies(brain, "", uid)
    if "reach.cap" in values:
        count = int(st.get("count") or 0) if st.get("count_day") == today else 0
        if count >= values["reach.cap"]:
            return True
    return bool(st.get("last_sent") and now - st["last_sent"] < values.get("reach.gap", 0) * 3600)
