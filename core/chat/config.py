"""聊天运行配置。面板保存的待生效配置和当前实例持有的配置可能不同。"""

from __future__ import annotations

from ...live_settings import NEXT_FIELDS
from .round_settings import current_settings


class ChatConfig:
    config: dict

    def resolve_config(
        self, section: str, key: str | None = None, default=None, *,
        gid: str | None = None, uid: str | None = None,
    ):
        """读取当前实例的一项设置，省略 key 时取整组。只读，保留调用方的默认值。

        可即时生效的值来自当前轮次，其余设置沿用运行配置。gid 和 uid 留给后续会话覆盖。
        不在实例上记“当前用户”，以免并发时串用。
        面板可能把 self.config 换成保存前的快照，不能缓存旧引用。
        """
        if (section, key) in NEXT_FIELDS:
            current = current_settings(self)
            if current is not None:
                return current.get(section, key, default)
        if key is None:
            # AirConfig 读取整组。仅替换登记过的本轮字段，不改变底层运行配置。
            group = self.config.get(section) or {}
            current = current_settings(self)
            if current is None or not isinstance(group, dict) or section != "air":
                return group
            merged = dict(group)
            for name, field in NEXT_FIELDS:
                if name == section:
                    value = current.get(name, field, None)
                    if value is not None:
                        merged[field] = value
                    else:
                        merged.pop(field, None)
            return merged
        try:
            group = self.config.get(section) or {}
            value = group.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def c(self, section: str, key: str, default, *, gid=None, uid=None):
        # 没有 event 参数的辅助函数也沿用本轮的群与发送人，包括延迟接话。
        if gid is None and uid is None and (section, key) in NEXT_FIELDS:
            current = current_settings(self)
            if current is not None:
                gid, uid = current.gid, current.uid
        return self.resolve_config(section, key, default, gid=gid, uid=uid)

    def ci(self, section: str, key: str, default: int, *, gid=None, uid=None) -> int:
        try:
            return int(self.c(section, key, default, gid=gid, uid=uid))
        except (TypeError, ValueError):
            return default

    def cf(self, section: str, key: str, default: float, *, gid=None, uid=None) -> float:
        try:
            return float(self.c(section, key, default, gid=gid, uid=uid))
        except (TypeError, ValueError):
            return default

    def cb(self, section: str, key: str, default: bool, *, gid=None, uid=None) -> bool:
        return bool(self.c(section, key, default, gid=gid, uid=uid))
