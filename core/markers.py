"""模型回复里的小标记：[发表情:类别]、[贴:名称]、[发语音]、[戳]、[PASS]。

模型用这些标记告诉插件"我想配张表情包 / 只贴个表情 / 这次不说话"，
插件在消息发出去之前把标记摘掉，换成真正的动作。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .util import model_body

PASS_TOKEN = "[PASS]"
NOTE = "note"  # 群记录里「[发了今天的水群榜……]」这种备注行的 uid，见 sending.note_sent

_OPEN = r"[\[【〔]"
_CLOSE = r"[\]】〕]"
STICKER_RE = re.compile(
    _OPEN + r"\s*发表情(?:包)?\s*[:：]\s*([^\]】〕\n]{1,12}?)\s*" + _CLOSE
)
REACT_RE = re.compile(_OPEN + r"\s*贴(?:表情)?\s*[:：]\s*([^\]】〕\n]{1,12}?)\s*" + _CLOSE)
PASS_RE = re.compile(_OPEN + r"\s*PASS\s*" + _CLOSE, re.IGNORECASE)
TONE_RE = re.compile(_OPEN + r"\s*语气\s*[:：]\s*([^\]】〕\n]{0,64})" + _CLOSE)


def voice_tone(text):
    from .live_audio import MOODS
    tags = TONE_RE.findall(text)
    if len(tags) == 1:
        found = re.fullmatch(r"\s*([^:：\s]+)\s*[:：]\s*([123])\s*", tags[0])
        if found and found[1] in MOODS:
            return found[1], int(found[2])
    return "自然", 2


VOICE_RE = re.compile(_OPEN + r"\s*发语音\s*" + _CLOSE)
POKE_RE = re.compile(_OPEN + r"\s*戳(?:一戳|回去|他|她|TA)?\s*" + _CLOSE)
# 聊天记录里，它发过的语音、表情、戳一戳是用下面这几种写法标出来的。
# 模型有时会照着记录的样子写，而不是用上面的标记——意思是一样的，照样认，绝不能漏到群里
VOICE_ECHO_RE = re.compile(_OPEN + r"\s*语音\s*" + _CLOSE)
STICKER_ECHO_RE = re.compile(_OPEN + r"\s*表情(?:包)?\s*[:：]\s*([^\]】〕\n]{1,30}?)\s*" + _CLOSE)
POKE_ECHO_RE = re.compile(_OPEN + r"\s*戳了戳[^\]】〕\n]{0,20}" + _CLOSE)
# 聊天记录里，别人引用消息时前面标着 〔回「那句话」〕；它要是照着写，直接摘掉
QUOTE_ECHO_RE = re.compile(_OPEN + r"\s*回\s*「[^\n」]{0,60}」\s*" + _CLOSE)
# 功能替她发东西后留的备注（sending.note_sent）。照着写也发不出歌来，摘掉
NOTE_ECHO_RE = re.compile(_OPEN + r"发了(?:一首歌：|一篇见闻《|一张自己做的表情|今天的群日报|(?:今日|昨日|本周|本月|近 7 天)的?水群榜)[^\]】〕\n]{0,70}" + _CLOSE)

# 她顺手标的「我听懂了什么」，见 tells.py。只给代码看，任何出口都不能有。这里认的是写对了的那几个词，
# 写歪的由 tells.take 在回复刚拿到时一并摘掉。
# 没有冒号的只认方括号加单个「标」：「（标注结果）」「标记结果」是正常话。
TELL_WORD = "认真|認真|收尾|别找|別找|别问|別問|结果|結果"
TELL_COLON = r"[:：=＝∶﹕︰]"
TELL_GAP = r"[\s\u200b-\u200f\u2060-\u2069\ufeff]*"   # 空白和看不见的字符
_WORDS = ("(?:" + TELL_WORD + r")(?:[\s\u200b,，、/|｜;；+&]*(?:[标標]" + TELL_COLON + ")?(?:" + TELL_WORD + "))*")
TELL_RE = re.compile(
    r"[`*_]{0,3}\\?(?:"
    r"[\[【〔［]" + TELL_GAP + "[标標]" + TELL_GAP + "(?:" + TELL_COLON + r"|[-—－·→|｜,，])?" + TELL_GAP + _WORDS + TELL_GAP + r"\\?[\]】〕］]"
    r"|[\[【〔［{<（(「『《〈⟦‹]" + TELL_GAP + r"(?:[\"“'‘]?[标標][\"”'’]?" + TELL_GAP + TELL_COLON
    + r"|[标標](?:记|記|注|註|签|籤)\s*[:：])" + TELL_GAP + r"[\"“'‘]?" + _WORDS + r"[\"”'’]?" + TELL_GAP + r"\\?[\]】〕］}>）)」』》〉⟧›])[`*_]{0,3}")


@dataclass
class Parsed:
    text: str  # 摘掉标记后的正文
    sticker: str = ""  # 想发的表情包类别
    react: str = ""  # 想贴的小表情名称
    passed: bool = False  # 选择不说话
    voice: bool = False  # 想用语音说这句
    poke: bool = False  # 想戳对方一下


def passed(text: str) -> bool:
    """她选择不说话。没写完的 [PASS、整条只有 PASS 也算。"""
    text = model_body(text or "").strip()
    if not PASS_RE.fullmatch(text.strip("`")):
        text = re.sub(r"```[\s\S]*?(?:```|\Z)|`[^`\n]+`", "码", text)  # 代码里的不算
    first = PASS_RE.match(text)
    # 开头或结尾的才是在选择，中间的是在讲这几个字（「写着 [PASS] 就是过了」）
    return bool(first or PASS_RE.fullmatch(text.strip("`")) or re.search(PASS_RE.pattern + r"[。.\s]*\Z", text, re.I) or re.search(_OPEN + r"\s*PASS\s*\Z|\APASS[.。]?\Z", text))


def strip(text: str) -> str:
    """只摘标记，不解析。"""
    return strip_actions(model_body(text or ""))


def strip_actions(text: str) -> str:
    text = STICKER_RE.sub("", text)
    text = REACT_RE.sub("", text)
    text = PASS_RE.sub("", text)
    text = TONE_RE.sub("", text)
    text = VOICE_RE.sub("", text)
    text = POKE_RE.sub("", text)
    text = VOICE_ECHO_RE.sub("", text)
    text = STICKER_ECHO_RE.sub("", text)
    text = POKE_ECHO_RE.sub("", text)
    text = QUOTE_ECHO_RE.sub("", text)
    text = NOTE_ECHO_RE.sub("", text)
    text = TELL_RE.sub("", text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()


def parse(text: str) -> Parsed:
    text = model_body(text or "")
    sticker = STICKER_RE.search(text) or STICKER_ECHO_RE.search(text)
    react = REACT_RE.search(text)
    return Parsed(
        text=strip_actions(text),
        sticker=sticker.group(1).strip() if sticker else "",
        react=react.group(1).strip() if react else "",
        passed=bool(PASS_RE.search(text)),
        voice=bool(VOICE_RE.search(text) or VOICE_ECHO_RE.search(text)),
        poke=bool(POKE_RE.search(text) or POKE_ECHO_RE.search(text)),
    )
