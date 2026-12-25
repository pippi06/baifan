"""本群常用说法。由 memory 管理接口验证登录态和本次插件会话。"""
import hmac
import json
import re
import secrets
import time

from ..core import learning as book
from ..core.identity import ACCOUNT_ID, GROUP_ID
from .common import PanelError, redact
from .probe import known_session, _allowed


_KEY = secrets.token_bytes(32)
_PARAMS = {
    "learn_list": set(),
    "learn_settings": {"collect", "use", "meme_mode"},
    "learn_exclude": {"uid", "exclude"},
    "learn_review": {"id", "state", "meaning", "scene", "aliases"},
    "learn_batch": {"ids", "state"},
    "learn_add": {"kind", "term", "meaning", "scene", "aliases"},
}


def _revision(sid, data, rows):
    # 日常命中时间不导致每次读写统计都和管理员操作冲突。
    check = [sid, {k: v for k, v in data.items() if k != "audit"},
             {k: {a: b for a, b in item.items() if a != "last_used"} for k, item in rows.items()}]
    return hmac.digest(_KEY, json.dumps(check, sort_keys=True).encode(), "sha256").hex()


def _text(value, limit, *, required=False):
    if not isinstance(value, str) or "\0" in value:
        raise PanelError("说法、释义和使用场景需要填写文字。")
    value = " ".join(value.split())
    if len(value) > limit or (required and not book.normalize(value)):
        raise PanelError(f"请填写有效文字，最多 {limit} 字。")
    if redact(value) != value or "〔已隐藏〕" in value:
        raise PanelError("请移除密钥和隐藏标记。")
    return value


def _fields(data, rows, old=None):
    old = old or {}
    term = _text(old.get("term", data.get("term")), 30, required=True)
    meaning = _text(data.get("meaning", old.get("meaning", "")), 60)
    scene = _text(data.get("scene", old.get("scene", "")), 40)
    aliases = data.get("aliases", old.get("aliases", []))
    if not isinstance(aliases, list) or len(aliases) > 5:
        raise PanelError("最多可设置五个别名。")
    aliases = [_text(v, 20, required=True) for v in aliases]
    keys = {book.normalize(name) for name in [term, *aliases]}
    if len(keys) != 1 + len(aliases) or any(
            keys & book.tokens(item) for item in rows.values() if item.get("id") != old.get("id")):
        raise PanelError("本群已有这个说法或别名，请先查看原有条目和拒绝名单。")
    return dict(term=term, meaning=meaning, scene=scene, aliases=aliases)


def _examples(brain, sid, state, rows):
    """一次批量回查仍然可见的同群近七日消息。没有原文时不猜测来源。"""
    mids = {mid for row in rows.values() for mid in row["refs"].values()}
    messages = {}
    while mids:
        batch = list(mids)[:400]
        mids.difference_update(batch)
        marks = ",".join("?" * len(batch))
        original = brain.db._all(
            "SELECT * FROM messages WHERE sid=? AND is_bot=0 AND ts>=? AND id IN (" + marks + ")",
            (sid, time.time() - book.EXAMPLE_TTL, *batch))
        messages.update({r["id"]: r for r in brain._visible_history(original)})
    out = []
    for item in rows.values():
        sources = []
        for uid, mid in sorted(item["refs"].items(), key=lambda kv: -kv[1]):
            r = messages.get(mid)
            if not r or r["uid"] != uid or uid in state["excluded"]:
                continue
            text = redact(book.own_text(r["text"]))
            if not any(t in book.normalize(text) for t in book.tokens(item)):
                continue
            index = max(0, text.casefold().find(item["term"].casefold()) - 12)
            sources.append(dict(uid=uid, ts=r["ts"], text=text[index:index + 56]))
            if len(sources) == 3:
                break
        safe = {k: item[k] for k in ("id", "state", "kind", "last_used", "updated")}
        safe.update({name: redact(item[name]) for name in ("term", "meaning", "scene")})
        safe.update(aliases=[redact(a) for a in item["aliases"]], sources=sources,
                    legacy=str(item["id"]) not in state["audit"])
        out.append(safe)
    return out


def _batch(db, state, rows, data):
    ids, decision = data.get("ids"), data.get("state")
    if (decision not in ("understand", "allow", "reject") or not isinstance(ids, list)
            or not 1 <= len(ids) <= book.MAX_ITEMS
            or any(type(mid) is not int or str(mid) not in rows for mid in ids)
            or len(set(ids)) != len(ids)):
        raise PanelError("请选择本群的待审核说法和批量审核结果。")
    chosen = [rows[str(mid)] for mid in ids]
    if any(item["state"] != "pending" for item in chosen):
        raise PanelError("批量操作仅适用于待审核的说法，请重新选择。")
    # 先逐条校验原内容，再于同一事务内写入。不接受前端提交的替换文本。
    for item in chosen:
        if decision != "reject":
            try:
                item.update(_fields({}, rows, item))
            except PanelError as exc:
                raise PanelError(f"#{item['id']} 请单独审核。{exc}") from exc
    for item in chosen:
        if decision == "reject":
            book.reject(db, state, item)
        else:
            item.update(state=decision, updated=time.time(), last_used=0)
            book.put(state, item)
    return f"已审核本群 {len(chosen)} 条说法。"


def _write(brain, sid, state, rows, data):
    db = brain.db
    action = data["action"]
    if action == "learn_settings":
        if any(type(data.get(k)) is not bool for k in ("collect", "use")):
            raise PanelError("请核对本群收集和使用开关。")
        if "meme_mode" in data:
            if data["meme_mode"] not in book.MEME_MODES:
                raise PanelError("请选择本群的群梗模仿方式。")
            state["meme_mode"] = data["meme_mode"]
        book.toggle(db, sid, state, data["collect"], data["use"])
        return "已更新本群学习开关。"
    if action == "learn_exclude":
        uid, value = data.get("uid"), data.get("exclude")
        if (not isinstance(uid, str) or not ACCOUNT_ID.fullmatch(uid) or type(value) is not bool):
            raise PanelError("请核对 QQ 号或官方用户标识和排除操作。")
        roles = state["excluded"].get(uid, {})
        if not value and roles.get("self") and not roles.get("admin"):
            raise PanelError("本人选择了退出，只有本人可以重新加入。")
        book.exclude(db, sid, state, uid, value)
        if not value and roles.get("self"):
            return "管理员排除已解除，仍保留本人退出选择。"
        return "已更新本群学习排除名单。"
    if action == "learn_batch":
        return _batch(db, state, rows, data)
    if action == "learn_add":
        if data.get("kind") not in book.KINDS or book.active_count(rows) >= book.MAX_ITEMS:
            raise PanelError("请核对类型。每群最多保留 100 条说法。")
        book.add(db, sid, state, data["kind"], **_fields(data, rows))
        return "已加入本群待审核列表。"
    mid, decision = data.get("id"), data.get("state")
    if type(mid) is not int or str(mid) not in rows or decision not in book.STATES:
        raise PanelError("请重新选择本群的说法和审核结果。")
    item = rows[str(mid)]
    if item["state"] == "reject":
        if decision != "pending":
            raise PanelError("请先解除拒绝，再重新审核。")
        if book.active_count(rows) >= book.MAX_ITEMS:
            raise PanelError("本群说法已满 100 条，请先腾出一个位置，再解除拒绝。")
        del state["audit"][str(mid)]
        book.add(db, sid, state, item["kind"], item["term"], "", "", item["aliases"])
        return "已解除拒绝，请重新核对含义和使用范围。"
    if decision == "reject":
        book.reject(db, state, item)
        return "已拒绝本群的这条说法和别名。"
    item.update(_fields(data, rows, item), state=decision, updated=time.time(), last_used=0)
    book.put(state, item)
    return "已保存本群审核结果。"


async def learning(brain, data):
    action, sid = data.get("action"), data.get("sid")
    if not isinstance(action, str) or action not in _PARAMS:
        raise PanelError("未知的学习操作。")
    if not isinstance(sid, str) or not GROUP_ID.fullmatch(sid):
        raise PanelError("请选择有记录的群聊。")
    write = action != "learn_list"
    fields = {"action", "sid", "session"} | _PARAMS[action]
    if write:
        fields |= {"confirm", "revision"}
        if data.get("confirm") is not True:
            raise PanelError("请先确认本次更改。")
    if set(data) - fields:
        raise PanelError("本次请求含有不支持的字段。")

    def run():
        db = brain.db
        if brain.closed or db._closing:
            raise PanelError("白饭正在重载，请稍后再试。", "offline")
        with db.transaction():
            policy = brain._read_policy(brain._route_path)
            if not policy or not _allowed(brain, policy, sid) or not known_session(db, sid):
                raise PanelError("请选择有记录的群聊。")
            state = book.load(db, sid)
            rows = book.entries(db, sid, state)
            result = {}
            if write:
                rev = data.get("revision")
                if (not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{64}", rev) or
                        not hmac.compare_digest(rev, _revision(sid, state, rows))):
                    raise PanelError("本群说法已变化，请刷新后再试。", "conflict")
                result["message"] = _write(brain, sid, state, rows, data)
                book.save(db, sid, state)
                rows = book.entries(db, sid, state)
            items = _examples(brain, sid, state, rows)
            if policy != brain._read_policy(brain._route_path) or not _allowed(brain, policy, sid):
                raise PanelError("会话状态已变化，请重新选择。", "conflict")
            return dict(sid=sid, revision=_revision(sid, state, rows), collect=state["collect"],
                        meme_mode=state.get("meme_mode", "follow"),
                        use=state["use"], style_limit=min(5, max(brain.ci("memory", "style_limit", 0), 0)),
                        items=items, active_count=book.active_count(rows), max_items=book.MAX_ITEMS,
                        excluded=[{"uid": uid, "self": bool(roles.get("self")),
                                   "admin": bool(roles.get("admin"))}
                                  for uid, roles in state["excluded"].items()], **result)

    return await brain.db.run(run)
