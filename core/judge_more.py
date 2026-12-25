"""两件「放宽」的事交给模型判断：恢复主动联系、把忘掉的事重新记回来。

这两件平时只认规则：恢复联系要他亲口说「可以主动找我了」，重新记要他发 /记住。模型认的是「听起来像不像」，
会说话的人能把它哄过去，所以默认关，页面上带警告，也不在「全部用模型」那个按钮里。打开之后仍然守三条：

  只看本人   是谁说的照 QQ 号认，模型只判断这个人自己这一句是什么意思；别人替他说的不算
  得对它说   私聊里说的，或者群里 @ 了它、引用了它的才算；他对别的群友说「随时找我」不算
  只认新的   重新记的只能是他这一句里新说出来的内容，库里以前删掉的原文不会被翻出来

每放行一次留一条记录（LOG），只记是谁、哪条消息、放行了什么，不抄原话；恢复联系的那种可以在页面上撤回。
模型没回、超时、预算停了，都当没放行。
"""

from __future__ import annotations

import json
import re
import time

from astrbot.api import logger

from . import memory, myself
from .contact_consent import consent, pause, refusal
from .util import clip, model_body, parse_json_loose, same_fact

LOG, LOG_MOST = "bf_judge_log", 60
SOURCE = "决策"  # 「判断」线路
FACT_MOST = 60
_RESTORE_HINT = re.compile(r"找我|联系我|私聊我|私信我|给我发|发消息|发信息|来找|恢复|没事了|别不理我|怎么不找|不找我|想你|想跟你聊|想和你聊")
_RELEARN_HINT = re.compile(r"记住|记一下|记下|记回|重新记|可以记|帮我记|别忘了|记着|记得")
SYSTEM = "你在帮一个聊天机器人理解对方这一句话的意思。只输出一行 JSON，不要解释。"
RESTORE_PROMPT = """这个人以前说过不要机器人主动找他。现在他对机器人说了这一句：
「{text}」

他是不是在明确表示：以后可以再主动找他、给他发消息了？
只有他自己明确这么说才算。随口的客气话、对别人说的话、转述别人的话、玩笑、问句、带条件的话，都不算。
明确是，输出 {{"allow": true}}；其余一律输出 {{"allow": false}}。"""
RELEARN_PROMPT = """这个人以前让机器人忘掉过一些事。现在他对机器人说了这一句：
「{text}」

他是不是在明确要求机器人重新记住某件关于他自己的事？
是的话，把要记的那件事原样摘出来，必须是他这一句里的原话，不要添字、不要改写。
输出 {{"relearn": true, "fact": "他这句里要记的原话"}}；不是，或者说不清要记什么，输出 {{"relearn": false, "fact": ""}}。"""


def _log(db) -> list:
    try:
        rows = json.loads(db.kv_get(LOG, "") or "[]")
    except ValueError:
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _note(db, **entry) -> None:
    rows = _log(db)
    entry["id"] = max((int(r.get("id") or 0) for r in rows), default=0) + 1
    db.kv_set(LOG, json.dumps((rows + [entry])[-LOG_MOST:], ensure_ascii=False))


def view(db) -> list[dict]:
    """给页面看的放行记录，新的在前。原话现查：已经撤回、忘掉的就查不到了。"""
    out = []
    for r in reversed(_log(db)):
        row = db.get_message(int(r.get("msg_id") or 0)) if r.get("msg_id") else None
        out.append(dict(id=r.get("id"), ts=r.get("ts"), kind=r.get("kind"), uid=str(r.get("uid") or ""),
                        text=clip(str(row["text"] or ""), 80) if row is not None and str(row["uid"]) == str(r.get("uid")) else "",
                        undone=bool(r.get("undone")), can_undo=r.get("kind") == "restore" and not r.get("undone")))
    return out


def undo(db, entry_id: int, now: float) -> str:
    """撤回一次「恢复主动联系」的放行：把当时那条「别找我」放回去。
    返回 "back" 放回去了；"lapsed" 当时那条本来就是限时的、已经到点，没什么可放回的；空串是找不到这条记录。"""
    with db.transaction():
        rows = _log(db)
        for r in rows:
            if r.get("id") == entry_id and r.get("kind") == "restore" and not r.get("undone"):
                was = r.get("was") if isinstance(r.get("was"), dict) and r["was"] else {"at": now, "msg_id": 0, "by": "他本人"}
                until = was.get("until")
                lapsed = isinstance(until, (int, float)) and 0 < until <= now
                here = db.reach_stop(str(r["uid"]))
                # 现在没有，或者现在那条只是限时的而当时那条是长期的：把当时那条放回去
                if not lapsed and (not here or (here.get("until") and not until)):
                    db.reach_stop_put(str(r["uid"]), was)
                r["undone"] = True
                db.kv_set(LOG, json.dumps(rows, ensure_ascii=False))
                return "lapsed" if lapsed else "back"
    return ""


async def _ask(host, prompt: str):
    reply = await host.llm.chat(SOURCE, myself.say(prompt), SYSTEM, optional=True, timeout=12, thinking="最低")
    if getattr(reply, "error_kind", "") or not reply:
        return None
    data = parse_json_loose(model_body(str(reply)))
    return data if isinstance(data, dict) else None


def _still_said(db, uid: str, msg_id: int, piece: str = "") -> bool:
    """等模型的那几秒里，这条消息还在不在：撤回了、被清掉了，就当他没说过。"""
    row = db.get_message(msg_id) if msg_id else None
    if row is None or str(row["uid"]) != str(uid) or row["is_bot"]:
        return False
    return not piece or piece in " ".join(str(row["text"] or "").split())


def _restore(db, uid: str, msg_id: int, now: float, seen: dict, tz: float) -> bool:
    with db.transaction():
        stop = db.reach_stop(uid)
        # 还是问模型之前那一条才动；等的工夫他又说了「别找我」的，以他后说的为准
        if not stop or stop != seen or not _still_said(db, uid, msg_id):
            return False
        if any(consent(t) == "stop" or refusal(t) or pause(t, now, tz) for t in db.said_after(uid, msg_id)):
            return False
        db.reach_stop_put(uid, None)
        _note(db, ts=now, kind="restore", uid=uid, msg_id=msg_id, was=stop)
    return True


def _relearn(db, uid: str, sid: str, fact: str, msg_id: int, now: float) -> int:
    """和 /记住 一样：撤掉对得上的那几条「别再记」，按他这次说的记下、钉住。对不上任何一条忘掉的事就不动。"""
    subject, scope = f"u:{uid}", "public" if sid.startswith("g:") else "private"
    with db.transaction():
        back = [t for t in db.forgotten_texts(subject) if same_fact(fact, t)]
        if not back or not _still_said(db, uid, msg_id, fact):
            return 0
        db.unforget(subject, back)
        dup = next((r for r in db.list_memories(subject, (scope,), 100) if same_fact(fact, r["content"])), None)
        if dup is not None:
            db.update_memory(dup["id"], content=fact, tier="long", kind="fact", expires=0.0, archived=0)
            mem_id = int(dup["id"])
        else:
            mem_id = db.add_memory(subject, scope, memory.CAT_PROFILE, "fact", "long", fact, "", 0.0, sid)
        db.pin(mem_id)
        _note(db, ts=now, kind="relearn", uid=uid, msg_id=msg_id, mem_id=mem_id)
    return mem_id


# 「记住我不吃香菜」「你还是记得我不吃香菜吧」：开头这几个字是在让它记，不是要记的内容
_LEAD_IN = re.compile(r"^(?:你|那你|那)?(?:还是|就|要|得|可要|一定要|给我|帮我|替我)*(?:记住了?|记得|记着|记一下|记下来?|记好了?|别忘了)[，, ]*")


def _recalled(host, msg_id: int) -> bool:
    from . import recall
    return recall.recalled(host, int(msg_id))


def _whole_clause(fact: str, said: str) -> bool:
    """要记的得是他这句里完整的半句：前后都是标点或句子的头尾。
    从「我没得过抑郁症」里截出「得过抑郁症」、从「别再说我住在上海了」里截出「我住在上海」，意思都反了，不收。"""
    for clause in re.split(r"[，,。！!？?；;：:\n~～…\s]+", said):
        bare = _LEAD_IN.sub("", clause.strip())
        bare = re.sub(r"[吧啊哦呀哈嘛]+$", "", bare)
        if fact in (clause.strip(), bare) and bare:
            return True
    return False


async def heard(host, sid: str, uid: str, text: str, msg_id: int, now: float, directed: bool) -> None:
    """本人对它说了一句话。两项都关着（默认）时什么都不做。"""
    text = str(text or "").strip()
    if not directed or not uid or not text or len(text) > 200:
        return
    db = host.db
    try:
        if host.cb("basic", "restore_judge", False) and _RESTORE_HINT.search(text):
            tz = getattr(host, "tz_hours", 8)
            plain = not (consent(text) or refusal(text) or pause(text, now, tz))  # 规则已经认出来的，照规则办
            seen = await db.run(db.reach_stop, uid) if plain and msg_id else None
            if seen:
                data = await _ask(host, RESTORE_PROMPT.format(text=clip(text, 200)))
                if (data is not None and data.get("allow") is True and not _recalled(host, msg_id)
                        and await db.run(_restore, db, uid, int(msg_id), now, seen, tz)):
                    logger.info(f"[白饭] 判断模型认为 {uid} 说了可以再主动找他，已恢复主动联系（「判断」页里能看到、能撤回）")
        if host.cb("basic", "relearn_judge", False) and _RELEARN_HINT.search(text):
            if await db.run(db.forgotten_texts, f"u:{uid}"):
                data = await _ask(host, RELEARN_PROMPT.format(text=clip(text, 200)))
                fact = " ".join(str((data or {}).get("fact") or "").split())
                said = " ".join(text.split())
                if (data is not None and data.get("relearn") is True and 2 <= len(fact) <= FACT_MOST and _whole_clause(fact, said)
                        and msg_id and not _recalled(host, msg_id)
                        and await db.run(_relearn, db, uid, sid, fact, int(msg_id), now)):
                    logger.info(f"[白饭] 判断模型认为 {uid} 要求重新记住一件忘掉的事，已按他这句话记下（「判断」页里能看到）")
    except Exception as exc:
        logger.debug(f"[白饭] 放宽类的判断没做成：{type(exc).__name__}")
