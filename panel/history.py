"""只记录全局设置的变更。旧值取自当时档案的脱敏备份，单项撤销也走正常保存链路。"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path

from ..local_settings import LocalSettings, _read, _write
from ..runtime import LABELS
from ..settings import MODULES, enabled
from . import configuration as config
from .common import PanelError

# 每条撤销都依赖对应的自动备份，历史条数不能多于自动备份保留份数。
_KEEP = config._KEEP
_MODULES = {"modules." + k: k for k in MODULES}
_ALL = set(_MODULES) | config._FIELDS.keys()


def _path(panel):
    cfg = panel.owner.config
    if isinstance(cfg, LocalSettings):
        return cfg.config_path.with_name("history.json")
    return Path(panel.brain.data_dir) / "setting_history.json"


def _profile(panel):
    # 不把 QQ 号、平台实例名或绝对路径写入记录，整目录冷迁移后仍能认出同一份档案。
    path = Path(panel.brain.data_dir)
    if path.parent.parent.name == "profiles":
        return hashlib.sha256(path.parent.name.encode()).hexdigest()[:32]
    return "primary"


def _read_rows(panel):
    raw = _read(_path(panel))
    if raw is None:
        return []
    if len(raw) > config._LIMIT:
        raise ValueError
    rows = json.loads(raw, object_pairs_hook=config._unique)
    if not isinstance(rows, list) or len(rows) > _KEEP:
        raise ValueError
    for row in rows:
        match = config._FILE.fullmatch(row["id"])
        if (not match or match[2] != "auto" or not re.fullmatch(r"primary|[a-f0-9]{32}", row["profile"])
                or not isinstance(row["changes"], dict) or not row["changes"].keys() <= _ALL | config._GONE):
            raise ValueError
        # 已经取消的设置撤不了，不列
        row["changes"] = {k: v for k, v in row["changes"].items() if k in _ALL}
        for key, (digest, old, new) in row["changes"].items():
            if not re.fullmatch(r"(?:[a-f0-9]{64})?", digest):
                raise ValueError
            for value in (old, new):
                if value is not None and _safe(key, value) is None:
                    raise ValueError
    return [row for row in rows if row["changes"]]


def _value(cfg, key):
    if key in _MODULES:
        return enabled(cfg, _MODULES[key])
    return config._get(cfg, key)


def _safe(key, value):
    # 仅保存和展示开关、数值和固定枚举，不保留人设、名单、线路标识、凭据或自由输入。
    if key in _MODULES:
        return value if type(value) is bool else None
    if config._inspect_value(key, value)[0] not in ("已隐藏", "未知"):
        return value
    return None


def _display(key, value):
    if value is None:
        return "已隐藏"
    if key in _MODULES:
        return "开启" if value else "关闭"
    return config._inspect_value(key, value)[0]


def _digest(value):
    return hashlib.sha256(config._encoded(value)).hexdigest()


def record(panel, before, after, backup):
    """先提交配置。记录不可写时保留原文件和自动备份，不把已成功的写入报告为失败。"""
    try:
        rows = _read_rows(panel)
        prior, current = config._snapshot(before), config._snapshot(after)
        reversible = set(_MODULES) | (prior["values"].keys() & current["values"].keys())
        changes = {}
        for key in sorted(_ALL):
            old, new = _value(before, key), _value(after, key)
            if old == new:
                continue
            if key in reversible:
                changes[key] = [_digest(new), _safe(key, old), _safe(key, new)]
            else:
                changes[key] = ["", None, None]
        if changes:
            rows.insert(0, dict(id=backup.stem, profile=_profile(panel), changes=changes))
            _write(_path(panel), config._encoded(rows[:_KEEP]))
        panel._history_warning = ""
    except Exception:
        panel._history_warning = "有变更没有记入历史。请检查设置目录权限，必要时使用变更前的配置备份。"


def _change(panel, key, item, same, prior, later):
    digest, old, new = item
    module = _MODULES.get(key)
    if module:
        label, group = LABELS[module] + "总开关", "模块"
    else:
        label = config._FIELDS[key]["name"]
        group = config._SCHEMA[key.split(".")[0]]["description"]
    reason = ""
    if not same:
        reason = "请切回原档案"
    elif not digest:
        reason = "受保护，不可撤销"
    elif key in later or _digest(_value(panel.owner.config, key)) != digest:
        reason = "后来已更改"
    elif key not in prior:
        reason = "备份已过期或不可读"
    elif not panel._writable():
        reason = "当前只读"
    return dict(key=key, group=group, name=label, before=_display(key, old), after=_display(key, new),
                timing="reload" if module else config._REGISTRY[key]["apply"], reason=reason)


def handle(panel, data):
    undo = data["action"] == "history_undo"
    if undo:
        if set(data) != {"action", "session", "id", "key", "revision", "confirm"} or data["confirm"] is not True:
            raise PanelError("请确认需要撤销的单项设置。")
        if data["revision"] != panel._revision:
            raise PanelError("设置已经变更，请刷新后重新核对。", "conflict")
    elif data["action"] != "history_list" or set(data) != {"action", "session"}:
        raise PanelError("请从设置记录中操作。")
    try:
        rows = _read_rows(panel)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise PanelError("变更记录损坏或不可读。请检查独立设置目录，配置备份仍可单独使用。", "unavailable") from None
    items, later = [], set()
    profile = _profile(panel)
    for row in rows:
        same = row["profile"] == profile
        prior = {}
        if same and (not undo or row["id"] == data["id"]):
            try:
                values, modules = config._load_backup(panel, row["id"])
                prior = {**values, **{"modules."+k: v for k, v in modules.items()}}
            except PanelError:
                pass
        fields = []
        for key, change in row["changes"].items():
            item = _change(panel, key, change, same, prior, later)
            if undo and row["id"] == data["id"] and key == data["key"]:
                if item["reason"]:
                    raise PanelError("此项不能撤销。" + item["reason"], "conflict")
                if key in _MODULES:
                    config.save_module(panel, _MODULES[key], prior[key], undo=True)
                    applied = []
                else:
                    applied = config._apply(panel, {key: prior[key]}, undo=True)
                try:  # 撤掉的这一项从那条记录里划掉，剩下的还能接着撤
                    del row["changes"][key]
                    _write(_path(panel), config._encoded([r for r in rows if r["changes"]]))
                except Exception:
                    pass
                panel._revision = secrets.token_urlsafe(18)
                result = config._result(panel, "已撤销这一项。", applied)
                return {k: result[k] for k in ("revision", "applied_keys", "message")}
            fields.append(item)
        later.update(row["changes"])
        items.append(dict(id=row["id"], ts=int(row["id"][:19])/1e9, same=same, fields=fields))
    if undo:
        raise PanelError("记录已过期，请刷新后再试。", "conflict")
    return dict(revision=panel._revision, items=items, source="当前 AstrBot 管理后台",
                warning=getattr(panel, "_history_warning", ""),
                primary=profile == "primary")
