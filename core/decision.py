"""智能决策：没被直接叫到的时候，要不要开口、怎么开口。

读空气（air.py）给出本地规则的看法，这里在它上面加三样东西：
  - 几道防刷屏的闸：对方是机器人、最近说得太多、连着几次没人接、同一段讨论已经插过几次
  - 混合 / 智能 / 主模型三种模式下，把拿不准的情况交给决策模型
  - 群里几个人连着说话时合成一次判断，由最后一条消息带着结论走

被 @、用了唤醒词的消息不经过这里，照旧直接回。决策模式为「关闭」时这个模块不会被调用。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field

from astrbot.api import logger

from . import air, behavior, life_state, memory, recall, tokens
from .chat.personality import needs_care
from .chat.state import DIRECT_REASONS, FOLLOW_REASON
from .util import bigrams, clip, day_str, parse_json_loose

SOURCE = "决策"
MODES = ("off", "rule", "hybrid", "model", "main")
ACTIONS = ("REPLY", "IGNORE", "WAIT", "REACT", "JOIN", "FOLLOW_UP")

# 读空气已经说死不该开口的几种情况，不再问模型
CERTAIN_NO = frozenset({
    "插话已关闭", "被闭嘴了", "上一句还没说完", "这小时说够了",
    "别人在互相聊", "消息太短", "刚说完，歇一会儿", "水词不接",
})
# 对方多半是在跟她说话：规则说开口就直接开口，防刷屏的闸也不拦
STRONG = frozenset({"像是在跟我说话", FOLLOW_REASON})
# 值得让模型看一眼的由头，哪怕意愿还没攒够
SIGNALS = frozenset({"聊到感兴趣的", "冷场了来暖暖场", "可能在接我的话"})

# 模型说不开口的结论（只贴个表情也是不开口）：刚判过就沿用，连着几次沿用时间加倍
QUIET = frozenset({"IGNORE", "REACT"})

BAND = 0.25  # 普通闲聊接近门槛才问模型。新问题、兴趣话题和接话单独判断。
REUSE_SECONDS, REUSE_MAX = 60.0, 300.0  # 刚判过不开口，这么久内没有新由头就沿用；连着不开口时逐次加倍
WAIT_RANGE = (5.0, 90.0)
STREAK_STOP = 3  # 连着这么多次开口没人接，就先不主动说了
SHARE_WINDOW = 600.0
EPISODE_GAP = 300.0  # 群里安静这么久，算换了一段讨论
BOT_FAST, BOT_LEN = 2.5, 15  # 她话音刚落这么快就接上一大段，人打不了这么快，像机器
BOT_HOLD = 600.0
LOOP_WINDOW, LOOP_LIMIT = 300.0, 2  # 同一个机器人这段时间内最多理它几次
BREAK_AFTER, BREAK_SECONDS = 3, 300.0  # 决策模型连着失败这么多次，歇这么久再试

# 话题模块可以在这里登记「给决策看的未完话题」：async (host, gid, uids, now) -> list[str]
# 每行形如「#12 小明：明天面试」。私聊来的话题不许给，由登记者自己把关。
HINTS: list = []

SYSTEM = """你在替群聊里的「{name}」判断：看完下面这段群聊，她此刻要不要开口。你不是她，不要替她写回复，只输出判断。
{brief}
判断原则：
- 有人在问她、在接她的话，或者聊到她明显感兴趣、在行的事：REPLY（对方是冲她说的）或 JOIN（她自己想凑进去）。
- 别人之间在聊、话题已经收尾、她插进去只能附和或重复别人说过的：IGNORE。
- 好笑或值得捧场，但没什么可说的：REACT（只贴个表情）。
- 有人提问或话说到一半，可能有别人会接：WAIT，并给出等几秒。
- 和列出的「未完话题」是同一件事，对方现在提起了，或者正适合顺口问一句：FOLLOW_UP，并给出话题编号。
- 她最近说得多、连着没人接、群里刷得很快的时候，更倾向 IGNORE。
- 拿不准就 IGNORE。真人大多数时候只是看着。
只输出一行 JSON，不要解释：
{{"a":"REPLY|JOIN|REACT|WAIT|FOLLOW_UP|IGNORE","w":开口意愿0到1,"c":把握0到1,"t":针对的消息编号,"s":等待秒数,"r":"不超过12个字的原因","k":"不超过6个字的话题","topic":未完话题编号或0}}"""


@dataclass
class Verdict:
    action: str  # REPLY / IGNORE / WAIT / REACT / JOIN / FOLLOW_UP
    reason: str = ""
    will: float = 0.0
    confidence: float = 1.0
    target_msg: int = 0
    target_uid: str = ""
    wait_s: float = 0.0
    topic_id: int = 0
    via: str = "rule"  # rule / model / fallback / cache
    passthrough: bool = False  # 照读空气原来的路走（含随手贴表情、等没人理的问题）
    label: str = ""

    @property
    def speaks(self) -> bool:
        return self.action in ("REPLY", "JOIN", "FOLLOW_UP")

    @property
    def chime_reason(self) -> str:
        """写进 EXTRA_CHIME 的原因。REPLY 用「接着刚才的话聊」，提示词会让她自己再确认是不是冲她说的。"""
        if self.action == "REPLY":
            return FOLLOW_REASON
        return self.reason or ("接上之前的话题" if self.action == "FOLLOW_UP" else "想接一句")


@dataclass
class GroupMind:
    """一个群的决策状态，只在内存里。重启丢了最多少插一次话，不会多发。"""

    seq: int = 0  # 进入待判断的消息序号，后来的顶掉先来的
    batch_since: float = 0.0  # 这一批最早一条是什么时候来的
    inflight: bool = False
    msg_seq: int = 0  # 这个群一共看到几条人话
    last_direct: float = 0.0  # 上次有人直接叫她的时间
    seen_bot_ts: float = 0.0  # 已经记过账的那次发言
    bot_times: deque = field(default_factory=lambda: deque(maxlen=60))
    awaiting: bool = False  # 她上次开口之后还没人接
    await_seq: int = 0
    await_chime: bool = False  # 等回应的那句是不是她自己插的话
    expect_chime: float = 0.0  # 刚批准了一次插话，在这之前出现的发言算插话
    streak: int = 0  # 连着几次插话没人接
    episode_since: float = 0.0
    episode_label: str = ""
    episode_joins: int = 0
    last_verdict: tuple = (0.0, "", 0)  # (时间, 结论, 当时的 msg_seq)
    ignore_run: int = 0  # 模型连着几次说不开口
    hint_ids: set = field(default_factory=set)  # 最近一次给模型看的未完话题编号
    fast: dict = field(default_factory=dict)  # uid -> 连着几次秒接她的话
    bot_until: dict = field(default_factory=dict)  # uid -> 当成机器人到什么时候
    loop_hits: dict = field(default_factory=dict)  # uid -> 最近理它的时间
    brief: tuple = (0.0, "")
    history_anchor: tuple = ()  # 会话、预算、最早可见消息编号。不保留原文或人员。
    ignored: deque = field(default_factory=lambda: deque(maxlen=120))  # 本地过滤掉的，给面板看


def mode(host) -> str:
    """当前决策模式的代号。新表没建好（升级前备份失败）时一律当作关闭。"""
    if not behavior.ready(host):
        return "off"
    value = behavior.setting(host, "decision", "mode")
    return value if value in MODES else "off"


def mind(host, gid: str) -> GroupMind:
    store = host.__dict__.setdefault("_decision_minds", {})
    m = store.get(gid)
    if m is None:
        m = store[gid] = GroupMind()
    return m


def listed_bot(host, uid: str) -> bool:
    """管理员填进名单的机器人。只有它们会被拦下直接叫她的消息。"""
    return uid in behavior.setting(host, "decision", "bots")


def is_bot(host, m: GroupMind, uid: str, now: float) -> bool:
    """名单里的，或者自动看出来像机器人的。自动识别的只用来少插话，不拦直接叫她的消息：认错了也只是少接一句。"""
    return listed_bot(host, uid) or m.bot_until.get(uid, 0.0) > now


def loop_block(host, gid: str, uid: str, now: float) -> bool:
    """对方是机器人，而且这几分钟已经理过它几次：这次不理，免得两个机器人互相触发个没完。"""
    m = mind(host, gid)
    if not listed_bot(host, uid):
        return False
    hits = [t for t in m.loop_hits.get(uid, ()) if t >= now - LOOP_WINDOW]
    if len(hits) >= LOOP_LIMIT:
        m.loop_hits[uid] = hits
        return True
    hits.append(now)
    m.loop_hits[uid] = hits
    return False


def observe(host, gid: str, st: air.GroupAir, uid: str, text: str,
            to_bot: bool, to_other: bool, now: float, *, m: GroupMind | None = None) -> GroupMind:
    """每条群友消息都过一下：结算她上一句有没有人接、是不是换了一段讨论、对方像不像机器人。

    要在更新 st.last_human_ts 之前调用。只动内存，不查库。给了 m 是模拟器在用，不计数。"""
    live = m is None
    if live:
        m = mind(host, gid)
        behavior.count(host, "received")
    m.msg_seq += 1
    if to_bot:
        m.last_direct = now

    # 群里安静了好一阵，算新的一段讨论
    if not m.episode_since or (st.last_human_ts and now - st.last_human_ts >= EPISODE_GAP):
        m.episode_since, m.episode_label, m.episode_joins = now, "", 0

    # 她又说了一句：上一句要是插话又一直没人接，记一次
    if st.last_bot_ts > m.seen_bot_ts:
        if m.awaiting and m.await_chime:
            m.streak += 1
        m.seen_bot_ts = st.last_bot_ts
        m.bot_times.append(st.last_bot_ts)
        m.awaiting, m.await_seq = True, m.msg_seq - 1  # 这一条算她说完之后的第一条
        m.await_chime = st.last_bot_ts <= m.expect_chime
        m.expect_chime = 0.0
        if m.await_chime:
            m.episode_joins += 1

    since = now - st.last_bot_ts if st.last_bot_ts else 1e9
    if m.awaiting:
        near = since <= 90 and m.msg_seq - m.await_seq <= 2
        answered = to_bot or (near and not to_other and not air.is_filler(text) and (
            "你" in text or uid == st.last_bot_target))
        if answered:
            m.awaiting, m.streak = False, 0
        elif m.msg_seq - m.await_seq >= 6 or since > 300:
            if m.await_chime:
                m.streak += 1
            m.awaiting = False

    # 她话音刚落就秒接，连着三次：多半是另一个机器人
    if uid == st.last_bot_target and 0 < since < BOT_FAST and len(text or "") >= BOT_LEN:
        m.fast[uid] = m.fast.get(uid, 0) + 1
        if m.fast[uid] >= 3:
            m.bot_until[uid] = now + BOT_HOLD
            m.fast[uid] = 0
            if live:
                logger.info(f"[白饭] 群 {gid} 的 {uid} 回得太快，先当成机器人")
    elif uid in m.fast:
        m.fast[uid] = 0
    return m


def share(m: GroupMind, st: air.GroupAir, now: float) -> float:
    """最近十分钟里她的发言占比。消息太少时不算。"""
    mine = sum(1 for t in m.bot_times if t >= now - SHARE_WINDOW)
    others = sum(1 for item in st.recent if item[0] >= now - SHARE_WINDOW)
    return mine / (mine + others) if mine + others >= 8 else 0.0


def cool(st: air.GroupAir, cfg: air.AirConfig) -> None:
    """被拦下或模型说不开口：把攒起来的意愿压回去，免得后面每条消息都再问一遍。"""
    st.will = min(st.will, max(cfg.threshold - BAND - 0.15, 0.0))


def base_reason(reason: str) -> str:
    return (reason or "").removesuffix("，还没攒够")


def guard(host, m: GroupMind, st: air.GroupAir, gid: str, uid: str, now: float) -> str:
    """防刷屏的几道闸。返回拦下的原因，空串表示放行。只管她自己想插话的情况。"""
    if is_bot(host, m, uid, now):
        return "对方是机器人"
    if share(m, st, now) > behavior.setting(host, "decision", "share_cap") / 100.0:
        return "最近说得太多"
    if m.streak >= STREAK_STOP:
        return "连着几次没人接"
    if m.episode_joins >= behavior.setting(host, "decision", "topic_repeat"):
        return "这段讨论已经插过几次"
    return ""


def uncertain(rule: air.Decision, cfg: air.AirConfig, text: str, how: str) -> bool:
    """这条要不要交给模型看。"""
    base = base_reason(rule.reason)
    if how in ("model", "main"):
        return True
    if rule.speak:
        return True  # 规则想开口但由头不硬，让模型确认一下，省一次主模型调用
    # 普通闲聊仅在一次随机浮动（air.decide 的 ±0.12）能改变结果时复核。
    return (rule.will >= cfg.threshold - 0.12 or base in SIGNALS or base in STRONG
            or air.is_question(text))


def _reuse_quiet(m: GroupMind, base: str, text: str, now: float) -> bool:
    """普通分流和等待上一批结束后使用同样的退避，连着安静数千次也不会溢出。"""
    at, last, _ = m.last_verdict
    if last not in QUIET or base in STRONG or base in SIGNALS or air.is_question(text) or needs_care(text):
        return False
    seconds = min(REUSE_SECONDS * 2 ** min(max(m.ignore_run - 1, 0), 3), REUSE_MAX)
    return 0 <= now - at <= seconds


def triage(host, m: GroupMind, st: air.GroupAir, cfg: air.AirConfig, feat: air.Features,
           rule: air.Decision, how: str, *, gid: str, msg_id: int, now: float) -> tuple[str, Verdict | None]:
    """问模型之前的本地分流，不改任何状态。返回（去向，结论）。

    去向：direct 被叫到｜ignore 读空气说不开口｜strong 明显在跟她说｜bot 对方是机器人｜
    blocked 被防刷屏的闸拦下｜local 规则模式自己定｜cache 沿用刚才的结论｜model 交给模型。"""
    uid, text, base = feat.uid, feat.text or "", base_reason(rule.reason)
    if rule.speak and rule.reason in DIRECT_REASONS:
        return "direct", Verdict("REPLY", rule.reason, rule.will, target_msg=msg_id, target_uid=uid, passthrough=True)
    # 无人补答和随手贴表情也能触发对方。即使读空气本来就不插话，也不能交回旧路径。
    if is_bot(host, m, uid, now):
        return "bot", Verdict("IGNORE", "对方是机器人", rule.will)
    if base in CERTAIN_NO:
        return "ignore", Verdict("IGNORE", base, rule.will, passthrough=True)
    strong = base in STRONG
    if strong and rule.speak:
        return "strong", Verdict("REPLY", base, rule.will, target_msg=msg_id, target_uid=uid, passthrough=True)
    if not uncertain(rule, cfg, text, "hybrid" if how == "rule" else how):
        return "ignore", Verdict("IGNORE", rule.reason, rule.will, passthrough=True)
    if not strong:
        blocked = guard(host, m, st, gid, uid, now)
        if blocked:
            return "blocked", Verdict("IGNORE", blocked, rule.will, passthrough=not rule.speak)
    if how == "rule":
        return "local", None
    # 刚判过不开口，这条又没带来新由头：沿用，不再花一次调用
    # 仅复用完全重复的群聊旁听问句。不增加文本缓存，不用相似度压制新问题。
    if (getattr(host, "cache_active", False) and how == "hybrid" and m.last_verdict[1] in QUIET
            and 0 <= now - m.last_verdict[0] <= REUSE_MAX
            and not rule.speak and not strong and base not in SIGNALS
            and not feat.is_owner and not feat.reply_to_bot and not feat.named
            and air.is_question(text) and not needs_care(text) and "@" not in text
            and any(0 < now - ts <= REUSE_MAX and prev == text for ts, _, prev in st.recent)):
        return "cache", Verdict("IGNORE", "群里刚问过相同的问题", rule.will, via="cache")
    if _reuse_quiet(m, base, text, now):
        return "cache", Verdict("IGNORE", "刚判断过，没有新情况", rule.will, via="cache")
    return "model", None


def parse(text: str, shown: dict[int, str], carrier: int) -> Verdict | None:
    """把模型回的那一行 JSON 变成结论。看不懂就返回 None，由调用方回退本地规则。"""
    data = parse_json_loose(text or "")
    if not isinstance(data, dict):
        return None
    action = str(data.get("a", "")).strip().upper()
    if action not in ACTIONS:
        return None

    def num(key, default, lo, hi):
        try:
            return min(max(float(data.get(key, default)), lo), hi)
        except (TypeError, ValueError):
            return default

    try:
        target = int(data.get("t") or 0)
    except (TypeError, ValueError):
        target = 0
    if target not in shown:
        if action == "REACT" and target:
            # 点名要贴的那条不在它看到的消息里：不贴，不能顺手贴到最新那条上
            return Verdict("IGNORE", "要贴的那条看不到了", num("w", 0.5, 0.0, 1.0), num("c", 0.5, 0.0, 1.0), via="model")
        target = carrier
    try:
        topic = max(int(data.get("topic") or 0), 0)
    except (TypeError, ValueError):
        topic = 0
    if action == "FOLLOW_UP" and not topic:
        action = "JOIN"
    reason = clip(str(data.get("r") or "").strip(), 20)
    if reason in DIRECT_REASONS or reason == FOLLOW_REASON:
        reason = ""  # 这几个原因有专门含义（被叫到、续聊），模型写出来也不能当真，免得插话被当成被叫到
    return Verdict(
        action, reason, num("w", 0.5, 0.0, 1.0), num("c", 0.5, 0.0, 1.0),
        target, shown.get(target, ""), num("s", 0.0, 0.0, WAIT_RANGE[1]), topic, "model",
        label=clip(str(data.get("k") or "").strip(), 8),
    )


async def _brief(host, m: GroupMind, gid: str, umo: str, now: float) -> str:
    """给决策模型看的人格摘要。半小时内不变，系统提示才能被缓存住。"""
    if m.brief[1] and now - m.brief[0] < 1800:
        return m.brief[1]
    lines = []
    tier = str(host.c("context", "personality", "沿用原人设", gid=gid) or "").strip()
    if tier and tier != "沿用原人设":
        lines.append(f"她的性格档位：{tier}。")
    keys = [str(k).strip() for k in (host.resolve_config("air", gid=gid).get("keywords") or []) if str(k).strip()]
    if keys:
        lines.append("她感兴趣的：" + "、".join(keys[:12]) + "。")
    try:
        head = clip(" ".join(str(await host.llm.persona_prompt(umo) or "").split()), 240)
    except Exception:
        head = ""
    if head:
        lines.append("她的人设开头：" + head)
    text = "\n".join(lines) or "她是群里的一个普通成员。"
    m.brief = (now, text)
    return text


def _recent_visible(host, sid: str, n: int, msg_id: int) -> list:
    """（同步，放线程里跑）最近 n 条，被 /忘记 的内容换成 [已略去]，编号保留。"""
    rows = host.db.recent_messages(sid, n, before_id=msg_id + 1)
    return host._visible_history(rows, redact=True)


def history_rows(budget: int) -> int:
    """按「判断时看多少聊天记录」取几条：每条截 80 字，短消息的群里一条十来个 token。
    取够了才能让 2000、4000 这几档真的多看；真正的上限仍由 token 预算卡住。"""
    return max(30, min(200, int(budget) // 10))


def _decision_lines(host, m: GroupMind, sid: str, rows, budget: int, msg_id: int):
    """群内只追加可见新行，超出上限时缩到六成。编号可以稀疏，不能按全库行号取模。

    每次都从已做撤回/遗忘过滤的行重新渲染。最新一条始终保留，预算为零时只看它。
    """
    optimize = getattr(host, "cache_active", False)
    anchor = m.history_anchor if optimize else ()
    pinned = anchor[2] if anchor[:2] == (sid, budget) else None
    capacity = history_rows(budget)
    tail, used = [], 0
    recut = False
    for row in reversed(rows):
        mid = int(row["id"])
        if mid > msg_id or (not budget and mid != msg_id):
            continue
        who = "她" if row["is_bot"] else memory.display_name(row["name"] or row["uid"])
        text = clip(memory.resolve_images(row["text"], host.stickers.display), 80)
        line = f"#{mid} {who}：{text}"
        projected = used + tokens.estimate(line + "\n" if optimize else line)
        if optimize and mid != msg_id and projected > budget:
            # 按行向上取整可能多计数十个 token，临界处按整段再核算。
            projected = tokens.estimate("\n".join([line, *(item[1] for item in tail)]))
        if mid != msg_id and (projected > budget or (optimize and len(tail) >= capacity)):
            recut = True
            break
        used = projected
        tail.append((mid, line, None if row["is_bot"] else str(row["uid"]), used))
        if not budget:
            break
        if mid == pinned and (used >= budget * 0.30 or len(tail) >= capacity * 0.30):
            break
    if not optimize:
        # 关闭缓存时保留 2.8.14 的行数和切片方式，不沿用已停用的起点。
        if len(tail) >= 12 and (recut or len(rows) >= capacity):
            for offset in range(min(8, len(tail) // 4 + 1)):
                if tail[-1-offset][0] % 6 == 0:
                    del tail[len(tail)-offset:]
                    break
    elif budget and tail and (recut or len(tail) >= capacity):
        while len(tail) > 1 and (tail[-1][3] > budget * 0.60 or len(tail) > capacity * 0.60):
            if (len(tail) <= capacity * 0.60 and tail[-1][3] - len(tail) - 3 <= budget * 0.60
                    and tokens.estimate("\n".join(item[1] for item in reversed(tail))) <= budget * 0.60):
                break
            tail.pop()
    m.history_anchor = (sid, budget, tail[-1][0]) if optimize and budget and tail else ()
    lines = [line for _, line, _, _ in reversed(tail)]
    shown = {mid: uid for mid, _, uid, _ in tail if uid is not None}
    return lines, shown


async def build(host, m: GroupMind, st: air.GroupAir, cfg: air.AirConfig, rule: air.Decision,
                *, gid: str, sid: str, msg_id: int, umo: str, now: float,
                rows: list | None = None) -> tuple[str, str, dict[int, str]]:
    """拼决策提示词。返回（系统提示，正文，本次给模型看的 消息编号 -> 发言人）。

    rows 不给就从库里取最近的消息；模拟器直接给它那段假聊天记录。"""
    budget = behavior.setting(host, "decision", "context_tokens")
    if rows is None:
        rows = await host.db.run(_recent_visible, host, sid, history_rows(budget) if budget else 1, msg_id)
    lines, shown = _decision_lines(host, m, sid, rows, budget, msg_id)

    facts = [f"一分钟内 {st.heat(now)} 条消息"]
    if st.last_bot_ts:
        facts.append(f"她上次说话是 {max(int((now - st.last_bot_ts) / 60), 0)} 分钟前")
    else:
        facts.append("她还没在这段里说过话")
    part = share(m, st, now)
    if part:
        facts.append(f"最近十分钟她的发言占 {int(part * 100)}%")
    if m.streak:
        facts.append(f"她连着 {m.streak} 次开口没人接")
    if m.episode_joins:
        facts.append(f"这段讨论她已经插过 {m.episode_joins} 次")
    if getattr(host, "_life_sleeping", False):
        facts.append("她这会儿在睡觉")
    life_state.decision_facts(host, facts)  # 只说忙闲；被叫醒的半小时里不算在睡觉

    hints: list[str] = []
    uids = sorted(set(shown.values()))
    for provider in HINTS if budget else ():
        try:
            hints.extend(await provider(host, gid, uids, now) or [])
        except Exception as e:
            logger.debug(f"[白饭] 取未完话题提示失败：{type(e).__name__}")

    name = (host.bot_names() or ("她",))[0]
    system = SYSTEM.format(name=name, brief=await _brief(host, m, gid, umo, now))
    body = ["群里最近的消息（编号 说话人：内容，「她」是她自己）：", *lines, "", "现状：" + "；".join(facts) + "。"]
    hints = hints[:4]
    m.hint_ids = {int(x.group(1)) for h in hints if (x := re.match(r"\s*#(\d+)", str(h)))}
    if hints:
        body += ["未完话题：", *hints]
    body.append(f"本地规则的看法：{rule.reason or '无'}（意愿 {rule.will:.2f}，门槛 {cfg.threshold:.1f}）。")
    body.append(f"请判断最新这条（#{msg_id}）之后她要不要开口。")
    return system, "\n".join(body), shown


def _known_topic(m: GroupMind, v: Verdict) -> Verdict:
    """模型给的话题编号不在这次列出的未完话题里：不认，FOLLOW_UP 降为普通插话。"""
    if v.topic_id and v.topic_id not in m.hint_ids:
        v.topic_id = 0
        if v.action == "FOLLOW_UP":
            v.action = "JOIN"
    return v


def _broken(host, now: float) -> bool:
    return host.__dict__.get("_decision_breaker", (0, 0.0))[1] > now


def _mark(host, ok: bool, now: float) -> None:
    """决策模型连着出错时先停一阵，免得每条消息都白等一次超时。"""
    fails = 0 if ok else host.__dict__.get("_decision_breaker", (0, 0.0))[0] + 1
    until = now + BREAK_SECONDS if fails >= BREAK_AFTER else 0.0
    if until:
        logger.warning(f"[白饭] 决策模型连续 {fails} 次没给出结论，{int(BREAK_SECONDS / 60)} 分钟内改用本地规则")
        fails = 0
    host.__dict__["_decision_breaker"] = (fails, until)


def _provider(host, how: str, gid: str, umo: str) -> str:
    if how == "main":
        try:
            return str(host.router.plan("chat", scope="group", group=gid, umo=umo).get("provider") or "")
        except Exception:
            return ""
    return behavior.setting(host, "decision", "provider_id")


def _log(host, event, v: Verdict, *, how: str, sid: str, uid: str, msg_id: int, text: str, now: float) -> None:
    """记一条决策日志。写库丢到后台，不挡回复。"""
    row = {
        "ts": now, "day": day_str(now, host.tz_hours),
        "persona": behavior.persona_key(host, getattr(event, "unified_msg_origin", None)),
        "sid": sid, "uid": uid, "msg_id": msg_id, "msg_ids": json.dumps([msg_id]),
        "excerpt": recall.TEXT if recall.recalled(host, msg_id) else clip(text.replace("\n", " "), 40),
        "mode": how, "verdict": v.action,
        "will": round(v.will, 3), "confidence": round(v.confidence, 3),
        "target": v.target_uid, "wait_s": v.wait_s, "reason": v.reason,
        "topic_id": v.topic_id, "via": v.via, "reply": "",
    }
    host.spawn(host.db.run(_log_write, host.db, row))


def _log_write(db, row: dict) -> None:
    """（线程里）写决策日志。和撤回清理（core/recall.py 的 _scrub_sync，一个事务）抢同一把库锁：
    清理先到的，库里那条正文已经换成占位，摘录也写占位；清理后到的，会把刚写的摘录换掉。
    这样撤回不会夹在「算摘录」和「写库」之间漏掉。"""
    with db.serialized():
        if row.get("msg_id") and row.get("excerpt") != recall.TEXT:
            said = db._one("SELECT text FROM messages WHERE id = ?", (int(row["msg_id"]),))
            if said is not None and said["text"] == recall.TEXT:
                row = dict(row, excerpt=recall.TEXT)
        db.decision_log_add(row)


def note_direct(host, event, *, gid: str, sid: str, uid: str, msg_id: int, text: str, now: float) -> None:
    """被直接叫到的也记一笔，面板上能看到「直接点名 → 回复」。"""
    behavior.count(host, "direct")
    v = Verdict("REPLY", "直接点名", 1.0, target_msg=msg_id, target_uid=uid)
    _log(host, event, v, how=mode(host), sid=sid, uid=uid, msg_id=msg_id, text=text, now=now)


def react(host, event, st: air.GroupAir, text: str, now: float, target: int = 0, carrier: int = 0, sid: str = "") -> bool:
    """模型说贴个表情就行。间隔和开关沿用读空气的设置。
    target 是模型挑的那条（库内编号），carrier 是眼下这条。挑的不是眼下这条时，贴到它挑的那条上；
    找不到那条的平台消息号、或者那条已经撤回，就不贴——宁可少贴一次，不能把给甲的表情贴到乙头上。"""
    if not host.cb("air", "react_enabled", True) or not host.qq.available("set_msg_emoji_like"):
        return False
    if now < st.muted_until or now - st.last_react_ts < 90:
        return False
    where = event.message_obj.message_id
    if target and carrier and target != carrier:
        where = recall.platform_mid(host, target, sid)
        row = host.db.get_message(target) if where else None
        if not where or row is None:
            return False
        text = str(row["text"] or "")  # 选哪种表情看的也是那一条说了什么
    table = host.reactions()
    pool = ["笑哭", "斜眼笑", "捂脸"] if air.is_funny(text) else ["吃瓜", "赞"]
    choices = [table[n] for n in pool if n in table] or list(table.values())
    if not choices:
        return False
    st.last_react_ts = now
    host.spawn(host.qq.react(where, random.choice(choices)))
    return True


async def decide(host, event, st: air.GroupAir, cfg: air.AirConfig, feat: air.Features,
                 rule: air.Decision, *, gid: str, sid: str, msg_id: int, now: float) -> Verdict:
    """读空气算完之后调用。返回的结论里 passthrough=True 表示照原来的路走。"""
    how = mode(host)
    m = mind(host, gid)
    uid, text = feat.uid, feat.text or ""
    base = base_reason(rule.reason)

    def done(v: Verdict, *, log: bool = True) -> Verdict:
        if v.speaks:
            behavior.count(host, "chime")
            m.expect_chime = time.time() + 180
        elif v.via == "rule":
            behavior.count(host, "filtered")
            if not recall.recalled(host, msg_id):  # 撤回了的不进面板的最近过滤列表
                m.ignored.append((now, msg_id, clip(text, 40), v.reason))
        if log and (v.speaks or v.via != "rule" or not v.passthrough):  # 本地随手过滤的不落库
            _log(host, event, v, how=how, sid=sid, uid=uid, msg_id=msg_id, text=text, now=now)
        return v

    where, v = triage(host, m, st, cfg, feat, rule, how, gid=gid, msg_id=msg_id, now=now)
    if where == "direct":  # 叫了名字、引用了她：照常回，只防机器人互相触发
        if loop_block(host, gid, uid, now):
            return done(Verdict("IGNORE", "对方是机器人，已经回过几次", rule.will))
        behavior.count(host, "direct")
        return done(v)
    if where == "ignore":
        return done(v, log=False)
    if where == "strong":
        return done(v)
    if where in ("blocked", "bot"):
        cool(st, cfg)
        return done(v, log=rule.speak)  # 规则本来就不打算开口的，拦不拦都一样，不占日志
    if where == "cache":
        cool(st, cfg)
        return done(v, log=False)

    def local(via: str, note: str = "") -> Verdict:
        """只靠本地规则下结论：规则模式，或者模型用不了的时候。连着没人接时再打个折。

        不开口时照读空气原来的路走，模型挂了也和以前一样。"""
        if rule.speak and (not m.streak or random.random() < 0.5 ** m.streak):
            return Verdict("JOIN", base, rule.will, target_msg=msg_id, target_uid=uid, via=via)
        if rule.speak:
            cool(st, cfg)
            return Verdict("IGNORE", "前几次没人接，这次先不说", rule.will, via=via)
        return Verdict("IGNORE", note or rule.reason, rule.will, via=via, passthrough=True)

    if where == "local":
        return done(local("rule"))

    if _broken(host, now):
        return done(local("fallback", "决策模型暂时用不了，按本地规则"), log=rule.speak)
    if behavior.task_over(host, SOURCE) or await host.over_budget(gid, uid):
        return done(local("fallback", "决策预算用完，按本地规则"), log=rule.speak)

    # 群里几个人连着说：等一小会儿，由最后一条带着整段去判断
    m.seq += 1
    mine = m.seq
    if not m.batch_since:
        m.batch_since = now
    window = behavior.setting(host, "decision", "merge_window")
    left = min(window, m.batch_since + window * 3 - now)
    if left > 0:
        await asyncio.sleep(left)
    if m.seq != mine:
        behavior.count(host, "merged")
        return Verdict("IGNORE", "并入后面的消息一起判断", rule.will, via="cache")
    if m.inflight:
        # 前一批还在等模型：等它判完再判这一批。期间又来了新消息，就交给更新的那条
        limit = time.time() + behavior.setting(host, "decision", "timeout") + 5
        while m.inflight and time.time() < limit and m.seq == mine:
            await asyncio.sleep(0.2)
        if m.seq != mine or m.inflight:
            behavior.count(host, "merged")
            return Verdict("IGNORE", "并入后面的消息一起判断", rule.will, via="cache")
        if _reuse_quiet(m, base, text, time.time()):
            m.batch_since = 0.0
            cool(st, cfg)
            return done(Verdict("IGNORE", "刚判断过，没有新情况", rule.will, via="cache"), log=False)
    m.batch_since = 0.0
    # 从认领这一批起就占住，直到判完：拼提示词要等数据库，不先占住的话后到的消息会趁这个空当一起去问模型。
    # 判断在途时不占「上一句还没说完」：那会让这期间来的消息在读空气那一步就被丢掉。
    # 同一个群的判断靠 inflight 排队（后来的等它判完再判），真要开口时入口还会再核对能不能插话。
    m.inflight = True
    try:
        current = time.time()
        if (host.closed or getattr(host, "restore_pending", False) or m.last_direct > now
                or st.last_bot_ts > now or not host._can_chime(st, cfg, current) or recall.recalled(host, msg_id)):
            return done(Verdict("IGNORE", "等的时候情况变了", rule.will), log=False)

        umo = str(event.unified_msg_origin or "")
        timeout = behavior.setting(host, "decision", "timeout")
        system, prompt, shown = await build(host, m, st, cfg, rule, gid=gid, sid=sid, msg_id=msg_id, umo=umo, now=current)
        behavior.count(host, "decision_calls")
        try:
            answer = await asyncio.wait_for(
                host.llm.chat(
                    SOURCE, prompt, system, umo=umo or None, provider_id=_provider(host, how, gid, umo),
                    optional=True, timeout=timeout,
                    thinking=behavior.setting(host, "decision", "thinking") or None,
                ),
                timeout + 1,
            )
        except asyncio.TimeoutError:
            answer = ""
        except Exception as e:
            logger.warning(f"[白饭] 决策模型出错：{type(e).__name__}")
            answer = ""
    finally:
        m.inflight = False

    v = parse(answer, shown, msg_id) if answer else None
    if v is not None:
        v = _known_topic(m, v)
    current = time.time()
    _mark(host, v is not None, current)
    if v is None:
        behavior.count(host, "decision_fallback")
        return done(local("fallback", "决策模型没给出结论，按本地规则"))
    m.last_verdict = (current, v.action if not v.speaks else "SPEAK", m.msg_seq)
    m.ignore_run = m.ignore_run + 1 if v.action in QUIET else 0
    if not v.speaks:
        cool(st, cfg)
    if v.label and v.label != m.episode_label:
        if m.episode_label:
            m.episode_joins = 0  # 模型认为换了话题
        m.episode_label = v.label

    if v.action == "WAIT":
        return done(await _wait(host, m, st, cfg, v, mine=mine, sid=sid, msg_id=msg_id, since=now))
    return done(v)


async def _wait(host, m: GroupMind, st: air.GroupAir, cfg: air.AirConfig, v: Verdict,
                *, mine: int, sid: str, msg_id: int, since: float) -> Verdict:
    """模型说再等等：等完还是没人接、她又确实想说，才开口。期间有新消息就交给新的判断。"""
    await asyncio.sleep(min(max(v.wait_s or 20.0, WAIT_RANGE[0]), WAIT_RANGE[1]))
    if (host.closed or getattr(host, "restore_pending", False) or m.seq != mine
            or st.last_bot_ts > since or not host._can_chime(st, cfg, time.time()) or recall.recalled(host, msg_id)):
        return Verdict("IGNORE", "等的时候情况变了", v.will, v.confidence, via="model")
    if await host.db.run(host.db.count_after, sid, msg_id) > 0:
        return Verdict("IGNORE", "已经有人接话了", v.will, v.confidence, via="model")
    if v.will < 0.4:
        return Verdict("IGNORE", v.reason or "等了一会儿，还是不说了", v.will, v.confidence, via="model")
    return Verdict("JOIN", "等了一会儿没人接", v.will, v.confidence, v.target_msg, v.target_uid, via="model")


WHERE = {
    "direct": "被叫到了，直接回", "ignore": "读空气说不用开口", "strong": "明显在跟⟨她⟩说话，直接回",
    "bot": "对方是机器人，不理", "blocked": "被防刷屏拦下", "local": "按本地规则", "cache": "沿用刚才的判断",
    "model": "拿不准，交给决策模型", "off": "决策关闭，只按读空气",
}


async def simulate(host, lines: list[dict], *, how: str | None = None, ask_model: bool = False,
                   gid: str = "", umo: str = "") -> dict:
    """行为模拟器：把一段假聊天记录按现在的设置走一遍。不落库、不计数、不发消息、不动真实的群状态。

    lines 每项：text，uid，name，gap（距上一条几秒，默认 20），at_bot（@ 了她），to_other（@ 或引用了别人），
    is_bot（这句是她自己说的）。只有 ask_model=True 且最后一条确实要问模型时才会真的调用一次决策模型（会计费）；
    umo 给了就按那个会话的线路走，不给用默认线路。"""
    how = how if how in MODES else mode(host)
    cfg = air.AirConfig.from_dict(host.resolve_config("air", gid=gid or None))
    st, m = air.GroupAir(), GroupMind()
    names = [n.lower() for n in host.bot_names()]
    t = time.time() - sum(max(float(x.get("gap", 20) or 0), 0.0) for x in lines)
    rows, steps, last_uid, final = [], [], "", None
    # 插话意愿的状态折扣（安静时段等）按此刻算，和真实入口走同一个函数
    discount = host._quiet_multiplier()
    for n, line in enumerate(lines, 1):
        t += max(float(line.get("gap", 20) or 0), 0.0)
        text = str(line.get("text") or "").strip()
        uid = str(line.get("uid") or "10001")
        name = str(line.get("name") or uid)
        if line.get("is_bot"):
            rows.append({"id": n, "is_bot": 1, "uid": "bot", "name": "我", "text": text})
            st.last_bot_ts, st.last_bot_target, st.will, st.since_bot = t, last_uid, 0.0, 0
            if last_uid:
                st.recent_targets[last_uid] = t
            st.bot_said.append((t, text))
            steps.append({"n": n, "who": "bot", "text": text, "where": "", "action": "", "reason": ""})
            continue
        rows.append({"id": n, "is_bot": 0, "uid": uid, "name": name, "text": text})
        at = bool(line.get("at_bot"))
        named = any(x and x in text.lower() for x in names)
        to_other = bool(line.get("to_other")) and not (at or named)
        st.recent.append((t, uid, text))
        st.last_by_user[uid] = t
        st.since_bot += 1
        observe(host, gid, st, uid, text, at or named, to_other, t, m=m)
        feat = air.Features(text=text, uid=uid, is_owner=bool(host.owner) and uid == host.owner,
                            named=named, reply_to_bot=at, to_other=to_other, multiplier=discount)
        rule = air.evaluate(cfg, st, feat, t)
        st.last_human_ts = t
        if how == "off":
            where, v = "off", Verdict("JOIN" if rule.speak else "IGNORE", rule.reason, rule.will)
        else:
            where, v = triage(host, m, st, cfg, feat, rule, how, gid=gid, msg_id=n, now=t)
            if where == "local":
                v = Verdict("JOIN" if rule.speak else "IGNORE", rule.reason, rule.will)
        final = {"n": n, "where": where, "rule": rule, "feat": feat, "at": t}
        if v is not None and v.speaks:
            st.will = 0.0  # 真开口的话意愿会清零；她说了什么由聊天模型决定，这里不模拟
        steps.append({"n": n, "who": name, "text": text, "where": where, "note": WHERE[where],
                      "action": v.action if v else "", "reason": v.reason if v else "",
                      "will": round(rule.will, 2)})
        last_uid = uid

    out = {"mode": how, "threshold": cfg.threshold, "steps": steps, "prompt_tokens": 0, "asked": False, "verdict": None,
           "discount": round(discount, 2)}
    if final and final["where"] == "model":
        system, prompt, shown = await build(host, m, st, cfg, final["rule"], gid=gid, sid="", msg_id=final["n"],
                                            umo=umo, now=final["at"], rows=rows)
        out["prompt_tokens"] = tokens.estimate(system) + tokens.estimate(prompt)
        if ask_model:
            timeout = behavior.setting(host, "decision", "timeout")
            answer = await host.llm.chat(SOURCE, prompt, system, umo=umo or None,
                                         provider_id=_provider(host, how, gid, umo), optional=True, timeout=timeout,
                                         thinking=behavior.setting(host, "decision", "thinking") or None)
            v = parse(answer, shown, final["n"]) if answer else None
            if v is not None:
                v = _known_topic(m, v)
            out["asked"] = True
            out["verdict"] = None if v is None else {
                "action": v.action, "reason": v.reason, "will": v.will, "confidence": v.confidence,
                "target": v.target_msg, "wait_s": v.wait_s, "topic_id": v.topic_id, "label": v.label,
            }
            if v is not None:
                steps[-1].update(action=v.action, reason=v.reason)
    return out


# ----------------------------------------------------------------------
# 遗忘：决策日志里的原话
# ----------------------------------------------------------------------

FORGOTTEN = "[已略去]"


@behavior.hook(behavior.ON_FORGET)
def forgotten(tx, mids, texts, *, subject: str = "") -> None:
    """用户让忘（/忘记、面板遗忘）的同一事务里：决策日志里说的是同一件事的摘录换成占位，复用撤回那边的
    decision_log_scrub。比对口径同聊天提示里的遗忘过滤（_visible_history）：这条消息的发言人或这个群被忘掉的
    原话，字对重合过半就算。不看开关；没有命中时什么都不写。"""
    for text in texts:
        words = bigrams(str(text or ""))
        if not words or not subject.startswith(("u:", "g:")):
            continue
        col = "uid" if subject.startswith("u:") else "sid"
        value = subject[2:] if col == "uid" else subject
        for r in tx._all(f"SELECT DISTINCT msg_id, excerpt FROM bf_decision_logs WHERE {col} = ? AND msg_id > 0 "
                         "AND excerpt NOT IN (?, ?)", (value, FORGOTTEN, recall.TEXT)):
            if len(words & bigrams(r["excerpt"])) * 2 >= len(words):
                tx.decision_log_scrub(int(r["msg_id"]), FORGOTTEN)
