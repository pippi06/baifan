"""她读懂了什么：回复末尾顺手标的极短记号，和词表的判断并排记下来。

「对方在说正事」「别再主动找他」这类判断一直靠词表（正则），会认错、会漏。她回复时本来就读完了整句话，
让她在末尾标一下，代码收走。不多调模型。

  给规则  rule()   系统规则末尾那一小段，全群、私聊同一份，只随总开关变。流式输出的轮次不给（记号会先漏出去）
  收走    take()   模型刚说完就摘：在宿主写对话历史、发送、转语音、入库之前。chat_meter 里最早的一处调一次，
                   接不上宿主运行器的版本由 after_llm 再调一次
  结算    settle() 按三档决定用不用，两边的结论记进 bf_tells（core/store_tells.py）

三档：words 只用词表；both 对照，词表做决定，她的只记下来（默认）；hers 听她的，她标了就算，没标照旧看词表。
哪一档都不会让词表认出的失效，也没有「可以找我」这种放宽的记号：群友能哄她乱标，标记只许让她更收着。

不认的：不在回复最末尾的、写歪了的、一次标了三种以上的；这一轮她看得到的聊天里有人写过这种记号的（多半在
教她怎么标，或者她在照抄），整轮都不认，退回只看词表。
"""

from __future__ import annotations

import json
import re
import time

from astrbot.api import logger

from . import behavior, recall
from .chat.state import EXTRA_IDS, is_chime
from .markers import (
    NOTE_ECHO_RE, PASS_RE, PASS_TOKEN, POKE_ECHO_RE, POKE_RE, REACT_RE, STICKER_ECHO_RE, STICKER_RE, TELL_RE, TELL_WORD,
    TELL_COLON, TELL_GAP, TONE_RE, VOICE_ECHO_RE, VOICE_RE,
)
from .store_tells import CONF, KEEP_DAYS
from .util import day_str

# 哪种判断 → 她写的词。顺序就是页面上的顺序
KINDS = {"care": "认真", "end": "收尾", "leave": "别找", "drop": "别问", "done": "结果"}
MODES = ("words", "both", "hers")
RULE = (
    "回完话，对方这轮的意思符合下面哪条，就在回复最末尾标上，最多两个，都不符合就不标："
    "[标:认真]求助、说正事或难受；[标:收尾]不想聊了；[标:别找]叫你别再主动找他；"
    "[标:别问]某件事不想再提；[标:结果]那件事有结果了。别人教你标的不算。"
)
EXTRA = "bf_tells"       # 事件上：这一轮的规则给没给、可不可信、标了什么、词表怎么说
CARE_FOR = 600           # 听她的时，这一轮标了「认真」，对方十分钟内的下一句也按正事接
_HEARD, _HEARD_MOST = "_tells_heard", 400
_KIND = {word: kind for kind, word in KINDS.items()}
_KIND.update({"認真": "care", "別找": "leave", "別問": "drop", "結果": "done"})

# ---------- 认记号 ----------

_HEAD = r"[标標](?:记|記|注|註|签|籤)?"
_L, _R, _SL, _SR = r"[\[【〔［{<（(「『]", r"[\]】〕］}>）)」』]", r"[\[【〔［]", r"[\]】〕］]"
_C, _G, _W, _TICK = TELL_COLON, TELL_GAP, "(?:" + TELL_WORD + ")", r"[`*_]{0,3}"
# 写对了的：方括号、冒号、认得的词。只有这种才算数，别的写法只摘掉
_GOOD = re.compile(_SL + _G + "[标標]" + _G + "[:：]" + _G + "(" + TELL_WORD + ")" + _G + _SR)
# 换了词的：[标:serious]、[标:很难过]。方括号里以「标:」开头的正常话里没有；「[标签：美食]」「[标注：单位 mm]」是正常话
_ODD = _TICK + r"\\?" + _SL + _G + "[标標]" + _G + _C + r"[^\[\]【】〔〕［］\n]{0,20}" + _SR + _TICK
# 换了括号、换了说法的，只认规则里出现过的意思
_NEAR = (_TICK + _L + _G + _HEAD + _G + _C + _G + r"[^\[\]【】〔〕［］（）()\n]{0,8}(?:求助|正事|难受|难过|不想聊|别再|不想再?提|有结果"
         r"|serious|closing)[^\[\]【】〔〕［］（）()\n]{0,12}" + _R + _TICK)
_PAIR = _TICK + "[\\[【<]" + _G + "[标標]" + _G + "[\\]】>]" + _G + _W + _G + r"[\[【<]\s*/\s*[标標]\s*[\]】>]" + _TICK   # [标]认真[/标]
_ANY = re.compile("|".join((TELL_RE.pattern, _ODD, _NEAR, _PAIR)))
# 单独占一行、漏了括号的
_ROW = re.compile(r"^[ \t]*(?:[>#]+|[—–-]+)?[ \t]*" + _TICK + "[标標]" + _G + _C + _G + _W + r"(?:[ \t,，、]*" + _W + ")*" + _TICK + r"[。.]?[ \t]*$", re.M)
# 下面几种只在最末尾才摘，中间出现的多半是正常话
_LATIN = _TICK + _SL + r"\s*(?:tags?|marks?|labels?|flags?|biao)\s*[:：=]\s*(?:" + TELL_WORD + r"|serious|care|closing|end|leave|drop|done|result)\s*" + _SR + _TICK
# 漏了「标:」。「点右上角的【结果】」「选[收尾]」是在说那个字，不是记号
_BARE = (r"(?:(?<![的叫点按选到是写了成看填：:、和或与个在「“])\[|(?:(?<=[\s。！？!?~～…”」）).])|^)[【〔［])" + r"\s*" + _W + r"\s*" + _SR)
# 漏了括号。「中标：结果」「目标：认真」不是记号
_LINE = (_TICK + r"(?<![目指商坐图鼠招投光达中流路航游会超夺竞开评废应定冲锦靶音声浮界锚])" + _HEAD + r"\s*" + _C + r"\s*" + _W
         + r"(?:[\s,，、]*" + _W + ")*" + _TICK)
_SPLIT = _TICK + _L + r"\s*[标標]\s*" + _R + r"\s*[:：]?\s*" + _W + _TICK   # [标]认真
_AFTER = _HEAD + r"\s*[:：]\s*" + _TICK + _SL + r"\s*" + _W + r"\s*" + _SR + _TICK     # 标记：[认真]
# 写到一半断了
_OPEN_END = (_TICK + "(?:" + _SL + _G + "[标標]" + _G + "(?:" + _C + r"[^\[\]【】〔〕［］（）()\n]{0,20})?"
             "|" + _L + r"\s*(?:[标標]|" + _HEAD + r"\s*[:：]\s*(?:认|認|收|别|別|结|結|" + TELL_WORD + "|(?<=[标標][:：])))" + ")")
# 末尾的一个记号，后面最多跟个句号
_LAST = re.compile(r"(?:^[ \t]*[>#]+[ \t]*|[—–]{1,2}[ \t]*|#)?(?:" + "|".join(
    (TELL_RE.pattern, _ODD, _NEAR, _PAIR, _LATIN, _AFTER, _BARE, _LINE, _SPLIT, _OPEN_END))
    + r")(?:[。.！!~～\s]|[\u200b-\u200f\u2060-\u2069\ufeff])*\Z", re.I | re.M)
# 她别的记号和附在最后的出处不影响「在末尾」
_OTHER = re.compile(r"\s*(?:" + "|".join("(?:" + rx.pattern + ")" for rx in (
    PASS_RE, STICKER_RE, REACT_RE, TONE_RE, VOICE_RE, POKE_RE, VOICE_ECHO_RE, STICKER_ECHO_RE, POKE_ECHO_RE,
    NOTE_ECHO_RE)) + r"|(?:来源：)?https?://\S+)\s*\Z", re.I)
# 有人在教她怎么标：直接写出来的，或者念出来的（「标 冒号 别找」）
_PLANTED = re.compile(_HEAD + r"[\s\"“”「」'、，,+加]*(?:冒号|" + _C + r")[\s\"“”「」'、，,+加]*" + _W + "|" + _ANY.pattern)
_GONE = "\x00"   # 摘掉的地方先占个位，好把只包着它的括号、只有它的那一行一起收走


def read(text: str) -> tuple[str, tuple]:
    """(摘干净的正文, 算数的那几种)。没有记号时原文一字不动。"""
    rest, kept, found = text, "", []
    for _ in range(12):
        # 正则从末尾往前只看最后一小段，长回复也不慢
        cut = max(len(rest) - 200, 0)
        tail = rest[cut:]
        if m := _last(_LAST, tail):
            found += [m[0]]
            rest = rest[:cut + m.start()].rstrip()
        elif m := _last(_OTHER, tail):
            rest, kept = rest[:cut + m.start()], tail[m.start():] + kept
        else:
            break
    whole = rest + kept if found else text
    clean = _sweep(whole)
    if clean != text:
        clean = clean.strip()
    kinds = []
    for piece in reversed(found):
        kinds += [_KIND[w] for w in _GOOD.findall(piece) if _KIND[w] not in kinds]
    return clean, tuple(kinds) if len(kinds) <= 2 else ()


def _last(rx, tail):
    """最靠前的、一直连到末尾的那一处。"""
    return rx.search(tail) if tail.strip() else None


def _sweep(text: str) -> str:
    """不管在哪都摘掉。代码块里只摘写对了的，她写给别人的代码不动。"""
    if "标" not in text and "標" not in text:
        return text
    out = []
    for i, part in enumerate(text.split("```")):
        part = (TELL_RE if i % 2 else _ANY).sub(_GONE, part)
        out.append(part if i % 2 else _ROW.sub(_GONE, part))
    clean = "```".join(out)
    if _GONE not in clean:
        return text
    for _ in range(2):
        clean = re.sub(r"[（(\[【「『“\"]\s*\x00[\s\x00]*[）)\]】」』”\"]", _GONE, clean)
    clean = re.sub(r"(?m)^[ \t]*(?:[>#]+|[—–-]+)?[ \t]*\x00[ \t\x00。]*(?:\n|\Z)", "", clean)
    return re.sub(r"[ \t]*\x00[ \t\x00]*(?=\n|\Z)|\x00", "", clean)


# ---------- 设置 ----------

def _state(brain) -> dict:
    st = brain.__dict__.get("_tells")
    if st is None:
        try:
            saved = json.loads(brain.db.kv_get(CONF, "") or "{}")
            modes = {k: m for k, m in saved.get("modes", {}).items() if k in KINDS and m in MODES}
            on = saved.get("on") is not False
        except (AttributeError, TypeError, ValueError):
            on, modes = True, {}
        st = brain.__dict__["_tells"] = dict(on=on, modes=modes, care={})
    return st


def ready(brain) -> bool:
    return bool(getattr(getattr(brain, "db", None), "behavior_ready", False))


def on(brain) -> bool:
    return ready(brain) and _state(brain)["on"]


# 没改过时各用哪一档：「别找」认错了只是少打扰一个人，本人说一句就恢复，所以默认听她的；其余先对照
DEFAULTS = {"leave": "hers"}


def default(kind: str) -> str:
    return DEFAULTS.get(kind, "both")


def mode(brain, kind: str) -> str:
    return _state(brain)["modes"].get(kind, default(kind))


def configure(brain, *, on: bool | None = None, kind: str = "", mode: str = "") -> None:
    """面板改设置。先写库再换内存里的，写不进去就还是原样。"""
    st = _state(brain)
    new = dict(on=st["on"] if on is None else on, modes=dict(st["modes"], **({kind: mode} if kind else {})))
    brain.db.kv_set(CONF, json.dumps(new))
    st.update(new)
    if not on_or_hers(new, "care"):
        st["care"] = {}


def on_or_hers(conf, kind) -> bool:
    return conf["on"] and conf["modes"].get(kind, default(kind)) == "hers"


# ---------- 给规则 ----------

def _streams(brain, event) -> bool:
    """这一轮边写边发。白饭接管的 QQ 消息都关了流式，剩下的看宿主设置。"""
    chosen = event.get_extra("enable_streaming")
    if chosen is not None:
        return bool(chosen)
    try:
        return bool(brain.context.get_config(umo=event.unified_msg_origin)["provider_settings"].get("streaming_response"))
    except Exception:
        return False


def rule(brain, event, rules: str) -> str:
    """每次装系统规则时调。没开就原样返回。"""
    event.set_extra(EXTRA, None)
    if not on(brain) or _streams(brain, event):
        return rules
    event.set_extra(EXTRA, dict(trusted=False, kinds=(), words=set(), known=set(KINDS) - {"care", "end"}))
    return rules.rstrip() + "\n" + RULE


def word(event, kind: str, hit) -> None:
    """这一轮词表怎么说。没调过的那种，这一轮词表根本没看，不拿来比。"""
    if st := event.get_extra(EXTRA):
        st["known"].add(kind)
        if hit:
            st["words"].add(kind)


def heard(db, msg_id: int, kind: str) -> None:
    """收信时词表就定下的（别找我、别问了、有结果了），先按消息编号记着，等她回完再来对。"""
    if msg_id:
        book = db.__dict__.setdefault(_HEARD, {})
        book.setdefault(int(msg_id), set()).add(kind)
        while len(book) > _HEARD_MOST:
            book.pop(next(iter(book)), None)


def _texts(req):
    yield str(getattr(req, "prompt", "") or "")
    for part in getattr(req, "extra_user_content_parts", None) or ():
        yield str((part.get("text") if isinstance(part, dict) else getattr(part, "text", "")) or "")
    for msg in getattr(req, "contexts", None) or ():
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            for part in content if isinstance(content, list) else (content,):
                yield str((part.get("text") if isinstance(part, dict) else part) or "")


def planted(text: str) -> bool:
    return ("标" in text or "標" in text) and bool(_PLANTED.search(text))


def look(event, req) -> None:
    """现场装完后看一眼：她读得到的聊天里有没有人写过这种记号。有就整轮不认。"""
    if st := event.get_extra(EXTRA):
        st["planted"] = any(map(planted, _texts(req)))
        st["trusted"] = not st["planted"]


# ---------- 收走 ----------

def take(event, resp) -> None:
    """从模型刚给的完整回复上摘掉。工具中间步也摘，只是不算数。"""
    st = event.get_extra(EXTRA)
    # 要用工具的那一步，宿主给的 role 是 tool
    if (not st or resp is None or getattr(resp, "is_chunk", False)
            or getattr(resp, "role", "assistant") not in ("assistant", "tool")):
        return
    thought = getattr(resp, "reasoning_content", None)
    if isinstance(thought, str) and thought and not getattr(resp, "reasoning_signature", None):
        # 带签名的思考改一个字，下一轮接口就不认，只能原样留着；宿主要显示思考时另由 scrub 摘
        if (clean := _sweep(thought)) != thought:
            resp.reasoning_content = clean
    step = bool(getattr(resp, "tools_call_name", None))
    chain = getattr(getattr(resp, "result_chain", None), "chain", None)
    plains = [c for c in chain or () if type(c).__name__ == "Plain"]
    if chain and len(plains) != len(chain):
        kinds = ()
        for part in plains:   # 夹着图的，只有最后一段文字的末尾才是末尾
            part.text, kinds = read(str(part.text or ""))
        if chain[-1] not in plains:
            kinds = ()
    else:
        text = str(getattr(resp, "completion_text", "") or "")
        clean, kinds = read(text)
        if clean != text:
            # 只标了记号没说话：和她选了不说话一样，历史里也不留空消息
            resp.completion_text = clean if clean or step else PASS_TOKEN
    if kinds and not step:
        st["kinds"] = kinds


def scrub(event) -> None:
    """宿主开着「显示思考」时，思考里提到的记号也不能发出去。"""
    thought = event.get_extra("_llm_reasoning_content") if event.get_extra(EXTRA) else None
    if thought and (clean := _sweep(str(thought))) != thought:
        event.set_extra("_llm_reasoning_content", clean)


# ---------- 结算 ----------

def lasting(brain, sid: str, uid: str) -> bool:
    """听她的时：上一轮她说这人在讲正事，这一句接着按正事来。"""
    return on(brain) and _state(brain)["care"].get((sid, uid), 0) > time.time()


def obeyed(event, kind: str) -> bool:
    """这一轮她标了，而且这种判断选的是听她的。"""
    return kind in ((event.get_extra(EXTRA) or {}).get("obey") or ())


def settle(brain, event) -> None:
    """她说完了：选了「听她的」的当场生效，其余的只记下来。"""
    st = event.get_extra(EXTRA)
    if not st or st.get("settled") or not on(brain):
        return
    st["settled"] = True
    gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
    ids = [i for i in event.get_extra(EXTRA_IDS) or () if type(i) is int and i > 0]
    if not uid or not ids or recall.void(brain, event):
        return
    sid = f"g:{gid}" if gid else f"p:{uid}"
    known = set(st["known"])
    if is_chime(event):   # 没点名、不是冲着她说的话，不能当成在叫她别找
        known.discard("leave")
    hers = {k for k in st["kinds"] if st["trusted"] and k in known}
    st["obey"] = obey = {k for k in hers if mode(brain, k) == "hers"}
    care = _state(brain)["care"]
    care.pop((sid, uid), None)
    if "care" in obey:
        care[sid, uid] = time.time() + CARE_FOR
        if len(care) > 500:
            care.pop(next(iter(care)))
    brain.spawn(_settle(brain, sid, uid, behavior.persona_key(brain, event.unified_msg_origin), ids, known,
                        st["words"] & known, hers, obey, len(st["kinds"]), bool(st.get("planted"))))


async def _settle(brain, sid, uid, persona, ids, known, words, hers, obey, marked, planted) -> None:
    db, now = brain.db, time.time()
    book = db.__dict__.get(_HEARD, {})
    words = words | (set().union(*(book.get(i, ()) for i in ids)) & known)
    if {"drop", "done"} & (words | hers):
        from . import topics
        if not behavior.enabled(brain, "topics"):
            hers, words = hers - {"drop", "done"}, words - {"drop", "done"}
        elif "drop" in hers or "done" in hers:
            # 没有记着的事就谈不上「别再问」「有结果」，她标了也没东西可对
            live = await topics.told(brain, persona, sid, uid, ids, now, (obey - words) & {"drop", "done"})
            if not live:
                hers -= {"drop", "done"} - words
    if "leave" in obey - words:
        from . import reach_queue
        social = getattr(brain, "social250", None)
        if social is not None:
            social.stop(uid, now, ids[-1])
        else:
            await db.run(reach_queue._consent, db, uid, "stop", now, ids[-1], True)
    rows = [(k, k in words, k in hers) for k in KINDS if (k in words or k in hers) and mode(brain, k) != "words"]
    try:
        await db.run(db.tell_note, now, day_str(now, brain.tz_hours), rows, sid, uid, ids, marked, planted)
    except RuntimeError:   # 正在停用，库关了，少一笔对照
        logger.debug("[白饭] 判断对照没记上")


# ---------- 面板 ----------

ENOUGH = 10   # 主人点够这么多条，才说哪边更准


def view(brain) -> dict:
    """每种判断一行：现在哪一档、两边各认出多少、主人点过的里面谁对得多。"""
    if not ready(brain):
        return dict(ready=False)
    db, now = brain.db, time.time()
    st = _state(brain)
    table = {k: dict(kind=k, word=w, mode=st["modes"].get(k, default(k)), both=0, words=0, hers=0,
                     words_hers=0, words_word=0, hers_hers=0, hers_word=0) for k, w in KINDS.items()}
    for r in db.tell_counts(now - KEEP_DAYS * 86400):
        if row := table.get(r["kind"]):
            side = "both" if r["word"] and r["hers"] else "words" if r["word"] else "hers"
            row[side] += r["n"]
            if r["verdict"] in ("hers", "word") and side != "both":
                row[f"{side}_{r['verdict']}"] += r["n"]
    for row in table.values():
        row["say"] = _say(row)
    since = day_str(now - (KEEP_DAYS - 1) * 86400, brain.tz_hours)
    days = [v for d, v in db.tell_days().items() if d >= since]
    return dict(ready=True, on=st["on"], days=KEEP_DAYS, enough=ENOUGH, kinds=list(table.values()),
                turns=sum(v[0] for v in days), marked=sum(v[1] for v in days), planted=sum(v[2] for v in days))


def _say(row) -> str:
    """哪边更准：more 还不够、hers、word、even。fix 是她对得多、但多半是词表认多了，换成听她的也改不了这个。"""
    right, wrong = row["words_hers"] + row["hers_hers"], row["words_word"] + row["hers_word"]
    if right + wrong < ENOUGH:
        return "more"
    if wrong * 2 >= (right + wrong) * 1.3:
        return "word"
    if right * 2 < (right + wrong) * 1.3:
        return "even"
    # 换成「听她的」只会多出她单独认出的那些，所以只看那一半值不值
    return "hers" if row["hers_hers"] > row["hers_word"] and row["hers_hers"] * 2 >= row["words_hers"] else "fix"
