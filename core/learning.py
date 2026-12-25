"""群说法审核。使用原有群记忆编号，审核元数据在同库按群保存。

来源只留本群消息编号与说话人，不复制消息。旧数据和内容被另一路修改过的
条目一律待审。既有的记忆、例句清理与设置备份互不覆盖。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata

from . import memory
from .util import similarity


KINDS = ("meme", "style")
MEME_MODES = ("follow", "review", "understand")
STATES = ("pending", "understand", "allow", "paused", "reject")
MAX_ITEMS = 100
EXAMPLE_TTL = 7 * 86400
STALE = 90 * 86400
_TALK = re.compile(r"[「“『《\"']([^”」』》\"']{1,30})[”」』》\"']")
_BOUNDARY = re.compile(r"指的是|的意思是|表示|指代|用来|[是指：:=]")
_QUOTE = re.compile(r"^〔回「.*?」〕")
_NUMBER = re.compile(r"(?:[1-9][0-9]{0,23}|[A-Za-z0-9]{32})")
REASONS = ("关键词命中 · 只理解", "关键词命中 · 可模仿", "别名命中 · 只理解",
           "别名命中 · 可模仿", "已审核的本群句式")


def normalize(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                   if c.isalnum() or unicodedata.category(c) == "So")


def own_text(text):
    # 引用、转发记录和图片占位符都不算发言者原创。
    if "[转发了一段聊天记录" in text or "[聊天记录]" in text:
        return ""
    return re.sub(r"\[img:[^\]]*\]", " ", _QUOTE.sub("", text)).strip()


def _term(text):
    quote = _TALK.search(text)
    return (quote[1] if quote else _BOUNDARY.split(text)[0] or text).strip()[:30]


def _version(row):
    return hashlib.sha256((row["cat"] + "\0" + row["content"]).encode()).hexdigest()


def load(db, sid):
    raw = db.kv_get("learning:" + sid)
    return json.loads(raw) if raw else dict(collect=True, use=True, floor=0, excluded={}, since={}, audit={})


def save(db, sid, state):
    db.kv_set("learning:" + sid, json.dumps(state, ensure_ascii=False, separators=(",", ":")))


def _last(db, sid):
    return int(db._one("SELECT COALESCE(MAX(id),0) AS last FROM messages WHERE sid=?", (sid,))["last"])


def toggle(db, sid, data, collect, use):
    if collect != data["collect"]:
        # 关闭期间和开启前的积压消息，后续整理也不得补学。
        data["floor"] = _last(db, sid)
    data.update(collect=collect, use=use)


def _group_rows(db, sid, now):
    return db._all(
        """SELECT * FROM memories WHERE subject=? AND scope='public' AND cat IN ('meme','style')
           AND (src='' OR src='panel' OR src=?) AND archived=0
           AND (expires=0 OR expires>?)
           ORDER BY updated DESC, id DESC LIMIT ?""", (sid, sid, now, MAX_ITEMS))


def entries(db, sid, data, now=None):
    """从原库拿正文。拒绝记录不再作为有效记忆，另列在管理员可解除的拒绝名单。"""
    now = time.time() if now is None else now
    results = {}
    for row in _group_rows(db, sid, now):
        key = str(row["id"])
        saved = data["audit"].get(key, {})
        if saved.get("fingerprint") != _version(row):
            saved = {}
        item = dict(id=row["id"], kind=row["cat"], term=_term(row["content"]),
                    meaning=row["content"], scene="", aliases=[], state="pending", refs={},
                    last_used=0, updated=row["updated"], fingerprint=_version(row))
        item.update(saved)
        if (item["state"] in ("understand", "allow") and
                now - (item["last_used"] or item["updated"]) >= STALE):
            item["state"] = "pending"
        results[key] = item
    for key, item in data["audit"].items():
        if item["state"] == "reject":
            results[key] = dict(item)
    return results


def active_count(rows):
    """待审核、已批准、已停用共享容量。拒绝的词和别名只用于防止重复提取。"""
    return sum(item["state"] != "reject" for item in rows.values())


def put(data, item):
    data["audit"][str(item["id"])] = item


def add(db, sid, data, kind, term, meaning, scene, aliases, refs=None):
    text = meaning if term in meaning else (term + (" · " + meaning if meaning else ""))
    mid = db.add_memory(sid, "public", kind, "fact", "long", text[:100],
                        src=sid if refs else "panel")
    row = db.get_memory(mid)
    item = dict(id=mid, kind=kind, term=term, meaning=meaning, scene=scene, aliases=aliases,
                state="pending", refs=refs or {}, last_used=0, updated=row["updated"],
                fingerprint=_version(row))
    put(data, item)
    return item


def _hide(db, mid):
    # 普通记忆搜索也不再看见被拒绝或被撤回的候选。
    db.delete_memory(mid)
    for table in ("origins", "vectors"):
        db._exec(f"DELETE FROM {table} WHERE mem_id=?", (mid,))


def reject(db, data, item):
    _hide(db, item["id"])
    item.update(state="reject", meaning="", scene="", refs={}, updated=time.time(),
                last_used=0, fingerprint="")
    put(data, item)


def exclude(db, sid, data, uid, value, *, user=False):
    """用户自选和管理员排除分开，任何一方不能替另一方解除。"""
    flag = "self" if user else "admin"
    roles = data["excluded"].setdefault(uid, {})
    roles[flag] = value
    if not any(roles.values()):
        del data["excluded"][uid]
        data["since"][uid] = _last(db, sid)
    if not value:
        return
    for key, item in list(entries(db, sid, data).items()):
        refs = item["refs"]
        if uid not in refs:
            continue
        del refs[uid]
        if not refs and item["state"] == "pending":
            _hide(db, item["id"])
            data["audit"].pop(key, None)
            continue
        # 即使有其他人用过，也要重新确认措辞和释义没有混入退出者的个人内容。
        item.update(state="paused" if not refs else "pending", updated=time.time(), last_used=0)
        put(data, item)


def self_choice(db, sid, uid, value):
    if not re.fullmatch(r"g:" + _NUMBER.pattern, sid) or not _NUMBER.fullmatch(uid):
        return "没有识别出本群或你的账号，本次未更改。"
    with db.transaction():
        data = load(db, sid)
        exclude(db, sid, data, uid, value, user=True)
        save(db, sid, data)
        if value:
            return "好，以后在本群不学你的说法了。聊天和已有的个人记忆照旧。"
        if uid in data["excluded"]:
            return "已撤回你的退出选择。管理员仍将你排除在本群学习之外。"
        return "已撤回你的退出选择。之后是否学习仍按本群开关执行。"


def tokens(item):
    return {normalize(s) for s in (item["term"], *item["aliases"])} - {""}


def _matching_sources(rows, sid, data, phrase):
    refs = {}
    for row in rows:
        if row["sid"] != sid or row["is_bot"]:
            continue
        uid = str(row["uid"])
        if uid in data["excluded"] or not _NUMBER.fullmatch(uid):
            continue
        if row["id"] <= max(data["floor"], data["since"].get(uid, 0)):
            continue
        if phrase in normalize(own_text(row["text"])):
            refs[uid] = row["id"]
    return dict(list(refs.items())[-16:])


def collect_page(brain, sid, ops, msg_range):
    """在原整理事务内调用。只接收本页包含真实群友原话的候选，不再请求模型。"""
    if not ops or not msg_range or not re.fullmatch(r"g:" + _NUMBER.pattern, sid):
        return 0
    db = brain.db
    data = load(db, sid)
    if not data["collect"]:
        return 0
    rows = brain._visible_history(db.messages_between(sid, *msg_range, 500))
    known = entries(db, sid, data)
    available = MAX_ITEMS - active_count(known)
    forgotten = db.forgotten_texts(sid)
    touched = False
    count = 0
    for op in ops:
        if (op.get("op") != "add" or op.get("who") != "group" or op.get("cat") not in KINDS or
                not isinstance(op.get("text"), str)):
            continue
        text = " ".join(op["text"].split())[:60]
        term = _term(text)
        phrase = normalize(term)
        if (not phrase or len(phrase) < 2 or "已略去" in text or
                any(similarity(text, v) >= 0.78 for v in forgotten)):
            continue
        refs = _matching_sources(rows, sid, data, phrase)
        if not refs:
            continue
        existing = next((item for item in known.values() if phrase in tokens(item)), None)
        if existing:
            if existing["state"] != "reject":
                existing["refs"].update(refs)
                existing["refs"] = dict(list(existing["refs"].items())[-16:])
                put(data, existing)
                touched = True
            continue
        if count >= available:
            continue
        item = add(db, sid, data, op["cat"], term, text, "", [], refs)
        known[str(item["id"])] = item
        touched = True
        count += 1
    if touched:
        save(db, sid, data)
    return count


def selected(db, gid, text, limit, careful=False, now=None, used=None, *, track=False):
    """只向来源群提供审核通过的内容。最多三条词义，合计不超过 360 字。"""
    if not gid or careful:
        return []
    sid = "g:" + gid
    now = time.time() if now is None else now
    with db.transaction():
        data = load(db, sid)
        if not data["use"]:
            return []
        active = [i for i in entries(db, sid, data, now).values() if i["state"] in ("allow", "understand")]
        query = normalize(text)
        out, budget = [], 360
        limit = min(max(limit, 0), 5)
        # 旧群沿用句式上限。按审核结果使用群梗时仍须命中词或别名，不会抽样。
        mode = data.get("meme_mode", "follow")
        imitate_meme = mode == "review" or (mode == "follow" and limit > 0)
        styles, matches = {}, []
        for item in active:
            enabled = imitate_meme if item["kind"] == "meme" else limit > 0
            can = item["state"] == "allow" and enabled
            term, meaning = item["term"], item["meaning"]
            body = meaning if term in meaning else term + (" · " + meaning if meaning else "")
            if item["scene"]:
                body += "（" + item["scene"] + "）"
            if can and item["kind"] == "style":
                styles[item["id"]] = dict(item, content=body)
                continue
            primary = normalize(term)
            alias = not primary or primary not in query
            length = max((len(s) for s in tokens(item) if s in query), default=0) if alias else len(primary)
            if length:
                matches.append((alias, -length, item, body, can))
        # 主词优先，其次取较长的命中。相同分数保留原来的更新时间顺序。
        for alias, _, item, body, can in sorted(matches, key=lambda x: x[:2]):
            if len(out) >= 3:
                break
            if len(body) > budget:
                continue
            reason = REASONS[int(alias) * 2 + int(can)]
            out.append(dict(item, content=body, reason=reason, imitate=can))
            budget -= len(body)
        for style in memory.recall_style(db, gid, limit, used, now, approved=styles):
            if len(style["content"]) > budget:
                continue
            out.append(dict(style, reason=REASONS[-1], imitate=True))
            budget -= len(style["content"])
        if track and out:
            for item in out:
                if str(item["id"]) in data["audit"]:
                    data["audit"][str(item["id"])]["last_used"] = now
            save(db, sid, data)
        return out
