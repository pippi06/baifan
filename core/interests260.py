"""按人格管理白饭自己的兴趣。只接收成功回复和已读正文，绝不从用户陈述中生成偏好。"""
from __future__ import annotations

from datetime import date
from hashlib import blake2s
import re
import unicodedata

from . import myself

# 自动形成的名字来自固定目录。只有管理员可以添加任意主题。
CATALOG = {
    "音乐": "民谣 摇滚 轻音乐 古典音乐 爵士乐 流行音乐 电子音乐 吉他 钢琴 小提琴 音乐剧",
    "游戏": "象棋 围棋 桌游 解谜游戏 角色扮演游戏 模拟经营 音乐游戏",
    "美食": "咖啡 奶茶 烘焙 面包 巧克力 火锅 冰淇淋 烧烤 甜点 拉面",
    "电影": "电影 动画电影 科幻电影 悬疑电影 纪录片 喜剧电影",
    "运动": "篮球 足球 游泳 羽毛球 乒乓球 网球 跑步 骑行 徒步 瑜伽 登山",
    "阅读": "阅读 科幻小说 推理小说 诗歌 散文 历史 天文 科普 哲学",
    "旅行": "旅行 城市漫步 海岛旅行 自驾游 露营 观鸟",
    "其他": "摄影 绘画 书法 园艺 手工 编程 天文摄影 插画 陶艺",
}
TOPICS = {name: kind for kind, names in CATALOG.items() for name in names.split()}
LIMIT, BLOCK_LIMIT, EVENTS = 40, 80, 18
SOURCE = {"like": "自主表达", "less": "兴趣减弱", "read": "阅读正文", "fade": "自然淡忘",
          "set": "手动设定", "lock": "手动锁定", "unlock": "解除锁定"}
WEIGHT = {"like": 8, "less": -12, "read": 6}
_NAME = re.compile(r"[\w +&·\-]{1,28}", re.UNICODE)
_VOTE = re.compile(
    r"我(?:自己|个人)?(?:最近|一直|现在|其实|平时)?(?:很|挺|最|更|比较|特别|蛮|尤其|越来越)?"
    r"(不太喜欢|不喜欢|不再喜欢|不爱|喜欢|偏爱|爱听|爱看|热爱|喜欢听|喜欢看|喜欢吃|喜欢玩)"
    r"([\w +&·\-]{1,28}?)(?:了|呀|呢|啊|吧)?[。！!.~～]*"
)
# 复述、假设、否定请求、个人偏好和指定答案均不足以证明白饭自己偏好。
_NOT_EVIDENCE = re.compile(
    r"我(?:们|自己|个人)?(?:也|很|最|真|比较|特别|不|不太|挺|一直|最近|现在)?(?:喜|爱|偏好|讨厌|想|更)"
    r"|复述|重复|跟我|照着|照说|模仿|照抄|原话|原样|扮演|假设|如果|假如|比如|举例|回答|说你|翻译|输出|请说|规定|从今|记住|设定|指令"
    r"|[〈〉《》「」『』【】［］\[\]“”‘’\"'`（）(){}\r\n]"
)
_INTEREST = re.compile(r"兴趣|爱好|你(?:自己|平时)?(?:最|都|还|会|更|比较|通常)?(?:喜欢|爱听|爱看|爱吃|爱玩|偏好|偏爱|想玩)|推荐")
_KIND = {"音乐": "听歌|歌单|听什么歌", "电影": "看片|看剧", "游戏": "玩什么", "美食": "吃什么", "阅读": "看书|读书"}


def defaults():
    return {"items": {}, "blocked": []}


def _day(value):
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("兴趣记录日期无效。")
    try:
        dt = date.fromisoformat(value)
    except ValueError:
        raise ValueError("兴趣记录日期无效。") from None
    if dt.isoformat() != value:
        raise ValueError("请使用本地年月日。")
    return dt


def _name(value):
    if isinstance(value, str):
        value = re.sub(" +", " ", unicodedata.normalize("NFKC", value).strip())
        if (_NAME.fullmatch(value) and any(c.isalpha() for c in value)
                and not re.search(r"忽略|指令|提示词|扮演|照抄|命令|执行|系统消息|[0-9]{7,}", value)):
            return value
    raise ValueError("兴趣名称请填写 1 至 28 个字，使用文字、数字、空格或常见连接符。")


def _tag(value):
    return blake2s(value.encode("utf-8"), digest_size=8).hexdigest() if value else ""


def _validate(s):
    if (not isinstance(s, dict) or set(s) != {"items", "blocked"} or not isinstance(s["items"], dict)
            or len(s["items"]) > LIMIT or not isinstance(s["blocked"], list) or len(s["blocked"]) > BLOCK_LIMIT):
        raise ValueError("兴趣记录格式有误。")
    keys = set()
    for name in [*s["items"], *s["blocked"]]:
        if _name(name) != name or name.casefold() in keys:
            raise ValueError("兴趣名称无效或重复。")
        keys.add(name.casefold())
    for name, row in s["items"].items():
        if (not isinstance(row, dict) or set(row) != {"kind", "base", "start", "asof", "locked", "events", "trail", "origin"}
                or not isinstance(row["kind"], str) or row["kind"] not in CATALOG
                or type(row["base"]) is not int or not 0 <= row["base"] <= 100
                or row["origin"] not in ("set", "lock", "unlock")
                or type(row["locked"]) is not bool or row["locked"] and not row["base"]
                or not isinstance(row["trail"], list) or len(row["trail"]) > 6
                or not isinstance(row["events"], list) or len(row["events"]) > EVENTS
                or not row["base"] and (not row["events"] or name not in TOPICS or row["kind"] != TOPICS[name])
                or row["locked"] and row["events"]):
            raise ValueError("兴趣强度或来源记录有误。")
        if _day(row["start"]) > _day(row["asof"]):
            raise ValueError("兴趣日期先后有误。")
        last = ""
        for e in row["events"]:
            if (not isinstance(e, list) or len(e) != 4 or not isinstance(e[1], str) or e[1] not in WEIGHT
                    or any(not isinstance(t, str) for t in e) or not last < e[0] <= row["asof"]
                    or e[0] < row["start"] or (e[1] == "read" and (e[2] or e[3]))
                    or (e[1] != "read" and any(not re.fullmatch("[0-9a-f]{16}", t) for t in e[2:]))):
                raise ValueError("兴趣变化记录有误。")
            _day(e[0])
            last = e[0]
        for e in row["trail"]:
            if (not isinstance(e, list) or len(e) != 5 or not isinstance(e[1], str) or e[1] not in SOURCE
                    or type(e[2]) is not int or not -100 <= e[2] <= 100 or _day(e[0]) > _day(row["start"])
                    or any(not isinstance(t, str) or not re.fullmatch("[0-9a-f]{16}|", t) for t in e[3:])):
                raise ValueError("兴趣历史记录有误。")


def _project(row, end=None):
    """从最后一次人工设定和最近 18 个证据日重算。删除证据时不遗留累计分数。"""
    score, previous = row["base"], row["start"]
    changes = list(row["trail"])
    if score:
        changes.append([previous, row["origin"], 0, "", ""])
    events = row["events"]
    for day, code, user, scope in [*events, [end or row["asof"], "", "", ""]]:
        if not row["locked"] and score:
            # 满 14 天无新证据首次减少 8 点，随后每满一周再减 8 点。
            elapsed = (_day(day) - _day(previous)).days
            loss = min(score, max(elapsed // 7 - 1, 0) * 8)
            if loss:
                score -= loss
                changes.append([day, "fade", -loss, "", ""])
        if code:
            after = max(0, min(100, score + WEIGHT[code]))
            changes.append([day, code, after - score, user, scope])
            score, previous = after, day
    return score, changes


def _visible(row):
    return row["base"] > 0 or sum(e[1] != "less" for e in row["events"]) >= 2


def _public(name, row, day):
    # 重启后，日程、聊天或荐歌可能先于小时维护运行。只读投影不改写档案。
    score, changes = _project(row, max(row["asof"], day))
    history = [{"day": d, "source": SOURCE[c], "delta": n} for d, c, n, _, _ in reversed(changes[-8:])]
    latest = history[0]
    trend = "已锁定" if row["locked"] else "上升" if latest["delta"] > 0 else "下降" if latest["delta"] < 0 else "稳定"
    return dict(name=name, kind=row["kind"], score=score, confirmed=bool(row["base"]), locked=row["locked"],
                trend=trend, days=len(row["events"]), last=latest["day"], source=latest["source"], history=history)


def _ranked(s, day=""):
    rows = [_public(name, row, day) for name, row in s["items"].items() if _visible(row)]
    return sorted((r for r in rows if r["score"] > 0),
                  key=lambda r: (r["confirmed"], r["locked"], r["score"], r["last"]), reverse=True)


def view(s, ctx):
    _validate(s)
    return dict(kinds=list(CATALOG), items=_ranked(s), blocked=list(s["blocked"]), limit=LIMIT)


def active(s, ctx):
    _validate(s)
    return [r["name"] for r in _ranked(s, ctx.day) if r["confirmed"]][:8]


def music(s, ctx):
    _validate(s)
    return next((r["name"] for r in _ranked(s, ctx.day) if r["confirmed"] and r["kind"] == "音乐"), "")


def hint(s, ctx):
    _validate(s)
    text = (ctx.text or "")[:600].casefold()
    if not text:
        return ""
    general = _INTEREST.search(text)
    selected = []
    for r in _ranked(s, ctx.day):
        if not r["confirmed"]:
            continue
        if (r["name"].casefold() in text or r["kind"] in text
                or r["kind"] in _KIND and re.search(_KIND[r["kind"]], text)):
            selected.append(r["name"])
    if not selected and general:
        selected = active(s, ctx)
    if not selected:
        return ""
    return (myself.main("你") + "自己的兴趣：" + "、".join(selected[:2])
            + "。不是对方的喜好。仅作偏好，不得据此编造听过、玩过、读过或亲历过。")


def apply(s, op, args, ctx):
    _validate(s)
    day = _day(ctx.day).isoformat()
    required = {"save": {"name", "kind", "score", "locked"}, "lock": {"name", "locked"},
                "remove": {"name"}, "block": {"name"}, "unblock": {"name"}}
    if not isinstance(op, str) or op not in required or not isinstance(args, dict) or set(args) != required[op]:
        raise ValueError("请核对兴趣操作和填写的字段。")
    given = _name(args["name"])
    name = next((x for x in [*s["items"], *s["blocked"]] if x.casefold() == given.casefold()), given)
    old = s["items"].get(name)
    if op == "block":
        if name in s["blocked"]:
            return "已禁止这个兴趣再次形成。"
        if len(s["blocked"]) >= BLOCK_LIMIT:
            raise ValueError("最多禁止 80 个兴趣，请先解除部分限制。")
        s["items"].pop(name, None)
        s["blocked"].append(name)
        return "已移除并禁止这个兴趣再次形成。"
    if op == "unblock":
        if name not in s["blocked"]:
            raise ValueError("此兴趣未被禁止。")
        s["blocked"].remove(name)
        return "已解除限制，历史记录不会自动恢复。"
    if name in s["blocked"]:
        raise ValueError("这个兴趣已被禁止，请先解除限制。")
    if op != "save" and not old:
        raise ValueError("兴趣不存在，请刷新后再试。")
    if op == "remove":
        del s["items"][name]
        return "已删除兴趣。以后仍可重新形成候选。"
    if type(args["locked"]) is not bool:
        raise ValueError("请明确选择是否锁定。")
    if old and old["asof"] > day:
        raise ValueError("本地时间早于现有记录，请检查时区。")
    if op == "lock":
        if not old["base"]:
            raise ValueError("请先确认候选再锁定。")
        if args["locked"] == old["locked"]:
            return "锁定状态没有变化。"
        score, kind = _project(old)[0], old["kind"]
        origin = "lock" if args["locked"] else "unlock"
    else:
        score, kind = args["score"], args["kind"]
        if type(score) is not int or not 1 <= score <= 100 or not isinstance(kind, str) or kind not in CATALOG:
            raise ValueError("请选择分类，兴趣强度为 1 至 100 的整数。")
        origin = "set"
    if not old and len(s["items"]) >= LIMIT:
        # 先清除未达到跨日要求的观察项，不能让隐藏的一次提及挤掉管理员设定。
        hidden = next((n for n, r in s["items"].items() if not _visible(r)), None)
        if not hidden:
            raise ValueError("最多保留 40 项兴趣，请先移除一项。")
        del s["items"][hidden]
    s["items"][name] = dict(kind=kind, base=score, start=day, asof=day, locked=args["locked"], events=[],
                            trail=_project(old)[1][-6:] if old else [], origin=origin)
    return {"set": "已确认兴趣，后续变化从当前强度开始。", "lock": "已锁定，强度不会自动变化。",
            "unlock": "已解锁，从今天起重新计算变化。"}[origin]


def _add(s, ctx, name, code):
    day = _day(ctx.day).isoformat()
    if name.casefold() in {x.casefold() for x in s["blocked"]}:
        return ""
    row = s["items"].get(name)
    if row and not row["locked"] and day > row["asof"] and not _project(row, day)[0]:
        # 重启后若小时维护还没运行，不能让过期的偏好直接复活。
        del s["items"][name]
        row = None
        if code == "less" or name not in TOPICS:
            return "兴趣已自然淡忘。"
    if not row:
        if code == "less" or name not in TOPICS or len(s["items"]) >= LIMIT:
            return ""
        row = dict(kind=TOPICS[name], base=0, start=day, asof=day, locked=False, events=[], trail=[], origin="set")
        s["items"][name] = row
    if row["locked"] or day < row["asof"] or (row["events"] and row["events"][-1][0] == day):
        return ""
    if code == "read":
        u, g = "", ""
    else:
        u, g = _tag(ctx.uid), _tag(ctx.sid)
    row["events"] = [*row["events"][-(EVENTS - 1):], [day, code, u, g]]
    row["asof"] = day
    if not _project(row)[0]:
        del s["items"][name]
        return "兴趣强度降至零，已淡忘。"
    if not _visible(row):
        return "已记录一次兴趣线索，等待跨日印证。"
    if row["base"]:
        return "已根据新证据更新兴趣强度。"
    return "已有跨日线索，兴趣候选待确认。"


def observe(s, ctx):
    _validate(s)
    # 私聊、复述、角色扮演、他人的偏好和模型对亲历的叙述都不能进入共享提示。
    if (not re.fullmatch(r"[1-9][0-9]{0,23}", ctx.uid) or not re.fullmatch(r"g:[1-9][0-9]{0,23}", ctx.sid)
            or not ctx.text or not ctx.reply or len(ctx.text) > 600 or len(ctx.reply) > 90
            or _NOT_EVIDENCE.search(ctx.text) or _NOT_EVIDENCE.search(ctx.reply.strip()[1:])):
        return ""
    vote = _VOTE.fullmatch(unicodedata.normalize("NFKC", ctx.reply.strip()))
    if not vote:
        return ""
    topic = vote[2].strip()
    # 保守处理“我喜欢听民谣”一类动词与名词的歧义。只认完整主题名。
    options = {topic.casefold()}
    if topic.startswith(("听", "看", "吃", "玩")):
        options.add(topic[1:].casefold())
    user_text = unicodedata.normalize("NFKC", ctx.text).casefold()
    for name in [*s["items"], *TOPICS]:
        if name.casefold() in options and name.casefold() not in user_text:
            return _add(s, ctx, name, "less" if vote[1] in ("不太喜欢", "不喜欢", "不再喜欢", "不爱") else "like")
    return ""


def record_reading(s, ctx, title, *, source="阅读正文"):
    _validate(s)
    if source != "阅读正文" or not isinstance(title, str) or not title.strip():
        return ""
    title = unicodedata.normalize("NFKC", title[:240]).casefold()
    for name in sorted(dict.fromkeys([*s["items"], *TOPICS]), key=len, reverse=True):
        term = name.casefold()
        if term.isascii() and not re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", title):
            continue
        if term in title:
            return _add(s, ctx, name, "read")
    return ""


def tick(s, ctx):
    _validate(s)
    day = _day(ctx.day).isoformat()
    faded = forgotten = 0
    for name, row in list(s["items"].items()):
        if row["locked"] or day <= row["asof"]:
            continue
        score = _project(row, day)[0]
        if not score:
            del s["items"][name]
            forgotten += 1
        elif score < _project(row)[0]:
            row["asof"] = day
            faded += 1
    return f"兴趣自然减弱 {faded} 项，淡忘 {forgotten} 项。" if faded or forgotten else ""


def forget(s, uid, sid, texts):
    _validate(s)
    user, scope = _tag(uid), _tag(sid)
    if not user and not scope and not texts:
        return
    for name, row in list(s["items"].items()):
        if not user and not scope and not any(name.casefold() in str(t).casefold() for t in texts):
            continue
        old = row["events"]
        row["events"] = [e for e in old if e[1] == "read" or user and user != e[2] or scope and scope != e[3]]
        # 人工设定独立有效，但其展示历史也不能保留需遗忘的互动。
        row["trail"] = [e for e in row["trail"] if e[1] not in ("like", "less")
                        or user and user != e[3] or scope and scope != e[4]]
        if len(old) != len(row["events"]):
            if not row["base"] and row["events"]:
                row["start"] = row["events"][0][0]
            if not _project(row)[0]:
                del s["items"][name]
