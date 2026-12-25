"""分流名单的只读校验，供独立安装的插件在后台投递前使用。"""

import json
from pathlib import Path


def read_policy(path: Path) -> dict | None:
    """分流 0.2.1 发布的完整名单，只读主文件，不用旧备份做定时投递。"""
    def unique(pairs):
        data = {}
        for k, value in pairs:
            if k in data:
                raise ValueError("名单字段重复")
            data[k] = value
        return data

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("defaults"), dict):
        return None
    defaults = data["defaults"]
    for kind in ("people", "groups"):
        entries = data.get(kind)
        if not isinstance(entries, dict) or type(defaults.get(kind)) is not bool:
            return None
        for uid, entry in entries.items():
            if not uid or uid.strip() != uid or not isinstance(entry, dict) or "on" not in entry:
                return None
            if not isinstance(entry.get("name", ""), str):
                return None
            if entry["on"] is not None and type(entry["on"]) is not bool:
                return None
    return data


def permitted(data: dict | None, book: str, key: str) -> bool | None:
    key = str(key or "").strip()
    if data is None or book not in ("people", "groups") or not key:
        return None
    on = data[book].get(key, {}).get("on")
    return data["defaults"][book] if on is None else on


def route_allowed(path: Path, book: str, key: str) -> bool | None:
    return permitted(read_policy(path), book, key)
