"""同一人格内的会话关系。只调节表达和既有联系候选，不提供发送权限。"""
from __future__ import annotations

import copy
import hashlib
import re
from datetime import date

from . import myself
from .contact_consent import consent
from .util import covered, echoes

LIMIT = 512
SCORES = {"familiar": 0, "close": 0, "trust": 0, "joke": 0, "willing": 70}
_NUMBER = re.compile(r"[1-9][0-9]{0,23}")
_TITLE = re.compile(r"[\w\u4e00-\u9fff· —、，！《》-]{1,16}")
_LABELS = {
    "day": "日常交流", "return": "久别重逢", "thanks": "感谢回应", "like": "认可交流",
    "trust": "明确表示信任", "joke": "接受玩笑", "serious": "希望认真回应",
    "tension": "表达不满", "repair": "明确和解", "stop": "暂停主动联系", "allow": "愿意再聊",
}
# 只接受对本人说的完整表达。转述、否定、反问、引用及条件句均不在此列。
_RULES = (
    ("stop", r"我不(?:想|希望|需要)你(?:再)?主动(?:找我|联系我|私聊我|给我发消息)|(?:以后|现在|从今以后)?(?:你)?(?:请)?(?:别|不用|不要|不许|甭|请勿|勿)(?:再|老|总|一直)?(?:主动)?(?:来)?(?:联系我|找我|私聊我|私信我|打扰我|给我发消息|给我发信息)"),
    ("serious", r"(?:(?:以后)?(?:请)?(?:别|不要|不许)(?:再)?(?:拿我开玩笑|跟我开玩笑|开我(?:的)?玩笑|开玩笑|调侃我|叫我外号|逗我)|我不喜欢你(?:跟我开玩笑|开玩笑|调侃我)|我不喜欢(?:你拿我开玩笑|你叫我外号|这个外号|这个玩笑))"),
    ("joke", r"(?:以后)?(?:你)?(?:可以|尽管)(?:再)?(?:跟我开玩笑|开我的玩笑|调侃我|逗我)"),
    ("tension", r"(?:你(?:刚才|刚刚)?(?:这样|这么说|说的这句话|说的话)?(?:让我|惹我)(?:很|有点|真的)?(?:难受|不舒服|生气|不高兴)|我(?:真的|有点|很)?生你(?:的)?气|你(?:说得|说的)?太过分|你伤到我)"),
    ("repair", r"(?:我(?:已经)?(?:不生你(?:的)?气|原谅你)|我们(?:已经)?和好(?:吧|了)?|刚才是我错了[，, ]*对不起)"),
    ("trust", r"我(?:很|真的)?(?:信任你|相信你)"),
    ("like", r"我(?:很|真的)?喜欢(?:和你|跟你)(?:聊天|说话)"),
    ("thanks", r"(?:谢谢(?:你|白饭)?|多谢(?:你)?|非常感谢(?:你)?|感谢你|你帮了我大忙|这次真的帮到我)"),
)
_RE = [(code, re.compile(r"(?:白饭[，, ]*)?(?:" + pattern + r")(?:啦|啊|呀|哦|了|呢|哈)?[。！!~～… .]*"))
       for code, pattern in _RULES]
_GREETING = re.compile(r"(?:白饭[，, ]*)?(?:日常问候|好久不见|我回来啦?|我回来了|早安|晚上好|早呀|早上好|你好|嗨|在吗|最近怎么样)[呀啊啦哦!！?？~～，。 .]*")
_SOBER = re.compile(r"别.{0,8}玩笑|不.{0,8}玩笑|认真一点|正经点|严肃点|说正事|这不是开玩笑")
_RELATED = re.compile(r"还记得我|咱们|我们俩|你和我|和你聊天|开(?:个|点)?玩笑|调侃|叫我|咱俩|逗我|我们认识|纪念日|我们.{0,4}(?:关系|吵架|熟吗|和好)")


def defaults():
    return {"items": {}}


def _fresh():
    return dict(SCORES, frozen=False, days=0, first="", last="", pause=False, serious=False,
                tension=False, repaired="", flags="", history=[], moments=[], seen=[], latest=0)


def _require(ok, note="关系记录异常，请检查后重试。"):
    if not ok:
        raise ValueError(note)


def _day(value):
    try:
        d = date.fromisoformat(value)
        if d.isoformat() == value:
            return d
    except (ValueError, TypeError):
        pass
    raise ValueError("请填写有效日期，格式为 YYYY-MM-DD。")


def _id(sid, uid):
    return (isinstance(sid, str) and isinstance(uid, str) and _NUMBER.fullmatch(uid)
            and (sid == "p:" + uid or sid.startswith("g:") and _NUMBER.fullmatch(sid[2:])))


def _scores(row):
    _require(all(type(row.get(k)) is int and 0 <= row[k] <= 100 for k in SCORES),
             "关系设置须为 0 到 100 之间的整数。")


def _validate(row):
    _require(isinstance(row, dict) and row.keys() == _fresh().keys())
    _scores(row)
    _require(all(type(row[k]) is bool for k in ("frozen", "pause", "serious", "tension")))
    _require(type(row["days"]) is int and 0 <= row["days"] <= 999999)
    _require(row["flags"] in ("", "p", "t", "pt", "tp"))
    _require(type(row["latest"]) is int and 0 <= row["latest"] < 10**24)
    for field in ("first", "last", "repaired"):
        _require(isinstance(row[field], str))
        if row[field]:
            _day(row[field])
    _require(bool(row["first"]) == bool(row["last"]) == bool(row["days"]) and row["first"] <= row["last"])
    _require(isinstance(row["seen"], list) and len(row["seen"]) <= 10)
    _require(all(isinstance(v, str) and re.fullmatch("[0-9a-f]{16}", v) for v in row["seen"]))
    for field, limit in (("history", 6), ("moments", 4)):
        _require(isinstance(row[field], list) and len(row[field]) <= limit)
        for pair in row[field]:
            _require(isinstance(pair, list) and len(pair) == 2 and isinstance(pair[1], str))
            _day(pair[0])
            _require(pair[1] in _LABELS if field == "history" else _TITLE.fullmatch(pair[1]))


def _items(s, all_rows=False):
    _require(isinstance(s, dict) and s.keys() == {"items"} and isinstance(s["items"], dict)
             and len(s["items"]) <= LIMIT)
    if all_rows:
        for key, row in s["items"].items():
            _require(isinstance(key, str) and _id(*key.partition("|")[::2]))
            _validate(row)
    return s["items"]


def _read(s, ctx):
    if not _id(ctx.sid, ctx.uid):
        return None
    row = _items(s).get(ctx.sid + "|" + ctx.uid)
    if row is not None:
        _validate(row)
    return row


def _signal(text):
    said, text = text, myself.own(text)
    if len(text) <= 60:
        if consent(said) == "allow":
            return "allow"
        return next((kind for kind, rule in _RE if rule.fullmatch(text.strip())), "")
    return ""


def _recent(row, today):
    if row["tension"]:
        return "有分歧"
    if row["repaired"] and 0 <= (today - _day(row["repaired"])).days < 7:
        return "和解中"
    if row["last"] and (today - _day(row["last"])).days >= 14:
        return "久未联系"
    if not row["last"]:
        return "未互动"
    return "平稳"


def view(s, ctx):
    today = _day(ctx.day)
    rows = []
    for key, record in _items(s, True).items():
        sid, uid = key.split("|")
        row = {k: record[k] for k in (*SCORES, "days", "first", "last", "frozen", "pause", "serious")}
        row.update(sid=sid, uid=uid, recent=_recent(record, today),
                   moments=[dict(day=d, title=t) for d, t in record["moments"]],
                   history=[dict(day=d, note=_LABELS[code]) for d, code in record["history"]])
        rows.append(row)
    rows.sort(key=lambda x: x["last"], reverse=True)
    return dict(today=ctx.day, limit=LIMIT, items=rows)


def apply(s, op, args, ctx):
    items = _items(s, True)
    fields = {"save": set(SCORES), "freeze": {"frozen"}, "reset": set(), "moment": {"day", "title"},
              "remove_moment": {"day"}}
    _require(isinstance(op, str) and op in fields and isinstance(args, dict)
             and args.keys() == {"sid", "uid"} | fields[op], "请核对关系操作所需的字段。")
    sid, uid = args["sid"], args["uid"]
    _require(_id(sid, uid), "请核对群号和 QQ 号，私聊须与本人一致。")
    key = sid + "|" + uid
    _require(key in items or op == "save", "找不到这段关系，请刷新后再试。")
    _require(key in items or len(items) < LIMIT, "关系数量已达上限，请先清理不需要的记录。")
    row = copy.deepcopy(items[key]) if key in items else _fresh()
    if op == "reset":
        # 管理员重置不替用户解除明确说过的边界。
        if row["pause"] or row["serious"]:
            items[key] = dict(_fresh(), pause=row["pause"], serious=row["serious"], latest=row["latest"])
        else:
            del items[key]
        return "已重置本会话的关系，保留对方明确的联系和玩笑限制。"
    if op == "save":
        _scores(args)
        row.update({k: args[k] for k in SCORES})
        note = "已保存关系设置，未改变任何联系授权。"
    elif op == "freeze":
        _require(type(args["frozen"]) is bool, "请明确选择冻结或恢复。")
        row["frozen"] = args["frozen"]
        note = "已冻结日常累计，仍会尊重对方明确的边界。" if row["frozen"] else "已恢复日常累计。"
    else:
        day = args["day"]
        _require(_day(day) <= _day(ctx.day), "共同经历不能晚于今天。")
        remaining = [m for m in row["moments"] if m[0] != day]
        if op == "moment":
            title = args["title"]
            _require(isinstance(title, str) and _TITLE.fullmatch(title) and title.strip(),
                     "请使用 1 到 16 个字为共同经历命名。")
            _require(len(remaining) < 4, "每段关系最多保留 4 个纪念日。")
            remaining.append([day, title.strip()])
            note = "已记录共同经历，标题只在管理页展示。"
        else:
            _require(len(remaining) != len(row["moments"]), "该日期没有记录。")
            note = "已删除纪念日。"
        row["moments"] = sorted(remaining, reverse=True)
    items[key] = row
    return note


def _change(row, **values):
    for k, amount in values.items():
        row[k] = max(0, min(100, row[k] + amount))


def _adjust(row, kind):
    # 负面反馈不被同日正向上限吞掉，同一事件也不能反复抬分或扣分。
    if kind == "tension" and not row["tension"]:
        row.update(tension=True, repaired="")
        if "t" not in row["flags"]:
            _change(row, close=-3, trust=-2)
            row["flags"] += "t"
        return kind
    if kind == "repair" and row["tension"]:
        row.update(tension=False, repaired=row["last"])
        return kind
    if not row["tension"] and "p" not in row["flags"]:
        if kind in ("thanks", "like"):
            _change(row, close=2 if kind == "like" else 1)
        elif kind == "trust":
            _change(row, trust=2)
        elif kind == "joke":
            _change(row, joke=5)
        else:
            return ""
        row["flags"] += "p"
        return kind
    return ""


def observe(s, ctx):
    if (not _id(ctx.sid, ctx.uid) or str(ctx.mid or "").strip() in ("", "0")
            or ctx.text.lstrip().startswith(("/", "!", "！")) or not ctx.reply.strip()
            or not re.search(r"\w", re.sub(r"\[[^\]\n]*\]", "", ctx.text))):
        return ""
    items = _items(s)
    key = ctx.sid + "|" + ctx.uid
    if key not in items and len(items) >= LIMIT:
        return ""
    row = _read(s, ctx) or _fresh()
    today = _day(ctx.day)
    # 正常回执是聊天库自增编号。兼容没有自增编号的来源，额外记最近十个摘要。
    event_id = hashlib.blake2s(str(ctx.mid).encode(), digest_size=8).hexdigest()
    serial = int(ctx.mid) if _NUMBER.fullmatch(str(ctx.mid)) else 0
    if (serial and serial <= row["latest"]) or event_id in row["seen"] or row["last"] > ctx.day:
        return ""
    kind = _signal(ctx.text)
    note = ""
    if not row["frozen"] and row["last"] != ctx.day:
        returning = row["last"] and (today - _day(row["last"])).days >= 14
        note = "return" if returning else "day"
        row.update(first=row["first"] or ctx.day, last=ctx.day, days=min(999999, row["days"] + 1), flags="")
        if not row["tension"] and kind not in ("stop", "serious", "tension"):
            _change(row, familiar=2)
    if kind in ("stop", "allow") and row["pause"] != (kind == "stop"):
        row["pause"] = (kind == "stop")
        note = kind
    if kind in ("serious", "joke") and row["serious"] != (kind == "serious"):
        row["serious"] = (kind == "serious")
        note = kind
    if not row["frozen"]:
        note = _adjust(row, kind) or note
    if not note:
        return ""
    row["latest"] = max(row["latest"], serial)
    row["seen"] = [event_id, *row["seen"][:9]]
    row["history"] = [[ctx.day, note], *row["history"][:5]]
    items[key] = row
    return "关系变化 · " + _LABELS[note]


def tick(s, ctx):
    """久别和和解期按本地日期即时计算。安静时不写记录、不因沉默推断失信。"""
    _items(s, True)
    return ""


def contact(s, ctx):
    row = _read(s, ctx)
    if row is None:
        return 1.0
    if row["pause"] or row["tension"]:
        return 0.0
    scale = row["willing"] / 100
    if _recent(row, _day(ctx.day)) == "和解中":
        scale *= 0.5
    return scale


def hint(s, ctx):
    row = _read(s, ctx)
    text = ctx.text.strip()
    if row is None or not text:
        return ""
    today = _day(ctx.day)
    tone = _recent(row, today)
    kind = _signal(text)
    greet = bool(_GREETING.fullmatch(myself.own(text)))
    cues = []
    serious = row["serious"] or kind == "serious" or bool(_SOBER.search(text))
    if serious:
        cues.append("对方要求认真回应，不开玩笑、不用外号")
    if row["pause"] or kind == "stop":
        cues.append("尊重对方暂停主动联系的意愿")
    if tone == "有分歧" or kind == "tension":
        cues.append("先听对方的意见，不争辩、不打趣")
    elif tone == "和解中":
        cues.append("刚缓和，语气温和，别急着开玩笑")
    elif _RELATED.search(text) or greet or kind:
        if tone == "久未联系" and greet:
            cues.append("久别后自然问好，别追问行踪")
        if row["familiar"] >= 25 and row["close"] >= 18:
            cues.append("表达可以稍亲切，不擅自换称呼")
        elif _RELATED.search(text):
            cues.append("称呼保持自然，不预设亲密关系")
        if row["trust"] >= 25:
            cues.append("说到约定注意兑现，不代对方表态")
        if not (serious or row["pause"]) and row["joke"] >= 25 and kind != "stop" and "玩笑" in text:
            cues.append("气氛合适可轻松打趣，正事优先")
    if (greet or "纪念" in text or "认识" in text) and not (row["tension"] or row["pause"]):
        if any(d < ctx.day and d[5:] == ctx.day[5:] for d, _ in row["moments"]):
            cues.append("今天是共同经历的周年日，未给细节不要编造")
        elif row["first"] and row["first"] < ctx.day and row["first"][5:] == ctx.day[5:]:
            cues.append("初次记录互动的周年日，不冒称是初次相识")
    return ("本会话相处提示：" + "。".join(cues))[:130] if cues else ""


def forget(s, uid, sid, texts):
    """忘掉某几件事（texts）时，熟悉、亲近这些汇总和「别拿我开玩笑」都不动：它们不是从那件事来的，
    也不含原话，只去掉标题正好说到这件事的纪念日。不给 texts 表示整个忘掉这个人或这个群，才全部清空。"""
    if not (uid or sid):
        return
    items = _items(s)
    for key in list(items):
        group, who = key.split("|")
        if (sid and group != sid) or (uid and who != uid):
            continue
        if not texts:
            del items[key]
            continue
        row = items[key]
        row["moments"] = [m for m in row["moments"] if not any(
            echoes(m[1], t) or echoes(t, m[1]) or covered(m[1], t) >= 0.6 for t in texts)]
