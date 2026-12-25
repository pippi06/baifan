"""人格工坊。编辑、应用分离，分项原子提交，不回写 AstrBot 人格或修改旧版性格枚举。"""
from __future__ import annotations

import json
import re
import secrets
import time
import unicodedata
from copy import deepcopy
from pathlib import Path

from ..core import markers
from ..core.chat.personality import preference_for, render_persona
from ..settings import _unique
from .common import PanelError
from .configuration import _FIELDS, _KEY, _encoded, _get, _replace_bytes, _sensitive
from .presets import overrides

_LEVEL = "context.personality"
_DEFAULT, *_BUILTINS = _FIELDS[_LEVEL]["options"]
_BOOK = Path(__file__).resolve().parents[1] / "character_book.json"
_CONTENT = {"name", "text", "strength", "scenes"}
_SNAPSHOT = _CONTENT | {"version", "updated"}
_EXTRA = {"save": {"id"} | _CONTENT, "apply": {"id"}, "disable": set(),
          "delete": {"id"}, "reset": {"id"}, "restore": {"id", "version"},
          "continuity": {"enabled"}}
_LIMIT = 3 * 1024 * 1024
_HISTORY = 10
_MAX_CUSTOM = 16
_INVALID = "人格资料异常，已保留原文件并沿用原有性格。请核对插件的 character_book.json 和数据目录下的 personas.json 后重载。"


def _require(ok, message="请核对人格内容。"):
    if not ok:
        raise PanelError(message)


# 只拦像账号、手机号的数字：紧邻“QQ/群/号/电话/手机/微信”的 5～12 位、11 位手机号、8 位以上的裸长数字。
# “活了 10000 年”“战斗力 100000”这类普通数值放行。
_CONTACT = r"(?:qq|扣扣|企鹅|群|号码?|电话|手机|微信|vx|wx|加我|联系)"
_ACCOUNT = re.compile(
    rf"{_CONTACT}\D{{0,4}}\d{{5,12}}(?!\d)|(?<!\d)\d{{5,12}}\D{{0,2}}{_CONTACT}"
    r"|(?<!\d)1[3-9]\d{9}(?!\d)|\d{8,}", re.I)


def _text(value, bound, secret, *, optional=False):
    _require(type(value) is str and len(value) <= bound and (optional or value.strip()),
             f"请填写 1 到 {bound} 字的内容。" if not optional else f"每条情境规则最多 {bound} 字。")
    normal = unicodedata.normalize("NFKC", value)
    _require(not any(unicodedata.category(c) in {"Cs", "Cf", "Cc", "Zl", "Zp"} and c != "\n"
                     for c in value) and not re.search(r"[<>]|://|www\.", normal, re.I)
                     and not _ACCOUNT.search(normal)
             and not _sensitive([value, normal], secret)
             and markers.strip(normal) == re.sub(r"[ \t]+\n", "\n", normal).strip(),
             "请移除密钥、网址、长串数字、控制字符、尖括号或白饭动作标记。")


def _content(row, secret):
    _text(row["name"], 24, secret)
    _require("\n" not in row["name"] and row["name"].strip() == row["name"], "请用单行名称，去掉首尾空格。")
    _text(row["text"], 1600, secret)
    _require(type(row["strength"]) is int and 1 <= row["strength"] <= 5, "强度可选 1 到 5 档。")
    scenes = row["scenes"]
    _require(type(scenes) is dict and scenes.keys() == {"play", "help", "comfort"})
    for value in scenes.values():
        _text(value, 240, secret, optional=True)


def _version(row, secret, factory):
    _require(type(row["version"]) is int and 0 < row["version"] <= 2**53 - 1
             and type(row["updated"]) is int and 0 <= row["updated"] <= 253402300799)
    _content(row, secret)
    _require(not factory or row["name"] == factory["name"], "内置性格只能另存为新名称。")


def _select(rows, key):
    for row in rows:
        if row["id"] == key:
            return row
    raise PanelError("找不到这份性格，请刷新后再试。", "conflict")


def _check_state(state, factory, secret):
    _require(type(state) is dict and state.keys() == {"format", "items", "active", "anchor"}
             and type(state["format"]) is int and state["format"] == 1)
    rows = state["items"]
    _require(type(rows) is list and len(rows) <= len(factory) + _MAX_CUSTOM, "最多可以自建 16 份性格。")
    ids, names = set(), {_DEFAULT, "沿用原人格"}
    for row in rows:
        _require(type(row) is dict and row.keys() == _SNAPSHOT | {"id", "builtin", "history"})
        key = row["id"]
        _require(type(key) is str and key not in ids and (key in factory or re.fullmatch(r"[0-9a-f]{24}", key))
                 and row["builtin"] is (key in factory))
        ids.add(key)
        _version(row, secret, factory.get(key))
        name = unicodedata.normalize("NFKC", row["name"]).casefold()
        _require(name not in names, "名称重复了，请换一个。")
        names.add(name)
        history = row["history"]
        _require(type(history) is list and len(history) == min(row["version"] - 1, _HISTORY))
        for offset, old in enumerate(history, 1):
            _require(type(old) is dict and old.keys() == _SNAPSHOT and old["version"] == row["version"] - offset)
            _version(old, secret, factory.get(key))
    _require(factory.keys() <= ids)
    active = state["active"]
    if active is None:
        _require(state["anchor"] == "")
    else:
        _require(type(active) is dict and active.keys() == _SNAPSHOT | {"id"}
                 and state["anchor"] in [_DEFAULT, *_BUILTINS])
        row = _select(rows, active["id"])
        _version(active, secret, factory.get(row["id"]))
        _require(active["version"] <= row["version"])
        # 已启用的老稿即使退出最近十版，仍按启用时的快照运行。
        current = [row, *row["history"]]
        for item in current:
            if item["version"] == active["version"]:
                _require(all(item[k] == active[k] for k in _SNAPSHOT))


def _read(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError
    try:
        with path.open("rb") as f:
            raw = f.read(_LIMIT + 1)
    except FileNotFoundError:
        return None
    if len(raw) > _LIMIT:
        raise OSError
    return raw


class Store:
    """只在加载与提交时读磁盘。对话保留各开关组合的渲染结果，不引用可变草稿。"""

    def __init__(self, brain):
        self.error, self.raw, self.state, self.compiled = "", None, {}, {}
        self.path = Path(brain.data_dir) / "personas.json"
        # 单独保存本账号的私聊提醒。旧版工坊对 personas.json 的键名做严格校验。
        self.hint_path = self.path.with_name("private_hint.json")
        self.hint_raw, self.continuity, self.hint_error = None, True, ""
        try:
            self.hint_raw = _read(self.hint_path)
            if self.hint_raw is not None:
                hint = json.loads(self.hint_raw.decode("utf-8-sig"), object_pairs_hook=_unique)
                _require(type(hint) is dict and hint.keys() == {"format", "enabled"}
                         and type(hint["format"]) is int and hint["format"] == 1
                         and type(hint["enabled"]) is bool)
                self.continuity = hint["enabled"]
        except (PanelError, OSError, ValueError, RecursionError):
            self.hint_error = "私聊提醒配置异常，暂按默认开启。请核对 private_hint.json 后重载。"
        try:
            book = json.loads(_BOOK.read_text("utf-8"), object_pairs_hook=_unique)
            _require(type(book) is dict and book.keys() == set(_BUILTINS))
            self.factory = {}
            for key in _BUILTINS:
                item = book[key]
                _require(type(item) is dict and item.keys() == {"name", "text", "scenes"})
                self.factory[key] = dict(item, id=key, version=1, updated=0, builtin=True, history=[], strength=3)
            initial = dict(format=1, items=list(self.factory.values()), active=None, anchor="")
            secret = _get(brain.config, _KEY)
            _check_state(initial, self.factory, secret)
            self.raw = _read(self.path)
            if self.raw is not None:
                initial = json.loads(self.raw.decode("utf-8-sig"), object_pairs_hook=_unique)
                _check_state(initial, self.factory, secret)
            self._publish(initial, self.raw)
        except (PanelError, OSError, ValueError, TypeError, RecursionError):
            self.error = _INVALID

    def _publish(self, state, raw):
        active = state["active"]
        self.compiled = {(s, f): render_persona(active, s, f) for s in (True, False)
                         for f in (True, False)} if active else {}
        self.state, self.raw = state, raw

    def current(self, level, serious, follow):
        if self.error or level != self.state["anchor"]:
            return ""
        return self.compiled.get((bool(serious), bool(follow)), "")

    def set_continuity(self, enabled):
        if self.hint_error:
            raise PanelError(self.hint_error, "unavailable")
        _require(type(enabled) is bool, "请选择开启或关闭私聊防矛盾提醒。")
        _require(enabled != self.continuity, "提醒状态未变化。")
        raw = _encoded(dict(format=1, enabled=enabled))
        try:
            if _read(self.hint_path) != self.hint_raw:
                raise PanelError("私聊提醒已在其他地方修改，请重载白饭后再试。", "conflict")
            _replace_bytes(self.hint_path, raw)
        except OSError:
            raise PanelError("无法保存私聊提醒，请检查插件数据目录。", "unavailable") from None
        self.hint_raw, self.continuity = raw, enabled

    def commit(self, state, secret):
        _check_state(state, self.factory, secret)
        raw = _encoded(state)
        _require(len(raw) <= _LIMIT, "人格资料过大，请精简后再试。")
        try:
            if _read(self.path) != self.raw:
                raise PanelError("磁盘上的人格资料已更改，请重载白饭后再试。", "conflict")
            _replace_bytes(self.path, raw)
        except OSError:
            raise PanelError("写入失败，请检查插件数据目录。未发布改动。", "unavailable") from None
        self._publish(state, raw)


def attach(brain):
    store = getattr(brain, "_persona_store", None)
    if store is None and getattr(brain, "data_dir", None) is not None:
        store = brain._persona_store = Store(brain)
    return store


def _store(brain):
    store = attach(brain)
    if not store or store.error:
        raise PanelError(store.error if store else "暂时无法读取人格资料。", "unavailable")
    return store


def choices(brain):
    store = attach(brain)
    if not store or store.error:
        return []
    return [dict(id=r["id"], name=r["name"], version=r["version"]) for r in store.state["items"]]


def _history(row, version):
    _require(type(version) is int, "请指定历史版本。")
    for old in row["history"]:
        if old["version"] == version:
            return old
    raise PanelError("该版本已不在历史中，请刷新后再试。", "conflict")


def preference(brain, level, serious, follow, profile="", *, original=False):
    """实验室只读选稿。指定版本时不改变线上性格、草稿或历史。"""
    _require(type(profile) is str and len(profile) <= 48)
    if profile:
        key, sep, version = profile.partition(":")
        row = _select(_store(brain).state["items"], key)
        if sep:
            _require(re.fullmatch(r"[1-9][0-9]{0,15}", version))
            if int(version) != row["version"]:
                row = _history(row, int(version))
        return render_persona(row, serious, follow)
    store = getattr(brain, "_persona_store", None)
    if store and not original and _LEVEL not in overrides(brain):
        current = store.current(level, serious, follow)
        if current:
            return current
    return preference_for(level, serious, follow)


def _status(brain, state):
    cfg, overlay = brain.config, overrides(brain)
    selected = overlay.get(_LEVEL, _get(cfg, _LEVEL))
    if selected not in [_DEFAULT, *_BUILTINS]:
        selected = _DEFAULT
    paused = bool(state["active"] and (_LEVEL in overlay or selected != state["anchor"]))
    return dict(paused=paused, selected=selected,
                serious=bool(overlay.get("context.serious_mode", _get(cfg, "context.serious_mode"))),
                follow=bool(overlay.get("context.follow_persona", _get(cfg, "context.follow_persona"))))


def summary(brain):
    """普通设置只展示启用状态，不带出文案与历史。"""
    store = attach(brain)
    if not store or store.error or not store.state["active"]:
        return None
    live = store.state["active"]
    return dict(id=live["id"], name=live["name"], version=live["version"],
                paused=_status(brain, store.state)["paused"])


def _view(panel, store, message=""):
    state = deepcopy(store.state)
    state.pop("format")
    return dict(**state, revision=panel._revision, writable=panel._writable(),
                continuity=store.continuity, continuity_error=store.hint_error,
                message=message, **_status(panel.brain, state))


def _kept(brain, text, key=""):
    """有按范围绑定的才提一句，免得主人以为改了全局，那几个群也会跟着变。"""
    from ..core import scope_persona
    store = scope_persona.attach(brain)
    slots = [snap for row in store.state["items"].values() for snap in row.values() if snap] if store else []
    return text if any(not key or snap["id"] == key for snap in slots) else ""


def _save(state, store, data, op):
    rows = state["items"]
    if op == "save":
        content = deepcopy({k: data[k] for k in _CONTENT})
        if data["id"] == "":
            rows.append(dict(content, id=secrets.token_hex(12), builtin=False,
                             updated=int(time.time()), version=1, history=[]))
            return "已新建草稿。点应用后才影响聊天。"
    row = _select(rows, data["id"])
    if op == "reset":
        _require(row["builtin"], "仅内置性格可恢复出厂文案。")
        content = {k: store.factory[row["id"]][k] for k in _CONTENT}
    elif op == "restore":
        old = _history(row, data["version"])
        content = {k: old[k] for k in _CONTENT}
    _require(any(row[k] != content[k] for k in _CONTENT), "文案和强度没有变化。")
    previous = {k: row[k] for k in _SNAPSHOT}
    row.update(content, updated=int(time.time()), version=row["version"] + 1,
               history=[previous, *row["history"][:_HISTORY - 1]])
    return f"已存为第 {row['version']} 版草稿。点应用后才影响聊天。"


def personas(panel, data):
    """控制器已核验管理员与请求来源。与普通设置共用版本号，所有写入均同步提交。"""
    session = data.get("session")
    if not (isinstance(session, str) and session and session.isascii()
            and secrets.compare_digest(session, panel._session)):
        raise PanelError("插件已重载，请刷新页面。", "conflict")
    store = _store(panel.brain)
    base = {"action", "session"}
    action = data.get("action")
    _require(type(action) is str and action.startswith("persona_"))
    op = action[len("persona_"):]
    if op == "get" and data.keys() == base:
        return _view(panel, store)
    _require(op in _EXTRA and data.keys() == base | {"confirm", "revision"} | _EXTRA[op]
             and data["confirm"] is True, "请核对并确认人格操作。")
    if not panel._writable():
        raise PanelError("当前配置不可写。", "unavailable")
    if data["revision"] != panel._revision:
        raise PanelError("设置已经更改，请刷新后再试。", "conflict")

    if op == "continuity":
        store.set_continuity(data["enabled"])
        panel._revision = secrets.token_urlsafe(18)
        label = "开启" if store.continuity else "关闭"
        return _view(panel, store, f"已{label}私聊防矛盾提醒，下一轮生效。")

    state = deepcopy(store.state)
    if op in {"save", "reset", "restore"}:
        message = _save(state, store, data, op)
    elif op == "disable":
        _require(state["active"], "已经在使用原有性格设置。")
        state.update(active=None, anchor="")
        message = "已停用增强文案，下轮起按原有性格设置聊天。"
    else:
        row = _select(state["items"], data["id"])
        if op == "delete":
            _require(not row["builtin"], "内置性格不能删除。")
            _require(not state["active"] or state["active"]["id"] != row["id"], "请先停用这份性格。")
            state["items"].remove(row)
            message = "已删除这份性格及其历史。" + _kept(panel.brain, "单独绑了它的群和个人继续用绑定时的那版。", row["id"])
        else:
            state["active"] = {k: row[k] for k in _SNAPSHOT | {"id"}}
            state["anchor"] = _get(panel.brain.config, _LEVEL)
            message = ("已应用。当前性格由预设接管，预设结束后恢复。"
                       if _LEVEL in overrides(panel.brain) else "已应用，下一轮聊天生效。")
            message += _kept(panel.brain, "单独绑过性格的群和个人不跟着变。")
    store.commit(state, _get(panel.owner.config, _KEY))
    panel._revision = secrets.token_urlsafe(18)
    return _view(panel, store, message)
