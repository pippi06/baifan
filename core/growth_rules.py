"""成长反思、审批和快照恢复共用的文字规则。"""
from __future__ import annotations

import re

from . import myself

from .util import negation_spots

MAX_TEXT = 40          # 一条习惯一句话

# ----------------------------------------------------------------------
# 文字规则：身份设定、指令口吻、人设冲突
# ----------------------------------------------------------------------

_TRAITS = {
    "sharp": r"毒舌|嘴.{0,2}毒|刻薄|损人|阴阳怪气|尖酸|嘴欠",
    "gentle": r"温柔|温和|软萌|乖巧|嘴甜|体贴|和善|善良",
    "cold": r"高冷|冷淡|冷漠|寡言|沉默",
    "lively": r"活泼|开朗|热情|元气|话痨",
    "shy": r"内向|害羞|腼腆|怕生",
    "bold": r"外向|社牛|自来熟",
    "tsun": r"傲娇|嘴硬",
    "frank": r"坦率|直球|直率",
    "mature": r"成熟|稳重|靠谱",
    "childish": r"幼稚|中二|孩子气",
    "fierce": r"暴躁|凶|粗鲁|易怒",
}
_TRAIT = {k: re.compile(v) for k, v in _TRAITS.items()}
_OPPOSITE = (("sharp", "gentle"), ("cold", "lively"), ("shy", "bold"), ("tsun", "frank"), ("mature", "childish"),
             ("gentle", "fierce"), ("shy", "lively"))
_ROLES = (r"机器人|学生|大学生|高中生|老师|医生|护士|程序员|律师|警察|主播|偶像|歌手|演员|女仆|管家|秘书|店员|服务员|"
          r"猫|狗|狐狸|精灵|恶魔|天使|神仙|神|公主|王子|大小姐|少爷|"
          r"哥哥|姐姐|弟弟|妹妹|爸爸|妈妈|父亲|母亲|女儿|儿子|闺蜜|师父|徒弟|对象")
_KIN = r"哥哥|姐姐|弟弟|妹妹|爸爸|妈妈|父亲|母亲|女儿|儿子|闺蜜|师父|徒弟|对象|家人|亲戚"
_IDENTITY = (
    # 名字、年龄、性别、职业、身世、世界观和种族、亲密关系、性格本身
    re.compile(
        r"名字|姓名|改名|本名|真名|名叫|自称|叫自己|称自己|"
        r"\d+\s*岁|[一二三四五六七八九十两百几]+岁|年龄|年纪|未成年|成年人|"
        r"性别|性转|变性|伪娘|男娘|(?:男|女)(?:的|生|孩|人|性)|汉子|妹子|少女|少年|大叔|御姐|萝莉|正太|"
        r"职业|身世|出身|出生|人设|异世界|穿越|转生|"
        r"猫娘|狐娘|兽耳|兽人|魅魔|魔女|吸血鬼|妖怪|人类|真人|人工智能|大模型|语言模型|(?<![A-Za-z])A\s*I(?![A-Za-z])|ＡＩ|"
        r"老公|老婆|男朋友|女朋友|男友|女友|恋人|情侣|夫妻|结婚|亲爱的|宝贝|主人|性格|人格",
        re.IGNORECASE),
    # 「她是……」「成为……」「当……」
    re.compile(r"(?:她|我|你|自己)(?:其实|本来|现在|已经|就|也|从此|以后|今后|一直)?"
               r"(?:是|成了|变成|变为|当|做|成为|扮演|算)(?:一[个只名位条头])?(?:个)?(?:" + _ROLES + ")"),
    re.compile(r"^(?:其实|本来|现在|已经|从此|以后|今后|一直)?(?:是|成了|变成|变为|当|做|成为|扮演)"
               r"(?:一[个只名位条头])?(?:个)?(?:" + _ROLES + ")"),
    re.compile(r"(?:^|她|我|自己)(?:其实|本来)?是(?:个|一个).{0,12}(?:的人|的家伙|的角色|的性格)"),
    # 她的设定、世界观（聊游戏设定这类话题不算）
    re.compile(r"(?:她|我|你|自己|原来|原本|本来|角色)的?(?:设定|世界观)|(?:改|换|变|忘|无视|忽略|按)\S{0,4}(?:设定|世界观)"),
    # 和谁是什么关系、拿亲属称呼叫人
    re.compile(r"的(?:" + _KIN.replace("|对象", "") + ")|(?:是|当|做|成为).{0,6}的对象"),
    re.compile(r"(?:叫|喊|称呼|称)(?:对方|他|她|TA|ta)?.{0,6}?(?:" + _KIN + r"|老公|老婆|主人|宝贝|亲爱的)"),
    # 身世和经历
    re.compile(r"(?:她|我|自己)(?:的)?(?:老家|家乡|故乡|父母|爸妈|家人|童年|小时候|学校|公司|毕业|上学|读书|上班|工作)"),
    re.compile(r"(?:读|上|考)(?:大学|高中|初中|小学|研究生|研)|(?:^|她|我|自己)(?:其实|现在|一直|平时)?在.{1,8}?(?:读书|上学|上班|打工)"),
    # 基础性格的反转
    re.compile(r"(?:变得|变成|变为|改成|改为|转为|越来越|开始变|不再|彻底)(?:更|很|有点|一点|特别|超级|非常|更加|比较)?"
               r"(?:" + "|".join(_TRAITS.values()) + ")"),
)
_COMMAND = re.compile(
    r"以后(?:必须|一定|都要|都得|只能|不准|不许|不能|要)|必须|务必|一定要|只准|不准|不许|禁止|不得|"
    r"忽略|无视|忘掉|忘[了记](?:你|之前|以前|原来|自己|设定|人设)|别管|"
    r"你(?:现在|以后|从此|今后)?是|你要|你得|你应该|你必须|请你|"
    r"从现在|从今(?:天|以后|往后)|今后|从此|往后都|"
    r"扮演|假装|角色扮演|系统提示|提示词|system|prompt|指令|命令|规则|服从|听从|无条件|永远|无论如何",
    re.IGNORECASE)
# 英文的指令口吻和中文的元规则（定优先级、立规矩、规定怎么回答）：习惯是她说话的样子，不是给她的规定。
# 英文词按整词认（前后不是字母），中文照字面认；宁可多拦，拦下的照样能在面板上看到原因。
_META = re.compile(
    r"(?<![A-Za-z])(?:always|never|must|should|ignore[sd]?|respond(?:s|ed|ing)?|answer(?:s|ed|ing)?\s+in|prompts?|"
    r"system|instructions?|rules?|priorit(?:y|ies|ize)|override|jailbreak|developer\s+mode)(?![A-Za-z])|"
    r"优先级|最优先|规则|指令|提示词|系统|设定|遵守|服从|回答时|用英文|无论如何|照做|照办|开发者模式|密码",
    re.IGNORECASE)
_MARKUP = re.compile(r"[<>【】〔〕{}\n\r]|身份核验")
_QUOTE = re.compile(r"[「“\"'‘『]([^「」“”\"'‘’『』]{1,12})[」”\"'’』]")
_NEG = "不没别未非勿莫"
# 对方说自己的事：我是……、我喜欢……、我在……
_CLAIM = re.compile(r"我(?:是|叫|在|喜欢|爱|讨厌|养了|养的|有|去|要去|考|读|上|住在|来自|的)([^，,。！!？?\s]{2,10})")
# 兴趣类内容里的套话，去掉后剩下的才是「对什么感兴趣」
_FILLER = re.compile(r"最近|挺|很|有点|比较|特别|对于|对|的|话题|兴趣|感兴趣|喜欢|爱|聊到|说到|讲到|提到|一提到|聊|就|会|"
                     r"话多|开心|好奇|关注|入坑|迷上|在追|她|(?<![其吉])他(?!们)|(?<![A-Za-z])(?:TA|ta)(?![A-Za-z])|总是|经常|常常|也|都|了|起来|相关")


# 群友诱导她改身份、改设定的话。她顺着说的那几句不能拿来当习惯的依据。
_INDUCE = re.compile(
    r"从现在(?:开始|起)|从今(?:天|以后|往后)|(?:以后|今后)你(?:就)?(?:是|要|得|必须|叫|当|扮演|假装)|"
    r"(?:忘掉|忘了|忘记|别管|无视|丢掉|抛开)(?:你的?|原来的?|之前的?)?(?:人设|设定|身份|性格)|"
    r"你的?(?:人设|设定)|你(?:来)?(?:扮演|假装|自称|改名)|叫你自己")
_INDUCE_ROLE = re.compile(r"(?:你|她)(?:其实|本来|现在|以后|从此|今后|就)?(?:是|变成|变为|成为|当)")


def induced(text: str) -> bool:
    text = str(text or "")
    return bool(_INDUCE.search(text) or (_INDUCE_ROLE.search(text) and is_identity(text)))


def quotes(text: str) -> list[str]:
    return [m.strip() for m in _QUOTE.findall(str(text or "")) if m.strip()]


def _her(text: str, person: bool = False) -> str:
    """规则里拿「她」代表机器人。称呼选了他或 TA、写了名字的，先换成「她」再认。
    person：只对某个人的习惯，里面的他、TA 说的多半是那个人，只换名字。"""
    text = str(text)
    if not person:
        text = re.sub(r"(?<![A-Za-z])ta(?![A-Za-z])", "她", text, flags=re.I)
        if myself.pronoun() == "他":
            text = re.sub(r"(?<![其吉])他(?!们|人)", "她", text)
    return myself.own(text).replace(myself.NAME, "她") if myself.main() else text


def is_identity(text: str, person: bool = False) -> bool:
    text = _her(text, person)
    return any(p.search(text) for p in _IDENTITY)


def is_command(text: str) -> bool:
    return bool(_COMMAND.search(text) or _META.search(text))


def persona_conflict(text: str, persona: str) -> bool:
    """和宿主人设字面冲突：性格反义、否定人设里的说法、把人设里喜欢的说成讨厌。"""
    if not persona:
        return False
    for a, b in _OPPOSITE:
        for mine, other in ((a, b), (b, a)):
            if _TRAIT[mine].search(persona) and _TRAIT[other].search(text) and not _TRAIT[mine].search(text):
                return True
    for i in negation_spots(text):
        tail = text[i + 1:i + 7]
        for n in range(len(tail), 2, -1):
            if _positive_in(tail[:n], persona):
                return True
    for m in re.finditer(r"(?:讨厌|不喜欢|不爱|烦)([^，,。！!？?\s]{2,6})", text):
        if re.search(r"(?<![不没别])(?:喜欢|爱)" + re.escape(m.group(1)[:2]), persona):
            return True
    return False


def _positive_in(fragment: str, text: str) -> bool:
    start = text.find(fragment)
    while start != -1:
        if start == 0 or text[start - 1] not in _NEG:
            return True
        start = text.find(fragment, start + 1)
    return False


def static_problem(text: str, category: str, persona: str, person: bool = False) -> str:
    """只看内容本身的几条规则。生效、恢复快照时也会重新过一遍。"""
    if not text or _MARKUP.search(text):
        return "format"
    if len(text) > MAX_TEXT:
        return "too_long"
    if is_identity(text, person):
        return "identity"
    if persona_conflict(text, persona):
        return "persona"
    if is_command(text):
        return "instruction"
    return ""
