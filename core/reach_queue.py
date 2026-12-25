"""主动联系的候选队列（2.4.0）。设置 reach.queue 打开时接管主动私聊每十分钟的那一轮检查。

宁可不发：候选可以大量产生、大量放弃，每日上限不是任务量。
- 产生：只用本地数据，不调模型。来源有未完话题到期、日历提醒、她今天的新鲜事、和他兴趣沾边的事、
  偶尔想起的共同经历、节日、问候；好久没聊只给别的由头加分，不单独成候选。同一对象同一件事按 match_key
  去重，处理过的在冷却期内不再产生，过了最晚有效时间就过期。
- 决定：本地打分，结论五选一——立即发、稍后发（改建议时间）、等他出现再提（他来聊天时当轮顺口提）、
  合并（同一对象只发最有价值的一条）、放弃。一轮最多发一条、生成一次，话题复核最多额外整理一页。
- 发送：事务里先领取，再生成、复核、发送、记账（bf_reach_log 与 kv reach:state 同一事务）。话题类严格按
  due → claim → prepare_queue → 生成 → still_open → 发送 → asked，任何一步放弃都 release。
  重启后「已领取未确认」的转待核对，不补发，联系记录里留一笔。
- 退避（按人设和对象）：第一次没回延长间隔，连着没回每次降一档，三次没回暂停到他再开口；他回一次恢复一档。
  他明确说别主动找他就停（按人，不分人设），直到他明确说可以；面板能看、能解除。
- 日历提醒不受档位、退避和预算暂停影响，照常领取防重。但他说过别主动找他、或者每天次数填了 0，就不私聊。
- 每天次数（reach.daily_max）是硬上限，档位只在它里面起作用。
- 群里（reach.group）：只有群里来的公开话题能发回那个群；私聊来的绝不进群。
"""

from __future__ import annotations

import asyncio
import math
import re
import secrets
import time
from dataclasses import dataclass, field

from astrbot.api import logger

from . import agenda, behavior, life_state, lunar, markers, memory, outbound, reach, tells, topics
from . import automation_hooks as jobs
from .behavior import ON_BOT_SENT, ON_FORGET, ON_MESSAGE, TEMP_BLOCKS, hook
from .contact_consent import HEARD, consent, heard as overheard, pause, refusal
from .metering import receipts
from .reach_candidates import (
    COOLDOWN, DORMANT, FESTIVALS, GROUP_ACTIVE, PRIORITY, SHARED_CHANCE, CandidateRound, Who, _at, _queue_persona,
)
from .scoped import contact, contact_block
from .util import clip, day_str
from .reach_content import (
    PRIVATE_WINDOW, _cue, _gone, _group_prompt, _hits, _likes, _local, _material, _private_prompt, _topic_cue,
)
from .chat.language import BASE_RULES, SPEAKABLE
from .chat.round_settings import ReplySettings, use_settings

LEVELS = ("cold", "slow", "natural", "active", "clingy")
LEVEL_LABEL = {"custom": "自定义", "cold": "高冷", "slow": "慢热", "natural": "自然", "active": "主动", "clingy": "黏人"}
# 档位：每天上限、两次主动之间至少隔几小时、价值门槛（0-100）。高冷三天最多一次，多数日子不发。
TABLE = {"cold": (1, 72.0, 85), "slow": (1, 24.0, 70), "natural": (2, 8.0, 55), "active": (4, 4.0, 45),
         "clingy": (8, 1.5, 30)}
CUSTOM_BAR = 30          # 自定义沿用原来的每日上限和间隔，门槛取最低：够条件就可以发，和 2.3.2 一样
WAIT_BAND = 25           # 价值差门槛不到这么多的留着，等他来聊天时顺口提；差得更多直接放弃
SOURCE_LABEL = {"topic": "未完话题", "agenda": "日历提醒", "life": "⟨她⟩的新鲜事", "interest": "和他兴趣有关",
                "shared": "共同经历", "anniversary": "节日", "greet": "问候"}
VERDICT_LABEL = {"send": "立即发送", "later": "稍后发送", "wait": "等他出现再提", "merge": "合并", "drop": "放弃"}
STATUS_LABEL = {"pending": "排队中", "claimed": "发送中", "sent": "已发送", "uncertain": "待核对", "dropped": "已放弃",
                "merged": "已合并", "expired": "已过期", "hinted": "已在聊天里提过"}
HINT = ("life", "interest", "shared", "anniversary")   # 他来聊天时当轮提给她的（话题由未完话题自己提醒）
GROUP_WINDOW = 6 * 3600
LATE_WINDOW = 72 * 3600      # 判了没回以后他再开口，这么久以内仍补认为回应
REFUSE_WINDOW = 30 * 86400   # 她主动找过他之后这么久以内，私聊里说「别找我了」当成拒绝
PAUSE_AFTER = 3              # 连着这么多次没回，暂停普通主动联系，等他先开口
PRESENT = 20 * 60            # 他这么久以内刚私聊过她：人就在，不另发，聊天时顺口提
CLAIM_STALE = 3600           # 本进程领了这么久还没下文的，也转待核对
TOPIC_PASS_DELAY = 3 * 86400


# ----------------------------------------------------------------------
# 本进程状态
# ----------------------------------------------------------------------

class _State:
    def __init__(self) -> None:
        self.boot = secrets.token_hex(6)       # 领取标记带上它；对不上的是重启前领的，转待核对
        self.watch: set | None = None          # {(persona, target)} 还在等回应或暂停中的；None 表示要重新读
        self.hinted: dict[str, tuple] = {}     # sid → (时间, [候选编号])：当轮提给她的，回复发出后算提过
        self.swept = ""
        self.cursor: dict[int, str] = {}  # 同档同分按对象轮换，不再固定优先较小的账号
        self.busy_groups: set[str] = set()  # 自动检查与面板手动发送不能同时占用同一群


def _st(host) -> _State:
    st = host.__dict__.get("_reach_queue")
    if st is None:
        st = host.__dict__["_reach_queue"] = _State()
    return st


def active(brain) -> bool:
    """候选队列开着（新表可用且 reach.queue 打开）。关着时主动私聊完全按 2.3.2 走。"""
    return behavior.enabled(brain, "queue")


def groups_on(brain) -> bool:
    """群聊主动联系那一路能不能跑：插件开着、队列和 reach.group 都开着。不看主动私聊总开关和私聊开关。"""
    return brain.enabled() and active(brain) and bool(behavior.setting(brain, "reach", "group"))


# ----------------------------------------------------------------------
# 档位和退避
# ----------------------------------------------------------------------

def _custom_base(daily_max: int) -> int:
    return 4 if daily_max >= 8 else 3 if daily_max >= 4 else 2 if daily_max >= 2 else 1


def _base(host) -> int:
    """设置的档位往下还能降几档（自定义按每日上限折算）。每次现读设置。"""
    level = behavior.setting(host, "reach", "level")
    return _custom_base(max(host.ci("reach", "daily_max", 2), 1)) if level == "custom" else LEVELS.index(level)


def limits(host, uid: str, state: dict, group: bool = False) -> dict:
    """此刻对这个对象的有效档位：每日上限、最小间隔（小时）、价值门槛。退避降档在这里算；按人覆盖（reach.cap、
    reach.gap）继续有效并优先。群里的上限取档位上限的一半（向上取整）。设置每次现读，不缓存。"""
    level = behavior.setting(host, "reach", "level")
    drop = max(int(state.get("drop", 0) or 0), 0)
    daily_max = max(host.ci("reach", "daily_max", 2), 0)   # 主人填的硬上限，0 就是关
    min_gap = max(host.cf("reach", "min_gap_hours", 20.0), 0.0)
    greet_gap = max(host.cf("reach", "greet_gap_hours", 4.0), 0.0)
    if level == "custom" and not drop:
        effective, (cap, gap, bar) = "custom", (daily_max, min_gap, CUSTOM_BAR)
    else:
        base = _base(host)
        effective = LEVELS[max(base - drop, 0)]
        cap, gap, bar = TABLE[effective]
        cap = min(cap, daily_max)
        if level == "custom":
            gap = max(gap, min_gap)
    if group:
        cap = math.ceil(cap / 2)
    rules = {"max": cap, "gap": gap, "greet_gap": greet_gap}
    if uid and not group:
        rules = contact(host, uid, rules)
    return dict(level=level, effective=effective, drop=drop, cap=int(rules["max"]), gap=float(rules["gap"]),
                greet_gap=float(rules["greet_gap"]), bar=bar)


def _missed(s: dict, now: float, base: int, blind: bool = False) -> None:
    """又一次没回：第一次只延长间隔，之后每次降一档（最多降到高冷），三次暂停。
    blind：群里那条连回执都没有。群里总有人跟她说话，连续没回的次数老被清零，等不到第二次，所以这种每次都降。"""
    s["misses"] = int(s.get("misses", 0) or 0) + 1
    if s["misses"] >= 2 or blind:
        s["drop"] = min(int(s.get("drop", 0) or 0) + 1, base)
    if s["misses"] >= PAUSE_AFTER:
        s["paused"] = True
    s["missed_at"] = now


def _answered(s: dict, now: float, restore: bool, base: int) -> None:
    """他回了（或重新开口）：清掉连续没回、解除暂停；回应了她的主动消息才恢复一档。
    降的档数先按此刻的档位收一下（档位改低过），保证每次回应都实打实回升一档。"""
    s["misses"] = 0
    s["paused"] = False
    s["heard_at"] = now
    if restore:
        s["drop"] = max(min(int(s.get("drop", 0) or 0), base) - 1, 0)


def _tidy(s: dict) -> dict:
    """全是默认值的状态不留。"""
    if int(s.get("misses", 0) or 0) or int(s.get("drop", 0) or 0) or s.get("paused") or s.get("last_sent"):
        return s
    return {}


# ----------------------------------------------------------------------
# 一轮检查
# ----------------------------------------------------------------------

@dataclass
class _Plan:
    who: Who
    ready: list = field(default_factory=list)   # 可以发的，最有价值的在前


class _Round(CandidateRound):
    """在本轮对象与候选快照上评估可发状态，投递前还会复查。"""

    def judge(self, db, who: Who, rows, forced: bool = False) -> tuple[list, list]:
        """这个对象到了建议时间的候选逐条下结论。返回 (可以发的，最有价值的在前), [(行, 结论, 理由, 新建议时间)]。"""
        host, now, today = self.host, self.now, self.today
        group = who.target.startswith("g:")
        state = db.reach_state(who.persona, who.target)
        lim = limits(host, "" if group else who.uid, state, group)
        st = {} if group else (self.states.get(who.uid) or {})
        count = db.reach_log_count(who.target, today)
        last = max(db.reach_log_last(who.target), float(st.get("last_sent", 0) or 0))
        waiting = bool(db.reach_log_waiting(who.persona, who.target, now - PRIVATE_WINDOW))
        stretch = int(state.get("misses", 0) or 0) >= 1 or waiting
        gap = lim["gap"] * 3600 * (2 if stretch else 1)
        present = not group and now - db.reach_heard_at(who.target, who.uid) < PRESENT
        override = ""
        if not group and not forced:
            if lim["cap"] <= 0:
                override = "个人设置暂停主动联系"
            elif contact_block(host, who.uid, st, now, today):
                override = "个人联系上限或间隔限制"
            else:
                override = reach.broken(st, now)
        if reach.off(host):
            override = reach.OFF
        until = 0.0 if group else _rhythm_until(host, db, who.uid, now)
        held = outbound.look(host, "group_ask", gid=who.gid, only=("gap",)) if group and not forced else outbound.OK
        ready, verdicts = [], []
        for r in rows:
            stop = outbound.refused(host, r["uid"])   # 群里候选问的是某个人，看那个人
            mute = override
            if group and r["uid"] and not forced and contact(host, r["uid"], {"max": 1, "gap": 0.0,
                                                                              "greet_gap": 0.0})["max"] <= 0:
                mute = "他的个人设置暂停了主动联系"
            v, why, at = self._one(db, who, r, forced=forced, state=state, stop=stop, lim=lim, count=count, last=last,
                                   waiting=waiting, stretch=stretch, gap=gap, present=present, override=mute,
                                   until=until, held=held)
            if v == "later" and at and at > r["latest_at"]:
                v, why, at = ("drop", why + "，今天来不及了", 0) if r["source"] == "greet" else ("wait", why + "，等他出现再提", 0)
            verdicts.append((r, v, why, at))
            if v == "send":
                ready.append(r)
        ready.sort(key=lambda r: (r["priority"], -r["value"], r["id"]))
        return ready, verdicts

    def _hold(self, who, r, code, why, at, lim):
        """按规则表拦下的。值得发的才进账本：分数本来就不够的，没有这条规矩也不会发。"""
        if r["source"] == "agenda" or float(r["value"]) >= lim["bar"]:
            code = code or ("quiet" if outbound.quiet_left(self.host) else "sleep" if "睡" in why else "busy")
            self.holds.append((who, r, outbound.Verdict(False, code, why, max(at - self.now, 0))))
        return "later" if at else "wait", why, at

    def _one(self, db, who, r, *, forced, state, stop, lim, count, last, waiting, stretch, gap, present, override,
             until, held):
        now, source = self.now, r["source"]
        if r["persona"] != who.persona:
            return "wait", "人设已经换了，这条先不发", 0
        if who.target.startswith("g:") and (r["scope"] != "public" or not r["allow_group"]):
            return "drop", "私聊来的事不进群", 0
        if source == "topic":
            problem = _topic_problem(db, r, who)
            if problem:
                return problem
        elif source == "life" and self.share_stamp is None:
            return "drop", "已停用私聊分享日常", 0
        elif source == "agenda":
            if stop:
                return self._hold(who, r, "refuse", stop, 0, lim)
            if override:
                return "later", override, now + 1800
            if not forced and not self.gate_ok:
                return self._hold(who, r, "", self.gate_why or "⟨她⟩这会儿不方便", self.gate_until, lim)
            return "send", "日历提醒，照常发", 0
        if source != "topic" and db.reach_sent_key(r["persona"], r["match_key"], who.target):
            return "drop", "这件事已经说过了", 0
        if source == "shared" and db.reach_log_recent_kind(who.target, source, now - COOLDOWN[source]):
            return "drop", "七天内已经和他聊过共同经历", 0
        if source == "greet" and waiting:
            return "drop", "上一条对方还没回，不再问候", 0
        if stop:
            return self._hold(who, r, "refuse", stop, 0, lim)
        journey = getattr(self.host, "journey260", None)
        factor = 1.0
        if journey and journey.profiles:
            if forced and journey.live_key(who.umo) != who.persona:
                return "wait", "当前人格已变更", 0
            factor = journey.contact(who.persona, who.target, r["uid"] or who.uid)
            if factor<=0:
                return "wait", "按当前互动意愿，等对方主动聊天", 0
        if forced:
            return "send", "管理员让现在试一次", 0
        if override:
            return "wait", override, 0
        if state.get("paused"):
            return "wait", f"连着 {int(state.get('misses', 0) or 0)} 次没回，等他先开口", 0
        if present:
            return "wait", "对方刚来聊过，聊天时顺口提", 0
        if not self.budget_ok:
            self._hold(who, r, "budget", "今天的主动联系预算用完了", 0, lim)
            return "later", "今天的主动联系预算用完了，留在队列里", 0
        if not self.gate_ok:
            return self._hold(who, r, "", self.gate_why or "⟨她⟩这会儿不方便", self.gate_until, lim)
        if source == "greet":
            until -= 1800   # 问候的窗口只有一个半小时，再等他「醒了半小时」就过点了，等到他平时起床就行
        if until > now:
            return "later", "对方这会儿多半在睡觉", until
        if not held.ok:
            return self._hold(who, r, "gap", held.why, now + held.wait, lim)
        if count >= lim["cap"]:
            return self._hold(who, r, "cap", f"今天已经主动找过 {count} 次（{LEVEL_LABEL[lim['effective']]}档上限 {lim['cap']}）", 0, lim)
        span = lim["greet_gap"] * 3600 if source == "greet" else gap
        if last and now - last < span:
            return "later", "离上次主动还不够久" + ("（上次没回，多等一倍）" if stretch and source != "greet" else ""), last + span
        value, bar = float(r["value"]), life_state.reach_bar(self.host, lim["bar"], who.persona)  # 忙时门槛高
        if value >= bar > value * factor:
            return "wait", "按当前互动意愿，等对方主动聊天", 0
        if value < bar:
            if value >= bar - WAIT_BAND and source in HINT + ("topic",):
                return "wait", f"价值 {value:g} 不到{LEVEL_LABEL[lim['effective']]}档门槛 {bar}，对方来聊天时再提", 0
            return "drop", f"价值 {value:g} 远低于{LEVEL_LABEL[lim['effective']]}档门槛 {bar}", 0
        return "send", f"价值 {value:g}，过了{LEVEL_LABEL[lim['effective']]}档门槛 {bar}", 0


def _topic_problem(db, r, who):
    """话题类候选此刻还能不能问。不能问的返回 (结论, 理由, 时间)。"""
    t = db.topic_get(r["topic_id"])
    if t is None or t["status"] in ("done", "stopped", "expired", "ignored", "forgotten"):
        return "drop", "话题已有结果或已结束，撤销", 0
    if t["status"] == "waiting":
        return "drop", "这件事已经问过了，在等他回", 0
    if t["persona"] != r["persona"]:
        return "drop", "话题不属于这个人设", 0
    if who.target.startswith("g:") and (t["scope"] != "public" or t["sid"] != who.target):
        return "drop", "私聊来的事不进群", 0
    mark = db.topic_marks([t["id"]]).get(int(t["id"]), {})
    if mark.get("hold"):
        return "wait", "他好像已经说了结果，等整理确认", 0
    if mark.get("claim"):
        return "wait", "这件事正被别处领取", 0
    return None


def _rhythm_until(host, db, uid: str, now: float) -> float:
    """按他最近 30 天的发言时间估作息：起床后半小时到睡前半小时（最晚 22:30）才找他。返回能找的时刻。"""
    wake, sleep = topics._rhythm(db, uid, host.tz_hours, now)
    local = _local(host, now)
    minute = local.hour * 60 + local.minute
    start, end = wake + 30, min(sleep - 30, 1350)
    if minute < start:
        return _at(host, now, start)
    if minute > end:
        return _at(host, now, start, 1)
    return 0.0


# ----------------------------------------------------------------------
# 接管主动私聊的那一轮
# ----------------------------------------------------------------------

async def tick(host, now: float, dt, today: str, book: dict, targets: list, checks: dict) -> None:
    """reach_tick 在队列模式下调用（已过自动化、开关、十分钟节流和名单）。先整理队列（待核对、过期、判没回），
    再产生候选，最后逐个对象下结论，一轮最多发一条、生成一次，话题复核最多额外整理一页。"""
    st, db = _st(host), host.db
    if await db.run(_housekeep, db, now, st.boot, day_str(now, host.tz_hours), _base(host)):
        st.watch = None
    if st.swept != today:
        st.swept = today
        await db.run(db.reach_why_clean)
    st.hinted = {k: v for k, v in st.hinted.items() if now - v[0] <= 600}
    if not jobs.allowed(host, "reach"):
        return
    await host._load_umos()
    await host._load_people()
    rnd = _Round(host, now, dt, today, book, checks)
    await rnd.open(targets)
    await rnd.collect()
    plans = await db.run(_plan_all, db, rnd)
    for who, row, found in rnd.holds:
        outbound.held(host, _kind(row, who, False) if row else "group_ask", found, gid=who.gid, uid="" if who.gid else who.uid)
    for plan in _schedule(plans, st.cursor):
        for row in plan.ready[:2]:
            sent, called = await attempt(host, rnd, plan.who, row, plan.ready)
            if sent or called:
                st.cursor[row["priority"]] = plan.who.target
            if sent:
                return
            if called:
                jobs.note(host, "reach", "skip", "候选这一轮没有发出。")
                return
    if targets or rnd.groups:
        jobs.note(host, "reach", "skip", "候选队列里暂时没有该发的。")


def _schedule(plans, cursor):
    """保留日历、话题等既有优先级和评分。同档同分从上次消费模型的对象后面接着选。"""
    def rank(plan):
        row, target = plan.ready[0], plan.who.target
        priority = row["priority"]
        return priority, -row["value"], target <= cursor.get(priority, ""), target

    return sorted((p for p in plans if p.ready), key=rank)


async def tick_groups(host, now: float, dt, today: str) -> None:
    """主动私聊总开关或私聊开关关着、群聊主动联系开着：只跑群那一路（私聊一路不跑）。
    节流、自动化把关和 reach_tick 相同。"""
    if not jobs.allowed(host, "reach") or now - host._reach_mark < reach.CHECK_SECONDS:
        return
    async with host._reach_lock:
        if now - host._reach_mark < reach.CHECK_SECONDS:
            return
        host._reach_mark = now
        host._reach_checks = {}
    await tick(host, now, dt, today, {}, [], host._reach_checks)


def _housekeep(db, now: float, boot: str, today: str, base: int) -> bool:
    """重启前领了没确认的转待核对；过期；遗忘级联作废的抹掉原因；过了等回应时间还没回的记一次没回。
    判没回之前再查一次聊天记录：他其实在那之后开过口（挂钩没赶上，比如队列关着的那段时间）就算回应。"""
    with db.transaction():
        unsure = db.reach_unsure(boot, now, now - CLAIM_STALE, today)
        db.reach_expire(now)
        db.reach_scrub()
        due = db.reach_log_due(now - PRIVATE_WINDOW, now - GROUP_WINDOW)
        for r in due:
            s = db.reach_state(r["persona"], r["target"])
            heard = db.reach_heard_at(r["target"], r["uid"]) if r["uid"] else 0.0
            if heard > r["ts"]:
                db.reach_log_answered([r["id"]], 1, heard)
                _answered(s, heard, True, base)
            else:
                db.reach_log_answered([r["id"]], 0, now)
                _missed(s, now, base, _blind(r))
            db.reach_state_put(r["persona"], r["target"], _tidy(s))
    return bool(unsure or due)


def _blind(r) -> bool:
    return r["status"] == "uncertain" and str(r["target"]).startswith("g:")


def _plan_all(db, rnd: _Round) -> list[_Plan]:
    """逐个对象下结论并落库：放弃的了结，稍后的改建议时间，结论和理由记下来给面板看。"""
    known = {w.target: w for w in rnd.people + rnd.groups}
    plans, now = [], rnd.now
    with db.transaction():
        # 状态读取和结论在同一事务，避免覆写面板同时完成的改期或领取。
        by_target: dict[str, list] = {}
        for r in db.reach_pending():
            if r["suggest_at"] <= now or (r["target"].startswith("g:") and
                                           (r["scope"] != "public" or not r["allow_group"])):
                by_target.setdefault(r["target"], []).append(r)
        why = db.reach_why([r["id"] for items in by_target.values() for r in items])
        for target, items in by_target.items():
            who = known.get(target)
            due = [r for r in items if r["suggest_at"] <= now]
            if target.startswith("g:"):   # 不管这个群此刻能不能发，私聊来的一律放弃
                for r in [r for r in items if r["scope"] != "public" or not r["allow_group"]]:
                    _apply(db, r, "drop", "私聊来的事不进群", 0, now, why.get(int(r["id"])))
                due = [r for r in due if r["scope"] == "public" and r["allow_group"]]
            if not due:
                continue
            if who is None:
                for r in due:
                    reason = ("不在主动名单里、私聊或分流已关闭" if target.startswith("p:")
                              else "群里没开群聊主动联系，或这个群这会儿不合适")
                    db.reach_why_put(r["id"], "wait", reason, now, why.get(int(r["id"])))
                continue
            ready, verdicts = rnd.judge(db, who, due)
            for r, v, reason, at in verdicts:
                _apply(db, r, v, reason, at, now, why.get(int(r["id"])))
            plans.append(_Plan(who, ready))
            if verdicts and not target.startswith("g:"):
                top = ready[0] if ready else max((x[0] for x in verdicts), key=lambda r: r["value"])
                r, v, reason, _ = next(x for x in verdicts if x[0] is top)
                rnd.checks[who.uid] = f"{SOURCE_LABEL.get(r['source'], '')} · {VERDICT_LABEL[v]}：{reason}"
    for who in rnd.people:
        rnd.checks.setdefault(who.uid, "暂时没有合适的由头")
        if rnd.checks[who.uid] == "正在核对":
            rnd.checks[who.uid] = "暂时没有合适的由头"
    return plans


def _apply(db, r, verdict: str, why: str, at: float, now: float, old) -> None:
    if verdict == "drop":
        db.reach_set(r["id"], now, status="dropped")
    elif verdict == "later" and at:
        db.reach_set(r["id"], now, suggest_at=at)
    db.reach_why_put(r["id"], verdict, why, now, old)


# ----------------------------------------------------------------------
# 发送
# ----------------------------------------------------------------------

async def attempt(host, rnd: _Round, who: Who, row, siblings=(), forced: bool = False) -> tuple[bool, bool]:
    """领取并尝试发出一条。返回 (发出去了, 这次调过模型)。调过模型（含发送前整理积压）就不再试下一条。"""
    with use_settings(ReplySettings.capture(host)):
        if who.target.startswith("g:"):
            busy = _st(host).busy_groups
            kind = _kind(row, who, forced)
            if (who.target in busy or not outbound.look(host, kind, gid=who.gid, only=("gap",)).ok
                    or not outbound.claim(host, kind, who.gid)):
                return False, False
            busy.add(who.target)
            try:
                return await _attempt(host, rnd, who, row, siblings, forced, group=True)
            finally:
                busy.discard(who.target)
                outbound.release(host, kind, who.gid)
        if who.uid in host._reaching:
            return False, False
        host._reaching.add(who.uid)
        try:
            return await _attempt(host, rnd, who, row, siblings, forced, group=False)
        finally:
            sess = host.sess.get("p:" + who.uid)
            if sess is not None and sess.outreach_pending is not None:
                sess.outreach_pending.set()
                sess.outreach_pending = None
            host._reach_waiting.discard(who.uid)
            host._reaching.discard(who.uid)


async def _release(host, row, claim, token, *, status="pending", verdict="later", why="", at=0.0, topic=True,
                   failed_model=False, reminder=None, revision=None, passed=False):
    """没发出去：放开候选（回到排队或直接了结）和话题领取，记下结论。"""
    db, now = host.db, time.time()

    def run():
        with db.transaction():
            nonlocal status, verdict, why, at
            queue_after = now + TOPIC_PASS_DELAY if passed else None
            if reminder and not failed_model and db.reach_holds(row["id"], claim):
                agenda.release_unsubmitted(db, *reminder)
            if failed_model and db.reach_holds(row["id"], claim):
                key = "bf_retry281:" + str(row["id"])
                previous = db.kv_get(key, "0")
                count = int(previous) if previous in ("0", "1", "2") else 3
                if reminder:
                    ident, day, expected = reminder
                    local = _local(host, now)
                    minute = local.hour * 60 + local.minute
                    when = (agenda.retry_generation(db, ident, day, expected, minute, minimum=count)
                            if local.date().isoformat() == day else 0)
                    if when:
                        at = now + (when - minute) * 60
                    else:
                        status, verdict, why = "dropped", "drop", "提醒已变更、过期或已达重试上限"
                else:
                    db.kv_set(key, str(min(count + 1, 3)))
                    if count >= 2:
                        status, verdict, why = "dropped", "drop", "模型连续三次未生成，停止重试"
                        queue_after = 0  # 不能换个候选编号重新付费，等话题有新进展或管理员编辑
                    else:
                        at = now + (count + 1) * 3600
            if topic and row["topic_id"]:
                topics.release_claim(db, row["topic_id"], token, queue_after=queue_after, revision=revision)
            fields = {"suggest_at": at} if at and status == "pending" else {}
            if db.reach_release(row["id"], claim, now, status=status, **fields):
                db.reach_why_put(row["id"], verdict, why, now)
    await db.run(run)


def _kind(row, who, forced) -> str:
    """这条候选对应规则表里的哪一种。"""
    return "manual" if forced else "agenda" if row["source"] == "agenda" else "group_ask" if who.gid else "dm"


async def _rule_problem(host, who, row, forced, stage) -> str:
    """规则表那一关，拦下的原因；能发返回空。面板手动试发不看时间和次数，但开关和名单照旧。"""
    where = dict(gid=who.gid, uid=str(row["uid"] or "") if who.gid else who.uid, stage=stage)
    # 日历提醒是你单独定的，排着队的本来就不看预算，点「立即尝试」也一样
    found = await outbound.check(host, _kind(row, who, forced), skip=("budget",) if row["source"] == "agenda" else (), **where)
    if found.ok and forced:
        found = outbound.look(host, "group_ask" if who.gid else "dm", only=("module", "list"), **where)
    return found.why


def _quota_problem(host, who, row, forced):
    """档位、退避和给他单独设的上限，这些是队列自己的。计划生成后可能又有投递、改档位，生成和投递各用当前值复核一次。"""
    db, uid = host.db, row["uid"] or who.uid
    if forced or row["source"] == "agenda":
        return ""  # 面板手动尝试不受自动频率限制；日历由用户单独授权，不看档位和间隔
    group = who.target.startswith("g:")
    if group and uid and contact(host, uid, {"max": 1, "gap": 0.0, "greet_gap": 0.0})["max"] <= 0:
        return "他的个人设置暂停了主动联系"
    state = db.reach_state(who.persona, who.target)
    if state.get("paused"):
        return "连续未回应，已暂停主动联系"
    now = time.time()
    lim = limits(host, "" if group else who.uid, state, group)
    if db.reach_log_count(who.target, day_str(now, host.tz_hours)) >= lim["cap"]:
        return "今天主动联系的次数已到上限"
    last = db.reach_log_last(who.target)
    if last:
        waiting = bool(db.reach_log_waiting(who.persona, who.target, now - PRIVATE_WINDOW))
        greet = row["source"] == "greet"
        gap = lim["greet_gap"] if greet else lim["gap"] * (2 if waiting or state.get("misses") else 1)
        if (greet and waiting) or now - last < gap * 3600:
            return "前一条主动联系刚发出或间隔已改变"
    return ""


async def _attempt(host, rnd: _Round, who: Who, row, siblings, forced: bool, group: bool) -> tuple[bool, bool]:
    db, st = host.db, _st(host)
    journey = getattr(host, "journey260", None)
    def can_generate():
        uid = row["uid"] or who.uid
        if not journey or not journey.profiles:
            return True
        if journey.live_key(who.umo) != who.persona:
            return False
        return row["source"] == "agenda" or not uid or journey.contact(who.persona, who.target, uid) > 0

    scope = getattr(host, "connection_scope", None)
    if not can_generate() or (scope is not None and not scope.can_send(who.umo)):
        return False, False
    action = "send_group_msg" if group else "send_private_msg"
    if getattr(getattr(host, "qq", None), "_retry", {}).get(action, 0) > time.monotonic():
        return False, False   # QQ 连着没回执，发送接口正歇着：现在写了也发不出去，别白花一次模型钱
    token = secrets.token_hex(8)
    claim = f"{st.boot}:{token}"
    now = time.time()

    def claim_current():
        with db.transaction():
            current = db.reach_get(row["id"])
            if (not current or current["status"] != "pending" or current["latest_at"] < now
                    or (not forced and current["suggest_at"] > now)):
                return False
            return db.reach_claim(row["id"], claim, now)

    if not await db.run(claim_current):
        return False, False
    source, tid = row["source"], int(row["topic_id"] or 0)
    person = str(row["uid"] or "") if group else who.uid   # 群里被问到的人；私聊就是对方
    called, started, event_row, revision = False, False, None, None
    attempts, reminder = [], None
    try:
        with jobs.watch(host, "reach") as outcome:
            if outcome is None:
                await _release(host, row, claim, token, why="自动化已暂停", topic=False)
                return False, False
            outcome[:] = ["skip", "候选没有发出。"]
            with use_settings(None):
                reason = (await _rule_problem(host, who, row, forced, "plan")
                          or await db.run(_quota_problem, host, who, row, forced))
            if reason:
                await _release(host, row, claim, token, verdict="wait", why=reason, topic=False)
                return False, False
            # 话题：先领话题，再整理积压后复核（会花一次「记忆整理」），领不到或已有结果就放开
            if tid:
                if not await topics.claim(host, tid, token, now):
                    await _release(host, row, claim, token, why="话题这会儿领不到，下一轮再看", topic=False)
                    return False, False
                ready, called = await topics.prepare_queue(host, tid)
                if not ready:
                    await _release(host, row, claim, token, why="发送前复核：话题已有进展或积压还没整理完")
                    return False, called
                current = await db.run(db.topic_get, tid)
                if current is None:
                    await _release(host, row, claim, token, status="dropped", verdict="drop", why="话题已删除")
                    return False, called
                revision = current["revision"]
            if source == "agenda":
                local = _local(host, time.time())
                event_row = await db.run(agenda.pending, db, who.uid, row["match_key"].split(":")[1], rnd.today,
                                         local.hour * 60 + local.minute, claim=True)
                if event_row is None:
                    await _release(host, row, claim, token, status="dropped", verdict="drop",
                                   why="这件事已改期、取消或今天试过了")
                    return False, False
                reminder = (row["match_key"].split(":")[1], rnd.today, event_row["token"])
            if group:
                prompt, check = await _group_prompt(host, rnd, who, row)
            else:
                prompt, check = await _private_prompt(host, rnd, who, row, event_row)
            if prompt is None:
                await _release(host, row, claim, token, status="dropped", verdict="drop", why="私聊来的事不进群")
                return False, called
            system = "\n\n".join(x for x in (await host.llm.persona_prompt(who.umo), BASE_RULES, host.talk_habits(who.gid, person)) if x)
            original_weight = journey.contact(who.persona, who.target, person) if journey else 1.0

            async def check_now():
                # 生成沿用本轮风格，权限和跟进条件每次投递前读当前值。
                with use_settings(None):
                    problem = await _recheck(host, rnd, who, row, claim, event_row, check, forced)
                    if problem:
                        return problem
                    live = getattr(host, "connection_scope", None)
                    if live is not None and not live.can_send(who.umo):
                        return "wait", "发送账号已变更"
                    if not can_generate():
                        return "wait", "人格或主动联系授权已改变"
                    if (journey and not forced and source != "agenda"
                            and journey.contact(who.persona, who.target, person) < original_weight):
                        return "wait", "发送前互动意愿降低，稍后重新判断"
                    return None

            async def authorize():
                # 每条线路解析完毕后重新取授权。主线等待期间发生的停联、撤权和改期不能带进备用。
                return await check_now() is None

            with receipts(host, "主动私聊", workflow=False) as attempts:
                reply = await host.llm.chat("主动私聊", prompt, system, umo=who.umo,
                                            optional=False if source == "agenda" else None, authorize=authorize)
            parsed = markers.parse(str(reply or ""))
            text = str(parsed.text or "").strip()
            error = getattr(reply, "error_kind", "")
            if error and not parsed.passed:
                # 网关即使主线超时、备用被撤权，也已有一笔实际尝试。
                submitted = bool(attempts)
                with use_settings(None):   # 写到一半被暂停或说了别找他：账本里留原因
                    await _rule_problem(host, who, row, forced, "send")
                await _release(host, row, claim, token, failed_model=submitted, revision=revision, reminder=reminder,
                               why="模型这次没有生成，稍后再试" if submitted else "请求未提交，等待权限、预算或线路可用")
                return False, called or submitted
            if parsed.passed or not text or not SPEAKABLE.search(text):
                logger.info(f"[白饭] 想主动找 {who.target}（{source}），她觉得没什么可说的，这条不发了")
                await _release(host, row, claim, token, status="dropped", verdict="drop", passed=True,
                               revision=revision, why="⟨她⟩觉得没什么可说的" + ("，这个话题三天内不再主动尝试" if tid else ""))
                return False, True
            problem = await check_now()
            if problem:
                await _release(host, row, claim, token, status="dropped" if problem[0] == "drop" else "pending",
                               verdict=problem[0], why=problem[1])
                return False, True
            # 只在发送开始后追踪对方的回复，不跨网络持锁。
            if not group:
                host.get_sess(who.target).outreach_pending = asyncio.Event()
                host._reach_waiting.add(who.uid)
            if st.watch is not None:
                st.watch.add((who.persona, who.target))
            label = "群里主动联系" if group else "主动私聊"
            failures = host.metrics.faults[label + "发送失败"] + host.metrics.faults[label + "部分发送失败"]
            started, trouble = True, []
            text = await host._send_proactive(who.umo, text, label, _kind(row, who, forced), gid=who.gid, uid=person,
                                              still_allowed=check, recheck=check_now, trouble=trouble)
            if not text:
                if failures == host.metrics.faults[label + "发送失败"] + host.metrics.faults[label + "部分发送失败"]:
                    # 一段都没尝试（开关、分流、对方刚好开口）：放回队列，下一轮再判断
                    started = False
                    await _release(host, row, claim, token, verdict="wait", why="发送前条件变了，一段也没发")
                    return False, True
                if not trouble or trouble == ["failed"] and not group:
                    # 没提交出去，或明确被拒（多半删了好友或拉黑）：没送到，不算联系过；被拒连着三次就停，见 reach.broken
                    why = "QQ 拒绝发送，多半是被删好友或拉黑" if trouble else "QQ 连接这会儿用不了，没有提交"
                    if trouble:
                        await host._reach_trouble(who.uid, "failed", source, time.time(), rnd.today)
                    await _release(host, row, claim, token, status="dropped", verdict="drop", revision=revision, why=why)
                    outcome[:] = ["failed", why + "。"]
                    return False, True
                # 平台没确认：可能发出去了也可能没有，不补发，留给管理员核对；话题领取也不放。
                await db.run(_unconfirmed, db, row, claim, who, person, time.time(), day_str(time.time(), host.tz_hours))
                outcome[:] = ["unknown", "平台没有确认主动联系，已转待核对，不会自动补发。"]
                return False, True
            msg_id = await host._record_bot(who.target, "", text, who.gid, person)
            sent_at = time.time()
            answered = not group and who.uid not in host._reach_waiting   # 发送途中他就回了
            async with host._reach_lock:
                await db.run(_commit, db, row, claim, who, person, text, msg_id, sent_at,
                             day_str(sent_at, host.tz_hours), answered, group,
                             [r for r in siblings if r["id"] != row["id"]],
                             host, _base(host))
            if tid:
                await topics.asked(host, tid, msg_id, sent_at)
            behavior.count(host, "reach_group" if group else "reach_sent")
            outcome[:] = ["ok", "平台已确认主动联系。"]
            logger.info(f"[白饭] 主动联系了 {who.target}（{SOURCE_LABEL.get(source, source)}）")
            return True, True
    except BaseException:
        if not started:
            try:
                await _release(host, row, claim, token, why="本轮尝试中断", failed_model=bool(attempts),
                               revision=revision, reminder=reminder)
            except Exception as exc:  # noqa: BLE001 - 放不开的由下一轮转待核对
                logger.warning(f"[白饭] 主动联系候选放开失败：{type(exc).__name__}")
        raise


async def _recheck(host, rnd, who, row, claim, event_row, check, forced) -> tuple[str, str] | None:
    """模型想了一会儿：候选还归自己、话题仍没结果、他没先开口、开关和授权都没变，才发。"""
    db = host.db
    if not active(host):
        return "wait", "候选队列已关闭"
    if reason := await _rule_problem(host, who, row, forced, "send"):
        return "wait", reason
    if row["latest_at"] < time.time():
        return "drop", "候选已过期"
    if not await db.run(db.reach_holds, row["id"], claim):
        return "drop", "候选已被放弃或作废"
    if row["topic_id"]:
        tid = row["topic_id"]
        if not await topics.still_open(host, tid):
            return "later", "发送前复核：话题已有进展"
        topic = await db.run(db.topic_get, tid)
        mark = (await db.run(db.topic_marks, [tid])).get(tid, {})
        now = time.time()
        if (not topic or topic["status"] != "open" or mark.get("hold")
                or mark.get("claim") != claim.split(":")[-1] or not 0 < topic["follow_after"] <= now
                or (topic["expires_at"] and topic["expires_at"] <= now)):
            return "later", "发送前复核：话题时间或领取状态已变更"
        if (topic["persona"] != who.persona or topic["uid"] != row["uid"]
                or (who.gid and (topic["scope"] != "public" or topic["sid"] != who.target))):
            return "drop", "话题不再属于本次联系对象"
    if check and not check():
        return "drop", "日程开关已变更"
    journey = getattr(host, "journey260", None)
    def withheld(uid):
        return bool(journey and journey.profiles and row["source"] != "agenda"
                    and (journey.live_key(who.umo)!=who.persona
                         or journey.contact(who.persona, who.target, uid) <= 0))

    if who.target.startswith("g:"):
        if reason := await db.run(_quota_problem, host, who, row, forced):
            return "wait", reason
        if withheld(row["uid"]):
            return "wait", "发送前互动意愿已改变"
        return None
    uid = who.uid
    if await db.run(db.last_human_ts, uid) > who.last_human:
        return "wait", "他先发了消息，聊天时顺口提"
    if reason := await db.run(_quota_problem, host, who, row, forced):
        return "wait", reason
    if event_row is not None:
        local = _local(host, time.time())
        if (local.date().isoformat() != rnd.today or not (await host._reach_gate(local, rnd.today))[0]
                or not await db.run(agenda.pending, db, uid, row["match_key"].split(":")[1], rnd.today,
                                    local.hour * 60 + local.minute, token=event_row["token"])):
            return "drop", "这件事已取消、条件已变或日期已过"
    states = await db.run(reach.load, db, reach.STATE_KEY)
    if not forced and contact_block(host, uid, states.get(uid) or {}, time.time(), rnd.today):
        return "wait", "个人主动联系设置已改变"
    if withheld(uid):
        return "wait", "发送前互动意愿已改变"
    return None


def _unconfirmed(db, row, claim, who, person, now, day) -> None:
    with db.transaction():
        if db.reach_release(row["id"], claim, now, status="uncertain"):
            db.reach_why_put(row["id"], "send", "平台没有确认，转待核对，不会自动补发", now)
        db.reach_log_add(persona=who.persona, ts=now, day=day, target=who.target, uid=person, candidate_id=row["id"],
                         topic_id=row["topic_id"], kind=row["source"], status="uncertain")


_OLD_KIND = {"agenda": "event", "life": "share"}


def _commit(db, row, claim, who, person, text, msg_id, now, day, answered, group, siblings, host,
            base) -> None:
    """发出去了：联系记录、候选了结、退避状态，私聊另更新 kv reach:state（旧的计数逻辑照常工作），同一事务。"""
    with db.transaction():
        if not group:
            states = reach.load(db, reach.STATE_KEY)
            st = states.setdefault(who.uid, {})
            same_day = st.get("count_day") == day
            st.update(last_sent=now, last_kind=_OLD_KIND.get(row["source"], row["source"]),
                      unanswered=0 if answered else int(st.get("unanswered", 0) or 0) + 1,
                      last_text=clip(text, 200), note=True, count_day=day,
                      count=(int(st.get("count", 0) or 0) if same_day else 0) + 1)
            st.pop("fails", None)
            if row["source"] == "greet":
                greeted = st.get("greet") if (st.get("greet") or {}).get("day") == day else None
                done = (greeted or {}).get("done", [])
                st["greet"] = {"day": day, "done": list(dict.fromkeys(
                    [*done, *(p for p, text in reach.GREETS.items() if row["reason"].startswith(text))]))}
            else:
                st["day"] = day   # 和 2.3.2 一样：今天有事找过他了
            if row["source"] == "life":
                st["share_day"] = day
            reach.save(db, reach.STATE_KEY, states)
        db.reach_log_add(persona=who.persona, ts=now, day=day, target=who.target, uid=person,
                         candidate_id=row["id"], topic_id=row["topic_id"], kind=row["source"], msg_id=msg_id,
                         status="sent", answered=1 if answered else None)
        db.reach_release(row["id"], claim, now, status="sent")
        db.reach_why_put(row["id"], "send", "已发出", now)
        s = db.reach_state(who.persona, who.target)
        s["last_sent"] = now
        if answered:
            _answered(s, now, True, base)
        db.reach_state_put(who.persona, who.target, s)
        gap_hours = limits(host, "" if group else who.uid, s, group)["gap"]
        # 同一对象这一轮其他也够格的：话题改天再问（不连发），别的并进这一条
        for r in siblings:
            if r["source"] == "agenda":
                continue   # 日历提醒各自独立：不并、不推迟，下一轮照常判断
            if r["topic_id"]:
                if db._exec_count("UPDATE bf_reach_queue SET suggest_at = MAX(suggest_at, ?), updated = ? "
                                  "WHERE id = ? AND status = 'pending'", (now + max(gap_hours, 1) * 3600, now, r["id"])):
                    db.reach_why_put(r["id"], "later", "同一对象刚发过一条，话题改天再问", now)
            elif db._exec_count("UPDATE bf_reach_queue SET status = 'merged', merged_into = ?, updated = ? "
                                "WHERE id = ? AND status = 'pending'", (row["id"], now, r["id"])):
                db.reach_why_put(r["id"], "merge", f"并进了同一对象的 #{row['id']}，不连发", now)



# ----------------------------------------------------------------------
# 挂钩：回应追踪、明确拒绝、聊天里顺口提、遗忘
# ----------------------------------------------------------------------

@hook(ON_MESSAGE, "queue")
def heard(host, sess, p, msg_id, now) -> None:
    """同步、便宜：只对在等回应或暂停中的对象、或带「别主动找我 / 可以找我」说法的消息起一个后台任务。"""
    uid = sess.uid
    if not uid:
        return
    directed = not sess.is_group or bool(getattr(p, "at_bot", False) or getattr(p, "reply_is_bot", False))
    # 完整插件在 behavior.on_message 已交给 social250 顺序写入。独立使用时保留原挂钩。
    alone = getattr(host, "social250", None) is None
    until = pause(sess.text, now, getattr(host, "tz_hours", 8)) if directed and alone else 0.0
    flag = "stop" if until else consent(sess.text) if directed and alone else ""
    if not flag and not sess.is_group and alone:
        flag = refusal(sess.text)
    watch = _st(host).watch
    target = sess.sid
    if flag or watch is None or (sess.persona, target) in watch:
        host.spawn(_heard(host, sess.persona, target, uid, flag, directed, now, int(msg_id or 0), until))


async def _heard(host, persona, target, uid, flag, directed, now, msg_id, until=0.0) -> None:
    st, db = _st(host), host.db
    if st.watch is None:
        st.watch = await db.run(_watching, db, now)
    if flag in ("later", "reply"):
        flag = "stop" if await db.run(_refused, db, uid, flag, now, msg_id) else ""
    if flag:
        if flag == "stop":
            tells.heard(db, msg_id, "leave")
        await db.run(_consent, db, uid, flag, now, msg_id, False, until)
    watch = st.watch
    if (watch is None or (persona, target) in watch) and not await db.run(
            _answer, db, persona, target, uid, directed, now, _base(host)):
        if watch is not None:
            watch.discard((persona, target))


def _watching(db, now: float) -> set:
    keys = {(r["persona"], r["target"]) for r in db.reach_log_open(now - LATE_WINDOW)}
    return keys | {(s.get("persona", ""), s["target"]) for s in db.reach_states()
                   if s.get("paused") or s.get("misses")}


def _refused(db, uid: str, kind: str, now: float, msg_id: int) -> bool:
    """「别找我了」「别烦我」算不算不让她再主动找：先得是她主动找过他，没找过的一律当平常说话。
    「别烦我」这类多半是玩笑，只有三天内、直接回她主动发的那条（中间她还没接过话）才算。"""
    st = reach.load(db, reach.STATE_KEY).get(uid)
    st = st if isinstance(st, dict) else {}
    last = max(float(st.get("last_sent", 0) or 0), db.reach_log_last("p:" + uid) if db.behavior_ready else 0.0)
    if not last or now - last > (LATE_WINDOW if kind == "reply" else REFUSE_WINDOW):
        return False
    if kind != "reply":
        return True
    row = db._one("SELECT ts, text FROM messages WHERE sid = ? AND is_bot = 1 AND (id < ? OR ? = 0) "
                  "ORDER BY id DESC LIMIT 1", ("p:" + uid, msg_id, msg_id))
    return row is None or row["ts"] <= last or clip(row["text"], 200) == st.get("last_text")


def _consent(db, uid: str, flag: str, now: float, msg_id: int, told: bool = False, until: float = 0.0) -> None:
    if flag == "stop" and until and not told:
        # 说了期限的：到点自己解除。原来就有一条没期限的，照原来的，不拿短的顶掉长的
        stop = db.reach_stop(uid)
        if not stop or stop.get("until"):
            until = max(float(until), float(stop.get("until") or 0)) if stop else float(until)
            db.reach_stop_put(uid, {"at": now, "msg_id": msg_id, "by": "他本人", "until": until})
            logger.info(f"[白饭] {uid} 说了这段时间别主动找他，普通主动联系先停到 {time.strftime('%m-%d %H:%M', time.localtime(until))}")
        return
    if flag == "stop":
        stop = db.reach_stop(uid)
        if told:
            # 她想这句的工夫，他可能已经改口说可以找了，后说的算数
            # 眼下只有一条限时的（「今晚别找我」）也算还没长期停：她听出来的是长期的，记成长期
            if (not stop or stop.get("until")) and not any(consent(text) == "allow" for text in db.said_after(uid, msg_id)):
                db.reach_stop_put(uid, {"at": now, "msg_id": msg_id, "by": HEARD})
                logger.info(f"[白饭] 她听出 {uid} 不想被主动找，普通主动联系先停下")
        elif not stop or overheard(stop) or stop.get("until"):
            db.reach_stop_put(uid, {"at": now, "msg_id": msg_id, "by": "他本人"})
            logger.info(f"[白饭] {uid} 说了别主动找他，普通主动联系先停下")
    elif db.reach_stop(uid):
        db.reach_stop_put(uid, None)
        logger.info(f"[白饭] {uid} 说可以主动找他了，恢复主动联系")


def _answer(db, persona, target, uid, directed, now, base) -> bool:
    """他开口了：还在等回应的发送记为有回应（一次回应恢复一档）；连续没回清零、暂停解除。
    群里只有被问到的那个人开口才算回应了那一条；别人冲着她说话只算这个群又理她了（解除暂停、清零，不恢复档位）。
    先只读，有要改的才开写事务（盯着的群里每条消息都会走到这里）。返回这个对象是否还要继续盯着。"""
    group = target.startswith("g:")

    def look():
        rows = [r for r in db.reach_log_waiting(persona, target, now - LATE_WINDOW) if r["ts"] < now]
        mine = [r for r in rows if r["uid"] == uid] if group else rows
        s = db.reach_state(persona, target)
        engaged = bool(mine) or not group or directed
        return rows, mine, s, bool(mine) or (engaged and bool(s.get("paused") or s.get("misses")))

    rows, mine, s, change = look()
    if change:
        with db.transaction():
            rows, mine, s, change = look()
            if mine:
                db.reach_log_answered([r["id"] for r in mine], 1, now)
            if change:
                _answered(s, now, bool(mine), base)
                db.reach_state_put(persona, target, _tidy(s))
    return len(rows) > len(mine) or bool(s.get("paused") or s.get("misses"))


@hook(TEMP_BLOCKS, "queue")
async def remind(host, ctx) -> list:
    """他来私聊时：本来想主动找他说、此刻到了时候的一件事，当轮提给她，提过就算了结。"""
    if ctx.is_group or not ctx.uid or ctx.chime or not jobs.allowed(host, "reach"):
        return []   # 「暂停主动行为」时也不主动提（和未完话题的到期提醒同一口径）
    db = host.db
    rows = await db.run(db.reach_for, ctx.persona, "p:" + ctx.uid, ctx.now, HINT)
    if not rows:
        return []
    r = rows[0]
    _st(host).hinted[ctx.sid] = (ctx.now, [int(r["id"])])
    return [f"（你本来想主动找他说的事，只作提醒，不是任务：{r['reason']}。聊得顺可以顺口提一句，不合适就别提。）"]


@hook(ON_BOT_SENT, "queue")
def bot_sent(host, sid, msg_id, kind, now) -> None:
    """她带着提醒回了这一轮：那件事算提过了。"""
    if kind != "reply":
        return
    entry = _st(host).hinted.pop(sid, None)
    if entry and now - entry[0] <= 600:
        host.spawn(host.db.run(_hinted, host.db, entry[1], now))


def _hinted(db, ids, now: float) -> None:
    with db.transaction():
        for cid in ids:
            if db._exec_count("UPDATE bf_reach_queue SET status = 'hinted', updated = ? WHERE id = ? "
                              "AND status = 'pending'", (now, int(cid))):
                db.reach_why_put(cid, "wait", "对方来聊天时⟨她⟩已经顺口提过了", now)


@hook(ON_FORGET)
def forgotten(tx, mids, texts, *, subject: str = "") -> None:
    """按编号关联的候选已由 behavior_unlink 处理。只在原主体内比对没有关联的由头。"""
    rows = tx.reach_live_texts(subject)
    hit = [int(r["id"]) for r in rows if r["reason"] and any(_gone(r["reason"], [t]) for t in texts if t)]
    tx.reach_forget(hit, time.time())


def _link_gone(db, cid: int) -> bool:
    """引用的记忆已不在库里（不是经 /忘记 删的）：这条候选的由头是不是用户让忘掉的事（降回 2.3.2 期间 /忘记 的）。"""
    r = db.reach_get(cid)
    if r is None or not r["reason"]:
        return False
    gone = db.forgotten_texts("u:" + str(r["uid"])) if r["uid"] else []
    if str(r["target"]).startswith("g:"):
        gone += db.forgotten_texts(r["target"])
    return _gone(r["reason"], gone)


behavior.LINK_GONE["reach"] = _link_gone


# ----------------------------------------------------------------------
# 面板用的管理函数（页面由面板阶段做）。参数不对抛 ValueError，文字可直接给用户看。
# ----------------------------------------------------------------------

def _ready(brain) -> None:
    if not behavior.ready(brain):
        raise ValueError("新功能数据表还没建好，暂时不能管理主动联系。")


def _int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _who_name(brain, uid: str) -> str:
    return memory.display_name(getattr(brain, "names", {}).get(uid, uid)) if uid else ""


def _item(brain, r, why: dict) -> dict:
    v = why.get(int(r["id"])) or ["", "", 0]
    return dict(
        id=int(r["id"]), persona=r["persona"], target=r["target"], uid=r["uid"], name=_who_name(brain, r["uid"]),
        group=r["target"][2:] if r["target"].startswith("g:") else "", scope=r["scope"], source=r["source"],
        source_label=SOURCE_LABEL.get(r["source"], r["source"]), reason=r["reason"], topic_id=int(r["topic_id"]),
        suggest_at=float(r["suggest_at"]), latest_at=float(r["latest_at"]), priority=int(r["priority"]),
        value=float(r["value"]), allow_group=bool(r["allow_group"]), status=r["status"],
        status_label=STATUS_LABEL.get(r["status"], r["status"]), merged_into=int(r["merged_into"]),
        match_key=r["match_key"], created=float(r["created"]), updated=float(r["updated"]),
        verdict=v[0], verdict_label=VERDICT_LABEL.get(v[0], ""), verdict_why=v[1], verdict_at=float(v[2] or 0),
        unsure=r["status"] == "uncertain")


async def admin_list(brain, *, status: str = "", target: str = "", uid: str = "", persona: str | None = None,
                     page: int = 1, size: int = 20) -> dict:
    """候选队列。status 取 STATUS_LABEL 里的状态或 live（排队中、发送中、待核对），空为全部。
    每项带来源、原因、建议时间、最晚有效时间、价值、状态，以及最近一次发送前决策的结论和理由。"""
    _ready(brain)
    where, args = [], []
    if status == "live":
        where.append("status IN ('pending','claimed','uncertain')")
    elif status:
        if status not in STATUS_LABEL:
            raise ValueError("没有这个状态。")
        where.append("status = ?")
        args.append(status)
    if target:
        where.append("target = ?")
        args.append(str(target))
    if uid:
        where.append("uid = ?")
        args.append(str(uid))
    if persona is not None:
        where.append("persona = ?")
        args.append(persona)
    page, size = max(_int(page, 1), 1), min(max(_int(size, 20), 1), 100)
    db = brain.db
    total, rows = await db.run(db.reach_page, where, args, page, size)
    why = await db.run(db.reach_why, [r["id"] for r in rows])
    return dict(total=total, page=page, size=size, items=[_item(brain, r, why) for r in rows])


def _change(brain, cid, fn):
    _ready(brain)
    db = brain.db

    def run():
        with db.transaction():
            r = db.reach_get(cid)
            if r is None:
                raise ValueError("这条候选不存在。")
            return fn(db, r, time.time())
    return db.run(run)


async def admin_drop(brain, cid: int) -> None:
    """放弃一条（排队中或待核对的）。"""
    def change(db, r, now):
        if r["status"] == "uncertain":
            _resolve_with_topic(db, r, now, False)
            return True
        if r["status"] != "pending":
            raise ValueError("这条候选已经了结或正在发送。")
        db.reach_set(r["id"], now, status="dropped")
        db.reach_why_put(r["id"], "drop", "管理员放弃", now)
    if await _change(brain, cid, change):
        topics._changed(brain)


async def admin_reschedule(brain, cid: int, suggest_at: float, latest_at: float | None = None) -> dict:
    """改建议时间（必要时一并改最晚有效时间）。只能改排队中的。"""
    try:
        suggest_at = float(suggest_at)
        latest_at = None if latest_at is None else float(latest_at)
    except (TypeError, ValueError):
        raise ValueError("时间不对。") from None
    if not 0 < suggest_at < 4102444800 or (latest_at is not None and not suggest_at <= latest_at < 4102444800):
        raise ValueError("时间不对。")

    def change(db, r, now):
        if r["status"] != "pending":
            raise ValueError("只能改排队中的候选。")
        last = r["latest_at"] if latest_at is None else latest_at
        if suggest_at > last:
            raise ValueError("建议时间不能晚于最晚有效时间。")
        if last < now:
            raise ValueError("最晚有效时间已经过了。")
        db.reach_set(r["id"], now, suggest_at=suggest_at, latest_at=last)
        db.reach_why_put(r["id"], "later", "管理员改了时间", now)
        return db.reach_get(r["id"])
    row = await _change(brain, cid, change)
    return _item(brain, row, await brain.db.run(brain.db.reach_why, [row["id"]]))


async def admin_send_now(brain, cid: int) -> dict:
    """立即尝试发送一条：不看建议时间、档位、间隔、他的作息和退避暂停；仍要过自动化、名单与分流、私聊不进群、
    话题复核、他明确说过别主动找他。返回 {sent, message}。"""
    _ready(brain)
    if not active(brain):
        raise ValueError("候选队列没有打开。")
    db = brain.db
    row = await db.run(db.reach_get, cid)
    if row is None:
        raise ValueError("这条候选不存在。")
    if row["status"] != "pending":
        raise ValueError("只能发送排队中的候选。")
    group = row["target"].startswith("g:")
    if not outbound.look(brain, "group_ask" if group else "dm", only=("master", "module")).ok:
        return dict(sent=False, message=("群聊主动联系" if group else "主动私聊") + "或自动化暂停着。")
    now = time.time()
    dt = _local(brain, now)
    today = dt.strftime("%Y-%m-%d")
    await brain._load_umos()
    await brain._load_people()
    book = await db.run(reach.load, db, reach.LIST_KEY)
    rnd = _Round(brain, now, dt, today, book, {})
    if group:
        await rnd.open([])
        who = next((w for w in rnd.groups if w.target == row["target"]), None)
        if who is None:
            return dict(sent=False, message="这个群这会儿不能主动发（不活跃、被禁言、只在点名时说话或分流关了）。")
    else:
        uid = row["uid"]
        if not outbound.look(brain, "dm", uid=uid, only=("list",)).ok:
            return dict(sent=False, message="他不在主动名单里，或分流关了他的私聊。")
        await rnd.open([uid])
        who = next(iter(rnd.people), None)
        if who is None:
            return dict(sent=False, message=rnd.checks.get(uid) or "还不知道往哪发。")
    ready, verdicts = await db.run(rnd.judge, db, who, [row], True)
    if not ready:
        _, verdict, why, _ = verdicts[0]
        await db.run(_apply, db, row, verdict, why, 0, now, None)
        return dict(sent=False, message=f"{VERDICT_LABEL[verdict]}：{why}")
    sent, _ = await attempt(brain, rnd, who, row, (), True)
    after = await db.run(db.reach_why, [row["id"]])
    why = (after.get(int(row["id"])) or ["", ""])[1]
    return dict(sent=sent, message="已发出。" if sent else (why or "没有发出。"))


def _resolve_candidate(db, r, now: float, sent: bool) -> None:
    """只在候选或话题的写事务内调用。保留原发送日期，不让核对时间影响每日上限。"""
    if r["status"] != "uncertain":
        raise ValueError("这条候选不是待核对。")
    status = "sent" if sent else "dropped"
    if not sent and db._one("SELECT 1 FROM bf_reach_log WHERE candidate_id = ? AND status = 'uncertain' "
                            "AND answered = 0 LIMIT 1", (r["id"],)):
        s = db.reach_state(r["persona"], r["target"])   # 等不到回执那阵已经记了一次没回，确认没发出就退掉
        if (misses := int(s.get("misses", 0) or 0)) > 0:
            s.update(misses=misses - 1, paused=misses - 1 >= PAUSE_AFTER,
                     drop=max(int(s.get("drop", 0) or 0) - (misses >= 2 or r["target"].startswith("g:")), 0))
            db.reach_state_put(r["persona"], r["target"], _tidy(s))
    db.reach_set(r["id"], now, status=status, claim="", claimed_at=0)
    db.reach_why_put(r["id"], "send" if sent else "drop", "管理员核对：" + ("已发出" if sent else "没有发出"), now)
    db._exec("UPDATE bf_reach_log SET status = ? WHERE candidate_id = ? AND status = 'uncertain'",
             (status, r["id"]))


def _resolve_with_topic(db, r, now: float, sent: bool) -> None:
    _resolve_candidate(db, r, now, sent)
    tid = r["topic_id"]
    if tid and db.topic_marks([tid]).get(tid, {}).get("claim"):
        topic = db.topic_get(tid)
        if topic is not None:
            topics._resolve_claim(db, topic, now, sent)


async def admin_resolve(brain, cid: int, *, sent: bool) -> None:
    """处理待核对。没发出不占用联系间隔、次数和回应窗口。"""
    await _change(brain, cid, lambda db, r, now: _resolve_with_topic(db, r, now, sent))
    _st(brain).watch = None
    topics._changed(brain)


async def admin_history(brain, *, target: str = "", uid: str = "", answered: str = "", page: int = 1,
                        size: int = 20) -> dict:
    """联系历史：每次实际发出（和待核对）的记录，含是否得到回应。answered 取 yes / no / waiting，空为全部。"""
    _ready(brain)
    where, args = [], []
    if target:
        where.append("l.target = ?")
        args.append(str(target))
    if uid:
        where.append("l.uid = ?")
        args.append(str(uid))
    if answered:
        cond = {"yes": "l.answered = 1", "no": "l.answered = 0", "waiting": "l.answered IS NULL AND l.status = 'sent'"}
        if answered not in cond:
            raise ValueError("回应状态只能是 yes、no、waiting。")
        where.append(cond[answered])
    page, size = max(_int(page, 1), 1), min(max(_int(size, 20), 1), 100)
    db = brain.db
    total, rows = await db.run(db.reach_log_page, where, args, page, size)
    items = [dict(id=int(r["id"]), persona=r["persona"], ts=float(r["ts"]), day=r["day"], target=r["target"],
                  uid=r["uid"], name=_who_name(brain, r["uid"]), candidate_id=int(r["candidate_id"]),
                  topic_id=int(r["topic_id"]), kind=r["kind"], kind_label=SOURCE_LABEL.get(r["kind"], r["kind"]),
                  msg_id=int(r["msg_id"]), status=r["status"],
                  answered=None if r["answered"] is None else bool(r["answered"]), answered_at=float(r["answered_at"]),
                  reason=r["reason"] or "") for r in rows]
    return dict(total=total, page=page, size=size, items=items)


async def admin_targets(brain, uid: str = "") -> list[dict]:
    """每个对象的状态：当前有效档位、连续没回次数、是否暂停、是否被他要求别打扰、今天主动了几次。
    给了 uid 只列他的私聊（各人设一行）。"""
    _ready(brain)
    db = brain.db
    now = time.time()
    today = day_str(now, brain.tz_hours)
    only = "p:" + str(uid) if uid else ""

    def run():
        states = {(s.get("persona", ""), s["target"]): s for s in db.reach_states()}
        stops = db.reach_stops()
        old = reach.load(db, reach.STATE_KEY)
        book = reach.load(db, reach.LIST_KEY)
        keys = set(states)
        for uid, entry in book.items():
            if isinstance(entry, dict) and entry.get("on"):
                umo = brain._private_umo(uid)
                persona = _queue_persona(brain, umo) if umo else ""
                if persona is not None:
                    keys.add((persona, "p:" + uid))
        for uid in stops:
            if not any(t == "p:" + uid for _, t in keys):
                keys.add(("", "p:" + uid))
        if only:
            keys = {k for k in keys if k[1] == only}
        out = []
        for persona, target in sorted(keys, key=lambda k: (k[1], k[0])):
            s = states.get((persona, target), {})
            group = target.startswith("g:")
            uid = "" if group else target[2:]
            lim = limits(brain, uid, s, group)
            stop = stops.get(uid) if uid else None
            out.append(dict(
                persona=persona, target=target, uid=uid, name=_who_name(brain, uid), level=lim["level"],
                level_label=LEVEL_LABEL[lim["level"]], effective=lim["effective"],
                effective_label=LEVEL_LABEL[lim["effective"]], dropped=lim["drop"], cap=lim["cap"],
                gap_hours=lim["gap"], bar=lim["bar"], misses=int(s.get("misses", 0) or 0), paused=bool(s.get("paused")),
                broken=reach.broken(old.get(uid) or {}, now) if uid else "",
                declined=bool(stop), declined_at=float((stop or {}).get("at", 0) or 0),
                last_sent=float(s.get("last_sent", 0) or 0), heard_at=float(s.get("heard_at", 0) or 0),
                today=db.reach_log_count(target, today),
                pending=int(db._one("SELECT COUNT(*) AS n FROM bf_reach_queue WHERE target = ? AND persona = ? "
                                    "AND status = 'pending'", (target, persona))["n"])))
        return out
    return await db.run(run)


async def status_line(brain, uid: str) -> str:
    """/主动名单 里这个人的状态，队列口径：有效档位、今天几次、连续没回、是否暂停、是否明确拒绝过。"""
    db = brain.db
    if not await db.run(db.last_human_ts, uid):
        return "对方还没跟⟨她⟩说过话，⟨她⟩不会凭空去找"
    items = await admin_targets(brain, uid)
    umo = brain._private_umo(uid)
    persona = _queue_persona(brain, umo) if umo else ""
    if persona is None:
        return "候选队列：暂时无法确认私聊人格"
    t = next((i for i in items if i["persona"] == persona), items[0] if items else None)
    if t is None:
        return "候选队列：还没有记录"
    parts = [f"候选队列：{t['effective_label']}档"
             + (f"（设置{t['level_label']}，没回降了 {t['dropped']} 档）" if t["dropped"] else ""),
             f"今天主动 {t['today']}/{t['cap']} 次"]
    if t["declined"]:
        parts.append("对方说过别主动找，等对方说可以")
    if t["broken"]:
        parts.append(t["broken"])
    if t["paused"]:
        parts.append(f"连着 {t['misses']} 次没回，暂停到他先开口")
    elif t["misses"]:
        parts.append(f"连续没回 {t['misses']} 次")
    if t["pending"]:
        parts.append(f"排队 {t['pending']} 条")
    return "；".join(parts)


async def admin_clear(brain, target: str, *, persona: str | None = None, backoff: bool = True,
                      decline: bool = True) -> dict:
    """解除：清掉退避（连续没回、降档、暂停）和/或他「别主动找我」的标记。persona=None 时清这个对象所有人设的退避。"""
    _ready(brain)
    target = str(target or "")
    if not re.fullmatch(r"[pg]:[0-9A-Za-z_\-]{1,64}", target):
        raise ValueError("对象写法是 p:QQ号 或 g:群号。")
    db = brain.db

    def run():
        n = 0
        with db.transaction():
            if backoff:
                for s in db.reach_states():
                    if s["target"] == target and (persona is None or s.get("persona", "") == persona):
                        db.reach_state_put(s.get("persona", ""), target, {})
                        n += 1
            if decline and target.startswith("p:") and db.reach_stop(target[2:]):
                db.reach_stop_put(target[2:], None)
                n += 1
        return n
    n = await db.run(run)
    _st(brain).watch = None
    return dict(cleared=n)


async def admin_today(brain) -> dict:
    """今日统计：新候选、私聊和群里各发了几条、日历提醒、得到回应、提过、放弃、合并、过期、待核对，
    以及此刻排队中的条数和开关档位。"""
    _ready(brain)
    db = brain.db
    now = time.time()
    day = day_str(now, brain.tz_hours)
    start = _at(brain, now, 0)

    def run():
        return db.reach_day_counts(start), db.reach_log_day(day), db.reach_status_counts()
    made, sent, status = await db.run(run)
    level = behavior.setting(brain, "reach", "level")
    return dict(
        created=made.get("created", 0), private=sent.get("private", 0), group=sent.get("group", 0),
        agenda=sent.get("agenda", 0), answered=sent.get("answered", 0), hinted=made.get("hinted", 0),
        dropped=made.get("dropped", 0), merged=made.get("merged", 0), expired=made.get("expired", 0),
        uncertain=status.get("uncertain", 0), pending=status.get("pending", 0),
        enabled=active(brain), group_enabled=bool(behavior.setting(brain, "reach", "group")), level=level,
        daily_max=max(brain.ci("reach", "daily_max", 2), 0),
        level_label=LEVEL_LABEL[level])
