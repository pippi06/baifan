"""主动候选的本地素材与分场景提示词。是否发送、向谁发送由队列决定。"""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import TYPE_CHECKING

from . import life, markers, memory, topics
from .chat.language import WEEKDAYS
from .util import bigrams, clip, covered, echoes, tz

if TYPE_CHECKING:
    from .reach_candidates import CandidateRound, Who

PRIVATE_WINDOW = 24 * 3600   # 私聊发出后这么久还没回，算一次没回应


def _local(host, ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz(host.tz_hours))


# ----------------------------------------------------------------------
# 本地素材：他的兴趣、她今天的事
# ----------------------------------------------------------------------

_LIKE_RE = re.compile(r"(?:喜欢|爱看|爱玩|爱吃|爱听|爱喝|热爱|在玩|在学|在追|迷上了?|入坑了?|养了|收集)"
                      r"([^，。,.！!？?；;、\s]{2,8})")


def _likes(text: str) -> list[str]:
    """他喜欢什么：「喜欢养多肉」得到「养多肉」和「多肉」。"""
    out = []
    for m in _LIKE_RE.finditer(str(text or "")):
        word = re.sub(r"(?:的|了|啊|呀|吧|呢)+$", "", m.group(1))[:6]
        for w in (word, re.sub(r"^[养玩看吃听打学喝追逛拍画弹]", "", word)):
            if len(w) >= 2 and w not in out:
                out.append(w)
    return out


def _hits(word: str, text: str) -> bool:
    """他的兴趣词在她的事里字面出现（长一点的词有两个字对对上也算）。"""
    if word in text:
        return True
    pairs = bigrams(word)
    return len(word) >= 3 and len(pairs & bigrams(text)) >= 2


def _gone(text: str, forgotten: list[str]) -> bool:
    return any(echoes(text, t) or covered(t, text) >= 0.6 for t in forgotten)


def _material(db, row, now_min: int, day_start: float, share: str) -> list[tuple[str, int]]:
    """她今天已经发生的事：过完的时段、手头没做完的事、今天说过的话（只取公开可见的）、今天的新鲜事。
    此刻这一段还没过完，里面的小事不一定发生了，不算。返回 (文字, 出自哪条记忆，0 为日程)。"""
    items: list[tuple[str, int]] = []
    _, passed = life.split_slots(life.load_slots(row), now_min)
    for s in passed[-3:]:
        if not life.is_sleep(s):
            items.append(("，".join(str(x) for x in (s.get("doing"), s.get("detail")) if x), 0))
    items += [(r["content"], int(r["id"])) for r in life.self_rows(db, life.CAT_THREAD)[:4]]
    items += [(r["content"], int(r["id"])) for r in life.visible_self(db, "")
              if r["cat"] == life.CAT_SAID and r["updated"] >= day_start][:6]
    if share:
        items.append((share, 0))
    gone = db.forgotten_texts(life.SELF)
    seen, out = set(), []
    for text, mid in items:
        text = clip(text, 60)
        if text and text not in seen and not _gone(text, gone):
            seen.add(text)
            out.append((text, mid))
    return out


# ----------------------------------------------------------------------
# 提示词
# ----------------------------------------------------------------------

_CLOSE = ("像平时给朋友发消息那样，只写你要发的那一两句，从由头说起。别发「早安」「在干嘛」这种没内容的问候，"
          "没做过的事别说成做过。没什么想说的，或者觉得这会儿不合适，就只发 " + markers.PASS_TOKEN + "。")


def _topic_cue(host, t, now: float) -> str:
    name = memory.display_name(host.names.get(t["uid"], t["uid"]))
    when = topics.when_text(t["due_at"], now, host.tz_hours)
    fact = f"你记得{name}{(when + ' ') if when else ''}{t['summary']}".rstrip("。")
    ask = "事情还没到，想问一句准备得怎么样" if t["due_at"] > now else "想问问后来怎么样了"
    return (f"{fact}。{ask}。如果最近的聊天里他已经说过结果，或者明显不想提，就只发 {markers.PASS_TOKEN}。"
            + ("这事比较私人，他不主动说就别追问细节。" if t["sensitive"] else ""))


def _cue(host, row, event_row, now: float) -> str:
    source = row["source"]
    if source == "topic":
        t = host.db.topic_get(row["topic_id"])
        return _topic_cue(host, t, now) if t is not None else row["reason"]
    if source == "agenda":
        return ("管理员允许你向这位联系人私下关心一下这件事：" + event_row["title"]
                + "。只把它当作话题，别往下编。如果对方已说过结果、拒绝再提或话题不合适，就只发 "
                + markers.PASS_TOKEN + "。")
    if source == "interest":
        return row["reason"] + "，想跟他说说。"
    if source == "anniversary":
        return row["reason"] + "。别只发一句节日快乐，结合你自己今天的情况或你们聊过的事说。"
    if source == "greet":
        return row["reason"] + "。别只说早安晚安，带上一句你此刻在做的事或想到的事。"
    return row["reason"] + "。"


async def _private_prompt(host, rnd: CandidateRound, who: Who, row, event_row):
    db, now, dt = host.db, time.time(), _local(host, time.time())
    uid = who.uid
    channel = "reach" if row["source"] == "life" else ""
    stamp = host._life_stamp(channel)
    state_text = rnd.state_text if stamp is not None else ""
    hours = (now - who.last_human) / 3600
    ago = f"{int(hours // 24)} 天" if hours >= 24 else f"{max(int(hours), 1)} 个小时"
    rows = await db.run(db.recent_messages, who.target, 10)
    rows = await db.run(host._visible_history, rows, uid)
    transcript = memory.build_transcript(rows, host.names, host.stickers.display, host.tz_hours)
    mem = await db.run(db.list_memories, "u:" + uid, ("public", "private"), 6)
    state = await db.run(db.reach_state, who.persona, who.target)
    waiting = await db.run(db.reach_log_waiting, who.persona, who.target, now - PRIVATE_WINDOW)
    lines = [
        f"现在是周{WEEKDAYS[dt.weekday()]} {dt.strftime('%H:%M')}" + (f"，你这会儿：{state_text}" if state_text else ""),
        f"你想主动给{memory.display_name(who.name)}发条私聊。你们上次说话是 {ago}前。",
        "由头：" + await db.run(_cue, host, row, event_row, now),
    ]
    if int(state.get("misses", 0) or 0) or waiting:
        lines.append("你上次主动找他，他没回。")
    journey = getattr(host, "journey260", None)
    if journey and journey.profiles:
        if note := journey.hint(who.umo,who.target,uid,"日常问候"):
            lines.append(note)
    facts = await host._reach_facts(uid, rnd.states, dt, rnd.today) if stamp is not None else []
    if facts:
        lines.append("你自己今天的实际情况（不用特意讲；但只要提到你在哪、在干嘛，就以这些为准，"
                     "跟你今天对别人说过的话不能对不上）：\n" + "\n".join(facts))
    if mem:
        lines.append("关于他你记得：\n" + "\n".join(memory.format_card(mem)))
    if transcript:
        lines.append("你们最近的私聊：\n" + transcript)
    lines.append(_CLOSE)

    def allowed():
        return stamp is not None and stamp == host._life_stamp(channel)
    check = allowed if row["source"] == "life" or state_text or facts else None
    return "\n".join(lines), check


async def _group_prompt(host, rnd: CandidateRound, who: Who, row):
    """群里只用公开的：这个群的话题、她自己的日程、群里刚才的聊天。"""
    db, now, dt = host.db, time.time(), _local(host, time.time())
    gid = who.gid
    t = await db.run(db.topic_get, row["topic_id"]) if row["topic_id"] else None
    if t is None or t["scope"] != "public" or t["sid"] != who.target:
        return None, None
    stamp = host._life_stamp()
    state_text = rnd.state_text if stamp is not None else ""
    rows = await db.run(db.recent_messages, who.target, 8)
    rows = await db.run(host._visible_history, rows)
    transcript = memory.build_transcript(rows, host.names, host.stickers.display, host.tz_hours)
    gname = await host._group_name(gid)
    name = memory.display_name(host.names.get(t["uid"], t["uid"]))
    lines = [
        f"现在是周{WEEKDAYS[dt.weekday()]} {dt.strftime('%H:%M')}" + (f"，你这会儿：{state_text}" if state_text else ""),
        f"你想主动给{name}说句话，在{f'「{gname}」' if gname else ''}群里说。",
        "由头：" + _topic_cue(host, t, now).replace("最近的聊天里", "群里刚才"),
    ]
    facts = await host._reach_facts("", rnd.states, dt, rnd.today) if stamp is not None else []
    if facts:
        lines.append("你自己今天的实际情况（不用特意讲；但只要提到你在哪、在干嘛，就以这些为准）：\n" + "\n".join(facts))
    if transcript:
        lines.append("群里刚才：\n" + transcript)
    lines.append("像平时在群里说话那样，只写你要发的那一两句，可以带上他的名字。别发没内容的问候，没做过的事别说成做过。"
                 f"现在插不上话就只发 {markers.PASS_TOKEN}。")

    def allowed():
        return stamp is not None and stamp == host._life_stamp()
    return "\n".join(lines), (allowed if state_text or facts else None)
