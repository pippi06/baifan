"""控制台和聊天共享的生效时间登记。只加载字段和类型，不复制用户值。"""

import json
from pathlib import Path

_REGISTRY = json.loads(Path(__file__).with_name("setting_registry.json").read_text(encoding="utf-8"))
_PERSONALITIES = frozenset(json.loads(Path(__file__).with_name("personality.json").read_text(encoding="utf-8"))["preferences"])


def _tone(value):
    # 非法选项一律按未选档处理；任意配置文本不能进入消息快照。
    return value if type(value) is str and value in _PERSONALITIES else None


# 即时全局项始终读运行配置，不进单轮快照、分群覆盖或限时预设。
LIVE_KEYS = frozenset(k for k, meta in _REGISTRY.items() if meta["apply"] == "live")
NEXT_KEYS = frozenset(k for k, meta in _REGISTRY.items() if meta["apply"] == "next")
_CAST = {"bool": bool, "int": int, "float": float}


def _converter(key):
    kind = _REGISTRY[key]["type"]
    if key == "context.personality":
        return _tone
    if kind == "string":
        return lambda value: value if type(value) is str else None
    return _CAST[kind]


# 路径和对应的转换函数保持相同顺序，未支持的字段类型在加载时即拒绝。
NEXT_ITEMS = tuple((tuple(k.split(".")), _converter(k)) for k in sorted(NEXT_KEYS))
NEXT_FIELDS = tuple(path for path, _ in NEXT_ITEMS)
