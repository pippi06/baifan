"""小工具：时间、文本相似度、宽松 JSON 解析。全部纯本地，不调模型。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache


def tz(offset_hours: int) -> timezone:
    return timezone(timedelta(hours=int(offset_hours)))


def now_local(offset_hours: int) -> datetime:
    return datetime.now(tz(offset_hours))


def day_str(ts: float, offset_hours: int) -> str:
    return datetime.fromtimestamp(ts, tz(offset_hours)).strftime("%Y-%m-%d")


def day_bounds(offset_hours: int, days_ago: int = 0) -> tuple[float, float, str]:
    """返回 (开始时间戳, 结束时间戳, 日期字符串)，days_ago=0 是今天。"""
    start = now_local(offset_hours).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=days_ago)
    end = start + timedelta(days=1)
    return start.timestamp(), end.timestamp(), start.strftime("%Y-%m-%d")


def parse_hhmm(text: str, default: tuple[int, int] = (23, 30)) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2})[:：](\d{1,2})\s*", str(text or ""))
    if not m:
        return default
    h, mi = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return h, mi
    return default


def clip(text: str, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def bigrams(text: str) -> set[str]:
    """把文本切成相邻两个字的集合，中文不用分词也能粗略比较。"""
    s = _PUNCT.sub("", str(text or "").lower())
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def similarity(a: str, b: str) -> float:
    """Jaccard 相似度，0~1，用来给记忆去重。"""
    ba, bb = bigrams(a), bigrams(b)
    if not ba or not bb:
        return 0.0
    return len(ba & bb) / len(ba | bb)


def relevance(query_bigrams: set[str], text: str) -> float:
    """query 和一条记忆的相关度：共同的字对越多越高，长记忆略微打折。"""
    bt = bigrams(text)
    if not bt or not query_bigrams:
        return 0.0
    shared = len(bt & query_bigrams)
    if shared == 0:
        return 0.0
    return shared / (len(bt) ** 0.5)


# 哪句话里都会出现的字对：光凭它们对上不算"聊到了"
_COMMON = frozenset(
    "今天 昨天 明天 现在 刚才 最近 以前 之前 时候 什么 怎么 这个 那个 这样 那样 这么 那么 "
    "我们 你们 他们 自己 一个 一下 一点 有点 没有 不是 就是 还是 可以 不会 不能 不要 "
    "知道 觉得 感觉 喜欢 已经 真的 但是 因为 所以 然后 如果 的话 而且 或者 一直 "
    "是不 不知 么样 什么的 了吗 了没 是啥 是谁 还有 都是 也是 在群 群里 白饭".split()
)


NEGATIONS = "不没别未非"
# 带着这些字、但不是在否定什么的常见说法
NOT_NEGATION = (
    "不过", "不仅", "不但", "不管", "不论", "不如", "不然", "不错", "不断", "不少", "不同", "不停",
    "不久", "不得不", "差不多", "了不起", "对不起", "不好意思",
    "非常", "除非", "无非", "莫非", "是非",
    "别人", "别的", "特别", "分别", "区别", "告别", "个别", "识别", "级别", "性别", "类别", "别墅",
    "未来", "未必",
    "没事", "没关系",
)  # fmt: skip
_QUANTITY = re.compile(
    r"\d+(?:[.:：]\d+)?|(?:周|星期|礼拜)[一二三四五六日天末]|[零一二两三四五六七八九十百千万半]+"
    r"(?:点|号|日|月|年|岁|次|天|周|块|元|斤|米|公里|小时|分钟|楼|级|班|只|条|个|人|场|遍|颗|本|张)"
)
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def negation_spots(text: str) -> list[int]:
    """这句话里真在否定什么的那几个字的位置。"不过""特别""未来"这类词里的不算。"""
    text = str(text or "")
    masked = [False] * len(text)
    for w in NOT_NEGATION:
        start = text.find(w)
        while start != -1:
            for i in range(start, start + len(w)):
                masked[i] = True
            start = text.find(w, start + 1)
    return [i for i, ch in enumerate(text) if ch in NEGATIONS and not masked[i]]


def normalize_numerals(text: str) -> str:
    """把等价中文数字与全角数字写法（如“三点”“３点”“两只”“一百二十元”）统一成半角阿拉伯数字，
    保留星期（周三/周五）及概数（两三只/三四天）等原语义。"""
    s = str(text or "").translate(_FULLWIDTH_DIGITS)
    return _NUMERAL.sub(_arabic, s)


def same_fact(a: str, b: str, threshold: float = 0.6) -> bool:
    """这两句说的是不是同一件事（自动去重与重新记住用，宁可认不出也别认错）。

    字面够像只是第一关。等价数字写法（三点 / 3点、两只 / 2只）视为同一写法；
    下面这些对不上的，字面再像也当成两件事，各记一条：
    - 数字、时间、数量不一样（十点 / 九点、两只 / 三只、周三 / 周五）；
    - 否定的东西不一样（"喜欢原神，不喜欢崩铁" / "喜欢崩铁，不喜欢原神"字一样，意思相反）。"""
    na, nb = normalize_numerals(a), normalize_numerals(b)
    if na == nb:
        return True
    if similarity(na, nb) < threshold:
        return False
    return not fact_conflict(na, nb)


def fact_conflict(a: str, b: str) -> bool:
    """两句话字面再像，这两样对不上就不是一回事：数字时间数量不一样，或者否定的东西不一样。"""
    na, nb = normalize_numerals(a), normalize_numerals(b)
    if sorted(_QUANTITY.findall(na)) != sorted(_QUANTITY.findall(nb)):
        return True
    strip = lambda t, i: _PUNCT.sub("", t[i : i + 8])[:5]  # noqa: E731  否定字连同它后面几个字
    return sorted(strip(na, i) for i in negation_spots(na)) != sorted(strip(nb, i) for i in negation_spots(nb))


_CN_NUM = "零一二两三四五六七八九十百千万"
_UNITS = "点号日月年岁次天周块元斤米楼级班只条个人场遍颗本张"
_NUMERAL = re.compile(
    rf"(?<![{_CN_NUM}\d])[{_CN_NUM}]+(?![{_CN_NUM}\d])(?=[{_UNITS}]|公里|小时|分钟)"
)
_DIGIT = dict(zip("零一二两三四五六七八九", (0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
_MULT = {"十": 10, "百": 100, "千": 1000}


def _parse_under_10k(s: str, *, allow_bare_shi: bool = True) -> int | None:
    if not s:
        return None
    if len(s) == 1 and s in _DIGIT:
        return _DIGIT[s]
    total = 0
    cur_digit: int | None = None
    last_mult = 10000
    saw_zero = False
    for ch in s:
        if ch == "零":
            if cur_digit is not None or saw_zero or total == 0:
                return None
            saw_zero = True
        elif ch in _DIGIT:
            if cur_digit is not None:
                return None
            d = _DIGIT[ch]
            if d == 0:
                return None
            cur_digit = d
        elif ch in _MULT:
            mult = _MULT[ch]
            if mult >= last_mult:
                return None
            if cur_digit is None:
                if mult == 10 and allow_bare_shi and (total == 0 or saw_zero):
                    cur_digit = 1
                else:
                    return None
            if total > 0 and not saw_zero and last_mult != mult * 10:
                return None
            total += cur_digit * mult
            cur_digit = None
            last_mult = mult
            saw_zero = False
        else:
            return None
    if saw_zero and cur_digit is None:
        return None
    if cur_digit is not None:
        if total > 0 and not saw_zero and last_mult != 10:
            return None
        total += cur_digit
    return total


def _parse_cn_int(s: str) -> int | None:
    if "万" in s:
        if s.count("万") > 1:
            return None
        high_s, _, low_s = s.partition("万")
        high = _parse_under_10k(high_s)
        if high is None or high == 0:
            return None
        if not low_s:
            return high * 10000
        if low_s.startswith("零"):
            low = _parse_under_10k(low_s[1:], allow_bare_shi=True)
        elif "千" in low_s and not low_s.startswith("千"):
            low = _parse_under_10k(low_s, allow_bare_shi=False)
        else:
            return None
        return None if low is None else high * 10000 + low
    return _parse_under_10k(s)


def _arabic(m: re.Match) -> str:
    """标准中文数字（支持十/百/千/万、含零逐位读数及四位年份）换成阿拉伯数字；概数与编号原样保留。"""
    s = m.group()
    start, end = m.start(), m.end()
    next_ch = m.string[end : end + 1]
    if len(s) == 1:
        if s in "一二三四五六" and next_ch == "周":
            if (start >= 1 and m.string[start - 1] == "周") or (
                start >= 2 and m.string[start - 2 : start] in ("星期", "礼拜")
            ):
                return s
        if s in _DIGIT:
            return str(_DIGIT[s])
        if s == "十":
            return "10"
        return s
    if not any(u in s for u in ("十", "百", "千", "万")):
        if ("零" in s or (len(s) == 4 and next_ch == "年")) and "两" not in s:
            return "".join(str(_DIGIT[c]) for c in s)
        return s
    val = _parse_cn_int(s)
    return str(val) if val is not None else s


@lru_cache(maxsize=4096)
def _shape(text: str) -> tuple:
    """一句话的字对、数量和否定。遗忘名单不再到期就清，同样的句子每轮都要比，拆一次记着。"""
    s = normalize_numerals(text)
    return (frozenset(bigrams(s)), tuple(_QUANTITY.findall(s)),
            tuple(_PUNCT.sub("", s[i : i + 8])[:5] for i in negation_spots(s)))


def echoes(text: str, gone: str) -> bool:
    """text 这条记忆是不是在说已经忘掉的 gone 这件事（遗忘名单筛记忆卡片用）。

    宁可多拦同一件事的各种写法，但不碰只是字面沾边的另一件事：
    - "3 点" 和 "三点"、"两只" 和 "2 只" 算同一个写法；
    - gone 里的数字、时间在 text 里对不上（周三 / 周五），是另一件事；
    - text 对 gone 说的东西多了个否定（喜欢吃辣 / 不喜欢吃辣），是另一件事；
    - text 说的是他身边另一个人（他对花生过敏 / 室友对花生过敏），是另一件事；
    - 字面上，text 几乎把 gone 整句盖住，或者两句互相盖住六成以上。"""
    (ba, qa, na), (bb, qb, nb) = _shape(str(text or "")), _shape(str(gone or ""))
    if not ba or not bb:
        return False
    if ba == bb:
        return True
    qa, na = list(qa), list(na)
    for q in qb:
        if q not in qa:
            return False
        qa.remove(q)
    for n in nb:
        if n not in na:
            return False
        na.remove(n)
    if any(bigrams(n[1:]) & bb for n in na):
        return False
    shared = len(ba & bb)
    return (shared >= 0.8 * len(bb) or (shared >= 0.6 * len(ba) and shared >= 0.6 * len(bb))) and not of_other(text, gone)


_HUSH = re.compile(r"(?:别|不要|不许|不准|不用|不能|勿|甭).{0,6}?(?:提|说|讲|聊|记|写|告诉|传|问)")
_GLUE = frozenset("的了着过吗呢啊呀哦嘛吧是就也很还这那我你他她它们在到去来住家有会要想得地老现今都又才刚已经说叫人个里和跟")


def _bare(text: str, names=()) -> str:
    text = normalize_numerals(text).lower()
    for name in sorted((str(n).lower() for n in names if str(n or "").strip()), key=len, reverse=True):
        text = text.replace(name, "")
    return text


# 同一个意思的常见说法先写成一样的再比：「喜欢吃辣」「爱吃辣的东西」，「住在上海」「目前定居上海市」。
# 「悦」只是比对时的记号，不会写进记忆。顺序有讲究，前面的先换。
_SAME_WORDS = tuple((re.compile(p), w) for p, w in (
    (r"其实|特别|非常|真的|比较|超级|平时|经常|总是|从小|一直|目前|如今|现在|眼下|至今|以前|曾经|小时候", ""),
    (r"讨厌|厌恶|反感", "不悦"),
    (r"喜欢上?(?!海)|喜爱|热爱|钟爱|偏爱|(?<![可恋亲相做友])爱(?![人情豆心马好]|奇艺)", "悦"),
    (r"[最超挺蛮好很](?=不?悦)", ""),
    (r"定居在?|居住在?|常住在?|长住在?|住在|搬[到去来]", "住"),
    (r"(?<=[\u4e00-\u9fff]{2})(?<![超城门菜夜股集闹早黑花都])市(?=$|[，。,；;里的])", ""),
    (r"[的类](?:东西|食物|食品|玩意儿?)", ""),
    (r"女友", "女朋友"), (r"男友", "男朋友"), (r"母亲|妈妈|老妈", "妈"), (r"父亲|爸爸|老爸", "爸"),
    (r"舍友", "室友"), (r"从事|担任", ""),
))
_ALLERGY = re.compile(r"[吃碰闻沾一对]")


@lru_cache(maxsize=4096)
def _same_words(text: str) -> str:
    for p, w in _SAME_WORDS:
        text = p.sub(w, text)
    return _ALLERGY.sub("", text) if "过敏" in text else text


_PEOPLE = ("室友|舍友|同学|同桌|同事|朋友|闺蜜|兄弟|邻居|老板|领导|老师|客户|亲戚|妈妈?|母亲|爸爸?|父亲|爷爷|奶奶|外公|外婆|姥姥|姥爷"
           "|哥哥?|姐姐?|弟弟?|妹妹?|表[哥姐弟妹]|堂[哥姐弟妹]|叔叔?|阿姨|舅舅?|姑姑|姑妈|姨妈|儿子|女儿|孩子|侄子|侄女|外甥")
_KIN = re.compile(_PEOPLE + "|家人|家里|父母|爸妈|老婆|老公|妻子|丈夫|对象|[男女]朋友|[男女]友|前任")
_WHO = re.compile(rf"(?:我|他|她|本人)?(?:的|家的?)?(?>{_PEOPLE})(?!们?(?:说|讲|觉得|知道|以为|发现|告诉|问|劝|让|叫|带|陪|送|给|和|跟|与|也|都|[，。,；;、]|$))")
_ALSO = re.compile(r"[我他她]也|自己也|也是|一样|都|两个?人|一起|遗传|随[我他她]")


def of_other(text: str, gone: str, names=()) -> bool:
    """text 说的是他身边另一个人的事（「室友对花生过敏」），而让忘掉的 gone 从头到尾没提过别人。

    说法不确定的都不算：提到了「也」「都」、是别人转述他的，或者 gone 里本来就有亲友，照旧按同一件事拦。"""
    text = str(text or "").strip()
    if _KIN.search(str(gone or "")) or _ALSO.search(text):
        return False
    for name in sorted((str(n) for n in names if str(n or "").strip()), key=len, reverse=True):
        if text.startswith(name):
            text = text[len(name):]
            break
    else:
        text = re.sub(r"^[^，。,；;、\s的]{1,12}(?=的)", "", text)
    return _WHO.match(text) is not None


def replaced(text: str, gone: str, names=()) -> bool:
    """text 是不是把 gone 里的内容换成了别的（上海→杭州、前端→后端），而不是同一件事换个说法、多说少说几个字。

    两边各有对方没有的实在字才算换了。只多出时间、数量或一个「不」字的，仍当同一件事：宁可少记，不能把他让忘的带回来。names 是这个人的称呼，不算内容。"""
    a, b = _bare(text, names), _bare(gone, names)
    if _HUSH.search(a) and not _HUSH.search(b):
        return False  # 「别跟人说我……」是在讲同一件事
    a, b = _same_words(a), _same_words(b)
    solid = lambda x, y: any(c.isalnum() and c not in y and c not in _GLUE for c in x)  # noqa: E731
    return solid(a, b) and solid(b, a)


# 这类事换个字眼还是那件事：「跟女朋友分手了」和「前女友又找他」。只在他让忘掉的那条里也说到时才用得上。
_SAME_EVENT = tuple(re.compile(p) for p in (
    r"分手|掰了|(?:跟|和|与)(?:她|他|女|男|对象|老婆|老公)[^，。]{0,4}分开了|不在一起|被[^，。]{0,5}甩了|单身(?!狗)|离婚|离了婚|前女友|前男友|前妻|前夫|恢复单身"
    r"|前任(?!领导|老板|店长|经理|主管|会长|校长|队长|群主|班主任)|复合(?!维生素|材料|板|型|函数|弓|地板|肥)",
    r"欠[^，。]{0,6}(?:钱|债|款|\d|[万千百](?!句|声|次))|欠债|负债|网贷|高利贷|催收|还债|还不上|背[^，。]{0,4}债",
    r"失业|被裁|裁员|辞退|被开除|被炒|丢了?工作|没了?工作|离职|辞职",
    r"怀孕|怀上|有喜(?!欢|爱|剧|感)|打胎|流产|堕胎|备孕|试管",
    r"抑郁|焦虑症|双相|心理医生|心理咨询(?!专业|师|学)|精神科|自残|轻生|自杀",
    r"去世|过世|离世|病逝|葬礼|丧事|奔丧|守孝",
    r"确诊|住院(?!部)|手术|癌|肿瘤|化疗",
    r"挂科|补考|没考上|落榜|考砸|没及格|不及格|退学|休学|留级",
    r"出轨|劈腿|小三(?!轮|角|元|阳|样)|被绿|绿帽",
    r"暗恋|喜欢上(?!海|网|班|课|学|夜|街|司|台|门|分|厕|下|午|火|车|山|面|了?这|了?[^，。]{0,6}(?:歌|游戏|剧|书|菜))|表白(?!墙)|告白(?!气球)|心动(?!小镇|不如)",
    r"相亲(?!节目|综艺|相爱|角)", r"网恋|奔现",
    r"被骗|(?<!反)诈骗(?!片|题材|类|电影|案例)|杀猪盘",
    r"坐牢|拘留|案底|被抓(?!包|拍|壮丁)|判刑|官司|被告(?!知|诉|白)",
    r"同性恋|出柜|双性恋",
    r"吵架(?!综艺|视频|的?节目)|吵了一架|冷战|闹翻|闹掰|绝交|断绝",
    r"整容|整形(?!医院|外科)|整过|割双眼皮",
))
# 紧挨在前面的是别人或宠物：「猫做了手术」「表哥失业了」说的不是他。「跟同学吵架」里的同学不算
_ELSE = re.compile(r"(?<![跟和与被向对])(猫咪?|狗狗?|仓鼠|兔子|宠物|表[哥姐弟妹]|堂[哥姐弟妹]|弟弟|妹妹|哥哥|姐姐|邻居|同事|领导|老板|客户|明星|主角)[^，。；\s]{0,4}$")


def _same_event(text: str, gone: str) -> bool:
    for p in _SAME_EVENT:
        if not p.search(gone):
            continue
        for hit in p.finditer(text):
            who = _ELSE.search(text[:hit.start()])
            if not who or who[1] in gone:
                return True
    return False


def retold(text: str, gone: str, names=()) -> bool:
    """text 是不是换了个说法、又在讲他让忘掉的 gone。记不记新的一条时用，宁可少记；他真要记还有 /记住。

    两种算：说的是同一类事（见上面的表）；或者常见说法统一、去掉称呼和虚字以后，没有一个字是 gone 里没有的，又盖住了它一半。
    否定、数量对不上的不算第二种：忘掉「不喜欢吃辣」再说「喜欢吃辣」，是在改对，得记上。"""
    if _same_event(text, gone):
        return True
    if of_other(text, gone, names):
        return False
    a, b = _same_words(_bare(text, names)), _same_words(_bare(gone, names))
    (_, qa, na), (_, qb, nb) = _shape(a), _shape(b)
    if len(na) != len(nb) or sorted(qa) != sorted(qb):
        return False
    a, b = ({c for c in t if c.isalnum() and c not in _GLUE} for t in (a, b))
    return len(a) >= 2 and a <= b and len(a) * 2 >= len(b)


def flipped(text: str, gone: str) -> bool:
    """让忘掉的是「不喜欢吃辣」，现在说「喜欢吃辣」：少了那个否定，是在改对。"""
    return len(_shape(_same_words(text))[2]) < len(_shape(_same_words(gone))[2])


def covered(short: str, long: str) -> float:
    """short 这句话有多大比例出现在 long 里（0~1）。拿提炼过的短句去对口语长句时用：
    两边一起算的相似度会被长句拉低，这个只看短句被盖住了多少。"""
    sb = bigrams(short)
    if not sb:
        return 0.0
    return len(sb & bigrams(long)) / len(sb)


# 群里每轮都按原价带记忆，光凭「昨天在」「么都没」这种半截字对对上不算聊到了：
# 含虚字的、哪儿都说的都不算，要有实在的词。
_HOLLOW = frozenset("的了吗呢啊呀哦嘛是就也很还这那你我她它们么什怎啥咋又再给让")
_VAGUE = _COMMON | frozenset(
    "时间 东西 事情 地方 好像 应该 可能 需要 开始 结果 问题 情况 直接 其实 完全 反正 不过 于是 以后 "
    "今晚 晚上 早上 中午 下午 每天 平时 经常 有时 总是 特别 非常 比较 稍微 突然 终于 马上 继续 "
    "今年 去年 明年 上次 下次 第一 多少 几个 哪里 哪个 为什 朋友 别人 大家 聊天 说话 回复 消息 "
    # 「在、有、没、一、他、吧」不能整字排除，不然「高一、吉他、网吧、成都」都勾不到。只排除常见的半截字对。
    "一两 一些 一件 一会 一半 一句 一只 一场 一堆 一天 一定 一家 一张 一把 一条 一样 "
    "一次 一直 一般 一说 一起 一边 一顿 不住 不出 不到 不去 不同 不喜 不太 不好 不如 "
    "不对 不得 不想 不懂 不敢 不爱 不玩 不理 不用 不管 不行 不起 不过 不错 个人 买不 "
    "人不 人在 人没 人都 从不 从没 他不 他会 他和 他在 他家 他想 他把 他有 他要 他说 "
    "他跟 会不 会在 住在 做不 其他 准备 出去 去吧 吃吧 听不 和之 和他 和朋 在上 在做 "
    "在听 在外 在家 在忙 在找 在玩 在看 在等 在说 天一 天不 天在 天没 天都 好吧 好在 "
    "好想 对吧 想不 想在 把他 把头 有一 有不 有两 有个 有事 有人 有没 有空 来吧 正在 "
    "每都 没事 没人 没关 没办 没吃 没想 没有 现在 看不 能不 行吧 被人 被他 被骂 要不 "
    "要去 走吧 跟他 跟妈 跟爸 都不 都会 都在 都想 都有 都没 都能 都要 ".split()
)


# 带虚字但本身就是实在的词，照样算。
_SOLID = frozenset("喀什 维也 也纳 也门 就业 就读 就职 就医 就诊 哥们 了解 还款 还钱 还债 目的 转让 的士 让座 再婚 "
                   "是非 让步 就餐 就寝 还愿 还价 还原 归还 偿还 给水 供给 补给".split())


def evoked(query_bigrams: set[str], text: str) -> bool:
    """比 cued 严一档：要有实在的词对上。只用于群聊里收紧之后的记忆和摘要。"""
    return any(pair in _SOLID or not _HOLLOW.intersection(pair) for pair in (bigrams(text) & query_bigrams) - _VAGUE)


def cued(query_bigrams: set[str], text: str) -> bool:
    """这句话有没有"勾起"这条记忆：有共同的字对，而且不全是哪句话里都有的那种。"""
    shared = bigrams(text) & query_bigrams
    return bool(shared - _COMMON)


_DRAFT_OPEN = re.compile(r"[\s\ufeff]*<(think|thinking)>", re.I)
_DRAFT_CLOSE = re.compile(r"</(think|thinking)>", re.I)


def model_body(text: str) -> str:
    """只去掉正文开头的思考块。没闭合就没有可信正文，代码围栏或句中的示例照留。"""
    pos = 0
    while start := _DRAFT_OPEN.match(text, pos):
        end = _DRAFT_CLOSE.search(text, start.end())
        if not end or end[1].lower() != start[1].lower():
            return ""
        pos = end.end()
    return text[pos:].lstrip() if pos else text


def parse_json_loose(text: str):
    """模型输出的 JSON 常带 ```json 围栏或前后废话，尽量抠出来。失败返回 None。"""
    if not text:
        return None
    s = model_body(text).strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except Exception:
        pass
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(s[start : end + 1])
        except Exception:
            return None
    return None


def fmt_tokens(n: int) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def md5_hex(text: str) -> str:
    return hashlib.md5(str(text).encode("utf-8", "ignore")).hexdigest()


def rel_time(ts: float, now: float) -> str:
    """把时间戳说成"多久以前"，给模型看比具体时刻更直观。"""
    d = max(now - ts, 0)
    if d < 90:
        return "刚刚"
    if d < 3600:
        return f"{int(d // 60)} 分钟前"
    if d < 86400:
        return f"{int(d // 3600)} 小时前"
    return f"{int(d // 86400)} 天前"


def in_window(now_dt: datetime, window: str) -> bool:
    """当前时间是否落在 "02:00-09:00" 这样的时段里（支持跨零点）。写错返回 False。"""
    m = re.fullmatch(
        r"\s*(\d{1,2})[:：](\d{1,2})\s*[-~－—]\s*(\d{1,2})[:：](\d{1,2})\s*",
        str(window or ""),
    )
    if not m:
        return False
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    start, end, cur = h1 * 60 + m1, h2 * 60 + m2, now_dt.hour * 60 + now_dt.minute
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end
