"""表情图库的本地规则、抽选范围和审核记录。只存 SQLite，配置预设不包含图片或权限。"""

from __future__ import annotations

import hashlib
import json
import stat
import time
from pathlib import Path

_LAYOUT = "gallery:layout"
_META = "gallery:item:"
_USED = "gallery:used:"
_DELETED = "gallery:deleted:"
_EXPORTED = "gallery:exported:"
DEFAULT = "default"
ACTIVE = "status IN ('approved','pending') AND origin IN ('group','manual','unknown','gallery')"


def _save(db, key, value):
    db.kv_set(key, json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def layout(lib):
    saved = lib.db.kv_get(_LAYOUT)
    if saved:
        return json.loads(saved)
    return {
        "albums": [dict(id=DEFAULT, name="默认图库", groups=[], weight=1)],
        "categories": [dict(name=c, weight=1) for c in dict.fromkeys((*lib.categories(), "其他"))],
        "primary": "", "fallback": "", "inbox": "",
    }


def save_layout(lib, data):
    _save(lib.db, _LAYOUT, data)


def choices(brain):
    return [dict(id=a["id"], name=a["name"]) for a in layout(brain.stickers)["albums"]]


def binding(brain):
    data = layout(brain.stickers)
    return dict(primary=data["primary"], fallback=data["fallback"])


def validate_binding(albums, selection):
    if type(selection) is not dict or set(selection) != {"primary", "fallback"}:
        raise ValueError("请选择主图库和备用图库。")
    primary, fallback = selection["primary"], selection["fallback"]
    ids = [a["id"] for a in albums]
    if any(type(i) is not str or i and i not in ids for i in (primary, fallback)):
        raise ValueError("绑定的图库已经不存在，请重新选择。")
    if fallback and (not primary or primary == fallback):
        raise ValueError("请为备用图库选择一个不同的主图库。")


def bind(brain, selection):
    lib = brain.stickers
    with lib.db.transaction():
        data = layout(lib)
        validate_binding(data["albums"], selection)
        data.update(selection)
        save_layout(lib, data)


def read_meta(db):
    return {int(k[len(_META):]): json.loads(v) for k, v in db.kv_prefix(_META).items()}


def meta(db, image_id):
    return json.loads(db.kv_get(_META + str(image_id)) or "{}")


def save_meta(db, image_id, values):
    _save(db, _META + str(image_id), values)


def usages(db):
    return {int(k[len(_USED):]): json.loads(v) for k, v in db.kv_prefix(_USED).items()}


def used(db, image_id):
    """只在收到 QQ 图片发送成功回报后记一次。使用次数不参与管理界面的版本校验。"""
    with db.transaction():
        key = _USED + str(image_id)
        n, _ = json.loads(db.kv_get(key) or "[0,0]")
        _save(db, key, [n + 1, time.time()])


def blocked(db, digest):
    return bool(digest and db.kv_get(_DELETED + digest))


def remember_export(db, row, digest):
    """已备份的旧群图即便以后丢失原文件，也能按摘要阻止旧备份恢复。"""
    with db.transaction():
        current = db.get_image_by_id(row["id"])
        if not current or current["status"] not in ("approved", "pending") or current["path"] != row["path"]:
            return False
        key = _EXPORTED + str(row["id"])
        if db.kv_get(key) != digest:
            db.kv_set(key, digest)
        return True


def reject(lib, row, reason, digest=""):
    """调用方持有事务，在原图不可用时也保留上次已验证的摘要。"""
    db = lib.db
    details = meta(db, row["id"])
    for sha in {digest, details.get("sha256"), db.kv_get(_EXPORTED + str(row["id"]))}:
        if sha:
            db.kv_set(_DELETED + sha, "1")
    # 审核历史只留编号、原分类和决定。移除原始链接、描述、群号和文件路径。
    save_meta(db, row["id"], {"reason": reason})
    db.set_image(row["key"], status="rejected", path="", descr="", url="", vision_ok=0)
    lib.cache.pop(row["key"], None)
    lib.cats.pop(row["key"], None)


def owned_file(lib, path):
    """聊天时复核目标，仅支持图库目录和历史版数据根目录中的图片。"""
    if not path or lib.dir.is_symlink():
        return False
    try:
        file = Path(path)
        if file.suffix.lower() not in (".gif", ".jpg", ".jpeg", ".webp", ".png"):
            return False
        if file.parent.resolve() not in (lib.dir.resolve(), lib.dir.parent.resolve()):
            return False
        st = file.lstat()
        return stat.S_ISREG(st.st_mode) and st.st_nlink == 1
    except (OSError, ValueError, RuntimeError):
        return False


def digest_file(path):
    if not path:
        return ""
    try:
        file = Path(path)
        if file.is_symlink() or not file.is_file():
            return ""
        with file.open("rb") as source:
            digest = hashlib.sha256()
            for chunk in iter(lambda: source.read(262144), b""):
                digest.update(chunk)
            return digest.hexdigest()
    except OSError:
        return ""


def count(lib):
    return lib.db._one(f"SELECT COUNT(*) AS n FROM images WHERE {ACTIVE}")["n"]


def admit(lib, key, status, **fields):
    """已下载的群图在正式入库前复核最新的入口设置。"""
    db = lib.db
    current = db.get_image(key)
    path = fields.get("path") or current["path"]
    sha = digest_file(path) if owned_file(lib, path) else ""
    with db.transaction():
        row = db.get_image(key)
        if row["status"] == "rejected" or not sha or blocked(db, sha):
            db.set_image(key, status="rejected", path="", url="", descr="", vision_ok=0)
            lib.cache.pop(key, None)
            lib.cats.pop(key, None)
            return "rejected"
        data = layout(lib)
        if row["status"] == "seen":
            if count(lib) >= max(int(lib.cfg("max_count", 300) or 0), 0):
                db.set_image(key, path="")
                return "full"
            if inbox := data["inbox"]:
                save_meta(db, row["id"], {"album": inbox})
                status = "pending"
        db.set_image(key, status=status, **fields)
        return status


def _allowed(groups, gid):
    return not groups or bool(gid and gid in groups)


def review_rows(lib, gid, review):
    db = lib.db
    with db.transaction():
        bucket = "review" if review and gid == "" else "pending"
        rows = db.list_images(bucket, -1)
        if gid == "":
            return rows
        data, metadata = layout(lib), read_meta(db)
        visible = {a["id"] for a in data["albums"] if _allowed(a["groups"], gid)}
    out = []
    for row in rows:
        props = metadata.get(row["id"], {})
        if not props.get("private") and _allowed(props.get("groups"), gid) and (
                props.get("album", DEFAULT) in visible):
            out.append(row)
    return out


def may_review(lib, row, gid):
    # 管理员私聊允许按编号复核旧图；群聊只展示该群有权看到的内容。
    if gid == "":
        return True
    if row["origin"] == "unknown":
        return False
    details = meta(lib.db, row["id"])
    if row["origin"] == "gallery" and not details:
        return False
    if details.get("private") or not _allowed(details.get("groups"), gid):
        return False
    album = details.get("album", DEFAULT)
    return any(a["id"] == album and _allowed(a["groups"], gid) for a in layout(lib)["albums"])


def eligible(lib, gid, image_id=None, only_album=""):
    """先按会话权限、审核结果和图库绑定筛选，再让业务逻辑按语义匹配。

    空串表示私聊，None 表示未知会话（仅公共图）。绑定两套图库时其他库一律不参与。
    """
    db = lib.db
    with db.transaction():
        data = layout(lib)
        where = "" if image_id is None else " AND id=?"
        rows = db._all(
            "SELECT images.*, kv.value AS gallery_rule FROM images "
            "LEFT JOIN kv ON kv.key='gallery:item:'||images.id WHERE status='approved' "
            "AND origin IN ('group','manual','unknown','gallery')" + where + " ORDER BY id",
            () if image_id is None else (image_id,),
        )
    ids = [a["id"] for a in data["albums"]]
    if data["primary"]:
        ids = [data["primary"], data["fallback"]]
    if only_album:
        ids = [only_album] if only_album in ids else []
    albums = {a["id"]: a for a in data["albums"] if a["id"] in ids and _allowed(a["groups"], gid)}
    weights = {c["name"]: c["weight"] for c in data["categories"]}
    pool = []
    for row in rows:
        info = json.loads(row["gallery_rule"] or "{}")
        if row["origin"] == "gallery" and not info:
            continue  # 权限不明，禁止退回公共默认值
        # 暂停时同时写零权重供旧版识别。只要保留了暂停记录，普通编辑不能恢复发送。
        if "resume_weight" in info:
            continue
        if (info.get("private") and gid != "") or not _allowed(info.get("groups"), gid):
            continue
        album = albums.get(info.get("album", DEFAULT))
        if not album:
            continue
        weight = info.get("weight", 1) * album["weight"] * weights.get(row["category"] or "其他", 1)
        if weight > 0:
            pool.append(dict(row, priority=ids.index(album["id"]), weight=weight))
    return pool, list(weights)
