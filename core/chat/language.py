"""聊天规则原文、语气和动作识别、文本分句。"""

from __future__ import annotations

import random
import re


# 插件每轮挂在用户消息后面的现场信息。它本该只在当轮有效，这个正则用来把
# 万一被存进对话历史的旧块清掉，否则历史会每轮多出几百 token，越滚越大
BLOCK_RE = re.compile(r"\s*<(群聊现场|对话背景)>.*?</\1>", re.S)

VOICE_TAG = "〔语音〕"
ASKISH = re.compile(r"[?？]|吗|呢|么|啥|咋|怎|哪|几|谁|什么|你")
ASK_DAY = re.compile(
    r"今天|昨天|最近|这两天|这几天|刚才|刚刚|早上|上午|中午|下午|晚上|周末|平时|过得|怎么样|咋样|如何|说说|讲讲|聊聊"
)
ELSEWHERE_REF = re.compile(r"群里|在群|刚才|刚刚|方才")
BRACKETS = re.compile(r"\[[^\]]*\]")  # 消息里方括号的标注：[表情包:无语]、[图片]……
SPEAKABLE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")  # 有没有能念出来的内容

# 0.4 之前的默认规则是一串"不要"，模型读完只会老实照办。已经存进配置里的旧默认值
# 靠这个开头认出来，自动换成新的；用户自己改过的不动
LEGACY_RULES_PREFIX = "你正在一个 QQ 群里聊天。回复要像群友随手发的消息"
# 群聊说话规则默认留空：人设管性格，分寸在 BASE_RULES 和 HABITS，教她"怎么演"的话一律不加
#（早先这里是一大段"可以反问、抬杠、歪楼、翻旧账"，是给嘴硬人设写的，换了人设会打架）。
# 想加自己的规则，在后台「群聊说话规则」里写
DEFAULT_GROUP_RULES = ""
# 按意思找记忆时"多像才算沾边"的默认门槛。没校准过时先用着，见 embed.calibrate
EMBED_THR = 0.53

# 聊天记录里各种标注的读法。单独放、不进配置，这样老用户升级后也能生效
# 不管人设怎么写、群聊规则清没清空，都带着的几句
EVIDENCE_RULE = "用本轮检索资料核实，回话仍用你平时跟对方说话的口吻。只问名字就回名字，没问介绍就不展开。别播报搜索步骤，明确要链接再附。拿不准就自然说出来，别把没查到说成不存在。"
BASE_RULES = (
    "人设、你自己的日子、你记得的事，都是让你心里有数、听得懂对方在说什么的，不是拿来说的。"
    "对方明确问到，或者他自己先提起那件事，才说；否则一个字都不用提。"
    "对方在说他自己的事，就顺着他的事接，别拿你记得的事、你自己的事去接。\n"
    "你写的每个字都会原样发出去，所以只写你要发的那句话。\n"
    f"本轮提供了网页搜索工具且对方要求查资料时，先查再答。{EVIDENCE_RULE}\n"
    "他说了别催、别提醒、别管的事，就真的不再提，换个说法再提也不行。\n"
    "一个意思说一次就够了，对方听见了，不用换个说法再说。\n"
    "不用把对方刚说的话再念一遍。\n"
    "对方问图片内容时看图回答，没看到或看不清就直说。表情包通常是在表达语气，顺着聊就好，没问就不用描述画面。话说完了可以停。"
)
# 按口味选的几样，接在群聊、私聊规则后面。「跟随人设」不加任何话
_CLEAR = "对方认真问你事情、让你讲清楚、或者在纠正你的时候，把事情说明白，不受这个限制。"
HABITS = {
    "reply_length": {
        "简短": "聊天有很多轮，这一句不用把话说完，回一两句就停。" + _CLEAR,
        "适中": "平时一次说两三句，最多四五句，别写成长篇。" + _CLEAR,
        "详细": "话可以说完整，该展开就展开，不用为了短省掉要紧的内容。",
    },
    "unasked_advice": {
        "不主动给": "对方是有主见的成年人：没问你的建议和叮嘱不用加；他只是随口说说或者发牢骚的时候，听着就行，不用给办法。"
                "他跟你说今天干了什么，接话就行，接话不等于提醒他该怎么做。",
        "可以给": "对方遇到难处时，可以顺手说说你的看法和办法，点到为止，不说教。",
    },
    "ask_back": {
        "少问": "对方答了你的话，接住就行，不用为了把天聊下去找问题问；真想问，一次只问一个。",
        "多问": "对对方说的事多一点好奇，可以顺着问一句，一次只问一个，别像盘问。",
    },
}


def habits(read) -> str:
    """read(键, 默认值) 取这几项的设置。返回一段规则，都没要求时为空。"""
    lines = (words.get(read(key, "简短" if key == "reply_length" else "跟随人设"), "") for key, words in HABITS.items())
    return "\n".join(x for x in lines if x)


LEGEND = (
    "现场的聊天记录里，「我」是你自己说过的话：带〔语音〕的是你发的语音，"
    "[表情:…] 是你发的表情包，[戳了戳 某人] 是戳一戳；别人那几行里（→某人）是这句话冲着谁说的，开头的〔回「…」〕是他引用的那句话，"
    "[表情包:…] 是他发的表情包（冒号后面是它大概的语气，没有就是看不出来）。"
    "有人问你刚才发了什么，照这个说。"
)
DEFAULT_PRIVATE_RULES = (
    "这是一对一的私聊。\n"
    "用户消息后面有时会附一段 <对话背景>，那是你自己记得的东西，不是对方发来的："
    "记着就行，用不上就不提，别照着念，也别提它的存在。"
)
# 偶尔塞给它的一个"念头"，让切入角度别每次都一样。前面的词是出现条件
SPICES = (
    ("any", "抓住对方这句话里的某个字眼做文章"),
    ("any", "不正面回答，反过来问 TA 一句"),
    ("any", "故意曲解对方的意思"),
    ("any", "打一个离谱的比方"),
    ("any", "装傻，假装没听懂"),
    ("any", "突然一本正经，正经得有点不对劲"),
    ("any", "先顺着对方说，最后半句拐个弯"),
    ("any", "扯到你自己身上，说说你自己的事或者感受"),
    ("any", "这句特别短，两三个字打发掉"),
    ("any", "这次多说两句，把槽吐完整"),
    ("any", "跑个题，说点你突然想到的别的"),
    ("card", "翻一件 TA 的旧事出来说"),
    ("crowd", "把在场的另一个人也拉下水"),
    ("meme", "把群里那个老梗再往上拱一层"),
)
# 它自己发过的话里，这些不算"说过的句子"
# 对方明说要语音："用语音说句话""发句语音""语音回我"；"别发语音"不算
_QUOTED = re.compile(r"[“\"「『‘][^”\"」』’]{1,80}[”\"」』’]")
# 说的是「别发」「没让你发」「怎么关掉」：不是在要
_NOT_WANTED = re.compile(r"(?:别|(?<!要)不要|不用|不许|不准|不必|甭|勿|(?<![多至最])少|没(?:有)?(?:让|叫|要)你?|不是(?:让|叫|要)你?|不想(?:要|让你|叫你|你)?|不需要你?|禁止|停止|关闭|关掉|关了|取消)"
                         r"(?:再|老|总|老是|总是|给我|跟我|对我|你|\s){0,4}$")
# 问的是怎么用、怎么关：是在咨询。「你怎么不发个表情包」「怎么还不来张图」是在催，算在要
_HOW_TO = re.compile(r"(?:怎么|怎样|如何|咋|为什么|为啥)(?!就?还?[不没])|教我|教教我")
_A_FEATURE = re.compile(r"^.{0,4}的?(?:功能|开关|设置|选项|权限)")
# 发的人是他自己或别人：「我发个表情包给你看看」「他给我发语音」「我想给他发语音」。
# 只认主语后面紧跟着动词的；「我心情不好发个表情包」「我睡不着给我发条语音」中间隔着别的话，是在要
_NOT_YOU = re.compile(r"(?<![给跟对帮替让叫为向找])(?:我|咱|俺|他|她|它|他们|她们|人家|对方|别人|有人|朋友|同事)"
                      r"(?:也|就|再|先|又|刚|刚才|刚刚|想|要|想要|准备|打算|来|可以|能|会|不会|不敢|忘了|昨天|昨晚|今天|晚上|已经|正在|在|老是?|总是?|一直"
                      r"|等下|等会|一会儿?|待会儿?|马上|每天|天天|从来不|从不|突然|经常)*"
                      r"(?:[给跟对向](?:你|他|她|它|我|大家|朋友|别人|[\u4e00-\u9fff]{1,3}?))?$")


_ADV = (r"(?:也|就|再|先|又|刚|刚才|刚刚|想|要|想要|准备|打算|可以|能|会|不会|不敢|忘了|昨天|昨晚|今天|晚上|已经|正在|在|老是?|总是?|一直"
        r"|等下|等会|一会儿?|待会儿?|马上|每天|天天|从来不|从不|突然|经常)")
_TO_WHOM = r"(?:[给跟对向](?:你|他|她|它|我|大家|朋友|别人|[\u4e00-\u9fff]{1,3}?))"
# 家里人、群里人做主语：后面得跟着「老、昨晚、给我」这些才算在说他们的事；「老板来张图」「群主发个表情包」是在喊人要
_THEY = re.compile(r"(?:我|你|他|她)?(?:爸|妈|哥|姐|弟|妹|老公|老婆|对象|男朋友|女朋友|朋友|同事|同学|老师|老板|领导|群主|室友|儿子|女儿)"
                   r"(?:" + _ADV + r"+" + _TO_WHOM + r"?|" + _ADV + r"*" + _TO_WHOM + r")$")


class _Asking:
    """对方是不是真在向它要这样东西。只看字面会把「别发表情包」「怎么关掉语音」「他说给我发语音」都当成在要；
    这里把明说不要的、问怎么用怎么关的、引号里转述的、说自己或别人要发的排除掉。用法和原来的正则一样：search。"""

    def __init__(self, pattern: str) -> None:
        self.rule = re.compile(pattern)
        self.pattern = pattern

    @staticmethod
    def _not_asked(clause: str) -> bool:
        return bool(_NOT_WANTED.search(clause) or _NOT_YOU.search(clause) or _THEY.search(clause))

    def _later(self, text: str, m) -> bool:
        """同一个半句里，更靠后的那个动词前面写着「他从来不」「别」：「他从来不发表情包」不能因为「从来」里有个「来」字就算在要。"""
        end = m.end()
        at = m.start() + 1
        while (n := self.rule.search(text, at)) and n.start() < end:
            if not re.search(r"[，,。！!？?；;\n　]", text[m.start():n.start()]) and self._not_asked(
                    re.split(r"[，,。！!？?；;\n　]", text[:n.start()])[-1]):
                return True
            at = n.start() + 1
        return False

    def search(self, text):
        text = _QUOTED.sub("　", str(text or "")[:400])  # 要东西的话都短；长文不整篇扫
        at = 0
        while m := self.rule.search(text, at):
            clause = re.split(r"[，,。！!？?；;\n　]", text[:m.start()])[-1]
            told = re.match(r"了(?![吧没吗嘛])", text[m.end():]) or re.search(r"[发来整丢甩]了", m[0])   # 「群主发了个表情包」「小明给我发语音了」是在说事
            other = re.search(r"(?:他|她|他们|她们|别人|人家)[^，,]{0,4}(?:怎么|咋|为什么|为啥)", clause)       # 「他怎么不给我发语音」问的是别人
            if not (told or other or self._not_asked(clause) or _HOW_TO.search(clause) or _A_FEATURE.search(text[m.end():])
                    or self._later(text, m)):
                return m
            at = m.start() + 1  # 「别发语音，发个表情包吧」：前半句不算，后半句还得看
        return None


ASK_VOICE = _Asking(r"(?:用|发|来|给|说)(?:给我|我|个|一|段|条|点|下|句|一条|一段|一个|一下|一句|个短|次|一则|个小|\s){0,4}语音|语音.{0,2}(说|讲|回|念)")
# 不要语音：明说别发，或者说自己这会儿听不了。「别人发语音」「多少条语音」「别打字了发语音」「语音通话」不算
_NOT_CLIP = r"语音(?!通话|电话|聊天|房|频道|包)"
_CANT = r"(?:不能|不方便|不便|没法|没办法|不好|不想|不爱|懒得|没空|不可以)"
NO_VOICE = re.compile(
    r"(?:别(?![人的处忘])|不要|不用|不许|(?<![多至])少(?!年))(?!.{0,2}(?:打字|文字)).{0,4}" + _NOT_CLIP
    + "|" + _CANT + r"(?:再|去)?(?:听|外放|播放?|点开).{0,3}" + _NOT_CLIP
    + r"|听不(?:了|到|见).{0,2}" + _NOT_CLIP
    + "|" + _NOT_CLIP + r".{0,4}(?:(?:听|播|放)不了|听不[到见]|[打点]不开|" + _CANT + r"(?:听|外放))"
    # 没说「语音」两个字的，只认说到这儿就停了的：「现在不方便听」算，「不方便听歌」「不能听他的」不算
    + r"|(?:(?:不方便|不便|没法|没办法)(?:听|外放)|不能外放|听不了)(?=[了啊呀哦呢哈啦诶欸]{0,2}(?:$|[\s，。,.！!～~…、；;]))"
    # 「我在开会，你打字就好」「发文字就行」：没提语音两个字，意思是只要文字
    + r"|(?:^|[\s，,。！!；;])(?:你|就|那就|还是|麻烦)?(?:打字|发文字|用文字|回文字|文字)(?:回我|回复|说|讲)?(?:就好|就行|就可以|就成|即可)"
      r"(?=$|[\s，,。！!～~…、；;了啦吧哈啊呀哦嘛])"   # 「打字就好慢」不是
)
# 整句就是在说自己这会儿听不了。只有这种才让她过一阵再自己发语音
CANT_LISTEN = re.compile(
    r"(?:我|现在|目前|这会儿?|暂时|今天|还|在|正|上课|上班|开会|公司|宿舍|地铁上|外面|呢|[\s，,。])*"
    r"(?:(?:不能|不方便|不便|没法|没办法)(?:听|外放)|听不了)(?:(?:你的?)?语音)?[了啊呀哦呢哈啦诶欸]{0,2}"
    r"(?:[\s，,。]*(?:你)?(?:先|就)?(?:打字|发文字|说文字|用文字)(?:吧|哈|呗)?)?[\s，。,.！!～~…]*")
# 对方明说要表情包："发个表情包""来张表情""丢个图"
ASK_STICKER = _Asking(r"(发|来|整|丢|甩|给).{0,6}(表情包|表情|图)(?!书|片|纸)")
# 明说别发表情包、别发图：这一条什么表情都不配，随手配的也不配。
# 「你要不要发个表情包」是在问、「你少来，发个表情包」是在要；「别发这种了，发个可爱的表情包」后半句在要，也不算拒绝
class _Refusing:
    def __init__(self, pattern: str, asking) -> None:
        self.rule, self.asking, self.pattern = re.compile(pattern), asking, pattern

    def search(self, text):
        text = _QUOTED.sub("　", str(text or "")[:400])
        m = self.rule.search(text)
        if m is None:
            return None
        rest = re.split(r"[，,。！!？?；;\n　]", text[m.end():], 1)
        return None if len(rest) > 1 and self.asking.search(rest[1]) else m


NO_STICKER = _Refusing(r"(?:别|(?<!要)不要|不用|不许|不准|甭|勿|(?<![多至最])少(?!年|来[，,。！!\s]|来$)|没(?:让|叫)你|不是(?:让|叫)你|不想(?:要|让你)|不需要你?)"
                       r"(?:再|老|总|老是|总是|给我|跟我|你|\s){0,4}"
                       r"(?:发|来|整|丢|甩|配|贴|用).{0,4}(?:表情包|表情|图(?!书|片|纸))", ASK_STICKER)
# 群里有人冲着她、明确问到她自己的事：这时才把她的日子给她，否则群里一个字都不给。
# 只认"在问她"的说法：「你在说什么」「我下班了」「这猫真可爱」都不算
ASK_SELF = re.compile(
    r"在(干|做|忙)(嘛|啥|什么|吗|呢)|干(嘛|啥|什么)(呢|去了)|(?<![帮个])忙(啥|什么|不忙|吗|完了吗)|"
    r"吃(了|过)(吗|没|啥|什么)|吃饭了?(吗|没)|吃的(啥|什么)|你.{0,3}吃(啥|什么|了|过)|"
    r"睡(了|着了?)(吗|没)|还(没|不)睡|起(床|来)了?(吗|没)|醒了?(吗|没)|睡得|"
    r"(上班|下班|休息|放假|开门|关门|打烊)(了)?(吗|没|呢|不)|你.{0,4}(上班|下班|休息|放假)|"
    r"你(今天|昨天|最近|刚才|刚刚|这两天|这几天|周末|平时|一般|每天|早上|中午|下午|晚上).{0,10}"
    r"(怎么样|咋样|如何|干|做|忙|过|去|吃|睡|好吗|顺|累)|"
    r"(今天|最近|这两天|这几天)(过得)?(怎么样|咋样|如何|好吗|忙吗|累吗|顺利吗)|"
    r"你(在哪|在家|在店|到家|回家|出门|那(边|儿|里)|那.{1,8}(怎么样|咋样|好吗|呢|了吗|了没))|"
    r"(说说|讲讲|聊聊)你(自己|的)"
)

def asks_world(text: str, world) -> bool:
    """只认当前小世界里的称呼，换人设后不再假定她养了猫或在书店上班。"""
    if not ASKISH.search(text):
        return False
    for item in world or ():
        title = re.split("[：:]", str(item), maxsplit=1)[0].strip()
        if 2 <= len(title) <= 30 and title in text:
            return True
    return False


# 群里对方明说在翻旧事（"你还记得…""我上次跟你说过…"）：这时才把对他的印象给全
ASK_MEMORY = re.compile(
    r"记得|记不记|还记|忘了(吗|没|我)|忘记我|我.{0,6}(说|讲|提|告诉)过|跟你(说|讲|提)过|告诉过你|"
    r"你知道我|我是谁|认识我"
)
# 群里对方要她回顾前面聊了什么：这时把群聊记录和概括放宽到预算允许的上限
RECAP = re.compile(
    r"刚[才刚].{0,8}(?:聊|说|讲|讨论|吵|发生)|前面.{0,8}(?:聊|说|讲)|回顾|总结.{0,8}(?:群聊|聊天|消息|一下|刚才|今天)|"
    r"(?:聊|吵|讨论)(?:了|到|的)?(?:些|点)?(?:什么|啥|哪)|(?<!你)(?:在|都|又|们|群里?)(?:说|讲)(?:了|到)?(?:些|点)?(?:什么|啥|哪)|"
    r"错过了?(?:什么|啥)|谁(?:刚才|刚刚|刚)(?:提|发)|谁(?:刚才|刚刚|刚|在)?(?:说|讲|骂|艾特|@)(?!谎)|爬楼|[给帮]我补补?课"
)
# 单看这一句不知道在说什么，要靠群里前几句才接得上：指代、征求看法、让她评理、追问、接着说
_DEICTIC = re.compile(
    r"(?<![其吉排维])他(?!妈|娘)|她|它|[这那]|上面|上边|楼上|楼下|前面|刚[才刚]|大家|你们|他们|群里|有人|"
    r"觉得|怎么看|咋看|怎么想|咋想|说说|你说|评|站谁|站哪|支持|同意|认为|谁(?:对|错|赢|输|更|比较)|"
    r"帮我?(?:骂|怼|说|劝|评|作证)|[对是]吧|是不是|对不对|是吗|真的假的|"
    r"什么情况|啥情况|怎么回事|咋回事|怎么了|咋了|啥意思|什么意思|什么梗|啥梗|笑什么|笑啥|"
    r"继续|接着|然后|所以|还有呢|为什么|为啥|凭什么|凭啥|哪个|哪一?[个位种]|选|"
    r"怎么[办弄搞]|咋[办弄搞]|概括|复述|翻译|解释|说得|说的|不可能|太过分|有道理|靠谱|(?:能|会|要|可|该|好|行|对)不(?:能|会|要|可以|该|好|行|对)"
)
# 字数很少但单独就成立的：打招呼、道别，以及问她自己的事
_ALONE = re.compile(r"早|晚安|午安|你好|哈喽|嗨|拜拜|再见|明天见|谢|辛苦|在吗|在不在|抱抱|摸摸|想你|好[累困饿冷热烦]|"
                    r"你(?:在(?:干|做|忙|哪|家)|吃|睡|醒|起|下班|上班|几岁|多大|叫|喜欢|爱|会|家|是谁)")


# 点名要看群里的人和话，引用着她的话也得带足
_CROWD = re.compile(r"(?<![其吉排维])他(?!妈|娘)|她|你们|大家|群里|有人|谁|楼[上下主]|前面|上面|上边|上一?[句条]|刚[才刚]|"
                    r"评|站哪|发生|吵")


def scene_depth(text: str, *, unprompted: bool = False, follow: bool = False, elsewhere: bool = False,
                recall: bool = False, quoted: bool = False) -> str:
    """这一轮群聊现场要带多深。

    wide：对方让她回顾或翻旧事，放宽到预算上限。full：她自己插话，或这句话离开前文就看不懂，
    带足设置里的条数。tight：一句话自己就说清楚了，只带最近几条。拿不准时往多了带。
    text 是去掉她名字和方括号标注后的本轮发言；follow 表示她刚回过这个人、对方接着说。
    quoted 表示引用着她的话说：指代的就是那一句，引用里和对话历史里都有，不用靠群聊记录来接。"""
    if recall or RECAP.search(text):
        return "wide"
    bare = re.sub(r"[\W_]+", "", text)
    if quoted and not unprompted and not elsewhere and not _CROWD.search(text):
        return "tight"
    if unprompted or elsewhere or _DEICTIC.search(text):
        return "full"
    # 只 @ 她不说话、一串笑，或只有几个字（「在哪集合」「多少钱」）：多半冲着刚才那段来。
    # 接着跟她聊的除外，前文在对话历史里。
    if not follow and (not bare or (len(bare) <= 6 or is_short(text)) and not _ALONE.search(text)):
        return "full"
    return "tight"


# 很短、没什么内容的一句：笑、一个字、一串标点
SHORT_NOISE = re.compile(r"[哈hH呵嘿嘻6草乐笑死?？!！。.…~～\s]+")


# 字少但有内容的：在纠正、在否定、在追问。这种不能当水词带过
SHORT_BUT_REAL = re.compile(r"[不没别错啥吗呢谁哪咋怎几何]|然后|所以|继续|还有|为什么|真的|假的")
# 没有字也算一句话的回应：一两个问号、感叹号（"？""？！"）。省略号不算，那是没话说
PUNCT_REPLY = re.compile(r"[?？!！]{1,3}")
# 对方这句听着是不好的事：这时候不能随手贴个表情
HEAVY = re.compile(r"难过|难受|伤心|哭|崩溃|烦死|好烦|累死|痛|疼|去世|走了|没了|分手|生病|住院|出事|完了|emo|不想活|撑不住")


def is_short(text: str) -> bool:
    """对方这句是不是很短、没什么可接的（"乐""哈哈哈""？"）。"不对""啥意思""然后呢"不算。"""
    t = re.sub(r"\[[^\]]*\]", "", str(text or "")).strip()
    if SHORT_NOISE.fullmatch(t):
        return True
    return len(t) <= 2 and not SHORT_BUT_REAL.search(t)


# 一句话到哪儿算完：句末标点（连着的算一个），后面跟着的引号括号也带上
SENT_END = re.compile(r"[^。！？!?…~～]*[。！？!?…~～]+[”’」』）)]*")
SOFT_END = "。！？!?…~～，,、；;：:"
LIST_LINE = re.compile(r"^\s*(?:[-*•·]|\d+[.、)）])\s*\S")
EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\uFE0F\u200D\u20E3]+"
)


def join_pieces(a: str, b: str) -> str:
    return a + b if a[-1:] in SOFT_END else f"{a}，{b}"


def same_key(text: str) -> str:
    """比较两句话是不是一样时用：去掉标点和空白。"""
    return re.sub(r"[\W_]+", "", str(text or ""))


def raw_sentences(text: str) -> list[str]:
    """一段话里的每一句（原样，带标点）。长篇、代码、列表、带链接的返回空：那是在认真回答，不动它。"""
    text = str(text or "").strip()
    lines = [x.strip() for x in re.split(r"\n+", text) if x.strip()]
    if len(text) > 300 or "```" in text or "://" in text or any(LIST_LINE.match(x) for x in lines):
        return []
    out: list[str] = []
    for line in lines:
        pos = 0
        for m in SENT_END.finditer(line):
            if m.group(0).strip():
                out.append(m.group(0).strip())
            pos = m.end()
        if line[pos:].strip():
            out.append(line[pos:].strip())
    return out


def split_sentences(text: str, most: int = 3, short: int = 20, tiny: int = 6, rng=random) -> list[str]:
    """把她写的一段话切成几条消息。她自己不知道会被切，所以不会为了凑条数多写一句。

    返回空列表表示原样发；返回一条表示只是把换行压平；返回多条表示分开发。
    """
    text = str(text or "").strip()
    lines = [x.strip() for x in re.split(r"\n+", text) if x.strip()]
    if not lines:
        return []
    # 长篇、代码、列表、带链接的是在认真回答问题，拆开反而没法看
    if len(text) > 300 or "```" in text or "://" in text or any(LIST_LINE.match(x) for x in lines):
        return []
    if len(lines) == 1 and len(text) <= short:
        return []
    pieces: list[str] = []
    for line in lines:
        pos = 0
        for m in SENT_END.finditer(line):
            if m.group(0).strip():
                pieces.append(m.group(0).strip())
            pos = m.end()
        if line[pos:].strip():
            pieces.append(line[pos:].strip())
    out: list[str] = []
    for seg in pieces:  # 太短的碎片并回去，不单独占一条
        if out and (len(seg) < tiny or len(out[-1]) < tiny):
            out[-1] = join_pieces(out[-1], seg)
        else:
            out.append(seg)
    if len(out) >= 2 and rng.random() < 0.2:  # 偶尔把两句并成一条，免得每次都是一个拆法
        i = rng.randrange(len(out) - 1)
        out[i : i + 2] = [join_pieces(out[i], out[i + 1])]
    most = max(int(most), 2)
    while len(out) > most:
        out[-2:] = [join_pieces(out[-2], out[-1])]
    if len(out) < 2 and len(lines) == 1:
        return []
    return out


def strip_last_period(text: str) -> str:
    """去掉最后一个句号（省略号似的"。。。"不动）。"""
    return re.sub(r"(?<!。)。$", "", str(text or "").rstrip())


OWN_NOISE = re.compile(r"\[(?:img|表情|戳了戳)[^\]]*\]")
DEFAULT_ROAST_WORDS = ["傻逼", "sb", "滚", "废物", "人机", "弱智", "闭嘴", "垃圾"]
WEEKDAYS = "一二三四五六日"
