"""OpenAI 官方接口的稳定前缀：指令前置与显式缓存断点。只处理确认过的官方型号。

GPT-5.6 起，缓存按“断点”写入和查找。默认断点落在最新一条用户消息的末尾，而白饭每轮的临时现场
正好挂在这条消息的尾部、下一轮就不在了，所以默认写进去的前缀下一轮必然对不上。
这里改用显式断点：人设一个，最近几轮用户消息里“临时现场之前的最后一段文字”各一个。
临时现场排在最后一个断点之后，按普通输入计费，不再每轮白写一次缓存。

没有白饭临时现场的请求（后台调用、聊天模块关闭）保持接口默认的隐式断点，不做任何改动。

断点默认留 30 分钟。经常隔半小时以上才有人叫她的会话，对话请求改留 12 小时（取舍见 core/cache_ttl.py）。
只有 Responses 接口支持这一档。
"""
from __future__ import annotations

from collections import OrderedDict
from copy import copy
import hashlib
import json
import re
import time

from ....core import cache_ttl, retreat
from .policies import RESPONSES

# 与思考强度表统一，明确列出已核对的型号，兼容固定日期快照。
_DATE = r"(?:-\d{4}-\d{2}-\d{2})?"
# 顶层 instructions 被排到 input 之后的型号（GPT-6.2 起）。
_MODEL = re.compile(r"gpt-(?:6\.2-(?:sol|astra)|6\.3-astra)" + _DATE)
# 支持显式断点的型号（GPT-5.6 起）。
_BREAKPOINT_MODEL = re.compile(r"gpt-(?:6(?:\.[23])?-astra|6(?:\.[12])?-sol|6\.1-terra|6-luna|5\.6)" + _DATE)
_EXPLICIT = ("input", "instructions", "prompt", "conversation", "previous_response_id",
             "prompt_cache_options", "prompt_cache_retention")
_KEY = "prompt_cache_breakpoint"
FEATURE = "gpt_breakpoints"
LONG = "gpt_ttl"
MARKS = "gpt_marks"
# 白饭临时现场的开头，与 core/chat/render.py 的 render_context 保持一致。
_TEMP = ("<群聊现场>\n（这些是你自己", "<对话背景>\n（这些是你自己")
# 一次请求最多写四个断点：人设、本轮、历史里两个。历史里一个打在最近一条用户消息上，
# 另一个打在上次确实写成过的位置：中间插进几轮别的模型回的话，也还能接上写好的那一段。
HISTORY_MARKS = 2
BASE_MARKS = 2 + HISTORY_MARKS
# 查找时接口能看开头 2 个和最近 50 个断点，比能写的多。缓存只存在单台机器上，请求被换到另一台时，
# 那台可能只有更早写的几段。把写成过的位置都标上，就能从那台机器上最靠后的一段接着读，不必只剩人设。
READ_MARKS = 16
# 带着多个断点，新的一段却连着几次一点没写进去，说明写入名额被旧断点占了，退回四个。
MARKS_DOUBT = 2
# 写成过的前缀指纹和到期时间。只存摘要，不存内容。重载后为空，那一轮按最近两条来。
_written: OrderedDict[bytes, float] = OrderedDict()
_WRITTEN_LIMIT = 4096
_unwritten: dict[str, int] = {}  # 线路 → 连着几次没写进去


def _trail(items):
    """依次给出每条消息每一段结束处的前缀指纹：(消息序号, 段序号, 指纹)。断点标记本身不算内容。"""
    state = hashlib.sha1()
    for i, item in enumerate(items):
        content = item.get("content") if isinstance(item, dict) else None
        if isinstance(content, str):
            # 纯字符串和只含一段文字的列表是同一份内容。
            content = [{"text": content}]
        if not isinstance(content, list):
            state.update(json.dumps(item, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8", "replace"))
            continue
        state.update(b"\x1e" + str(item.get("role")).encode())
        for j, part in enumerate(content):
            text = part.get("text") if isinstance(part, dict) else None
            if not isinstance(text, str):
                text = json.dumps(part, ensure_ascii=False, sort_keys=True, default=str)
            state.update(b"\x1f" + text.encode("utf-8", "replace"))
            yield i, j, state.digest()


def _seed(payload, head):
    return {"role": "seed", "content": json.dumps([payload.get("model"), head], ensure_ascii=False)}


def confirm(payload) -> bool:
    """请求成功后记下这次写进缓存的断点位置。失败的请求不记，免得下一轮去找一段并不存在的缓存。

    返回最后一个断点是不是头一回写：是的话，这次的缓存写入量就不该是零。"""
    items = payload.get("input") if isinstance(payload, dict) else None
    if not isinstance(items, list) or len(items) < 2 or not _marked(items[0]):
        return False
    fresh = False
    now = time.monotonic()
    turns = items[1:]
    for i, j, digest in _trail([_seed(payload, items[0]["content"][0].get("text")), *turns]):
        if not i:
            continue
        part = turns[i - 1]["content"]
        mark = part[j].get(_KEY) if isinstance(part, list) and isinstance(part[j], dict) else None
        if isinstance(mark, dict):
            life = cache_ttl.LONG if mark.get("ttl") == "12h" else cache_ttl.SHORT
            until = _written.pop(digest, 0.0)
            fresh = until <= now
            _written[digest] = max(until, now + life)
    while len(_written) > _WRITTEN_LIMIT:
        _written.popitem(last=False)
    return fresh


def wrote(owner, provider, payload, fresh, usage) -> None:
    """核对多出来的断点有没有占掉写入名额。只看接口报的写入量，没报就不下结论。"""
    if not fresh or count_marks(payload) <= BASE_MARKS or not isinstance(usage, dict):
        return
    write, total = usage.get("write"), usage.get("input")
    if type(write) is not int or type(total) is not int or total < 1500:
        return
    pid = str((getattr(provider, "provider_config", None) or {}).get("id") or "")
    if write:
        _unwritten.pop(pid, None)
        return
    _unwritten[pid] = _unwritten.get(pid, 0) + 1
    if _unwritten[pid] >= MARKS_DOUBT:
        _unwritten.pop(pid, None)
        if owner.feature_ready(MARKS, pid):
            owner._reject(MARKS, pid)


def _known(items, users, seed):
    """历史里写成过且还没过期的位置，从前到后：[(消息序号, 段序号)]。"""
    if not _written or seed is None or not users:
        return []
    now, wanted = time.monotonic(), set(users)
    return [(i - 1, j) for i, j, digest in _trail([seed, *items[:users[-1] + 1]])
            if i and i - 1 in wanted and _written.get(digest, 0.0) > now]


def _mark() -> dict:
    return {"mode": "explicit"}


def _text(part, kind) -> bool:
    return (isinstance(part, dict) and part.get("type") == kind
            and isinstance(part.get("text"), str) and bool(part["text"].strip()))


def _marked(item) -> bool:
    content = item.get("content") if isinstance(item, dict) else None
    return bool(isinstance(item, dict) and _KEY in item or isinstance(content, list) and any(
        isinstance(part, dict) and _KEY in part for part in content))


def mark_block(content, kind, before=None):
    """在最后一段文字上打断点，before 给定时只看它之前的块。返回新的内容列表，打不了返回 None。

    不改传入的对象。纯字符串内容改写成只含一段文字的列表，两种写法发给模型的内容相同。
    """
    if isinstance(content, str):
        if before is not None or not content.strip():
            return None
        return [{"type": kind, "text": content, _KEY: _mark()}]
    if not isinstance(content, list):
        return None
    for i in range((len(content) if before is None else before) - 1, -1, -1):
        if _text(content[i], kind):
            marked = list(content)
            marked[i] = {**content[i], _KEY: _mark()}
            return marked
    return None


def temp_index(content, kind):
    """白饭临时现场在这条消息里的位置。没有返回 None。"""
    if not isinstance(content, list):
        return None
    for i in range(len(content) - 1, -1, -1):
        part = content[i]
        if isinstance(part, dict) and part.get("type") == kind and str(part.get("text") or "").startswith(_TEMP):
            return i
    return None


def mark_turns(items, kind, *, is_user, seed=None, more=False):
    """给本轮和此前几轮的用户消息打断点。返回新列表；本轮没有临时现场或打不了时返回 None。

    本轮的断点打在临时现场之前：下一轮这条消息进了历史，临时现场已经不在，断点之前的内容一字不差。
    历史里的用户消息没有临时现场，断点打在最后一段文字上，正是它当轮被打点的那一段。
    more 为真时，更早写成过的位置也标上，只为多几个能读到的地方。
    """
    users = [i for i, item in enumerate(items) if is_user(item)]
    # 工具续轮里宿主可能再追加一条用户消息（工具返回的图片）。本轮以带着临时现场的那一条为准。
    turn = next((n for n in range(len(users) - 1, -1, -1)
                 if temp_index(items[users[n]].get("content"), kind) is not None), None)
    if turn is None:
        return None
    current = users[turn]
    content = items[current].get("content")
    body = mark_block(content, kind, before=temp_index(content, kind))
    if body is None:
        return None
    result = list(items)
    result[current] = {**items[current], "content": body}
    past = users[:turn]
    written = _known(items, past, seed)
    known = written[-1] if written else None
    if known is None or known == (past[-1], _last_text(items[past[-1]].get("content"), kind)):
        spots = [(i, None) for i in past[-HISTORY_MARKS:]]
    elif known[0] == past[-1]:
        # 写成过的那段之后，同一条里又多了内容（图片说明之类）。末尾肯定没写过，名额留给再前一条。
        spots = [(i, None) for i in past[-HISTORY_MARKS:-1]] + [known]
    else:
        spots = [(past[-1], None), known]  # 中间插过别的模型回的话
    if more:
        spots += written[-READ_MARKS:]
    for index, at in spots:
        content = result[index].get("content")
        body = mark_block(content, kind, before=None if at is None or isinstance(content, str) else at + 1)
        if body is not None:
            result[index] = {**result[index], "content": body}
    return result


def _last_text(content, kind):
    """最后一段文字的序号，也就是 mark_block 会打点的那一段。"""
    if not isinstance(content, list):
        return 0
    return next((i for i in range(len(content) - 1, -1, -1) if _text(content[i], kind)), None)


def _response_user(item) -> bool:
    return isinstance(item, dict) and item.get("role") == "user" and item.get("type", "message") == "message"


def _chat_user(item) -> bool:
    return isinstance(item, dict) and item.get("role") == "user"


def chat_messages(messages):
    """Chat Completions 的同一套断点。返回新的 messages；不适用时返回 None。

    开头必须是一条 system 或 developer 消息（人设）。已有任何断点时保持原请求。
    """
    if not isinstance(messages, list) or len(messages) < 2 or any(map(_marked, messages)):
        return None
    head = messages[0]
    if not isinstance(head, dict) or head.get("role") not in ("system", "developer"):
        return None
    persona = mark_block(head.get("content"), "text")
    if persona is None:
        return None
    turns = mark_turns(messages[1:], "text", is_user=_chat_user)
    if turns is None:
        return None
    return [{**head, "content": persona}, *turns]


def lengthen(items) -> int:
    """把刚打上的断点改成留 12 小时，返回改了几个。只改本轮新建的标记，不碰线路自带的。"""
    count = 0
    for item in items:
        content = item.get("content") if isinstance(item, dict) else None
        for part in content if isinstance(content, list) else ():
            if isinstance(part, dict) and part.get(_KEY) == _mark():
                part[_KEY] = {**_mark(), "ttl": "12h"}
                count += 1
    return count


def count_marks(payload) -> int:
    items = payload.get("input") if isinstance(payload, dict) else None
    return sum(isinstance(part, dict) and _KEY in part for item in items or () if isinstance(item, dict)
               and isinstance(item.get("content"), list) for part in item["content"])


def marked_as(payload) -> tuple[bool, bool]:
    """这份请求体带没带显式断点、带没带 12 小时。接口报错时据此判断该退哪一项。"""
    marks = [part[_KEY] for item in (payload.get("input") or ()) if isinstance(item, dict)
             and isinstance(item.get("content"), list)
             for part in item["content"] if isinstance(part, dict) and isinstance(part.get(_KEY), dict)]
    return bool(marks), any(mark.get("ttl") == "12h" for mark in marks)


def why_unmarked(items, kind, *, is_user) -> str:
    """mark_turns 打不了点时的原因，只用于统计。"""
    blocks = [item.get("content") for item in items if is_user(item)]
    return "no_text" if any(temp_index(content, kind) is not None for content in blocks) else "no_temp"


def _persona(items):
    """对话请求开头的人设消息。返回（文字, 其余输入）；开头不是人设时返回（None, 原输入）。

    宿主的对话运行器不传顶层 instructions：它把人设作为第一条 system 消息放进输入里。
    只有白饭自己发起的后台调用才带顶层 instructions。
    """
    head = items[0]
    if not (isinstance(head, dict) and head.get("type", "message") == "message"
            and head.get("role") in ("system", "developer")):
        return None, items
    content = head.get("content")
    if isinstance(content, list) and len(content) == 1 and _text(content[0], "input_text") and _KEY not in content[0]:
        content = content[0]["text"]
    if not isinstance(content, str) or not content.strip():
        return None, items
    return content, items[1:]


def prepare(owner, provider, payload):
    """在每次实际发送前做浅副本。重试可从原始上下文重建 input，指令不会丢失或重复。"""
    if not owner.config.get("enabled", True) or not isinstance(payload, dict):
        return payload
    cfg = provider.provider_config
    if cfg.get("type") != RESPONSES or owner.policies.notice:
        return payload
    items = payload.get("input")
    if not isinstance(items, list) or not items:
        return payload
    extra = cfg.get("custom_extra_body") or {}
    model = extra.get("model", payload.get("model")) if isinstance(extra, dict) else None
    if not isinstance(model, str):
        return payload
    name = model.lower()
    relocate = bool(_MODEL.fullmatch(name))
    listed = bool(_BREAKPOINT_MODEL.fullmatch(name))
    if not relocate and not listed:
        return payload
    pid = str(cfg.get("id") or "")
    # 从这里起每个请求记一条去向。断点没带上时，/缓存 能直接说出卡在哪一步。
    note = (lambda code: owner.feature_note(FEATURE, pid, code)) if listed else (lambda code: None)
    if any(k in extra for k in _EXPLICIT) or any(k in payload for k in _EXPLICIT[2:]):
        note("conflict")
        return payload
    state = owner.policies._state(provider)
    if state["family"] != "OpenAI Responses" or state["active"] != "gpt":
        note("family")
        return payload
    explicit = listed and owner.feature_ready(FEATURE, pid) and not retreat.skip(retreat.BREAK)
    text = payload.get("instructions")
    inline = not (isinstance(text, str) and text.strip())
    if inline:
        text, items = _persona(items)
        if text is None or not items:
            note("no_persona")
            return payload
    # 调用者若已自行排布指令或携带断点，保持完整原请求。模型输入可以含工具和推理项。
    for item in items:
        if not isinstance(item, dict) or (not inline and item.get("role") in ("system", "developer")):
            note("foreign")
            return payload
        if _marked(item):
            note("premarked")
            return payload
    turns = mark_turns(items, "input_text", is_user=_response_user, seed=_seed(payload, text),
                       more=owner.feature_ready(MARKS, pid) and not retreat.skip(retreat.MARKS)) if explicit else None
    if turns is None:
        note("paused" if listed and not explicit else why_unmarked(items, "input_text", is_user=_response_user))
        if inline or not relocate:
            # 人设已经在输入开头（对话），或这个型号的顶层指令本来就排在前面：不需要改动。
            return payload
    result = copy(payload)
    if result is payload:
        return payload
    result.pop("instructions", None)
    if turns is None:
        # GPT-6.2 起顶层 instructions 位于 input 后。让相同的开发者指令先于不同会话内容，
        # 保留既有隐式缓存策略，不新建付费缓存，不改写历史或增加请求。
        result["input"] = [{"role": "developer", "content": text}, *items]
        return result
    # 顶层 instructions 和 system 消息都改写成带断点的开发者消息。同一份人设和工具的各个会话共用这一段。
    result["input"] = [
        {"role": "developer", "content": [{"type": "input_text", "text": text, _KEY: _mark()}]}, *turns]
    result["prompt_cache_options"] = {"mode": "explicit"}
    if (cache_ttl.wanted() and owner.feature_ready(LONG, pid) and not retreat.skip(retreat.LONG)
            and lengthen(result["input"])):
        retreat.sent(retreat.LONG)
        owner.feature_used(LONG, pid)
        owner.feature_note(LONG, pid, "applied")
    if count_marks(result) > BASE_MARKS:
        retreat.sent(retreat.MARKS)
        owner.feature_used(MARKS, pid)
        owner.feature_note(MARKS, pid, "applied")
    retreat.sent(retreat.BREAK)
    owner.feature_used(FEATURE, pid)
    note("applied")
    return result
