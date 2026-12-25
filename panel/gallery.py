"""内置表情图库。只读取插件本地图片，分张传输，不触发识图、下载或 QQ 消息。"""

from __future__ import annotations

import base64
from contextlib import AsyncExitStack
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
import secrets
import time
import unicodedata

from ..core import gallery as rules
from ..core.identity import ACCOUNT_ID
from ..core.stickers import sniff_ext
from . import gallery_media as media
from .common import PanelError, redact


_SIGN = secrets.token_bytes()
_FIELDS = {"category", "descr", "album", "groups", "weight", "private"}
_STATUSES = ("approved", "private", "pending", "deleted")
_LAYOUT = {"albums", "categories", "primary", "fallback", "inbox"}
_BATCH = {"ids", "op", "changes"}
_WRITE = {"confirm", "revision"}
_PARAMS = {
    "list": {"page", "size", "album", "status", "category", "q", "idle", "similar"},
    "manifest": {"revision", "album"},
    "file": {"revision", "id"},
    "preview": {"revision"} | _BATCH,
    "batch": _WRITE | _BATCH | {"token"},
    "upload": _WRITE | _FIELDS | {"bytes", "approve"},
    "restore": _WRITE | {"item", "album"},
    "layout": _WRITE | _LAYOUT,
}


def _require(ok, message="请核对图库参数后再试。"):
    if not ok:
        raise PanelError(message)


def _int(value, lo=0, hi=10):
    _require(type(value) is int and lo <= value <= hi, f"数值应为 {lo} 到 {hi} 的整数。")
    return value


def _bool(value):
    _require(type(value) is bool)
    return value


def _label(value, limit=16, *, empty=False):
    _require(type(value) is str and len(value) <= limit)
    value = value.strip()
    _require(empty or value, "名称不能为空。")
    _require(not any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value) and
             redact(value) == value, "请去掉控制字符或密钥等敏感内容。")
    return value


def _groups(groups):
    _require(type(groups) is list and len(groups) <= 50 and all(
        type(g) is str and ACCOUNT_ID.fullmatch(g) for g in groups
    ), "最多填 50 个群号，支持数字群号或 QQ 官方的 32 位群标识。")
    return list(dict.fromkeys(groups))


def _pack(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _ids(values):
    _require(type(values) is list and 1 <= len(values) <= 100, "一次请选择 1 到 100 张图片。")
    out = [_int(v, 1, 2**63 - 1) for v in values]
    _require(len(out) == len(set(out)), "请勿重复选择同一张图。")
    return out


class _Snapshot:
    """一次操作中的一致视图。使用统计独立更新，不使管理中的批次失效。"""

    def __init__(self, lib):
        self.lib, db = lib, lib.db
        with db.transaction():
            self.layout = rules.layout(lib)
            self.meta = rules.read_meta(db)
            rows = db._all(
                f"SELECT * FROM images WHERE ({rules.ACTIVE}) OR status='rejected' ORDER BY id DESC"
            )
        self.albums = {a["id"]: a for a in self.layout["albums"]}
        self.cats = {c["name"]: c for c in self.layout["categories"]}
        self.rows, self.files, self.items = {}, {}, {}
        self.used = 0
        version = sha256(_pack(self.layout))
        for row in rows:
            i = row["id"]
            props = self.meta.get(i, {})
            status = row["status"]
            if status == "rejected":
                if not props.get("reason"):
                    continue  # 识图自动拦下的内容从未进入管理员图库
                status = "deleted"
            elif status == "approved" and props.get("private"):
                status = "private"
            self.rows[i] = row
            file = self.files[i] = media.local(lib, row["path"]) if status != "deleted" else None
            category = redact(row["category"]) or "其他"
            if status != "deleted":
                self.used += 1
                self.cats.setdefault(category, dict(name=category, weight=1))
            item = self.items[i] = dict(
                id=i, status=status, private=bool(props.get("private")),
                category=category, descr=redact(row["descr"])[:80],
                album=props.get("album", rules.DEFAULT), groups=props.get("groups", []),
                weight=props.get("weight", 1), created=int(row["first_ts"]),
                bytes=file[1] if file else 0, reason=props.get("reason", ""),
            )
            if "resume_weight" in props:
                item["resume_weight"] = props["resume_weight"]
            version.update(_pack([item, file, row["origin"], row["key"]]))
        self.layout["categories"] = list(self.cats.values())
        self.revision = version.hexdigest()

    def check(self, d):
        if self.revision != d.get("revision"):
            raise PanelError("图库已变化，请刷新后再核对。", "conflict")

    def active(self, i):
        item = self.items.get(i)
        _require(item and item["status"] != "deleted", "所选图片不存在或已被删除。")
        return item

    def album(self, key):
        _require(type(key) is str and key in self.albums, "找不到目标图库，请重新选择。")
        return self.albums[key]

    def category(self, value):
        name = _label(value)
        _require(name in self.cats, "没有这个分类，请先在图库设置中添加。")
        return name


def _max_count(lib):
    return max(0, int(lib.cfg("max_count", 300) or 0))


def _browse(view, d):
    lib = view.lib
    size, page = _int(d.get("size", 12), 1, 24), _int(d.get("page", 1), 1, 10**8)
    idle = _int(d.get("idle", 0), 0, 36500)
    similar = _bool(d.get("similar", False))
    status, album, category = (d.get(key, "") for key in ("status", "album", "category"))
    _require(status in ("", *_STATUSES) and type(album) is str and type(category) is str)
    query = _label(d.get("q", ""), 100, empty=True).casefold()
    now, stats = time.time(), rules.usages(lib.db)
    counts = {key: 0 for key in _STATUSES}
    candidates = []
    for i, item in view.items.items():
        item["uses"], item["last_used"] = stats.get(i, [0, 0])
        counts[item["status"]] += 1
        if status and status != item["status"] or album and album != item["album"]:
            continue
        if category and category != item["category"]:
            continue
        if re.fullmatch(r"#[0-9]+", query):
            if query != f"#{i}":
                continue
        elif query and query not in f'#{i} {item["descr"]} {item["category"]}'.casefold():
            continue
        if idle and (item["status"] == "deleted" or
                     (item["last_used"] or item["created"]) > now - idle * 86400):
            continue
        candidates.append(item)

    # 相似只做提示。按当前可见管理范围比对，限制每张图的显示数量。
    signatures = {i: media.signature(file) for i, file in view.files.items() if file}
    def related(i):
        sig = signatures.get(i)
        result = []
        if sig:
            for other, value in signatures.items():
                if i != other and media.similar(sig, value):
                    result.append(other)
                    if len(result) >= 8:
                        break
        return result
    if similar:
        candidates = [item for item in candidates if related(item["id"])]
    total = len(candidates)
    page = min(page, max(1, (total + size - 1) // size))
    items = candidates[(page - 1) * size:page * size]
    for item in items:
        i = item["id"]
        item["thumb"] = media.thumb(view.files[i]) if view.files[i] else ""
        item["similar"] = related(i)
        if item["status"] != "deleted" and not item["thumb"]:
            item["reason"] = "缺图或无法预览"
    return dict(**view.layout, page=page, size=size, total=total, counts=counts, items=items,
                revision=view.revision, max_bytes=media.max_file(lib), max_count=_max_count(lib),
                used=view.used, used_bytes=sum(item["bytes"] for item in view.items.values()), message="")


def _layout(view, d):
    out = dict(albums=[], categories=[])
    albums, cats = d.get("albums"), d.get("categories")
    _require(type(albums) is list and 1 <= len(albums) <= 12, "可设置 1 到 12 个图库。")
    _require(type(cats) is list and 1 <= len(cats) <= 60, "可设置 1 到 60 个分类。")
    for album in albums:
        _require(type(album) is dict and set(album) == {"id", "name", "weight", "groups"})
        i = album["id"]
        _require(type(i) is str and (not i or i in view.albums or re.fullmatch(r"a[0-9]{1,20}", i)))
        i = i or "a" + str(secrets.randbits(60))
        name = _label(album["name"], 24)
        _require(all(a["id"] != i and a["name"] != name for a in out["albums"]), "请勿重复添加同名图库。")
        out["albums"].append(dict(id=i, name=name, groups=_groups(album["groups"]),
                                  weight=_int(album["weight"])))
    for cat in cats:
        _require(type(cat) is dict and set(cat) == {"name", "weight"})
        name = _label(cat["name"])
        _require(all(c["name"] != name for c in out["categories"]), "请勿重复添加同名分类。")
        out["categories"].append(dict(name=name, weight=_int(cat["weight"])))
    ids = {a["id"] for a in out["albums"]}
    names = {c["name"] for c in out["categories"]}
    _require(rules.DEFAULT in ids and "其他" in names, "请保留默认图库和「其他」分类。")
    for item in view.items.values():
        if item["status"] != "deleted":
            _require(item["category"] in names and item["album"] in ids,
                     "仍有图片的图库或分类不能移除，请先移动图片。")
    _require(type(d.get("inbox")) is str and d["inbox"] in ("", *ids), "请选择有效的待审入口。")
    selection = dict(primary=d.get("primary"), fallback=d.get("fallback"))
    try:
        rules.validate_binding(out["albums"], selection)
    except ValueError as exc:
        raise PanelError(str(exc)) from None
    out.update(**selection, inbox=d["inbox"])
    rules.save_layout(view.lib, out)
    return dict(message="图库设置已保存。")


def _changes(view, item, values):
    _require(type(values) is dict and not (values.keys() - _FIELDS))
    fields = {k: values.get(k, item.get(k)) for k in _FIELDS}
    fields["category"] = view.category(fields["category"])
    fields["descr"] = _label(fields["descr"], 80, empty=True)
    fields["private"] = _bool(fields["private"])
    fields["groups"] = _groups(fields["groups"])
    fields["weight"] = _int(fields["weight"])
    _require(not fields["private"] or not fields["groups"], "私聊专用图请先清空群号限制。")
    view.album(fields["album"])
    return fields


def _batch(view, d):
    ids, op = _ids(d.get("ids")), d.get("op")
    changes = d.get("changes", {})
    _require(op in ("approve", "reject", "delete", "edit", "pending", "pause", "resume"))
    _require(type(changes) is dict and bool(changes) == (op == "edit"))
    edits, items = {}, []
    for i in ids:
        item = view.active(i)
        if op in ("approve", "reject"):
            _require(item["status"] == "pending", "只能通过或拒绝待审图片。")
        if op == "approve":
            _require(view.files[i], f"#{i} 找不到原图，不能通过。")
        if op in ("pause", "resume"):
            # 权限信息缺失的图库图不能凭一次暂停重新获得默认公开权限。
            _require(view.rows[i]["origin"] != "gallery" or view.meta.get(i),
                     "该图缺少权限记录，请先核对图库和使用范围。")
            if op == "pause":
                _require("resume_weight" not in item and item["weight"] > 0, "该图已暂停使用。")
            else:
                _require("resume_weight" in item, "该图没有可恢复的暂停记录。")
                _int(item["resume_weight"], 1, 10)
        if op == "edit":
            edits[i] = _changes(view, item, changes)
            _require("resume_weight" not in item or edits[i]["weight"] == 0,
                     "所选图片中有已暂停的表情，请先恢复再调整权重。")
        items.append({key: item[key] for key in ("id", "category", "descr")})
    token = hmac.new(_SIGN, _pack([view.revision, ids, op, edits]), "sha256").hexdigest()
    if d["action"] == "gallery_preview":
        return dict(count=len(ids), bytes=sum(view.items[i]["bytes"] for i in ids),
                    items=items, token=token, revision=view.revision)
    _require(type(d.get("token")) is str and d["token"].isascii() and
             hmac.compare_digest(d["token"], token), "操作内容已经变化，请重新预览。")
    return ids, edits


def _apply_batch(view, d, prepared):
    lib, db = view.lib, view.lib.db
    ids, edits = _batch(view, d)
    op = d["op"]
    back = 0
    for i in ids:
        row, item = view.rows[i], view.items[i]
        if op in ("reject", "delete"):
            rules.reject(lib, row, "已拒绝" if op == "reject" else "已删除", prepared.get(i))
            continue
        fields = {}
        if op in ("pause", "resume"):
            meta = dict(view.meta.get(i, {}))
            if op == "pause":
                meta.update(weight=0, resume_weight=item["weight"])
            else:
                meta["weight"] = meta.pop("resume_weight")
            rules.save_meta(db, i, meta)
        if op == "approve":
            fields.update(status="approved", category=item["category"])
            rules.save_meta(db, i, {**view.meta.get(i, {}), "sha256": prepared[i]})
            if row["origin"] == "unknown":
                fields.update(origin="manual", url="", seen=0)
        if op == "pending":
            fields.update(status="pending")
        if op == "edit":
            edit = edits[i]
            if item["private"] and not edit["private"] and row["status"] == "approved":
                fields.update(status="pending")
                back += 1
            # 将受限图从旧版公开表情查询和全局描述缓存隔离；降级也不会变成公共图。
            if edit["private"] or edit["groups"] or edit["album"] != rules.DEFAULT:
                fields.update(origin="gallery", url="", seen=0)
            fields.update(category=edit.pop("category"), descr=edit.pop("descr"), tried=2)
            rules.save_meta(db, i, {**view.meta.get(i, {}), **edit})
        db.set_image(row["key"], **fields)
        lib.cache.pop(row["key"], None)
        lib.cats.pop(row["key"], None)
    if op in ("pause", "resume"):
        verb = "暂停使用" if op == "pause" else "恢复原权重"
        return dict(message=f"{len(ids)} 张表情已{verb}，审核状态和使用范围不变。")
    msg = f"已处理 {len(ids)} 张图片。"
    if back:
        msg += f"解除私聊专用的 {back} 张图片已回到待审。"
    return dict(message=msg)


def _manifest(view, d):
    album = d.get("album", "")
    if album != "":
        view.album(album)
    return dict(revision=view.revision, albums=[view.albums[album]] if album else list(view.albums.values()),
                categories=list(view.cats.values()),
                ids=[i for i, item in view.items.items() if item["status"] != "deleted"
                     and (not album or item["album"] == album)])


def _backup(view, d):
    i = _int(d.get("id"), 1, 2**63 - 1)
    item = view.active(i)
    album = view.album(item["album"])
    blob = media.read(view.files[i])
    media._frame(blob, verify_all=True)
    out = {k: item[k] for k in _FIELDS}
    out.update(album=album["name"], sha256=sha256(blob).hexdigest(),
               bytes=base64.b64encode(blob).decode("ascii"))
    # 导入到别的图库也不能绕过源图库的群限制。无交集或暂停时保持停用。
    if album["groups"]:
        groups = [g for g in album["groups"] if not item["groups"] or g in item["groups"]]
        if not groups or item["private"]:
            out["weight"] = 0
        else:
            out["groups"] = groups
    if not album["weight"] or not view.cats[item["category"]]["weight"]:
        out["weight"] = 0
    if not rules.remember_export(view.lib.db, view.rows[i], out["sha256"]):
        raise PanelError("原图已被撤回，请刷新图库。", "conflict")
    return dict(item=out)


def _prepare_upload(view, d):
    restore = d["action"] == "gallery_restore"
    if restore:
        incoming = d.get("item")
        _require(type(incoming) is dict and set(incoming) == _FIELDS | {"bytes", "sha256"},
                 "请提供完整的白饭图库备份图片。")
        target = d.get("album", "")
        if target == "":
            target = next((a["id"] for a in view.albums.values() if a["name"] == incoming["album"]), "")
        values = {**incoming, "album": target}
    else:
        values = dict(d)
    blob = media.decode(view.lib, values.get("bytes"))
    digest = sha256(blob).hexdigest()
    if restore:
        _require(digest == values["sha256"], "图片校验不通过，已停止导入这张图。")
    fields = _changes(view, dict(album=rules.DEFAULT, category="其他", private=False,
                                 groups=[], weight=1, descr=""),
                      {k: values[k] for k in _FIELDS if k in values})
    duplicate = any(f and f[1] == len(blob) and media.digest(f) == digest for f in view.files.values())
    approve = not restore and _bool(d.get("approve", False))
    return blob, digest, fields, duplicate, approve


def _admit(view, prepared, created):
    blob, digest, fields, duplicate, approve = prepared
    lib, db = view.lib, view.lib.db
    key = "gallery:" + digest
    if rules.blocked(db, digest):
        return dict(skipped=True, message="这张图已被拒绝或删除，已跳过。")
    if duplicate or db.get_image(key):
        return dict(skipped=True, message="已有相同图片，已跳过。")
    _require(view.used < _max_count(lib), "图库已满，请先清理或提高收录张数上限。")
    _require(not lib.dir.is_symlink(), "图库路径异常。")
    path = lib.dir / ("manual_" + secrets.token_hex(16) + sniff_ext(blob[:16]))
    now = time.time()
    with path.open("xb") as out:
        created.append(path)
        out.write(blob)
    db._exec(
        "INSERT INTO images (key,path,is_sticker,descr,category,status,tried,first_ts,last_ts,origin) "
        "VALUES (?,?,1,?,?,?,2,?,?,'gallery')",
        (key, str(path), fields.pop("descr"), fields.pop("category"),
         "approved" if approve else "pending", now, now),
    )
    i = db.get_image(key)["id"]
    rules.save_meta(db, i, {**fields, "sha256": digest})
    return dict(skipped=False, id=i, message=f"#{i} 已通过。" if approve else f"#{i} 已加入待审。")


def _prepare_batch(view, d):
    ids, _ = _batch(view, d)
    digests = {}
    for i in ids:
        file = view.files[i]
        if not file:
            continue
        if d["op"] == "approve":
            media._frame(media.read(file), verify_all=True)
        if d["op"] in ("reject", "delete", "approve"):
            digests[i] = (media.digest(file) if file[1] <= media.MAX_FILE
                          else rules.digest_file(file[0]))
    return digests


def _dispatch(lib, d, action):
    view = _Snapshot(lib)
    if action == "list":
        return _browse(view, d)
    view.check(d)
    if action == "preview":
        return _batch(view, d)
    if action == "manifest":
        return _manifest(view, d)
    if action == "file":
        return _backup(view, d)
    # 图片解码和摘要计算放在事务之外，避免阻塞其他会话对数据库的访问。
    if action == "batch":
        prepared = _prepare_batch(view, d)
    elif action != "layout":
        prepared = _prepare_upload(view, d)
    created = []
    try:
        with lib.db.transaction():
            view = _Snapshot(lib)
            view.check(d)
            if action == "layout":
                result = _layout(view, d)
            elif action == "batch":
                if d["op"] == "approve":
                    _require(not any(rules.blocked(lib.db, sha) for sha in prepared.values()),
                             "其中有图片曾被拒绝或删除，不能重新通过。")
                result = _apply_batch(view, d, prepared)
            else:
                result = _admit(view, prepared, created)
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    if action == "batch" and d["op"] in ("delete", "reject"):
        failed = 0
        for i in d["ids"]:
            file = view.files[i]
            if not file:
                failed += int(bool(view.rows[i]["path"]))
                continue
            try:
                if file == media.local(lib, file[0]) and not lib.db._one(
                        "SELECT id FROM images WHERE path=? LIMIT 1", (file[0],)):
                    Path(file[0]).unlink(missing_ok=True)
                else:
                    failed += 1
            except OSError:
                failed += 1
        if failed:
            result["message"] += f"其中 {failed} 张文件缺失、被占用或已变动，未确认清除原文件。"
    result["revision"] = _Snapshot(lib).revision
    return result


async def gallery(brain, data):
    """由控制台校验管理会话和请求大小。与群收录、命令审核按图片互斥。"""
    lib = brain.stickers
    action = str(data.get("action", "")).removeprefix("gallery_")
    _require(action in _PARAMS and data["action"] == "gallery_" + action and
             set(data) <= (_PARAMS[action] | {"action", "session"}))
    if "confirm" in _PARAMS[action]:
        _require(data.get("confirm") is True, "请先核对并确认操作。")
    async with AsyncExitStack() as held:
        if action == "batch":
            ids = _ids(data.get("ids"))
            rows = await lib.db.run(lib.db._all,
                                    "SELECT key FROM images WHERE id IN (" + ",".join("?" * len(ids)) + ")",
                                    tuple(ids))
            indexes = {hash(r["key"]) % len(lib._locks) for r in rows}
            for n in sorted(indexes):
                await held.enter_async_context(lib._locks[n])
        result = await lib.db.run(_dispatch, lib, data, action)
        if action in ("layout", "batch", "upload", "restore"):
            brain._cats_cache = (0.0, [])
        return result
