"""按每个会话的实际间隔，决定 GPT 的缓存断点留 30 分钟还是 12 小时。

12 小时的写入价是普通输入的 2.5 倍，30 分钟是 1.25 倍，读取同价。一直连着聊时，长的只是白贵；
隔半小时以上才有人叫她的群，短的每次都要把人设和历史整段重写。所以看最近几天她在这个会话里
两次开口隔了多久，按省下的重写和多付的写入比一比，不设开关。
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar

SHORT, LONG = 30 * 60, 12 * 3600
READ, WRITE, WRITE_LONG = 0.1, 1.25, 2.5  # 相对普通输入的倍数。读取价取较高的一档，宁可少估省下的
DAYS = 3
MIN_GAPS = 6  # 样本不够时不冒险
PER_TURN = 150  # 平常一轮新写进缓存的量：刚说完的一问一答，加上摊到每轮的历史重切
ON, OFF = 1.3, 0.8  # 明显划算才切过去，明显不划算才切回来。来回切本身就要重写
_REFRESH = 600
_LONG = ContextVar("baifan_cache_long", default=False)


@contextmanager
def scope(long):
    token = _LONG.set(bool(long))
    try:
        yield
    finally:
        _LONG.reset(token)


def wanted() -> bool:
    return _LONG.get()


def gaps(rows, sid: str):
    """rows 是各会话的（sid, 时间），按时间正序。返回这个会话的间隔：(秒数, 期间别处是否一直有人聊)。

    别处没断过时，几个群共用的人设那段本来就没过期，不能算成 12 小时省下的。"""
    result, last, quiet, seen = [], None, 0.0, None
    for where, ts in rows:
        if seen is not None:
            quiet = max(quiet, ts - seen)
        seen = ts
        if where == sid:
            if last is not None and ts - last >= 60:  # 一次回复分成几条发，只算一次
                result.append((ts - last, quiet <= SHORT))
            if last is None or ts - last >= 60:
                quiet = 0.0
            last = ts
    return result


def worthwhile(spans, shared: int, history: int, current: bool) -> bool:
    """spans 来自 gaps。shared 是人设、规则和工具，history 是对话历史，都是估算的 token 数。"""
    if len(spans) < MIN_GAPS:
        return False
    saved = 0.0
    cost = len(spans) * PER_TURN * (WRITE_LONG - WRITE)
    for seconds, warm in spans:
        if seconds > LONG:
            cost += (shared + history) * (WRITE_LONG - WRITE)
        elif seconds > SHORT:
            saved += (history if warm else shared + history) * (WRITE - READ)
    return saved > cost * (OFF if current else ON)


async def choose(host, sid: str, shared: int, history: int) -> bool:
    """只读这个账号自己的发言时间，十分钟查一次库。读不到就用 30 分钟。"""
    now = time.time()
    state = host.__dict__.setdefault("_cache_ttl", {"ts": 0.0, "rows": [], "long": {}, "due": {}})
    if now < state["due"].get(sid, 0):
        return state["long"].get(sid, False)
    if now - state["ts"] >= _REFRESH:
        rows = await host.db.run(host.db.bot_times, now - DAYS * 86400)
        # 读到了才记时间：几个群同时来时各查各的，谁也不会拿着空记录下结论。
        state["rows"], state["ts"] = [(str(r["sid"]), float(r["ts"])) for r in rows], now
    long = worthwhile(gaps(state["rows"], sid), max(int(shared or 0), 0), max(int(history or 0), 0),
                      state["long"].get(sid, False))
    state["long"][sid], state["due"][sid] = long, now + _REFRESH
    for name in ("long", "due"):
        while len(state[name]) > 512:
            state[name].pop(next(iter(state[name])))
    return long
