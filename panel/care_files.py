"""维护中心只管理本档案的发送副本、试听缓存和自己的分类记录。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

from ..runtime import ROOT
from .common import PanelError
from .configuration import _replace_bytes

KINDS = {"image": "临时图片", "audio": "点歌音频缓存", "log": "维护记录"}
DEFAULT = {"days": 30, "kinds": []}  # 未单独授权前自动任务没有可清理的范围。
LOG_ACTIONS = {"scan": "系统体检", "clean": "手动清理", "policy": "保留设置", "auto": "定时清理"}
MAX_LOG = 200
_NAMES = {
    # paint.keep 和 provider._store_image 保留未缩小的源文件。只接受 shrink 的两档副本与 probe_images。
    "image": re.compile(
        r"(?:(?:[0-9]{19}_[a-f0-9]{10}|art_[a-f0-9]{32})_(?:1280|2048)"
        r"|probe_(?:200|560|1100|flat)_[0-9]{13})\.jpg"
    ),
    "audio": re.compile(r"bf1-[0-9a-f]{64}\.bin"),
}
_CHANGED = "范围或文件已经变化，请重新预览。"
_ERROR = "无法安全读取维护数据，请核对档案目录、文件权限与备份。"


def directory(path):
    """拒绝链接目录，包括中间层的链接。不存在的缓存目录视为空。"""
    path = Path(path).absolute()
    if path != path.resolve():
        raise OSError
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise OSError
    return True


def _safe(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError
    return info


def _unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("重复字段")
    return obj


def _read(path, fallback):
    if not directory(path.parent):
        raise OSError
    info = _safe(path)
    if not info:
        return fallback
    if info.st_size > 65536:
        raise OSError
    with path.open("rb") as fh:
        raw = fh.read(65537)
    if len(raw) > 65536:
        raise OSError
    return json.loads(raw, object_pairs_hook=_unique)


def _write(path, obj):
    if not directory(path.parent):
        raise OSError
    _safe(path)
    _replace_bytes(path, json.dumps(obj, separators=(",", ":")).encode())


def validate(obj):
    if not isinstance(obj, dict) or obj.keys() != DEFAULT.keys():
        raise PanelError("请核对保留设置。")
    days, kinds = obj["days"], obj["kinds"]
    if type(days) is not int or not 1 <= days <= 365:
        raise PanelError("保留天数请填写 1 至 365 的整数。")
    if (
        not isinstance(kinds, list)
        or not all(isinstance(k, str) and k in KINDS for k in kinds)
        or len(kinds) != len(set(kinds))
    ):
        raise PanelError("请选择支持的清理类别。")
    return {"days": days, "kinds": [k for k in KINDS if k in kinds]}


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def policy(root):
    try:
        obj = validate(_read(root / "care.json", DEFAULT))
        return dict(**obj, revision=digest(obj))
    except (ValueError, OSError, PanelError, RecursionError, RuntimeError):
        raise PanelError("保留设置无法核对，清理已停用。请检查维护配置与备份。", "unavailable") from None


def save(root, spec):
    _write(root / "care.json", validate(spec))


def logs(root):
    try:
        rows = _read(root / "care-log.json", [])
        if not isinstance(rows, list) or len(rows) > MAX_LOG:
            raise ValueError
        for row in rows:
            if (
                not isinstance(row, dict)
                or set(row) != {"ts", "action", "count", "warn"}
                or row["action"] not in LOG_ACTIONS
                or type(row["ts"]) is not int
                or not 0 < row["ts"] < 253402300799
                or type(row["warn"]) is not bool
                or type(row["count"]) is not int
                or not 0 <= row["count"] <= 100000
            ):
                raise ValueError
        return rows
    except (TypeError, ValueError, OSError, RecursionError, RuntimeError):
        raise PanelError("维护记录无法核对，已保留原文件。请检查维护记录与备份。", "unavailable") from None


def log(root, action, count, warn=False):
    try:
        rows = logs(root)
        row = {"ts": int(time.time()), "action": action, "count": count, "warn": bool(warn)}
        _write(root / "care-log.json", [row, *rows[: MAX_LOG - 1]])
        return True
    except (PanelError, OSError, RuntimeError):
        return False


def folders(root):
    return {"image": root.parent / (ROOT + "_paint") / "out", "audio": root / "music" / "cache"}


def _ident(s):
    return s.st_size, s.st_mtime_ns, s.st_dev, s.st_ino, s.st_ctime_ns


def _entries(folder, kind):
    if not directory(folder):
        return
    with os.scandir(folder) as it:
        for index, entry in enumerate(it):
            if index >= 10000:  # 异常目录拒绝生成不完整的清理清单。
                raise OSError
            if not _NAMES[kind].fullmatch(entry.name):
                continue
            try:
                # Windows 的 DirEntry 缓存可能不含链接数、卷号及文件编号。
                s = os.stat(entry.path, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(s.st_mode) and s.st_nlink == 1:
                yield entry.name, _ident(s)


def inventory(root):
    rows = []
    for kind, folder in folders(root).items():
        try:
            one = list(_entries(folder, kind))
            rows.append(
                {"kind": kind, "label": KINDS[kind], "count": len(one), "bytes": sum(s[0] for _, s in one)}
            )
        except (OSError, RuntimeError):
            rows.append({"kind": kind, "label": KINDS[kind], "count": None, "bytes": None})
    return rows


def plan(root, spec):
    cutoff = time.time_ns() - spec["days"] * 86400 * 10**9
    changes, rows = {}, []
    try:
        if not directory(root):
            raise OSError
        for k in spec["kinds"]:
            if k == "log":
                changes[k] = [r for r in logs(root) if r["ts"] * 10**9 < cutoff]
                size = 0  # 只重写维护记录，不能预估实际释放的空间。
            else:
                changes[k] = sorted((n, s) for n, s in _entries(folders(root)[k], k) if s[1] < cutoff)
                size = sum(s[0] for _, s in changes[k])
            rows.append({"kind": k, "label": KINDS[k], "count": len(changes[k]), "bytes": size})
    except (OSError, RuntimeError):
        raise PanelError(_ERROR, "unavailable") from None
    return dict(
        **spec,
        count=sum(r["count"] for r in rows),
        bytes=sum(r["bytes"] for r in rows),
        rows=rows,
        digest=digest([str(root.absolute()), spec, changes]),
    ), changes


def _remove_windows(folder, entries):
    """Windows 没有 dir_fd。只从经过身份复核的文件句柄请求删除。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes as wt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
    create.restype = wt.HANDLE
    apply = kernel.SetFileInformationByHandle
    apply.argtypes = (wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD)
    apply.restype = wt.BOOL
    close = kernel.CloseHandle
    close.argtypes = (wt.HANDLE,)
    close.restype = wt.BOOL
    removed = size = failed = 0
    for name, expected in entries:
        try:
            if not directory(folder) or not any(pattern.fullmatch(name) for pattern in _NAMES.values()):
                raise OSError
            path = folder / name
            # GENERIC_READ | DELETE, FILE_SHARE_READ, OPEN_EXISTING, OPEN_REPARSE_POINT
            handle = create(str(path), 0x80010000, 1, None, 3, 0x00200000, None)
            if handle == wt.HANDLE(-1).value:
                raise OSError
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                close(handle)
                raise
            try:
                s = os.fstat(fd)
                if (not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or not s.st_ino
                        or s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or _ident(s) != expected or not directory(folder)):
                    raise OSError
                # FILE_DISPOSITION_INFO.DeleteFile。所检查的句柄关闭后删除。
                delete = ctypes.c_ubyte(1)
                if not apply(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                    raise OSError
            finally:
                os.close(fd)
            removed += 1
            size += s.st_size
        except (OSError, RuntimeError, ValueError):
            failed += 1
    return removed, size, failed


def _remove(folder, entries):
    """只相对已打开的目录操作，拒绝替换、硬链接和符号链接。"""
    if not entries:
        return 0, 0, 0
    if os.name == "nt":
        return _remove_windows(folder, entries)
    if not directory(folder) or os.unlink not in os.supports_dir_fd or os.stat not in os.supports_dir_fd:
        return 0, 0, len(entries)
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    removed = size = failed = 0
    try:
        if not directory(folder) or not os.path.samestat(os.fstat(handle), folder.lstat()):
            return 0, 0, len(entries)
        for name, expected in entries:
            try:
                s = os.stat(name, dir_fd=handle, follow_symlinks=False)
                if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or _ident(s) != expected:
                    raise OSError
                os.unlink(name, dir_fd=handle)
                removed += 1
                size += s.st_size
            except OSError:
                failed += 1
    finally:
        os.close(handle)
    return removed, size, failed


def clean(root, spec, expected, action):
    result, changes = plan(root, spec)
    if expected and result["digest"] != expected:
        raise PanelError(_CHANGED, "conflict")
    removed = size = failed = 0
    for kind, rows in changes.items():
        if not rows:
            continue
        try:
            if kind == "log":
                records = logs(root)
                for row in rows:
                    records.remove(row)
                _write(root / "care-log.json", records)
                removed += len(rows)
            else:
                n, amount, errs = _remove(folders(root)[kind], rows)
                removed += n
                size += amount
                failed += errs
        except (OSError, ValueError, RuntimeError, PanelError):
            failed += len(rows)
    logged = log(root, action, removed, failed > 0)
    return {"removed": removed, "bytes": size, "skipped": False, "failed": failed, "logged": logged}
