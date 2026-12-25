"""全局预设保存在插件数据目录。常规配置的改动仍走原有备份、校验、回滚路径。"""
from __future__ import annotations

import json
import re
import secrets
import time
import unicodedata
from copy import deepcopy
from pathlib import Path

from ..live_settings import NEXT_KEYS
from ..core import gallery as albums
from ..preset_clock import describe, resolve, valid_period
from ..settings import _unique
from . import autonomy
from .common import PanelError, redact, worker_inputs
from .configuration import (
    _FIELDS, _HELP, _KEY, _apply, _check_value, _encoded, _get, _replace_bytes, _sensitive,
)

_BOOK = json.loads(Path(__file__).resolve().parents[1].joinpath("presets.json").read_text("utf-8"))
_KEYS = frozenset(_BOOK["keys"])
_BUILTIN = _BOOK["items"]
_LIMIT = 256 * 1024
_INVALID = "预设文件异常，保留原文件并暂停预设。请核对插件数据目录下的 presets.json，修复后重载。"
_RULE = {"id", "name", "enabled", "days", "start", "end", "values"}
_ID = re.compile(r"[0-9a-f]{24}")


def _require(condition, message="请核对提交的预设内容。"):
    if not condition:
        raise PanelError(message)


def _name(text, key=""):
    _require(type(text) is str and 1 <= len(text.strip()) <= 24, "请用 1 到 24 字的名称。")
    canonical = unicodedata.normalize("NFKC", text)
    _require(not _sensitive(canonical, key)
             and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in text)
             and not re.search(r"\d{5}|://|www\.|[\x3c\x3e]|@", canonical, re.I)
             and not _sensitive(text, key) and redact(text) == text,
             "请用 1 到 24 字的名称，勿填写账号、地址、密钥或长数字。")
    return text.strip()


def _values(values, *, live=False, restore=False):
    _require(type(values) is dict and values and values.keys() <= (NEXT_KEYS & _KEYS if live else _KEYS),
             "须选择允许的行为设置。定时与临时使用仅支持下一轮生效项。")
    for key, value in values.items():
        _check_value(key, value)
        spec, ui = _FIELDS[key], _HELP[key]
        # 拒绝以任意字符串、列表或外部 JSON 替代有限选项。
        _require(spec["type"] in ("bool", "int", "float") or
                 spec["type"] == "string" and value in spec.get("options", []))
        if not restore and "min" in ui:
            _require(ui["min"] <= value <= ui["max"],
                     f"预设中「{spec['name']}」请填 {ui['min']} 到 {ui['max']}。")
    return dict(values)


def _id(value):
    _require(type(value) is str and _ID.fullmatch(value))
    return value


def _routes(row, secret=""):
    from ..modules.route.dispatch_rules import check_defaults, label
    if "routes" in row:
        check_defaults(row["routes"], lambda pid: label(pid) and not _sensitive(pid, secret))


def _links(brain):
    """只在本机选择已加载的线路。缓存随实际线路取值，不复制中转地址或能力授权。"""
    snapshot = worker_inputs.get()
    if snapshot is not None and "links" in snapshot:
        info = deepcopy(snapshot["links"])
        # 应用预设后需显示新默认线路。模型列表与策略沿用本次请求快照。
        if info and info["current"] is not None:
            router = brain.router
            saved = router._defaults(False)
            info["current"] = saved if router._visible(saved) == saved else None
        return info
    router = getattr(brain, "router", None)
    if not router or not hasattr(router, "_providers") or getattr(router, "error", False):
        return {}
    providers = router._providers()
    cache = router.owner.modules.get("cache")
    policies = getattr(cache, "policies", None)
    choices = {}
    for pid in providers:
        active = "未启用"
        if policies and cache.config.get("enabled", True):
            try:
                active = policies.profile(router.context.get_provider_by_id(pid))
            except Exception:
                # 已卸载或临时不可用的适配器不能阻断预设设置页。
                active = "待核对"
        choices[pid] = active
    saved = router._defaults(False)
    secret = _get(router.owner.config, _KEY)
    schemes = {k: v for k, v in router.state["schemes"].items()
               if not _sensitive(k, secret) and router._visible(v) == v}
    return dict(choices=choices, schemes=schemes, enabled=router.enabled,
                current=saved if router._visible(saved) == saved else None)


def _confirmed_routes(brain, routes):
    from ..modules.route.dispatch_rules import check_defaults
    links = _links(brain)
    _require(links.get("enabled") and links.get("current") is not None, "请先启用分流并核对聊天默认线路。")
    check_defaults(routes, lambda pid: type(pid) is str and pid in links["choices"])
    return links["current"]


def route_override(brain, now):
    """按相同的白饭时区取优先级最高的限时或定时聊天线路。"""
    from ..preset_clock import _clock, _windows
    store = getattr(brain, "_preset_store", None)
    if not store or store.error:
        return None
    rules, temp = store.state["rules"], store.state["temporary"]
    if not (rules or temp):
        return None
    for _, _, item in _windows(rules, temp, _clock(_offset(brain), now), 1):
        if "routes" in item:
            return item["routes"]
    return None


def _rules(rows, *, new=False, key=""):
    _require(type(rows) is list and len(rows) <= 16, "最多可保存 16 条定时规则。")
    result, seen = [], set()
    for row in rows:
        _require(isinstance(row, dict) and set(row) - {"routes"} == _RULE and type(row["enabled"]) is bool)
        _require(valid_period(row["days"], row["start"], row["end"]),
                 "请选星期并填写 HH:MM 格式的不同起止时间。")
        _routes(row, key)
        rid = secrets.token_hex(12) if new and row["id"] == "" else _id(row["id"])
        _require(rid not in seen, "同一条规则不能提交两次。")
        seen.add(rid)
        result.append(dict(row, id=rid, name=_name(row["name"], key), days=list(row["days"]),
                           values=_values(row["values"], live=True)))
    _unique_names(result)
    return result


def _unique_names(rows):
    names = {unicodedata.normalize("NFKC", r["name"].strip()) for r in rows}
    _require(len(names) == len(rows), "已有同名方案或规则，请换个名称。")


def _empty():
    return dict(format=1, items=[], rules=[], temporary=None, undo=None)


def _album_pair(value):
    # 保存稳定的本机 ID。图库移除后仍允许查看、重选和删除这份预设。
    _require(type(value) is dict and set(value) == {"primary", "fallback"} and
             all(type(x) is str and re.fullmatch(r"(?:default|a[0-9]{1,20})?", x)
                 for x in value.values()), "请核对图库。")
    _require(not value["fallback"] or value["primary"] and value["primary"] != value["fallback"],
             "备用图库需要另选一个主图库。")
    return value.copy()


def _albums(brain):
    if not getattr(brain, "stickers", None) or not getattr(brain, "db", None):
        return [], None
    with brain.db.transaction():
        return albums.choices(brain), albums.binding(brain)


def _check_album(brain, selection):
    options, current = _albums(brain)
    _require(current is not None, "请先启用图库。")
    try:
        albums.validate_binding(options, _album_pair(selection))
    except ValueError as exc:
        raise PanelError(str(exc)) from None
    return current


def _validate_state(raw, secret=""):
    _require(type(raw) is dict and raw.keys() == _empty().keys()
             and type(raw["format"]) is int and raw["format"] == 1)
    _require(type(raw["items"]) is list and len(raw["items"]) <= 24, "最多可保存 24 份自定义预设。")
    ids = set()
    for row in raw["items"]:
        _require(type(row) is dict and row.keys() - {"gallery", "routes"} == {"id", "name", "values", "builtin"}
                 and row["builtin"] is False and _id(row["id"]) not in ids)
        if "gallery" in row:
            _album_pair(row["gallery"])
        _routes(row, secret)
        ids.add(row["id"])
        _name(row["name"], secret)
        _values(row["values"])
    # 旧版用户可能已取了新版内置方案名。用稳定 ID 区分，保留其编辑权。
    _unique_names(raw["items"])
    _rules(raw["rules"], key=secret)
    temp = raw["temporary"]
    if temp is not None:
        _require(type(temp) is dict and temp.keys() - {"routes"} == {"name", "id", "until", "values"}
                 and type(temp["until"]) is int and 0 < temp["until"] <= 253402300799)
        _routes(temp, secret)
        _name(temp["name"], secret)
        _id(temp["id"])
        _values(temp["values"], live=True)
    undo = raw["undo"]
    if undo is not None:
        fields = {"name", "values", "after"}
        if type(undo) is dict and ("routes" in undo or "routes_after" in undo):
            _require("routes" in undo and "routes_after" in undo)
            _routes(undo, secret)
            _routes(dict(routes=undo["routes_after"]), secret)
            fields.update(("routes", "routes_after"))
        _require(type(undo) is dict and set(undo) in (fields, fields | {"gallery", "gallery_after"}))
        _name(undo["name"], secret)
        if "gallery" in undo:
            _album_pair(undo["gallery"])
            _album_pair(undo["gallery_after"])
        if not {"gallery", "routes"}.intersection(undo) or undo["values"] != {} or undo["after"] != {}:
            _values(undo["values"], restore=True)
            _values(undo["after"])
        _require(undo["after"].keys() == undo["values"].keys())
    return raw


def _read(path):
    if path.is_symlink() or path.exists() and (not path.is_file() or path.stat().st_size > _LIMIT):
        raise OSError
    try:
        with path.open("rb") as f:
            data = f.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise OSError
        return data
    except FileNotFoundError:
        return None


class Store:
    """加载一次，消息路径不查磁盘。面板提交时复核磁盘，避免覆盖外部修改。"""

    def __init__(self, brain):
        self.state, self.raw, self.error = _empty(), None, ""
        self.path = Path(brain.data_dir) / "presets.json"
        try:
            self.raw = _read(self.path)
            if self.raw is not None:
                self.state = _validate_state(json.loads(self.raw.decode("utf-8-sig"), object_pairs_hook=_unique),
                                             _get(brain.config, _KEY))
        except (OSError, ValueError, TypeError, RecursionError, PanelError):
            self.error = _INVALID

    def commit(self, state, panel, changes=None):
        _validate_state(state, _get(panel.owner.config, _KEY))
        new = _encoded(state)
        _require(len(new) <= _LIMIT, "预设数据过多，请精简后再试。")
        try:
            if _read(self.path) != self.raw:
                raise PanelError("磁盘上的预设已更改，请重载白饭后再试。", "conflict")
            _replace_bytes(self.path, new)
        except OSError:
            raise PanelError("预设写入失败，请检查插件数据目录。", "unavailable") from None
        # 先持久化撤销记录，再提交常规配置。撤销时仍要求与切换后的值相符。
        if changes:
            try:
                _apply(panel, changes)
            except BaseException:
                try:
                    if self.raw is None:
                        self.path.unlink(missing_ok=True)
                    else:
                        _replace_bytes(self.path, self.raw)
                except OSError:
                    self.error = _INVALID
                    raise PanelError("未能还原预设文件，请核对备份与当前配置。", "unavailable") from None
                raise
        self.state, self.raw = state, new


def attach(brain):
    store = getattr(brain, "_preset_store", None)
    if store is None and getattr(brain, "data_dir", None) is not None:
        store = brain._preset_store = Store(brain)
    return store


def _offset(brain):
    offset = getattr(brain, "tz_hours", 8)
    return offset if type(offset) is int and -12 <= offset <= 14 else 8


def overrides(brain):
    store = getattr(brain, "_preset_store", None)
    if store is None or store.error:
        return {}
    state = store.state
    if not (state["rules"] or state["temporary"]):
        return {}
    return resolve(state["rules"], state["temporary"], _offset(brain), time.time())


def _active(state, now):
    temp = state["temporary"]
    return temp if temp and temp["until"] > now else None


def summary(brain):
    now = int(time.time())
    store = getattr(brain, "_preset_store", None)
    if not store or store.error:
        return dict(now=now, temporary=None, active=[], notice=store.error if store else "")
    state = store.state
    temp = _active(state, now)
    active = describe(state["rules"], temp, _offset(brain), now)["active"]
    return dict(now=now, temporary={k: temp[k] for k in ("id", "name", "until")} if temp else None,
                active=active, notice="")


def _undo(state, cfg, brain=None):
    # 若用户手动改过某项，撤销时不拿旧值盖回去。
    undo = state["undo"]
    if undo:
        values = {k: v for k, v in undo["values"].items() if _get(cfg, k) == undo["after"][k]}
        result = dict(name=undo["name"], values=values)
        if brain and "gallery" in undo:
            try:
                if _check_album(brain, undo["gallery"]) == undo["gallery_after"]:
                    result["gallery"] = undo["gallery"]
            except PanelError:
                pass  # 已删除的图库不恢复，也不妨碍其余配置撤销。
        if brain and "routes" in undo:
            try:
                if _confirmed_routes(brain, undo["routes"]) == undo["routes_after"]:
                    result["routes"] = undo["routes"]
            except PanelError:
                pass
        if values or "gallery" in result or "routes" in result:
            return result


def _view(panel, state, message=""):
    now, offset = int(time.time()), _offset(panel.brain)
    temp = _active(state, now)
    cfg = panel.owner.config
    fields = []
    for key in _BOOK["keys"]:
        spec = _FIELDS[key]
        value = _get(cfg, key)
        try:
            _check_value(key, value)
        except PanelError:
            value = None
        fields.append(dict(key=key, name=spec["name"], type=spec["type"], ui=_HELP[key],
                           options=spec.get("options", []), default=spec["default"], value=value,
                           apply="next" if key in NEXT_KEYS else "reload"))
    choices, binding = _albums(panel.brain)
    linked = autonomy.preset_view(panel, state["undo"])
    undo = _undo(state, cfg, panel.brain)
    if undo is None and linked["undo"]:
        undo = dict(name=linked["undo_name"], values={})
    return deepcopy(dict(revision=panel._revision, writable=panel._writable(), links=_links(panel.brain), albums=choices, binding=binding,
                         now=now, tz=offset, temporary=temp, items=_BUILTIN + state["items"],
                         fields=fields, rules=state["rules"], undo=undo, behavior=linked,
                         message=message, **describe(state["rules"], temp, offset, now)))


def _lookup(items, pid):
    for item in items:
        if item["id"] == pid:
            return item
    raise PanelError("找不到这份预设，请刷新后再试。", "conflict")


_PARAMS = dict(save={"id", "name", "values"}, delete={"id"}, apply={"id"}, undo=set(),
               start={"id", "until"}, end={"id"}, rules={"rules"}, preview={"rules"})


def manage(panel, data):
    """config 分支已校验管理员身份和 session。所有变更串行复用配置版本号。"""
    store = attach(panel.brain)
    if not store or store.error:
        raise PanelError(store.error if store else "暂时无法读取预设。", "unavailable")
    op = data["action"][len("preset_"):]
    base = {"session", "action"}
    if op == "get" and data.keys() == base:
        return _view(panel, store.state)
    if op == "save" and "routes" in data:
        base.add("routes")
    if op in ("apply", "undo") and "expected_routes" in data:
        base.add("expected_routes")
    if op == "save" and "gallery" in data:
        base.add("gallery")
    if op in ("apply", "undo") and "expected_gallery" in data:
        base.add("expected_gallery")
    _require(op in _PARAMS and data.keys() == base | _PARAMS[op] | ({"revision"} if op == "preview" else {"confirm", "revision"}),
             "预设操作或提交字段不正确。")
    if panel._revision != data["revision"]:
        raise PanelError("设置或预设已变动，请刷新后重试。", "conflict")
    now, offset = int(time.time()), _offset(panel.brain)
    state, cfg = deepcopy(store.state), panel.owner.config
    state["temporary"] = _active(state, now)
    if op in ("rules", "preview"):
        rules = _rules(data["rules"], new=True, key=_get(cfg, _KEY))
        for rule in rules:
            if rule["enabled"] and "routes" in rule:
                _confirmed_routes(panel.brain, rule["routes"])
        if op == "preview":
            return dict(now=now, tz=offset, **describe(rules, state["temporary"], offset, now))
    _require(data["confirm"] is True, "请先核对并确认。")
    if not panel._writable():
        raise PanelError("当前配置不可写。", "unavailable")
    custom = state["items"]
    changes = target = prior = routes = None
    pending_link = loaded = record = None
    if op == "save":
        name = _name(data["name"], _get(cfg, _KEY))
        if data["id"] == "":
            item = dict(id=secrets.token_hex(12), builtin=False)
            custom.append(item)
        else:
            item = _lookup(custom, data["id"])
        if item.get("name") != name:
            _unique_names(_BUILTIN + [dict(name=name)])
        if "gallery" in data:
            _check_album(panel.brain, data["gallery"])
            item["gallery"] = _album_pair(data["gallery"])
        else:
            item.pop("gallery", None)
        if "routes" in data:
            _confirmed_routes(panel.brain, data["routes"])
            item["routes"] = dict(data["routes"])
        else:
            item.pop("routes", None)
        item.update(name=name, values=_values(data["values"]))
        message = "已保存预设，常规设置不变。"
    elif op == "delete":
        custom.remove(_lookup(custom, data["id"]))
        message = "已删除预设。定时规则和临时使用保留各自确认过的设置。"
    elif op in ("apply", "undo"):
        if op == "apply":
            item = _lookup(_BUILTIN + custom, data["id"])
            changes = {k: v for k, v in item["values"].items() if _get(cfg, k) != v}
            # 五个消费档位联动 2.4.0 新功能（锁定和已相同的项不改），恢复记录另存，不进 presets.json。
            linked, loaded = autonomy.preset_plan(panel, item["id"]) if item.get("builtin") else ({}, None)
            if "gallery" in item:
                target = item["gallery"]
                prior = _check_album(panel.brain, target)
            routes = item.get("routes")
            existing = _confirmed_routes(panel.brain, routes) if routes is not None else None
            _require(changes or linked or target != prior or routes != existing, "所选设置已经相同。")
            before = {k: _get(cfg, k) for k in changes}
            state["undo"] = dict(name=item["name"], values=before, after=changes)
            if routes != existing:
                _confirmed_routes(panel.brain, existing)
                state["undo"].update(routes=existing, routes_after=routes)
            if target != prior:
                state["undo"].update(gallery=prior, gallery_after=target)
            if not changes and routes == existing and target == prior:
                state["undo"] = None  # 只改了联动的新设置，撤销记录只在联动那边
            if linked:
                pending_link = (loaded, item["name"], linked)
            message = "已备份并应用。" if changes or linked or routes != existing else "已记录切换前的图库。"
            changes = {**changes, **linked}
        else:
            undo = _undo(state, cfg, panel.brain)
            linked, record, loaded = autonomy.preset_undo(panel, state["undo"])
            _require(undo or linked, "没有可撤销的切换。手动改过的项目不会被覆盖。")
            undo = undo or dict(name=record["name"], values={})
            changes = {**undo["values"], **linked}
            routes = undo.get("routes")
            if "gallery" in undo:
                target = undo["gallery"]
                prior = state["undo"]["gallery_after"]
            state["undo"] = None
            message = "已撤销切换，保留后续手动修改。"
        if routes is not None:
            current = _confirmed_routes(panel.brain, routes)
            _require(data.get("expected_routes") == current, "聊天线路已经改变，请重新核对。")
            if routes == current:
                routes = None
        else:
            _require("expected_routes" not in data, "可撤销的线路已改变，请重新核对。")
        count = len(changes.keys() & NEXT_KEYS)
        if count:
            message += f"{count} 项从下一轮生效。"
        if count != len(changes):
            message += f"{len(changes)-count} 项需重载后生效。"
        if routes is not None:
            changes = {**changes, **{"route." + k: v for k, v in routes.items()}}
            message += "聊天默认线路从下一轮切换，保留会话例外与各线路缓存策略。"
        if state["rules"] or state["temporary"]:
            message += "命中的定时或临时设置仍会优先使用。"
    elif op == "start":
        item = _lookup(_BUILTIN + custom, data["id"])
        until = data["until"]
        _require(type(until) is int and now < until <= now + 7 * 86400, "结束时间须在未来七天内。")
        subset = {k: v for k, v in item["values"].items() if k in NEXT_KEYS}
        _require(subset, "这份预设没有可从下一轮生效的选项。")
        state["temporary"] = dict(id=secrets.token_hex(12), name=item["name"], until=until, values=subset)
        if "routes" in item:
            _confirmed_routes(panel.brain, item["routes"])
            state["temporary"]["routes"] = item["routes"].copy()
        message = "下一轮起临时使用，到期自动按最新规则取值。"
    elif op == "end":
        if not state["temporary"] or state["temporary"]["id"] != data["id"]:
            raise PanelError("这次临时使用已到期或被替换，请刷新。", "conflict")
        state["temporary"] = None
        message = "已结束临时使用。下一轮按最新规则和常规设置取值。"
    else:
        state["rules"] = rules
        message = "定时规则已保存，按白饭时区从下一轮生效。"
    if pending_link is not None:
        # 先落联动的恢复记录（凭这次切换的撤销记录认领），后面任何一步失败都还原它。
        link_raw = autonomy.preset_record(panel, *pending_link, state["undo"])
        try:
            return _finish(panel, store, state, data, changes, target, prior, routes, message)
        except BaseException:
            autonomy._restore(panel.brain, link_raw)
            raise
    link = autonomy.preset_left(panel, loaded) if op == "undo" and record is not None else None
    result = _finish(panel, store, state, data, changes, target, prior, routes, message)
    if op == "undo" and loaded is not None:
        autonomy.preset_done(panel, loaded, link)
    return result


def _finish(panel, store, state, data, changes, target, prior, routes, message):
    if target is not None:
        # 仅写主备选择，绝不接收方案传来的图片、群范围或权限。
        _require(data.get("expected_gallery") == prior, "图库选择已变动，请刷新后核对。")
        with panel.brain.db.transaction():
            _require(_check_album(panel.brain, target) == prior, "图库选择已变动，请刷新后核对。")
            if target != prior:
                albums.bind(panel.brain, target)
                message += "图库已切换。"
        # 图库布局和预设共用控制器设置锁。不能在数据库写事务里同步多份文件。
        try:
            store.commit(state, panel, changes)
        except BaseException:
            if target != prior:
                with panel.brain.db.transaction():
                    if albums.binding(panel.brain) != target:
                        raise PanelError("图库已由其他操作改动，请核对当前图库。", "conflict")
                    albums.bind(panel.brain, prior)
            raise
    else:
        _require("expected_gallery" not in data, "图库选择已变动，请刷新后核对。")
        store.commit(state, panel, changes)
    if routes is not None:
        route = panel.owner.modules["route"]
        route.config = {**route.config, **routes}
        cfg = panel.brain.config
        panel.brain.config = {**cfg, "route": {**cfg.get("route", {}), **routes}}
        panel._config_pending = any(_get(panel.owner.config, k) != _get(panel.brain.config, k) for k in _FIELDS)
    panel._revision = secrets.token_urlsafe(18)
    return _view(panel, state, message)
