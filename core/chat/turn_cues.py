"""只识别本轮发言中明确的会话边界，不从群友的引用推断长期偏好。"""
from __future__ import annotations

import re

_END = re.compile(
    r"(?:(?:好[的啦了]?|行|嗯|知道了|谢谢[啦你]?|收到|行了)[ ，,。]*)?"
    r"(?:先?不聊了|先这样[吧啦]?|就这样吧|回头聊|聊到这[里儿]?吧?|别再问了|到此为止|不用回[复]?了|我去睡了|先睡啦)"
    r"[。！!~～…\s]*"
)
_TURN = re.compile(r"^(?:算了[，,。 ]*)?(?:不说这个了|别提这事了|换(?:个|一个)?话题|说点别的|不聊这个|说回正事|说回刚才)")
_NO_ADVICE = re.compile(r"^(?:我(?:就|只|只是)?(?:想)?(?:吐槽|说说|发发牢骚)|(?:你)?(?:不用|不要|别)(?:再)?(?:问了|追问|说教|劝我|催我|管我|提醒我|教我|给(?:我)?建议))")
_SHORT = re.compile(r"^(?:请|能不能|你)?(?:说重点|少说两句|简短(?:点|一点|回答)|别啰嗦|别重复|只(?:说|要|给我)结论)")


def ended(text: str) -> bool:
    text = str(text or "").strip()
    return len(text) <= 120 and bool(_END.fullmatch(text))


def cue(text: str) -> str:
    """返回固定提示片段，仅用于明确对话；不跳过用户提问。"""
    text = str(text or "").strip()
    if ended(text):
        return "对方已经收尾了。需要回应就简短接住，不再追问、叮嘱或另起话题。"
    if _TURN.search(text):
        return "对方在换话题。只接新话题，不接着追问上一件事。"
    if _NO_ADVICE.search(text):
        return "尊重对方刚说的界限。停下被拒绝的劝说或追问，有明确的新问题就直接回答。"
    if _SHORT.search(text):
        return "按对方的要求精简回复。回答本轮要点，不重复解释或附带问题。"
    return ""
