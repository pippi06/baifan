"""小世界、日程这些「她自己的日子」归哪个人格。

换了 AstrBot 人格，旧人格的店名、同事、今天的安排不能接着当成新人格的（自动说说还会公开发）。
换的时候把旧的整份收起来，换回来原样放回，什么都不删。"""

from __future__ import annotations

import hashlib
import json
import time

from . import agenda, life

NOW = "life_owner:now"       # {name 现在归谁, mark 人设原文的摘要, world 设置页那份小世界归谁, fixed 那份的摘要, was, at}
KEPT = "life_owner:kept:"    # 收起来的一份：{name, ids 记忆编号, days 日程原样, plans 只定了几段还没排完的日子}
KEEP_DAYS = 40
NOTE_SECONDS = 3 * 86400


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def read(db) -> dict:
    try:
        doc = json.loads(db.kv_get(NOW, "") or "{}")
        return doc if isinstance(doc, dict) and isinstance(doc.get("name", ""), str) else {}
    except ValueError:
        return {}


def _key(name: str) -> str:
    return KEPT + digest(name)


def _halves(who: str) -> tuple[str, str]:
    name, _, word = (who or "").partition("|")
    return name, word


def _moved(was: str, who: str, text: str = "") -> bool:
    """名字或性别两边都认得出、又不一样，才是换了人。删掉一句「男生」、换个写法认不出名字的不算；
    「小桃」和「林小桃」是一个人；原来的名字还写在现在的人设里的，也不算换人。"""
    (old, was_word), (new, word) = _halves(was), _halves(who)
    if was_word and word and was_word != word:
        return True
    return bool(old and new and not _same_name(old, new) and old.lower() not in text.lower())


def _same_name(a: str, b: str) -> bool:
    return bool(a and b) and (a in b or b in a)


def _merged(was: str, who: str) -> str:
    """这回认不出的那半沿用上回的。"""
    return "|".join(b or a for a, b in zip(_halves(was), _halves(who))) if was or who else ""


def _alike(a: str, b: str) -> bool:
    """两回认出来的是不是同一个人：名字是长短写法、性别对得上。有一半认不出的不妨碍。"""
    (x, xw), (y, yw) = _halves(a), _halves(b)
    return bool(a and b) and not (x and y and not _same_name(x, y)) and not (xw and yw and xw != yw) and bool((x and y) or (xw and yw))


def _slot(name: str, who: str) -> str:
    """同一份人格里换过人时，每个人各收一份：名字和性别都算，「小桃（女）」和「小桃（男）」是两份。"""
    return name + "\x01" + who


def _old_slot(name: str, who: str) -> str:
    return name + "\x01" + (_halves(who)[0] or _halves(who)[1])  # 3.0.2 的写法，只看名字


def _find(db, name: str, who: str, held=()) -> str:
    """现在这个人以前收着的那份放在哪：这回读成「林小桃」、收的时候叫「小桃」的，是同一份。找不到就是没收过。"""
    known = [who, *[x for x in held if _alike(x, who)]]
    for slot in [*[_slot(name, x) for x in known], *[_old_slot(name, x) for x in known]]:
        try:
            kept = json.loads(db.kv_get(_key(slot), "") or "{}")
        except ValueError:
            continue
        if kept and (_alike(kept.get("who", ""), who) or kept.get("who", "") == who):
            return slot
    return _slot(name, who)


def _put_away(db, name: str, who: str = "") -> None:
    ids = [int(r["id"]) for cat in life.LABEL for r in life.self_rows(db, cat, 2000)]
    for i in ids:
        db.update_memory(i, archived=1)
    days = [dict(r) for r in db._all("SELECT * FROM life_days ORDER BY day DESC LIMIT ?", (KEEP_DAYS,))]
    plans = [r["day"] for r in days if db.kv_get(agenda.PENDING + r["day"]) == "1"]
    db.kv_set(_key(name), json.dumps(dict(name=name, who=who, ids=ids, days=days, plans=plans), ensure_ascii=False))
    for r in days:
        db._exec("DELETE FROM life_days WHERE day = ?", (r["day"],))
        db.kv_delete([agenda.PENDING + r["day"]])


def _bring_back(db, name: str, now: float) -> None:
    try:
        kept = json.loads(db.kv_get(_key(name), "") or "{}")
    except ValueError:
        return
    for i in kept.get("ids") or []:
        row = db.get_memory(int(i))  # 期间被忘掉的已经不在了，过期的近况也不再放回
        if row is not None and row["subject"] == life.SELF and not (row["expires"] and row["expires"] < now):
            db.update_memory(int(i), archived=0)
    for r in kept.get("days") or []:
        if db.life_get(r["day"]) is None:
            db._exec("INSERT INTO life_days (day, slots, line, share, shared, compressed, created) VALUES (?,?,?,?,?,?,?)",
                     tuple(r[k] for k in ("day", "slots", "line", "share", "shared", "compressed", "created")))
    for day in kept.get("plans") or []:
        db.kv_set(agenda.PENDING + day, "1")
    db.kv_delete([_key(name)])


def settle(db, name: str, mark: str, fixed: list, now: float, who: str = "", text: str = "") -> bool:
    """核对现在的人格。第一次见到就认下，什么都不动；人设原文没变只是改了名的，跟着改名；真换了人才收放。返回换没换。"""
    with db.transaction():
        doc = read(db)
        if not doc.get("name"):
            db.kv_set(NOW, json.dumps(dict(name=name, mark=mark, world=name, fixed=digest(fixed), who=who), ensure_ascii=False))
            return False
        if doc["name"] == name:
            was = doc.get("who", "")
            if _moved(was, who, text) and mark and doc.get("mark") != mark:
                # 还是这份人格，但里面写的换了个人（名字或性别变了）：旧的日子收起来，改回去原样放回
                held = [x for x in doc.get("held", []) if isinstance(x, str)]
                _put_away(db, _slot(name, was), was)
                _bring_back(db, _find(db, name, who, held), now)
                held = list(dict.fromkeys([*held, was]))[-12:]
                db.kv_set(NOW, json.dumps(dict(doc, mark=mark, who=who, was=name, at=now, same=True, held=held), ensure_ascii=False))
                return True
            if (mark and doc.get("mark") != mark) or _merged(was, who) != was:
                db.kv_set(NOW, json.dumps(dict(doc, mark=mark or doc.get("mark", ""), who=_merged(was, who)), ensure_ascii=False))
            return False
        old = doc["name"]
        if mark and doc.get("mark") == mark and not db.kv_get(_key(name)):
            doc.update(name=name, who=_merged(doc.get("who", ""), who), world=name if doc.get("world") == old else doc.get("world"))
            db.kv_set(NOW, json.dumps(doc, ensure_ascii=False))
            return False
        _put_away(db, old, doc.get("who", ""))
        try:
            kept = json.loads(db.kv_get(_key(name), "") or "{}").get("who", "")
        except ValueError:
            kept = ""
        if _moved(kept, who, text):
            # 这份人格不在用的时候改了人：收着的那份是原来那个人的，另外留着，不给现在这个人
            db.kv_set(_key(_slot(name, kept)), db.kv_get(_key(name), ""))
            db.kv_delete([_key(name)])
            _bring_back(db, _find(db, name, who, [x for x in doc.get("held", []) if isinstance(x, str)]), now)
        else:
            _bring_back(db, name, now)
            who = _merged(kept, who)
        db.kv_set(NOW, json.dumps(dict(doc, name=name, mark=mark, who=who, was=old, at=now, same=False), ensure_ascii=False))
        return True


def sync(db, fixed: list) -> tuple[bool, list | None]:
    """把设置页的小世界同步进库。那份是别的人格的就不同步，直到他改过那份。返回 (有没有改动, 该用的小世界；None 表示就用设置)。"""
    with db.transaction():
        doc = read(db)
        name = doc.get("name")
        if name and doc.get("fixed") != digest(fixed):
            doc.update(world=name, fixed=digest(fixed))
            db.kv_set(NOW, json.dumps(doc, ensure_ascii=False))
        if name and doc.get("world") != name:
            return False, [r["content"] for r in life.self_rows(db, life.CAT_WORLD)]
        changed = life.sync_world(db, fixed)
        # 设置里留空：用她按人设定下的那份
        return changed, None if any(str(x).strip() for x in fixed) else [r["content"] for r in life.self_rows(db, life.CAT_WORLD)]


def note(db, now: float) -> str:
    """换人格后头几天，在控制台首页说一声。"""
    doc = read(db)
    if not doc.get("at") or now - float(doc["at"]) > NOTE_SECONDS:
        return ""
    if doc.get("same"):
        return ("人设里换了个人，日程已重新开始，原来的都留着，改回去还在。"
                + ("小世界空着，会按新的人设重新定。" if doc.get("fixed") in (digest([]), digest([""]))
                   else "设置里填的「小世界」没动，还是原来那份，要换请到「全部设置」搜「小世界」改。"))
    text = f"人格从「{doc.get('was', '')}」换成了「{doc['name']}」，小世界和日程已分开，原来的都留着，换回去还在。"
    if doc.get("world") != doc["name"] and doc.get("fixed") not in (digest([]), digest([""])):
        text += "设置里的「小世界」还是原来那份，改一改就归现在的人格用。"
    return text
