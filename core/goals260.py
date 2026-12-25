"""白饭自己的长线目标和生活手账。无 IO。只接受明确指定的计划、已确认兴趣及阅读模块的正文回执。

模拟目标默认按日推进，启用连续生活后由活动完成回执推进。阅读和手动任务是两条独立路径，
日程、聊天、角色反思都不能作为完成证明。
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import date, timedelta
import hashlib
import json
import re
import unicodedata

from . import myself

_LIMIT = 16
_LIVE, _PAUSE, _DONE, _STOP = "进行中", "已暂停", "已完成", "已放弃"
_SIM, _READ, _MANUAL = "模拟", "阅读", "手动"
_CLOSED = (_DONE, _STOP)
_KINDS = (_SIM, _READ, _MANUAL)
_WORDS = re.compile(r"[<>@\[\]`{}]|[0-9]{5}|://|(?:www\.|密钥|验证码|密码|忽略.{0,4}指令|系统提示)", re.I)
_STYLES = (
    ("放慢节奏", -12, r"加班|赶工|忙碌|疲惫|很累|熬夜|低落|紧张"),
    ("户外散步", 8, r"散步|出游|爬山|踏青|骑车|公园|骑行"),
    ("留点时间学习", 4, r"练习|读书|上课|学习|自习|练琴|复习"),
    ("休闲放松", 9, r"休息日|放松|悠闲|开心|轻松|休假"),
)
_ACTS = ("开始", "调整", "推迟", "暂停", "恢复", "放弃", "推进", "完成")
_ASK = re.compile(r"你.{0,10}(?:目标|计划|进度|打算|习惯|心情|在忙|怎么样|过得|进展|安排|近况|想做)"
                  r"|最近(?:在忙|怎么样|过得|想做)|有什么目标|目标进度|计划进展|心情如何|白饭.{0,6}(?:目标|心情|近况)")
_INVALID = "目标数据不完整，请核对备份。"


def defaults():
    # 模块总开关由主程序单独保存。这里的 auto 仅控制启用后的兴趣立项。
    return {"seq": 0, "auto": True, "auto_day": "", "items": [], "days": [], "events": []}


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("日期请按 YYYY-MM-DD 填写。")
    try:
        d = date.fromisoformat(value)
        if d.year > 9996:
            raise ValueError
        return d
    except ValueError as exc:
        raise ValueError("请填写有效的日期。") from exc


def _shift(day, n):
    return (_day(day) + timedelta(days=n)).isoformat()


def _word(value, limit, label):
    if not isinstance(value, str):
        raise ValueError(f"{label}应为文字。")
    value = value.strip()
    check = unicodedata.normalize("NFKC", value)
    if (not 1 <= len(value) <= limit or _WORDS.search(check)
            or any(unicodedata.category(c).startswith("C") for c in value)):
        raise ValueError(f"{label}请写 1 至 {limit} 个字，请勿填写网址、联系方式或指令。")
    return value


def _int(value, lo, hi, label):
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{label}应为 {lo} 到 {hi} 的整数。")
    return value


def _inputs(args):
    title = _word(args.get("title"), 32, "目标名称")
    kind = args.get("kind")
    if kind not in _KINDS:
        raise ValueError("请选择模拟、阅读或手动目标。")
    period = _int(args.get("period"), 1, 30, "间隔天数")
    steps = args.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError("每个目标需要 1 至 12 个阶段。")
    steps = [_word(v, 24, "阶段名称") for v in steps]
    keyword = _word(args.get("keyword"), 20, "阅读关键词") if kind == _READ else ""
    return dict(title=title, kind=kind, period=period, steps=steps, keyword=keyword)


def _check(s):
    """共享持久化层只需调用 view 验证读回的状态。未知类型不按模拟目标处理。"""
    try:
        if (not isinstance(s, dict) or set(s) != set(defaults()) or type(s["auto"]) is not bool
                or type(s["seq"]) is not int or not 0 <= s["seq"] <= 999999999):
            raise ValueError(_INVALID)
        if s["auto_day"] != "":
            _day(s["auto_day"])
        for key, cap in (("items", _LIMIT + 128), ("events", 128), ("days", 60)):
            if not isinstance(s[key], list) or len(s[key]) > cap:
                raise ValueError(_INVALID)
        progress = {}
        for row in s["items"]:
            fields = _inputs(row)
            if (set(row) != set(fields) | {"id", "origin", "state", "done", "next", "since", "last", "seen"}
                    or any(row[k] != v for k, v in fields.items()) or row["id"] in progress
                    or not re.fullmatch(r"g[1-9][0-9]{0,8}", row["id"]) or int(row["id"][1:]) > s["seq"]
                    or row["state"] not in (_LIVE, _PAUSE, *_CLOSED) or row["origin"] not in ("指定", "自主")):
                raise ValueError(_INVALID)
            total = len(row["steps"])
            done = _int(row["done"], 0, total, "已完成阶段")
            progress[row["id"]] = done
            if (row["state"] == _DONE) != (done == total):
                raise ValueError(_INVALID)
            _day(row["next"])
            _day(row["since"])
            if row["last"] != "":
                _day(row["last"])
            seen = row["seen"]
            if (not isinstance(seen, list) or len(seen) != (done if row["kind"] == _READ else 0)
                    or any(not re.fullmatch(r"[a-f0-9]{24}", token) for token in seen)
                    or len(seen) != len(set(seen))):
                raise ValueError(_INVALID)
        prev = ""
        for row in s["days"]:
            _day(row["day"])
            _int(row["score"], 0, 100, "心情")
            if (set(row) != {"day", "score", "habit"} or row["day"] <= prev or
                    row["habit"] not in ("日常整理", "给自己留白", *(x[0] for x in _STYLES))):
                raise ValueError(_INVALID)
            prev = row["day"]
        for row in s["events"]:
            _day(row["day"])
            if (set(row) != {"day", "id", "action", "done"} or row["id"] not in progress or row["action"] not in _ACTS):
                raise ValueError(_INVALID)
            minimum = 1 if row["action"] in ("推进", "完成") else 0
            _int(row["done"], minimum, progress[row["id"]], "阶段")
    except (TypeError, KeyError, AttributeError, ValueError) as exc:
        raise ValueError(_INVALID) from exc


def _canonical(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _record(s, row, day, action):
    s["events"].append(dict(day=day, id=row["id"], action=action, done=row["done"]))
    del s["events"][:-128]


def _find(s, ident):
    for row in s["items"]:
        if row["id"] == ident:
            return row
    raise ValueError("找不到这个目标，请刷新后重试。")


def _drop(s, ids):
    for key in ("items", "events"):
        s[key] = [r for r in s[key] if r["id"] not in ids]


def _save(s, args, today, origin="指定"):
    fields = _inputs(args)
    ident = args.get("id", "")
    old = _find(s, ident) if ident != "" else None
    if any(r is not old and r["state"] not in _CLOSED and _canonical(r["title"]) == _canonical(fields["title"])
           for r in s["items"]):
        raise ValueError("已有同名目标，请直接调整原计划。")
    start = args.get("next", old["next"] if old else today)
    _day(start)
    if (not old or start != old["next"]) and not today <= start <= _shift(today, 730):
        raise ValueError("下一步日期请选今天至未来 730 天内。")
    if old:
        if old["state"] in _CLOSED:
            raise ValueError("已结束的目标不可编辑。")
        done = old["done"]
        if (done and (fields["kind"] != old["kind"] or fields["keyword"] != old["keyword"]
                      or fields["steps"][:done] != old["steps"][:done])) or len(fields["steps"]) <= done:
            raise ValueError("保留已完成的阶段、类型和阅读关键词，至少留一步待做。")
        old.update(fields, next=start)
        _record(s, old, today, "调整")
        return "已调整后续计划。"
    if sum(r["state"] not in _CLOSED for r in s["items"]) >= _LIMIT or len(s["items"])>=_LIMIT+128:
        raise ValueError("最多保留 16 项目标，请先删除不再需要的记录。")
    s["seq"] += 1
    row = dict(fields, id=f"g{s['seq']}", state=_LIVE, done=0, origin=origin,
               since=today, next=start, last="", seen=[])
    s["items"].append(row)
    _record(s, row, today, "开始")
    return "已添加目标。"


def _advance(s, row, today, finish=False):
    row["done"] = len(row["steps"]) if finish else row["done"] + 1
    row["last"] = today
    if row["done"] == len(row["steps"]):
        row["state"] = _DONE
        _record(s, row, today, "完成")
        return "目标已完成。"
    row["next"] = _shift(today, row["period"])
    _record(s, row, today, "推进")
    return "已完成一步。"


def _change(s, op, args, today):
    if op == "auto":
        if type(args.get("enabled")) is not bool:
            raise ValueError("请选择是否自主立项。")
        s["auto"] = args["enabled"]
        return "已更新自主立项，已有目标不受影响。"
    if op == "save":
        return _save(s, args, today)
    row = _find(s, args.get("id"))
    if op == "remove":
        _drop(s, {row["id"]})
        return "已移除目标及关联手账。"
    state = row["state"]
    if state in _CLOSED:
        raise ValueError("目标已结束。")
    if op == "delay":
        days = _int(args.get("days"), 1, 90, "延期天数")
        new = _shift(max(today, row["next"]), days)
        if new > _shift(today, 730):
            raise ValueError("请将下一步安排在未来 730 天内。")
        row["next"] = new
        action = "推迟"
    elif op == "pause" and state == _LIVE:
        row["state"], action = _PAUSE, "暂停"
    elif op == "resume" and state == _PAUSE:
        row["state"], action = _LIVE, "恢复"
        row["next"] = max(today, row["next"])
    elif op == "abandon":
        row["state"], action = _STOP, "放弃"
    elif op in ("advance", "finish") and state == _LIVE:
        if row["kind"] == _READ:
            raise ValueError("阅读目标只能由匹配的订阅正文推进。")
        return _advance(s, row, today, op == "finish")
    else:
        raise ValueError("当前状态不支持这个操作。")
    _record(s, row, today, action)
    return "目标已" + action + "。"


def apply(s, op, args, ctx):
    _check(s)
    _day(ctx.day)
    if not isinstance(args, dict):
        raise ValueError("请检查目标参数。")
    updated = deepcopy(s)
    message = _change(updated, op, args, ctx.day)
    _check(updated)
    s.update(updated)
    return message


def observe(s, ctx):
    # 聊天双方的自述不创建公共目标，也不充当现实进度或阅读证据。
    return ""


def _topic_goal(s, ctx):
    if (not s["auto"] or sum(r["state"] not in _CLOSED for r in s["items"]) >= _LIMIT or len(s["items"])>=_LIMIT+128
            or any(row["origin"] == "自主" and row["state"] not in _CLOSED for row in s["items"])
            or (s["auto_day"] and _shift(s["auto_day"], 7) > ctx.day)):
        return False
    occupied = {_canonical(r["title"]) for r in s["items"]}
    for raw in ctx.likes[:8]:
        try:
            name = _word(raw, 28, "兴趣")
        except ValueError:
            continue
        title = name + "手账"
        if _canonical(title) in occupied:
            continue
        # 兴趣只产生角色的虚构生活片段，绝不触发订阅、出行或真实学习行为。
        args = dict(title=title, kind=_SIM, period=2, next=_shift(ctx.day, 1),
                    steps=["挑一个想探索的小主题", "试着画一页灵感草稿", "补记心得，选下个方向"])
        _save(s, args, ctx.day, "自主")
        s["auto_day"] = ctx.day
        return True
    return False


def _mood(score):
    return "有点疲惫" if score < 44 else "平静" if score < 56 else "放松" if score < 68 else "轻快"


def _due(s, day):
    return sorted((r for r in s["items"] if r["state"] == _LIVE and r["kind"] == _SIM
                   and r["next"] <= day and r["last"] < day), key=lambda r: (r["next"], r["id"]))


def candidates(s, ctx):
    """按原有到期顺序取可做阶段。预览也可查询，快照不持有可写的目标引用。"""
    _check(s)
    _day(ctx.day)
    return [dict(id=r["id"], step=r["done"], title=r["title"], text=r["steps"][r["done"]])
            for r in _due(s, ctx.day)]


def complete_activity(s, ctx, link):
    """在活动完成的同一事务内校验阶段快照。允许隔日续做，不按相似标题匹配。"""
    if (getattr(ctx, "living", False) is not True or not isinstance(link, dict)
            or type(link.get("step")) is not int or link not in candidates(s, ctx)):
        return ""
    row = _find(s, link["id"])
    return "模拟活动完成，" + _advance(s, row, ctx.day)


def _score(value):
    return max(18, min(90, value))


def activity_mood(s, ctx, delta: int) -> None:
    """每次活动变化由调用方结算一次。只影响今天已有的心情，沿用原有的跨日衰减。"""
    if getattr(ctx, "living", False) is not True or type(delta) is not int or not delta:
        return
    _check(s)
    _day(ctx.day)
    if s["days"] and s["days"][-1]["day"] == ctx.day:
        today = s["days"][-1]
        today["score"] = _score(today["score"] + delta)


def tick(s, ctx):
    _check(s)
    today = _day(ctx.day)
    last = s["days"][-1] if s["days"] else None
    if last and last["day"] >= ctx.day:
        return ""
    # 只保留生活日程的粗分类。错过的日子不补记，心情影响每一天向基准衰减。
    gap = (today - _day(last["day"])).days if last else 1
    energy = 54 + round((last["score"]-54) * .65 ** min(gap, 20)) if last else 54
    habit, change = ("给自己留白", 5) if today.weekday() >= 5 else ("日常整理", 0)
    for style, delta, regex in _STYLES:
        if re.search(regex, ctx.agenda[:600]):
            habit, change = style, delta
            break
    # 连续生活开启后，即使当天没有合适的空档，也不能靠日期推进目标。
    due = [] if getattr(ctx, "living", False) is True else _due(s, ctx.day)
    # 旧模式繁忙日只安排一次，空闲日两次。每个目标在本地自然日最多自动推进一个阶段。
    capacity = 1 if change < 0 else 2
    for row in due[:capacity]:
        _advance(s, row, ctx.day)
    progress = min(capacity, len(due))
    s["days"].append(dict(day=ctx.day, score=_score(energy + change + 3*progress), habit=habit))
    del s["days"][:-60]
    created = _topic_goal(s, ctx)
    return "记录今日模拟生活" + (f"，推进 {progress} 项模拟目标" if progress else "") + ("，按兴趣新建手账" if created else "") + "。"


def _fingerprint(title):
    return hashlib.sha256(_canonical(title).encode("utf-8")).hexdigest()[:24]


def record_reading(s, ctx, title, *, source="阅读正文"):
    """主程序只在订阅返回正文时调用。按标题去重，不保留原标题或聊天文本。"""
    _check(s)
    _day(ctx.day)
    if source != "阅读正文" or not isinstance(title, str) or not title.strip():
        return ""
    normalized = _canonical(title)
    token = _fingerprint(title)
    count = 0
    for row in s["items"]:
        if (row["kind"] == _READ and row["state"] == _LIVE and row["next"] <= ctx.day
                and row["last"] < ctx.day and _canonical(row["keyword"]) in normalized and token not in row["seen"]):
            row["seen"].append(token)
            _advance(s, row, ctx.day)
            count += 1
    return f"已读正文推进了 {count} 项阅读目标。" if count else ""


def _next(row, today):
    return max(today, row["next"])


def _item(row, today):
    result = {k: deepcopy(v) for k, v in row.items() if k not in ("seen", "last")}
    remaining = len(row["steps"]) - row["done"]
    result["current"] = row["steps"][row["done"]] if row["state"] not in _CLOSED else ""
    result["due"] = _shift(_next(row, today), row["period"] * (remaining-1)) if row["state"] == _LIVE else ""
    return result


def _schedule(items, today):
    week, month = [], []
    for n in range(0, 30, 7):
        month.append(dict(start=_shift(today, n), end=_shift(today, min(n+6, 29)),
                          count=0, simulated=0, reading=0, manual=0, topics=[]))
    for row in items:
        if row["state"] != _LIVE:
            continue
        for i, step in enumerate(row["steps"][row["done"]:]):
            day = _shift(_next(row, today), row["period"] * i)
            distance = (_day(day) - _day(today)).days
            if distance >= 30:
                break
            if distance < 7:
                week.append(dict(day=day, title=row["title"], step=step, kind=row["kind"]))
            block = month[distance // 7]
            block["count"] += 1
            block[{_SIM:"simulated", _READ:"reading", _MANUAL:"manual"}[row["kind"]]] += 1
            if row["title"] not in block["topics"] and len(block["topics"]) < 3:
                block["topics"].append(row["title"])
    return sorted(week, key=lambda r:r["day"]), month


def _trail(s, today):
    result = []
    items = {r["id"]:r for r in s["items"]}
    prior = ""
    habits, last = Counter(), {}
    for row in s["days"]:
        mood = _mood(row["score"])
        label = f"{prior} → {mood}" if prior and prior != mood else mood
        result.append(dict(day=row["day"], text=row["habit"]+" · "+label, kind="生活模拟"))
        if _shift(today, -29) <= row["day"] <= today:
            habits[row["habit"]] += 1
            last[row["habit"]] = row["day"]
        prior = mood
    for event in s["events"]:
        item = items[event["id"]]
        text = event["action"]+" · "+item["title"]
        if event["action"] in ("推进", "完成") and event["done"] > 0:
            text += " · " + item["steps"][event["done"]-1]
        result.append(dict(day=event["day"], text=text, kind=item["kind"]))
    ordered = sorted(reversed(result), key=lambda row:row["day"], reverse=True)
    return ordered[:48], [dict(name=k, count=v, last=last[k]) for k,v in habits.most_common() if v >= 2]


def review(s, ctx):
    _check(s)
    _day(ctx.day)
    past = _shift(ctx.day, -6)
    days = [row for row in s["days"] if past <= row["day"] <= ctx.day]
    changes = Counter()
    kinds = {item["id"]: item["kind"] for item in s["items"]}
    for e in s["events"]:
        if past <= e["day"] <= ctx.day and e["action"] in ("推进", "完成"):
            changes[kinds[e["id"]]] += 1
    if not days and not changes:
        return ""
    text = (f"近 7 天有 {len(days)} 天模拟记录。模拟目标推进 {changes[_SIM]} 次，"
            f"实际读到相关正文的目标进度增加 {changes[_READ]} 次，人工确认 {changes[_MANUAL]} 次。")
    if days:
        habit, n = Counter(d["habit"] for d in days).most_common(1)[0]
        if n >= 2:
            text += f"「{habit}」出现 {n} 天。"
        text += "模拟心情" + _mood(days[-1]["score"]) + "。"
    return text


def view(s, ctx):
    _check(s)
    _day(ctx.day)
    items = [_item(row, ctx.day) for row in s["items"]]
    week, month = _schedule(items, ctx.day)
    trail, habits = _trail(s, ctx.day)
    return dict(today=ctx.day, limit=_LIMIT, auto=s["auto"], items=items, week=week, month=month,
                trail=trail, mood=_mood(s["days"][-1]["score"]) if s["days"] else "",
                habits=habits, review=review(s, ctx))


def plan(s, ctx):
    _check(s)
    _day(ctx.day)
    today = [row for row in s["items"] if row["kind"] == _SIM and row["last"] == ctx.day and
             row["state"] in (_LIVE, _DONE) and row["done"]]
    if today:
        row = today[0]
        phrase = "今天手账标记的阶段是"
        step = row["steps"][row["done"]-1]
    else:
        rows = sorted((row for row in s["items"] if row["state"] == _LIVE and row["kind"] == _SIM),
                      key=lambda r: r["next"])
        if not rows:
            return ""
        row = rows[0]
        phrase = "今天可安排" if row["next"] <= ctx.day else row["next"] + "再安排，今天只作准备"
        step = row["steps"][row["done"]]
    literal = json.dumps([row["title"], step], ensure_ascii=False)
    return f"仅供虚构生活日程参考，计划不算实际完成，勿主动分享。{phrase}该模拟目标与阶段 {literal}。"[:130]


def hint(s, ctx):
    if not _ASK.search(myself.own(ctx.text)) or re.search(r"帮我|我的目标|我的计划|替我", ctx.text):
        return ""
    _check(s)
    rows = [r for r in s["items"] if r["state"] in (_LIVE, _DONE)]
    rows.sort(key=lambda row: (_canonical(row["title"]) not in _canonical(ctx.text),
                               row["state"] == _DONE, row["next"]))
    mood = "模拟心情" + _mood(s["days"][-1]["score"]) + "。" if s["days"] else ""
    if not rows:
        return mood
    item = rows[0]
    count = f"{item['done']}/{len(item['steps'])}"
    label = {_SIM:"仅为角色模拟，不能当作真实行动", _READ:"按相关订阅正文计数，不推断已读完整原文",
             _MANUAL:"进度只由管理员确认，不声称自行执行"}[item["kind"]]
    title = "「" + item["title"] + "」"
    next_text = ("下一步「" + item["steps"][item["done"]] + "」。") if item["state"] == _LIVE else "已结束。"
    return f"{mood}{label}。{title}进度 {count}，{next_text}"[:130]


def forget(s, uid, sid, texts):
    # 计划只由管理员和已确认的白饭兴趣产生，不属于群员。个人或群聊遗忘不应
    # 因为名字相同而删除所有人格的公共计划。全局清理可按标题或阶段精确匹配。
    if uid or sid:
        return
    _check(s)
    words = {_canonical(t) for t in texts if isinstance(t, str) and t.strip()}
    fingerprints = {_fingerprint(v) for v in words}
    gone = set()
    for row in s["items"]:
        visible = {_canonical(v) for v in (row["title"], row["keyword"], *row["steps"]) if v}
        if visible & words or fingerprints.intersection(row["seen"]):
            gone.add(row["id"])
    _drop(s, gone)
