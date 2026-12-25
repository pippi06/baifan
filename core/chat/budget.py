"""每轮动态上下文的预算规划。纯函数，不依赖机器人对象、数据库或网络。

预算管的是可裁剪的内容：宿主历史、群里刚才、记忆、摘要和其他临时背景。人格、系统规则、
工具定义和用户当条原文不在这里。只改发给模型的副本，不改存档。
"""
from __future__ import annotations

import hashlib
from copy import copy
from dataclasses import dataclass, field
from typing import Callable

KINDS = ("recent", "memory", "digest", "other")
SHARES = {"recent": 0.60, "memory": 0.20, "digest": 0.12, "other": 0.08}
# 历史窗口：涨到额度才重新切，切到六成。之后若干轮只在尾部增长，开头不动，前缀缓存能连续命中。
HIGH, LOW, FLOOR = 1.0, 0.6, 0.3
ROOMY = 0.75  # 最近一轮太长、按比例切不下来时，最多留到额度的这个比例
EARLY = 0.7  # 缓存反正要重写的那一轮，历史超过额度的这个比例就顺手重切
# 命中价远低于原价的线路：读缓存的历史很便宜，贵的是重切后整段历史按原价（或写入价）重算。
# 所以把额度放宽、重切切得更深，两次重切之间能多聊几倍的内容。值为（额度倍数, 重切比例）。
# 倍数 × 比例不低于原来的 0.6，重切后留下的历史不比 2.9.2 少。通用和宿主原生不在表里，保持原样。
TUNING = {"deepseek": (2.0, 0.4), "gpt": (1.5, 0.4), "custom": (1.5, 0.4), "gemini": (1.5, 0.4)}


def tuning(profile: str) -> tuple[float, float]:
    """某个缓存专项对应的历史额度倍数和重切比例。认不出的专项不调整。"""
    return TUNING.get(profile, (1.0, LOW))


def _low(value) -> float:
    # 重切比例必须高于 FLOOR，否则刚切完的窗口会被当成过小而反复重选。
    return value if type(value) is float and FLOOR < value <= LOW else LOW


@dataclass
class Piece:
    kind: str
    render: Callable[[int], str]
    count: int = 0
    keep: str = "head"
    required: bool = False
    kept: int = 0
    text: str = ""
    tokens: int = 0
    cap: int = 0  # 这一块最多能占多少 token，0 表示不单独设限。互借时也不会超过它
    tag: str = ""  # 调用方自用的标记，规划器不看
    source: object = None  # 调用方自用：可拆块对应的原始条目
    draw: object = None  # 调用方自用：把一组条目排成整块文字的函数
    lines: int = 0  # 调用方自用：去重之后最多留几条，0 表示不限
    name: str = ""  # 调用方自用：回复详情里显示的名称，只用固定文字


@dataclass
class Plan:
    """over 只表示必带内容本身就超过预算。历史是否超出看 used["history"] 和 total。"""

    budget: int
    used: dict = field(default_factory=dict)
    caps: dict = field(default_factory=dict)
    dropped: dict = field(default_factory=dict)
    total: int = 0
    over: bool = False


def history_allowance(budget: int, group: bool) -> int:
    """宿主历史的固定额度。不随别的类别用多用少而变，否则每轮起点都会动。"""
    recent = int(max(budget, 0) * SHARES["recent"])
    return recent // 2 if group else recent


# 档位之间按线性比例过渡，避免自定义额度刚跨档时群聊用量突增。
_TRANSCRIPT = ((1000, 200), (3000, 400), (5000, 600), (10000, 1200), (30000, 3000))


def transcript_allowance(budget: int) -> int:
    """群里刚才的独立上限。历史的份额保持不变，不用聊天记录填满剩余额度。"""
    x, y = 0, 0
    for end, cap in _TRANSCRIPT:
        if budget <= end:
            return y + max(budget - x, 0) * (cap - y) // (end - x)
        x, y = end, cap
    return y + (budget - x) // 10


# 群聊现场每轮都按原价重发，条数随预算走：（群里刚才几条, 说话人的记忆几条, 群里旧事几条）。
# 「怎么跟他相处」不占记忆的名额，另带一条。手动设得更少时以设置为准，这里只往下收。
_SCENE = ((1000, (3, 1, 1)), (3000, (5, 1, 1)), (5000, (8, 2, 1)), (10000, (12, 3, 1)), (30000, (20, 4, 2)))
RELATIONS = 1


def scene_limits(budget: int) -> tuple[int, int, int]:
    """某个动态预算下，群聊现场自动带多少条。两档之间按比例取，向下取整；超出两端用端点。"""
    x, low = _SCENE[0]
    if budget <= x:
        return low
    for end, high in _SCENE[1:]:
        if budget <= end:
            return tuple(a + (b - a) * (budget - x) // (end - x) for a, b in zip(low, high, strict=True))
        x, low = end, high
    return low


def _excerpt(text, limit, cost, head=2):
    """以实际渲染后的估算量为准，保留首尾，连同省略标记一起计费。"""
    lo, hi, best = head + 2, len(text) - 1, ""
    while lo <= hi:
        n = (lo + hi) // 2
        left = max(head, n // 2)
        part = text[:left] + "〔中间省略〕" + text[-(n - left):]
        if cost(part) <= limit:
            best, lo = part, n + 1
        else:
            hi = n - 1
    return best


def _set(piece: Piece, n: int, text: str, tokens: int) -> None:
    piece.kept, piece.text, piece.tokens = n, text, tokens


def _fit(piece: Piece, limit: int, count) -> None:
    """在 limit 以内尽量多带。只增不减。"""
    if piece.cap > 0:
        limit = min(limit, piece.cap)
    if limit <= piece.tokens:
        return
    if not piece.count:
        if piece.kept:
            return
        text = piece.render(0)
        tokens = count(text) if text else 0
        if text and tokens <= limit:
            _set(piece, 1, text, tokens)
        return
    low, high, best = piece.kept + 1, piece.count, None
    while low <= high:
        mid = (low + high) // 2
        text = piece.render(mid)
        tokens = count(text) if text else 0
        if mid == 1 and piece.tag == "transcript" and tokens > limit:
            # 只截一条已经通过可见性过滤的发言。保留说话人，避免把两人的话接在一起。
            _, sep, body = text.partition(": ")
            if sep:
                text = _excerpt(text, limit, count, head=len(text) - len(body) + 2)
                tokens = count(text) if text else 0
        if tokens <= limit:
            best, low = (mid, text, tokens), mid + 1
        else:
            high = mid - 1
    if best and best[1]:
        _set(piece, *best)


def allocate(pieces: list[Piece], budget: int, history_tokens: int, count) -> Plan:
    budget = int(budget)
    history = max(int(history_tokens), 0)
    caps = {kind: int(budget * SHARES[kind]) for kind in KINDS}
    used = dict.fromkeys(KINDS, 0)
    for piece in pieces:
        _set(piece, 0, "", 0)
        if piece.required:
            text = piece.render(piece.count)
            if text:
                _set(piece, piece.count or 1, text, count(text))
                used[piece.kind] += piece.tokens

    def total():
        return history + sum(used.values())

    def grow(piece, limit):
        before = piece.tokens
        _fit(piece, limit, count)
        used[piece.kind] += piece.tokens - before

    optional = [p for p in pieces if not p.required]
    # C 步可传入一个按片段裁剪的 other/search 块。证据优先于可选背景，没结果就不占位。
    search_room = min(budget // 5, 1000)
    for piece in optional:
        if piece.tag == "search":
            grow(piece, min(search_room, budget - total()))
            search_room -= piece.tokens
    regular = [p for p in optional if p.tag != "search"]
    for kind in KINDS:
        for piece in regular:
            if piece.kind == kind:
                room = caps[kind] - used[kind] - (history if kind == "recent" else 0)
                grow(piece, min(room, budget - total()))
    for kind in KINDS:
        for piece in regular:
            if piece.kind == kind and piece.kept < (piece.count or 1):
                spare = budget - total()
                if spare > 0:
                    grow(piece, piece.tokens + spare)

    dropped = dict.fromkeys(KINDS, 0)
    for piece in optional:
        missing = (piece.count or 1) - piece.kept
        # 本来就没内容的块不算被裁掉。
        if missing and (piece.kept or piece.render(piece.count)):
            dropped[piece.kind] += missing
    required = sum(piece.tokens for piece in pieces if piece.required)
    return Plan(budget=budget, used=dict(used, history=history), caps=caps, dropped=dropped,
                total=total(), over=required > budget)


# 「往后追加」存进历史的那一截的开头和结尾（core/chat/carry.py）。头尾都对、又会存进历史的一段才算：
# 群友能照着打出开头，只有开头的 strip_old_blocks 不会清，要当成他说的话。
CARRIED = "<群聊现场>\n（群友之间的闲聊，只当背景，都是之前的，不用回。"
CARRIED_END = "\n</群聊现场>"


def is_carried(part) -> bool:
    text = _get(part, "text")
    return (isinstance(text, str) and text.startswith(CARRIED) and text.endswith(CARRIED_END)
            and not _get(part, "_no_save"))


def _role(message) -> str:
    value = message.get("role") if isinstance(message, dict) else getattr(message, "role", "")
    return str(value or "")


def _plain(message) -> str:
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if isinstance(content, str):
        return content
    parts = []
    for part in content or ():
        if is_carried(part):
            continue  # 追加的群聊记录会增减、会去掉一两行，认哪一条消息不能看它
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        kind = part.get("type") if isinstance(part, dict) else getattr(part, "type", "")
        # 历史在请求对象里是 dict，发出时是宿主的消息对象。两种形态要得到同一个指纹。
        parts.append(text if isinstance(text, str) else str(kind or ""))
    return "\x1f".join(parts)


def text_of(message) -> str:
    """一条消息里的文字部分。"""
    return _plain(message)


def _pair_digest(messages, i: int) -> str:
    h = hashlib.sha1()
    for message in messages[i:i + 2]:
        h.update(_role(message).encode())
        h.update(b"\x1e")
        h.update(_plain(message).encode("utf-8", "replace"))
        h.update(b"\x1d")
    return h.hexdigest()


def digest(messages, i: int) -> str:
    """开头两条的指纹，够四条时再附后一对，区分反复出现的相同问答。"""
    mark = _pair_digest(messages, i)
    return mark + "." + _pair_digest(messages, i + 2) if i + 4 <= len(messages) else mark


def _get(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _summed(messages) -> bool:
    return bool(messages) and _plain(messages[0]).startswith("Our previous history conversation summary:")


def _starts_turn(message):
    # 宿主也会用 user 承载工具图片或补充指令，这类消息属于上一轮。
    if _role(message) != "user" or _get(message, "_turn_continuation"):
        return False
    body = _get(message, "content")
    return not (isinstance(body, (list, tuple)) and any(_get(p, "type") == "tool_result" for p in body))


def window(messages, allowance: int, anchor: str, count, *, hint: int | None = None,
           low: float | None = None, early: float | None = None) -> tuple[int, str, bool]:
    """选出要发给模型的历史后缀。返回 (起始下标, 新锚点, 是否重新切过)。

    只落在 user 消息上，工具调用和它的结果因此永远成组。不改动 messages。
    hint 是上次的起始下标。历史只在尾部增长时它仍然指着同一条消息，优先用它：
    历史里有内容相同的几轮（反复打招呼、复读）时，光靠指纹分不清是哪一处。
    low 是重切时保留的比例，不传按 LOW。规划和发送必须传同一个值。
    early 只在规划时传：这一轮缓存反正要重写，历史又已经超过额度的这个比例，就顺手一起切，
    免得刚把整段写进缓存，下一轮又切一次再写一遍。这样切出来的锚点带 "~" 开头：之后哪怕整段又放得下，
    也沿用那次的起点。平常切的不带，额度恢复后历史照旧整段回来。
    """
    low = _low(low)
    size = len(messages)
    soft = anchor.startswith("~") if anchor else False
    if soft:
        anchor = anchor[1:]
    lead = "~" if soft else ""
    # 只需要尾部放得下的完整轮次。长会话在工具续轮和重试时也走这里。
    total = 0
    starts = {}
    for i in range(size - 1, -1, -1):
        total += count(messages[i])
        if total > HIGH * allowance:
            break
        if _starts_turn(messages[i]):
            starts[i] = total
    else:
        # 全都放得下。提前切过的会话要沿用那次的起点，不能又整段带回来。
        # 先认原来的下标；宿主从前面截过历史、下标挪了，再按指纹找。
        def same(i):
            mark = digest(messages, i)
            return mark if mark == anchor or mark.startswith(anchor + ".") else ""

        found = 0, ""
        # 全部加起来都不多时，剩得太少的起点就不沿用了。快满的时候整段带回来，下一轮马上又要切，仍旧沿用。
        floor = FLOOR * allowance if total <= low * allowance else 0
        if _summed(messages):
            anchor = ""  # 宿主把更早的历史写成了一段总结放在最前面，沿用旧起点会把总结丢掉
        still = anchor and type(hint) is int and hint in starts and same(hint)
        if still and soft and starts[hint] >= floor:
            found = hint, "~" + still
        elif anchor and (soft or not still):
            # 起点还在、只是下标挪了：宿主设了轮数上限、从前面砍过历史，剩下的刚好全放得下。
            # 这时也要沿用原来的起点，不然整段历史换个开头重写一次，下一轮又超额切回来再写一次。
            found = next(((i, "~" + m) for i in reversed(starts)
                          if starts[i] >= floor and (m := same(i))), found)
        hint, mark = found
        keep = hint, mark, False
        if early is None or starts.get(hint, total) <= early * allowance or len(starts) < 2:
            return keep
        start = next((i for i in reversed(starts) if starts[i] <= low * allowance), None)
        # 最近一轮本身就很长（刚发的稿子、转发）时不提前切，不然刚说过的整段就没了。
        if start is None or starts[start] < FLOOR * allowance:
            return keep
        return start, "~" + digest(messages, start), True
    if not starts:
        return size, "", True

    def match(i):
        # 上一轮只有一对时，允许在旧指纹后追加第二对的指纹。
        mark = digest(messages, i)
        return mark if mark == anchor or mark.startswith(anchor + ".") else ""

    # 上次的起点还在但超额时必须整批重切。若改找后面又一次「在吗 / 在」，
    # 就可能每轮滑动两条，重复发送大段历史，还会误报为同一个起点。
    pinned = (anchor and type(hint) is int and 0 <= hint < size
              and _starts_turn(messages[hint]) and match(hint))
    if pinned:
        if hint in starts and starts[hint] >= FLOOR * allowance:
            if early is not None and starts[hint] > early * allowance:
                start = next((i for i in reversed(starts) if starts[i] <= low * allowance), None)
                if start is not None and starts[start] >= FLOOR * allowance:
                    return start, "~" + digest(messages, start), True
            return hint, lead + pinned, False
    elif anchor:
        # 宿主已压缩过历史、下标不再可靠时，才用指纹找回起点。
        for i in reversed(starts):
            if starts[i] >= FLOOR * allowance and (mark := match(i)):
                return i, lead + mark, False
    # 先按六成切。最近一轮本身就比六成长（刚发的稿子、转发）时放宽，免得刚说完的那一轮也看不到；
    # 但要留出余量，不能刚切完就又满了，下一轮再切一次、再重写一次。
    start = next((i for i in reversed(starts) if starts[i] <= low * allowance), None)
    if start is None:
        start = next((i for i in reversed(starts) if starts[i] <= ROOMY * allowance), next(iter(starts)))
    mark = digest(messages, start)
    return start, mark, start != hint if pinned else mark != anchor


def _replace(obj, key, value):
    if isinstance(obj, dict):
        return {**obj, key: value}
    result = copy(obj)
    setattr(result, key, value)
    return result


def _plain_turn_message(m):
    if _get(m, "tool_calls") or _get(m, "tool_call_id") or _get(m, "function_call") or _get(m, "reasoning_content"):
        return False
    body = _get(m, "content")
    return (isinstance(body, str) or
            (isinstance(body, list) and len(body) == 1 and _get(body[0], "type") == "text"
             and isinstance(_get(body[0], "text"), str)))


def _with_text(m, text):
    body = _get(m, "content")
    if isinstance(body, list):
        text = [_replace(body[0], "text", text)]
    return _replace(m, "content", text)


def select_history(messages, allowance, anchor, count, *, hint=None, low=None, early=None):
    """规划与发送走同一条路径。只有放不下任何完整轮次时才尝试节选最后一轮。"""
    start, mark, recut = window(messages, allowance, anchor, count, hint=hint, low=low, early=early)
    if start < len(messages) or not messages or allowance <= 0:
        return start, mark, recut, messages[start:]
    # 工具调用、思考块、图片等仍按完整轮次取舍。绝不把一段残缺的工具结果变成普通文字。
    size = 2 if _role(messages[-1]) == "assistant" else 1
    turn = list(messages[-size:])
    if len(turn) != size or not _starts_turn(turn[0]) or not all(map(_plain_turn_message, turn)):
        return start, mark, recut, []
    # 短的一方尽量全文保留，双方都长则平分，先处理短的一方以免浪费空间。
    room = allowance
    order = sorted(range(size), key=lambda i: count(turn[i]))
    for remaining, i in zip(range(size, 0, -1), order):
        m = turn[i]
        limit = room // remaining
        if count(m) > limit:
            text = _excerpt(_plain(m), limit, lambda t: count(_with_text(m, t)))
            if not text:
                return start, mark, recut, []
            turn[i] = _with_text(m, text)
        room -= count(turn[i])
    return len(messages) - len(turn), "", True, turn


def position(messages, current) -> int | None:
    """当前这条用户消息在待发列表里的位置。先按对象找；宿主压缩时可能换成了副本，再按内容找最后一条。"""
    head = 1 if messages and _role(messages[0]) == "system" else 0
    for i in range(len(messages) - 1, head - 1, -1):
        if messages[i] is current:
            return i
    text = _plain(current)
    for i in range(len(messages) - 1, head - 1, -1):
        if _starts_turn(messages[i]) and _plain(messages[i]) == text:
            return i
    return None


def trim(messages, current, anchor: str, allowance: int, count, hint: int | None = None, *, trace=None,
         low=None, planned: int | None = None):
    """发给模型之前，从副本里去掉历史窗口之前的部分。放得下或认不出结构时原样返回。

    messages 的结构是 [系统提示] + 宿主历史 + 当前这条用户消息 + 本轮后续（工具调用和结果）。
    起点用和规划时同一个 window 来定：同样的历史、同样的锚点得到同样的起点，历史里有重复内容
    或宿主中途压缩过也不会对不上。宿主自己保存的那份列表不动。
    """
    at = position(messages, current)
    if at is None:
        return messages
    head = 1 if messages and _role(messages[0]) == "system" else 0
    history = messages[head:at]
    if anchor and type(hint) is int and type(planned) is int and planned > len(history):
        # 规划之后宿主又从前面砍过一截。砍的只会是最前面，从尾部往回数就还是同一处，不用靠指纹去猜。
        hint = max(hint - planned + len(history), 0)
        if (hint and _starts_turn(history[hint]) and digest(history, hint) == anchor.lstrip("~") and not _summed(history)
                and sum(map(count, history[hint:])) <= HIGH * allowance):
            if trace is not None:
                trace["excerpted"] = False
            return [*messages[:head], *history[hint:], *messages[at:]]
    start, _, _, kept = select_history(history, allowance, anchor, count, hint=hint, low=low)
    excerpted = any(a is not b for a, b in zip(kept, history[start:]))
    if trace is not None:
        trace["excerpted"] = excerpted
    if start == 0 and not excerpted:
        return messages
    return [*messages[:head], *kept, *messages[at:]]


def scoped_history(anchors, sid, scope, history, allowance, count, *, low=None, early=None):
    """同一群切换会话或线路时保留各自起点。仅记指纹与位置，不保存消息。"""
    previous = anchors.pop(sid, None)
    slots = previous[2] if previous else {}
    mark, hint = slots.pop(scope, ("", None))
    result = select_history(history, allowance, mark, count, hint=hint, low=low, early=early)
    start, anchor = result[:2]
    if anchor:
        slots[scope] = (anchor, start)
    if slots:
        if len(slots) > 8:
            slots.pop(next(iter(slots)))
        anchors[sid] = (anchor, start, slots)
        if len(anchors) > 512:
            anchors.pop(next(iter(anchors)))
    return result
