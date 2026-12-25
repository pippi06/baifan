"""主管理员的整库备份。在线只读快照，停写后在首次打开数据库前切换目录。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path

from astrbot.api import logger

from . import vault_archive as archive
from .common import PanelError
from .configuration import _check_disk, _encoded, _replace_bytes, _unique
from ..core.life_state import parked
from .vault_archive import BLOCK, MAX_PACKET, ROOT, ROOTS, regular, require

_LOCK = threading.Lock()
# 只在读一块数据、列目录和删除文件时互斥，避免 Windows 因文件句柄占用无法删除。
_PACKET_LOCK = threading.Lock()
_DRAIN_TIMEOUT = 10
_ID = re.compile(r"[a-f0-9]{32}")
_CHANGED = "当前数据、配置或备份已经变化，请重新预览。"
_BROKEN = "备份文件不完整或恢复码无效，请核对文件、插件版本和恢复码。"
_WAIT = "已有备份或恢复任务正在执行，请稍后再试。"
_KIND = ("manual", "auto", "before", "import")
_TTL = 180
# 确认恢复后等待重载的期限。启动时按同一期限拒绝过期意图，运行中到期后撤销并恢复收信。
_HOLD = 900
_SPACE = "备份可用空间不足，请先清理磁盘并为备份及临时副本留出空间。"
_PART = re.compile(r"upload-[0-9a-f]{32}\.(?:part|details)")


def _space(home, needed):
    # 预检查不能代替写入结果核验。另留 64 MiB 给账本、目录和迁移日志。
    require(shutil.disk_usage(home).free >= needed + 64 * BLOCK, _SPACE)


def _estimate(root):
    total = largest = 0
    for count, (_, path) in enumerate(archive._files(root.parent), start=1):
        require(count <= archive.MAX_FILES)
        size = regular(path).st_size
        if path.suffix in archive.SQL:
            wal = path.with_name(path.name + "-wal")
            if wal.exists():
                size += regular(wal).st_size
            largest = max(largest, size)
        total += size + 4096
    return total + largest


def _expire(home):
    # 按临时文件名和最后一次写入时间清理，不再依赖最初上传的管理员名。
    cutoff = time.time() - 86400
    for path in home.glob("upload-*"):
        if not _PART.fullmatch(path.name):
            continue
        try:
            part = path.with_suffix(".part")
            if regular(part if part.exists() else path).st_mtime >= cutoff:
                continue
            regular(path)
            path.unlink()
        except (OSError, PanelError):
            continue


def _home(root):
    root = Path(root)
    # 只拒绝数据目录和备份目录自身是链接。云主机常把上级目录挂载为链接，不能因此停用备份。
    require(
        root.name == ROOT and root.resolve() == root.parent.resolve() / ROOT,
        "无法确认白饭数据目录。",
    )
    path = root.parent / (ROOT + "_vault")
    require(not path.is_symlink(), "备份目录不能是链接。")
    path.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix" and path.stat().st_mode & 0o077:
        path.chmod(0o700)
    return path


def _read(path):
    require(regular(path).st_size < BLOCK)
    return json.loads(path.read_bytes(), object_pairs_hook=_unique)


def _save(path, data):
    require(not path.is_symlink())
    _replace_bytes(path, _encoded(data))


def _sha(path):
    regular(path)
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _meta(home, uid):
    require(isinstance(uid, str) and _ID.fullmatch(uid), "请选择备份。")
    source = home / (uid + ".bfvault")
    row = _read(home / (uid + ".info"))
    require(
        row["id"] == uid
        and row["kind"] in _KIND
        and row["size"] == regular(source).st_size
        and isinstance(row["time"], (int, float))
        and re.fullmatch("[0-9a-f]{64}", row["digest"])
        and re.fullmatch("[0-9a-f]{64}", row["key"])
        and isinstance(row["counts"], dict)
        and row["counts"].keys() == archive._metrics().keys()
        and all(type(v) is int and v >= 0 for v in row["counts"].values()),
        _BROKEN,
    )
    return source, row


def _list(home, warnings=None):
    rows = []
    for entry in home.glob("*.info"):
        try:
            _, row = _meta(home, entry.stem)
        except (PanelError, OSError, ValueError, TypeError, KeyError, RecursionError):
            if warnings is not None:
                warnings.append("unreadable")
            continue
        rows.append({k: row[k] for k in ("id", "kind", "size", "time", "counts")})
    return sorted(rows, key=lambda r: r["time"], reverse=True)


def _publish(home, file, key, kind, counts, digest=None):
    uid = secrets.token_hex(16)
    target = home / (uid + ".bfvault")
    row = {
        "id": uid,
        "key": key.hex(),
        "kind": kind,
        "size": regular(file).st_size,
        "counts": counts,
        "digest": digest or _sha(file),
        "time": time.time(),
    }
    os.replace(file, target)
    try:
        _save(home / (uid + ".info"), row)
    except BaseException:
        os.replace(target, file)
        raise
    return uid


def _create(root, config, home, kind, expected=None):
    _space(home, _estimate(root))
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        path = Path(tmp) / "backup"
        for again in (True, False):
            key = secrets.token_bytes(32)
            try:
                with path.open("wb") as f:
                    signature, counts, _ = archive.scan(root, config, home, f, key)
                    f.flush()
                    os.fsync(f.fileno())
                break
            except PanelError as exc:
                # 刚重载完后台还在写几个小文件，撞上了就歇一下再来一遍
                if not again or "有文件变化" not in str(exc):
                    raise
                time.sleep(1.5)
        require(not expected or signature == expected, _CHANGED)
        return _publish(home, path, key, kind, counts)


def _erase(home, uid):
    with _PACKET_LOCK:
        _erase_unlocked(home, uid)


def _erase_unlocked(home, uid):
    source, _ = _meta(home, uid)
    metadata = home / (uid + ".info")
    old = metadata.with_suffix(".removing")
    os.replace(metadata, old)
    try:
        source.unlink()
    except OSError:
        os.replace(old, metadata)
        raise
    old.unlink()


def _keep(home):
    path = home / "keep.json"
    n = _read(path) if path.exists() else 5
    require(type(n) is int and 1 <= n <= 30, "请重新设置自动备份保留份数。")
    return n


def _scheduled(owner, *, auto=True):
    require(_LOCK.acquire(timeout=15 if auto else 0), _WAIT)
    try:
        root = owner.connection_scope.root
        home = _home(root)
        _expire(home)
        require(
            not (home / "pending").exists() and not owner._stopping,
            "正在重载或等待恢复。",
        )
        if not auto:
            _create(root, owner.config, home, "manual")
            return "已创建手动备份，不参与自动清理。"
        keep = _keep(home)
        _create(root, owner.config, home, "auto")
        try:
            rows = [r for r in _list(home) if r["kind"] == "auto"]
            for row in rows[keep:]:
                _erase(home, row["id"])
        except (OSError, PanelError):
            return "已备份。部分到期备份未清除，请检查目录。"
        return f"已完成全档案备份。自动备份保留最近 {keep} 份。"
    except PanelError:
        raise
    except Exception:  # noqa: BLE001 - 不向任务记录传递数据库或系统错误详情
        raise PanelError("完整备份未完成，请检查磁盘空间、配置和数据完整性。") from None
    finally:
        _LOCK.release()


async def scheduled(owner):
    return await asyncio.to_thread(_scheduled, owner)


async def manual(owner):
    return await asyncio.to_thread(_scheduled, owner, auto=False)


def _unpack(source, key, root, config, path):
    try:
        _space(source.parent, regular(source).st_size)
        return archive.unpack(source, key, root, config, path)
    except PanelError:
        raise
    except OSError:
        raise PanelError("无法读取备份或写入暂存目录，请检查文件和可用空间。") from None
    except Exception:  # noqa: BLE001 - 所有归档解析和认证异常统一处理
        raise PanelError(_BROKEN) from None


def _bindings(root):
    """账号只在本地比对，预览中返回切换影响与已脱敏尾号。"""
    path = root / "connections.json"
    if not path.exists():
        return "尚未绑定", set()
    doc = _read(path)

    def label(entry):
        number = entry["account"]
        end = number[-3:] if len(number) > 4 else ""
        kind = "QQ" if entry["platform"] == "aiocqhttp" else "官方机器人"
        return kind + " ···" + end

    entries = doc["profiles"]
    return label(entries[doc["active"]]), {
        (ep["platform"], ep["account"]) for ep in entries.values()
    }


def _preview(home, root, cfg, uid, salvage=False):
    source, row = _meta(home, uid)
    raw = archive.checked_config(cfg)
    snapshot = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        digest, after, future, _, preview = _unpack(
            source, bytes.fromhex(row["key"]), root, snapshot, Path(tmp) / "new"
        )
        require(digest == row["digest"], _BROKEN)
        next_active, identities = _bindings(Path(tmp) / "new" / ROOT)
    signature, before, current = archive.scan(root, cfg, home, salvage=salvage)
    now_active, previous = _bindings(root)
    require(archive.checked_config(cfg) == raw, _CHANGED)
    return (
        {
            "before": before,
            "after": after,
            "accounts": {
                "current": now_active,
                "future": next_active,
                "removed": len(previous - identities),
                "added": len(identities - previous),
            },
            "overwrite": len(current & future),
            "remove": len(current - future),
            "new": len(future - current),
            **preview,
        },
        signature,
        digest,
    )


def _rollback(home, root, cfg):
    """原目录一经移回就从 old 消失，中断后重复调用仍能收敛到恢复前状态。"""
    journal = home / "transaction"
    if not journal.exists():
        return
    require(not journal.is_symlink() and journal.is_dir())
    require(not (journal / "old").is_symlink() and (journal / "old").is_dir())
    prior = _read(journal / "prior")
    require(type(prior) is list and all(name in ROOTS for name in prior))
    path = journal / "config"
    regular(path)
    original = path.read_bytes()
    from ..local_settings import LockedSettings, recover_snapshot
    if isinstance(cfg, LockedSettings):
        cfg = recover_snapshot(root, original)
    for name in ROOTS:
        live = root.parent / name
        old = journal / "old" / name
        if old.exists() or name not in prior:
            if live.exists():
                shutil.rmtree(live)
            if old.exists():
                os.replace(old, live)
    if callable(getattr(cfg, "restore_bytes", None)):
        cfg.restore_bytes(original)
    else:
        _replace_bytes(Path(cfg.config_path), original)
        cfg.clear()
        cfg.update(json.loads(original.decode("utf-8-sig"), object_pairs_hook=_unique))
    _check_disk(cfg)
    _commit(home)


def _commit(home):
    # 目录改名是提交点。清理旧目录失败不应回滚已经启动成功的实例。
    done = home / ("retired-" + secrets.token_hex(12))
    os.replace(home / "transaction", done)
    kept = ""
    if (done / "keep").exists() and any((done / "old").iterdir()):
        # 恢复前的数据里有坏库，做不成备份包，就把原来的目录整份留下，由主人自己决定删不删。
        kept = "damaged-" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        os.replace(done / "old", home / kept)
    shutil.rmtree(done, ignore_errors=True)
    return kept


def finish(root):
    """由主插件在新数据首次启动成功后调用。"""
    with _LOCK:
        kept = _commit(_home(root))
    return ("已恢复全档案，" + (f"恢复前的数据（含坏掉的数据库）原样留在备份目录的 {kept}。" if kept else "恢复前副本已保留。") + "主动外发和定时发布已暂停，规则和工作流已停用，请逐项核对。")


def _install(home, root, cfg, intent):
    require(
        0 <= time.time() - intent["time"] <= _HOLD, "等待恢复超过 15 分钟，请重新预览。"
    )
    source, row = _meta(home, intent["id"])
    _space(home, row["size"] + _estimate(root))
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        stage = Path(tmp) / "stage"
        new = stage / "new"
        stage.mkdir(mode=0o700)
        digest, _, _, candidate, _ = _unpack(
            source, bytes.fromhex(row["key"]), root, cfg, new
        )
        require(digest == row["digest"] == intent["digest"], _CHANGED)
        # 全档案恢复。尚未切回的账号也要在第一次使用时暂停，包括没有任务记录的账号。
        _replace_bytes(new / ROOT / "pause-after-restore", b"1")
        profiles = new / ROOT / "profiles"
        slots = {f.name for f in profiles.iterdir()} if profiles.exists() else set()
        registry = new / ROOT / "connections.json"
        if registry.exists():
            slots.update(_read(registry)["profiles"])
        for slot in slots:
            if _ID.fullmatch(slot):
                folder = profiles / slot / ROOT
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                _replace_bytes(folder / "pause-after-restore", b"1")
        salvage = intent.get("salvage") is True
        if salvage:
            require(archive.scan(root, cfg, home, salvage=True)[0] == intent["signature"], _CHANGED)
            _replace_bytes(stage / "keep", b"1")
        else:
            _create(root, cfg, home, "before", intent["signature"])
        archive.retain_music_secrets(root, new)
        (stage / "old").mkdir(mode=0o700)
        _replace_bytes(stage / "config", _check_disk(cfg))
        prior = [name for name in ROOTS if (root.parent / name).exists()]
        _save(stage / "prior", prior)
        txn = home / "transaction"
        os.replace(stage, txn)
        for name in ROOTS:
            live = root.parent / name
            if name in prior:
                os.replace(live, txn / "old" / name)
            if (txn / "new" / name).exists():
                os.replace(txn / "new" / name, live)
        cfg.clear()
        cfg.update(candidate)
        cfg.save_config()
        _check_disk(cfg)
    return "pending"


def startup(root, config):
    """不能与 Brain 或各模块同时打开数据库。恢复前只消费一次意图。"""
    root = Path(root)
    if root.name != ROOT or not (root.parent / (ROOT + "_vault")).exists():
        return ""
    with _LOCK:
        try:
            home = _home(root)
        except (PanelError, OSError, RuntimeError):
            # 目录不可用时仅停用备份。若现场可能是中断的目录交换，仍不能冒险打开数据库。
            folder = root.parent / (ROOT + "_vault")
            try:
                (folder / "transaction").lstat()
            except (FileNotFoundError, NotADirectoryError):
                logger.warning("[白饭] 备份目录不可用，本次跳过备份恢复。")
                return "备份目录不可用。请检查备份目录是否为链接及其读写权限。"
            raise
        _expire(home)
        request = home / "pending"
        require(not (home / "transaction").is_symlink(), "无法核实恢复事务目录。")
        if (home / "transaction").exists():
            _rollback(home, root, config)
            request.unlink(missing_ok=True)
            return "上次恢复或启动中断，已自动回滚到恢复前。"
        if not request.exists():
            return ""
        try:
            try:
                intent = _read(request)
            finally:
                request.unlink(missing_ok=True)
            return _install(home, root, config, intent)
        except Exception as exc:  # noqa: BLE001 - 事务中任何异常都必须回滚
            if (home / "transaction").exists():
                _rollback(home, root, config)
                return "恢复失败，已自动回滚到恢复前。请核对配置和可用空间。"
            if isinstance(exc, PanelError):
                return "恢复已取消。" + str(exc)
            return "恢复未开始，原数据已保留。请检查备份文件及磁盘空间。"


def _pending_meta(home):
    pending = home / "pending"
    if not pending.exists() or pending.is_symlink():
        return "", 0
    try:
        data = _read(pending)
        batch = str(data.get("batch") or data.get("time") or "")
        left = max(0, int(_HOLD - (time.time() - float(data["time"])) + .999))
        return batch, left
    except (PanelError, OSError, ValueError, TypeError, KeyError, RecursionError):
        return "", 0


def hold(panel):
    """首页用：现在为什么停收消息，最多还停多久。"""
    if left := max(0, int(getattr(panel, "_vault_deadline", 0) - time.monotonic() + .999)):
        return {"kind": "preview", "left": left}
    try:
        return {"kind": "restore", "left": _pending_meta(_home(panel.owner.connection_scope.root))[1]}
    except (PanelError, OSError):
        return {"kind": "restore", "left": 0}


def _public(home, panel, message=""):
    warnings = []
    pending = (home / "pending").exists()
    batch, left = _pending_meta(home) if pending else ("", 0)
    return {
        "items": _list(home, warnings),
        "unreadable": len(warnings),
        "keep": _keep(home),
        "pending": pending,
        "pending_batch": batch,
        "pending_remaining": left,
        "frozen": bool(getattr(panel, "_vault_deadline", 0)),
        "freeze_remaining": max(0, int(getattr(panel, "_vault_deadline", 0) - time.monotonic() + .999)),
        "block": BLOCK,
        "last": getattr(panel.owner, "vault_restore", ""),
        "message": message,
        "writable": panel._writable(),
        "max": MAX_PACKET,
    }


def _ticket(panel, admin, row, signature, action):
    token = secrets.token_hex(24)
    panel._vault_ticket = (
        token,
        admin,
        panel._session,
        time.monotonic(),
        action,
        row["id"],
        row["digest"],
        signature,
    )
    return token


def _consume(panel, admin, data, action):
    value, panel._vault_ticket = getattr(panel, "_vault_ticket", None), None
    require(
        value
        and value[1:3] == (admin, panel._session)
        and time.monotonic() - value[3] < _TTL
        and value[4:6] == (action, data["id"])
        and data["confirm"] is True
        and isinstance(data["token"], str)
        and data["token"].isascii()
        and secrets.compare_digest(value[0], data["token"]),
        "确认已失效，请重新预览。",
    )
    return value[6:]


def _transfer(home, admin):
    uid = hashlib.sha256(admin.encode()).hexdigest()[:32]
    path = home / ("upload-" + uid + ".part")
    meta = path.with_suffix(".details")
    require(not path.is_symlink() and not meta.is_symlink())
    if path.exists() and time.time() - regular(path).st_mtime > 86400:
        path.unlink()
        meta.unlink(missing_ok=True)
    return path, meta


def _decode(raw, cap=2 * BLOCK):
    require(type(raw) is str and len(raw) <= cap)
    try:
        return base64.b64decode(raw, validate=True)
    except ValueError:
        raise PanelError("分块格式错误，请重新传输。") from None


def _upload(action, args, home, admin, root, cfg):
    part, details = _transfer(home, admin)
    if action == "upload_start":
        head, size = _decode(args["head"], cap=3 * BLOCK), args["size"]
        require(
            head.startswith(archive.MAGIC)
            and type(size) is int
            and len(head) + 20 <= size <= MAX_PACKET,
            "请使用白饭导出的 .bfvault 完整备份。",
        )
        code = args["code"]
        require(isinstance(code, str) and re.fullmatch("[a-f0-9]{64}", code), _BROKEN)
        try:
            archive.check_head(head, bytes.fromhex(code), cfg)
        except PanelError:
            raise
        except Exception:
            raise PanelError(_BROKEN) from None
        _expire(home)
        key = hashlib.sha256(head + str(size).encode()).hexdigest()
        resume = part.exists() and details.exists() and _read(details)["key"] == key
        offset = regular(part).st_size if resume else 0
        require(0 <= offset <= size)
        _space(home, 2 * size - offset)
        if not resume:
            part.unlink(missing_ok=True)
            _save(details, {"key": key, "size": size, "head": len(head)})
            part.touch(mode=0o600, exist_ok=False)
        return {"upload": key, "offset": regular(part).st_size, "block": BLOCK}
    state = _read(details)
    require(args["upload"] == state["key"], "上传记录已经变化，请重新选择文件。")
    offset = regular(part).st_size
    if action == "upload_discard":
        part.unlink()
        details.unlink()
        return {"message": "已清除临时文件。"}
    if action == "chunk_upload":
        require(type(state.get("head")) is int and 28 < state["head"] <= 2 * BLOCK + 28,
                "请重新选择文件并输入恢复码。")
        raw = _decode(args["chunk"])
        require(
            type(args["offset"]) is int
            and args["offset"] == offset
            and len(raw) == min(BLOCK, state["size"] - offset) > 0,
            "进度已变化，请继续上传。",
        )
        # 认证帧最多跨三个分块，完成时把服务器收到的头部与预检的头部绑定。
        if offset < state["head"] <= offset + len(raw):
            with part.open("rb") as f:
                head = f.read(offset) + raw[:state["head"] - offset]
            require(hashlib.sha256(head + str(state["size"]).encode()).hexdigest() == state["key"], _BROKEN)
        _space(home, len(raw))
        with part.open("ab") as f:
            f.write(raw)
        return {"offset": offset + len(raw)}
    require(state["size"] == offset, "上传尚未完成。")
    code = args["code"]
    require(
        isinstance(code, str) and re.fullmatch("[a-f0-9]{64}", code),
        "请填写与文件对应的恢复码。",
    )
    key = bytes.fromhex(code)
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        digest, counts, _, _, _ = _unpack(part, key, root, cfg, Path(tmp) / "new")
    _publish(home, part, key, "import", counts, digest)
    details.unlink(missing_ok=True)
    return {"message": "已完成文件校验并导入备份。当前数据未改变。"}


_ARGS = {
    "get": "",
    "create": "confirm",
    "keep": "keep",
    "preview": "id",
    "restore": "id token confirm",
    "delete_preview": "id",
    "delete": "id token confirm",
    "cancel": "confirm",
    "export": "id confirm",
    "chunk_download": "id offset",
    "upload_start": "size head code",
    "chunk_upload": "upload offset chunk",
    "upload_discard": "upload",
    "import_file": "upload code",
}


def _automation_busy(brain):
    # 流程在两个步骤之间可能尚无模块任务。自动触发、手动运行及在途回执均须排空。
    auto = getattr(brain, "automation", None)
    lock = getattr(auto, "_tick_lock", None)
    return (any(getattr(auto, k, None) for k in ("running", "_flow_busy", "_workers"))
            or (lock is not None and lock.locked()))


def _idle(panel):
    require(not getattr(getattr(panel.brain, "voice_lab", None), "busy", None),
            "语音还在生成，请稍后再试。")
    require(
        not _automation_busy(panel.brain),
        "自动化仍在执行，请等任务完成后重新预览。",
    )
    require(not panel.owner._stopping and not panel._closed, "白饭正在重载。")


def _dispatch(panel, admin, action, args):
    owner = panel.owner
    root = Path(owner.connection_scope.root)
    home = _home(root)
    cfg = owner.config
    pending = home / "pending"
    if action == "get":
        return _public(home, panel)
    salvage = bool(getattr(owner, "data_error", ""))
    require(not salvage or not (home / "transaction").exists(), "上次恢复没走完。请重载白饭，会自动退回恢复前的数据。")
    if action == "cancel":
        require(args["confirm"] is True and pending.exists(), "没有等待恢复的备份。")
        current_batch, _ = _pending_meta(home)
        given = args.get("batch")
        require(
            isinstance(given, str) and bool(given) and bool(current_batch)
            and given.isascii() and secrets.compare_digest(given, current_batch),
            "恢复状态已经变化，请刷新。",
        )
        pending.unlink()
        return _public(home, panel, "已取消恢复。")
    if action in ("export", "chunk_download"):
        source, row = _meta(home, args["id"])
        if action == "export":
            require(args["confirm"] is True and _sha(source) == row["digest"], _BROKEN)
            return {"code": row["key"], "size": row["size"], "block": BLOCK}
        offset = args["offset"]
        require(
            type(offset) is int and 0 <= offset < row["size"] and offset % BLOCK == 0
        )
        with source.open("rb") as f:
            f.seek(offset)
            raw = f.read(BLOCK)
        require(len(raw) == min(BLOCK, row["size"] - offset), _BROKEN)
        return {
            "chunk": base64.b64encode(raw).decode("ascii"),
            "offset": offset + len(raw),
        }
    require(not pending.exists(), "已安排恢复，请先重载白饭或取消恢复。")
    require(panel._writable(), "当前配置不可写，无法完整备份或恢复。")
    if action == "create":
        require(args["confirm"] is True)
        require(not salvage, "聊天数据库打不开，现在备份不完整。请先用已有的备份恢复。")
        _create(root, cfg, home, "manual")
        return _public(home, panel, "已创建加密备份，建议下载后另存恢复码。")
    if action == "keep":
        keep = args["keep"]
        require(type(keep) is int and 1 <= keep <= 30, "请输入 1 到 30 之间的整数。")
        _save(home / "keep.json", keep)
        return _public(
            home, panel, "已保存。下次自动备份成功后清理超出份数的自动备份。"
        )
    if "upload" in action or action == "import_file":
        return _upload(action, args, home, admin, root, cfg)
    uid = args["id"]
    source, row = _meta(home, uid)
    if action in ("preview", "delete_preview"):
        _idle(panel)
        detail, signature = {}, None
        if action == "preview":
            detail, signature, digest = _preview(home, root, cfg, uid, salvage)
            require(row["digest"] == digest, _CHANGED)
        token = _ticket(
            panel, admin, row, signature, "delete" if signature is None else "restore"
        )
        return dict(token=token, expires=_TTL, **detail)
    digest, signature = _consume(panel, admin, args, action)
    require(row["digest"] == digest and _sha(source) == digest, _CHANGED)
    if action == "delete":
        _erase(home, uid)
        return _public(home, panel, "已删除所选备份。")
    _idle(panel)
    require(archive.scan(root, cfg, home, salvage=salvage)[0] == signature, _CHANGED)
    _idle(panel)
    batch = secrets.token_hex(12)
    _save(
        pending,
        {"id": uid, "signature": signature, "digest": digest, "time": time.time(), "batch": batch,
         **({"salvage": True} if salvage else {})},
    )
    result = _public(
        home, panel, "已安排恢复。请在 15 分钟内重载白饭，期间保持数据不变。"
    )
    result["pending"] = True
    result["pending_batch"] = batch
    return result


def _run(panel, admin, action, args):
    # 目录列表和单个分块无需等待整包压缩完成。
    lock = _PACKET_LOCK if action in ("get", "chunk_download") else _LOCK
    require(lock.acquire(timeout=2 if lock is _PACKET_LOCK else 0), _WAIT)
    try:
        require(not panel.owner._stopping and not panel._closed, "白饭正在重载。")
        result = _dispatch(panel, admin, action, args)
        if action in ("export", "delete", "restore", "import_file", "cancel"):
            logger.warning("[白饭·备份] 管理员已执行 %s，记录 %s", action, args.get("id", "")[:8])
        return result
    except PanelError:
        raise
    except Exception:  # noqa: BLE001 - 对外接口不传递文件路径和账户信息
        raise PanelError("操作未完成，请核对文件、数据库、配置和可用空间。") from None
    finally:
        lock.release()


def _pause(panel, value):
    owner = panel.owner
    owner.vault_queued = value
    if panel.brain is None:  # 聊天数据库打不开时没有 brain，消息本来就全拦着
        return
    panel.brain.restore_pending = value
    stickers = getattr(panel.brain, "stickers", None)
    if stickers is not None:
        stickers.restore_pending = value


def _disarm(panel):
    timer = getattr(panel, "_vault_timer", None)
    if timer:
        timer.cancel()
    panel._vault_timer = None
    panel._vault_deadline = 0


def end_preview(panel):
    """自动到期只撤销本次临时暂停。已确认的恢复绝不能被过期计时器撤销。"""
    if getattr(panel, "_vault_deadline", 0):
        _disarm(panel)
        panel._vault_ticket = None
        _pause(panel, False)


def _withdraw(root):
    """只撤销已超过启动期限的意图。返回 None 表示已撤销或不存在，否则返回剩余秒数。"""
    with _LOCK:
        pending = _home(root) / "pending"
        if not pending.exists() and not pending.is_symlink():
            return None
        try:
            age = time.time() - _read(pending)["time"]
            if 0 <= age <= _HOLD:
                return _HOLD - age
        except (PanelError, OSError, ValueError, TypeError, KeyError, RecursionError):
            pass  # 启动时同样不会采用无法读取的意图。
        pending.unlink(missing_ok=True)
        return None


async def _lapse(panel):
    # 与面板的恢复、取消操作按同一顺序取锁。取消恢复会通过 _disarm 停掉本任务。
    async with panel._vault_lock, panel._settings_lock:
        if panel._closed or panel.owner._stopping or not panel.owner.vault_queued:
            return
        try:
            left = await asyncio.to_thread(_withdraw, panel.owner.connection_scope.root)
        except Exception:  # noqa: BLE001 - 目录异常时保持停收，由重载或取消处理
            logger.warning("[白饭·备份] 无法核对过期的恢复安排，请在备份页取消或重载。")
            return
        if left is not None:
            # 另一页取消后又重新确认了新的意图，按新意图的期限再等。
            panel._vault_timer = asyncio.get_running_loop().call_later(left + 1, _lapse_due, panel)
            return
        if getattr(panel, "_vault_deadline", 0):
            return
        panel._vault_timer = None
        _pause(panel, False)
        panel.owner.vault_restore = "确认恢复后 15 分钟内未重载，已自动取消本次恢复并恢复收信。"
        logger.warning("[白饭·备份] 确认恢复后长时间未重载，已撤销本次恢复并恢复收信。")


def _lapse_due(panel):
    if not panel._closed and not panel.owner._stopping:
        panel._vault_timer = asyncio.ensure_future(_lapse(panel))


def _in_flight(panel):
    if getattr(getattr(panel.brain, "voice_lab", None), "busy", None):
        return True
    brain = panel.brain
    mods = getattr(panel.owner, "modules", {})
    paint, fun, zone = mods.get("paint"), mods.get("fun"), mods.get("qzone")
    music, studio = getattr(fun, "music", None), getattr(paint, "studio", None)
    embed = getattr(brain, "embed", None)
    # 最近线路记录是合并后延迟落盘的。未提交变更和正在进行的后台写盘都要等完，免得核对后数据目录又变。
    health = getattr(getattr(brain, "router", None), "health", None)
    writing = getattr(health, "_writing", None)
    if _automation_busy(brain) or getattr(health, "_dirty", False) or (writing is not None and not writing.done()):
        return True
    for obj, names in (
        (brain, ("_vault_ticking", "_jobs", "_summing", "_tasks", "_dreaming", "_planning",
                 "_reaching", "_reach_waiting", "_observed", "_delivery_jobs")),
        (getattr(brain, "stickers", None), ("_vault_busy",)),
        (getattr(brain, "db", None), ("_pending",)),
        (getattr(brain, "journey260", None), ("fetching",)),
        (embed, ("_inflight",)),
        (panel, ("_lab_running", "_arena_running")),
        (paint, ("busy",)), (studio, ("_queue",)),
        (music, ("tasks", "active", "testing")),
        (fun, ("_ranking", "_vault_ticking")), (zone, ("_busy", "_vault_ticking")),
    ):
        if any(getattr(obj, name, None) for name in names):
            return True
    for lock in (getattr(embed, "_backfill_lock", None), getattr(zone, "_post_lock", None),
                 getattr(mods.get("route"), "_record_lock", None)):
        if lock is not None and lock.locked():
            return True
    return any(t is not None and not t.done() for t in (
        getattr(studio, "_worker", None), getattr(studio, "_polishing", None),
    ))


async def _drain(panel):
    """只等待已开始的工作，不取消在途支付或丢弃其账单。超时必须解除暂停、拒绝覆盖。"""
    until = time.monotonic() + _DRAIN_TIMEOUT
    while True:
        require(not panel.owner._stopping and not panel._closed, "白饭正在重载。")
        # 合并窗口和本轮回复与后台任务共用同一个等待时限。暂停只拦新消息，已收下的这轮照常收尾。
        # 等她醒了再回的那几条不算在途：暂停期间它们原地等着，取消预览后照常回。
        talking = any(getattr(panel.brain, name, None) for name in ("_turn_owner", "_gate_owner", "_pwait", "_twait", "_vault_requests"))
        talking = talking or bool(set(getattr(panel.brain, "_gwait", None) or ()) - parked(panel.brain))
        if not talking and not _in_flight(panel):
            return
        require(time.monotonic() < until, "会话仍在回复中，已取消本次暂停。请等本轮结束后再预览。" if talking
                else "后台工作仍未结束，已取消本次暂停。请稍后重新预览。")
        await asyncio.sleep(.05)


async def handle(panel, data):
    admin = panel.context.get_config().get("dashboard", {}).get("username")
    require(
        isinstance(admin, str)
        and admin.strip()
        and panel._session
        and panel._session == data.get("session"),
        "管理员会话失效，请刷新。",
    )
    action = data["action"].removeprefix("vault_")
    args = {k: v for k, v in data.items() if k not in ("session", "action")}
    freeze = args.pop("freeze", False) if action in ("preview", "cancel") else False
    batch = args.pop("batch", None) if action == "cancel" else None
    token = args.pop("token", None) if action == "cancel" else None
    require(
        type(freeze) is bool and action in _ARGS and set(args) == set(_ARGS[action].split()),
        "备份操作参数不完整。",
    )
    if action == "cancel" and batch is not None:
        args["batch"] = batch
    frozen = bool(getattr(panel, "_vault_deadline", 0))
    if action == "cancel":
        # 另一窗口可能已经确认恢复，过期的临时取消动作绝不能误撤回正式队列。
        require(frozen == freeze, "暂停或恢复状态已经变化，请刷新。")
        if frozen:
            require(args["confirm"] is True, "请确认取消暂停。")
            require(batch is None, "暂停或恢复状态已经变化，请刷新。")
            if token is not None:
                ticket = getattr(panel, "_vault_ticket", None)
                require(
                    ticket
                    and isinstance(token, str)
                    and bool(token)
                    and token.isascii()
                    and secrets.compare_digest(ticket[0], token),
                    "暂停状态已经变化，请刷新。",
                )
            end_preview(panel)
            result = await asyncio.to_thread(_run, panel, admin, "get", {})
            result["message"] = "已取消暂停，恢复正常运行。"
            return result
        require(token is None, "备份操作参数不完整。")
        result = await asyncio.to_thread(_run, panel, admin, action, args)
        _disarm(panel)
        _pause(panel, False)
        return result
    if action != "restore" and not freeze:
        return await asyncio.to_thread(_run, panel, admin, action, args)
    # 在事件循环关入口并等待在途任务。只在明确选择暂停时才跨预览窗口保持停写。
    require(not getattr(panel.owner, "vault_queued", False) or (frozen and action == "restore"),
            "已暂停收信，请先确认恢复或取消暂停。" if frozen else "已安排恢复，请先重载白饭或取消恢复。")
    if action == "restore":
        # 先核对是否本页持有的确认，再动暂停。旧页面的过期确认不能撤销或消耗另一页的暂停与票据。
        ticket, token = getattr(panel, "_vault_ticket", None), args["token"]
        require(ticket and isinstance(token, str) and token.isascii() and secrets.compare_digest(ticket[0], token),
                "确认已失效，请重新预览。")
    if frozen:
        _disarm(panel)
    _pause(panel, True)
    try:
        await _drain(panel)
        result = await asyncio.to_thread(_run, panel, admin, action, args)
        if freeze:
            panel._vault_deadline = panel._vault_ticket[3] + _TTL
            panel._vault_timer = asyncio.get_running_loop().call_later(
                max(0, panel._vault_deadline - time.monotonic()), end_preview, panel)
            result["frozen"] = True
        elif action == "restore":
            # 迟迟不重载时到期撤销本次意图并恢复收信。期限与启动时的检查相同。
            _disarm(panel)
            panel._vault_timer = asyncio.get_running_loop().call_later(_HOLD + 1, _lapse_due, panel)
        return result
    except BaseException:
        panel._vault_ticket = None
        _pause(panel, False)
        raise
