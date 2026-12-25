"""QQ 本人照识别。用户本轮文字决定画面，工具描述仅用于回退分类。"""
import re

import astrbot.api.message_components as Comp

from ...core import myself
from .core import selfie as selfie_prompt


# 要画的是她本人（自拍、合照、镜子里）：这时才把她画进去
SELFIE = re.compile(r"自拍|合照|合影|镜子|本人|我的样子|我长|露脸|全身照|半身照")
# 不是自拍时：照片是她拿手机拍的，她在镜头后面
POV = "用自己的手机拍的，拍的人在镜头后面，画面里不要出现人，最多露出拍的人的一只手"


WHO = "角色"  # 画图提示词里怎么称呼她。写名字的话，叫年糕、豆包的会被画成吃的


def is_selfie(prompt: str) -> bool:
    return bool(SELFIE.search(str(prompt or "")))


# 只识别本条消息里清楚指向白饭本人的请求。工具生成的描述可能丢失主语或只写了动作。
# 不把聊天原文、引用、历史或昵称拼进画图请求。
_SELFIE_WORD = rf"(?:{selfie_prompt.WEATHER})?自拍(?!杆|棒|架|教程|技巧|模式|的(?:人|女生|女孩|男生|男孩|男人|女人|小猫|小狗|猫|狗))"
_PORTRAIT_NOUN = rf"(?:{selfie_prompt.OUTFIT_SHOT}|{_SELFIE_WORD}|半身照|全身照|正脸照?|大头照|近照|个人照|生活照|证件照|写真|照片|相片|自画像|样子)"
_WANT_FACE = re.compile(
    rf"(?:你|妳|白饭)(?:本人|自己)?的?(?:一张|张|今天的|现在的|刚睡醒的)?{_PORTRAIT_NOUN}"
    rf"|(?:你|妳|白饭)(?:在|刚|正|穿|戴|坐|站|躺|抱|和|跟|与|一边|今天|现在).{{0,36}}?的?(?:{_SELFIE_WORD}|半身照|全身照|合照|合影|照片)"
    r"|(?:拍|画|发|来|晒|给我看|看看|看下|看一下)(?:一?[张幅下个])?(?:你|妳)(?:本人|自己|长什么样|长啥样|的脸)(?:吧|呀|嘛|呢|[啊呗~])?$"
    rf"|(?:画|发|晒|来|拍|看看|给我)(?:一?张|一?个|份)?(?:你的|白饭的)?(?:全身|半身|正脸|近景|对镜|正面|侧脸)?{_SELFIE_WORD}"
    rf"|^(?:(?:请|帮我|给我|再)*(?:画|发|来|拍|晒|看看)(?:一?张|一个)?)?{selfie_prompt.OUTFIT_SHOT}(?:吧|呀|嘛|呗|啊|$)"
    rf"|^{_SELFIE_WORD}(?:一张|照|吧|给我|要|用|换|来|改|拍|$)"
    r"|(?:我和你|你和我|你跟我|我跟你)(?:一起)?的?(?:合影|合照)"
    r"|(?:yourselfie|selfieofyou|photoofyou)\b", re.I)
_NO_PORTRAIT = re.compile(
    r"(?:别|不要|不是|不用|无需|不想看|不许|禁止)(?:再|给我|发|拍|画|来|一张|张|你|白饭|本人|的|用){0,8}"
    rf"(?:{selfie_prompt.OUTFIT_SHOT}|{_SELFIE_WORD}|出镜|露脸|照片|形象|参考图|自己)|(?:不要|别)画你(?:自己|本人)?(?:$|[，,。！!])")
_OTHER_SUBJECT = re.compile(
    rf"(?:朋友|同学|别人|她|他|猫|狗|宠物|我)的{selfie_prompt.OUTFIT_SHOT}|"
    r"自拍(?:杆|棒|架|教程|技巧|模式|的(?:人物|人|女生|女孩|男生|男孩|男人|女人|猫|狗|小猫|小狗))"
    rf"|(?:朋友|同学|别人|她|他|猫|狗|宠物)的?{_SELFIE_WORD}"
    rf"|(?:帮我画|画|发|看)(?:一?张)?我(?:自己)?的?{_SELFIE_WORD}"
    r"|(?:你|白饭)(?:自己)?(?:做|养|拍)的(?:猫|狗|宠物|午饭|晚饭|早餐|房间|风景|饭|菜)"
    r"|(?:你|白饭)(?:自己)?的(?:猫|狗|宠物|午饭|晚饭|早餐|房间|风景|朋友|同学)(?:的?(?:照片|相片|自拍)|$)")
_NAMED_PORTRAIT = re.compile(rf"^白饭(?:的|本人)?[ ，,]*(?:{selfie_prompt.OUTFIT_SHOT}|(?:全身|半身|对镜|近景)?{_SELFIE_WORD}|合照|合影|全身照|半身照|照片|正脸|自画像)")


def current_text(event, sure: bool = False) -> str:
    try:
        parts = event.get_messages() or ()
        plain = "".join(part.text for part in parts if isinstance(part, Comp.Plain))
    except (AttributeError, TypeError):
        parts, plain = (), ""
    if not parts:
        plain = getattr(event, "message_str", "") or ""
    return myself.own(plain[:4096], sure)  # 只用来识别，她的名字一律写成「白饭」


def named(command: str) -> str:
    """/画 后面的话。「白饭自拍」是固定写法，叫什么名字都能用。"""
    command = command.strip()
    you = re.match(r"你(?:自己|本人)?的?(?=(?:自拍|照片(?![墙框夹集册])|相片|全身|半身|对镜|近景|合照|合影|正脸|自画像))", command)
    if you:  # 「你的照片」「你自己的自拍 写实」
        return myself.NAME + command[you.end():]
    you = re.match(r"你(?:自己|本人)(?=$|[\s，,。.！!]|在|穿|站|坐|戴|拿|抱)|你[\s。.！!]*$", command)
    rest = command[you.end():] if you else ""
    if you and re.search(r"的[^的，, ]{1,6}$", rest) and not re.search(r"着|了|[裙衣服装裤鞋帽衫袍甲套]子?$", rest):
        you = None  # 「你自己拿手的菜」「你自己戴的手表」画的是那样东西
    if you:  # 「你自己」「你自己 写实」「你自己在海边」
        return myself.NAME + "自拍 " + command[you.end():].lstrip(" ，,。.！!")
    return command if command.startswith(myself.NAME + "自拍") else myself.own(command)


def requested_selfie(event, prompt: str, about_self: bool) -> bool:
    text = re.sub(r"[^\S\n]+", "", selfie_prompt.picture_text(current_text(event)))
    if _NO_PORTRAIT.search(text):
        return False
    # 只处理已进入工具的消息。明确的本人请求不受其他分句中配角、道具影响。
    other = False
    for clause in re.split(r"[，,。？！!?；;\n]", text):
        if _WANT_FACE.search(clause) or _WANT_FACE.search(selfie_prompt.without_style(clause)):
            return True
        if _OTHER_SUBJECT.search(clause):
            other = True
    return not other and about_self and is_selfie(prompt)


def self_prompt(prompt: str, where: str, look: str, style: str, *, selfie=None) -> str:
    """画她自己时的完整提示词：要画什么 + 她此刻的情况 + 她的样子（自拍）或她的视角（别的）+ 画面风格。"""
    parts = [str(prompt or "").strip().rstrip("。.")]
    if where:
        parts.append(where.rstrip("。."))
    if selfie is None:
        selfie = is_selfie(prompt)
    if selfie:
        if look:
            parts.append("画面里的人：" + look.strip().rstrip("。."))
    else:
        parts.append(POV)
    if style:
        parts.append(style.strip().rstrip("。."))
    return "。".join(p for p in parts if p)
