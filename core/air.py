"""读空气：决定没被 @ 的时候要不要开口。

核心是一个"想说话的意愿值"：
  - 每条群消息按内容给意愿加一点（提到关键词、接着它的话聊、沾群里的梗……）
  - 意愿随时间慢慢回落，说完话清零
  - 攒过门槛才开口
这样不会连着几条都抽中刷屏，也不会群里聊了半天它一直不吭声。

全部是本地规则，判断本身不花钱。
"""

from __future__ import annotations

import random
import re
import time
from collections import deque
from dataclasses import dataclass, field

FILLER = re.compile(
    r"^(?:[哈呵嘿嘻hH草6?？!！。.…~～嗯哦噢啊额呃行]|好的?|ok|OK|"
    r"确实|笑死(?:我了)?|绷不住了?|蚌埠住了|乐|典|急了|\[表情[^\]]*\]|\[图片\]|\s)+$"
)
FUNNY = re.compile(r"哈哈|笑死|绷不住|蚌埠住|乐死|逆天|离谱|太草|xswl|666|笑不活|麻了")
QUESTION = re.compile(r"[?？]\s*$|吗\s*$|呢\s*$|怎么|为什么|为啥|有没有|谁[有知会能]|哪[里个儿]|啥")


def is_filler(text: str) -> bool:
    """"哈哈哈""6""？"这类接不了话的水词。"""
    return bool(text and len(text) <= 512 and FILLER.fullmatch(text))


def is_funny(text: str) -> bool:
    return bool(FUNNY.search(text or ""))


def is_question(text: str) -> bool:
    text = (text or "").strip()
    return len(text) >= 4 and bool(QUESTION.search(text))


@dataclass
class AirConfig:
    enabled: bool = True
    talkativeness: float = 1.0  # 话痨程度，所有加分乘这个数
    cooldown: int = 25  # 说完一句至少歇几秒
    max_per_hour: int = 15
    followup_window: int = 120  # 它回了某人之后，多久内算"还在跟它聊"
    keywords: tuple[str, ...] = ()
    owner_bonus: float = 0.15
    min_len: int = 2
    threshold: float = 1.0
    half_life: float = 150.0  # 意愿每过这么多秒减半
    heat_lo: int = 5  # 一分钟内超过这么多条算"热闹"
    heat_hi: int = 15  # 超过这么多条算"刷屏"
    cold_hours: float = 3.0  # 安静这么久之后的第一句话，算冷场破冰

    @classmethod
    def from_dict(cls, d: dict | None) -> "AirConfig":
        d = d or {}
        cfg = cls()

        def num(key, cast):
            try:
                setattr(cfg, key, cast(d.get(key, getattr(cfg, key))))
            except (TypeError, ValueError):
                pass

        cfg.enabled = bool(d.get("enabled", True))
        for key in ("talkativeness", "owner_bonus", "cold_hours"):
            num(key, float)
        for key in ("cooldown", "max_per_hour", "followup_window", "min_len"):
            num(key, int)
        cfg.keywords = tuple(
            str(k).strip() for k in (d.get("keywords") or []) if str(k).strip()
        )
        cfg.talkativeness = max(0.0, min(cfg.talkativeness, 5.0))
        return cfg


@dataclass
class GroupAir:
    will: float = 0.0
    will_ts: float = 0.0
    last_bot_ts: float = 0.0  # 它上次在这个群说话的时间
    last_bot_target: str = ""  # 它上次是在回谁
    # 它最近回过的每个人和时间（uid -> 时间）。两个人同时跟它聊时各记各的：
    # 回完 B 之后，A 没 @ 接着说的话还算在跟它说，不会被 B 顶掉
    recent_targets: dict = field(default_factory=dict)
    last_human_ts: float = 0.0
    recent: deque = field(default_factory=lambda: deque(maxlen=80))  # (时间, uid, 文本)
    last_by_user: dict = field(default_factory=dict)  # uid -> 最后发言时间
    follows: deque = field(default_factory=lambda: deque(maxlen=200))
    chimes: deque = field(default_factory=lambda: deque(maxlen=200))
    muted_until: float = 0.0
    active_speaker: tuple = ()  # 已取得轮次的发言者、会话来源、开始时间和占位编号
    pending_uid: str = ""
    _pending_seq: int = 0
    _pending: dict[int, tuple[str, float]] = field(default_factory=dict, repr=False)
    pending_until: float = 0.0  # 已经决定开口、正在等模型，别再叠一次
    waiting_question: bool = False
    last_react_ts: float = 0.0
    repeated: str = ""  # 已经跟过的复读内容，别反复跟
    pokes: dict = field(default_factory=dict)  # uid -> 最近戳它的时间
    since_bot: int = 0  # 它上次说话之后，群友又说了几条
    bot_said: deque = field(default_factory=lambda: deque(maxlen=8))  # 它最近说过的话

    def decay(self, now: float, half_life: float) -> None:
        if self.will_ts and half_life > 0:
            self.will *= 0.5 ** (max(now - self.will_ts, 0) / half_life)
        self.will_ts = now

    def heat(self, now: float, window: float = 60.0) -> int:
        return sum(1 for item in self.recent if item[0] >= now - window)

    def can_follow(self, now: float, maximum: int) -> bool:
        if maximum <= 0:
            return True
        return (self.hourly_chimes(now) < maximum
                and sum(t >= now - 3600 for t in self.follows) < max(1, maximum * 2 // 3))

    def reserve_chime(self, event, now: float, maximum: int, *, follow=False) -> None:
        # 与本轮绑定，合并升级为点名、撤回或取消时只退回自己的名额。
        event.set_extra("bf_chime_reservation", (now, follow))
        for key in ("chimes", "follows") if follow else ("chimes",):
            history = getattr(self, key)
            if history.maxlen is not None and maximum > history.maxlen:
                history = deque(history, maxlen=maximum)
                setattr(self, key, history)
            history.append(now)

    def refund_chime(self, event) -> None:
        reservation = event.get_extra("bf_chime_reservation")
        if reservation is None:
            return
        stamp, follow = reservation
        event.set_extra("bf_chime_reservation", None)
        for history in (self.chimes, self.follows) if follow else (self.chimes,):
            try:
                history.remove(stamp)
            except ValueError:
                pass  # 已从最近记录中淘汰

    def hold_pending(self, event, until: float) -> None:
        # 回执和撤回可能乱序，甚至两条消息得到完全相同的时间戳。不要拿时间当唯一标识。
        now = time.time()
        # 只有正在生成的轮次可能在新排队项撤销后继续持有占位。不能恢复已被
        # 接管、未真正进入模型的旧消息，也不保留整份事件。
        active = self.active_speaker[3] if self.active_speaker else None
        self._pending = {k: v for k, v in self._pending.items()
                         if k == active and v[1] > now and self.pending_until > now}
        self._pending_seq += 1
        self.pending_uid = str(event.get_sender_id() or "")
        self.pending_until = until
        self._pending[self._pending_seq] = (self.pending_uid, until)
        event.set_extra("baifan_pending", until)
        event.set_extra("bf_pending_seq", self._pending_seq)

    def release_pending(self, event) -> None:
        number = event.get_extra("bf_pending_seq")
        if number not in self._pending:
            return
        current = next(reversed(self._pending))
        _, deadline = self._pending.pop(number)
        if number != current or self.pending_until != deadline:
            return
        now = time.time()
        while self._pending:
            last = next(reversed(self._pending))
            uid, until = self._pending[last]
            if until > now:
                self.pending_uid, self.pending_until = uid, until
                return
            self._pending.pop(last)
        self.pending_uid, self.pending_until = "", 0.0

    def hourly_chimes(self, now: float) -> int:
        return sum(1 for t in self.chimes if t >= now - 3600)


@dataclass
class Features:
    """一条消息里和"要不要接话"有关的特征，由主程序填好。"""

    text: str
    uid: str
    is_owner: bool = False
    named: bool = False  # 提到了它的名字
    reply_to_bot: bool = False  # 引用了它的消息
    to_other: bool = False  # @ 或引用的是别人：人家俩在聊
    familiar: bool = False  # 平时常跟它聊
    meme_score: float = 0.0  # 和群里的梗沾边的程度 0~1
    multiplier: float = 1.0  # 状态打折，比如它挂着"睡觉中"


@dataclass
class Decision:
    speak: bool
    reason: str
    will: float = 0.0


def evaluate(
    cfg: AirConfig,
    st: GroupAir,
    f: Features,
    now: float | None = None,
    rng: random.Random | None = None,
) -> Decision:
    """看完这条消息后，决定要不要开口。会更新 st 里的意愿值。"""
    now = now or time.time()
    rng = rng or random
    text = (f.text or "").strip()
    gap = now - st.last_human_ts if st.last_human_ts else 0.0
    st.decay(now, cfg.half_life)

    # 主动插话限额不应吞点名或引用，显式闭嘴仍然有效。
    if now >= st.muted_until and (f.named or f.reply_to_bot) and not f.to_other:
        return Decision(True, "引用了我的话" if f.reply_to_bot else "有人提到我", st.will)
    if not cfg.enabled:
        return Decision(False, "插话已关闭", st.will)
    if now < st.muted_until:
        return Decision(False, "被闭嘴了", st.will)
    if st.pending_until > now:
        return Decision(False, "上一句还没说完", st.will)

    if cfg.max_per_hour > 0 and st.hourly_chimes(now) >= cfg.max_per_hour:
        return Decision(False, "这小时说够了", st.will)

    heat = st.heat(now)
    flood = heat >= cfg.heat_hi
    cooldown = cfg.cooldown * (2 if flood else 1)


    # 人家俩在对话：不插嘴，还把意愿压一压
    if f.to_other:
        st.will *= 0.7
        return Decision(False, "别人在互相聊", st.will)

    if len(text) < cfg.min_len:
        return Decision(False, "消息太短", st.will)

    gain, reason = 0.06, "随缘"
    filler = is_filler(text)
    just_spoke = bool(st.last_bot_ts) and now - st.last_bot_ts <= 30
    is_followup = (
        st.last_bot_target == f.uid
        and bool(st.last_bot_ts)
        and now - st.last_bot_ts <= cfg.followup_window
    ) or now - st.recent_targets.get(f.uid, 0.0) <= cfg.followup_window
    # 它刚说完话，紧接着的一两句里带"你"：多半是冲它说的，哪怕没 @ 也没叫名字
    addressed = just_spoke and st.since_bot <= 2 and "你" in text and not filler
    if filler:
        gain = 0.02  # 水词接不了话
    else:
        lowered = text.lower()
        if any(k.lower() in lowered for k in cfg.keywords):
            gain += 0.5
            reason = "聊到感兴趣的"
        if is_followup:
            gain += 0.6
            reason = "接着刚才的话聊"
        if addressed:
            gain += 1.0
            reason = "像是在跟我说话"
        elif just_spoke and not is_followup:
            gain += 0.3  # 它刚说完，下一句有不小的可能是在接它的话
            if reason == "随缘":
                reason = "可能在接我的话"
        if f.meme_score > 0.25:
            gain += 0.25 * min(f.meme_score, 1.0) + 0.1
            if reason == "随缘":
                reason = "沾到群里的梗"
        if cfg.cold_hours > 0 and gap >= cfg.cold_hours * 3600:
            gain += 0.5
            reason = "冷场了来暖暖场"
        if f.familiar:
            gain += 0.1
        if f.is_owner:
            gain += cfg.owner_bonus
        if cfg.heat_lo <= heat < cfg.heat_hi:
            gain += 0.08  # 聊得正热闹，更想凑进去
            if reason == "随缘":
                reason = "群里正热闹"

    if flood:
        gain *= 0.3  # 刷屏的时候等它回完话题早过去了
    gain *= cfg.talkativeness * max(f.multiplier, 0.0)
    st.will = min(st.will + gain, 2.0)

    # 冷却是为了不抢话；但对方正在跟它一来一回时不该卡住
    if now - st.last_bot_ts < cooldown and not (addressed or is_followup):
        return Decision(False, "刚说完，歇一会儿", st.will)
    if filler:
        return Decision(False, "水词不接", st.will)

    # 加一点随机，免得每次都卡在同一个点上开口
    if st.will + rng.uniform(-0.12, 0.12) >= cfg.threshold:
        return Decision(True, reason, st.will)
    return Decision(False, f"{reason}，还没攒够", st.will)


def find_repeat(st: GroupAir, self_id: str, max_len: int = 60) -> str:
    """群里是不是正在复读：最近 3 条来自 3 个不同的人、内容一模一样。"""
    items = [it for it in st.recent if it[1] != self_id][-3:]
    if len(items) < 3:
        return ""
    texts = {it[2] for it in items}
    users = {it[1] for it in items}
    if len(texts) != 1 or len(users) != 3:
        return ""
    text = items[-1][2]
    if not text or len(text) > max_len or "[img:" in text or text == st.repeated:
        return ""
    # 大家复读的是它自己刚说的话：那是在学它说话，它不该跟着复读自己
    for _ts, said in st.bot_said:
        if text == said or (len(text) >= 4 and (text in said or said in text)):
            st.repeated = text
            return ""
    return text
