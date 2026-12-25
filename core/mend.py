"""这一轮被接口拒绝、原因出在历史或现场里时，换一份干净些的副本当场再发。

两种情况：
- 换了模型或备用接手，历史里还带着上一家的思考签名、工具编号，新的一家不认；
- 群里有人说了触发审核的话，这句留在历史或「群里刚才」里，后面谁叫她都跟着被拒。

只改发出去的副本，不动存档。找到毛病后记在内存里，后面几轮直接按干净的发，不再每轮先被拒一次；
重载后忘掉，最多再被拒一次重新找。没出过错的会话一个字都不变。
"""
from __future__ import annotations

import base64
import re
import time
from collections import OrderedDict

from . import retreat
from .chat.budget import _get, _replace, _starts_turn, is_carried, text_of

_LIMIT = 256
_plain: OrderedDict = OrderedDict()   # (会话, 线路) → True：历史要按通用写法发
_floors: OrderedDict = OrderedDict()  # 会话 → 历史从哪一条开始带
_barred: OrderedDict = OrderedDict()  # 会话 → {原话}：历史里遇到就略去
_lines: OrderedDict = OrderedDict()   # 会话 → {消息编号}：群里刚才不再带
_stuck: OrderedDict = OrderedDict()   # (会话, 线路) → 连着几句只剩自己也被拒，[时间]
_STUCK_MAX = 3
_STUCK_SECONDS = 20
_OMITTED = "[这句略过]"
_BAD_ID = re.compile(r"[^a-zA-Z0-9_-]")
# Gemini 官方文档给跨模型迁移历史留的占位签名。
_GEMINI_SKIP = base64.b64encode(b"skip_thought_signature_validator").decode()


def _put(store, key, value):
    store[key] = value
    store.move_to_end(key)
    while len(store) > _LIMIT:
        store.popitem(last=False)


def barred_lines(sid) -> set:
    """群里刚才里要跳过的消息编号。"""
    return _lines.get(sid) or set()


def barred_anywhere() -> set:
    """各个会话里要跳过的消息编号。他在别处说的话带过来时用。"""
    return set().union(*_lines.values()) if _lines else set()


def floor_at(sid, messages) -> int:
    """历史从第几条开始才会发出去。没出过错的会话是 0。"""
    floor = _floors.get(sid)
    return next((i for i in range(len(messages) - 1, -1, -1) if _starts_turn(messages[i]) and text_of(messages[i]) == floor),
                0) if floor else 0


def _kept(message) -> str:
    """这条消息存进历史之后的样子：临时现场不会存。"""
    body = _get(message, "content")
    if isinstance(body, list):
        message = _replace(message, "content", [p for p in body if not _get(p, "_no_save")])
    return text_of(message)


def _neutral(messages, kind, model, own=None):
    """去掉只有原来那家认得的签名，工具编号改成各家都收的写法。

    own 往后是这一家本轮刚写的（调用工具中途），签名是它自己的，要原样还给它。"""
    own = len(messages) if own is None else own
    name = str(model or "").lower()
    renamed, used, out = {}, set(), []
    for index, message in enumerate(messages):
        role = _get(message, "role")
        if role == "tool":
            old = _get(message, "tool_call_id")
            if old in renamed:
                message = _replace(message, "tool_call_id", renamed[old])
            out.append(message)
            continue
        if role != "assistant":
            out.append(message)
            continue
        body, calls = _get(message, "content"), _get(message, "tool_calls")
        if index < own and isinstance(body, list) and any(_get(p, "encrypted") for p in body):
            body = [_replace(p, "encrypted", None) if _get(p, "encrypted") else p for p in body]
            message = _replace(message, "content", body)
        if kind == "openai_chat_completion" and re.search(r"deepseek|kimi|moonshot", name):
            # 这两家开着思考时，历史里每条回答都要带思考字段。上一家没给过就补一个空的。
            thought = isinstance(body, list) and [p for p in body if _get(p, "type") == "think"]
            deepseek = "deepseek" in name
            # Kimi 只查调用过工具的那几条，而且不收空白。
            if (not thought if deepseek else calls and not any(str(_get(p, "think") or "").strip() for p in thought or ())):
                from astrbot.core.agent.message import TextPart, ThinkPart
                blank = "" if deepseek else "（略）"
                parts = ([p for p in body if _get(p, "type") != "think"] if isinstance(body, list)
                         else [TextPart(text=body)] if body else [])
                first = {"type": "think", "think": blank} if isinstance(message, dict) else ThinkPart(think=blank)
                if isinstance(message, dict):
                    parts = [p if isinstance(p, dict) else p.model_dump() for p in parts]
                message = _replace(message, "content", [first, *parts])
        if calls:
            fixed = []
            for call in calls:
                ident = str(_get(call, "id") or "")
                new = ident
                if kind == "anthropic_chat_completion":
                    new = _BAD_ID.sub("_", ident)[:60] or "call"
                    n, base = 2, new
                    while new in used:
                        new, n = f"{base}_{n}", n + 1
                    used.add(new)
                renamed[ident] = new
                if new != ident:
                    call = _replace(call, "id", new)
                extra = _get(call, "extra_content")
                if index < own and (isinstance(extra, dict) and "google" in extra
                                    or "gemini" in kind + name or "google" in kind):
                    extra = {k: v for k, v in (extra or {}).items() if k != "google"}
                    if "gemini" in name or "google" in kind:
                        extra["google"] = {"thought_signature": _GEMINI_SKIP}
                    call = _replace(call, "extra_content", extra or None)
                fixed.append(call)
            message = _replace(message, "tool_calls", fixed)
        out.append(message)
    return out


class Mend:
    """一轮对话用一个。备用接手后是新的一家，签名那步可以再来一次。"""

    def __init__(self, sid, own_ids=(), lines=()):
        self.sid = sid
        self.own_ids = set(own_ids or ())
        self.lines = set(lines or ())
        self.pid = self.kind = self.model = ""
        self.plain: set[str] = set()
        self.no_scene = self.no_history = False
        self.wrote: set[str] = set()  # 本轮哪几条线路已经开过口
        self.said = ""  # 本轮这句存进历史后的样子

    def aim(self, provider, model) -> None:
        conf = getattr(provider, "provider_config", None) or {}
        pid = str(conf.get("id") or "")
        if pid != self.pid:
            self.no_scene = self.no_history = False  # 换了一家接手：从完整的内容重新开始
        self.pid, self.kind = pid, str(conf.get("type") or "")
        self.model = model or conf.get("model") or ""

    # ---- 发送前 ----
    def history(self, messages):
        """当前提问之前的部分。没出过错时原样返回同一个对象。"""
        if self.no_history:
            return [m for m in messages if _get(m, "role") == "system"]
        floor = _floors.get(self.sid)
        if floor:
            at = next((i for i in range(len(messages) - 1, -1, -1)
                       if _starts_turn(messages[i]) and text_of(messages[i]) == floor), None)
            if at:
                messages = [m for m in messages[:at] if _get(m, "role") == "system"] + list(messages[at:])
        barred = _barred.get(self.sid)
        if barred and any(_get(m, "role") == "user" and text_of(m) in barred for m in messages):
            messages = [_replace(m, "content", _OMITTED) if _get(m, "role") == "user" and text_of(m) in barred else m
                        for m in messages]
        return messages

    def current(self, message):
        self.said = self.said or _kept(message)
        if not self.no_scene:
            return message
        body = _get(message, "content")
        if not isinstance(body, list):
            return message
        kept = [p for p in body if not _get(p, "_no_save") and not is_carried(p)]
        return _replace(message, "content", kept) if kept and len(kept) != len(body) else message

    def whole(self, messages, at=None):
        """at 是本轮提问的位置。它后面全是当前这一家写的时，那几条的签名留着。"""
        if self.pid in self.plain or (self.sid, self.pid) in _plain:
            return _neutral(messages, self.kind, self.model, at if self.wrote <= {self.pid} else None)
        return messages

    # ---- 报错后 ----
    def back(self, error) -> bool:
        """换一份更干净的副本能不能再试。返回 True 就重发。"""
        if retreat.replayed(error):
            if self.pid in self.plain or (self.sid, self.pid) in _plain:
                return False
            self.plain.add(self.pid)
            return True
        if not retreat.moderated(error):
            return False
        stuck = _stuck.get((self.sid, self.pid)) or []
        if len(stuck) >= _STUCK_MAX and time.monotonic() - stuck[-1] < _STUCK_SECONDS:
            return False  # 谁说什么都被拒，毛病多半不在聊天内容里，隔一会儿才再试一次。通一次就恢复
        if not self.no_scene:
            self.no_scene = True
            return True
        if not self.no_history:
            self.no_history = True
            return True
        # 只剩他自己这句还是被拒：就是这句的问题。以后的历史和现场都不带它，免得别人跟着遭殃。
        if len(stuck) >= _STUCK_MAX:
            _put(_stuck, (self.sid, self.pid), [*stuck, time.monotonic()][-_STUCK_MAX:])
            return False  # 人设或线路本身的问题，不能怪他这句
        if self.said:
            _put(_barred, self.sid, set(list(_barred.get(self.sid) or ())[-30:]) | {self.said})
        self._bar(self.own_ids)
        _put(_stuck, (self.sid, self.pid), [*stuck, time.monotonic()])
        return False

    def _bar(self, ids) -> None:
        if ids:
            _put(_lines, self.sid, set(sorted((_lines.get(self.sid) or set()) | set(ids))[-200:]))

    def done(self) -> None:
        self.wrote.add(self.pid)
        _stuck.pop((self.sid, self.pid), None)
        if self.pid in self.plain:
            _put(_plain, (self.sid, self.pid), True)
        if self.no_history:
            if self.said:
                _put(_floors, self.sid, self.said)
        elif self.no_scene:
            self._bar(self.lines - self.own_ids)
