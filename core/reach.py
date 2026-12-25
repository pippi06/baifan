"""主动私聊：她偶尔主动找熟人说句话。

发给谁由主人一个个勾；什么时候不发比什么时候发更重要——睡着、忙着、今天找过了、
上次没回、连着两次没回，都不发。真要发之前还让她自己看一眼，没话说就算了。
"""

from __future__ import annotations

import json

from .identity import OPEN_ID, QQ_NUMBER

LIST_KEY = "reach:list"  # {uid: {"name": 昵称, "on": 开没开}}
STATE_KEY = "reach:state"  # {uid: {"last_sent", "unanswered", "day", "share_day", "last_text", "note"}}
FAIL_STOP = 3  # QQ 连着几次明确拒收就停，等对方再私聊
FAIL_WAIT = 6 * 3600  # 被拒一次后隔这么久再试，免得半小时内就把三次用完
STOP_AFTER = 2  # 连着几次没回就不再找，等对方先开口


OFF = "「每天最多主动找几次」填了 0，主动联系关着"


def off(brain) -> bool:
    """每天次数填 0 就是关，日历跟进也不发。"""
    return brain.ci("reach", "daily_max", 2) <= 0


def load(db, key: str) -> dict:
    try:
        data = json.loads(db.kv_get(key, "") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save(db, key: str, data: dict) -> None:
    db.kv_set(key, json.dumps(data, ensure_ascii=False))


def broken(st: dict, now: float) -> str:
    """给他发消息被 QQ 明确拒绝过（多半是删了好友或拉黑）：还该不该试。能试返回空字符串。"""
    fails = int(st.get("fails", 0) or 0)
    if fails >= FAIL_STOP:
        return f"连着 {fails} 次发不出去，多半被删好友或拉黑，先不找了，对方再私聊⟨她⟩就恢复"
    if fails and now - float(st.get("fail_at", 0) or 0) < FAIL_WAIT:
        return "刚才没发出去，过几小时再试"
    return ""


def why_not(
    st: dict, today: str, now: float, gap_hours: float,
    kind: str = "other", greet_gap: float = 4.0, daily_max: int = 2,
) -> str:  # fmt: skip
    """这个人现在为什么不能找；能找返回空字符串。kind="greet" 是早午晚的问候，别的是有事找他。"""
    if daily_max <= 0:
        return OFF
    if problem := broken(st, now):
        return problem
    unanswered = int(st.get("unanswered", 0) or 0)
    if unanswered >= STOP_AFTER:
        return f"连着 {unanswered} 次没回，等对方先开口"
    if st.get("count_day") == today and int(st.get("count", 0) or 0) >= daily_max:
        return "今天主动找他的次数够了"
    since = now - float(st.get("last_sent", 0) or 0)
    if kind == "greet":
        if unanswered:
            return "上一条对方还没回，不再问候"
        if since < max(greet_gap, 0) * 3600:
            return "刚主动找过他，隔一会儿再说"
        return ""
    if st.get("day") == today:
        return "今天已经找过（或者试过）了"
    gap = max(gap_hours, 0) * 3600 * (2 if unanswered else 1)
    if since < gap:
        return "离上次主动找对方还不够久" + ("（上次没回，多等一倍）" if unanswered else "")
    return ""


GREETS = {"morning": "你刚起床", "noon": "到午饭点了", "night": "你准备睡了"}


def greet_windows(slots: list) -> dict[str, tuple[int, int]]:
    """早午晚各在一天里的哪一段（分钟）。早和晚跟着她的日程：起床后一个半小时内、睡前一小时内。"""

    from .life import is_sleep as asleep

    def mins(hhmm) -> int:
        try:
            h, m = str(hhmm).split(":")
            return int(h) * 60 + int(m)
        except Exception:
            return -1

    wake, bed = 540, 1320  # 没有日程时只在 9 点到 22 点找人（见 gate），早晚安也放在这里面，不然永远发不出去
    rows = [x for x in slots or [] if isinstance(x, dict) and mins(x.get("start")) >= 0]
    rows.sort(key=lambda x: mins(x.get("start")))
    if rows:
        if asleep(rows[0]) and mins(rows[0].get("end")) > 0:
            wake = mins(rows[0]["end"])
        late = [x for x in rows if asleep(x) and mins(x["start"]) >= 18 * 60]
        bed = mins(late[-1]["start"]) if late else 1440
    return {
        "morning": (wake, min(wake + 90, 1439)),
        "noon": (690, 810),
        "night": (max(bed - 60, 0), min(bed, 1439)),
    }


def greet_due(uid: str, today: str, period: str, window: tuple[int, int], now_min: int, prob: float) -> bool:
    """今天这个时段要不要问候他、到点了没有。同一天同一个人同一个时段，骰子只掷一次。"""
    import random

    rng = random.Random(f"{today}:{uid}:{period}")
    if rng.random() >= prob:
        return False
    start, end = window
    at = start + int(rng.random() * max(end - start, 1))
    return at <= now_min <= end


def pick_reason(
    st: dict, today: str, now: float, last_human: float, idle_days: float, share_thing: str
) -> tuple[str, str] | None:
    """找他的由头：她自己的事有进展，或者好久没聊。没有由头就不找。"""
    if share_thing and st.get("share_day") != today:
        return "share", share_thing
    if idle_days > 0 and last_human and now - last_human >= idle_days * 86400:
        return "idle", f"{int((now - last_human) // 86400)}"
    return None


def parse_targets(text: str, order: list[str]) -> list[str]:
    """完整的官方标识原样保留，短数字按名单序号，五位起可指定 QQ 号。"""
    out = []
    for tok in str(text or "").replace("，", " ").replace(",", " ").split():
        if OPEN_ID.fullmatch(tok):
            out.append(tok)
        elif QQ_NUMBER.fullmatch(tok):
            n = int(tok)
            if 1 <= n <= len(order):
                out.append(order[n - 1])
            elif len(tok) >= 5:
                out.append(tok)
    return list(dict.fromkeys(out))


CHECK_SECONDS = 600
_GREET_NAMES = {"morning": "早安", "noon": "午间问候", "night": "晚安"}


def gate(dt, quiet: str, slots: list) -> tuple[bool, str, str]:
    """面板和实际投递共用忙闲判定。"""
    from . import life
    from .util import in_window

    current, _ = life.split_slots(slots, dt.hour * 60 + dt.minute)
    state = life.short_state(current) if current else ""
    if in_window(dt, quiet):
        return False, state, f"现在是安静时段（{quiet}）"
    if current:
        if life.is_sleep(current):
            return False, state, "⟨她⟩在睡觉"
        if current.get("busy") is True:
            return False, state, f"⟨她⟩这会儿忙着（{state}）"
    elif not 9 <= dt.hour < 22:
        return False, "", "没有日程时只在 9 点到 22 点之间找人"
    return True, state, ""


def plan(brain, row, dt) -> dict:
    """一轮只解析一次日程。分享时机与群分享是否已尝试相互独立。"""
    from . import life

    now_min = dt.hour * 60 + dt.minute
    share = ""
    if not brain.life_on():
        row = None
    if row is not None and row["share"] and brain.cb("reach", "share", True):
        hhmm, _, thing = str(row["share"]).partition(" ")
        due = life.minutes(hhmm)
        if 0 <= due <= now_min <= due + 180:
            share = thing.strip()
    return {
        "now_min": now_min,
        "share": share,
        "windows": greet_windows(life.load_slots(row)),
        "gap": max(brain.cf("reach", "min_gap_hours", 20.0), 0),
        "idle": brain.cf("reach", "idle_days", 3.0),
        "greet_gap": max(brain.cf("reach", "greet_gap_hours", 4.0), 0),
        "max": max(brain.ci("reach", "daily_max", 2), 0),
        "probs": {k: brain.cf("reach", f"greet_{k}_prob", p)
                  for k, p in (("morning", 0.5), ("noon", 0.2), ("night", 0.5))},
    }


def consider(uid, st, today, now, last_human, rules, blocked=""):
    """返回可执行的由头、判断说明和不含聊天原话的候选。分数只排同一人的话题。"""
    if not last_human:
        return None, blocked or "还没有聊天记录", []
    gap, greet_gap, daily_max = rules["gap"], rules["greet_gap"], rules["max"]
    why = why_not(st, today, now, gap, "other", greet_gap, daily_max)
    why_greet = why_not(st, today, now, gap, "greet", greet_gap, daily_max)
    choices = []

    def add(kind, value, label, score, problem):
        # 不跨人比较，也不按分数突破冷却、未回复或概率门槛。
        repeat = st.get("last_kind") == kind and now - st.get("last_sent", 0) < 48 * 3600
        if repeat:
            score -= 10
        if st.get("unanswered"):
            score -= 5
        reason = blocked or problem
        view = dict(label=label, score=score, eligible=not reason,
                    reason=(reason or "符合条件") + ("，近期同类已降分" if repeat else ""))
        choices.append(((kind, value), view))

    if key := rules.get("events", {}).get(uid):
        # 主人单独安排的事一天只试一次，由 agenda 自己记着。早上问过好、今天已经找过他，都不该把生日祝福挤掉，
        # 所以这里只看还发不发得出去、是不是连着没回。
        add("event", key, "已授权的事件跟进", 110,
            why_not(dict(st, day="", count=0, last_sent=0), today, now, gap, "other", greet_gap, daily_max))
    if rules["share"]:
        add("share", rules["share"], "分享今天的新鲜事", 90,
            "今天已经尝试分享过" if st.get("share_day") == today else why)
    idle = pick_reason(st, today, now, last_human, rules["idle"], "")
    if idle:
        add(*idle, f"已有 {idle[1]} 天没聊", 75, why)
    greeted = st.get("greet") or {}
    done = greeted.get("done", []) if greeted.get("day") == today else []
    for period, prob in rules["probs"].items():
        if prob > 0 and greet_due(uid, today, period, rules["windows"][period], rules["now_min"], prob):
            add("greet", period, _GREET_NAMES[period], 60,
                "这个时段已尝试问候" if period in done else why_greet)
    choices.sort(key=lambda pair: -pair[1]["score"])
    views = [v for _, v in choices]
    for reason, view in choices:
        if view["eligible"]:
            return reason, f"可以考虑{view['label']}，发送前还会核对", views
    problem = views[0]["reason"] if views else (why or "暂时没有合适的话题")
    return None, blocked or problem, views
