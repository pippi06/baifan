"""主动消息的统一入口：没人叫也会发的东西，守什么规矩都写在 KINDS 这张表里。

不进这张表的：对刚才某句话的答复（包括接话、插话、复读、戳回去、睡醒补回、画图点歌的迟到结果）
和系统通知（模型报错告诉管理员）。那些有人在等，不能按「主动消息」去拦。

用法：决定要不要发时 check(stage="plan")，每一段真正发出去之前 check(stage="send")。群里的先 claim 占住，
发完 sent 记间隔和账本，最后 release。各功能自己特有的条件（有没有素材、值不值得说、每日次数怎么数）留在原处。

几种同时想在一个群里发：先占到的先发，别的顺延。没占到、或被间隔挡回去的会登记「等着」；间隔一过，头
YIELD 秒先让给最久没在这个群发过的那种（一样久就按表里的先后），它没来再谁来谁发。所以每一种都轮得到。
日报和水群榜的时间是主人定死的，不排队：快到点时别的先让开，发完别的再隔开。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from astrbot.api import logger

from . import automation_hooks as jobs
from .contact_consent import heard
from .route_policy import permitted
from .util import day_str, in_window, now_local, parse_hhmm

KEY = "bhv:group_spoke"   # {群号: 最近一次主动发东西的时间}。2.9.21 起就是这个格式，别改，退回旧版还要读
LOG = "outbound:log"      # 账本。旧版不认识，不受影响
LEAD = 15                 # 日报、水群榜前这么多分钟内，别的先不发
YIELD = 20 * 60           # 间隔过了以后，头这么久先让给等得最久的
KEEP = 7 * 86400
MOST_SENT, MOST_HELD = 300, 200   # 发过的和拦下的分开限，拦下的再多也挤不掉发过的

LIMITS = {
    "master": "总开关", "module": "自己的开关", "list": "名单", "refuse": "说过别找我", "mute": "/闭嘴",
    "called": "只在被叫时回复", "quiet": "安静时间", "sleep": "⟨她⟩在睡", "cap": "每天上限", "gap": "间隔", "budget": "预算",
}


@dataclass(frozen=True)
class Kind:
    """一种主动消息。limits：True 守，False 不守（why 里写理由），没写的和它无关；也可以是 (brain, gid, uid) → 布尔。
    why 也用来给「守」的加说明。cap、budget 之外的都由 look 统一核对；cap 各家数法不同，数在原处，这里只认「填 0 就是关」。"""

    name: str
    group: str            # chat 主动找人聊的、timed 定好时间的、asked 主人点名要的
    where: str
    job: str              # 自动化中心里归哪个任务管
    on: object            # 自己的开关：(brain, gid, uid) → 布尔
    limits: dict
    why: dict = field(default_factory=dict)
    waits: bool = True    # 会自己再来问的；音乐、表情只在聊到时才有机会，过了就过了


@dataclass(frozen=True)
class Verdict:
    ok: bool = True
    code: str = ""
    why: str = ""
    wait: float = 0.0     # 大概还要等多少秒；0 是等也没用，得有人改设置或到明天


OK = Verdict()


def _no(code, why, wait=0.0):
    return Verdict(False, code, why, max(float(wait), 0.0))


# ----------------------------------------------------------------------
# 规则表
# ----------------------------------------------------------------------

def _queue(brain):
    from . import reach_queue
    return reach_queue


def _sleep_mode(brain):
    from . import life_state
    return life_state.sleep_mode(brain)


def _social(kind):
    def on(brain, gid="", uid=""):
        social = getattr(brain, "social250", None)
        return bool(social and social.on(kind))
    return on


def _fun_report(brain, gid="", uid=""):
    fun = getattr(getattr(brain, "social250", None), "owner", None)
    fun = fun.modules.get("fun") if fun is not None else None
    return bool(fun and fun.reports_on(gid))


def _zone(brain, gid="", uid=""):
    owner = getattr(getattr(brain, "social250", None), "owner", None)
    zone = owner.modules.get("qzone") if owner is not None else None
    return bool(zone and zone.posts_itself())


_GROUP = dict(master=True, module=True, list=True, mute=True, called=True, quiet=True, sleep=True, cap=True)

# 先后有意义：同样久没发过时，排在前面的先发；页面也照这个顺序列。
KINDS = {
    "life_share": Kind(
        "跟群里说自己的事", "chat", "群里", "share",
        lambda b, g="", u="": b.life_on() and b.cb("life", "share", False),
        dict(_GROUP, gap=True, budget=True)),
    "group_ask": Kind(
        "在群里问没聊完的事", "chat", "群里", "reach",
        lambda b, g="", u="": _queue(b).groups_on(b),
        dict(_GROUP, refuse=True, gap=True, budget=True),
        dict(refuse="看的是被问到的那个人")),
    "reading": Kind(
        "转一篇见闻", "chat", "群里", "share", _social("reading"),
        dict(_GROUP, gap=True), dict(cap="音乐、表情、见闻合起来数，每个群分开；见闻一天最多一篇")),
    "music": Kind(
        "聊到时分享一首歌", "chat", "群里和私聊", "share", _social("music"),
        dict(_GROUP, refuse=True, gap=True), dict(cap="音乐、表情、见闻合起来数，每个群、每个人分开"), waits=False),
    "sticker": Kind(
        "聊到时发自己做的表情", "chat", "群里和私聊", "share", _social("sticker"),
        dict(_GROUP, refuse=True, gap=True), dict(cap="音乐、表情、见闻合起来数，每个群、每个人分开"), waits=False),
    "dm": Kind(
        "主动私聊", "chat", "私聊", "reach", lambda b, g="", u="": b.reach_on(),
        dict(master=True, module=True, list=True, refuse=True, quiet=True, sleep=True, cap=True, gap=True, budget=True),
        dict(gap="按人算，不和群里共用")),
    "agenda": Kind(
        "日历提醒和生日", "timed", "私聊", "reach", lambda b, g="", u="": b.reach_on(),
        dict(master=True, module=True, list=True, refuse=True, quiet=True, sleep=True, cap=False, gap=False,
             budget=lambda b, g="", u="": not _queue(b).active(b)),
        dict(quiet="过了安静时间当天再发", sleep="等⟨她⟩醒了当天再发",
             cap="你定好的事，不占每天的次数；次数填 0，或给这个人单独设了上限，才停", gap="到点就该说，不等间隔；给这个人单独设了间隔才等",
             budget="「主动联系先排队」开着时照发，关着时预算用完就不发")),
    "digest": Kind(
        "群日报", "timed", "群里", "share", _social("digest"),
        dict(_GROUP, gap=False),
        dict(gap="时间是你定的，到点就发；快到点时别的先让开")),
    "rank": Kind(
        "水群榜", "timed", "群里", "rank", _fun_report,
        dict(_GROUP, gap=False, budget=False, sleep=lambda b, g="", u="": _sleep_mode(b) != "no_reach"),
        dict(master="只看自动化有没有暂停，聊天功能关了榜也照发", gap="时间是你定的，到点就发；快到点时别的先让开",
             sleep="睡觉时选「只停主动联系」照发，选别的就不发", budget="榜照发，预算用完只是不写点评")),
    "zone": Kind(
        "自动发说说", "timed", "QQ 空间", "zone", _zone,
        dict(master=True, module=True, cap=True, quiet=False, sleep=False, budget=False),
        dict(master="只看自动化有没有暂停，聊天功能关了也照发", quiet="发在空间里不吵人，时段在空间页定", sleep="发在空间里不吵人，时段在空间页定",
             budget="一天最多写一次，不看聊天预算")),
    "manual": Kind(
        "你让⟨她⟩现在就找", "asked", "私聊和群里", "reach", lambda b, g="", u="": bool(g) or b.private_allowed(),
        dict(master=True, module=True, list=lambda b, g="", u="": bool(g), refuse=True, mute=True, called=True,
             quiet=False, sleep=False, cap=False, gap=False, budget=True),
        dict(list="你点名的人不在名单里也发，群要在名单里", mute="群里有人让⟨她⟩闭嘴就不发",
             quiet="你亲自点的，马上就发", sleep="你亲自点的，马上就发", cap="你亲自点的，不数次数",
             gap="你亲自点的，不等间隔")),
}
_ORDER = {key: n for n, key in enumerate(KINDS)}


def obeys(brain, kind: str, limit: str, gid: str = "", uid: str = ""):
    """守 True，不守 False，不相干 None。"""
    rule = KINDS[kind].limits.get(limit)
    return bool(rule(brain, gid, uid)) if callable(rule) else rule


# ----------------------------------------------------------------------
# 核对
# ----------------------------------------------------------------------

def quiet_left(brain) -> float:
    """安静时间里返回还剩多少秒，不在返回 0。"""
    dt, window = now_local(brain.tz_hours), str(brain.c("air", "quiet_hours", "") or "")
    if not in_window(dt, window):
        return 0.0
    hour, minute = map(int, re.findall(r"\d+", window)[2:])
    return max((hour * 60 + minute - dt.hour * 60 - dt.minute) % 1440, 1) * 60.0


def refused(brain, uid: str) -> str:
    """他说过别主动找他。刚说、还在写库的也算。"""
    if not uid:
        return ""
    if uid in getattr(getattr(brain, "social250", None), "_pending_consent", ()):
        return "正在核对对方的联系意愿"
    stop = brain.db.reach_stop(uid)
    return "" if not stop else "⟨她⟩听出来对方不想被主动找" if heard(stop) else "对方说过别主动找"


def _listed(brain, kind, gid, uid, policy) -> str:
    """不在名单里的原因；在就返回空。"""
    policy = brain._read_policy(brain._route_path) if policy is None else policy
    if gid:
        if kind != "rank" and not brain.group_allowed(gid):   # 水群榜按娱乐模块自己的群名单
            return "这个群没开"
        allowed = permitted(policy, "groups", gid)
        return "" if allowed is True else "核对不了分流名单，先不发" if allowed is None else "分流里关了这个群"
    if not brain.private_allowed():
        return "私聊关着"
    allowed = permitted(policy, "people", uid)
    if allowed is not True:
        return "核对不了分流名单，先不发" if allowed is None else "分流里关了他的私聊"
    from . import reach
    entry = reach.load(brain.db, reach.LIST_KEY).get(uid)
    if kind in ("dm", "agenda"):
        return "" if isinstance(entry, dict) and entry.get("on") else "没打开对他的主动联系"
    # 音乐和表情有自己的名单；他在主动名单里被关掉或这次跳过，也不发
    return "" if entry is None or entry.get("on") and not entry.get("skip") else "关了对他的主动联系"


def look(brain, kind: str, *, gid: str = "", uid: str = "", stage: str = "plan", only=None, skip=(),
         policy=None) -> Verdict:
    """只看不记，同步。gid 有值就是发到群里，这时 uid 是被问到的人。预算要查账，在 check 里看。
    only、skip 挑着看几项，用在还没定下发给谁、或者那一项已经在别处算过的时候。"""
    rule, now = KINDS[kind], time.time()

    def picked(limit):
        return limit in only if only is not None else limit not in skip

    def wants(limit):
        return picked(limit) and obeys(brain, kind, limit, gid, uid)

    if wants("master") and (kind not in ("rank", "zone") and not brain.enabled() or not jobs.allowed(
            brain, "reach" if kind in ("music", "sticker") and not gid and uid else rule.job)):
        return _no("master", "总开关关着，或主动行为已暂停")
    if wants("module") and not rule.on(brain, gid, uid):
        return _no("module", f"「{rule.name}」关着")
    if wants("list") and (gid or uid) and (why := _listed(brain, kind, gid, uid, policy)):
        return _no("list", why)
    if wants("refuse") and (why := refused(brain, uid)):
        return _no("refuse", why)
    if gid:
        air = brain.airs.get(gid)
        if wants("mute") and now < (until := air.muted_until if air is not None else 0.0):
            return _no("mute", "有人让⟨她⟩在这个群闭嘴", until - now)
        if wants("called"):
            from .chat.round_settings import ReplySettings
            if ReplySettings.capture(brain, gid).get("air", "called_only", False):
                return _no("called", "这个群设了只在被叫时回复")
    if wants("quiet") and (left := quiet_left(brain)):
        return _no("quiet", "安静时间", left)
    if wants("sleep") and _asleep(brain, kind):
        return _no("sleep", "⟨她⟩在睡觉", 600)
    if kind in ("dm", "group_ask", "agenda") and picked("cap"):
        from . import reach
        if reach.off(brain):
            return _no("cap", reach.OFF)
    if gid and wants("gap"):
        if left := wait(brain, gid, kind, soon=stage == "plan"):
            return _no("gap", "这个群刚主动发过别的，或日报、水群榜马上要发，隔一会儿", left)
        if stage == "plan" and (first := _elder(brain, gid, kind)):
            return _no("gap", f"先让给等得更久的「{KINDS[first[0]].name}」", first[1])
    return OK


def _asleep(brain, kind) -> bool:
    if kind == "rank":   # 睡着时被叫醒那半小时，回话都照常，榜单也照常
        from . import life_state
        return life_state.asleep(brain)
    return bool(getattr(brain, "_life_sleeping", False)) and brain.life_on()


async def check(brain, kind: str, *, gid: str = "", uid: str = "", stage: str = "plan", only=None, skip=(),
                later: bool = True) -> Verdict:
    """决定时和每一段发出前各调一次。被拦下的记进账本，没开的不记（本来就没打算发）。
    later：这次被拦还会不会自己再来；不会的话账本里写「没发」而不是「往后挪」。"""
    found = look(brain, kind, gid=gid, uid=uid, stage=stage, only=only, skip=skip)
    if (found.ok and stage == "plan" and (only is None or "budget" in only) and "budget" not in skip
            and obeys(brain, kind, "budget", gid, uid) and await brain.over_budget()):
        found = _no("budget", "今天或这个月的预算用完了")
    if not found.ok:
        held(brain, kind, found, gid=gid, uid=uid, stage=stage, later=later)
    return found


# ----------------------------------------------------------------------
# 群里的占位、间隔、先后
# ----------------------------------------------------------------------

def _state(brain) -> dict:
    st = brain.__dict__.get("_group_pace")
    if st is None:
        try:
            saved = json.loads(brain.db.kv_get(KEY, "") or "{}")
            saved = {str(g): float(t) for g, t in saved.items()}
        except (AttributeError, TypeError, ValueError):
            saved = {}
        st = brain.__dict__["_group_pace"] = dict(last=saved, busy={}, want={})
    return st


def _interval(brain) -> float:
    social = getattr(brain, "social250", None)
    return (social.cfg["interval"] if social else 90) * 60


def take(brain, gid: str, who: str) -> None:
    _state(brain)["busy"].setdefault(gid, set()).add(who)


def claim(brain, kind: str, gid: str) -> bool:
    """占住这个群：从决定要发到发完可能隔着一次模型调用，这期间别的功能不插进来。
    被别人占着就登记等着、返回 False；到点必发的不让。"""
    st = _state(brain)
    if st["busy"].get(gid, set()) - {kind} and obeys(brain, kind, "gap", gid):
        _want(brain, kind, gid, 60)
        return False
    take(brain, gid, kind)
    st["want"].get(gid, {}).pop(kind, None)   # 轮到了；写不写得出来是它自己的事
    return True


def release(brain, kind: str, gid: str) -> None:
    busy = _state(brain)["busy"]
    busy.get(gid, set()).discard(kind)
    if not busy.get(gid):
        busy.pop(gid, None)


def _want(brain, kind, gid, left) -> None:
    """登记「等着」。会自己再来的，等到间隔过后再留一会儿；要碰上话头的，留一天。"""
    st, now = _state(brain), time.time()
    until = now + (left + 15 * 60 if KINDS[kind].waits else 86400)
    mine = st["want"].setdefault(gid, {})
    mine[kind] = max(mine.get(kind, 0.0), until)


def _able(brain, kind: str, gid: str) -> bool:
    """等着的那种今天在这个群还有没有机会。关了、挪出名单、次数到顶了，就不用别的再让它。"""
    if not KINDS[kind].on(brain, gid):
        return False
    social = getattr(brain, "social250", None)
    return kind not in ("music", "sticker", "reading") or social is None or (
        social._listed(kind, "g:" + gid) and social._quota(kind, "g:" + gid).code != "cap")


def _elder(brain, gid: str, kind: str):
    """间隔刚过时，有没有比它更久没发过、也在等的。返回 (哪种, 还让多少秒) 或 None。"""
    st, now = _state(brain), time.time()
    last = st["last"].get(gid, 0.0)
    left = last + _interval(brain) + YIELD - now
    others = [k for k, until in list(st["want"].get(gid, {}).items()) if k != kind and until > now]
    if not others or not 0 < last <= now or left <= 0:
        return None
    before = {}
    for row in _log(brain):
        if row[2] == "g:" + gid and row[3] in ("sent", "unknown", "refused"):
            before[row[1]] = max(before.get(row[1], 0.0), row[0])
    mine = (before.get(kind, 0.0), _ORDER[kind])
    ahead = [(before.get(k, 0.0), _ORDER[k], k) for k in others if _able(brain, k, gid)]
    first = min(ahead, default=None)
    return (first[2], left) if first and first[:2] < mine else None


def _spoke(brain, gid: str, fixed: bool) -> None:
    """间隔设得很长时，日报、水群榜发过之后别的只等一个半小时，不然天天到点发，永远轮不到别的。"""
    st, now = _state(brain), time.time()
    early = max(_interval(brain) - 90 * 60, 0) if fixed else 0
    st["last"][gid] = max(st["last"].get(gid, 0.0) if st["last"].get(gid, 0.0) <= now else 0.0, now - early)
    # 间隔最长一天，更早的不用记
    st["last"] = {g: t for g, t in st["last"].items() if now - t < 2 * 86400}


def _save(brain) -> None:
    """在库线程里跑。写的时候再取最新的，先排队的旧快照盖不掉后来的。"""
    with brain.db.transaction():
        brain.db.kv_set(KEY, json.dumps(_state(brain)["last"]))
        brain.db.kv_set(LOG, json.dumps(_log(brain), ensure_ascii=False, separators=(",", ":")))


def spoke(brain, gid: str, *, fixed: bool = False) -> None:
    _spoke(brain, gid, fixed)
    brain.spawn(brain.db.run(_save, brain))


def wait(brain, gid: str, who: str, *, soon: bool = True) -> float:
    """这个群还要等多少秒才轮得到 who 主动发；0 就是现在可以。soon=False 是发送前的复查，不再看榜单快不快到点。"""
    st, now = _state(brain), time.time()
    left = 60.0 if st["busy"].get(gid, set()) - {who} else 0.0
    last = st["last"].get(gid, 0.0)
    if last <= now:   # 时钟往回拨过就不认，免得一直等
        left = max(left, last + _interval(brain) - now)
    return max(left, _fixed(brain, gid) if soon else 0.0, 0.0)


def _fixed(brain, gid: str) -> float:
    """日报、水群榜马上要在这个群发：等它发完。过了点还没发的只多等十分钟。"""
    social = getattr(brain, "social250", None)
    if social is None:
        return 0.0
    times = []
    if social.cfg["digest"] and gid in social.cfg["digest_groups"].split(",") and social._due("digest", "g:" + gid):
        times.append((social.cfg["time"], brain.tz_hours))
    fun = social.owner.modules.get("fun")
    if fun is not None and (at := fun.report_at(gid)):
        times.append((at, fun.tz_hours))
    left = 0.0
    for at, zone in times:
        dt, (hour, minute) = now_local(zone), parse_hhmm(at)
        ahead = hour * 60 + minute - dt.hour * 60 - dt.minute
        if -10 <= ahead <= LEAD:
            left = max(left, max(ahead, 0) * 60 + 60)
    return left


# ----------------------------------------------------------------------
# 账本：[时间, 哪种, 发到哪, 结果, 原因码, 原因, 还会不会再来]
# 结果：sent 送达，unknown 没回执，refused QQ 不收，failed 没发成，held 拦下。不存正文，群里、私聊里的记录本来就有。
# ----------------------------------------------------------------------

def _log(brain) -> list:
    rows = brain.__dict__.get("_outbound_log")
    if rows is None:
        try:
            rows = [r for r in json.loads(brain.db.kv_get(LOG, "") or "[]")
                    if isinstance(r, list) and len(r) == 7 and type(r[0]) in (int, float) and r[1] in KINDS
                    and all(isinstance(x, str) for x in r[2:6])]
        except (AttributeError, TypeError, ValueError):
            rows = []
        brain.__dict__["_outbound_log"] = rows
    return rows


def _add(brain, kind, target, result, code="", why="", later=False) -> None:
    now = time.time()
    rows = [r for r in _log(brain) if now - KEEP < r[0] <= now + 60]
    rows.append([round(now, 1), kind, target, result, code, str(why)[:80], bool(later)])
    for stopped, most in ((True, MOST_HELD), (False, MOST_SENT)):
        extra = sum((r[3] == "held") == stopped for r in rows) - most
        for row in [r for r in rows if (r[3] == "held") == stopped][:max(extra, 0)]:
            rows.remove(row)
    brain.__dict__["_outbound_log"] = rows


def _target(kind, gid, uid) -> str:
    return "g:" + gid if gid else "p:" + uid if uid else "zone" if kind == "zone" else ""


def held(brain, kind: str, found: Verdict, *, gid: str = "", uid: str = "", stage: str = "plan", later: bool = True) -> None:
    """拦下了：登记等着，记一笔。同一天同一种同一处同一个原因只记头一次，每半分钟看一眼的不会刷屏。"""
    if gid and found.code == "gap" and stage == "plan":
        _want(brain, kind, gid, found.wait)
    if stage == "plan" and found.code in ("master", "module"):
        return
    target, day = _target(kind, gid, uid), day_str(time.time(), brain.tz_hours)
    for row in reversed(_log(brain)):
        if row[1:3] == [kind, target] and row[3] == "held" and row[4] == found.code:
            if day_str(row[0], brain.tz_hours) == day:
                return
            break
    _add(brain, kind, target, "held", found.code, found.why, later and found.wait > 0)
    brain.spawn(brain.db.run(_save, brain))


def status_of(exc) -> str:
    """平台报的错归成账本里的结果：明确不收、没提交出去、结果不明。"""
    code = getattr(exc, "code", "" if isinstance(exc, RuntimeError) else "unknown")
    return "refused" if code == "failed" else "failed" if code in ("", "unavailable", "unsupported", "paused") else "unknown"


WHY = {"refused": "多半是被禁言，或被删了好友", "failed": "QQ 连接这会儿用不了，没发出去", "unknown": "QQ 没给回执，可能送到了，不补发"}


async def sent(brain, kind: str, result: str, *, gid: str = "", uid: str = "", why: str = "", note: str = "") -> None:
    """发完（或没发成）记一笔。提交过的都占这个群的间隔：没回执的多半送到了，被拒的紧接着再试也是被拒。
    note：功能替她发的东西，在群记录里留一句，问起来她知道。她自己说的话由 _record_bot 记全文，不用传。"""
    if gid and result in ("sent", "unknown", "refused"):
        _spoke(brain, gid, KINDS[kind].group == "timed")
    _add(brain, kind, _target(kind, gid, uid), result, "", why or WHY.get(result, ""))
    try:
        await brain.db.run(_save, brain)
    except Exception as exc:   # 停用时库已经关了，或这一下正好写不进：只丢这笔账，发出去的话照样要记进聊天记录
        logger.debug("[白饭] 主动消息的账没存进去。类型 %s", type(exc).__name__)
    if note and gid and result == "sent":
        await brain.note_sent(gid, note)


# ----------------------------------------------------------------------
# 面板
# ----------------------------------------------------------------------

def _cap(brain, kind) -> tuple:
    """每天最多几次：(怎么算, 几次)。"""
    social = getattr(brain, "social250", None)
    if kind in ("music", "sticker", "reading"):
        return ("shared", social.cfg["daily"] if social else 0)
    if kind in ("dm", "group_ask"):
        queue, most = _queue(brain), max(brain.ci("reach", "daily_max", 2), 0)
        if kind == "group_ask" or queue.active(brain):
            most = queue.limits(brain, "", {}, kind == "group_ask")["cap"]
        return ("person" if kind == "dm" else "group", most)
    if kind == "zone":
        zone = social.owner.modules.get("qzone") if social else None
        return ("all", zone.studio.cfg["limit"] if zone and zone.studio.managed and not zone.studio.broken else 1)
    return ("all", 1) if kind == "life_share" else ("group", 1) if kind in ("digest", "rank") else ("event", 1)


def view(brain) -> dict:
    """规则表和最近七天的账，给「主动联系」页。"""
    now, rows, today = time.time(), [], day_str(time.time(), brain.tz_hours)
    log = [r for r in _log(brain) if now - r[0] < KEEP]
    for key, rule in KINDS.items():
        rows.append(dict(
            key=key, name=rule.name, group=rule.group, where=rule.where, on=bool(rule.on(brain, "", "")),
            limits={k: obeys(brain, key, k) for k in LIMITS}, why=dict(rule.why), cap=list(_cap(brain, key)),
            today=sum(r[1] == key and r[3] in ("sent", "unknown") and day_str(r[0], brain.tz_hours) == today
                      for r in log)))
    return dict(
        kinds=rows, labels=dict(LIMITS), interval=int(_interval(brain) // 60),
        quiet=str(brain.c("air", "quiet_hours", "") or ""),
        log=[dict(zip(("ts", "kind", "target", "result", "code", "why", "later"), r)) for r in reversed(log)])
