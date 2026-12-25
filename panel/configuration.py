"""控制台配置。先备份并核实本地写盘结果，再为后续对话发布已验证的设置。"""

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

from astrbot.api import logger

from ..core.identity import ACCOUNT_ID, QQ_NUMBER
from ..runtime import LABELS, VERSION
from ..live_settings import LIVE_KEYS, NEXT_KEYS, _REGISTRY
from ..settings import MODULES, _unique, _validate, enabled
from .common import PanelError, redact, worker_inputs
from .setting_layout import least, view as layout_view

_SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "settings_schema.json").read_text("utf-8"))
_HELP = json.loads((Path(__file__).resolve().parents[1] / "setting_help.json").read_text("utf-8"))
_KEY = "paint.api.api_key"
_URL = "paint.api.base_url"
_PAIRS = ((_URL, _KEY), ("paint.openai.base_url", "paint.openai.api_key"))
_URLS, _KEYS = (frozenset(paths) for paths in zip(*_PAIRS))
_KEEP = 10
_FILE = re.compile(r"(\d{19})-(auto|manual)-([a-f0-9]{32})")
_CLOCK = r"(?:[01]?\d|2[0-3])[:：][0-5]?\d"
_LIMIT = 2 * 1024 * 1024
# 滑块表示常用范围，管理员仍能手填超过滑块的数值。只收紧会直接放大单次处理量的参数。
_RESOURCE_LIMITS = {
    "context.transcript_lines": 1000, "context.digest_count": 100, "context.budget_tokens": 200000,
    "context.forward_lines": 2000, "context.split_max": 50,
    "context.private_merge_wait": 60, "context.group_merge_wait": 60,
    "air.question_wait": 600, "memory.batch": 2000, "memory.private_batch": 2000,
    "memory.card_limit": 200, "memory.group_limit": 200, "memory.style_limit": 100,
    "sticker.max_kb": 32 * 1024, "dream.max_subjects": 500, "dream.max_ops": 400,
    "basic.keep_days": 36500, "fun.basic.keep_days": 36500,
}
# 运行时本来就会把更小的值抬到这个下限（与 setting_help.json 的 min 一致）。
# 保存时按同一下限拒绝，避免“保存成功但实际生效值不同”；已存的越界值仍按运行时钳制处理。
_FLOORS = {
    "memory.batch": 10, "memory.private_batch": 10, "memory.max_per_person": 10, "memory.max_group": 10,
    "memory.ttl_days": 0.5, "memory.min_interval_min": 1, "context.split_max": 2,
    "dream.min_items": 3, "voice.max_len": 5, "sticker.max_kb": 64,
    "basic.keep_days": 1, "fun.basic.keep_days": 8,
}
# 这些能存下更小的值，各处读取时才抬到下限。保存时把实际按几跑告诉他，存的值不动。
_QUIET_FLOORS = {
    "context.forward_lines": 1, "memory.idle_minutes": 1, "dream.max_subjects": 1, "dream.max_ops": 1,
    "sticker.steal_min_seen": 1, "status.max_per_day": 1, "fun.rank.min_messages": 1,
}


_SINCE_304 = {"basic.name_judge", "basic.restore_judge", "basic.relearn_judge"}
_SINCE_303 = {"basic.model_judge"}
_SINCE_301 = {"basic.pronoun", "context.reply_length", "context.unasked_advice", "context.ask_back", "embed.auto"}
_GONE = {"paint.self.tz_offset", "fun.basic.tz_offset", "qzone.tz_offset"}


def _fields(items, prefix, label=""):
    for key, spec in items.items():
        if spec.get("invisible"):
            continue
        path = f"{prefix}.{key}"
        if spec["type"] == "object":
            yield from _fields(spec["items"], path, spec["description"] + " · ")
        else:
            yield path, {**spec, "name": label + spec["description"]}


_GROUPS = {
    name: dict(_fields(spec["items"], name)) for name, spec in _SCHEMA.items()
    if name != "modules" and not spec.get("invisible")
}
_FIELDS = {k: v for group in _GROUPS.values() for k, v in group.items()}
_EXCLUDE = _URLS | {k for k, spec in _FIELDS.items() if spec.get("secret")}


def _get(config, path):
    value = config
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return _FIELDS[path]["default"]
        value = value[part]
    return value


def _valid_url(value):
    if not isinstance(value, str):
        return False
    if not value:
        return True  # 空白使用画图模块原默认地址
    try:
        from ..modules.media import _url
        _url(value, admin=True)
        url = urlsplit(value)
        # _url 已经只放行 HTTPS 和固定内网 IP 的 HTTP（自己在本机搭的中转）
        return (url.scheme in ("https", "http") and bool(url.hostname) and url.port != 0
                and not re.search(r"[\\?#@\s\x00-\x1f]", value))
    except ValueError:
        return False


def _sensitive(value, key):
    if isinstance(key, tuple):
        return any(_sensitive(value, item) for item in key)
    # 也排除误贴到其他文字或列表里的凭据。
    key = key if isinstance(key, str) else ""
    values = value if isinstance(value, list) else [value]
    return any(isinstance(x, str) and ((key and key in x) or redact(x) != x) for x in values)


def _check_value(path, value):
    spec = _FIELDS[path]
    try:
        _validate(spec, value)
    except (ValueError, OverflowError):
        whole = "这一项只能填整数。" if spec["type"] == "int" and type(value) is float else ""
        raise PanelError(f"「{spec['name']}」的类型或选项不正确。{whole}") from None
    kind = spec["type"]
    if kind in ("int", "float"):
        low, high = 0, 2_147_483_647
        if path.endswith(".tz_offset"):
            low, high = -12, 14
        elif path.endswith(("_prob", "_rate", "threshold")):
            high = 1
        elif path == "dream.hour":
            high = 18
        if not low <= value <= high:
            raise PanelError(f"「{spec['name']}」须在 {low} 和 {high} 之间。")
    elif kind == "list":
        if len(value) > 2000:
            raise PanelError("列表过长，请缩短后重试。")
        for item in value:
            if path.endswith(".groups"):
                if path == "qzone.groups" and not QQ_NUMBER.fullmatch(str(item)):
                    raise PanelError("QQ 空间只支持 OneBot 数字群号。")
                if not ACCOUNT_ID.fullmatch(str(item)):
                    raise PanelError("请填写数字群号或 QQ 官方平台的 32 位群标识。")
            elif not isinstance(item, str):
                raise PanelError("请逐行填写文字。")
            if len(str(item)) > 4096 or not str(item).strip() or "\x00" in str(item):
                raise PanelError("列表中存在空行或过长的条目。")
    elif kind in ("string", "text"):
        if len(value) > (32768 if kind == "text" else 4096) or "\x00" in value:
            raise PanelError(f"请检查「{spec['name']}」的长度与内容。")
        if path.endswith(".owner_qq") and value and not QQ_NUMBER.fullmatch(value):
            raise PanelError("主人 QQ 号仅支持 OneBot 数字号。官方连接请使用 AstrBot 管理员。")
        if path in ("fun.rank.report_time", "status.signature_time") and not re.fullmatch(_CLOCK, value):
            raise PanelError("时间请按 23:30 的格式填写。")
        if path in ("air.quiet_hours", "qzone.auto_window") and (value or path == "qzone.auto_window"):
            match = re.fullmatch(rf"({_CLOCK})\s*[-~－—]\s*({_CLOCK}|24[:：]00)", value)
            if not match:
                raise PanelError("时段请按 12:00-23:00 的格式填写。")
            start, end = (tuple(map(int, re.split("[:：]", s))) for s in match.groups())
            if start == end or (path == "qzone.auto_window" and start >= end):
                raise PanelError("请核对时段的起止时间，自动发说说时段不能跨日。")
        if path == "paint.api.size" and value:
            from ..modules.paint.provider import valid_size, normalize_size
            if not valid_size(normalize_size(value)):
                raise PanelError("请填写有效画图尺寸，如 1024x1536、2K 或 auto。")
        if path == "paint.api.model" and value:
            from ..modules.paint.provider import model_name
            if not model_name(value.strip()):
                raise PanelError("请填写画图模型名，不要填写网址或凭据。")
        if path in _URLS and value.lower().rstrip("/").endswith(("/images/generations", "/images/edits")):
            raise PanelError("画图地址只填到基础路径，请去掉 /images/generations 或 /images/edits。")
        if path in _URLS and not _valid_url(value):
            raise PanelError("画图地址请用 HTTPS，不带账号、参数和片段。本机或内网的服务可以用 http 加固定 IP，比如 http://127.0.0.1:8000/v1。")
        if path in _KEYS and re.search(r"\s", value):
            raise PanelError("画图密钥不能含空格或换行。")


def _snapshot(cfg):
    values, omitted = {}, []
    key = tuple(_get(cfg, k) for k in _KEYS)
    for path in _FIELDS.keys() - _EXCLUDE:
        value = _get(cfg, path)
        try:
            _check_value(path, value)
        except PanelError:
            # 旧配置可能包含失效值，允许从管理页修正，不把无效字段写进可恢复内容。
            omitted.append(path)
            continue
        if _sensitive(value, key):
            omitted.append(path)
        else:
            values[path] = value
    return {"format": 1, "values": values, "omitted": sorted(omitted),
            "modules": {key: enabled(cfg, key) for key in MODULES}}


def _folder(panel):
    folder = Path(panel.brain.data_dir) / "config_backups"
    if folder.is_symlink():
        raise PanelError("备份目录异常，请检查插件数据目录。", "unavailable")
    return folder


def _list(panel):
    try:
        folder = _folder(panel)
        if not folder.exists():
            return []
        items = []
        for path in folder.glob("*.json"):
            m = _FILE.fullmatch(path.stem)
            if m and not path.is_symlink() and path.is_file():
                items.append({"id": path.stem, "ts": int(m[1]) / 1e9, "kind": m[2]})
        return sorted(items, key=lambda item: item["id"], reverse=True)
    except OSError:
        raise PanelError("无法读取配置备份目录。", "unavailable") from None


def _encoded(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _check_disk(config):
    try:
        raw = Path(config.config_path).read_bytes()
        disk = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
        same = _encoded(disk) == _encoded(dict(config))
    except (ValueError, OSError, TypeError, RecursionError):
        raise PanelError("无法核对配置文件，请检查文件后重载。", "unavailable") from None
    if not same:
        raise PanelError("磁盘配置已变化，请先重载白饭再操作。", "conflict")
    return raw


def _replace_bytes(target, raw):
    """同目录原子替换，临时文件仅当前用户可读。"""
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)


def _write_backup(panel, kind):
    cfg = panel.owner.config
    _check_disk(cfg)
    folder = _folder(panel)
    try:
        raw = _encoded(_snapshot(cfg))
        if len(raw) > _LIMIT:
            raise PanelError("配置过大，无法安全备份。", "unavailable")
        folder.mkdir(exist_ok=True, mode=0o700)
        checksum = hashlib.sha256(raw).hexdigest()[:32]
        target = folder / f"{time.time_ns()}-{kind}-{checksum}.json"
        _replace_bytes(target, raw)
        return target
    except OSError:
        raise PanelError("备份失败，原配置未修改。请检查目录权限。", "unavailable") from None


def _prune(panel):
    # 手动和自动分别保留，频繁修改设置不能挤掉手动还原点。
    try:
        kept = {"auto": 0, "manual": 0}
        for item in _list(panel):
            kept[item["kind"]] += 1
            if kept[item["kind"]] > _KEEP:
                (_folder(panel) / (item["id"] + ".json")).unlink(missing_ok=True)
    except (OSError, PanelError):
        pass


class _RollbackFailed(PanelError):
    """无法核实磁盘恢复，保留脱敏的自动备份。"""


def _restore_original(path, original, cfg=None):
    # 写入失败后文件可能被截断、删除或暂时无法读取。此时仍尝试原子恢复。
    try:
        if path.read_bytes() == original:
            return
    except OSError:
        pass
    try:
        if callable(getattr(cfg, "restore_bytes", None)):
            cfg.restore_bytes(original)
        else:
            _replace_bytes(path, original)
        if path.read_bytes() != original:
            raise OSError
    except Exception:
        raise _RollbackFailed("保存失败，仍按原设置运行。无法确认磁盘已恢复，请在重载前检查配置文件。",
                              "unavailable") from None


@contextmanager
def auto_backup(panel, keep=True):
    """在修改白饭配置前备份，调用方在失败时负责恢复内存并抛出异常。
    keep=False 是撤销某一项：改回去的值本来就在原来那份备份里，这份用完就删，不占保留的份数。"""
    path = _write_backup(panel, "auto")
    try:
        yield path
    except _RollbackFailed:
        _prune(panel)
        raise
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    else:
        if keep:
            _prune(panel)
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _commit(panel, candidate, applied, undo=False):
    """细项、恢复、模块开关共用。控制器串行调度，写盘成功后再发布。"""
    from ..local_settings import LocalSettings, SettingsConflict

    cfg = panel.owner.config
    brain = panel.brain
    running = brain.config
    before = dict(cfg)
    # 仅从正在运行的分组开始构造新值。不能把同组中待重载的设置一起发布。
    updated = dict(running)
    for path in applied:
        group, key = path.split(".")
        if updated.get(group) is running.get(group):
            updated[group] = dict(running.get(group) or {})
        updated[group][key] = deepcopy(_get(candidate, path))
    expected = _encoded(candidate)
    with auto_backup(panel, keep=not undo) as backup:
        # 备份期间若有其他写入，拒绝覆盖。原文件只暂存在内存，含密钥、BOM 和缩进。
        original = _check_disk(cfg)
        path = Path(cfg.config_path)
        if running is cfg:
            brain.config = before
        try:
            if isinstance(cfg, LocalSettings):
                saved = cfg.save_config(replace_config=candidate)
            else:
                cfg.update(candidate)
                saved = cfg.save_config()
            if saved is False or _encoded(dict(cfg)) != expected:
                raise OSError
            _check_disk(cfg)
        except Exception as exc:
            # 新旧键集一致，单次替换对应分组，避免读者在间隙读到空配置。
            cfg.update(before)
            brain.config = running
            # 核对之后、写盘之前或写盘之后，设置可能又被别处改过。那份不是本次写的，只提示重载，绝不回滚覆盖。
            if not isinstance(cfg, LocalSettings):
                _restore_original(path, original, cfg)
            else:
                try:
                    foreign = cfg.settle(original, candidate, untouched=isinstance(exc, SettingsConflict))
                except Exception:
                    raise _RollbackFailed("保存失败，仍按原设置运行。无法确认磁盘已恢复，请在重载前检查配置文件。",
                                          "unavailable") from None
                if foreign:
                    raise PanelError("磁盘配置已变化，本次没有保存。请先重载白饭再操作。", "conflict") from None
            raise PanelError("保存失败，原设置未改动。请检查写入权限。", "unavailable") from None
        # 只在写盘并核验成功后才使在途任务失效。关闭又立刻开启也不会复用旧的模型结果。
        changed = LIVE_KEYS.intersection(applied)
        if changed:
            epochs = dict(getattr(brain, "_life_epochs", {}))
            for key in changed:
                epochs[key] = epochs.get(key, 0) + 1
            brain._life_epochs = epochs
            if "life.enabled" in changed:
                brain._life_sleeping = False
        brain.config = updated
    if not undo:  # 撤销不另记一条，不然撤几项就把原来那条挤掉了
        from .history import record
        record(panel, before, candidate, backup)
    panel._config_pending = any(_get(cfg, k) != _get(updated, k) for k in _FIELDS)


def save_module(panel, key, requested, undo=False):
    cfg = panel.owner.config
    candidate = deepcopy(dict(cfg))
    candidate.setdefault("modules", {})[key] = requested
    _commit(panel, candidate, (), undo)


def _load_backup(panel, backup_id):
    m = _FILE.fullmatch(backup_id) if isinstance(backup_id, str) else None
    if not m:
        raise PanelError("请选择有效的本地备份。")
    path = _folder(panel) / (backup_id + ".json")
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
            raise ValueError
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest()[:32] != m[3]:
            raise ValueError
        body = json.loads(raw, object_pairs_hook=_unique)
        if (not isinstance(body, dict) or set(body) != {"format", "values", "modules", "omitted"}
                or type(body["format"]) is not int or body["format"] != 1):
            raise ValueError
        values, modules, omitted = body["values"], body["modules"], body["omitted"]
        # 1.4.0 及更早无三个新开关。1.3.1 及更早无性格档位，1.2.0 及更早还缺缓存排序。
        # 只放行完整的历史字段集。旧备份里没有的设置保留当前值。
        # 3.0.1 把四处时区并成一处，新加了几项。旧备份里那三处时区不再使用。
        if not isinstance(values, dict) or not isinstance(omitted, list):
            raise ValueError
        values = {k: v for k, v in values.items() if k not in _GONE}
        omitted = [k for k in omitted if k not in _GONE]
        fields = _FIELDS.keys() - _EXCLUDE
        v303 = fields - _SINCE_304
        v302 = v303 - _SINCE_303
        v300 = v302 - _SINCE_301
        v281 = v300 - {"paint.api.protocol"}
        # 2.4.0 一次加了四组和另外几项（behavior._SPEC 登记的就是这些），再往前的备份里都没有。
        from ..core.behavior import _SPEC
        v232 = v281 - {".".join(k) for k in _SPEC}
        b1 = v232 - {"context.search_level", "context.search_cache"}
        v220 = b1 - {"context.budget_tokens", "context.thinking"}
        prior = v220 - {"context.serious_mode", "context.follow_persona", "air.called_only"}
        known = (fields, v303, v302, v300, v281, v232, b1, v220, prior, prior - {"context.personality"},
                 prior - {"context.personality", "cache.sort_prompt"})
        if (not isinstance(values, dict) or not isinstance(omitted, list)
                or not all(type(k) is str for k in omitted) or len(set(omitted)) != len(omitted)
                or set(values) & set(omitted)
                or (set(values) | set(omitted)) not in known
                or not isinstance(modules, dict) or set(modules) != set(MODULES)
                or not all(type(x) is bool for x in modules.values())):
            raise ValueError
        if values.get("basic.model_judge") is False and "basic.name_judge" not in values and "basic.name_judge" not in omitted:
            values["basic.name_judge"] = False   # 3.0.3 的备份里一个开关管两件事：关着的，叫名那一件也照旧按规则
        return values, modules
    except (OSError, ValueError, TypeError, RecursionError):
        raise PanelError("备份不存在、已损坏或与当前版本不兼容。", "unavailable") from None


def _apply(panel, changes, modules=None, *, typed=False, undo=False):
    """typed=True 表示这批值是控制台里刚填的，按下限检查。恢复备份、撤销、切预设带回的是
    以前存过的值，低于下限的也原样接受（运行时本来就按下限处理）。"""
    cfg = panel.owner.config
    if not isinstance(changes, dict) or not changes or changes.keys() - _FIELDS.keys():
        raise PanelError("请只提交已修改的配置字段。")
    # 校验整批数据之后再替换顶层分组，运行中的子模块继续持有原分组。
    next_cfg = deepcopy(dict(cfg))
    for path, value in changes.items():
        _check_value(path, value)
        if path in _RESOURCE_LIMITS and value > _RESOURCE_LIMITS[path]:
            raise PanelError(f"「{_FIELDS[path]['name']}」不能超过 {_RESOURCE_LIMITS[path]}。")
        if typed and path in _FLOORS and value < _FLOORS[path] and value != _get(cfg, path):
            raise PanelError(f"「{_FIELDS[path]['name']}」不能低于 {_FLOORS[path]}，更小的值运行时也会按 {_FLOORS[path]} 处理。")
        parent = next_cfg
        *parts, leaf = path.split(".")
        for part in parts:
            parent = parent.setdefault(part, {})
        parent[leaf] = deepcopy(value)
    if modules is not None:
        next_cfg["modules"] = {k: modules[k] for k in MODULES}
    for address, secret in _PAIRS:
        old_key, new_key = (_get(c, secret) for c in (cfg, next_cfg))
        # 原来地址空着的是头一回填，不算更换
        if _get(cfg, address) and _get(cfg, address) != _get(next_cfg, address) and old_key and new_key == old_key:
            raise PanelError("换画图地址时，为安全起见要把密钥重新填一次，和地址一起保存；不想用旧密钥就先清空它。")
        if secret in changes and new_key and not _valid_url(_get(next_cfg, address)):
            raise PanelError("请先设置安全的画图接口地址。")
        if address != _URL and (address in changes or secret in changes):
            if bool(_get(next_cfg, address)) != bool(new_key):
                raise PanelError("OpenAI 专用地址和密钥需一起填写，或同时清空以沿用通用接口。")
    keys = tuple(_get(c, k) for c in (cfg, next_cfg) for k in _KEYS)
    for path, value in changes.items():
        if path not in _KEYS and _sensitive(value, keys):
            raise PanelError("请勿在普通字段中填写凭据。")
    if next_cfg == cfg:
        raise PanelError("当前设置已经相同，无需重复保存。", "conflict")
    try:
        if len(_encoded(next_cfg)) > _LIMIT:
            raise PanelError("配置内容过长。")
    except (TypeError, UnicodeError, ValueError):
        raise PanelError("配置内容无法保存，请核对输入。") from None

    applied = [k for k in _FIELDS if (k in NEXT_KEYS or k in LIVE_KEYS) and k in changes
               and _get(panel.brain.config, k) != _get(next_cfg, k)]
    _commit(panel, next_cfg, applied, undo)
    return applied


def _provider_ids(context, getter, secret):
    """只列已加载提供商的 ID。既不查询模型，也不将提供商配置交给页面。"""
    snapshot = worker_inputs.get()
    if snapshot is not None and getter in snapshot:
        return [pid for pid in snapshot[getter] if not _sensitive(pid, secret)]
    ids = []
    try:
        providers = getattr(context, getter)()
        for provider in providers:
            try:
                value = provider.provider_config.get("id")
                if (isinstance(value, str) and value.strip() and len(value) <= 180
                        and not re.search(r"[\x00-\x1f@?&#=]|://", value)
                        and not _sensitive(value, secret) and value not in ids):
                    ids.append(value)
            except Exception:
                continue
            if len(ids) >= 128:
                break
    except Exception:
        return []
    return ids


def _taken_over(panel, changes):
    """这几项在专门的页面存过以后就不看设置页了，保存时说清楚，免得以为改了就算。"""
    from ..core import gallery
    out, owner = [], panel.owner
    try:
        if "sticker.categories" in changes and panel.brain.db.kv_get(gallery._LAYOUT):
            out.append("表情包类别现在以「表情图库」页为准，请到那里改。")
    except Exception as exc:
        logger.warning("[白饭] 未能核对表情图库设置，类型 %s", type(exc).__name__)
    try:
        wardrobe = getattr(getattr(owner.modules.get("paint"), "studio", None), "wardrobe", None)
        face = [name for key, name in (("look", "外貌"), ("style", "生活照风格")) if "paint.self." + key in changes]
        if face and wardrobe is not None:
            data = wardrobe._load()[0]
            face = [n for n in face if data["look" if n == "外貌" else "style"] is not None]
            if face:
                out.append("、".join(face) + "现在以「画图工作室 → 专属形象」为准，请到那里改。")
        zone = getattr(owner.modules.get("qzone"), "studio", None)
        if "qzone.auto_post" in changes and zone is not None and zone.managed:
            out.append("要不要自动发说说，现在以「QQ 空间」页的发布方式为准，请到那里改。")
    except Exception as exc:
        logger.warning("[白饭] 未能核对形象或空间设置，类型 %s", type(exc).__name__)
    if changes.keys() & {"fun.gacha.pity", "fun.gacha.pool"}:
        rules = getattr(owner.modules.get("fun"), "group_rules", {})
        if count := sum("cards" in r for r in rules.values()):
            out.append(f"有 {count} 个群单独存过娱乐规则，这些群的卡池和保底仍以「娱乐」页为准，这里只管其余的群。")
    return "".join(out)


def _effective(panel, changes):
    """填得太小（多半是填 0 想关掉）或太大时，运行时会收进范围。把实际按几跑说出来。"""
    from ..core.behavior import _RANGES
    out = []
    for path, value in changes.items():
        if type(value) not in (int, float):
            continue
        low, high = _RANGES.get(tuple(path.split(".", 1)), (_QUIET_FLOORS.get(path), None))
        real = low if low is not None and value < low else high if high is not None and value > high else value
        if real != value:
            unit = _HELP[path].get("unit", "")
            out.append(f"「{_FIELDS[path]['name']}」填了 {value}，实际按 {real} {unit}跑"
                       + ("，填 0 不是关闭。" if value == 0 else "。"))
    if len(out) > 4:
        out[4:] = [f"另有 {len(out) - 4} 项也按最小或最大值跑。"]
    # 画图还有一道总请求数的闸，在画图工作室里。只调张数、没调那边，到那个数照样停。
    if "paint.limit.per_day" in changes:
        book = getattr(getattr(panel.owner.modules.get("paint"), "studio", None), "book", None)
        try:
            cap = book.settings()["max_requests"] if book is not None else None
        except Exception as exc:
            logger.warning("[白饭] 未能核对画图请求上限，类型 %s", type(exc).__name__)
            cap = None
        if cap is not None and changes["paint.limit.per_day"] > cap:
            out.append(f"画图另有「每日请求上限」，现在是 {cap} 次，到了谁都不能再画。"
                       "要画更多，请到「画图工作室 → 调整画图额度」一起调大。")
    # 主动程度再高也不超过每天次数。这个数默认是 2，只调程度的话看不出变化。
    if changes.keys() & {"reach.level", "reach.daily_max"}:
        cfg = panel.owner.config
        level, most = str(_get(cfg, "reach.level") or ""), _get(cfg, "reach.daily_max")
        top = {"主动": 4, "黏人": 8}.get(level, 0)
        if type(most) is int and 0 < most < top:
            out.append(f"「{level}」最多能到每人每天 {top} 次，现在被「每人每天最多主动找几次」限制在 {most} 次，想多一点就把它调大。")
    return "".join(out)


def _result(panel, message, applied=None):
    cfg = panel.owner.config
    key = tuple(_get(cfg, k) for k in _KEYS)
    pending_keys = [k for k in _FIELDS if _get(cfg, k) != _get(panel.brain.config, k)]
    pending_modules = [k for k in MODULES if enabled(cfg, k) != panel.owner._running.get(k, True)]
    if applied is not None:
        immediate = len(LIVE_KEYS.intersection(applied))
        if immediate:
            message += f"{immediate} 项已立即生效。"
        if len(applied) > immediate:
            message += f"{len(applied) - immediate} 项从下一轮生效。"
        waiting = []
        if pending_keys:
            waiting.append(f"{len(pending_keys)} 项设置")
        if pending_modules:
            waiting.append(f"{len(pending_modules)} 个模块开关")
        if waiting:
            message += "、".join(waiting) + "待重载白饭后生效。"
        elif not applied:
            message += "已与当前运行设置一致，无需重载。"
    groups = []
    for group, specs in _GROUPS.items():
        fields = []
        for path, spec in specs.items():
            value = _get(cfg, path)
            try:
                _check_value(path, value)
                hidden = bool(spec.get("secret")) or _sensitive(value, key)
            except PanelError:
                hidden = True
            fields.append(dict(key=path, name=spec["name"], type=spec["type"], hint=spec.get("hint", ""),
                               options=spec.get("options", []), value="" if hidden else deepcopy(value),
                               default=deepcopy(spec["default"]), secret=bool(spec.get("secret")),
                               tier=_REGISTRY[path]["tier"], cache=_REGISTRY[path]["cache"],
                               ui=dict(_HELP[path]), least=least(path),
                               configured=bool(value), masked=hidden, pending=path in pending_keys,
                               apply=_REGISTRY[path]["apply"]))
        groups.append(dict(id=group, name=_SCHEMA[group]["description"],
                           module=group if group in MODULES else "chat", fields=fields))
    try:
        backups = _list(panel)[:2 * _KEEP]
    except PanelError:
        if not message:
            raise
        # 写入已经成功。不要因列目录失败把已生效的设置报告成失败。
        backups = []
        message += "备份列表暂时不可读，请稍后刷新。"
    return dict(revision=panel._revision, writable=panel._writable(),
                pending=bool(pending_keys or pending_modules), groups=groups, applied_keys=applied or [],
                pending_keys=pending_keys, pending_modules=pending_modules,
                providers=dict(chat=_provider_ids(panel.context, "get_all_providers", key),
                               embed=_provider_ids(panel.context, "get_all_embedding_providers", key)),
                apply_counts={
                    'live': sum(1 for r in _REGISTRY.values() if r['apply'] == 'live'),
                    'next': sum(1 for r in _REGISTRY.values() if r['apply'] == 'next'),
                    'reload': sum(1 for r in _REGISTRY.values() if r['apply'] == 'reload'),
                },
                layout=layout_view(panel), backups=backups, message=message)


def _inspect_value(path, value):
    """只读视图仅允许数值、开关、枚举。绝不回传自由文本、地址、凭据或列表。"""
    spec = _FIELDS[path]
    if path in _EXCLUDE or not (spec["type"] in {"bool", "int", "float"} or spec.get("options")):
        return "已隐藏", "已隐藏"
    try:
        _check_value(path, value)
    except PanelError:
        return "未知", "未知"
    source = "默认值" if value == spec["default"] else "自定义"
    if type(value) is bool:
        return ("开启" if value else "关闭"), source
    unit = _HELP[path].get("unit")
    return str(value) + (f" {unit}" if unit else ""), source


def _inspect(panel):
    """只读快照不生成备份，不读取聊天记录，不携带保存所需的会话或版本令牌。"""
    current, saved = panel.brain.config, panel.owner.config
    from .presets import overrides
    overlay = overrides(panel.brain)
    modules, groups = [], []
    for key in MODULES:
        live = panel.owner._running.get(key)
        target = enabled(saved, key)
        modules.append(dict(id=key, name=LABELS[key], pending=live != target,
                            current=("开启" if live else "关闭") if type(live) is bool else "未知",
                            saved="开启" if target else "关闭"))
    for group, specs in _GROUPS.items():
        fields = []
        for path, spec in specs.items():
            running, target = _get(current, path), _get(saved, path)
            text, source = _inspect_value(path, running)
            if path in overlay:
                text, source = _inspect_value(path, overlay[path])[0], "预设覆盖"
            fields.append(dict(key=path, name=spec["name"], current=text, source=source,
                               saved=_inspect_value(path, target)[0], pending=running != target))
        groups.append(dict(id=group, name=_SCHEMA[group]["description"],
                           module=group if group in MODULES else "chat", fields=fields))
    return dict(version=VERSION, groups=groups, modules=modules)


def configuration(panel, data):
    """管理员身份由控制器核验。串行同步操作，与模块开关使用同一个版本号。"""
    session = data.get("session")
    if (not isinstance(session, str) or not session or not session.isascii()
            or not secrets.compare_digest(session, panel._session)):
        raise PanelError("插件已重载，请刷新页面。", "conflict")
    action = data.get("action")
    if isinstance(action, str) and action.startswith("history_"):
        from .history import handle
        return handle(panel, data)
    if isinstance(action, str) and action.startswith("preset_"):
        from .presets import manage
        return manage(panel, data)
    if isinstance(action, str) and action.startswith("behavior_"):
        from .autonomy import manage
        return manage(panel, data)
    if action == "get" and set(data) == {"action", "session"}:
        return _result(panel, "")
    if action == "inspect" and set(data) == {"action", "session"}:
        return _inspect(panel)
    extra = {"save": {"changes"}, "backup": set(), "restore": {"id"}}
    if (not isinstance(action, str) or action not in extra or data.get("confirm") is not True
            or set(data) != {"action", "session", "revision", "confirm"} | extra[action]):
        raise PanelError("请确认配置操作。")
    if not panel._writable():
        raise PanelError("当前配置不可写。", "unavailable")
    if data["revision"] != panel._revision:
        raise PanelError("设置已经更改，请刷新后重试。", "conflict")
    applied = None
    if action == "backup":
        _write_backup(panel, "manual")
        _prune(panel)
        message = "已创建本地配置备份，不含历史数据、画图地址和密钥。"
    elif action == "restore":
        changes, modules = _load_backup(panel, data["id"])
        applied = _apply(panel, changes, modules)
        message = "配置已恢复，保留当前画图接口与密钥。" + (
            "提示词排序保持当前选择。" if "cache.sort_prompt" not in changes else "")
        if "decision.mode" not in changes:
            message += "备份之后新增的设置保留当前值。"
        if "context.serious_mode" not in changes:
            message += "分清场合、忠于人设和仅被呼叫时回复保留当前值。"
        if "context.personality" not in changes:
            message += "性格档位保持当前选择。"
    else:
        applied = _apply(panel, data["changes"], typed=True)
        message = "已保存。" + _effective(panel, data["changes"]) + _taken_over(panel, data["changes"])
    panel._revision = secrets.token_urlsafe(18)
    return _result(panel, message, applied)
