"""消息撤回：对方撤回了消息，这条就不再算数（设置 context.recall_cancel，默认关）。

QQ（OneBot v11，NapCat）撤回时发 group_recall / friend_recall 通知。AstrBot 4.30.4、4.30.5 的 aiocqhttp
适配器把所有通知都转成一条空消息事件交给插件：群撤回按群消息、好友撤回按私聊，发送人是被撤回那条的作者，
raw_message 是原始通知（带 message_id、operator_id）。这里只认这两种通知。

开关打开时：
  - 收消息时把平台消息号对上库内编号，只记在进程内（两个半小时、最多 4000 条），重启就没了；
  - 交给模型之前撤回的（合并等待、晚点再回、排队里）：去掉这一条，其余照常回，只剩它的整轮不回；
  - 模型正在生成的：这一轮不回，结果在发送前最后一道拦下，不发、不记成她说过的话；
  - 库里这条的正文换成「[撤回了一条消息]」，整理记忆时跳过；只由这条消息产生的未完话题作废，
    相关的主动联系候选一起放弃；插件自己留的决策日志摘录、决策的最近过滤列表、面板临时调试里的原话一并去掉。
    已经发出去的回复不管，已经整理过的不追溯；
  - 宿主自己的会话记录不动，只在每次发给模型的副本里把撤回的那句换掉（只存指纹和位置，不存原话）；
  - 点歌、画图还没发出去的不发。画图已经付费的照常记账，也算他今天的一张。
开关关着时所有入口立刻返回，不建记录、不写库，和 2.3.2 一样。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import astrbot.api.message_components as Comp
from astrbot.api import logger

from . import behavior
from .chat.budget import _get, _replace, _role, _starts_turn, is_carried
from .chat.state import EXTRA_GROUP_WAIT, EXTRA_IDS, EXTRA_MERGE_TEXT

TEXT = "[撤回了一条消息]"  # 照 QQ 的显示
NOTICES = ("group_recall", "friend_recall")
# 平台消息号的对应关系留多久（秒）、最多几条。要盖住「晚点再回」最长 120 分钟的等待，等完还能认出撤回的
KEEP, LIMIT = 9000.0, 4000
# 撤回通知比消息先到时，先记下等消息来。命令、点歌、画图不入库，也靠它认；画一张图可能要好几分钟
EARLY_KEEP, EARLY_LIMIT = 900.0, 512
BOOK = "_recall_book"
SEEN, SEEN_MAX = "_bf_platform_mids", 800
CUTS, CUT_LIMIT = "recall_cuts:", 50  # 每个会话记最近多少处要从历史里去掉的
EXTRA_CUTS = "bf_history_cuts"


def on(host) -> bool:
    return behavior.setting(host, "context", "recall_cancel") is True


@dataclass(eq=False)
class Entry:
    key: tuple  # (平台实例, 机器人 QQ, 会话, 平台消息号)
    sid: str
    uid: str
    mid: int  # 库内编号
    ts: float  # monotonic，记下的时间
    now: float  # 入库那一轮的时间戳，群里 GroupAir.recent 用它对上
    text: str = ""  # 并进别的消息时用的那句（私聊带引用说明），交出去以后清掉
    images: tuple = ()  # 这一条自己的图片组件，交出去以后清掉
    line: str = ""  # 交出去那一刻的 text，算完它在提问里的位置就清掉
    pictured: bool = False
    recalled: bool = False


@dataclass(eq=False)
class Turn:
    """交给模型的一轮提问，存进宿主历史后长什么样。只有指纹和位置。"""

    sid: str
    mark: str
    alone: str
    mids: tuple
    spans: dict = field(default_factory=dict)  # 库内编号 → (第几段, 起, 止)，找不到就没有
    sent: bool = False  # 她的回复发出去过


class Book:
    def __init__(self):
        self.turns: dict[int, Turn] = {}  # 库内编号 → 它所在的那一轮
        self.cuts: dict[str, OrderedDict] = {}  # 会话 → {指纹: 怎么去掉}
        self.unread = True  # 库里存的那份还没并进来
        self.keys: OrderedDict = OrderedDict()
        self.mids: dict[int, Entry] = {}
        self.early: OrderedDict = OrderedDict()  # key -> (时间, 作者)

    def trim(self, now: float) -> None:
        while self.keys and (len(self.keys) > LIMIT or next(iter(self.keys.values())).ts < now - KEEP):
            _, entry = self.keys.popitem(last=False)
            self.turns.pop(entry.mid, None)
            if self.mids.get(entry.mid) is entry:
                del self.mids[entry.mid]
        while self.early and (len(self.early) > EARLY_LIMIT or next(iter(self.early.values()))[0] < now - EARLY_KEEP):
            self.early.popitem(last=False)

    def add(self, entry: Entry) -> bool:
        """记下一条。返回 True 表示它的撤回通知已经先到了。"""
        old = self.keys.pop(entry.key, None)
        if old is not None and self.mids.get(old.mid) is old:
            del self.mids[old.mid]
        self.keys[entry.key] = entry
        self.mids[entry.mid] = entry
        early = self.early.pop(entry.key, None)
        self.trim(entry.ts)
        return early is not None and early[1] == entry.uid

    def find(self, key: tuple):
        self.trim(time.monotonic())
        return self.keys.get(key)

    def remember(self, key: tuple, uid: str) -> None:
        self.trim(time.monotonic())
        self.early[key] = (time.monotonic(), uid)

    def recalled(self, mid) -> bool:
        entry = self.mids.get(mid) if type(mid) is int else None
        return entry is not None and entry.recalled


def _book(host, create: bool = True):
    book = host.__dict__.get(BOOK)
    if book is None and create:
        book = host.__dict__[BOOK] = Book()
    return book


def _key(event, sid: str, platform_mid: str) -> tuple:
    return (str(event.get_platform_id() or ""), str(event.get_self_id() or ""), sid, platform_mid)


def platform_mid(host, mid, sid: str = "") -> str:
    """库内编号对应的平台消息号。没记过、已经撤回、不是这个会话的都返回空：拿不到就别对那条消息动手。"""
    if type(mid) is not int:
        return ""
    book = _book(host, False) if on(host) else None
    entry = book.mids.get(mid) if book is not None else None
    if entry is not None:
        return "" if entry.recalled or (sid and entry.sid != sid) else str(entry.key[3])
    where, platform_mid = host.__dict__.get(SEEN, {}).get(mid, ("", ""))
    return platform_mid if platform_mid and (not sid or where == sid) else ""


def recalled(host, mid) -> bool:
    """这条（库内编号）已经被撤回了。开关关着时总是 False。"""
    if not on(host):
        return False
    book = _book(host, False)
    return book is not None and book.recalled(mid)


# ----------------------------------------------------------------------
# 收消息、收通知
# ----------------------------------------------------------------------

def note(host, event, sid: str, uid: str, mid: int, now: float, text: str | None = None) -> None:
    """消息落库后记下平台消息号，和合并时要用的那句（群里是正文，私聊带引用说明）、图片。"""
    platform_mid = str(getattr(event.message_obj, "message_id", "") or "").strip()
    if not platform_mid or type(mid) is not int:
        return
    # 库内编号 → 平台消息号，撤回开关关着也记：给某条旧消息贴表情时要靠它找到是哪一条
    seen = host.__dict__.setdefault(SEEN, {})
    seen[mid] = (sid, platform_mid)
    while len(seen) > SEEN_MAX:
        seen.pop(next(iter(seen)))
    if not on(host):
        return
    entry = Entry(_key(event, sid, platform_mid), sid, uid, mid, time.monotonic(), now)
    entry.text = str(event.get_extra(EXTRA_MERGE_TEXT) or "") if text is None else text
    entry.images = tuple(host._direct_images(event))
    if _book(host).add(entry):
        _withdraw(host, entry, "")
        host.spawn(_scrub(host, entry))


async def notice(host, event) -> bool:
    """撤回通知。开关开着、确实是撤回通知时处理掉并返回 True；其余返回 False，照原来的路走。"""
    if not on(host):
        return False
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if not isinstance(raw, dict) or raw.get("post_type") != "notice" or raw.get("notice_type") not in NOTICES:
        return False
    platform_mid = str(raw.get("message_id") or "").strip()
    gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
    if not platform_mid or not uid:
        return True
    sid = f"g:{gid}" if gid else f"p:{uid}"
    book = _book(host)
    key = _key(event, sid, platform_mid)
    entry = book.find(key)
    if entry is None:
        book.remember(key, uid)  # 找不到对应关系：什么都不做。只防消息比通知晚到
        return True
    if entry.uid != uid or entry.recalled:
        return True
    operator = str(raw.get("operator_id") or uid)
    _withdraw(host, entry, "" if operator == uid else operator)
    await _scrub(host, entry)
    return True


def _withdraw(host, entry: Entry, operator: str) -> None:
    """同步部分：标记撤回，等待窗口里只剩撤回的就提前结束等待（交出去之前会被去掉）。"""
    entry.recalled = True
    book = _book(host)
    if (turn := book.turns.get(entry.mid)) is not None:
        _cut(host, book, turn)
    if entry.sid.startswith("g:"):
        gid = entry.sid[2:]
        # 群里没叫到她的转发会暂存在会话里，撤回时只删除对应消息的摘录。
        pending = host.get_sess(entry.sid).forwards
        for item in tuple(pending):
            if item.get("mid") == entry.mid:
                pending.remove(item)
        st = host.airs.get(gid)
        if st is not None:
            for i, item in enumerate(st.recent):
                if item[0] == entry.now and item[1] == entry.uid:
                    st.recent[i] = (item[0], item[1], TEXT)  # 复读判断等不再拿它
        w = host._gwait.get((gid, entry.uid))
        live = [p for p in w.parts if not p.taken] if w is not None and not w.closed else []
        if any(p.mid == entry.mid for p in live) and all(book.recalled(p.mid) for p in live):
            w.interrupt()
        mind = host.__dict__.get("_decision_minds", {}).get(gid)  # 决策的最近过滤列表（面板看的）
        if mind is not None and any(item[1] == entry.mid for item in mind.ignored):
            kept = [item for item in mind.ignored if item[1] != entry.mid]
            mind.ignored.clear()
            mind.ignored.extend(kept)
    else:
        w = host._pwait.get(entry.uid)
        if w is not None and not w.closed and entry.mid in w.ids and all(book.recalled(i) for i in w.ids):
            w.closed = True
            w.changed.set()
    who = f"，由 {operator} 撤回" if operator else ""
    logger.info(f"[白饭] {entry.sid} 的消息 #{entry.mid} 已撤回{who}")


async def _scrub(host, entry: Entry) -> None:
    try:
        said, topics, candidates = await host.db.run(
            _scrub_sync, host.db, entry.mid, entry.sid, time.time(), behavior.ready(host))
    except Exception as exc:
        logger.warning(f"[白饭] 撤回后清理消息 #{entry.mid} 失败：{type(exc).__name__}")
        return
    _scrub_debug(host, entry.sid, said)
    if topics:
        logger.info(f"[白饭] 消息 #{entry.mid} 撤回，作废未完话题 {topics}，放弃联系候选 {candidates}")


def _scrub_sync(db, mid: int, sid: str, now: float, linked: bool) -> tuple[str, list, list]:
    """（同步，放线程里跑）正文换成占位；决策日志的摘录换成占位；只由它产生的未完话题作废，相关候选放弃。
    返回原来的正文（给面板临时调试去掉原话用，不落盘）。未完话题的事件记录只写字段名和短值，没有原话。"""
    with db.transaction():
        row = db._one("SELECT text FROM messages WHERE id = ? AND sid = ? AND is_bot = 0", (int(mid), sid))
        said = str(row["text"]) if row is not None and row["text"] != TEXT else ""
        db._exec("UPDATE messages SET text = ? WHERE id = ? AND sid = ? AND is_bot = 0", (TEXT, int(mid), sid))
        if not linked:
            return said, [], []
        from . import growth
        db.decision_log_scrub(mid, TEXT)
        growth.withdraw_correction(db, mid)
        topics = [int(r["id"]) for r in db.topic_only_from(mid)]
        for tid in topics:
            db.topic_set(tid, now, status="forgotten", close_reason="")
            db.topic_unmark(tid)
            db.topic_log(tid, "forget", actor="user", msg_id=int(mid), ts=now, detail="recall")
        candidates = db.reach_for_topics(topics)
        db.reach_forget(candidates, now)
        return said, topics, candidates


def _pieces(said: str) -> list[str]:
    """库里那一行拆成可能出现在提示词里的片段：去掉引用说明，按图片占位和空白（入库时换行可能压成了空格）切开，
    太短的不要。"""
    body = re.sub(r"^〔回「.*?」〕", "", said or "")
    out = []
    for part in re.split(r"\[img:[^\]]*\]|\[图片\]|\s+", body):
        part = part.strip()
        if len(part) >= 2:
            out.append(part)
            if len(part) > 40:
                out.append(part[:40])  # 提示词里的群聊记录可能截短了
    return sorted(set(out), key=len, reverse=True)


def _scrub_debug(host, sid: str, said: str) -> None:
    """面板「临时调试」只给一个会话留最近几轮的提示词快照，里面可能有撤回的原话：换成占位。
    面板的最近到达记录和回复记录本来就不存正文，不用动。"""
    window = getattr(getattr(host, "_traces", None), "debug", None)
    pieces = _pieces(said)
    if window is None or not pieces or getattr(window, "sid", "") != sid or not getattr(window, "items", None):
        return

    def clean(value):
        if isinstance(value, str):
            for piece in pieces:
                value = value.replace(piece, TEXT)
        return value

    for item in window.items.values():
        for name, value in list(item.items()):
            if isinstance(value, str):
                item[name] = clean(value)
            elif name == "history" and isinstance(value, list):
                for line in value:
                    if isinstance(line, dict):
                        line["text"] = clean(line.get("text"))


# ----------------------------------------------------------------------
# 交出去之前、发送之前
# ----------------------------------------------------------------------

def settle(host, event, action):
    """本轮交给模型之前调用（群聊在合并窗口取消息之前）：去掉已撤回的消息，全撤回了就不回。"""
    if not on(host):
        return action
    book = _book(host, False)
    if book is None or (action is not None and action[0] == "skip"):
        return action  # 并进了别的轮次（合并要用的留给那一轮），或者本来就不回
    if (action is not None and action[0] != "llm") or (action is None and not (
            event.is_at_or_wake_command and event.get_extra(EXTRA_IDS) and not event.is_stopped())):
        _done(book, event.get_extra(EXTRA_IDS))  # 不会交给模型的
        return action
    w = event.get_extra(EXTRA_GROUP_WAIT)
    if w is not None:
        # 群聊：_take_group 只取这几条。去掉撤回的，剩下的照常合并。
        parts = [p for p in w.parts if p.owner == w.owner and not p.taken]
        gone = {id(p) for p in parts if book.recalled(p.mid)}
        if not gone:
            return action
        w.parts[:] = [p for p in w.parts if id(p) not in gone]
        kept = [p for p in parts if id(p) not in gone]
        if not kept:
            return _cancel(host, event)
        if book.recalled(w.owner):
            _retarget(event, book.mids.get(kept[-1].mid))
        _done(book, [p.mid for p in parts])
        return action
    ids = list(event.get_extra(EXTRA_IDS) or [])
    entries = [book.mids.get(i) if type(i) is int else None for i in ids]
    kept = [entry for entry in entries if entry is None or not entry.recalled]
    if len(kept) < len(entries):
        if not kept:
            return _cancel(host, event)
        if any(entry is None for entry in kept):
            return _cancel(host, event)  # 拼不回剩下的话：宁可这轮不回，也不把撤回的话交给模型
        # 私聊合并、晚点再回并进来的：照剩下几条重拼。私聊的引用已经写成「〔回「…」〕」，图片按条保留。
        merged = "\n".join(entry.text for entry in kept if entry.text)
        event.message_str = event.message_obj.message_str = merged
        event.message_obj.message = ([Comp.Plain(text=merged)] if merged else []) + [
            img for entry in kept for img in entry.images]
        event.set_extra(EXTRA_IDS, [entry.mid for entry in kept])
        if not event.get_group_id():
            event.set_extra(EXTRA_MERGE_TEXT, merged)
        if entries[0] not in kept:
            _retarget(event, kept[-1])
        logger.info(f"[白饭] {event.unified_msg_origin} 合并的 {len(entries)} 条里撤回了 {len(entries) - len(kept)} 条，用剩下的回")
        action = ("llm", merged) if action else None
    _done(book, ids)
    return action


def _done(book, ids) -> None:
    """这一轮交出去了（或不会交出去）：合并要用的那句和图片不再留着，只留对应关系等撤回。"""
    for mid in ids or ():
        entry = book.mids.get(mid) if type(mid) is int else None
        if entry is not None:
            entry.line, entry.pictured = entry.text or entry.line, bool(entry.images) or entry.pictured
            entry.text, entry.images = "", ()


def _cancel(host, event):
    """这一轮要回的全撤回了：不回，放开轮次和本轮占着的插话位置。"""
    host.release_turn(event)
    gid = str(event.get_group_id() or "")
    if gid:
        st = host.airs.get(gid)
        if st is not None:
            st.release_pending(event)
            st.refund_chime(event)
    else:
        host._private_done(event, "对方撤回了消息")
    host._note_diag(event, "对方撤回了", code="recalled")
    logger.info(f"[白饭] {event.unified_msg_origin} 要回的消息都撤回了，这轮不回")
    return ("skip", "")


def _retarget(event, entry) -> None:
    """打头那条撤回了：引用、贴表情改对着剩下的最后一条，不去引用一条已经撤回的消息。"""
    if entry is not None:
        event.message_obj.message_id = entry.key[3]


def void(host, event) -> bool:
    """发送前最后一道：这一轮交给模型的消息里有被撤回的，结果一律不发。"""
    if not on(host):
        return False
    book = _book(host, False)
    # bf_picture_rows：这一轮附了原图的那几条消息（core/chat/pictures.py），它们被撤回也一样不发。
    given = (*(event.get_extra(EXTRA_IDS) or ()), *(event.get_extra("bf_picture_rows") or ()))
    if book is None or not any(book.recalled(i) for i in given):
        return False
    if not event.get_extra("baifan_silent_why"):
        event.set_extra("baifan_silent_why", "对方撤回了消息")
        logger.info(f"[白饭] {event.unified_msg_origin} 的消息生成回复期间被撤回，这条回复不发")
    return True


def gone(host, event) -> bool:
    """这条消息撤回了没有。命令、点歌这些没有入库的，按平台消息号认。"""
    if not on(host):
        return False
    book = _book(host, False)
    if book is None:
        return False
    if any(book.recalled(i) for i in event.get_extra(EXTRA_IDS) or ()):
        return True
    platform_mid = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "").strip()
    gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
    key = _key(event, f"g:{gid}" if gid else f"p:{uid}", platform_mid)
    entry, early = book.find(key), book.early.get(key)
    return entry is not None and entry.recalled or early is not None and early[1] == uid


# ----------------------------------------------------------------------
# 她的对话历史：只改发出去的副本
# ----------------------------------------------------------------------

def _texts(message) -> list:
    """一条消息会存进历史的文字段。现场信息只在当轮用，不算。"""
    body = _get(message, "content")
    if isinstance(body, str):
        return [body]
    # 「往后追加」的群聊记录不算他说的，而且会改动，认哪一条、数第几段都跳过它。
    return [str(_get(p, "text") or "") for p in body or ()
            if _get(p, "type") == "text" and not _get(p, "_no_save") and not is_carried(p)]


def _mark(messages, at: int) -> tuple[str, str]:
    """认一条提问：它自己的文字加上前面两条。只看自己的话，撤回「在吗」会连后来重发的「在吗」一起去掉。
    第二个只看自己，给宿主从前面截过历史、它成了开头那条时用。"""
    before = [m for m in messages[max(at - 2, 0):at] if _role(m) != "system"]
    own = "\x1e".join(_texts(messages[at]))
    words = "\x1d".join([*("\x1e".join(_texts(m)) for m in before), own])
    return tuple(hashlib.sha1(x.encode("utf-8", "replace")).hexdigest()[:20] for x in (words, own))


def given(host, event, messages) -> None:
    """这一轮要交给模型了：记下它存进历史后的样子，之后撤回才认得出是哪一条。"""
    ids = [i for i in event.get_extra(EXTRA_IDS) or () if type(i) is int]
    if not on(host) or not ids or (book := _book(host, False)) is None:
        return
    entries = [book.mids.get(i) for i in ids]
    at = next((i for i in range(len(messages) - 1, -1, -1) if _starts_turn(messages[i])), None)
    if at is None or None in entries:
        return
    turn = Turn(entries[0].sid, *_mark(messages, at), tuple(ids))
    texts, part, cursor = _texts(messages[at]), 0, 0
    for entry in entries:
        # 合并的几条按先后排在同一段里。首条的引用说明可能没写进正文
        for line in (entry.line, re.sub(r"^〔回「.*?」〕", "", entry.line)):
            spot = next(((n, pos) for n in range(part, len(texts)) if line
                         and (pos := texts[n].find(line, cursor if n == part else 0)) >= 0), None)
            if spot:
                part, cursor = spot[0], spot[1] + len(line)
                turn.spans[entry.mid] = (part, spot[1], cursor)
                break
        entry.line = ""
        book.turns[entry.mid] = turn
    if any(entry.recalled for entry in entries):
        _cut(host, book, turn)


def answered(host, event) -> None:
    """她这一轮的话已经发出去了：之后撤回，只去掉他那句，不动她的回复。"""
    book = _book(host, False)
    turn = book and next((t for i in event.get_extra(EXTRA_IDS) or () if (t := book.turns.get(i))), None)
    if turn and not turn.sent:
        turn.sent = True
        if any(book.recalled(i) for i in turn.mids):
            _cut(host, book, turn)


def _cut(host, book, turn: Turn) -> None:
    lost = [i for i in turn.mids if book.recalled(i)]
    whole = len(lost) == len(turn.mids) or any(i not in turn.spans for i in lost)
    row = dict(alone=turn.alone, spans=[] if whole else sorted(turn.spans[i] for i in lost),
               # 没发出去的回复里可能照着原话说，连同这一轮一起去掉
               drop=len(lost) == len(turn.mids) and not turn.sent,
               images=not whole and any(book.mids[i].pictured for i in lost))
    rows = book.cuts.setdefault(turn.sid, OrderedDict())
    rows[turn.mark] = row
    while len(rows) > CUT_LIMIT:
        rows.popitem(last=False)
    host.spawn(_save_cuts(host, book, turn.sid))


async def _load_cuts(host, book) -> None:
    if not book.unread:
        return
    try:
        saved = await host.db.run(host.db.kv_prefix, CUTS)
        found = {k[len(CUTS):]: OrderedDict(json.loads(v)) for k, v in saved.items()}
    except Exception as exc:
        logger.debug("[白饭] 撤回记录未读取。类型 %s", type(exc).__name__)
        found = {}
    for sid, rows in book.cuts.items():
        found.setdefault(sid, OrderedDict()).update(rows)
    book.cuts, book.unread = found, False


async def _save_cuts(host, book, sid: str) -> None:
    await _load_cuts(host, book)
    await host.db.run(host.db.kv_set, CUTS + sid, json.dumps(list(book.cuts[sid].items())))


async def cuts(host, sid: str):
    """这个会话的历史里有哪些要去掉。没有就是 None，历史一个字都不动。"""
    if not on(host):
        return None
    book = _book(host)
    await _load_cuts(host, book)
    return book.cuts.get(sid)


def strip(messages, rows):
    """把撤回的话从历史副本里去掉。没有要去掉的，原样返回同一个对象。"""
    if not rows:
        return messages
    out, changed, i = [], False, 0
    head = next((n for n, m in enumerate(messages) if _role(m) != "system"), 0)
    while i < len(messages):
        message = messages[i]
        row = None
        if _starts_turn(message):
            mark, alone = _mark(messages, i)
            row = rows.get(mark) or (next((r for r in rows.values() if r["alone"] == alone), None) if i == head else None)
        i += 1
        if row is None:
            out.append(message)
            continue
        changed = True
        if row["drop"]:
            while i < len(messages) and not _starts_turn(messages[i]):
                i += 1
            continue
        body = _get(message, "content")
        if not row["spans"]:
            body = TEXT
        elif isinstance(body, str):
            body = _blank(body, row["spans"], 0)
        else:
            parts, n = [], 0
            for part in body:
                if _get(part, "type") == "text" and not is_carried(part):
                    text = _get(part, "text")
                    if (new := _blank(text, row["spans"], n)) != text:
                        part = _replace(part, "text", new)
                    n += 1
                elif row["images"] and _get(part, "type") == "image_url":
                    continue
                parts.append(part)
            body = parts
        out.append(_replace(message, "content", body))
    return out if changed else messages


def _blank(text, spans, n: int) -> str:
    for part, start, end in reversed(spans):
        if part == n:
            text = text[:start] + TEXT + text[end:]
    return text


def page_changed(host, sid: str, visible_ids: set[int]) -> bool:
    """在提交整理结果的事务内，只复核本页原本可见的人话。通知刚到、清理还在等库锁时以内存标记为准。"""
    if not visible_ids:
        return False
    rows = host.db._all("SELECT id FROM messages WHERE sid=? AND id BETWEEN ? AND ? AND is_bot=0 AND text!=?",
                        (sid, min(visible_ids), max(visible_ids), TEXT))
    return not visible_ids.issubset(r["id"] for r in rows) or page_recalled(host, visible_ids)


def page_recalled(host, visible_ids: set[int]) -> bool:
    book = _book(host, False)
    return bool(book and any(book.recalled(mid) for mid in visible_ids))


def redact(host, rows):
    """整理记忆时，撤回占位和已遗忘的一样当作已略去：不给模型看，也不算可整理的发言。"""
    if not rows or not on(host):
        return rows
    return [dict(r, text="[已略去]") if not r["is_bot"] and r["text"] == TEXT else r for r in rows]
