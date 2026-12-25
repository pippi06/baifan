"""她此刻的状态：日程这一段归成哪一类、它怎么影响说话，可选的精力心情模拟，睡觉时怎么回消息。

三条规矩（主人定的）：
  - 她的生活不问不说。状态只改说话的方式（长短、积极程度），提示里一律带「别主动提自己在干什么」，
    不往提示词里放她在做的具体事。
  - 不模拟打字延迟。对回复速度的影响只有睡眠策略「晚点再回」这一项。
  - 被直接叫到（@、唤醒词、叫名字、引用她）要能接住：除非睡眠策略明确选了不回，状态不会让她无视叫她的人。
    插话系数只乘在读空气的意愿上，被叫到的那条路不经过它。

全部本地规则，不调模型。三个开关（life.state_effects、life.state_sim、life.sleep_mode）都关着时，
这里的函数直接返回，不读不写，行为与 2.3.2 一样。新表没建好（升级前备份失败）时一律当作关闭。

原有文件里的挂接（各一行）：
  incoming：群聊开口判断前 gate()、戳一戳 poke()、私聊落库后 gate()、两个入口在排队前 hold()、
            _quiet_multiplier 乘 chime_factor()
  prompt：当轮临时块 temp_blocks()        background：后台每轮 tick()
  decision.build：decision_facts()        reach_queue：价值门槛 reach_bar()
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from astrbot.api import logger

from . import behavior, life
from .util import clip, tz
from .chat.state import EXTRA_GROUP_WAIT, EXTRA_IDS, EXTRA_MERGE_TEXT, GroupInput

HOLD = "bf_life_hold"     # 事件上：这条睡着时被叫到，晚点再回
WOKEN = "bf_life_woken"   # 事件上：这一轮把她吵醒了
LATE = "bf_life_late"     # 事件上：晚了几分钟才回

WAKE_SECONDS = 1800       # 被吵醒之后按醒着算多久
WAKE_MINUTES = 45         # 日程上起床不到这么久算「刚睡醒」
SAVE_SECONDS = 600        # 数值模拟最多这么久落一次盘
VIEW_TTL = 60.0           # 异步读取时，归类结果放了这么久就重读一次日程
POLL = 15.0               # 晚点再回期间多久看一次她醒没醒、插件停没停

STATES = ("睡觉", "刚睡醒", "空闲", "忙碌", "工作", "学习", "吃饭", "娱乐", "外出", "休息")

# 日程一段的文字归类：先看 doing，再看 status，都没对上按 busy 标记。从上到下第一条命中的为准
_WORDS = tuple((name, re.compile(pattern)) for name, pattern in (
    ("吃饭", r"吃|饭|餐|粥|面馆|食堂|夜宵|宵夜|下午茶"),
    ("学习", r"学习|上课|课程|网课|作业|复习|自习|考试|备考|背单词|练字|论文|培训|讲座"),
    ("工作", r"上班|工作|加班|值班|开会|会议|看店|理货|收银|营业|店里|打工|干活|盘点|进货|上架|出差|值守"),
    ("外出", r"路上|通勤|出门|坐车|地铁|公交|打车|逛|散步|买菜|超市|菜市场|赶路|跑腿|取快递|爬山|郊游|旅行|出去"),
    ("娱乐", r"游戏|追剧|看剧|电影|综艺|动漫|刷手机|刷视频|听歌|唱歌|看小说|直播|玩|逗猫|撸猫"),
    ("休息", r"休息|歇|躺|发呆|泡澡|洗澡|放松|喝茶|晒太阳|小憩|闭目"),
    ("忙碌", r"忙|家务|打扫|收拾|洗衣|搬家|整理|赶工"),
    ("空闲", r"闲|无聊|没事|空着"),
))

# 风格提示：只说怎么回，不说她在做什么；每句都带「别主动提」
_KEEP_QUIET = "别主动提自己在干什么，问到再说。"
HINT_BUSY = "你这会儿手上有事，回得简短些。" + _KEEP_QUIET
HINT_MEAL = "你这会儿顾不上细聊，回得简短些。" + _KEEP_QUIET
HINT_OUT = "你这会儿不方便多打字，回得简短些。" + _KEEP_QUIET
HINT_GROGGY = "你这会儿有点迷糊，话少一点、语气懒一点就好。" + _KEEP_QUIET
HINT_WOKEN = "你刚被吵醒，还迷迷糊糊的，回得短一点就好。" + _KEEP_QUIET
HINT_LATE = "对方这条是 {n} 分钟前发的，你现在才回。" + _KEEP_QUIET


@dataclass(frozen=True)
class Effect:
    hint: str      # 回复时的风格提示，空串不给
    chime: float   # 插话意愿系数（乘在读空气的意愿上，<1 少插话）
    reach: float   # 主动联系意愿系数（价值门槛 ÷ 它，<1 门槛变高）
    focus: int     # 专注程度基础值（数值模拟用）


EFFECTS = {
    "睡觉": Effect("", 0.3, 1.0, 0),
    "刚睡醒": Effect(HINT_GROGGY, 0.6, 0.9, 20),
    "空闲": Effect("", 1.15, 1.1, 15),
    "忙碌": Effect(HINT_BUSY, 0.5, 0.75, 60),
    "工作": Effect(HINT_BUSY, 0.5, 0.75, 75),
    "学习": Effect(HINT_BUSY, 0.5, 0.75, 80),
    "吃饭": Effect(HINT_MEAL, 0.7, 0.85, 30),
    "娱乐": Effect("", 1.1, 1.05, 45),
    "外出": Effect(HINT_OUT, 0.6, 0.8, 40),
    "休息": Effect("", 1.1, 1.1, 20),
}
_BUSY = frozenset({"忙碌", "工作", "学习", "外出", "吃饭"})

# 精力：从零点起按日程逐段累计，每小时的变化。换日从 50 起算
ENERGY_START = 50.0
ENERGY_RATE = {"睡觉": 14, "吃饭": 10, "休息": 4, "娱乐": 1, "空闲": -2, "外出": -6, "忙碌": -7, "工作": -6,
               "学习": -7}
# 心情：基线 60，日程里写的心情带好词 +8、坏词 -8；互动推一下，一个半小时减半回到基线
MOOD_BASE = 60.0
MOOD_HALF = 5400.0
MOOD_POS = re.compile(r"开心|高兴|愉快|不错|满足|轻松|期待|兴奋|舒服|惬意|美滋滋|得意|好")
MOOD_NEG = re.compile(r"烦|累|困|郁闷|低落|难过|丧|焦虑|紧张|生气|委屈|无聊|疲|闷|慌|不好")
PRAISE = re.compile(r"可爱|好棒|真棒|厉害|聪明|贴心|喜欢你|爱你|谢谢|辛苦了|好看|真乖|好乖|真好|太好了|牛啊|绝了|笑死")
PUSH = {"praise": 6, "roast": -8, "ignored": -5, "lively": 3}

SLEEP_LABEL = {"no_reach": "只停主动联系", "silent": "完全不回", "called": "只回被@的", "private": "私聊照常回",
               "delay": "晚点再回", "wake": "会被叫醒"}


# ----------------------------------------------------------------------
# 每个插件实例的内存状态
# ----------------------------------------------------------------------

@dataclass
class View:
    """此刻的归类。后台每轮（约 30 秒）刷新一次，同步读取的地方只用它。"""
    day: str = ""
    ts: float = 0.0
    minute: int = 0
    state: str = ""
    why: str = "还没看过日程"
    slot: dict | None = None
    slots: list = field(default_factory=list)
    how: dict = field(default_factory=lambda: {"code": "unseen"})   # 同 why，给面板的代号和参数（英文页面自己拼）


@dataclass
class Sim:
    """一个人格的精力心情。心情要落盘，其余每轮从日程和心情现算。"""
    persona: str
    day: str = ""
    mood: float = MOOD_BASE
    ts: float = 0.0
    saved: float = 0.0
    dirty: bool = False
    counts: dict = field(default_factory=lambda: {"praise": 0, "roast": 0, "ignored": 0, "lively": 0})
    lively_ts: float = 0.0
    energy: float = ENERGY_START
    social: float = 50.0
    focus: float = 0.0
    interest: str = ""
    why: dict = field(default_factory=dict)
    how: dict = field(default_factory=dict)   # 同 why，每项给面板的代号和参数

    def dump(self) -> str:
        return json.dumps({"day": self.day, "mood": round(self.mood, 2), "ts": self.ts, "counts": self.counts,
                           "lively_ts": self.lively_ts, "energy": round(self.energy), "social": round(self.social),
                           "focus": round(self.focus), "interest": self.interest}, ensure_ascii=False, sort_keys=True)


@dataclass
class Pending:
    """一条晚点再回的消息，和这期间同一个人又发来的。只在内存里：重启就丢，绝不补发。"""
    key: tuple
    since: float
    due: float
    items: list = field(default_factory=list)  # [(消息编号, 文字, 图片)]
    done: bool = False
    parked: bool = False  # 正在 hold 里干等，没占着任何在途工作


class _Store:
    def __init__(self) -> None:
        self.view = View()
        self.woken_until = 0.0
        self.pending: dict[tuple, Pending] = {}
        self.sims: dict[str, Sim] = {}
        self.loaded: set[str] = set()
        self.signals: dict[str, dict] = {}
        self.direct: dict[str, deque] = {}
        self.last_direct: dict[str, float] = {}
        self.ignored_seen: dict[str, float] = {}


def _store(host) -> _Store:
    st = host.__dict__.get("_life_state")
    if st is None:
        st = host.__dict__["_life_state"] = _Store()
    return st


def _clock() -> float:
    return time.time()


def _local(host, ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz(host.tz_hours))


def effects_on(host) -> bool:
    return behavior.ready(host) and behavior.setting(host, "life", "state_effects")


def sim_on(host) -> bool:
    """数值模拟要和状态影响一起开。"""
    return effects_on(host) and behavior.setting(host, "life", "state_sim")


def sleep_mode(host) -> str:
    return behavior.setting(host, "life", "sleep_mode") if behavior.ready(host) else "no_reach"


# ----------------------------------------------------------------------
# 归类
# ----------------------------------------------------------------------

def kind(slot: dict) -> str:
    """一段日程本身归哪一类，不看离起床多久。"""
    if life.is_sleep(slot):
        return "睡觉"
    for text in (slot.get("doing"), slot.get("status")):
        for name, pattern in _WORDS:
            if pattern.search(str(text or "")):
                return name
    return "忙碌" if slot.get("busy") is True else "空闲"


def _label(slot: dict) -> str:
    return str(slot.get("status") or "").strip() or str(slot.get("doing") or "").strip()


def classify(slots: list, minute: int, woken: bool = False) -> tuple[str, dict | None, str]:
    """此刻归哪一类。返回（类别，此刻那一段，一句话说明）。没有日程或还没排到此刻时类别为空。"""
    return _classify(slots, minute, woken)[:3]


def _classify(slots: list, minute: int, woken: bool = False) -> tuple[str, dict | None, str, dict]:
    """同 classify，另给面板的代号和参数：面板中文直接用那句说明，英文按代号自己拼，日程里的字原样带上。"""
    if not slots:
        return "", None, "今天没有日程，状态为空", {"code": "no_plan"}
    current, _ = life.split_slots(slots, minute)
    if current is None:
        return "", None, "日程还没排到此刻，状态为空", {"code": "not_yet"}
    where = f"日程里此刻是「{_label(current)}」（{current['start']}-{current['end']}）"
    at = {"code": "slot", "label": _label(current), "start": current["start"], "end": current["end"]}
    if woken:
        return "刚睡醒", current, "刚被叫醒，半小时内按醒着算，归为刚睡醒", {"code": "woken"}
    if life.is_sleep(current):
        return "睡觉", current, where + "，归为睡觉", dict(at, state="睡觉")
    # 空档算上一段（同 split_slots），所以起床时刻取睡觉那段之后下一段的开始
    wake = None
    for i, s in enumerate(slots[:-1]):
        nxt = life.minutes(slots[i + 1]["start"])
        if life.is_sleep(s) and 0 <= nxt <= minute:
            wake = nxt
    if wake is not None and minute - wake < WAKE_MINUTES:
        return ("刚睡醒", current, f"{_hhmm(wake)} 起床，才过 {minute - wake} 分钟，归为刚睡醒",
                {"code": "just_up", "wake": _hhmm(wake), "minutes": minute - wake})
    name = kind(current)
    return name, current, where + f"，归为{name}", dict(at, state=name)


def _hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _woken(host, now: float) -> bool:
    st = host.__dict__.get("_life_state")  # 都关着时不建内存状态
    return st is not None and st.woken_until > now


async def refresh(host, now: float | None = None) -> View:
    """重读今天的日程，重新归类。日程关着时状态为空。"""
    now = _clock() if now is None else now
    dt = _local(host, now)
    day, minute = dt.strftime("%Y-%m-%d"), dt.hour * 60 + dt.minute
    slots = []
    if host.life_on():
        slots = life.load_slots(await host.db.run(host.db.life_get, day))
        if not host.life_on():
            slots = []
    state, slot, why, how = _classify(slots, minute, _woken(host, now) and bool(slots))
    view = _store(host).view = View(day, now, minute, state, why, slot, slots, how)
    return view


def view(host, now: float | None = None) -> View:
    """同步读取用：后台刷新过的那一份。换了天、日程关了就当作空。"""
    now = _clock() if now is None else now
    v = _store(host).view
    if not v.state or v.day != _local(host, now).strftime("%Y-%m-%d") or not host.life_on():
        return View(why=v.why if v.day else "还没看过日程", how=v.how if v.day else {"code": "unseen"})
    return v


async def _fresh(host, now: float) -> View:
    v = _store(host).view
    if now - v.ts > VIEW_TTL or v.day != _local(host, now).strftime("%Y-%m-%d"):
        return await refresh(host, now)
    return view(host, now)


# ----------------------------------------------------------------------
# 数值模拟（只在 state_effects 和 state_sim 都开着时）
# ----------------------------------------------------------------------

def energy(slots: list, minute: int) -> tuple[float, dict]:
    """从零点到此刻按日程逐段累计。零点到第一段之前算第一段，两段之间的空档算上一段。返回（精力，各类小时数）。"""
    e, hours = ENERGY_START, {"睡觉": 0.0, "吃饭": 0.0, "忙": 0.0, "闲": 0.0}
    for i, s in enumerate(slots):
        a = 0 if i == 0 else life.minutes(s["start"])
        b = life.minutes(slots[i + 1]["start"]) if i + 1 < len(slots) else 1440
        a, b = max(a, 0), min(b, minute)
        if b <= a:
            continue
        k = kind(s)
        e = min(max(e + ENERGY_RATE[k] * (b - a) / 60, 5.0), 100.0)
        bucket = k if k in ("睡觉", "吃饭") else "忙" if k in _BUSY else "闲"
        hours[bucket] += (b - a) / 60
    return e, hours


def _sentiment(text: str) -> int:
    text = str(text or "")
    if MOOD_NEG.search(text):
        return -8
    return 8 if MOOD_POS.search(text) else 0


def _tod(hour: int) -> tuple[int, str]:
    if hour < 7:
        return -15, "深夜"
    if hour < 10:
        return -5, "早上"
    if hour < 19:
        return 0, "白天"
    if hour < 23:
        return 5, "晚上"
    return -10, "深夜"


_TOD_CODE = {"深夜": "night", "早上": "morning", "白天": "day", "晚上": "evening"}


def social_mult(sim: Sim) -> float:
    return 0.75 + 0.5 * sim.social / 100


def focus_mult(sim: Sim) -> float:
    return 1 - 0.4 * max(sim.focus - 60, 0) / 40


def _keywords(host) -> list[str]:
    try:
        keys = host.resolve_config("air").get("keywords") or []
    except Exception:
        keys = []
    return [str(k).strip() for k in keys if str(k).strip()]


def _interest(host, v: View, persona: str) -> tuple[str, str, dict]:
    """今天的兴趣：日程里提到的兴趣词优先（离此刻近的段在前），没有就按日期和人格从兴趣词里挑一个。
    返回（兴趣词，一句话说明，给面板的代号和参数）。"""
    keys = _keywords(host)
    if not keys:
        return "", "没有设置兴趣词（读空气的感兴趣的词）", {"code": "no_keywords"}
    ordered = sorted(v.slots, key=lambda s: abs(life.minutes(s["start"]) - v.minute))
    for s in ordered:
        text = " ".join(str(s.get(k) or "") for k in ("doing", "status", "detail"))
        for k in keys:
            if k in text:
                return (k, f"今天日程里「{_label(s)}」那段提到了兴趣词「{k}」",
                        {"code": "in_plan", "label": _label(s), "word": k})
    pick = random.Random(f"{v.day}:{persona}").choice(keys)
    return (pick, f"今天日程里没提到兴趣词，按日期从 {len(keys)} 个兴趣词里挑了「{pick}」",
            {"code": "picked", "word": pick, "n": len(keys)})


def _signals(st: _Store, persona: str) -> dict:
    return st.signals.setdefault(persona, {"praise": 0, "roast": 0, "ignored": 0})


async def _load(host, persona: str) -> Sim:
    st = _store(host)
    sim = st.sims.get(persona)
    if sim is None:
        sim = st.sims[persona] = Sim(persona)
    if persona not in st.loaded:
        st.loaded.add(persona)
        try:
            data = json.loads(await host.db.run(host.db.kv_get, "bhv:state:" + persona, "") or "{}")
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("day"):
            sim.day, sim.ts = str(data["day"]), float(data.get("ts") or 0.0)
            sim.mood = min(max(float(data.get("mood") or MOOD_BASE), 0.0), 100.0)
            sim.lively_ts = float(data.get("lively_ts") or 0.0)
            if isinstance(data.get("counts"), dict):
                sim.counts.update({k: int(v or 0) for k, v in data["counts"].items() if k in sim.counts})
    return sim


def advance(host, sim: Sim, v: View, now: float, sig: dict) -> None:
    """推进一步：换日重置，心情回落再加上这段时间的互动，精力、社交意愿、专注、兴趣现算。"""
    mood_text = str((v.slot or {}).get("mood") or "")
    base = MOOD_BASE + _sentiment(mood_text)
    if sim.day != v.day:
        sim.day, sim.mood, sim.ts, sim.lively_ts = v.day, base, now, 0.0
        sim.counts = {k: 0 for k in sim.counts}
        sim.dirty = True
    old = sim.mood
    if sim.ts and now > sim.ts:
        sim.mood = base + (sim.mood - base) * 0.5 ** ((now - sim.ts) / MOOD_HALF)
    sim.ts = now
    for name in ("praise", "roast", "ignored"):
        n = min(int(sig.get(name, 0) or 0), 3)
        if n:
            sim.mood += PUSH[name] * n
            sim.counts[name] += n
    if sig.get("lively") and now - sim.lively_ts >= 900:
        sim.mood += PUSH["lively"]
        sim.counts["lively"] += 1
        sim.lively_ts = now
    sim.mood = min(max(sim.mood, 0.0), 100.0)
    if abs(sim.mood - old) >= 0.5:
        sim.dirty = True

    e, hours = energy(v.slots, v.minute)
    tod, tod_label = _tod(v.minute // 60)
    social = min(max(10 + 0.4 * e + 0.5 * sim.mood + tod, 0.0), 100.0)
    eff = EFFECTS.get(v.state)
    focus = 0.0
    focus_why, focus_how = "没有日程，专注程度不算", {"code": "no_focus"}
    if eff is not None:
        busy = (v.slot or {}).get("busy") is True and v.state not in ("睡觉",)
        tired = max(0.0, 40 - e) / 2
        focus = min(max(eff.focus + (10 if busy else 0) - tired, 0.0), 100.0)
        focus_why = (f"{v.state}基础 {eff.focus}" + ("，日程标了手头忙 +10" if busy else "")
                     + (f"，精力低 -{tired:g}" if tired else "") + f"，此刻 {round(focus)}")
        focus_how = {"code": "focus", "state": v.state, "base": eff.focus, "busy": busy, "tired": tired,
                     "value": round(focus)}
    interest, interest_why, interest_how = (_interest(host, v, sim.persona) if v.slots
                                            else ("", "没有日程", {"code": "no_slots"}))
    changed = (round(e), round(social), round(focus), interest) != (round(sim.energy), round(sim.social),
                                                                   round(sim.focus), sim.interest)
    sim.energy, sim.social, sim.focus, sim.interest = e, social, focus, interest
    sim.dirty = sim.dirty or changed
    c = sim.counts
    sim.why = {
        "energy": (f"按今天日程从零点算起：睡了 {hours['睡觉']:.1f} 小时、吃饭 {hours['吃饭']:.1f} 小时、"
                   f"忙了 {hours['忙']:.1f} 小时、歇了 {hours['闲']:.1f} 小时，此刻 {round(e)}"),
        "mood": (f"基线 {round(base)}" + (f"（日程写的心情「{clip(mood_text, 8)}」{_sentiment(mood_text):+d}）"
                                          if _sentiment(mood_text) else "")
                 + f"；今天被夸 {c['praise']} 次、被吐槽 {c['roast']} 次、被冷落 {c['ignored']} 次、"
                 f"聊得热闹 {c['lively']} 次，一个半小时减半回到基线，此刻 {round(sim.mood)}"),
        "social": f"精力 {round(e)}×0.4 + 心情 {round(sim.mood)}×0.5 + {tod_label} {tod:+d} + 10 = {round(social)}",
        "interest": interest_why,
        "focus": focus_why,
    }
    mood_delta = _sentiment(mood_text)
    sim.how = {
        "energy": {"code": "energy", "sleep": round(hours["睡觉"], 1), "meal": round(hours["吃饭"], 1),
                   "busy": round(hours["忙"], 1), "rest": round(hours["闲"], 1), "value": round(e)},
        "mood": {"code": "mood", "base": round(base), "note": clip(mood_text, 8) if mood_delta else "",
                 "delta": mood_delta, "praise": c["praise"], "roast": c["roast"], "ignored": c["ignored"],
                 "lively": c["lively"], "value": round(sim.mood)},
        "social": {"code": "social", "energy": round(e), "mood": round(sim.mood), "tod": _TOD_CODE[tod_label],
                   "bonus": tod, "value": round(social)},
        "interest": interest_how,
        "focus": focus_how,
    }


def _note_ignored(host, st: _Store, now: float) -> None:
    """她在群里说完话 10 分钟到 1 小时，群里又说了 5 条以上，没有一条冲她说：算被冷落一次。"""
    for gid, air_st in list(getattr(host, "airs", {}).items()):
        t = air_st.last_bot_ts
        if not t or st.ignored_seen.get(gid) == t or not 600 <= now - t <= 3600:
            continue
        if st.last_direct.get(gid, 0.0) > t:
            st.ignored_seen[gid] = t
            continue
        if air_st.since_bot < 5:
            continue
        st.ignored_seen[gid] = t
        sess = host.sess.get("g:" + gid)
        _signals(st, behavior.persona_key(host, sess.umo if sess is not None else None))["ignored"] += 1


async def _sim_tick(host, v: View, now: float) -> None:
    st = _store(host)
    _note_ignored(host, st, now)
    personas = {behavior.persona_key(host)} | set(st.sims) | set(st.signals)
    for persona in sorted(personas):
        sim = await _load(host, persona)
        sig = st.signals.pop(persona, {})
        recent = st.direct.get(persona)
        sig["lively"] = bool(recent) and sum(1 for t in recent if now - t <= 900) >= 3
        if not v.state:
            continue  # 没有日程：数值不动
        advance(host, sim, v, now, sig)
        if sim.dirty and now - sim.saved >= SAVE_SECONDS:
            await host.db.run(host.db.kv_set, "bhv:state:" + persona, sim.dump())
            sim.saved, sim.dirty = now, False


async def tick(host, now: float, dt=None, today: str = "") -> None:
    """后台每轮（约 30 秒）调用：刷新归类，开着数值模拟时推进一步，最多十分钟落一次盘。"""
    if not effects_on(host):
        return
    now = _clock() if now is None else now
    v = await refresh(host, now)
    if sim_on(host):
        await _sim_tick(host, v, now)


def _sim(host, persona: str) -> Sim | None:
    if not sim_on(host):
        return None
    sim = _store(host).sims.get(persona)
    return sim if sim is not None and sim.day == view(host).day and sim.ts else None


def _round_persona(host) -> str:
    """同步调用点没有会话地址：按本轮的群找它的会话，找不到用默认人设。"""
    from .chat.round_settings import current_settings
    cur = current_settings(host)
    sess = host.sess.get("g:" + cur.gid) if cur is not None and cur.gid else None
    return behavior.persona_key(host, sess.umo if sess is not None and sess.umo else None)


# ----------------------------------------------------------------------
# 状态的影响
# ----------------------------------------------------------------------

def chime_factor(host, persona: str | None = None) -> float:
    """插话意愿系数，乘在 _quiet_multiplier 上。关着、没有日程时为 1.0。"""
    if not effects_on(host):
        return 1.0
    v = view(host)
    if not v.state:
        return 1.0
    f = EFFECTS[v.state].chime
    sim = _sim(host, _round_persona(host) if persona is None else persona)
    if sim is not None:
        f *= social_mult(sim) * focus_mult(sim)
    return round(min(max(f, 0.1), 1.5), 3)


def reach_factor(host, persona: str = "") -> float:
    """主动联系意愿系数：价值门槛 ÷ 它。关着、没有日程时为 1.0。"""
    if not effects_on(host):
        return 1.0
    v = view(host)
    if not v.state:
        return 1.0
    f = EFFECTS[v.state].reach
    sim = _sim(host, persona)
    if sim is not None:
        f *= social_mult(sim)
    return round(min(max(f, 0.5), 1.5), 3)


def reach_bar(host, bar, persona: str = ""):
    """主动联系候选的价值门槛。忙时提高、闲时略降；关着时原样返回。睡觉时 reach.gate 照旧先拦住。"""
    f = reach_factor(host, persona)
    return bar if f == 1.0 else max(1, int(round(bar / f)))


def decision_facts(host, facts: list) -> None:
    """决策提示词的「现状」：只说忙闲，不说在做什么。被叫醒的半小时里去掉「在睡觉」。"""
    now = _clock()
    if _woken(host, now) and "她这会儿在睡觉" in facts:
        facts.remove("她这会儿在睡觉")
    if not effects_on(host):
        return
    state = view(host, now).state
    if state in _BUSY:
        facts.append("她这会儿在忙")
    elif state == "刚睡醒":
        facts.append("她这会儿没什么精神")
    elif state in ("空闲", "娱乐", "休息"):
        facts.append("她这会儿闲着")


def _piece(text: str):
    from .chat.budget import Piece
    return Piece("other", lambda n, text=text: text, required=True, tag="life_state")


async def temp_blocks(host, event) -> list:
    """当轮临时块：被吵醒、晚回的说明，或此刻状态的风格提示。都关着时返回空列表，不读库。"""
    now, out = _clock(), []
    late = event.get_extra(LATE)
    if event.get_extra(WOKEN):
        out.append(_piece(HINT_WOKEN))
    elif late:
        out.append(_piece(HINT_LATE.format(n=late)))
    if not out and effects_on(host):
        state = (await _fresh(host, now)).state
        if state and EFFECTS[state].hint:
            out.append(_piece(EFFECTS[state].hint))
    return out


# ----------------------------------------------------------------------
# 睡眠策略
# ----------------------------------------------------------------------

def asleep(host, now: float | None = None) -> bool:
    """日程上在睡觉（_life_sleeping 的口径），而且没被吵醒。"""
    now = _clock() if now is None else now
    return bool(getattr(host, "_life_sleeping", False)) and host.life_on() and not _woken(host, now)


def exempt(host, event, uid: str) -> bool:
    """管理员和例外名单里的人找她时按醒着处理回复。"""
    if uid and uid in behavior.setting(host, "life", "sleep_exempt"):
        return True
    return bool(behavior.setting(host, "life", "sleep_admin_exempt") and host.is_admin(event))


def verdict(host, event, uid: str, group: bool, direct: bool, now: float) -> str:
    """睡眠策略对这条消息的结论：空串照常，skip 不回，delay 晚点再回，wake 叫醒她再回。"""
    mode = sleep_mode(host)
    if mode == "no_reach" or not asleep(host, now) or exempt(host, event, uid):
        return ""
    called = direct or not group  # 私聊本来就是冲她说的
    if mode == "silent":
        return "skip"
    if mode == "private":
        return "skip" if group else ""
    if mode == "called" or (mode == "delay" and not _can_hold(event)):
        # 「晚点再回」要把原消息挂着等很久，只在 QQ（aiocqhttp）上这样做；别的平台被动回复可能过期，按「只回被@的」处理
        return "" if called else "skip"
    return mode if called else "skip"   # delay / wake


def _can_hold(event) -> bool:
    from .platform_adapter import is_onebot
    return is_onebot(event)


def _why(mode: str, group: bool, direct: bool) -> str:
    head = f"⟨她⟩在睡觉，睡眠策略是「{SLEEP_LABEL.get(mode, mode)}」"
    if mode == "private" and group:
        return head + "，群里不回"
    if mode in ("called", "delay", "wake") and group and not direct:
        return head + "，这条没叫到⟨她⟩"
    return head


def _skip(host, event, sid: str, uid: str, detail: str, outcome: str = "睡眠策略跳过", code: str = "asleep"):
    group = sid.startswith("g:")
    host._note_diag(event, outcome, detail, gid=sid[2:] if group else "", uid=uid, code=code, mode=sleep_mode(host))
    if not group:
        host._private_done(event, detail)
    return ("skip", "")


def _note_signal(host, event, sid: str, direct: bool, text: str, now: float) -> None:
    """数值模拟的互动来源：被直接叫到（算热闹）、被夸、被吐槽。只动内存。"""
    if not direct:
        return
    st = _store(host)
    persona = behavior.persona_key(host, event.unified_msg_origin)
    st.direct.setdefault(persona, deque(maxlen=20)).append(now)
    if sid.startswith("g:"):
        st.last_direct[sid[2:]] = now
    sig = _signals(st, persona)
    if PRAISE.search(text or ""):
        sig["praise"] += 1
    if any(w and w.lower() in (text or "").lower() for w in host._roast_words()):
        sig["roast"] += 1


def gate(host, event, sid: str, uid: str, direct: bool, text: str = ""):
    """消息落库后、开口判断前调用（群聊在「只在被叫时回复」之后、@ 分支之前；私聊在落库之后）。

    返回 None 照常往下走；返回 ("skip", "") 表示按睡眠策略这条不回。晚点再回的第一条在事件上挂 HOLD，
    照常往下走，由 hold() 在排队前等着；这期间同一个人又发的并进来，各自返回 skip。"""
    if not behavior.ready(host):
        return None
    now = _clock()
    if sim_on(host):
        _note_signal(host, event, sid, direct, text, now)
    mode = sleep_mode(host)
    if mode == "no_reach":
        return None
    st, group = _store(host), sid.startswith("g:")
    pend = st.pending.get((sid, uid))
    if pend is not None and not pend.done and not (group and event.get_extra("bf_addressed_others")):
        more = text if group else str(event.get_extra(EXTRA_MERGE_TEXT) or text)
        ids = list(event.get_extra(EXTRA_IDS) or [0])
        pend.items.append((ids[0], more, host._direct_images(event)))
        pend.items.extend((mid, "", ()) for mid in ids[1:])
        logger.info(f"[白饭] {sid} 她睡着，{uid} 又发的一条并进前面那条，醒来一起回")
        return _skip(host, event, sid, uid, "⟨她⟩在睡觉，并进对方前一条一起晚点再回", "睡眠策略合并", "joined")
    v = verdict(host, event, uid, group, direct, now)
    if not v:
        return None
    if v == "skip":
        return _skip(host, event, sid, uid, _why(mode, group, direct))
    if v == "wake":
        st.woken_until = now + WAKE_SECONDS
        event.set_extra(WOKEN, True)
        logger.info(f"[白饭] {sid} {uid} 把睡着的她叫醒了，{WAKE_SECONDS // 60} 分钟内按醒着算")
        return None
    delay = behavior.setting(host, "life", "sleep_delay")
    pend = st.pending[(sid, uid)] = Pending((sid, uid), now, now + delay * 60)
    event.set_extra(HOLD, pend)
    return None


def bare_call(host, event, uid: str, group: bool) -> bool:
    """只 @ 不说话、宿主已经要替她回了：按睡眠策略该不该回。「晚点再回」也不回，他接着说的那句会照常排着。"""
    if not behavior.ready(host) or sleep_mode(host) == "no_reach":
        return True
    now = _clock()
    v = verdict(host, event, uid, group, True, now)
    if v == "wake":
        _store(host).woken_until = now + WAKE_SECONDS
        event.set_extra(WOKEN, True)
    return v in ("", "wake")


def poke(host, event, gid: str, uid: str):
    """戳一戳不算叫到：睡着时不晚点回、不叫醒，除了照常回的情况一律不理。"""
    if not behavior.ready(host) or sleep_mode(host) == "no_reach":
        return None
    v = verdict(host, event, uid, bool(gid), False, _clock())
    if not v:
        return None
    sid = f"g:{gid}" if gid else f"p:{uid}"
    return _skip(host, event, sid, uid, f"⟨她⟩在睡觉，睡眠策略是「{SLEEP_LABEL[sleep_mode(host)]}」，戳一戳不理")


def _recheck(host, event, sid: str, uid: str, now: float) -> str:
    """等的时候重新看一眼：本轮的设置快照是消息到达时取的，这里按此刻的设置判断（同 _wait_for_unanswered）。"""
    from .chat.round_settings import ReplySettings, use_settings
    group = sid.startswith("g:")
    with use_settings(ReplySettings.capture(host, sid[2:] if group else "", uid)):
        return verdict(host, event, uid, group, True, now)


def _replying(event, action) -> bool:
    if action is not None:
        return action[0] == "llm"
    try:
        return bool(event.is_at_or_wake_command) and not event.is_stopped()
    except Exception:
        return False


def parked(host) -> set:
    """正等她醒的 (群号, QQ)。暂停期间它们不会往下走，恢复备份的排空不必等。"""
    st = getattr(host, "_life_state", None)  # 聊天数据库打不开时没有 host
    return {(sid[2:], uid) for (sid, uid), p in st.pending.items() if p.parked and sid.startswith("g:")} if st else set()


async def hold(host, event, action):
    """晚点再回：在排队取轮次之前等着（不占轮次锁、不挡这个会话的其他消息），到点、她按日程醒了就往下走。

    插件停了、策略改成了不回，就丢掉这条不回。只在内存里等：重启就没了，不会补发。"""
    pend = event.get_extra(HOLD)
    if pend is None:
        return action
    event.set_extra(HOLD, None)
    st = _store(host)
    sid, uid = pend.key
    group = sid.startswith("g:")
    try:
        if not _replying(event, action):
            return action
        timer = event.get_extra("baifan_private_timer")
        if timer is not None:  # 私聊「两分钟还没回」的看门狗：醒来后重新计时
            timer.cancel()
            event.set_extra("baifan_private_timer", None)
        pend.parked = True
        host._note_diag(event, "晚点再回", "⟨她⟩在睡觉，醒了再回", gid=sid[2:] if group else "", uid=uid, code="later",
                        mode="delay", minutes=round((pend.due - pend.since) / 60))
        logger.info(f"[白饭] {sid} {uid} 叫她时她在睡觉，最多 {round((pend.due - pend.since) / 60)} 分钟后再回")
        while True:
            now = _clock()
            if host.closed:
                break
            if getattr(host, "restore_pending", False):
                # 只是预览备份、还没重载：接着等，取消或到期后照常回。确认恢复并重载时 closed 会置上，那时才丢
                await asyncio.sleep(min(POLL, 1.0))
                continue
            if now >= pend.due:
                break
            if _recheck(host, event, sid, uid, now) != "delay":
                break  # 按日程醒了、被别人吵醒了、策略改了
            await asyncio.sleep(max(min(POLL, pend.due - now), 0.01))
        pend.done, pend.parked = True, False
        now = _clock()
        if host.closed:
            logger.info(f"[白饭] {sid} 晚点再回期间插件停了，这条不回了")
            return ("skip", "")
        v = _recheck(host, event, sid, uid, now)
        if v == "skip":
            return _skip(host, event, sid, uid, "⟨她⟩在睡觉，晚点再回期间睡眠策略改成了不回")
        if v == "wake":
            st.woken_until = now + WAKE_SECONDS
            event.set_extra(WOKEN, True)
        late = int((now - pend.since) // 60)
        if late >= 1 and not event.get_extra(WOKEN):
            event.set_extra(LATE, late)
        action = _merge(host, event, action, pend.items)
        if not group:
            ids = event.get_extra(EXTRA_IDS) or [0]
            host._watch_private(event, uid, ids[0])
        logger.info(f"[白饭] {sid} {uid} 晚了 {late} 分钟，现在回" + (f"（并进 {len(pend.items)} 条）" if pend.items else ""))
        return action
    finally:
        pend.done = True
        if st.pending.get(pend.key) is pend:
            del st.pending[pend.key]


def _merge(host, event, action, items: list):
    """把晚点再回期间同一个人又发的话并进这一轮。群里有合并窗口时交给它（_take_group），否则直接改事件。"""
    if not items:
        return action
    w = event.get_extra(EXTRA_GROUP_WAIT)
    if w is not None:
        for mid, text, images in items:
            w.add(GroupInput(mid, w.owner, text, 0, images=tuple(images)))
        return action
    texts = [text for _, text, _ in items if text]
    images = [img for _, _, imgs in items for img in imgs]
    ids = list(event.get_extra(EXTRA_IDS) or []) + [mid for mid, _, _ in items if mid]
    host._append_private(event, str(event.message_str or ""), texts, images, ids)
    if action is not None and action[0] == "llm":
        return ("llm", "\n".join(t for t in (action[1], *texts) if t))
    return action


# ----------------------------------------------------------------------
# 给面板
# ----------------------------------------------------------------------

def sleep_plan(host, now: float | None = None) -> dict:
    """当前睡眠策略的白话说明和此刻是否生效。只读。"""
    now = _clock() if now is None else now
    mode = sleep_mode(host)
    delay = behavior.setting(host, "life", "sleep_delay")
    texts = {
        "no_reach": "⟨她⟩睡觉时照常回消息，只是不主动找人（和以前一样）。",
        "silent": "⟨她⟩睡觉时群聊、私聊都不回，也不插话。",
        "called": "⟨她⟩睡觉时群里只回直接叫⟨她⟩的（@、叫名字、引用⟨她⟩），不插话、不接着聊；私聊照常回。",
        "private": "⟨她⟩睡觉时私聊照常回，群里一律不回。",
        "delay": (f"⟨她⟩睡觉时被叫到的消息过 {delay} 分钟再回，像醒来才看到；这期间同一个人又发的话一起回；"
                  "⟨她⟩按日程提前醒了就提前回。插件重启时还没回的就不回了，不会补发。"),
        "wake": f"⟨她⟩睡觉时第一次被直接叫到会回（带着刚被吵醒的迷糊劲儿），之后 {WAKE_SECONDS // 60} 分钟按醒着算。",
    }
    text = texts[mode]
    names = behavior.setting(host, "life", "sleep_exempt")
    admin = behavior.setting(host, "life", "sleep_admin_exempt")
    if mode != "no_reach" and (admin or names):
        who = "、".join(x for x in ("管理员" if admin else "", f"名单里的 {len(names)} 个人" if names else "") if x)
        text += f"{who}找⟨她⟩时照常回（只管回复，不影响⟨她⟩主动找人）。"
    if mode != "no_reach":
        text += "戳一戳不算叫到。安静时段是另一回事，不受这里影响。"
    sleeping = bool(getattr(host, "_life_sleeping", False)) and host.life_on()
    woken = _woken(host, now)
    st = _store(host)
    if not behavior.ready(host):
        why = "新功能数据表没建好，睡眠策略按「只停主动联系」"
    elif not host.life_on():
        why = "日常生活没开，日程上不会睡觉，策略不生效"
    elif not sleeping:
        why = "日程上⟨她⟩这会儿没在睡觉，策略不生效"
    elif woken:
        why = f"⟨她⟩刚被叫醒，{max(int((st.woken_until - now) // 60), 0)} 分钟内按醒着算"
    else:
        why = "日程上⟨她⟩在睡觉，策略正在生效"
    return dict(mode=mode, label=SLEEP_LABEL[mode], text=text, delay=delay, sleeping=sleeping,
                woken_until=st.woken_until if woken else 0.0, active=sleeping and not woken and behavior.ready(host),
                why=why, admin_exempt=bool(admin), exempt=list(names),
                pending=sum(1 for p in st.pending.values() if not p.done))


async def snapshot(host, umo: str | None = None) -> dict:
    """面板用的快照：此刻归类、对插话和主动联系的实际系数、数值（开着模拟时）、每项怎么来的、睡眠策略。

    只读：会重读今天的日程，不写库；数值模拟关着时不读 bhv:state。"""
    now = _clock()
    persona = behavior.persona_key(host, umo)
    on, sim_enabled = effects_on(host), sim_on(host)
    v = await _fresh(host, now) if on else await _peek(host, now)
    hint = EFFECTS[v.state].hint if on and v.state else ""
    out = dict(effects=on, sim_enabled=sim_enabled, persona=persona, state=v.state, state_why=v.why,
               state_how=dict(v.how), slot=dict(start=v.slot["start"], end=v.slot["end"]) if v.slot else None,
               hint=hint, hint_code=_HINT_CODE.get(hint, ""), sim=None, sleep=sleep_plan(host, now))
    chime, reach = chime_factor(host, persona), reach_factor(host, persona)
    out.update(chime=chime, reach=reach)
    # 每项「怎么来的」：*_why 是中文那句，*_how 是代号和参数（面板英文页面按它拼，日程里的字原样带上）
    if not on:
        out["chime_why"] = out["reach_why"] = "没开「让⟨她⟩此刻在做的事影响说话」，系数为 1"
        out["chime_how"], out["reach_how"] = {"code": "effects_off"}, {"code": "effects_off"}
    elif not v.state:
        out["chime_why"] = out["reach_why"] = "此刻状态为空，系数为 1"
        out["chime_how"], out["reach_how"] = {"code": "no_state"}, {"code": "no_state"}
    else:
        eff = EFFECTS[v.state]
        sim = _sim(host, persona)
        out["chime_why"] = f"{v.state} ×{eff.chime}" + (
            f"，社交意愿 ×{social_mult(sim):.2f}，专注 ×{focus_mult(sim):.2f}" if sim else "") + f" = {chime}"
        out["reach_why"] = f"{v.state} ×{eff.reach}" + (
            f"，社交意愿 ×{social_mult(sim):.2f}" if sim else "") + f" = {reach}（价值门槛 ÷ 这个数）"
        social = round(social_mult(sim), 2) if sim else None
        out["chime_how"] = {"code": "chime", "state": v.state, "base": eff.chime, "social": social,
                            "focus": round(focus_mult(sim), 2) if sim else None, "value": chime}
        out["reach_how"] = {"code": "reach", "state": v.state, "base": eff.reach, "social": social, "value": reach}
        if sim is not None:
            out["sim"] = dict(energy=round(sim.energy), mood=round(sim.mood), social=round(sim.social),
                              focus=round(sim.focus), interest=sim.interest, day=sim.day, saved=sim.saved,
                              counts=dict(sim.counts), why=dict(sim.why), how=dict(sim.how))
    return out


# 回话提示的代号：面板英文页面给个说明（提示本身照原样中文发给模型）。
_HINT_CODE = {HINT_BUSY: "busy", HINT_MEAL: "meal", HINT_OUT: "out", HINT_GROGGY: "groggy"}


async def _peek(host, now: float) -> View:
    """状态影响关着时面板也能看归类：只读日程，不改后台缓存。"""
    dt = _local(host, now)
    slots = life.load_slots(await host.db.run(host.db.life_get, dt.strftime("%Y-%m-%d"))) if host.life_on() else []
    minute = dt.hour * 60 + dt.minute
    state, slot, why, how = _classify(slots, minute, _woken(host, now) and bool(slots))
    return View(dt.strftime("%Y-%m-%d"), now, minute, state, why, slot, slots, how)
