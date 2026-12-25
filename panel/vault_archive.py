"""白饭全档案格式。固定上限的认证帧流，没有压缩、链接、权限或任意解压路径。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path

from ..connections import ConnectionScope
from ..runtime import ROOT, VERSION
from ..settings import MODULES, _unique
from .common import PanelError
from .configuration import (
    _EXCLUDE,
    _FIELDS,
    _GONE,
    _check_disk,
    _check_value,
    _encoded,
    _replace_bytes,
    _snapshot,
)

# 分块读写，归档内无链接、外部引用、稀疏文件和压缩内容。密钥只用于一个归档。
MAGIC = b"BFVAULT\x01"
BLOCK = 1024 * 1024
MAX_DATA = 4 * 1024**3
MAX_PACKET = MAX_DATA + 64 * BLOCK
MAX_FILES = 50000
ROOTS = (ROOT,) + tuple(ROOT + "_" + key for key in MODULES if key != "chat")
SQL = {".db", ".sqlite3", ".sqlite"}
OMIT = {"care-log.json", "studio-auto.json", "pause-after-restore"}
_DAMAGED = "发现数据库损坏，已停止操作。"
_ERROR = "备份内容不完整、恢复码有误或格式不兼容，请核对原文件。"


def require(test, message=_ERROR):
    if not test:
        raise PanelError(message)


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique)


def regular(path):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
        "发现链接或特殊文件，已停止操作。",
    )
    return info


def _name(rel):
    require(type(rel) is str and 0 < len(rel.encode()) < 900)
    parts = rel.split("/")
    require(
        2 <= len(parts) <= 16
        and parts[0] in ROOTS
        and all(
            p not in ("", ".", "..")
            and len(p.encode()) < 256
            and not p.endswith((" ", "."))
            and not re.search(r"[\\:\x00-\x1f]", p)
            and not re.fullmatch(
                r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", p, re.IGNORECASE
            )
            for p in parts
        )
    )
    if parts[:2] == [ROOT, "profiles"]:
        require(
            len(parts) >= 5
            and re.fullmatch("[a-f0-9]{32}", parts[2])
            and parts[3] in ROOTS
        )
    return parts


def _skip(parts):
    return (
        parts[-1] in OMIT
        or parts[-1].endswith(("-wal", "-shm", "-journal"))
        and Path(parts[-1].rsplit("-", 1)[0]).suffix in SQL
        or any(parts[i : i + 2] == ["music", "cache"] for i in range(len(parts) - 1))
    )


def _roster_stamp(folder):
    stamp = []
    for name in ("lists.json", "lists.json.bak", "lists.json.pending"):
        try:
            stat_result = (folder / name).lstat()
        except FileNotFoundError:
            stamp.append(None)
        else:
            stamp.append((stat_result.st_dev, stat_result.st_ino, stat_result.st_mtime_ns, stat_result.st_size))
    return stamp


def _files(base):
    def visit(folder, depth):
        require(
            depth <= 16 and not folder.is_symlink() and folder.is_dir(),
            "数据目录异常或包含链接。",
        )
        stamp = _roster_stamp(folder) if folder.name == ROOT + "_route" else None
        for path in sorted(folder.iterdir()):
            require(not path.is_symlink(), "数据中含符号链接，请先移除链接后重试。")
            # 临时名单尚未提交，可能在遍历期间被替换或清理。
            if folder.name == ROOT + "_route" and path.name.startswith(".bf-roster-"):
                continue
            if path.is_dir():
                yield from visit(path, depth + 1)
            else:
                regular(path)
                name = path.relative_to(base).as_posix()
                if not _skip(_name(name)):
                    yield name, path
        if stamp is not None:
            require(stamp == _roster_stamp(folder), "备份期间名单发生变化，请重新备份。")

    for key in ROOTS:
        folder = base / key
        if folder.exists() or folder.is_symlink():
            yield from visit(folder, 1)


@contextmanager
def _snapshot_file(path, scratch, checksum):
    if path.name == "state.json" and path.parent.name == "music":
        # 音源令牌不随备份导出，仍把其变更计入本次恢复的有效范围。
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            dest = Path(tmp) / path.name
            require(regular(path).st_size <= 32 * BLOCK)
            raw = path.read_bytes()
            checksum.update(hashlib.sha256(raw).digest())
            state = _json(raw)
            for source in state["config"]["sources"]:
                source["token"] = ""
            _replace_bytes(dest, _encoded(state))
            yield dest
        return
    if path.suffix not in SQL:
        yield path
        return
    require(regular(path).st_size <= MAX_DATA, "单个数据库超出上限。")
    for suffix in ("-wal", "-shm", "-journal"):
        companion = path.with_name(path.name + suffix)
        if companion.exists() or companion.is_symlink():
            regular(companion)
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        dest = Path(tmp) / path.name
        with (
            closing(
                sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2
                )
            ) as src,
            closing(sqlite3.connect(dest)) as out,
        ):
            until = time.monotonic() + 90

            def progress(status, remaining, pages):
                require(
                    time.monotonic() < until and pages <= MAX_DATA // page_size,
                    "数据库正在忙或体积过大，请稍后重试。",
                )

            # 固定 WAL 的读快照，避免复制主文件时漏掉已提交的记录。
            src.execute("BEGIN")
            page_size = src.execute("PRAGMA page_size").fetchone()[0]
            src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            src.backup(out, pages=256, progress=progress, sleep=0.05)
        yield dest


def _metrics():
    return {
        "files": 0,
        "size": 0,
        "accounts": 0,
        "databases": 0,
        "messages": 0,
        "memories": 0,
        "images": 0,
        "art": 0,
        "people": 0,
        "groups": 0,
        "quotes": 0,
        "ledger": 0,
    }


def _inspect(path, info, target=None):
    if path.suffix in SQL:
        info["databases"] += 1
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            until = time.monotonic() + 60
            db.set_progress_handler(lambda: int(time.monotonic() >= until), 20000)
            require(
                not db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view') "
                    "OR (type='table' AND rootpage=0) LIMIT 1"
                ).fetchone()
            )
            require(
                db.execute("PRAGMA quick_check(1)").fetchone() == ("ok",),
                _DAMAGED,
            )
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            for table in ("messages", "memories", "images", "art", "ledger", "quotes"):
                if table in tables:
                    info[table] += db.execute(
                        f"SELECT count(*) FROM {table}"
                    ).fetchone()[0]
            images = "images" in tables and any(
                r[1] == "path" for r in db.execute("PRAGMA table_info(images)")
            )
        if images and target:
            # 历史绝对路径仅允许映射到同档案表情包目录，绝不引用系统文件。
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                for rowid, old in db.execute(
                    "SELECT rowid,path FROM images WHERE path<>''"
                ):
                    leaf = Path(old.replace("\\", "/")).name
                    dest = target.parent / "stickers" / leaf
                    require(leaf not in ("", ".", "..") and ":" not in leaf)
                    db.execute(
                        "UPDATE images SET path=? WHERE rowid=?", (str(dest), rowid)
                    )
                db.commit()
    elif path.name == "lists.json" and path.parent.name == ROOT + "_route":
        require(path.stat().st_size < 32 * BLOCK)
        state = _json(path.read_bytes())
        for key in ("people", "groups"):
            info[key] += len(state.get(key, {}))
    elif path.name == "scopes.json" and path.parent.name == ROOT:
        from ..core.scoped import _MAX, _validate
        require(regular(path).st_size <= _MAX, "群聊或个人例外文件过大，已停止操作。")
        _validate(_json(path.read_bytes()))
    elif path.name == "connections.json" and path.parent.name == ROOT:
        require(path.stat().st_size <= 65536)
        raw = path.read_bytes()
        scope = ConnectionScope.__new__(ConnectionScope)
        scope._load(raw)
        info["accounts"] += len(_json(raw)["profiles"])
    elif path.name == "state.json" and path.parent.name == "music" and target:
        for source in _music(path)["config"]["sources"]:
            require(not source.get("token"), "备份含不允许导入的音源凭据。")
    elif path.name == "care.json" and path.parent.name == ROOT and target:
        require(path.stat().st_size <= 65536)
        state = _json(path.read_bytes())
        state["kinds"] = []
        _replace_bytes(path, _encoded(state))
    elif path.name == "automation.json" and path.parent.name == ROOT and target:
        require(regular(path).st_size < 32 * BLOCK)
        state = _json(path.read_bytes())
        require(type(state) is dict)
        if "flows" in state or "version" in state:
            # 与启动共用校验和停用逻辑。每个档案都在解包暂存区处理，不能只处理当前账号。
            from ..core.automation_store import restore_pause, validate_state
            try:
                validate_state(state)
                restore_pause(state)
            except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                raise PanelError("备份中的自动化规则或工作流异常，未恢复。") from None
        else:
            # 早期精简档案不含版本号。保持原结构，避免给旧档案增加流程权限。
            state["paused"] = True
            for rule in state.get("rules", []):
                rule["enabled"] = False
        _replace_bytes(path, _encoded(state))
    elif path.name == "qstudio.json" and path.parent.name == ROOT + "_qzone" and target:
        require(path.stat().st_size < 32 * BLOCK)
        state = _json(path.read_bytes())
        if state["settings"] is not None:
            state["settings"]["paused"] = True
        for draft in state["drafts"]:
            if draft.get("status") == "scheduled":
                draft["status"] = "paused"
        _replace_bytes(path, _encoded(state))


def _music(path):
    require(regular(path).st_size <= 32 * BLOCK)
    return _json(path.read_bytes())


def retain_music_secrets(root, restored):
    """仅在本机、同一档案和同一来源恢复旧凭据。调用前已校验过本地目录树。"""

    def identity(row):
        return row["key"], row["kind"], row["endpoint"]

    for path in (restored / ROOT).rglob("music/state.json"):
        source = root.parent / path.relative_to(restored)
        if source.exists():
            local = {
                identity(s): s["token"] for s in _music(source)["config"]["sources"]
            }
            data = _music(path)
            for entry in data["config"]["sources"]:
                entry["token"] = local.get(identity(entry), "")
            _replace_bytes(path, _encoded(data))


def _cipher(key):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise PanelError("完整备份需要 cryptography，请补齐依赖后重载。") from None

    return AESGCM(key)


def _header(raw, config):
    # 仅放行已知共用相同帧格式与配置结构的小版本，保留逐字段校验。
    # 上一版要显式列出。VERSION 升到 2.8.0 后，2.7.0、2.6.0、2.5.0、2.4.3、2.4.2、2.4.1、2.4.0 和 2.3.2 的备份仍须能导入和恢复。
    header = _json(raw)
    require(type(header) is dict and set(header) == {"version", "config", "created"})
    require(type(header["created"]) is int)
    require(header["version"] in (VERSION, "3.0.4", "3.0.3", "3.0.2", "3.0.1", "3.0.0", "3.0.0-beta3", "3.0.0-beta2", "3.0.0-beta1", "2.9.22", "2.9.21", "2.9.20", "2.9.19", "2.9.18", "2.9.17", "2.9.16", "2.9.15", "2.9.14", "2.9.13", "2.9.12", "2.9.11", "2.9.10", "2.9.9", "2.9.8", "2.9.7", "2.9.6", "2.9.5", "2.9.4", "2.9.3", "2.9.2", "2.9.1", "2.9.0", "2.8.14", "2.8.13", "2.8.12", "2.8.11", "2.8.10", "2.8.9", "2.8.8", "2.8.7", "2.8.6", "2.8.5", "2.8.4", "2.8.3", "2.8.2", "2.8.1", "2.8.0", "2.7.0", "2.6.0", "2.5.0", "2.4.3", "2.4.2", "2.4.1", "2.4.0", "2.3.2", "2.3.1", "2.3.0", "2.2.0", "2.1.3", "2.1.2", "2.1.1", "2.1.0"), "请先在兼容的白饭版本中恢复。")
    snap = header["config"]
    candidate, changes = _config(config, snap)
    # 旧备份缺少的全局设置沿用当前值，恢复前只提示字段名称，不回传配置内容。
    missing = _FIELDS.keys() - _EXCLUDE - snap["values"].keys() - {"qzone.auto_post"}
    retained = [_FIELDS[name]["name"] for name in sorted(missing)]
    return candidate, {"changes": changes, "retained": retained}


def check_head(data, key, config):
    """在分配上传临时文件之前，要求恢复码能认证完整的第 0 帧。"""
    require(data.startswith(MAGIC))
    raw = data[len(MAGIC):len(MAGIC)+4]
    size = int.from_bytes(raw, "big")
    require(0 < size <= 2 * BLOCK and len(data) == len(MAGIC) + 4 + size + 16)
    frame = _cipher(key).decrypt(bytes(12), data[len(MAGIC)+4:], MAGIC + raw)
    _header(frame, config)


def checked_config(config):
    """磁盘快照为唯一基准。与运行中的提交不一致时拒绝生成备份。"""
    regular(Path(config.config_path))
    return _check_disk(config)


def _damaged(path, scratch):
    """这个库是不是真坏了。占用、权限、磁盘满不算，那些情况照旧停止操作。"""
    if path.suffix not in SQL:
        return False
    try:
        with _snapshot_file(path, scratch, hashlib.sha256()) as copy:
            _inspect(copy, _metrics())
    except sqlite3.DatabaseError as exc:
        return type(exc) is sqlite3.DatabaseError
    except PanelError as exc:
        return str(exc) == _DAMAGED
    return False


def scan(root, config, scratch, stream=None, key=None, salvage=False):
    """salvage 只在聊天数据库坏掉、要从备份恢复时用：坏库只核对指纹，不要求能读。

    可选择同步写入加密包。仅对当前内容做摘要时也使用同样的数据库快照。"""
    checksum, info, names = hashlib.sha256(), _metrics(), set()
    raw = checked_config(config)
    snapshot = _json(raw.decode("utf-8-sig"))
    values = _snapshot(snapshot)
    checksum.update(_encoded(snapshot))
    if stream:
        cipher, index = _cipher(key), 0
        stream.write(MAGIC)

        def frame(raw):
            nonlocal index
            size = len(raw).to_bytes(4, "big")
            stream.write(size)
            stream.write(cipher.encrypt(index.to_bytes(12, "big"), raw, MAGIC + size))
            index += 1
            require(stream.tell() <= MAX_PACKET, "备份体积超出上限。")

        header = _encoded(
            {"config": values, "version": VERSION, "created": int(time.time())}
        )
        require(len(header) <= 2 * BLOCK)
        frame(header)
    for name, source in _files(root.parent):
        require(
            name.casefold() not in names and len(names) < MAX_FILES,
            "文件过多或文件名冲突。",
        )
        names.add(name.casefold())
        if salvage and _damaged(source, scratch):
            with source.open("rb") as f:
                checksum.update(_encoded([name, hashlib.file_digest(f, "sha256").hexdigest()]))
            info["files"] += 1
            info["size"] += regular(source).st_size
            continue
        with _snapshot_file(source, scratch, checksum) as path:
            before = regular(path)
            size = before.st_size
            info["size"] += size
            info["files"] += 1
            require(info["size"] <= MAX_DATA, "备份上限为 4 GiB。")
            _inspect(path, info)
            meta = _encoded([name, size])
            checksum.update(meta)
            if stream:
                frame(meta)
            with path.open("rb") as f:
                require(os.path.samestat(before, os.fstat(f.fileno())))
                left = size
                while left:
                    buf = f.read(min(left, BLOCK))
                    require(
                        len(buf) == min(left, BLOCK), "备份期间有文件变化，请重新备份。"
                    )
                    checksum.update(buf)
                    if stream:
                        frame(buf)
                    left -= len(buf)
            after = regular(path)
            require(
                before.st_mtime_ns == after.st_mtime_ns
                and os.path.samestat(before, after),
                "备份期间有文件变化，请重新备份。",
            )
    require(checked_config(config) == raw, "备份期间设置已变化，请重新预览或备份。")
    if stream:
        frame(b"")
    return checksum.hexdigest(), info, names


def _config(config, snap):
    require(
        set(snap) == {"values", "format", "modules", "omitted"}
        and snap["format"] == 1
        and isinstance(snap["values"], dict)
        and isinstance(snap["omitted"], list)
        and isinstance(snap["modules"], dict)
        and set(snap["modules"]) == set(MODULES)
        and all(type(v) is bool for v in snap["modules"].values())
    )
    candidate = deepcopy(dict(config))
    options = candidate.setdefault("modules", {})
    changes = sum(options.get(k, True) != v for k, v in snap["modules"].items())
    options.update(snap["modules"])
    values = dict(snap["values"])
    if values.get("basic.model_judge") is False and "basic.name_judge" not in values and "basic.name_judge" not in snap["omitted"]:
        values["basic.name_judge"] = False   # 3.0.3 的备份里一个开关管两件事：关着的，叫名那一件也照旧按规则
    for name, value in values.items():
        if name in _GONE:
            continue  # 旧版的备份里有，现在取消了
        require(name in _FIELDS and name not in _EXCLUDE)
        if name == "qzone.auto_post":
            value = False
        _check_value(name, value)
        row = candidate
        *parents, field = name.split(".")
        for part in parents:
            row = row.setdefault(part, {})
        changes += row.get(field, _FIELDS[name]["default"]) != value
        row[field] = value
    # 旧版的备份恢复到新装的插件上：以前写死的习惯、自己调过的门槛照旧
    for name, value, when in (
            ("context.unasked_advice", "不主动给", True), ("context.ask_back", "少问", True),
            ("embed.auto", False, any(snap["values"].get(k, d) != d for k, d in (("embed.threshold", 0.53), ("embed.self_threshold", 0.6))))):
        group, field = name.split(".")
        row = candidate.setdefault(group, {})
        if when and name not in snap["values"] and row.get(field, _FIELDS[name]["default"]) == _FIELDS[name]["default"]:
            row[field] = value
    if "qzone" in candidate:
        candidate["qzone"]["auto_post"] = False
    return candidate, changes


def unpack(source, key, root, config, dest):
    """只写入新建的私有暂存目录。每个块在落地前都要通过认证。"""
    require(
        regular(source).st_size <= MAX_PACKET
        and not dest.exists()
        and not dest.is_symlink()
    )
    dest.mkdir(mode=0o700)
    info, names, digest = _metrics(), set(), hashlib.sha256()
    cipher = _cipher(key)
    with source.open("rb") as f:

        def take(n):
            raw = f.read(n)
            require(len(raw) == n)
            digest.update(raw)
            return raw

        require(take(len(MAGIC)) == MAGIC)
        index = 0

        def frame(cap, exact=False):
            nonlocal index
            raw = take(4)
            size = int.from_bytes(raw, "big")
            require(size == cap if exact else size <= cap)
            out = cipher.decrypt(
                index.to_bytes(12, "big"), take(size + 16), MAGIC + raw
            )
            index += 1
            return out

        candidate, preview = _header(frame(2 * BLOCK), config)
        while entry := frame(8192):
            name, size = _json(entry)
            parts = _name(name)
            require(
                not _skip(parts)
                and name.casefold() not in names
                and len(names) < MAX_FILES
                and type(size) is int
                and 0 <= size <= MAX_DATA - info["size"]
            )
            names.add(name.casefold())
            path = dest.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            info["size"] += size
            info["files"] += 1
            with path.open("xb") as stream:
                while size:
                    buf = frame(min(size, BLOCK), exact=True)
                    stream.write(buf)
                    size -= len(buf)
            _inspect(path, info, root.parent.joinpath(*parts))
        require(not f.read(1))
    require(
        any(
            name.endswith("/" + ROOT + "/baifan_chat.db")
            or name == ROOT + "/baifan_chat.db"
            for name in names
        ),
        "文件缺少白饭聊天数据库，不能作为完整备份恢复。",
    )
    (dest / ROOT).mkdir(mode=0o700, exist_ok=True)
    return digest.hexdigest(), info, names, candidate, preview
