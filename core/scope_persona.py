"""给一个群、群里的某个人或一段私聊单独绑一份性格。

绑的是快照：绑上那一刻的名字、版本、正文、强度和情境。之后在工坊改草稿、应用别的版本、删掉那份性格，都不影响这里。
只管「用哪份口吻文案」。回复长度、玩梗这些仍存在 scopes.json，两份文件由 panel/tune.py 一起提交。
新开一个文件，是因为 scopes.json、personas.json 对键名做严格校验，多一个键旧版就整份不认，那样就退不回去了。

谁盖过谁，从小范围往大范围找，找到就停：
    群内这个人（或这段私聊）→ 所在群 → 全局限时、定时预设里的性格档位 → 全局工坊文案 → 全局性格档位
每个范围里面，再按这个次序：
    限时绑定 → 会话规则的临时档位 → 会话规则的定时档位 → 长期绑定 → 会话规则的常规档位
所以给群绑了性格之后，换全局预设、换全局文案都盖不过它。

例外是主人后来又在会话规则里改了这个范围的性格档位。绑定时记下当时的常规档位（anchor）和临时档位（mark），
对不上就说明后来改过，这份绑定让开，界面写「已暂停」。改回去或解除绑定都行，和工坊文案的 anchor 是同一个道理。

文件读不了时保留原件，按一份绑定都没有处理，聊天照常，控制台不让改并说明。
"""
from __future__ import annotations

import json
import re
import time
from copy import deepcopy
from pathlib import Path
from threading import RLock

from astrbot.api import logger

from ..panel.common import PanelError
from ..preset_clock import resolve
from ..settings import _unique
from . import scoped as sc
from .chat.personality import _BOOK, _STRENGTH, preference_for, render_persona

LEVEL = "context.personality"
SLOTS = ("regular", "temporary")
_CONTENT = {"name", "text", "strength", "scenes"}
_SNAP = _CONTENT | {"id", "version", "level", "anchor"}
_LIMITED = _SNAP | {"mark", "until"}
_WHERE = ("values", "temporary", "bind", "bind_temp")
_MAX = 4 * 1024 * 1024
_MAX_ITEMS = 256
KEEP = 30
_END = 253402300799
INVALID = "按群绑定的性格资料读不出来，已保留原文件，暂时按没有绑定处理，聊天照常。请从备份恢复后重载。"


def empty():
    return {"regular": None, "temporary": None}


def _snapshot(snap, limited, secret=None):
    sc.validate(type(snap) is dict and snap.keys() == (_LIMITED if limited else _SNAP))
    levels = _BOOK["preferences"]
    sc.validate(snap["anchor"] == "" or snap["anchor"] in levels)
    if snap["level"]:
        # 给内置档位单独调强度，正文仍取随插件发布的档位文案。
        sc.validate(levels.get(snap["level"]) and type(snap["strength"]) is int and 1 <= snap["strength"] <= 5
                    and snap["id"] == snap["text"] == "" and snap["scenes"] == {} and snap["version"] == 0
                    and type(snap["name"]) is str and 0 < len(snap["name"]) <= 24)
    else:
        from ..panel.personas import _content
        sc.validate(snap["level"] == "" and type(snap["id"]) is str and 0 < len(snap["id"]) <= 32
                    and type(snap["version"]) is int and snap["version"] > 0)
        _content(snap, secret)
    if limited:
        mark = snap["mark"]
        sc.validate(type(snap["until"]) is int and 0 < snap["until"] <= _END)
        sc.validate(mark is None or type(mark) is list and len(mark) == 2 and mark[0] in levels and type(mark[1]) is int)


def _slots(row, secret=None):
    sc.validate(type(row) is dict and row.keys() == empty().keys())
    for slot in SLOTS:
        if row[slot] is not None:
            _snapshot(row[slot], slot == "temporary", secret)


def _event(row):
    """一次调整。只记改了哪几项、改前改后，不记试聊用的话和回复。"""
    sc.validate(type(row) is dict and row.keys() == {"id", "ts", "target", "kind", "of", "undone", "kept", "items"}
                and all(type(row[k]) is str and re.fullmatch(r"(?:[0-9a-f]{24})?", row[k]) for k in ("id", "of")) and row["id"]
                and type(row["ts"]) is int and type(row["undone"]) is int and type(row["kept"]) is int
                and row["kind"] in ("tune", "unbind", "undo") and sc.valid_target(row["target"])
                and type(row["items"]) is list and 1 <= len(row["items"]) <= 16)
    for item in row["items"]:
        sc.validate(type(item) is dict and item.keys() == {"where", "key", "before", "after"} and item["where"] in _WHERE
                    and type(item["key"]) is str and (item["where"] == "values") is bool(item["key"]))
        for side in ("before", "after"):
            value = item[side]
            if value is None:
                continue
            if item["where"] == "values":
                sc._validate_values(row["target"], {item["key"]: value})
            elif item["where"] == "temporary":
                sc.validate_item(row["target"], {"values": {}, "rules": [], "temporary": value})
            else:
                _snapshot(value, item["where"] == "bind_temp")


def _validate(state, secret=None):
    sc.validate(type(state) is dict and state.keys() == {"format", "items", "log"} and state["format"] == 1
                and type(state["items"]) is dict and type(state["log"]) is list)
    sc.validate(len(state["items"]) <= _MAX_ITEMS, f"最多给 {_MAX_ITEMS} 个范围单独绑性格，请先解除不用的。")
    for key, row in state["items"].items():
        sc.validate(sc.valid_target(key))
        _slots(row, secret)


_ERRORS = (PanelError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError)


class Store:
    """加载和提交时才读盘。聊天只看内存里的快照，整份替换，不会读到改了一半的。"""

    def __init__(self, brain):
        self.lock = RLock()
        self.path = Path(brain.data_dir) / "scope_persona.json"
        self.state, self.raw, self.error = {"format": 1, "items": {}, "log": []}, None, ""
        try:
            self.raw = self._read()
            if self.raw is not None:
                state = json.loads(self.raw.decode("utf-8-sig"), object_pairs_hook=_unique)
                _validate(state)
                state["log"] = [row for row in state["log"] if self._readable(row)][:KEEP]
                self.state = state
        except _ERRORS as exc:
            self.error = INVALID
            logger.warning("[白饭] scope_persona.json 读取失败，按没有绑定处理。类型 %s", type(exc).__name__)

    @staticmethod
    def _readable(row):
        # 撤销记录只是方便反悔，单条认不得就丢掉这一条，不连累正在用的绑定。
        try:
            _event(row)
            return True
        except _ERRORS:
            return False

    def _read(self):
        if self.path.is_symlink() or self.path.exists() and not self.path.is_file():
            raise OSError
        try:
            with self.path.open("rb") as f:
                raw = f.read(_MAX + 1)
        except FileNotFoundError:
            return None
        if len(raw) > _MAX:
            raise OSError
        return raw

    def commit(self, state, secret=None):
        from ..panel.configuration import _encoded, _replace_bytes

        sc.validate(not self.error, self.error)
        _validate(state, secret)
        for row in state["log"]:
            _event(row)
        raw = _encoded(state)
        sc.validate(len(raw) <= _MAX, "绑定的性格太多，请先解除不用的。")
        try:
            if self._read() != self.raw:
                raise PanelError("性格绑定文件已在别处变化，请重载白饭后再试。", "conflict")
            _replace_bytes(self.path, raw)
        except OSError:
            raise PanelError("性格绑定没能保存，请检查存储空间和权限。", "unavailable") from None
        self.state, self.raw = state, raw


_LOCK = RLock()


def attach(brain):
    if getattr(brain, "data_dir", None) is None:
        return None
    store = getattr(brain, "_scope_persona", None)
    if store is None:
        with _LOCK:
            store = getattr(brain, "_scope_persona", None)
            if store is None:
                store = brain._scope_persona = Store(brain)
    return store


def live_level(item, now):
    """会话规则里正在生效的临时档位 [档位, 截止]。没有就是 None。"""
    temp = item["temporary"]
    return [temp["values"][LEVEL], temp["until"]] if temp and temp["until"] > now and LEVEL in temp["values"] else None


def paused(slot, snap, item, now):
    """绑定之后主人又改过这个范围的档位，返回 True。"""
    if snap["anchor"] != item["values"].get(LEVEL, ""):
        return True
    if slot == "regular":
        return False
    live = live_level(item, now)
    # 只给档位加强度的，跟着那份临时档位走，它提前结束这份也结束。
    return live != snap["mark"] if snap["level"] and snap["mark"] else live is not None and live != snap["mark"]


def choose(items, binds, keys, offset, now):
    """从小范围往大找这一轮用哪份绑定。返回 (范围, 快照)；某个范围明确指定了档位时返回 (范围, None)。"""
    for key in reversed(list(keys)):
        item, slots = items.get(key) or sc.empty(), binds.get(key) or empty()
        temp = slots["temporary"]
        if temp and temp["until"] > now and not paused("temporary", temp, item, now):
            return key, temp
        if live_level(item, now) or item["rules"] and LEVEL in resolve(item["rules"], None, offset, now):
            return key, None
        if slots["regular"] and not paused("regular", slots["regular"], item, now):
            return key, slots["regular"]
        if LEVEL in item["values"]:
            return key, None
    return "", None


def _items(brain):
    store = sc.attach(brain)
    return store.state["items"] if store else {}


def current(brain, gid="", uid=""):
    """这一轮该用的绑定。没有、已暂停或被会话规则盖过时返回 None。"""
    store = attach(brain)
    if store is None or not store.state["items"] or not (gid or uid):
        return None
    key, snap = choose(_items(brain), store.state["items"], sc.keys(gid, uid), sc.offset(brain), time.time())
    return dict(snap, scope=key, until=snap.get("until", 0)) if snap else None


def steady(brain, gid):
    """这个群长期绑的那份，不看限时、定时和个人。系统规则末尾那段口吻按它写，免得缓存前缀跟着临时设置变。"""
    store = attach(brain)
    slots = store.state["items"].get(sc.target(gid)) if store and gid else None
    if not slots or not slots["regular"]:
        return None
    item = _items(brain).get(sc.target(gid)) or sc.empty()
    return None if paused("regular", slots["regular"], item, 0) else slots["regular"]


def render(snap, serious, follow):
    if snap["level"]:
        text = preference_for(snap["level"], serious, follow)
        return text + "\n" + _STRENGTH[snap["strength"] - 1] if text else ""
    return render_persona(snap, serious, follow)


def origin(bound, offset):
    """给回复记录看的来源，例如「本群 · 限时到 18:30」。"""
    scope = bound["scope"]
    name = "私聊" if scope.startswith("p:") else "群内此人" if scope.count(":") == 2 else "本群"
    if bound["until"]:
        name += " · 限时到 " + time.strftime("%m-%d %H:%M", time.gmtime(bound["until"] + offset * 3600))
    return name


def commit_pair(brain, target, item, slots, entry, op, fields, secret=None, *, undone=None):
    """会话设置和性格绑定一起存。先写绑定和撤销记录，再写会话设置，后一步没成就把前一步退回去。

    中途断电也只会剩下绑定那一半，撤销记录里仍找得到、撤得掉。调用方持有两把锁。"""
    scopes, store = sc.attach(brain), attach(brain)
    sc.validate(not scopes.error, scopes.error)
    now, before = int(time.time()), store.state
    state = {"format": 1, "items": dict(before["items"]), "log": [entry, *deepcopy(before["log"])][:KEEP]}
    if undone:
        for row in state["log"]:
            if row["id"] == undone[0]:
                row.update(undone=now, kept=undone[1])
    state["items"][target] = slots
    for key, row in list(state["items"].items()):
        # 到期的顺手清掉。撤销记录按截止时间判断，不靠它还在不在。
        if row["temporary"] and row["temporary"]["until"] <= now:
            row = state["items"][key] = dict(row, temporary=None)
        if row == empty():
            del state["items"][key]
    store.commit(state, secret)
    old = scopes.state["items"].get(target, sc.empty())
    if item == old:
        return
    try:
        fresh = deepcopy(scopes.state)
        if item == sc.empty():
            fresh["items"].pop(target, None)
        else:
            fresh["items"][target] = item
        # 会话规则那边的「撤回上次整批修改」存的是更早的整份快照，再用它会把这次的改动一起抹掉。
        fresh["undo"] = {}
        sc.log(fresh, op, [target], fields)
        scopes.commit(fresh)
    except BaseException:
        try:
            store.commit(before)
        except Exception:
            raise PanelError("这次没有存成，性格绑定那一半也没能退回去。请检查存储空间，再到「最近的调整」里把它撤掉。",
                             "unavailable") from None
        raise
