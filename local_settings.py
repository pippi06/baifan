"""白饭独立配置。私有目录不在全档案扫描的六个根下。首次导入只读旧宿主配置。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
from copy import deepcopy
from pathlib import Path

from .settings import MODULES, _merge, _unique, paint_defaults

ROOT = "astrbot_plugin_baifan"
DIRECTORY = ROOT + "_settings"
_LOCK = threading.RLock()
_MAX_BYTES = 32 * 1024 * 1024


def _load(raw):
    doc = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    if type(doc) is not dict:
        raise ValueError("设置内容格式错误")
    return doc


_SCHEMA = _load(Path(__file__).with_name("settings_schema.json").read_bytes())


def _encode(doc):
    raw = json.dumps(doc, sort_keys=True, ensure_ascii=False, allow_nan=False,
                     separators=(",", ":")).encode()
    if len(raw) > _MAX_BYTES:
        raise ValueError("配置文件过大")
    return raw


class SettingsConflict(OSError):
    """写盘之前就发现设置已被别处改过。这时什么都没写，磁盘上的内容属于别人，不能拿快照去盖。"""


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _read(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
        raise OSError("不接受链接、特殊文件或超大配置")
    return path.read_bytes()


def _flush(dir_path):
    # 有的文件系统不允许对目录执行 fsync，此时仍保留原子替换和文件自身的 fsync。
    if hasattr(os, "O_DIRECTORY"):
        try:
            fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass


def _write(path, raw, *, expect=None):
    if path.is_symlink():
        raise OSError("配置路径不支持链接")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fp:
        tmp = Path(fp.name)
        try:
            fp.write(raw)
            fp.flush()
            os.fsync(fp.fileno())
            fp.close()
            # 落盘要一点时间，换上去之前再核对一次，尽量不盖掉这期间别处写的内容。
            if expect is not None and _read(path) != expect:
                raise SettingsConflict("配置已变化，请重新加载")
            os.replace(tmp, path)
            _flush(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def _complete(doc):
    """迁移时只填缺省键。未知字段保留在原件和逐字节快照，绝不作为白饭参数应用。"""
    if doc and not doc.keys() & _SCHEMA.keys():
        raise ValueError("未找到白饭配置项")
    return _merge(_SCHEMA, doc, {})


def _mirror(doc):
    return _encode({"format": 1, "data": doc, "checksum": _hash(_encode(doc))})


# 已发布的完整结构。只允许已知的旧结构迁移，不能把权限字段丢失当成正常升级。
_KNOWN_LAYOUTS = frozenset({
    "67738810006c493dfa95c34111ca8b08eceed84d283b5809b96c70aad7708ecd",  # 2.1.0 至 2.2.0（160 项）
    "dd93470fcad2f04ade5f9ac433a9d21f432c2d4015cdae975a1aed7f45c5388a",  # 2.3.0 B、B1（162 项）
    "3cf1af7bff038f4886ecbd8a7edcffc291811ecf61bee72beeaf28d44c664d1e",  # 2.3.0 C 至 2.3.2（164 项）
    "d509c0dfbe8ce59bb6c10395f0ce8e0f99261b0fc49e4b17e44e490b2205172a",  # 2.4.0 至 2.8.1（206 项）
    "17c4bb21d77b607708172e041850dce5768d454327d34502aa900c775dce795e",  # 2.8.2（209 项）
    "5fc6946f09253e3783b8b97f483db07585ed162ed9d9c69191a3d125ae649231",  # 3.0.1、3.0.2（211 项）
    "b55e7a0f63bff59ba1bfa38159389d35629699b0d8da4a483ebeb89d5a3ec6cf",  # 3.0.3（212 项）
})


def _layout(doc):
    return {key: _layout(val) if type(val) is dict else None for key, val in doc.items()}


def _verified(raw, *, migrate=False):
    copy = _load(raw)
    doc = copy["data"]
    if copy["format"] != 1 or type(doc) is not dict or copy["checksum"] != _hash(_encode(doc)):
        raise ValueError("无法核对上次提交记录")
    updated = _complete(doc)
    if _encode(updated) == _encode(doc):
        return doc
    if not migrate or _hash(_encode(_layout(doc))) not in _KNOWN_LAYOUTS:
        raise ValueError("无法识别的设置结构，已保留原始文件")
    return _settle(doc, updated)


def _settle(old, new):
    """以前写死或留空时另有默认的几处，升级时照当时的样子写进设置，用起来不变。"""
    if "pronoun" not in old.get("basic", {}):  # 3.0.1 以前画图地址留空用的是方舟
        paint_defaults(new["paint"]["api"])
    if "ask_back" not in old.get("context", {}):
        new["context"].update(unasked_advice="不主动给", ask_back="少问")
    embed = new["embed"]
    if "auto" not in old.get("embed", {}) and (embed["threshold"], embed["self_threshold"]) != (0.53, 0.6):
        embed["auto"] = False  # 自己调过门槛的，继续用调好的数
    basic = old.get("basic", {})
    if "name_judge" not in basic and basic.get("model_judge") is False:
        new["basic"]["name_judge"] = False  # 3.0.3 里一个开关管两件事：关着的，叫名那一件升级后也照旧按规则
    return new


def _sound(raw):
    if raw is None:
        return False
    try:
        _verified(raw)
        return True
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


def _legacy(home, name):
    return home / (name + "_config.json")


def _first(home, legacy):
    """整个目录一起发布，启动中断不留下半份迁移或空标记。"""
    if legacy.is_symlink():
        raise OSError("旧配置目录异常")
    with tempfile.TemporaryDirectory(dir=home.parent) as tmp:
        stage = Path(tmp) / "new"
        stage.mkdir(mode=0o700)
        originals = stage / "before-2.0"
        originals.mkdir(mode=0o700)
        primary = _legacy(legacy, ROOT)
        old = _read(primary)
        if old is not None:
            _write(originals / primary.name, old)
        source_doc = _load(old) if old is not None else {}
        data = _complete(source_doc)
        # 1.x 主插件的默认值是开启。只有迁移旧设置且未显式指定时延续旧行为。
        if old is not None and "private_in_group" not in source_doc.get("memory", {}):
            data["memory"]["private_in_group"] = True
        if old is not None:
            data = _settle(source_doc, data)
        for key in MODULES[1:]:
            # 旧五插件未迁移时才读取对应的文件。单模块损坏由 settings.prepare
            # 单独拦截，不能因此影响已整合并停用旧文件的档案。
            if data["_baifan_import"][key]:
                continue
            source = _legacy(legacy, ROOT + "_" + key)
            try:
                previous = _read(source)
            except OSError:
                continue
            if previous is not None:
                _write(originals / source.name, previous)
        _write(stage / "config.json", _encode(data))
        _write(stage / "recovery.json", _mirror(data))
        os.rename(stage, home)
        _flush(home.parent)


class LocalSettings(dict):
    """保持原有读写协议。recovery.json 是校验及崩溃恢复副本，不是另一个编辑入口。"""

    def __init__(self, home, legacy):
        self.config_path = home / "config.json"
        self.legacy_path = _legacy(legacy, ROOT)
        self.recovery_path = home / "recovery.json"
        self.schema = deepcopy(_SCHEMA)
        self.recovered = False
        mirror = _read(self.recovery_path)
        if not mirror:
            raise ValueError("缺少上次提交记录")
        data = _verified(mirror, migrate=True)
        main = _read(self.config_path)
        committed = _encode(_load(mirror)["data"])
        self.migrated = _encode(data) != committed
        if self.migrated:
            # 留下原始带校验的副本，更新提交点最后写入。中断后仍用旧副本重新迁移。
            _write(home / ("before-schema-" + _hash(mirror)[:20] + ".json"), mirror)
            if main is not None and main not in (committed, _encode(data)):
                _write(home / f"interrupted-{time.time_ns()}.json", main)
            _write(self.config_path, _encode(data))
            try:
                _write(self.recovery_path, _mirror(data))
            except BaseException:
                _write(self.config_path, committed)
                raise
        elif main != _encode(data):
            # 文件丢失、截断或写至一半断电，只能使用最后一份提交，绝不回填旧版或出厂权限。
            if main is not None:
                _write(home / f"interrupted-{time.time_ns()}.json", main)
            _write(self.config_path, _encode(data))
            self.recovered = True
        super().__init__(data)
        self._digest = _hash(_encode(data))

    def legacy_source(self, key):
        """只在迁移标记未完成时使用。中断后原件被移走仍从快照恢复，修复后的新内容也先保留。"""
        if key not in MODULES[1:]:
            raise ValueError
        source = _legacy(self.legacy_path.parent, ROOT + "_" + key)
        captured = self.config_path.parent / "before-2.0" / source.name
        if source.parent.is_symlink() or captured.parent.is_symlink():
            raise OSError("迁移目录不支持链接")
        previous = _read(captured)
        raw = _read(source)
        if raw is None:
            raw = previous
        if raw is None:
            return {}
        if previous != raw:
            if previous is not None:
                captured = captured.with_name(f"{source.stem}-retry-{_hash(raw)[:16]}.json")
            _write(captured, raw)
        return _load(raw)

    def save_config(self, replace_config=None, *, indent=2):
        with _LOCK:
            data = dict(self)
            if replace_config is not None:
                data.update(replace_config)
            raw = _encode(data)
            if raw != _encode(_complete(data)):
                raise ValueError("配置项不完整")
            prior = _read(self.config_path)
            previous = _read(self.recovery_path)
            if (prior is None or previous is None or _hash(prior) != self._digest or
                    _encode(_verified(previous)) != prior):
                raise SettingsConflict("配置已变化，请重新加载")
            if prior != raw:
                mirror = _mirror(data)
                _write(self.config_path, raw, expect=prior)
                try:
                    _write(self.recovery_path, mirror)
                except BaseException:
                    if _read(self.config_path) == raw:  # 这中间又被别处改过就不动它
                        _write(self.config_path, prior)
                    raise
                self._digest = _hash(raw)
            if replace_config is not None:
                self.update(replace_config)
            return True

    async def save_config_async(self, replace_config=None, *, indent=2):
        return await asyncio.to_thread(self.save_config, replace_config, indent=indent)

    def settle(self, original, candidate, *, untouched=False):
        """保存没成功时收拾磁盘，让主文件、提交副本和重载后的结果是同一份。返回是否遇到了别处的修改。

        先看磁盘上的内容是谁写的：原来那份、本次写到一半的、写坏的，都恢复成 original；
        别处写的完整设置原样保留，它没更新副本时替它补上，否则重载会把它当成写坏的文件换掉。
        untouched 表示本次还没动过磁盘：认不出的内容属于别人，和本次要存的一模一样的那份也是别人存的，都不去改。"""
        with _LOCK:
            before = _mirror(_load(original))
            ours = (before,) if untouched else (before, _mirror(candidate))
            raw, copy = _read(self.config_path), _read(self.recovery_path)
            doc_same = False
            try:
                ours_now = (original,) if untouched else (original, _encode(candidate))
                doc = None if raw is None or raw in ours_now else _load(raw)
                if doc is not None:
                    doc = _complete(doc) if doc.keys() >= _SCHEMA.keys() else None
                    if doc is not None and _encode(doc) in ours_now:
                        doc, doc_same = None, True
            except (ValueError, TypeError, RecursionError):
                doc = None
            if doc is not None:
                if copy is None or copy in ours or not _sound(copy):
                    _write(self.recovery_path, _mirror(doc))
                return True
            if raw is not None and raw not in (original, _encode(candidate)):
                if untouched:
                    if doc_same and not _sound(copy):
                        _write(self.recovery_path, before)  # 内容没变、只是重新排过版，副本却坏了：补好，重载才读得回来
                    return True
                _write(self.config_path.parent / f"interrupted-{time.time_ns()}.json", raw)
            elif raw is not None and copy is not None and copy not in ours:
                try:
                    _verified(copy)
                    return True  # 别处已经写好副本，主文件还没轮到或另有打算
                except (ValueError, TypeError, KeyError, RecursionError):
                    pass
            if raw != original or copy != before:
                self.restore_bytes(original)
            return False

    def restore_bytes(self, raw):
        """恢复配置与提交记录，防止中断回滚后重载又读取新值。

        回滚以事务里的快照为准。磁盘满等故障可能让当前文件停在新旧之间，不能要求它与内存摘要一致。
        提交副本最后写入，中途失败时事务保留，下次启动重新回滚。"""
        data = _load(raw)
        if raw != _encode(data) or raw != _encode(_complete(data)):
            raise ValueError("不兼容的恢复前配置")
        with _LOCK:
            _write(self.config_path, raw)
            _write(self.recovery_path, _mirror(data))
            self.clear()
            self.update(data)
            self._digest = _hash(raw)


class LockedSettings(dict):
    """损坏或无法备份时，仍让 AstrBot 完成注册，拦截消息，不改旧配置。"""
    startup_error = ("白饭配置无法读取或安全迁移，已暂停模块。请核对配置目录权限、旧版配置及"
                     "独立设置副本，恢复后重载。请勿删除旧文件。")

    def __init__(self):
        super().__init__(_complete({}))
        self["modules"] = dict.fromkeys(MODULES, False)


def recover_snapshot(root, raw):
    """只在本地恢复事务中断且配置不可读时使用，原件留档，最后写提交副本。"""
    data = _load(raw)
    if raw != _encode(_complete(data)):
        raise ValueError("中断事务的原配置不完整")
    home = root.parent / DIRECTORY
    with _LOCK:
        if home.is_symlink() or not home.is_dir() or home.resolve() != home.parent.resolve() / DIRECTORY:
            raise OSError("独立配置目录异常")
        for name in ("config.json", "recovery.json"):
            current = _read(home / name)
            if current is not None:
                _write(home / f"interrupted-{time.time_ns()}-{name}", current)
        _write(home / "config.json", raw)
        _write(home / "recovery.json", _mirror(data))
        return LocalSettings(home, root.parent.parent / "config")


def open_settings(root, supplied=None):
    root = Path(root)
    legacy = root.parent.parent / "config"
    # 兼容嵌入使用者显式传入的配置。正式目录即使残留旧版 schema 也绝不将写入委托回宿主。
    if supplied is not None:
        path = getattr(supplied, "config_path", None)
        if not path or Path(path).absolute() != _legacy(legacy, ROOT).absolute():
            return supplied
    home = root.parent / DIRECTORY
    with _LOCK:
        try:
            if home.is_symlink():
                raise OSError("配置目录不支持链接")
            if not home.exists():
                _first(home, legacy)
            return LocalSettings(home, legacy)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
            return LockedSettings()
