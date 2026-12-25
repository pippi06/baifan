"""事件标记和会话数据结构。每个请求、等待窗口和会话分别持有自己的状态。"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field


EXTRA_MERGE_TEXT = "baifan_merge_text"  # 这条私聊并进别的消息一起回时用的文字（带着引用的是哪句）
EXTRA_PRIVATE_DONE = "baifan_private_done"  # 这条私聊有了着落：回了、并进别的消息了、或者决定不回
EXTRA_IDS = "baifan_msg_ids"  # 这次请求对应的那几条消息在库里的编号
EXTRA_GROUP_INPUT = "baifan_group_input"  # 本条在群聊等待窗口里的归属和消费状态
EXTRA_GROUP_WAIT = "baifan_group_wait"  # 仅在群消息等待和排队期间持有
EXTRA_CHIME = "baifan_chime"  # 这是一次主动插话（值是原因）
# 这两种原因其实是被叫到了（没 @ 但叫了名字、引用了她的话），不算她自己插话
DIRECT_REASONS = ("引用了我的话", "有人提到我")


FOLLOW_REASON = "接着刚才的话聊"  # 她刚回过这个人，对方没 @ 又接着说


async def acquire_queued(lock, timeout):
    # 先登记再让出事件循环，巡检不能在 wait_for 调度期间换掉这把锁。
    lock.baifan_waiting = getattr(lock, "baifan_waiting", 0) + 1
    try:
        await asyncio.wait_for(lock.acquire(), timeout)
    finally:
        lock.baifan_waiting -= 1


def is_chime(event) -> bool:
    """这次是不是她自己主动插的话（没人叫她）。"""
    reason = event.get_extra(EXTRA_CHIME)
    return bool(reason) and reason not in DIRECT_REASONS


EXTRA_TOOL_STEP = "baifan_tool_step"  # 工具执行中的中间结果不结束对话轮次
EXTRA_PASS = "baifan_pass"  # 模型选择不说话
EXTRA_STICKER = "baifan_sticker"  # 要附带的表情包文件路径
EXTRA_REACT = "baifan_react"  # 要贴的小表情编号
EXTRA_VOICE = "baifan_voice"  # 这句要用语音说
EXTRA_POKED = "baifan_poked"  # 这次是因为被戳了
EXTRA_POKE_BACK = "baifan_poke_back"  # 回复时顺手戳对方一下
EXTRA_BOT_MSG = "baifan_bot_msg"  # 它这次说的话在库里的编号
EXTRA_QUOTE_TS = "baifan_quote_ts"  # 对方引用了它的某条消息，那条消息的发送时间
EXTRA_TURN = "baifan_turn"  # 这次回复占着这个会话的"轮次"：她一次只写一条，写完发完才轮到下一条
EXTRA_GATE = "baifan_gate"  # 这次回复占着本群的发送顺序，发完要放开


@dataclass
class Sess:
    """一个会话（一个群或一个私聊）的整理进度。"""

    pending: int = -1  # 还没整理进记忆的消息数，-1 表示还没从库里读
    last_msg_ts: float = 0.0
    last_summary_ts: float = 0.0
    summarizing: bool = False
    since_sticker: int = 99  # 距离上次发表情包隔了几条回复
    since_voice: int = 99  # 距离上次发语音隔了几条回复
    last_sticker_id: int = 0  # 它在这个会话里发的上一张表情包，方便一句话删掉
    forwards: deque = field(default_factory=lambda: deque(maxlen=3))  # 群里未唤醒的转发
    umo: str = ""
    # 只记已确认回复的库内编号和会话归属。取原文时仍要过遗忘过滤。
    last_private_reply: tuple[int, tuple, bool] | None = None
    group_retry: tuple[int, float] = (-1, 0.0)  # 查询群名失败时记录连接代次和下次重试时间
    outreach_pending: asyncio.Event | None = None  # 正在投递主动问候，等待回执与落库
    private_prepare: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


@dataclass
class PrivateWait:
    """私聊里对方连着发消息：第一条等着，后面几条并进来，一起回一次。"""

    texts: list
    ids: list
    start: float
    last: float
    closed: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    advanced: asyncio.Event = field(default_factory=asyncio.Event)
    origin: str = ""
    images: list = field(default_factory=list, repr=False)  # 只存后续消息的图片组件


@dataclass
class GroupInput:
    mid: int
    owner: int  # 所属轮次的首条消息编号
    text: str
    rank: int  # 0 普通，1 点名或引用，2 @ 或框架唤醒
    taken: bool = False
    images: tuple = field(default=(), repr=False)


@dataclass
class GroupWait:
    """同群同人的一轮输入。只接收显式交给这一轮的事件，不按时间扫聊天记录。"""

    owner: int
    parts: list[GroupInput] = field(default_factory=list)
    last: float = 0.0
    closed: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    origin: str = ""
    accepting_images: bool = False

    def add(self, part: GroupInput):
        # 只保留输入，不在排队期间持有整份 QQ 事件。
        part.owner = self.owner
        self.parts.append(part)
        self.last = time.monotonic()
        self.changed.set()

    def interrupt(self):
        self.closed = True
        self.changed.set()


@dataclass
class Parsed:
    """把一条群消息拆开后的结果。"""

    text: str  # 纯文字
    outline: str  # 存库用的一行（图片是占位符）
    at_bot: bool = False
    at_targets: list = None  # [(uid, 名字)]，不含机器人
    reply_uid: str = ""
    reply_is_bot: bool = False
    images: list = None  # [(key, url, 是否表情包)]
    poke_target: str = ""  # 这是一次戳一戳，被戳的人的 QQ 号
    reply_time: float = 0.0  # 被引用的那条消息的发送时间
    forward_ids: list = None  # 这条消息是转发的聊天记录：它们的编号
    reply_text: str = ""  # 被引用的那条消息的开头几个字
