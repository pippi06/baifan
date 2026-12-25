"""群里刚才的话「往后追加」：新出现的几句存进对话历史，以后不再每轮重发。默认关。

原来每次回复都在当轮临时现场里重发「群里刚才」，每轮按原价计费。开了以后，上次她回复之后新出现的群消息
作为这一轮用户消息里会存进历史的一段（下面叫一截），排在临时现场前面。下一轮前面整段一字不差，按缓存价读。

带哪几条仍由原来的取法定（条数、预算、谁看得见谁的话），这里只决定每一条放在哪：
  已经在历史某一截里的            不再带
  上次追加之后、她这轮要回的那句之前的  追加进历史（划算才追加，见 worth）
  其余的                      照旧放在当轮临时现场
所以原来会带的每一条，开了以后都还在，只是换了位置。

历史里的一截以宿主实际给的对话历史为准，不靠自己记「上次追加到哪」：没回成、没存上、重置会话、宿主截断，
下一轮看到历史里没有，自然重新算。每一截对应哪几条消息编号存在 kv 里（只有编号，没有正文），重载后接着用；
对不上编号的一截（备份恢复、别人伪造的）由 strip_old_blocks 清掉，不会发给模型。

改历史会断一次缓存，只在这些时候改：有一条撤回了、被忘掉了、触发过审核、冒出同名的人；
或者缓存反正要重写（历史重切、隔太久过期），这时把旧的几截整个收掉，从最近几句重新开始。
改的是宿主保存的历史本身，和 strip_old_blocks 一样由宿主照常存回去。

一截用 <群聊现场> 包着：2.9.22 和关掉开关以后，strip_old_blocks 会当成残留的旧现场自动清掉。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime

from astrbot.api import logger

from .. import cache_ttl, memory, mend, recall, tells
from . import budget as budgeting
from ..search_reply import compact_history
from .pictures import ATTACHED, EARLIER
from .round_settings import ReplySettings, use_settings
from .state import EXTRA_IDS

CONF, BOOK = "bf_carry", "bf_carry:"  # 设置；每一截的编号
EXTRA, NOTE = "bf_carry_turn", "bf_carry_note"
HEAD, CLOSE = budgeting.CARRIED, budgeting.CARRIED_END
is_part = budgeting.is_carried
_LEFT_OUT = re.compile(r"〔中间还有 \d+ 条没带〕")
_STAMP = re.compile(r"(\d\d:\d\d|〃) ")
_TAG = re.compile(r"<(?=/?[A-Za-z_\u4e00-\u9fff])")
CALLS, MIN_CALLS = 8, 5  # 看最近几次她开口之间隔了多少句、多久
SCAN = 400
PER_TURN = 90  # 历史还短时，一问一答按这么多 token 估离历史重切还有几轮
MARGIN = 0.9  # 省不到一成就不追加
# 只在读缓存很便宜、写缓存不加价的线路上追加（眼下是 DeepSeek）。别家读一次要一成、有的写入还加价，
# 几百种节奏算下来平均不省，常有人撤回的群还更贵：撤回一条，历史就要从那里起重写。
RATE_MAX = (0.05, 1.0)
# 没有写明的线路按多久算过期。宁可当作还在：误判成过期会白白重写一遍历史，误判成还在只多带几句。
_LIFE = {"deepseek": 86400.0}
_LIFE_OTHER = 3 * 3600.0
# 相对普通输入的倍数：（读缓存, 写缓存）。财务里填了这个型号的单价时按填的算。
_RATE = {"deepseek": (0.03, 1.0), "gemini": (0.1, 1.0), "gpt": (0.1, 1.25), "custom": (0.1, 1.25)}
_FLOOR = {"deepseek": 64, "gemini": 4096}  # 开头不到这么多 token 时，服务商根本不缓存
CODES = ("good", "none", "rate", "hot", "cold", "full", "small", "few")


# ---------- 设置 ----------

def conf(brain) -> dict:
    state = brain.__dict__.get("_carry_state")
    if state is None:
        on, groups = False, []
        try:
            saved = json.loads(brain.db.kv_get(CONF, "") or "{}")
            on = saved.get("on") is True
            groups = [g for g in saved.get("groups") or () if isinstance(g, str) and g]
        except (AttributeError, TypeError, ValueError):
            pass
        state = brain.__dict__["_carry_state"] = dict(on=on, groups=groups, books={}, last={}, seen={}, wants={})
    return state


def configure(brain, on: bool, groups) -> None:
    """groups 为空就是所有群。先写库再换内存里的。"""
    state, groups = conf(brain), sorted(set(groups))
    brain.db.kv_set(CONF, json.dumps(dict(on=bool(on), groups=groups)))
    state.update(on=bool(on), groups=groups)


def chosen(brain, gid: str) -> bool:
    state = conf(brain)
    return bool(gid) and state["on"] and (not state["groups"] or gid in state["groups"])


def host_limits(brain, umo, provider, budget: int) -> str:
    """宿主自己管历史的方式和这种写法合不来时返回原因。"""
    try:
        agent = brain.context.get_config(umo=umo).get("agent") or {}
        rules = (agent.get("config") or {}).get("compression") or {}
        turns = rules.get("max_turns", -1)
        if type(turns) is int and 0 < turns < 20:
            return "turns"  # 每一两轮就从前面砍一次，前面那段永远接不上
        if rules.get("overflow_strategy") == "llm_compress":
            # 宿主会把旧对话写成总结。总结里的话没法再单独去掉，所以要保证追加的几截轮不到被总结。
            size = (getattr(provider, "provider_config", None) or {}).get("max_context_tokens") or 0
            size = size if type(size) is int and size > 0 else int(rules.get("fallback_max_tokens", 128000))
            # 宿主约八成满时动手，留下最近一小段原文。发出去的历史最多是额度的两倍，再加追加的几截。
            if float(rules.get("keep_recent_ratio", 0.15)) * 0.8 * size < 3 * budgeting.history_allowance(budget, True):
                return "summary"
    except (AttributeError, TypeError, ValueError):
        pass
    return ""


# ---------- 历史里的一截 ----------

def bare(message):
    """去掉追加的几截之后的这条消息。没有就是原对象。算历史长度、认历史起点都看它，追加不影响对话本身留多少轮。"""
    body = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if not isinstance(body, list) or not any(map(is_part, body)):
        return message
    return budgeting._replace(message, "content", [p for p in body if not is_part(p)])


def hide(messages):
    out = [bare(m) for m in messages]
    return out if any(a is not b for a, b in zip(out, messages)) else messages


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def _safe(text: str) -> str:
    """群友的话里写着像标签的东西时换成全角，免得从这一截里「跑出来」。"""
    return _TAG.sub("＜", text)


def _said(line: str) -> str:
    return line.partition(": ")[2]


@dataclass(eq=False)
class Piece:
    at: int  # 在第几条消息里
    text: str
    ids: list
    lines: list
    front: str  # 几行正文之前的部分，含「中间还有几条没带」

    def join(self) -> str:
        return self.front + "\n".join(self.lines) + CLOSE

    def drop(self, spots) -> None:
        """去掉几行。被去掉的那行带着时间、后面用〃接着的，把时间交给下一行。"""
        lines, stamp, last = [], "", ""
        for i, line in enumerate(self.lines):
            m = _STAMP.match(line)
            if m and m[1] != "〃":
                stamp = m[1]
            if i not in spots:
                lines.append(stamp + line[1:] if m and m[1] == "〃" and stamp != last else line)
                last = stamp
        self.ids = [x for i, x in enumerate(self.ids) if i not in spots]
        self.lines = lines


def _parse(at: int, text: str, ids) -> Piece | None:
    if not text.endswith(CLOSE):
        return None
    rows = text[:-len(CLOSE)].split("\n")
    if not ids or len(rows) < len(ids) + 2:
        return None
    lines = rows[-len(ids):]
    front = rows[:-len(ids)]
    if len(front) > 3 or len(front) == 3 and not _LEFT_OUT.fullmatch(front[2]):
        return None
    return Piece(at, text, list(ids), lines, "\n".join(front) + "\n")


@dataclass(eq=False)
class Turn:
    """这一轮的「往后追加」。aside：这个人单独关了动态预算，或设成不带群聊，他这一轮照原来的写法，
    历史里的几截不发也不加。"""

    sid: str
    aside: bool = False
    pieces: list = field(default_factory=list)
    rows: dict = field(default_factory=dict)  # 库内编号 → 库里那一行
    known: set = field(default_factory=set)   # 历史里认得出的几截原文，清理旧现场时跳过
    newer: list = field(default_factory=list)  # 上次追加之后群里说过的（编号），数「中间还有几条没带」
    pending: int = 0  # 还排着队、会单独回的最早一条
    pace: float = 0.0
    alive: float = 1.0
    calls: int = 0
    rate: tuple = (1.0, 1.0)
    stretch: bool = False  # 缓存时长之后可能自动拉长（GPT 的 12 小时档），不能指望它过期时顺便收掉
    floor: int = 1024
    room: int = 0  # 几截合起来最多多少 token
    most: int = 1  # 她平常一次带几句
    wanted: list = field(default_factory=list)  # 这一轮带哪几句
    touchy: set = field(default_factory=set)  # 群里有人让忘掉的事，不存：换他来问时又得从历史里摘掉，整段缓存白写
    text: str = ""
    ids: list = field(default_factory=list)
    note: dict = field(default_factory=dict)

    @property
    def people(self) -> list:
        held = self.held
        return [(r["uid"], r["name"]) for r in self.rows.values() if not r["is_bot"] and r["id"] in held]

    @property
    def held(self) -> dict:
        return {i: line for p in self.pieces for i, line in zip(p.ids, p.lines)}

    def weigh(self, count) -> int:
        return sum(count(p.text) for p in self.pieces)

    def clear(self, req) -> None:
        """缓存反正要重写：旧的几截都收掉，从最近几句重新开始。"""
        if self.pieces:
            req.contexts = hide(req.contexts)
            self.pieces, self.rows = [], {}


def _edit(req, pieces) -> None:
    """把改过的几截写回对话历史。不改原来的对象。"""
    texts = {}
    for p in pieces:
        texts[p.at, p.text] = p.text = p.join() if p.ids else ""
    contexts = list(req.contexts)
    for at in {at for at, _ in texts}:
        body = []
        for part in contexts[at]["content"]:
            new = texts.get((at, part.get("text"))) if is_part(part) else None
            if new is None:
                body.append(part)
            elif new:
                body.append({**part, "text": new})
        contexts[at] = {**contexts[at], "content": body}
    req.contexts = contexts


# ---------- 每轮开始 ----------

async def begin(brain, event, req, gid: str, uid: str, sid: str, now: float):
    """整理对话历史之前调。返回历史里认得出的几截原文（清理旧现场时跳过）；没开、用不了时返回空，历史照旧清理。"""
    event.set_extra(EXTRA, None)
    event.set_extra(NOTE, None)
    if not chosen(brain, gid) or not hasattr(req, "extra_user_content_parts") or not isinstance(req.contexts, list):
        return ()
    provider = brain._budget_provider(event)
    if block(brain, gid, event.unified_msg_origin, provider, brain._history_cache_active(event), brain._group_settings()):
        return ()
    turn = Turn(sid, aside=min(brain.ci("context", "budget_tokens", 0, gid=gid, uid=uid),
                               brain.ci("context", "transcript_lines", 15, gid=gid, uid=uid)) <= 0)
    book = await _book(brain, sid)
    found, lost = [], []
    kept = recall.strip(req.contexts, event.get_extra(recall.EXTRA_CUTS))
    shown = {str(p.get("text")) for m in kept for p in _parts(m) if is_part(p)}
    start = mend.floor_at(sid, req.contexts)
    for at, message in enumerate(req.contexts):
        for part in _parts(message):
            if not is_part(part):
                continue
            entry = book.get(_digest(part["text"]))
            piece = _parse(at, part["text"], entry[0]) if entry else None
            if piece is None:
                continue
            (found if at >= start and piece.text in shown else lost).append(piece)
    last = conf(brain)["last"].get(sid) or max((e[1] for e in book.values()), default=0.0)
    conf(brain)["last"][sid] = now
    turn.pieces = found
    ids = [i for p in found for i in p.ids]
    base = max(ids or [i for past, _ in book.values() for i in past], default=0)
    rows, turn.newer, calls = await brain.db.run(_load, brain, sid, uid, ids, base)
    turn.rows = rows
    profile, turn.rate, life = line(brain, provider, gid)
    if lost or found and now - last > life:
        for p in lost:
            p.ids = []
        _edit(req, lost)
        if now - last > life:
            turn.clear(req)
    if turn.pieces:
        await _tidy(brain, sid, req, turn, now, event.get_extra(EXTRA_IDS) or ())
    turn.most = _most(brain, sid, brain._group_settings())
    turn.pace, turn.alive, turn.calls = _pace(calls, life, turn.most)
    turn.floor, turn.stretch = _FLOOR.get(profile, 1024), profile == "gpt"
    turn.pending = min((p.mid for (g, _), w in brain._gwait.items() if g == gid
                        for p in w.parts if not p.taken), default=0)
    turn.known = {p.text for p in turn.pieces}
    event.set_extra(EXTRA, turn)
    return turn.known


def block(brain, gid: str, umo, provider, cached: bool, group) -> str:
    """这个群用不了的原因，能用时为空。历史是全群共用的，设置按群级取（group），不随发言人变。"""
    with use_settings(group):
        if not (brain.cb("context", "inject_transcript", True, gid=gid)
                and brain.ci("context", "transcript_lines", 15, gid=gid) > 0):
            return "off"
        budget = brain.ci("context", "budget_tokens", 0, gid=gid)
    if budget <= 0:
        return "budget"
    return host_limits(brain, umo, provider, budget) if cached else "cache"


def _parts(message):
    body = message.get("content") if isinstance(message, dict) and message.get("role") == "user" else None
    return [p for p in body if isinstance(p, dict)] if isinstance(body, list) else ()


def _most(brain, sid: str, group) -> int:
    """她一次带几句群聊。多数一句话自己就说清楚了，只带几句；短的、要靠前文的带得多。按最近几轮实际带的平均。

    群里刚开始说话、还没攒够几句时，按「一句话自己说清楚」那档算。"""
    with use_settings(group):
        gid = sid[2:]
        least = max(min(budgeting.scene_limits(max(brain.ci("context", "budget_tokens", 0, gid=gid), 1))[0],
                        brain.ci("context", "transcript_lines", 15, gid=gid)), 1)
    recent = [max(n, least) for n in conf(brain)["wants"].get(sid, ())]
    return round(sum(recent) / len(recent)) if recent else least


async def _book(brain, sid) -> dict:
    """{指纹: (编号, 追加的时间)}。两周前的不留：早就不在历史里了。"""
    books = conf(brain)["books"]
    if sid not in books:
        saved, book, stale = await brain.db.run(brain.db.kv_prefix, BOOK + sid + ":"), {}, []
        for key, raw in saved.items():
            try:
                ids, ts = json.loads(raw)
                if time.time() - ts > 14 * 86400:
                    raise ValueError
                book[key.rpartition(":")[2]] = ([int(i) for i in ids], float(ts))
            except (TypeError, ValueError):
                stale.append(key)
        if stale:
            await brain.db.run(brain.db.kv_delete, stale)
        books[sid] = dict(sorted(book.items(), key=lambda item: item[1][1]))
    return books[sid]


async def _write(brain, sid, text, ids, now) -> None:
    """先记下编号再发请求：哪怕发到一半停了，下次也认得出历史里这一截是谁的话。"""
    book = await _book(brain, sid)
    book[_digest(text)] = (list(ids), now)
    await brain.db.run(brain.db.kv_set, BOOK + sid + ":" + _digest(text), json.dumps([list(ids), int(now)]))
    if len(book) > 240:
        old = list(book)[:len(book) - 160]
        for key in old:
            del book[key]
        await brain.db.run(brain.db.kv_delete, [BOOK + sid + ":" + key for key in old])


def _load(brain, sid, uid, ids, base):
    """（同步，放线程里跑）这几截里现在还能给这个人看的行、上次追加之后的编号、最近的说话节奏。"""
    db, rows = brain.db, []
    for n in range(0, len(ids), 500):
        part = ids[n:n + 500]
        rows += db._all(f"SELECT * FROM messages WHERE sid = ? AND id IN ({','.join('?' * len(part))})", (sid, *part))
    barred = mend.barred_lines(sid)
    rows = brain._visible_history([r for r in rows if r["id"] not in barred], uid)
    newer = [r["id"] for r in db._all("SELECT id FROM messages WHERE sid = ? AND id > ? AND is_bot = 0 AND to_bot = 0 "
                                      "ORDER BY id DESC LIMIT 5000", (sid, base))] if base else []
    return {r["id"]: r for r in rows}, newer, scan(db, sid)


def scan(db, sid):
    return db._all("SELECT id, ts, uid, is_bot, to_bot FROM messages WHERE sid = ? ORDER BY id DESC LIMIT ?", (sid, SCAN))


def _pace(rows, life, most):
    """最近几次开口之间平均新出现几句（最多按她一次带的条数算）、有几成没隔到缓存过期、看了几次。rows 从新到旧。"""
    counts, spans, n, ts = [], [], 0, None
    for r in rows:
        if r["is_bot"]:
            if r["uid"] == "note" or ts is not None and ts - r["ts"] < 20 and not n:
                continue  # 水群榜备注，或一次回复分成的几条
            counts.append(min(n, most))
            if ts is not None:
                spans.append(ts - r["ts"] <= life)
            n, ts = 0, r["ts"]
            if len(counts) > CALLS:
                break
        elif not r["to_bot"]:
            n += 1
    alive = sum(spans) / len(spans) if spans else 0.0
    return sum(counts) / len(counts) if counts else 0.0, alive, len(spans)


def line(brain, provider, gid: str) -> tuple[str, tuple, float]:
    """这条线路的（缓存专项, (读, 写) 相对普通输入的倍数, 缓存大约留多久）。"""
    try:
        profile = str(brain.cache_policies.profile(provider))
    except AttributeError:
        profile = ""
    read, write = _RATE.get(profile, (0.1, 1.25))
    conf_ = getattr(provider, "provider_config", None) or {}
    try:
        pid, model = str(conf_.get("id") or ""), str(provider.get_model() or "")
        if profile == "deepseek" and "flash" in model.lower():
            read = 0.02
        price = max((p for p in brain.finance._config["prices"] if p["provider"] == pid and p["model"] == model and p["input"]),
                    key=lambda p: p["effective"], default=None)
        if price and price["read"] is not None:
            read = price["read"] / price["input"]
            write = price["write"] / price["input"] if price["write"] and profile == "gpt" else write
    except (AttributeError, KeyError, TypeError):
        pass
    if profile == "gpt":
        long = ((brain.__dict__.get("_cache_ttl") or {}).get("long") or {}).get("g:" + gid)
        return profile, (read, write * 2 if long else write), cache_ttl.LONG if long else cache_ttl.SHORT
    if profile == "custom":
        got = brain.cache_policies.effective(provider, brain.cache_defaults())
        if not got["history"]:
            return profile, (1.0, 1.0), 300.0  # 历史没打标记，存进去的每轮都按原价
        short = "5m" in (got["system_ttl"], got["history_ttl"])
        return profile, (read, 1.25 if short else 2.0), 300.0 if short else 3600.0
    return profile, (read, write), _LIFE.get(profile, _LIFE_OTHER)


async def _tidy(brain, sid, req, turn, now, mine) -> None:
    """撤回、遗忘、审核过的、重复追加的从历史里去掉那一行。没有要改的一个字都不动。

    mine 是这一轮要回的几条：排着队时别人那轮可能已经把它当闲聊存进去了，现在它就是提问本身。"""
    changed, seen = [], set(mine)
    for p in turn.pieces:
        spots = {i for i, x in enumerate(p.ids) if x not in turn.rows or x in seen}
        seen.update(p.ids)
        dirty = bool(spots)
        for i, x in enumerate(p.ids):
            if x in turn.rows and turn.rows[x]["text"] == recall.TEXT and _said(p.lines[i]) != recall.TEXT:
                p.lines[i], dirty = p.lines[i].partition(": ")[0] + ": " + recall.TEXT, True
        if spots:
            p.drop(spots)
        if dirty:
            changed.append(p)
    if changed:
        _edit(req, changed)
        turn.pieces = [p for p in turn.pieces if p.ids]
        for p in changed:
            if p.ids:
                await _write(brain, sid, p.text, p.ids, now)
        logger.info(f"[白饭] {sid} 历史里的群聊记录有 {len(changed)} 段改过（撤回、遗忘或重复）")


def people(event) -> list:
    turn = event.get_extra(EXTRA)
    return turn.people if turn is not None else []


async def screen(brain, event, rows) -> None:
    """群里别人还看得见、但群里有谁让忘掉过的那几句。照原来的写法临时带，不进全群共用的历史。"""
    turn = event.get_extra(EXTRA)
    if turn is not None and rows:
        # 不写是谁说的，就按摘要的规矩：群里任何一个人让忘掉的都算
        plain = [dict(id=r["id"], sid=r["sid"], text=r["text"]) for r in rows]
        kept = await brain.db.run(brain._visible_history, plain)
        turn.touchy = {r["id"] for r in plain} - {r["id"] for r in kept}


async def relabel(brain, event, req, twins, now) -> None:
    """后来冒出同名的人：之前没标 QQ 号的那几行补上，免得把两个人当成一个。"""
    turn = event.get_extra(EXTRA)
    if turn is None or not twins:
        return
    changed = []
    for p in turn.pieces:
        dirty = False
        for i, x in enumerate(p.ids):
            row, line = turn.rows[x], p.lines[i]
            who = _safe(memory.display_name(row["name"]))
            at = _STAMP.match(line).end() if _STAMP.match(line) else 0
            if (not row["is_bot"] and memory.display_name(row["name"]) in twins and line.startswith(who, at)
                    and not line.startswith("(QQ", at + len(who))):
                p.lines[i], dirty = f"{line[:at + len(who)]}(QQ{row['uid']}){line[at + len(who):]}", True
        if dirty:
            changed.append(p)
    if changed:
        _edit(req, changed)
        for p in changed:
            await _write(brain, turn.sid, p.text, p.ids, now)


# ---------- 放在哪 ----------

def worth(n: int, size: float, wrap: int, turn, turns: float) -> tuple[int, str]:
    """新出现了 n 句，现在把其中最近的几句存进历史划不划算。返回（存几句, 原因）。

    size 平均一句多少 token，wrap 外面包着的说明多少 token，turns 离历史重切还有几轮。
    存：连同说明按写入价付一次，之后每轮按读取价付，直到历史重写。
    不存：每轮按原价付，直到被新话挤出「最近几句」。后面来的话越多，它留得越短，越不值得存。
    攒几句一起存能省下说明那点钱，但等着的时候每轮要多付一次，best 是两边正好抵平的句数。"""
    read, write = turn.rate
    if read > RATE_MAX[0] or write > RATE_MAX[1]:
        return 0, "rate"
    if turn.calls < MIN_CALLS:
        return 0, "few"
    cost = write + read * turns
    if turn.alive < 1:
        turns = min(turns, turn.alive / (1 - turn.alive))
        if not turn.stretch:
            cost = write + read * turns
    pace, most = max(turn.pace, 0.5), turn.most

    def gain(count):
        # 后面已经有 j 句时，这一句还会留在「最近几句」里几轮。至少是这一轮。
        stays = (max(min((most - j) / pace, 1 + turns), 1) for j in range(count))
        return sum(times * MARGIN - cost for times in stays) * size - wrap * cost

    keep = max(range(1, most + 1), key=gain)
    if gain(keep) <= 0:
        return 0, "cold" if turn.alive < 0.6 else "hot"
    best = (2 * pace * wrap * cost / max(size, 1)) ** 0.5
    keep = max(range(1, min(n, most) + 1), key=gain)
    if n < min(best, most) or gain(keep) <= 0:
        return 0, "small"
    return keep, "good"


def place(turn, piece, mine, count, turns: float, base: int, zone) -> None:
    """预算选好「群里刚才」留哪几行之后调。把已经在历史里的去掉，新的决定要不要追加。"""
    if turn.aside:
        return
    held = turn.weigh(count)
    rows = turn.wanted = list(piece.source[-piece.kept:]) if piece is not None and piece.kept else []
    turn.note = dict(held=held, shown=len(turn.held), new=0, code="none")
    if not rows or piece.text != piece.draw(rows):
        return  # 没有，或者只剩节选的一条：照旧放临时现场
    have = turn.held
    lines = {r["id"]: _safe(piece.draw([r]).partition("\n")[2]) for r in rows}

    def seen(r):
        old = have.get(r["id"])
        now = lines[r["id"]]
        # 图片后来识别出来了、她那句的标注变了：历史里那份说得不如现在全，这一轮临时再给一次
        return old is not None and (_said(old) == _said(now) or EARLIER in now)

    last = max(have, default=0)
    stop = min([i for i in (*mine, turn.pending) if i] + [r["id"] for r in rows if ATTACHED in lines[r["id"]]],
               default=float("inf"))
    fresh = [r for r in rows if last < r["id"] < stop and lines[r["id"]]
             and r["id"] not in turn.touchy and not _passing(r, lines[r["id"]])]
    if fresh:
        size = count("\n".join(lines[r["id"]] for r in fresh))
        keep, code = worth(len(fresh), size / len(fresh), count(HEAD + CLOSE) + 4, turn, turns)
        fresh = fresh[-keep:] if keep else []
        text = _compose(turn, piece, fresh, zone) if fresh else ""
        size = count(text)
        if base < turn.floor:
            code = "small"
        elif held + size > turn.room:
            code = "full"
        turn.note["code"] = code
        if code == "good" and text:
            turn.text, turn.ids = text, [r["id"] for r in fresh]
            turn.note.update(new=len(fresh), tokens=size)
        else:
            fresh = []
    taken = {r["id"] for r in fresh}
    rest = [r for r in rows if r["id"] not in taken and not seen(r)]
    if len(rest) != len(rows):
        piece.text = piece.draw(rest) if rest else ""
        piece.tokens = count(piece.text) if piece.text else 0


def _passing(row, line) -> bool:
    """只该看见一会儿的，不存，跟原来一样从「最近几句」里自己滚出去：
    有人写了她的标记（在历史里待多久，她的标记就多久不算数）；要出处的那一轮才带着网址的她的旧回复。"""
    return tells.planted(line) or bool(row["is_bot"]) and compact_history(row["text"]) != row["text"]


def _compose(turn, piece, fresh, zone) -> str:
    lines = _safe(piece.draw(fresh).partition("\n")[2]).split("\n")
    if len(lines) != len(fresh):
        return ""
    skipped = sum(i < fresh[0]["id"] for i in turn.newer)
    day = datetime.fromtimestamp(fresh[0]["ts"], zone).strftime("%m-%d")
    front = HEAD + day + "）\n" + (f"〔中间还有 {skipped} 条没带〕\n" if skipped else "")
    return front + "\n".join(lines) + CLOSE


async def commit(brain, event, now) -> str:
    """现场排好、放进请求之前调。返回要存进历史的那一截，没有就是空。"""
    turn = event.get_extra(EXTRA)
    if turn is None:
        return ""
    state = conf(brain)
    if turn.wanted:
        recent = state["wants"].setdefault(turn.sid, [])
        recent.append(len(turn.wanted))
        del recent[:-CALLS]
    if turn.note:
        event.set_extra(NOTE, dict(turn.note))
        codes = state["seen"].setdefault(turn.sid, [])
        codes.append(turn.note["code"])
        del codes[:-20]
    if turn.text:
        await _write(brain, turn.sid, turn.text, turn.ids, now)
    return turn.text


# ---------- 面板 ----------

def forecast(brain, gid: str, umo, provider) -> dict:
    """（同步）这个群眼下合不合适，和真正回复时同一条规则。code 见 CODES 和 block。"""
    group = ReplySettings.capture(brain, gid, "")
    if provider is None:
        return dict(code="noline")
    profile, rate, life = line(brain, provider, gid)
    if reason := block(brain, gid, umo, provider, bool(getattr(brain, "cache_active", False)) and profile != "host", group):
        return dict(code=reason)
    budget = max(int(group.get("context", "budget_tokens", 0)), 1)
    most = _most(brain, "g:" + gid, group)
    pace, alive, calls = _pace(scan(brain.db, "g:" + gid), life, most)
    # 历史重切之后会从低处慢慢涨到额度，取中间
    boost, low = budgeting.tuning(profile)
    turns = budgeting.history_allowance(budget, True) * boost * (1 - low) / 2 / PER_TURN
    code = worth(most, 18, 36, Turn("g:" + gid, pace=pace, alive=alive, calls=calls, rate=rate, most=most, stretch=profile == "gpt"), turns)[1]
    return dict(code=code, pace=round(pace, 1), most=most, calls=calls)
