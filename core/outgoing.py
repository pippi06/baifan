"""发出去之前的最后一道：清掉模型和搜索的残留标记，把报错换成人话。"""
from __future__ import annotations

import random
import re
import time

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain

from . import markers, retreat
from .chat.state import EXTRA_POKED, is_chime
from .search_reply import _CODE
from .util import clip

# ---------- 残留标记 ----------

_CITE = re.compile(
    r"\ue200[^\ue201\n]{0,300}\ue201|[\ue200-\ue202]|[【\[]\d+(?::\d+)?†[^】\]\n]{0,60}[】\]]"
    r"|(?<![A-Za-z])cite(?:turn\d+[a-z]+\d+)+"
)
_REF = re.compile(r"<ref>[A-Za-z0-9_.,:\[\] -]{1,48}</ref>")
# 照着提示词抄出来的几段。名字是白饭和宿主自己起的，正常聊天写不到。
_SCENE = re.compile(r"<(群聊现场|对话背景|system[_-]reminder)>(?:.*?</\1>|[^\n]*(?:\n(?!\s*\n)[^\n]+)*)", re.S)
_SCENE_END = re.compile(r"</(?:群聊现场|对话背景|system[_-]reminder)>")
_CALL = re.compile(r"<(tool_calls?|function_calls?|tool_response)\b[^>\n]*>.*?(?:</\1>|\Z)", re.S)
_CALL_END = re.compile(r"</(?:tool_calls?|function_calls?|tool_response)>")
_BEGIN = re.compile(r"<[|｜]{1,2}\s*(?:DSML\b|DSML[|｜]|tool[▁_ ]?calls?)", re.I)
_TOKEN = re.compile(r"</?[|｜]{1,2}[^<>\n]{1,60}>")
_END_TOKEN = re.compile(r"<[|｜]\s*(?:im_end|im_start|endoftext|eot_id|(?:begin|end)[▁_]of[▁_]sentence)\s*[|｜]>", re.I)
_THINK_END = re.compile(r"</think(?:ing)?>", re.I)
# 现场里她自己说的话写成「08:03 我: …」，有时会连着抄出来
_STAMP = re.compile(r"^[ \t]*\d{1,2}[:：]\d{2}[ \t]+我(?:[（(][^）)\n]{0,24}[）)])?[ \t]*[:：][ \t]*", re.M)
_OTHERS = re.compile(r"^[ \t]*\d{1,2}[:：]\d{2}[ \t]+(?!我[（(:： \t])[^\s:：]{1,16}[ \t]*[:：]", re.M)
_CUT = re.compile(
    r"[\[【〔]\s*(?:(?:发表情包?|贴(?:表情)?|语气|表情包?)\s*[:：][^\]】〕\n]{0,12}|PASS|发语音|发表情包?|戳(?:一戳|回去)?)\s*\Z")


def _calls(text: str) -> str:
    def drop(match):
        # 前后都还有字、写在一行里的，是在讲这个标签，不是漏出来的调用
        before = text[:match.start()].rpartition("\n")[2].strip()
        after = text[match.end():].partition("\n")[0].strip()
        return match[0] if before and after and "\n" not in match[0] else ""

    out = _CALL.sub(drop, text)
    if out != text or not _CALL.search(text):
        out = _CALL_END.sub("", out)
    first = _BEGIN.search(out)
    if first:
        last = [m for m in _TOKEN.finditer(out, first.start())]
        closed = last and ("end" in last[-1][0].lower() or last[-1][0].startswith("</"))
        out = out[:first.start()] + (out[last[-1].end():] if closed else "")
    return _END_TOKEN.sub("", out)


def clean(text: str, said: str = "") -> str:
    """清残留标记。代码原样留着；对方就在问这个标签时也不动。没有残留时一字不改。"""
    if not text:
        return text
    kept = []

    def hide(match):
        kept.append(match[0])
        return f"\x00{len(kept) - 1}\x00"

    body = raw = _CODE.sub(hide, text)
    said = str(said or "").lower()
    body = _CITE.sub("", body)
    if "ref" not in said:
        body = _REF.sub("", body)
    if body != raw:
        body = re.sub(r"[ \t]+(?=[，。！？；、\n]|\Z)", "", body)
    if not re.search(r"标签|标记|think|tool|function|reminder|xml|html|群聊现场", said):
        body = _calls(_SCENE_END.sub("", _SCENE.sub("", body)))
        end = None if re.search(r"<think", body, re.I) else list(_THINK_END.finditer(body))
        if end:
            tail = body[end[-1].end():]
            body = tail if tail.strip() else _THINK_END.sub("", body)  # 前面那段是没开头标签的思考
        if not _OTHERS.search(body):  # 还有别人的时间行，就是在写聊天记录、排行程
            body = _STAMP.sub("", body)
    body = _CUT.sub("", body)
    if body == raw:
        return text
    return re.sub("\x00(\\d+)\x00", lambda m: kept[int(m[1])], body).strip()


def clean_chain(chain, said: str = "") -> None:
    """标记可能跨几段连续文字，合起来看。中间夹着图片时各段分开清，位置不变。"""
    plains = [c for c in chain if isinstance(c, Comp.Plain)]
    if len(plains) > 1 and len(plains) == len(chain):
        whole = "".join(str(c.text or "") for c in plains)
        if (body := clean(whole, said)) != whole:
            plains[0].text = body
            for part in plains[1:]:
                part.text = ""
        return
    for part in plains:
        part.text = clean(str(part.text or ""), said)


# ---------- 模型报错 ----------

OWN_REPLY = "（人格里设了报错回复，原文看 AstrBot 日志）"  # 主人自己写的那句照发
EXTRA_FAULT = "bf_model_fault"  # 这一轮模型报错了，已经换成人话或者静默
EXTRA_SAID = "bf_model_said"  # 模型正常回的原文，用来和宿主的报错区分
_LOCALES = ("zh-CN", "en-US", "ru-RU", "ja-JP")
_SORRY = ("刚才走神了，再说一遍？", "啊刚卡了一下，你再说一次？", "诶我刚没反应过来，再说一遍呗",
          "脑子短路了一下，你刚说啥来着", "等下，刚走神了，重新说一下？")
_LATER = ("我这会儿脑子有点转不动，过会儿再找我吧", "今天有点卡，等我缓缓再聊", "还是没缓过来，晚点再说好不好")
_DECLINED = ("这个我不太好说，聊点别的吧", "这话题我接不了，换一个？", "呃这个就算了，说点别的")  # 内容没过审，再说一遍也没用
CROWDED = ("刚才一下子太多人找我，没顾上你，再说一遍？", "人太多我看漏了，你刚说啥来着")
TELL_EVERY = 1800.0  # 同一种报错多久私聊管理员一次（秒）
_URL = re.compile(r"\b[a-z][a-z0-9+.-]{1,12}://[^\s\"'<>，。）)]+"
                  r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?:/[^\s\"'<>，。）)]*)?"
                  r"|(?<![\w.-])(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|ai|dev|top|xyz|cc|me|co|app|site|fun|vip|pro|tech|info|us|hk)"
                  r"(?![\w.-]*\w)(?::\d+)?(?:/[^\s\"'<>，。）)]*)?", re.I)
_KEYISH = re.compile(
    r"\b(?:sk|rk|pk|ak|tvly|xai|gsk|fk)-[^\s\"',，。）)]+"
    r"|(?<![\w-])(?!(?:claude|gpt|gemini|deepseek|qwen|kimi|glm|grok|doubao|moonshot)-)(?=[\w-]*\d)[A-Za-z0-9_-]{24,}(?:\.[\w-]+)*(?![\w-])"
    # 「key=…」「Bearer …」后面那串，短的也遮
    r"|(?<=[Kk]ey|KEY|ken|KEN|ret|RET|rer)[\"']?(?:\s*[=:]\s*|\s+(?=[\"']?[\w.*-]*\d))[\"']?[\w.*-]{8,}", re.I)


def _prefixes():
    out = ["Error occurred during AI execution.", "Error occurred while processing agent request:",
           "LLM 响应错误:", "LLM response error:", "LLM 请求失败", "LLM request failed"]
    try:
        from astrbot.core.i18n import translate
        out += [head for loc in _LOCALES
                if (head := translate("llm_response_error", loc, detail="\x00").partition("\x00")[0].strip())]
    except Exception:
        pass
    return tuple(out)


_HEADS = _prefixes()


def fault(event, text: str) -> str:
    """这段文字是不是宿主替模型报的错。是就返回原文，不是返回空。"""
    text = str(text or "").strip()
    if not text or text == str(event.get_extra(EXTRA_SAID) or "").strip():
        return ""
    if text.startswith(_HEADS) or text == str(event.get_extra("_llm_error_message") or "").strip():
        return text
    return OWN_REPLY + text if text == _own_reply(event) else ""


def _own_reply(event) -> str:
    try:
        from astrbot.core.persona_error_reply import extract_persona_custom_error_message_from_event
        return str(extract_persona_custom_error_message_from_event(event) or "").strip()
    except Exception:
        return ""


def hush(event) -> bool:
    """没人叫她：接话、插话和戳一戳都不必解释。"""
    return is_chime(event) or bool(event.get_extra(EXTRA_POKED))


def sorry(brain, event, detail="") -> str:
    """换成一句人话。同一个会话几分钟里又报错，就不再让对方白说一遍。"""
    sid, now = str(event.unified_msg_origin), time.monotonic()
    log = brain.__dict__.setdefault("_sorry_log", {})
    last, before = log.get(sid, (-999.0, ""))
    pool = _DECLINED if detail and retreat.moderated(detail) else _LATER if now - last < 180 else _SORRY
    text = random.choice([x for x in pool if x != before])
    if len(log) > 500:
        log.clear()
    log[sid] = (now, text)
    return text


def mask(text) -> str:
    from ..panel.common import redact
    return clip(_KEYISH.sub("〔已隐藏〕", redact(_URL.sub("〔网址〕", str(text or "")))), 500)


def report(brain, event, detail: str) -> None:
    """原文写日志，再私聊管理员。同一种半小时一次；没设置管理员就只有日志。"""
    event.set_extra(EXTRA_FAULT, True)
    detail = mask(detail)
    gid = str(event.get_group_id() or "")
    where = f"群 {gid}" if gid else f"{event.get_sender_id()} 的私聊"
    logger.warning(f"[白饭] {where} 这次模型报错，没有把原文发出去：{detail}")
    uid = _admin(brain, event)
    if not uid or brain.closed:
        return
    now = time.monotonic()
    told = brain.__dict__.setdefault("_fault_told", {})
    # 只有编号、次数不同的算同一种。带数字的一串字母（追踪号）整个去掉
    kind = re.sub(r"[\W\d_]+", "", re.sub(r"[A-Za-z_-]*\d[\w-]*", "", detail))[:60]
    for old in [k for k, until in told.items() if until <= now]:
        del told[old]
    if kind in told or len(told) >= 6:  # 报错写法再多，半小时里也最多六条
        return
    told[kind] = now + TELL_EVERY
    from .platform_adapter import send_text
    umo = f"{str(event.unified_msg_origin).partition(':')[0]}:FriendMessage:{uid}"
    brain.spawn(send_text(brain, umo, f"聊天模型报错了，{where} 这次没回上。同样的错半小时内不再提醒。\n{detail}", uid=uid))


def _admin(brain, event) -> str:
    if brain.owner:
        return brain.owner
    try:
        admins = brain.context.get_config(umo=event.unified_msg_origin).get("admins_id") or ()
        return next((str(a) for a in admins if re.fullmatch(r"[1-9]\d{4,11}", str(a))), "")
    except Exception:
        return ""


# ---------- 最后一关 ----------

def guard(brain, event) -> None:
    """包住这条消息的发送。平时只认宿主绕过装饰环节直接发的报错；
    白饭半路被重载或停用时，没人再整理这条回复，由这里把标记摘掉。"""
    if event.get_extra("bf_guard"):
        return
    event.set_extra("bf_guard", True)
    send = event.send

    async def guarded(message, *args, **kwargs):
        if not screen(brain, event, message):
            return None
        return await send(message, *args, **kwargs)

    event.send = guarded


def screen(brain, event, message) -> bool:
    """返回这条还发不发。"""
    chain = getattr(message, "chain", None)
    if not chain or not any(isinstance(c, Comp.Plain) for c in chain):
        return True
    text = "".join(str(c.text or "") for c in chain if isinstance(c, Comp.Plain))
    if detail := fault(event, text):
        if not event.get_extra(EXTRA_FAULT):
            report(brain, event, detail)
        if hush(event):
            return False
        if not detail.startswith(OWN_REPLY):
            chain[:] = [Comp.Plain(text=sorry(brain, event, detail))]
        return True
    return tidy_stray(event, message) if brain.closed else True


def tidy_stray(event, message) -> bool:
    """只摘标记，不做动作。没人叫她、她又选了不说话的，整条不发。"""
    chain = message.chain
    if event.get_extra("bf_stray_pass"):
        return False
    plains = [c for c in chain if isinstance(c, Comp.Plain)]
    if is_chime(event) and markers.passed("".join(str(c.text or "") for c in plains)):
        event.set_extra("bf_stray_pass", True)
        return False
    clean_chain(chain, event.message_str)
    for part in plains:
        part.text = markers.strip(str(part.text or ""))
    chain[:] = [c for c in chain if not isinstance(c, Comp.Plain) or c.text]
    return any(not isinstance(c, (Comp.Reply, Comp.At)) for c in chain)


async def apologize(brain, event, words=None) -> None:
    """她这一轮没能写出来，补一句。"""
    try:
        mid = getattr(event.message_obj, "message_id", None)
        head = [Comp.Reply(id=str(mid))] if event.get_group_id() and mid not in (None, "") else []
        await event.send(MessageChain(head + [Comp.Plain(text=random.choice(words) if words else sorry(brain, event))]))
    except Exception as exc:
        logger.debug("[白饭] 补一句没发出去：%s", type(exc).__name__)
