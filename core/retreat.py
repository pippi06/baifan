"""接口不认白饭加的字段时，去掉它当场重发。

白饭会往请求里加两类东西：思考强度、缓存专项字段。中转站经常不认其中一样，回 400，报错写法又千奇百怪，
靠认报错文字总有漏的。这里不管它怎么说：带着白饭加的字段又收到 400，就去掉一样重发，成功了才记住是谁惹的。
报错点了名的先退那一样。审核、超长、回放历史一类的报错与这些字段无关，原样交回上层。
"""
from __future__ import annotations

import re
import time
from contextvars import ContextVar

THINK, MARKS, LONG, BREAK, KEY, CLAUDE = "think", "marks", "long", "break", "key", "claude"
# 点名：报错里出现这些字眼，就先退对应的那一样。
_NAMED = {
    THINK: re.compile(r"reasoning|thinking|effort|budget_tokens|output_config", re.I),
    KEY: re.compile(r"prompt_cache_key", re.I),
    CLAUDE: re.compile(r"cache_control|\bttl\b", re.I),
}
# 没点名时按这个顺序一样一样地去。思考参数最常被中转拒收，排最前；多断点只是锦上添花，更靠前。
_ORDER = (MARKS, THINK, KEY, CLAUDE, LONG, BREAK)
# 这几类 400 去掉字段也没用，不多发请求。
_REPLAY = re.compile(r"signature|encrypted[ _]content|reasoning_content|tool_use.{0,40}\bids?\b|tool_call_id"
                     r"|thinking[^.]{0,60}(?:modified|\bblocks?\b)", re.I)
_TOO_LONG = re.compile(r"context[ _]length|context window|maximum context|too long|too many tokens|max_tokens"
                       r"|上下文.{0,8}(?:超|长)", re.I)
MODERATED = re.compile(r"content.{0,20}risk|content[_ ]?filter|content[_ ]policy|data_?inspection|inspection[_ ]failed"
                       r"|moderation|inappropriate content|sensitive[_ ]?(?:word|content|information)"
                       r"|safety (?:system|policy|filter)|敏感|违规|内容审核|审核(?:未|不)通过|内容安全", re.I)
_HOPELESS_SECONDS = 600
_DOUBT_SECONDS = 86400
_doubt: dict[tuple, float] = {}  # (线路, 接口类型, 哪一样) → 头一回靠猜去掉它才通的时间
_hopeless: dict[tuple, float] = {}  # (线路, 接口类型, 哪一样) → 去掉它也没用，到什么时候为止不再试
_NOW: ContextVar = ContextVar("baifan_retreat", default=None)


def status(error):
    """这次报错的状态码。SDK 没带就从文字里认，认不出返回 None。"""
    from ..modules.route.dispatch_rules import _explicit_status
    code = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    return _explicit_status(str(error or ""), code)


def moderated(error) -> bool:
    """内容没过审。403 不算：那多半是密钥、账号被停用，换内容再发也没用。"""
    return status(error) in (None, 400, 422, 451) and bool(MODERATED.search(str(error or "")))


def replayed(error) -> bool:
    """历史里带着上一家的签名、工具编号，或缺这一家要的思考字段。"""
    return status(error) in (None, 400, 422) and bool(_REPLAY.search(str(error or "")))


def skip(name) -> bool:
    """这一次发送要不要跳过某样字段。没在重发时永远是不跳过。"""
    walk = _NOW.get()
    return walk is not None and name in walk.dropped


def sent(name) -> None:
    """登记这一次真的带上了哪一样，退的时候只退带了的。"""
    walk = _NOW.get()
    if walk is not None:
        walk.carried.add(name)


class Walk:
    """一次模型调用里的逐样回退。每退一样多发一次，被 400 拒绝的请求各家都不计费。"""

    def __init__(self, provider, kind, commit, advance=None):
        self.pid = str((getattr(provider, "provider_config", None) or {}).get("id") or "")
        self.kind = kind
        self.commit = commit  # commit(name)：确认是这一样惹的，记下来
        self.advance = advance  # 思考强度可能还有别的写法，有就先换写法再试
        self.dropped: set[str] = set()
        self.carried: set[str] = set()
        self.last = ""
        self.first = None
        self.guessed, self.guess = False, ""
        self.tried = False  # 真的去掉过东西再发

    def enter(self):
        self.carried = set()
        return _NOW.set(self)

    @staticmethod
    def leave(token):
        _NOW.reset(token)

    def back(self, error) -> bool:
        """报错后退一样。返回 True 表示可以重发。"""
        from ..modules.route.dispatch_rules import broke
        text = str(error or "")
        if self.first is None:
            self.first = error
        code = status(error)
        # 「max_tokens 要大于 budget_tokens」说的是思考参数，不是超长。
        long = _TOO_LONG.search(text) and "budget_tokens" not in text
        if broke(text):
            return False
        if code not in (None, 400, 422) or not self.carried or MODERATED.search(text) or _REPLAY.search(text) or long:
            return False
        name = next((n for n in _ORDER if n in self.carried and n in _NAMED and _NAMED[n].search(text)), "")
        if _hopeless.get((self.pid, self.kind, name), 0.0) > time.monotonic():
            return False
        self.tried = True
        if not name:
            if code is None:
                self.tried = bool(self.dropped)
                return False
            name = next((n for n in _ORDER if n in self.carried), "")
            self.guessed, self.guess = True, name
        elif name == THINK and self.advance is not None and self.advance():
            return True
        self.dropped.add(name)
        self.last = name
        return True

    def done(self) -> None:
        if not self.last:
            return
        key, now = (self.pid, self.kind, self.last), time.monotonic()
        if self.guessed and self.last == self.guess and now - _doubt.get(key, -_DOUBT_SECONDS) >= _DOUBT_SECONDS:
            # 报错没点名，可能只是中转偶尔抽风、重发正好好了。再来一回才停用
            _doubt[key] = now
            while len(_doubt) > 256:
                _doubt.pop(next(iter(_doubt)))
            return
        _doubt.pop(key, None)
        self.commit(self.last)

    def failed(self, error) -> bool:
        """去掉了还是不行：不是白饭加的字段惹的。先歇一阵，免得每轮都白试一遍。

        后一次是限流、断线、审核这些别的毛病时说明不了什么，不记，返回 False。"""
        text = str(error or "")
        if (not self.tried or status(error) not in (None, 400, 422) or MODERATED.search(text)
                or _REPLAY.search(text) or _TOO_LONG.search(text)):
            return False
        for name in (*self.dropped, *([""] if self.guessed else [])):
            _hopeless[(self.pid, self.kind, name)] = time.monotonic() + _HOPELESS_SECONDS
        while len(_hopeless) > 256:
            _hopeless.pop(next(iter(_hopeless)))
        return True
