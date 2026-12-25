"""当前分流实例的会话名单。只编辑已有对象，名单格式和持久化归分流模块负责。"""
import hmac
import json
import secrets

from astrbot.api import logger

from .common import PanelError, redact

_KEY = secrets.token_bytes(32)
_LIST = {"session", "action", "book", "state", "q", "page", "size"}
_SET = {"session", "action", "book", "ids", "on", "revision", "confirm"}
_CONFLICT = "这份名单已变化，请刷新后再操作。"


def _revision(panel, route, book):
    # QQ 指令、自动记入和默认开关也会改变结果，不能只记录面板自己的修改。
    # 代数使同一名单先关再开后，先前打开的页面也必须刷新。
    generation = getattr(panel, "_roster_generation", {}).get(book, 0)
    raw = json.dumps([book, generation, route.default_on(book), route.lists[book]],
                     separators=(",", ":")).encode()
    return hmac.digest(_KEY, raw, "sha256").hex()


def _readonly(route):
    if route._readonly:
        return route._readonly
    # 只读查询不调用会改变分流状态的 _writable。实际提交时 _save_lists 会再次核对。
    try:
        if (route.lists == route._committed
                and route._read(route.list_path, legacy=True) == route._committed):
            return ""
    except (OSError, ValueError, RecursionError):
        pass
    return "名单文件已变化或无法核对，暂时只读。请核对后重载白饭。"


def _list(panel, route, book, data):
    page, size = data.get("page", 1), data.get("size", 20)
    q, state = data.get("q", ""), data.get("state", "all")
    if (not data.keys() <= _LIST or state not in ("all", "on", "off", "default")
            or type(page) is not int or not 1 <= page <= 1_000_000
            or type(size) is not int or not 1 <= size <= 50):
        raise PanelError("名单分页或筛选条件无效。")
    if not isinstance(q, str) or len(q) > 80 or "\0" in q:
        raise PanelError("请输入 80 字以内的名称或号码。")
    q = q.strip().casefold()
    defaults = route.default_on(book)
    entries = route.lists[book]
    names = panel.brain._gnames if book == "groups" else panel.brain.names
    rows = []
    allowed = inherited = 0
    for key, entry in entries.items():
        defaulted = entry["on"] is None
        on = defaults if defaulted else entry["on"]
        allowed += on
        inherited += defaulted
        if ((state == "on" and not on) or (state == "off" and on)
                or (state == "default" and not defaulted)):
            continue
        name = redact(entry.get("name") or names.get(key))[:80]
        if q and q not in key.casefold() and q not in name.casefold():
            continue
        rows.append(dict(id=key, name=name, on=on, defaulted=defaulted))
    total = len(rows)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    reason = _readonly(route)
    return dict(book=book, items=rows[(page - 1) * size:page * size],
                page=page, size=size, pages=pages, total=total,
                stats=dict(total=len(entries), on=allowed, off=len(entries) - allowed,
                           defaulted=inherited),
                default_on=defaults, readonly=bool(reason), notice=reason or route._save_error,
                revision=_revision(panel, route, book))


def _set(panel, route, book, data):
    ids, on = data.get("ids"), data.get("on")
    if (data.keys() != _SET or data.get("confirm") is not True or type(on) is not bool
            or not isinstance(ids, list) or not 1 <= len(ids) <= 50
            or not all(isinstance(k, str) and k and k == k.strip() and "\0" not in k for k in ids)
            or len(set(ids)) != len(ids)):
        raise PanelError("请确认要操作的 1 至 50 个不同对象及目标开关。")
    revision = data["revision"]
    if (not isinstance(revision, str) or not revision.isascii()
            or not hmac.compare_digest(revision, _revision(panel, route, book))):
        raise PanelError(_CONFLICT, "conflict")
    before = route.lists
    entries = before[book]
    if any(key not in entries for key in ids):
        raise PanelError("所选对象已不在名单中，请刷新后再操作。", "conflict")
    reason = _readonly(route)
    if reason:
        raise PanelError(reason, "unavailable")
    updates = {k: dict(entries[k], on=on) for k in ids if entries[k]["on"] is not on}
    if not updates:
        return dict(changed=0, revision=revision, message="所选对象已是这个状态。")

    # 不走指令文本解析。指令可以把数字当成序号，也能新增号码，面板只接受精确 ID。
    # 与分流的指令和 gate 同在一个事件循环，校验到提交之间没有 await。
    route.lists = {**before, book: {**entries, **updates}}
    try:
        saved = route._save_lists()
    except Exception:
        saved = False
    if not saved:
        route.lists = before
        raise PanelError(route._readonly or route._save_error or "名单保存失败，修改未生效。",
                         "unavailable")
    versions = getattr(panel, "_roster_generation", {})
    versions[book] = versions.get(book, 0) + 1
    panel._roster_generation = versions
    logger.info("[白饭·名单] 管理员批量%s %s，共 %d 个对象", "开启" if on else "关闭", book, len(updates))
    label = "个群" if book == "groups" else "个私聊对象"
    return dict(changed=len(updates), revision=_revision(panel, route, book),
                message=f"已{'开启' if on else '关闭'} {len(updates)} {label}，立即生效。")


def roster(panel, data: dict) -> dict:
    """会话和管理员身份由控制台统一校验。模型分流关闭时名单仍然生效。"""
    route = panel.owner.modules.get("route")
    if panel.owner._stopping or panel.owner._blocked or route is None:
        raise PanelError("名单服务不可用，请检查分流模块并重载白饭。", "unavailable")
    book = data.get("book")
    if book not in ("people", "groups"):
        raise PanelError("请选择群聊或私聊名单。")
    if data.get("action") == "list":
        return _list(panel, route, book, data)
    if data.get("action") == "set":
        return _set(panel, route, book, data)
    raise PanelError("不支持此名单操作。")
