"""白饭 1.0 的模块开关和五份旧配置的一次性导入。旧文件只读。"""

import json
import math
from pathlib import Path

from .core.route_policy import read_policy

MODULES = ("chat", "route", "cache", "paint", "fun", "qzone")
_LEGACY = MODULES[1:]
_MARK = "_baifan_import"


def enabled(config, key: str) -> bool:
    """仅返回模块总开关。分流关闭时，调用方仍要执行名单检查。"""
    if key not in MODULES:
        return False
    switches = config.get("modules", {}) if isinstance(config, dict) else {}
    return isinstance(switches, dict) and switches.get(key, True) is True


def sort_prompt(cache: dict) -> bool:
    """只控制白饭自己的规则次序。旧版未设置时仍跟随缓存开关。"""
    choice = cache.get("sort_prompt", "跟随缓存")
    return choice == "优化排序" or (choice == "跟随缓存" and cache.get("enabled", True) is True)


def _validate(spec: dict, value) -> None:
    kind = spec["type"]
    if kind == "bool":
        ok = type(value) is bool
    elif kind == "int":
        ok = type(value) is int
    elif kind == "float":
        ok = type(value) in (float, int) and math.isfinite(value)
    elif kind == "list":  # 两处群号列表，兼容旧的整数群号
        ok = isinstance(value, list) and all(type(v) in (str, int) for v in value)
    else:
        ok = kind in ("string", "text") and isinstance(value, str)
    if not ok or ("options" in spec and value not in spec["options"]):
        raise ValueError("配置类型或选项不匹配")


def _merge(items: dict, current: dict, old: dict) -> dict:
    if not isinstance(current, dict) or not isinstance(old, dict):
        raise ValueError("配置分组格式不正确")
    # 只读 schema 声明的键。不要误把其他格式的配置当作空配置。
    if old and not old.keys() & items.keys():
        raise ValueError("未找到对应配置项")
    result = {}
    for name, spec in items.items():
        if spec["type"] == "object":
            result[name] = _merge(spec["items"], current.get(name, {}), old.get(name, {}))
            continue
        default = spec["default"]
        value = current.get(name, default)
        _validate(spec, value)
        # 加载前框架已补齐缺项。首次导入只补仍为默认值的字段。
        if value == default and name in old:
            value = old[name]
            _validate(spec, value)
        result[name] = value
    return result


def _unique(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("旧配置有重复字段")
        result[key] = value
    return result


def _read_old(path: Path) -> dict:
    try:
        if path.is_symlink() or path.parent.is_symlink():
            raise OSError("旧配置不能是链接")
        if path.exists() and (not path.is_file() or path.stat().st_size > 32 * 1024**2 or path.stat().st_nlink != 1):
            raise OSError("旧配置文件异常")
        with path.open(encoding="utf-8-sig") as stream:
            return json.load(stream, object_pairs_hook=_unique)
    except FileNotFoundError:
        if path.is_symlink():  # 链接失效与全新安装不同，不能冒险放开分流
            raise
        return {}


def _exists(path: Path) -> bool:
    try:
        path.lstat()  # 损坏的链接也算有旧记录，权限错误不能当作未安装
    except FileNotFoundError:
        return False
    return True


def _restore_route(path: Path, old: dict, merged: dict) -> bool:
    """缺失的默认权限只能从可信主名单恢复，不能把框架补入的「允许」写回旧名单。"""
    fields = {"private_default": "people", "group_default": "groups"}
    if fields.keys() <= old.keys():
        return True
    primary = path.parent.parent / "plugin_data" / "astrbot_plugin_baifan_route" / "lists.json"
    if _exists(primary.with_suffix(".json.pending")):
        return False
    if not _exists(primary):
        return not _exists(primary.with_suffix(".json.bak"))
    policy = read_policy(primary)
    if policy is None:
        return False
    for field, book in fields.items():
        if field not in old and merged[field] == "允许" and not policy["defaults"][book]:
            merged[field] = "不允许"
    return True


def _section(config, key: str, old: dict) -> dict:
    items = config.schema[key]["items"]
    current = config.get(key, {})
    if key == "paint" and isinstance(current, dict) and isinstance(old, dict):
        # 旧独立插件没有新专用地址，避免把同名历史字段带进新配置。
        old = {k: v for k, v in old.items() if k != "openai"}
        # 接口地址和密钥成对迁移，避免把任一侧的密钥拼到另一侧的自定义地址。
        api = current.get("api", {})
        old_api = old.get("api", {})
        if isinstance(api, dict) and isinstance(old_api, dict):
            default_url = items["api"]["items"]["base_url"]["default"]
            url = api.get("base_url", default_url)
            if api.get("api_key") or (url != default_url and url != old_api.get("base_url")):
                old = {**old, "api": {k: v for k, v in old_api.items() if k not in ("api_key", "base_url")}}
    return _merge(items, current, old)


def paint_defaults(api) -> None:
    """3.0.1 以前画图地址和型号留空时用的是方舟，填过密钥的照原样补上。"""
    if api.get("api_key"):
        api["base_url"] = api.get("base_url") or "https://ark.cn-beijing.volces.com/api/v3"
        api["model"] = api.get("model") or "doubao-seedream-4-5-251128"


def prepare(config) -> dict[str, str]:
    """在创建模块之前调用。返回应停用的模块及可安全显示的原因，不记录文件内容。

    优先使用只读旧目录，普通字典不接触磁盘。
    每个模块独立完成，分流缺少默认权限时核对原名单。损坏的旧配置修好后重载再试。
    """
    if not isinstance(config, dict):
        return {}
    if getattr(config, "startup_error", None):
        return dict.fromkeys(MODULES, config.startup_error)
    switches = config.get("modules", {})
    errors = {
        key: "模块开关格式错误，请填写布尔值。"
        for key in MODULES
        if not isinstance(switches, dict) or type(switches.get(key, True)) is not bool
    }
    path = getattr(config, "legacy_path", None) or getattr(config, "config_path", None)
    if not path:
        return errors
    marks = config.get(_MARK, {})
    if not isinstance(marks, dict):
        errors.update({key: "导入标记异常，请检查配置后重载。" for key in _LEGACY})
        return errors
    updates = {}
    for key in _LEGACY:
        if key in errors:
            continue
        done = marks.get(key, False)
        if type(done) is not bool:
            errors[key] = "导入标记异常，请检查配置后重载。"
            continue
        try:
            old = {}
            if not done:
                reader = getattr(config, "legacy_source", None)
                old = reader(key) if callable(reader) else _read_old(
                    Path(path).with_name(f"astrbot_plugin_baifan_{key}_config.json")
                )
            merged = _section(config, key, old)
            if key == "paint" and old:
                paint_defaults(merged["api"])
            if not done:
                if key == "route" and not _restore_route(Path(path), old, merged):
                    errors[key] = "无法确认群聊或私聊的默认权限，请核对旧分流配置和名单后重载。"
                    continue
                updates[key] = merged
        except Exception:
            # JSON 异常、IO 异常可能包含路径、账号和凭据，不能用于日志或面板。
            errors[key] = "配置读取或校验失败，请检查当前配置及未导入的旧配置后重载。"
    if not updates:
        return errors
    # 所有成功项和导入标记一起落盘。
    before = {k: config[k] for k in (*updates, _MARK) if k in config}
    config.update(updates)
    config[_MARK] = {**marks, **dict.fromkeys(updates, True)}
    try:
        if config.save_config() is False:
            raise OSError("保存失败")
    except Exception:
        for key in (*updates, _MARK):
            if key in before:
                config[key] = before[key]
            else:
                config.pop(key, None)
        errors.update({key: "统一配置保存失败，已撤回本次导入，请检查写入权限后重载。" for key in updates})
    return errors
