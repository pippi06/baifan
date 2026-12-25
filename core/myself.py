"""机器人自己的名字和称呼。装在谁那儿就认谁起的名字，规则里一律拿「白饭」这个插件名代表她。

名字来自设置里的「机器人的名字和外号」，留空时用她的 QQ 昵称。识别「小夜，来张自拍」这类话之前，
先用 own() 把她的名字换成「白饭」，几处规则就不用各认各的；她不叫白饭时，别人说的白饭是吃的，不能当成她。

给人看的文字里指机器人的地方写成 ⟨她⟩ 和 ⟨白饭⟩，显示前由 say() 换成设置里选的称呼和她真正的名字。
这样不会碰到群友说的「她」。发给模型的要求里仍写「她」，由 gender_note() 说明只是代称。"""
from __future__ import annotations

import hashlib
import re
from contextvars import ContextVar

NAME = "白饭"
_FOOD = "白\u2060饭"           # 说的是吃的那个：中间夹一个看不见的字，规则就不会认成她
# 平时说话总会带到的词，当成她的名字会见谁都接话
_VAGUE = set("""机器人 助手 小助手 群助手 助理 小秘书 秘书 管家 群管家 客服 管理 管理员 群管理 群主 主人 群友 用户 qq用户 昵称 匿名
    测试 测试号 测试机 小号 大号 在线 离线 忙碌 勿扰 系统 官方 通知 公告 你好 您好 哈喽 哈哈 哈哈哈 早安 晚安 谢谢 没事 今天 明天 现在 朋友 老师 同学
    宝宝 宝贝 小猫 小狗 猫猫 狗狗 猫咪 可爱 小可爱 游戏 音乐 自己 大家 无名 名字 未命名 我是 我的 一个 一只 一位 这个 那个 什么
    bot ai robot assistant chatbot qqbot gpt chatgpt deepseek test admin user the and you your little big just not are for hello good happy
    sweet cute dear love lucky lovely black white red blue green dark one two new old real super mini miss lady king""".split())
# 几处规则要靠这些词，名字正好是它们时不换，不然「来张自拍」就没人听得懂了
_RULE_WORDS = {"自拍", "照片", "相片", "合照", "合影", "写真", "照片级", "写实", "真人", "消息", "信息", "私聊", "早安", "晚安", "你好", "谢谢",
               "可以", "以后", "现在", "今天", "背景", "目标", "计划", "心情"}
NICK = "bf_nick"  # kv：她的 QQ 昵称
HER, IT = "⟨她⟩", "⟨白饭⟩"
_HALF = re.compile(r"⟨(她|白饭?|)(?=$|…)")  # 截短时切成半个的记号
CHOICES = ("跟随人设", "她", "他", "TA")

_names: tuple = ()
_choice = _seen = ""  # 设置里选的称呼；没选时从人设里看出来的
_named = _text = ""  # 人设里写的名字；默认人设的原文
_judge = True  # 拿不准的交给模型判断
_told: dict = {}  # 人设摘要 → 模型读出来的名字、性别、年纪、是不是人
_pets: tuple = ()
_places: tuple = ()
_swap = None
_this: ContextVar = ContextVar("bf_persona_word", default=None)


def use(names, choice: str = "") -> None:
    global _names, _swap, _choice
    names, _choice = tuple(names), choice if choice in CHOICES[1:] else ""
    if names != _names or _swap is None:
        _names = names
        found = {n for n in names if len(n) >= 2 and n not in _RULE_WORDS} | {NAME}
        _swap = re.compile("|".join(map(_whole, sorted(found, key=len, reverse=True))), re.I)


def _whole(name: str) -> str:
    """英文名要整个词才算：叫 Ann 的，annoying 里那截不是她；叫 Rex 的，T-Rex、T.Rex、T Rex 也不是。"""
    return ((r"(?<![A-Za-z0-9])(?<!(?<![A-Za-z0-9])[A-Za-z][-_\u2010-\u2015])(?<!(?<![A-Za-z0-9])[Tt][. ])" if re.match("[A-Za-z0-9]", name) else "") + re.escape(name)
            + (r"(?![A-Za-z0-9])(?![-_][A-Za-z0-9])" if re.search("[A-Za-z0-9]$", name) else ""))


# 名字前面常跟着的字：「给沙沙的照片点赞」「昨天沙沙的自拍」是在说她，「树叶沙沙的声音」不是
_LEAD = frozenset("给跟和找叫喊问让请谢爱想看听是对向陪等教夸骂怼戳抱亲摸打像学比被把靠连有没要用帮替为求死里的了着天晚早午年月日前后次回@＠")
_VOC = frozenset("等把问请叫求给跟和找喊让谢陪帮替对向下觉")  # 这些字后面多半跟着人：等阿明、请老周、问下老周
_FEEL = frozenset("觉记难懂晓认值显舍免懒省")  # 觉得、记得、难得……后面跟名字是在说她
# 平常话里的词。名字的尾巴和后面一个字、或者前面一个字和名字的头凑成了这些词，可能不是在叫她
_WORDS = frozenset("""周末 周边 周围 周年 周期 周转 周旋 周折 周岁 周刊 周报 明天 明年 明白 明显 明星 明明 明亮 明晚 华为 华丽 华人 华语
    文件 文章 文字 文化 文明 文学 文案 文档 文具 天气 天空 天才 天天 天上 天下 天然 天真 天亮 天黑 天生 天使 天堂
    月亮 月份 月底 月初 月光 月饼 月薪 月经 星期 星星 星空 星座 星球 云南 云朵 云端 雨天 雨伞 雨水 风景 风格 风险 风扇 风味 风筝
    花园 花钱 花费 花生 花朵 花瓶 白天 白色 白菜 白痴 白云 白鼠 白兔 白脸 白鞋 白领 白杨 光明 光线 光临 光荣
    心情 心里 心理 心态 心脏 心动 心疼 心愿 小时 小心 小说 小学 小孩 小姐 小区 小组 小吃 小号 小事 小偷
    大家 大学 大概 大约 大小 大人 大会 大事 大门 大街 老师 老板 老婆 老公 老家 老人 老是 老实 老虎 老鼠 老年
    子弹 子女 宝石 球场 球队 球员 饭店 饭菜 饭馆 饭后 饭前 果然 果汁 果断 果实 糖果 糖水 豆腐 豆浆 豆子 米饭 米粉 米线
    桃花 桃子 桃酥 桃树 桃心 茶叶 茶水 茶馆 酒店 酒吧 酒精 水果 水平 水面 水准 雪花 雪糕 雪人 冰箱 冰块 夜晚 夜里 夜班 夜宵
    春天 夏天 秋天 冬天 年轻 年纪 年龄 年级 年代 年底 安全 安静 安排 安心 安慰 乐趣 乐意 乐观 美丽 美好 美食 美国 美女
    语言 语音 语气 语文 音乐 音量 音频 歌曲 歌手 歌词 书店 书包 书本 书架 鱼缸 猫咪 猫粮 狗粮 熊猫 龙虾 时间 时候
    一起 一下 一样 一个 一直 一定 一些 一点 一般 一边 一次 一会 知道 确定 菜谱 上班 上学 上课 下班 生活 生气 生日 活动
    今天 昨天 每天 后天 前天 聊天 半天 整天 从小 缩小 胆小 古老 养老 强大 伟大 巨大 长大 多大 最大 放大 扩大 岁月 每月 歌星 卫星 火星
    聪明 说明 证明 发明 表明 社团 集团 饭团 军团 一团 我们 你们 他们""".split())
_COUNTED = re.compile(r"(?:(?<![第下上哪])[一二两三四五六七八九十几半每整\d]|(?<![起出回过])来|吃|要|加|盛|添|煮|炒|蒸|买|做)([碗盘杯口勺粒锅桶袋包盒斤份颗片朵块个只条些种])(?:的|大|小|热|冷|新|白|香)?$")
# 名字本身像不像一样东西：白饭、年糕、星星是；小桃、阿灰、老周这样带着称呼头的是人名
_THING_NAMES = frozenset("白饭 米饭 馒头 包子 饺子 面条 汤圆 年糕 团子 布丁 奶茶 可乐 咖啡 豆包 花卷 蛋挞 泡芙 饼干 糖果 糯米 西瓜 橘子 柚子 桃子 苹果 草莓 樱桃 柠檬 芒果 栗子 花生 土豆 番茄 南瓜 麻薯 糍粑 芝士 奶酪 可可 抹茶 薯条 月亮 太阳 星星 云朵".split())
_THING_TAIL = frozenset("饭面糕饼包茶酒汤粥果瓜豆糖肉鱼菜蛋奶薯芋栗")
_TO_HER = frozenset("怎你说在来去快别也都还又才就会能要想")
_EITHER = frozenset("出不没是有")


def _thing_like(name: str) -> bool:
    return name in _THING_NAMES or name in _WORDS or (len(name) >= 2 and name[-1] in _THING_TAIL and name[0] not in "小阿老大")

_SERVING = frozenset("碗盘杯口勺粒锅桶袋包盒斤份颗片朵块")
_PARTICLE = frozenset("你呀啊呢吧吗哦嘛哈啦呗哎诶欸")
_THING = frozenset("花树酥子菜鼠兔脸鞋领杨")  # 名字后面跟着这些字，凑成的是个东西：小桃酥、小白兔
_NOT_THING = frozenset("了我你他她红名过着钱")  # 再往后是这些字就不是东西了：小白脸红了、小桃花了多少钱


def _cjk(c: str) -> bool:
    return bool(c) and "\u4e00" <= c <= "\u9fff"


def _spot(name: str, text: str, at: int) -> tuple[bool, bool]:
    """这一处名字：（按规则算不算别的词里的一截, 这个判断有没有把握）。
    叫沙沙的，「树叶沙沙响」肯定不是在叫她；叫老周的，「老周末了」两头都说得通，没把握。"""
    end = at + len(name)
    before, after, then = text[max(at - 1, 0):at], text[end:end + 1], text[end + 1:end + 2]
    if len(name) >= 2 and len(set(name)) == 1:  # 叠字的名字常撞上象声词
        doubled = text[end:end + len(name)] == name or text[max(at - len(name), 0):at] == name  # 「沙沙沙沙在吗」是连着喊
        if (before == name[0] or after == name[0]) and not doubled:
            return True, True
        if before == "声" or re.match("作响|响(?!应)|声(?!音)", text[end:end + 2]):
            return True, True
        if before == "得" and text[max(at - 2, 0):at - 1] not in _FEEL and (not _cjk(after) or after in "的地响作"):
            return True, True  # 「风吹得沙沙的」；「夸得沙沙都害羞了」是在说她
        if after == "地" and _cjk(then) and then not in "址方铁图点":
            return True, True
        if after == "的" and _cjk(before) and before not in _LEAD:
            return True, False
    if _cjk(before) and before + name[0] in _WORDS and text[max(at - 2, 0):at] not in _WORDS:
        return True, True  # 「今天天气好」「社团团长」
    # 名字本身就是个平常的词（白饭、星星）：前面带着数量的是在说那样东西
    # 只有名字本身像样东西时才这么看；叫小桃的，「再来一盘小桃」「喝一杯小桃」是在喊人
    counted = _COUNTED.search(text[max(at - 5, 0):at]) if _thing_like(name) else None
    if counted:
        return True, counted[1] in _SERVING  # 「吃了一碗白饭」肯定不是；「来了一个白饭」两头都说得通
    if name in _WORDS and _cjk(before) and before not in _VOC and _cjk(after) and after not in _PARTICLE and after not in _TO_HER:
        return after not in _EITHER, False   # 「昨晚星星出来了」两头都说得通：按规则算叫到，开着模型时让它看  # 叫星星的，「天上的星星真亮」「今晚星星好多」多半在说星星，让模型看上下文；「今天星星怎么不说话」是在说它
    # 尾巴凑成了词（「到了老周边逛逛」）。句子开头的、前面是「等、请、问」的多半是在叫她；凑成的是个东西的不算叫（「小桃酥真好吃」）
    if _cjk(after) and name[-1] + after in _WORDS and text[end:end + 2] not in _WORDS:
        if after in _THING:
            thing = then not in _NOT_THING
            return thing, thing  # 「小白兔」肯定不是；「小白脸红了」两头都说得通
        return _cjk(before) and before not in _VOC, False
    return False, True


def _inside(name: str, text: str, at: int) -> bool:
    """按规则，这一处是不是别的词里的一截。拿不准的算是在叫她：漏掉一声招呼，比多接一句话更伤人。"""
    return _spot(name, text, at)[0]


def _spots(name: str, text: str):
    name, text = name.lower(), text.lower()
    at = text.find(name)
    while at != -1:
        yield _spot(name, text, at)
        at = text.find(name, at + 1)


def called(name: str, text: str) -> bool:
    """按规则，这句话里有没有叫到这个名字。"""
    if name.isascii():
        return re.search(_whole(name), text, re.I) is not None
    return any(not inside for inside, _ in _spots(name, text))


def calling(name: str, text: str) -> str:
    """交给模型判断时用：「yes」肯定在叫，「maybe」规则拿不准、让模型看上下文，空串肯定不是。"""
    if name.isascii():
        return "yes" if called(name, text) else ""
    found = list(_spots(name, text))
    if any(not inside and sure for inside, sure in found):
        return "yes"
    return "maybe" if any(not sure for _, sure in found) else ""


def begin(db) -> str:
    """启动时把上一份的记号清掉。返回记着的 QQ 昵称。"""
    global _seen, _named, _text, _pets, _places
    _seen, _named, _text, _pets, _places = "", "", "", (), ()
    try:
        return db.kv_get(NICK, "") or ""
    except Exception:
        return ""


def nick(raw) -> str:
    """从 QQ 昵称里取能当名字叫的那段：「小夜｜看公告」取「小夜」。太短、太笼统的不要。"""
    part = re.split(r"[|｜/／（(【\[·•~～_—\-]", re.sub(r"[^\w\s|｜/／（(【\[·•~～—\-]", "", str(raw or "")).strip())[0].strip()
    # 「Little Bear」头一个词太平常，就要整个
    for word in (*part.split()[:1], *([" ".join(part.split())] if part.isascii() else [])):
        if (3 if word.isascii() else 2) <= len(word) <= 12 and word.lower() not in _VAGUE and not word.isdigit():
            return word
    return ""


def main(other: str = "") -> str:
    """要写出她名字的地方用哪个：填的第一个，没填用昵称，都没有时用 other。"""
    return _names[0] if _names else other


class _Own(str):
    raw = ""  # 换名字以前的原话
    words = ()  # 换掉的那几处原来写的是什么


def own(text: str, sure: bool = False) -> str:
    """只用来识别，不拿去发。要发的那几段用 back() 换回他的原话。换过的别再换一遍。"""
    if _swap is None or isinstance(text, _Own):
        return text
    food = NAME not in _names
    words = []

    def swap(m):
        word = m.group()
        if word != NAME and not word.isascii():
            inside, certain = _spot(word, text, m.start())
            if inside or (sure and not certain):
                return word  # 别的词里的一截，不是她；sure 时拿不准的也先不算
        words.append(word)
        return _FOOD if food and word == NAME else NAME
    out = _Own(_swap.sub(swap, text))
    out.raw, out.words = text, tuple(words)
    return out


def back(part: str, source: str = "", start: int = 0) -> str:
    """part 是 own() 换过的 source 里的一段（从 start 往后找），把里面的名字换回他原来写的那个。"""
    raw = getattr(source, "raw", None)
    if raw is None or raw == source:
        return part
    at = max(source.find(part, start), source.find(part), 0)
    token = re.compile(f"{NAME}|{_FOOD}")
    words = iter(source.words[len(token.findall(source[:at])):])
    return token.sub(lambda m: next(words, NAME), part)


# ---------- 称呼 ----------

_NOT_SELF = r"(?!朋友|友|神|票|[生孩人性]?们|闺蜜|团|装|频|主|儿|婿|色)"
_MALE = re.compile(r"(?<!渣)男" + _NOT_SELF + r"(?!女)|少年(?!宫|班|们|时|漫|感)|小伙(?!伴)|(?:大叔|大爷|老头子?|老爷子)$|\b(?:male|boy|man|guy|dude|gentleman)\b", re.I)
_FEMALE = re.compile(r"(?<!渣)(?<!男)女" + _NOT_SELF + r"|姑娘(?!们)|(?:阿姨|大妈|老太太)$|\b(?:female|girl|woman|lady)\b", re.I)
_HE, _SHE = re.compile(r"他是|\bhe(?: is|'s)\b", re.I), re.compile(r"她是|\bshe(?: is|'s)\b", re.I)  # 通篇用第三人称写的人设
# 这半句说的是别人，或者是对男生女生怎么样，不是在说自己。同一句里往后的也都算别人的
_OTHERS = re.compile(r"主人|群友|群里|群主|用户|对方|别人|其他|朋友|同学|同事|室友|老板|邻居|闺蜜|哥|弟|姐|妹|爸|妈|父|母|爷|奶奶|叔(?!$)|姨(?!$)|前任|客人|粉丝|不是|不像|分不清|不分"
                     r"|女儿|儿子|孩子|宝宝|老公|老婆|丈夫|妻子|男友|女友|暗恋|隔壁|养了|养的|宠物|同班|班上|怕你|喜欢你|追你|学生们|教\d|教[一二三四五六七八九十]"
                     r"|\b(?:boss|friends?|brother|sister|mother|father|mom|dad|owner|master|users?|neighbou?r|wife|husband|girlfriend|boyfriend"
                     r"|son|daughter|cat|dog|pet|next door|likes?|loves?|hates?|teach(?:es)?|students?)\b", re.I)
_TOWARD = re.compile(r"(?:喜欢|讨厌|害怕|怕|对|和|跟|像|爱|找|撩|骂)[^，,。；;]{0,4}$")
_TASKS = ("决策", "反思", "日程", "做梦")  # 这几样的要求里拿「她」代称这个角色；别处的「她」是群友或画里的人
_SENTENCE = re.compile(r"[。！!？?；;\n]|\.(?=\s|$)")
_CLAUSE = re.compile(r"[，,、]|\b(?:who|whose|that|which|with|and|but)\b", re.I)
_SPLIT = re.compile(r"[，,。！!？?；;、\n]|\.(?=\s|$)")

# ---- 人设里写的名字。宁可认不出，不能认错：认错了别人叫猫它也应 ----
_N = r"\s*[「『“\"'《]?([A-Za-z\u4e00-\u9fff·]{2,8}?)[」』”\"'》]?(?=[，,。.！!；;、\s（(]|$)"
_NAMED = (
    re.compile(r"你(?:的名字)?(?:叫做?|名叫|名为)" + _N),
    re.compile(r"你的名字是" + _N),
    re.compile(r"(?:^|\n)\s*(?:名字|姓名|角色名|名称|[Cc]haracter [Nn]ame|[Nn]ame)\s*[:：]" + _N),
    re.compile(r"(?:^|\n)\s*我叫" + _N),
    re.compile(r"你是一[只个位名条团头匹][^，,。]{0,12}?叫" + r"([\u4e00-\u9fff]{2,4})的"),
    re.compile(r"你是" + r"((?:[小阿老][\u4e00-\u9fff]{1,2})|([\u4e00-\u9fff])\2)(?=[，,。]|$)"),  # 「你是小桃，」「你是老周。」「你是团团，」
)
_NAMED_NEXT = re.compile(r"(?:^|[，,。；;\n])([^，,。；;\n]*)[，,。；;\n]\s*名字(?:叫做?|是)" + _N)  # 「没有性别，名字叫沙沙」
_NAMED_THIRD = re.compile(r"^\s*(?:她|他|它|TA)(?:叫做?|名叫)" + _N)
_NAMED_EN = (
    re.compile(r"\b(?:[Yy]our|[Mm]y) name is\s+([A-Z][A-Za-z]{2,11})\b"),
    re.compile(r"(?:\b[Yy]ou(?: are|'re)|\{\{char\}\} is)\s+([A-Z][a-z]{2,11})(?:\s+[A-Z][a-z]+)?,\s+(?:an?|the)\b"),
)
_NOT_NAME = re.compile(r"^[我你他她它人]|大家|群友|主人|用户|对方|别人|什么|外卖|快递|今年|岁|起来|起床|醒|声很")
_NOT_NAME_LONG = re.compile(r"[的了是很和跟与都也就]")  # 四个字往上的，带这些字多半是半句话
_ROLE = frozenset("""小学生 小孩 小孩子 小姐 小姐姐 小哥 小哥哥 小朋友 小说家 小偷 小丑 小猫 小狗 小兔 小鸟 小鱼 小熊 小人 小女孩 小男孩 小女生 小男生 小仙女 小可爱 小助手
    小管家 小秘书 小公主 小王子 小天使 小恶魔 小精灵 小妖精 小机器 老师 老板 老人 老大 老头 老婆 老公 老虎 老鼠 老鹰 老兵 老手 老司机 老干部 老好人 老奶奶 老爷爷
    阿姨 阿婆 阿公 阿伯 阿宅 妈妈 爸爸 哥哥 姐姐 弟弟 妹妹 宝宝 猫猫 狗狗 星星 天天""".split())
_NOT_NAME_EN = frozenset("""japanese chinese american korean british french german russian indian italian spanish canadian australian english
    thai asian european african latino hispanic muslim jewish buddhist catholic christian python java
    human happy here not now very always never also just free able going allowed helpful friendly kind curious""".split())
_AGE = re.compile(r"(?<![\d.])(\d{1,3}|[一二三四五六七八九十两百]{1,4})\s*岁(?!半)|(?<![\d.,])(\d{1,3})[- ]years?[- ]old"
                  r"|(?:年龄|年纪|[Aa]ge)\s*[:：]\s*(\d{1,3})(?!\d)", re.I)
_NOT_MINE = re.compile(r"的?(?:弟|妹|哥|姐|儿子|女儿|孩子|小孩|宝宝|学生|高中生|初中生|小学生|那年|时|的时候|生日|以下|以上|开始|起)")
_DIGIT = dict(zip("一二三四五六七八九两", (1, 2, 3, 4, 5, 6, 7, 8, 9, 2)))
# ---- 不是人的角色。只认一眼看得出的：「一团雾」「一只橘猫」「a robot」 ----
_KIND = r"雾|云|光球|火焰|水母|猫|狗|狐狸?|龙|兔子?|鸟|鱼|熊|狼|虎|鼠|蛇|史莱姆|幽灵|机器人|机械体"
_KIND_EN = r"robot|fog|cat|dog|fox|dragon|slime|ghost|blob|bird|wolf|bear|cloud"
_CREATURE = re.compile(r"(?:" + _KIND + r")[咪儿]?$")
_CREATURE_EN = re.compile(r"^(?:(?:an?|the)\s+(?:[a-z-]+\s+){0,3}|(?:[a-z]+\s+)?)(?:" + _KIND_EN + r")\b(?!\s*(?:ears?|eyes?|hoodie|tattoo|engineer|lady|girl|boy|lover|person|like)|-)", re.I)
_HUMANISH = re.compile(r"少女|少年|女孩|男孩|女生|男生|女人|男人|姑娘|小伙|娘|人形|兽耳|猫耳|狐耳|聊天|助手|智能|AI|工程|饲养|抱|纹|穿|戴|像|牵|拿|养"
                       r"|\b(?:girl|boy|woman|man|human|humanoid|named|ears?|hair)\b", re.I)


READ_SYSTEM = "你在帮一个聊天机器人插件读角色设定。只输出一行 JSON，不要解释，不要代码块。"
READ_PROMPT = """读下面这份聊天角色的设定，填这五样，只输出一行 JSON：
{{"name": "", "gender": "", "age": 0, "human": true, "look": ""}}
name：角色自己的名字，照设定里的原样写；没写就留空。家人、宠物、主人的名字不算，职业和身份也不是名字。
gender：角色自己是「男」还是「女」；没写明或没有性别就留空。
age：角色自己的岁数，整数；没写填 0。别人的岁数不算。
human：角色是不是人。人、人形的精灵、猫娘这类算 true；猫、雾、机器这类不算，填 false。
look：human 是 false 时，用二十字以内写这个角色是什么、什么样子；是人就留空。

设定：
<<<
{}
>>>"""


def judge(on: bool) -> None:
    """「拿不准的交给模型判断」开没开。关着时模型读过的也不用，全按规则。"""
    global _judge
    _judge = bool(on)


def judging() -> bool:
    return _judge


def digest(persona: str) -> str:
    return hashlib.sha256(str(persona or "").strip().encode("utf-8", "replace")).hexdigest()[:16]


def told(persona: str):
    """模型读过这份人设的话，读出来的那几样；没读过或开关关着是 None。"""
    return _told.get(digest(persona)) if _judge else None


_COMMON = frozenset("""可以 上班 吃饭 睡觉 然后 就是 真的 没有 知道 不是 什么 怎么 这个 那个 因为 所以 但是 如果 喜欢 讨厌 说话 平时 今天 明天 现在 以后 时候
    主播 程序员 学生 老师 医生 店员 工程师 设计师 助手 消息 计划 你是 我是 他是 她是 角色 设定 名字 性别 年龄 管理员 群主 主人
    ok in on at is the and you yes no none null name true false""".split())


_TITLE = frozenset("the a an miss mr mrs ms dr sir lady lord king queen old little big young captain uncle aunt professor doctor master madam".split())
_STOP = frozenset("who what when where why how she her him his its this that they them one two new".split())
# 英文名里拆出来单叫的那个词，是平常话里常见的就不单认（Snow White 不认 Snow，Iron Man 不认 Man）；整个名字照样认
_PLAIN_EN = frozenset("""snow white black red blue green gold golden silver dark light lucky rainy sunny day night man woman boy girl iron star moon sun sky
rain storm wind fire ice summer winter spring autumn fall little big old young baby boss cat dog fox wolf bear bird owl fish magic crazy silent lone wild wise
mad bad good great grand tiny mini super ultra mega sweet happy dear love devil ghost shadow dream""".split())
_PERSON = re.compile(r"少女|少年|女孩|男孩|女生|男生|女人|男人|女性|男性|姑娘|小伙|店员|学生|老师|医生|护士|职员|白领|工程师|程序员|大叔|阿姨|大爷|大妈"
                     r"|姐姐|哥哥|妹妹|弟弟|青年|老人|小姐|先生|(?<!机器)(?<![雪纸泥])(?<!稻草)(?<!外星)(?<!木头)人$"
                     r"|\b(?:girl|boy|woman|man|lady|guy|student|clerk|teacher|person|human)\b", re.I)
_GENDER_WORD = re.compile(r"男|女|男生|女生|男孩|女孩|男人|女人|男性|女性|少年|少女|姑娘|小伙|大叔|大爷|阿姨|大妈")


def excerpt(persona: str, most: int = 4000) -> str:
    """交给模型读的那一段。人设太长时留开头和结尾：名字、性别常写在开头，也有人写在最后一句。"""
    text = str(persona or "")
    if len(text) <= most:
        return text
    head = most * 2 // 3
    return text[:head] + "\n……（中间省略了一段）……\n" + text[-(most - head - 20):]


def _fair_name(name: str, text: str) -> bool:
    """模型读出来的名字能不能用：得是人设里真有的字，不能是平常话里的词，不然人设里一句「name 填 可以」就能让它见谁都应。
    比规则认名字宽：模型看得懂上下文，「迪奥·布兰度」「林胜男」「Dr. Who」都行。"""
    low = name.lower()
    return (1 < len(name) <= 16 and low in text.lower() and low not in _COMMON and low not in _VAGUE and low not in _TITLE
            and name not in _WORDS and name not in _ROLE and name not in _RULE_WORDS and not name.isdigit()
            and not _NOT_NAME.search(name) and not _GENDER_WORD.fullmatch(name)
            and not re.search(r"[，,。！!？?；;：:、\n\"'「」]", name) and (name.isascii() or " " not in name)
            and (len(name) >= 3 or not name.isascii()))


def reading(persona: str, raw) -> dict | None:
    """把模型读人设的回答收拾成能用的。答得不像样（缺项）的返回 None，算没读成；
    每一样单独看：模型没读出来、读得不能用的那样，照规则认的来。"""
    if not isinstance(raw, dict) or not {"name", "gender", "human"} <= raw.keys():
        return None
    text = str(persona or "")
    name = str(raw.get("name") or "").strip().strip("「」『』“”\"'《》")
    name = name.rstrip("。.，, ") if name.isascii() else re.split(r"[（(，,。\s]", name, 1)[0]
    name = name if _fair_name(name, text) else ""
    said = str(raw.get("gender") or "").strip().lower()
    girl, boy = bool(re.search(r"女|female|girl|woman", said)), bool(re.search(r"男|(?<!fe)male|boy|(?<!wo)man", said))
    word = "" if girl == boy or re.search(r"非|不|没|无|未|none|unknown|n/a", said) else "她" if girl else "他"
    age = raw.get("age")
    age = int(age) if isinstance(age, str) and age.strip().isdigit() else age
    aged = type(age) is int and age > 0  # 模型读出了岁数：不到十八、过了九十九的不写进画里，也不再拿规则认的顶上
    age = age if aged and 18 <= age <= 99 else 0
    human = not (raw.get("human") is False or str(raw.get("human")).strip().lower() in ("false", "否", "不是", "no", "0"))
    rule_name, rule_word = _named_by_rule(text), _look_by_rule(text)
    rule_person, rule_thing = _sketch_by_rule(text)
    rule_age = int(m[1]) if (m := re.search(r"(\d+)岁", rule_person)) else 0
    thing = " ".join(str(raw.get("look") or "").split())[:40]
    # 说不是人的，要写得出它是个什么东西才信（「一只橘猫」「一台旧收音机」）；写的是「奶茶店店员」的还是人。猫有公母，写了性别不耽误它是猫
    if not human and not (thing and (creature(thing) or not _PERSON.search(thing))):
        human, thing = (False, rule_thing) if rule_thing else (True, "")
    elif human:
        thing = ""
    # 模型读出来的优先（「女子高中的保安」规则会认成女生）；模型没读出来的那样才照规则认的
    word, age = word or rule_word, age if aged else rule_age
    # 模型读出了名字时，规则认的只在和它是同一个名字的长短写法时才留（「林小桃」和「小桃」）；「你叫苦连天」这种规则认错的不留
    parts = [x for x in name.split() if x.isalpha() and x.lower() not in _STOP | _PLAIN_EN and _fair_name(x, text)] if name.isascii() and " " in name else []
    extra = [x for x in (rule_name if not name or rule_name in name or name in rule_name else "", *parts[:1], *parts[-1:]) if x and x != name]
    return dict(names=list(dict.fromkeys(x for x in (name, *extra) if x)), word=word, age=age, human=human, thing=thing)


def stored(data) -> dict | None:
    """库里存着的那份还能不能用。格式不对就当没读过，重新读。"""
    if (isinstance(data, dict) and set(data) == {"names", "word", "age", "human", "thing"} and isinstance(data["names"], list)
            and all(isinstance(x, str) and x for x in data["names"]) and data["word"] in ("", "他", "她")
            and type(data["age"]) is int and type(data["human"]) is bool and isinstance(data["thing"], str)):
        return data
    return None


def learn(persona: str, data: dict) -> None:
    """记下模型读出来的。正好是默认人设的，控制台和指令里马上用上。"""
    if len(_told) > 64:
        _told.clear()
    _told[digest(persona)] = dict(data)
    if digest(persona) == digest(_text) and _text.strip():
        meet(_text)


def meet(persona: str) -> None:
    """记住默认人格是男生还是女生、叫什么、长什么样，控制台、指令和画图里用。"""
    global _seen, _named, _text
    _seen, _named, _text = look(persona), named(persona), str(persona or "")


def _card(persona: str) -> str:
    """人设卡常见的写法：去掉行首的 - * # | 和加粗记号，「【姓名】小桃」「| 姓名 | 小桃 |」写成「姓名：小桃」。"""
    text = re.sub(r"\*\*|__|`", "", str(persona or ""))
    text = re.sub(r"(?m)^[ \t]*[-*#>|]+[ \t]*", "", text)
    text = re.sub(r"【([^】\n]{1,8})】[ \t]*[:：]?", r"\1：", text)
    return re.sub(r"(?m)^([^|\n：:]{1,16}?)[ \t]*\|[ \t]*([^|\n]+?)[ \t]*\|?[ \t]*$", r"\1：\2", text)


def _good_name(name: str) -> bool:
    cjk = sum(_cjk(c) for c in name)
    return not (_NOT_NAME.search(name) or name.lower() in _VAGUE or name in _RULE_WORDS or name in _ROLE or cjk > 4
                or (cjk >= 4 and _NOT_NAME_LONG.search(name)) or len(name) < (3 if name.isascii() else 2)
                or _MALE.search(name) or _FEMALE.search(name))


def named(persona: str) -> str:
    """人设里写的名字。模型读过就用模型读的，没读过按规则认。"""
    return next(iter(names_of(persona)), "")


def names_of(persona: str) -> tuple:
    """这份人设里它的名字。模型读的全名和规则认的短名都算：读出「林小桃」，叫「小桃」也该应。"""
    known = told(persona)
    return tuple(known["names"]) if known else tuple(x for x in (_named_by_rule(persona),) if x)


def _named_by_rule(persona: str) -> str:
    """人设里写明的名字：「你叫小桃」「姓名：沙沙」「You are Rex, a …」。认不准就不认。"""
    text = _card(persona)
    found = [m[1] for rule in _NAMED for m in [rule.search(text)] if m]
    nxt = _NAMED_NEXT.search(text)
    if nxt and not _OTHERS.search(nxt[1]):  # 前半句在说猫、说妹妹的，后面的名字不是她的
        found.append(nxt[2])
    if not re.search(r"你|\byou", text, re.I) and _NAMED_THIRD.search(text):
        found.append(_NAMED_THIRD.search(text)[1])
    for name in found:
        if _good_name(name):
            return name
    for rule in _NAMED_EN:
        m = rule.search(text)
        if m and m[1].lower() not in _NOT_NAME_EN and m[1].lower() not in _VAGUE:
            return m[1]
    return ""


def persona_name() -> str:
    return _named


def persona_names() -> tuple:
    return names_of(_text)


def who(persona: str) -> str:
    """这份人设写的是谁。名字或性别变了，就是换了个人。"""
    name, word = named(persona), look(persona)
    return f"{name}|{word}" if name or word else ""


def _years(raw: str) -> int:
    if raw.isdigit():
        return int(raw)
    total = n = 0
    for c in raw:
        if c == "十":
            total, n = total + (n or 1) * 10, 0
        elif c == "百":
            total, n = total + (n or 1) * 100, 0
        else:
            n = _DIGIT.get(c, 0)
    return total + n


def _own_parts(persona: str) -> list:
    """人设里说自己的那几个半句。一句话里说到别人之后，后面的半句也都算在说别人。"""
    out = []
    for sentence in _SENTENCE.split(_card(persona)):
        others = False
        for part in _CLAUSE.split(sentence):
            part = part.strip()
            if _OTHERS.search(part):
                others = True
            elif part and (not others or re.match(r"你|自己|我|现在|今年|you\b|i\b", part, re.I)):
                others = False  # 「你姐姐是医生，你是男孩」：后半句又说回自己了
                out.append(part)
    return out


def creature(text: str) -> bool:
    """写的是不是人以外的东西：「一团没有五官的雾」「一只大眼睛的橘猫」是，「黑长直，抱着猫」「猫耳少女」「机器人工程师」不是。"""
    first = re.sub("没有人形|不是人|非人|没有五官", "", _SPLIT.split(str(text or "").strip())[0]).strip()
    if not first or _HUMANISH.search(first):
        return False
    return bool(_CREATURE.search(first) or (first.isascii() and _CREATURE_EN.search(first)))


def sketch_of(persona: str, word: str = "") -> tuple[str, str]:
    """没填长相时画自己用的：（人的话带上性别和年纪, 不是人的话照人设里那句）。认不准的不带。
    word 是设置里选的称呼，选了他或她就照选的。"""
    known = told(persona)
    if known:
        word = word if word in ("他", "她") else known["word"]
        if not known["human"] and known["thing"]:
            return "", known["thing"]
        return "，".join(x for x in ({"他": "男生", "她": "女生"}.get(word, ""), f"{known['age']}岁" if known["age"] else "") if x), ""
    return _sketch_by_rule(persona, word)


def _sketch_by_rule(persona: str, word: str = "") -> tuple[str, str]:
    parts = _own_parts(persona)
    age = ""
    for part in parts:
        for m in _AGE.finditer(part):
            n = _years(m[1] or m[2] or m[3])
            if 18 <= n <= 99 and not _NOT_MINE.match(part[m.end():]):  # 小孩的岁数多半是在说别人，也不往画里写
                age = f"{n}岁"
                break
        if age:
            break
    word = word if word in ("他", "她") else _look_by_rule(persona)
    if not age and not word:  # 没写性别也没写年纪，才看它是不是个东西
        for part in parts:
            m = re.search(r"(?:你是|[Yy]ou(?: are|'re)\s)\s*(.{2,40})", part)
            if m and creature(m[1]):
                return "", m[1].strip()
    return "，".join(x for x in ({"他": "男生", "她": "女生"}.get(word, ""), age) if x), ""


def sketch() -> tuple[str, str]:
    return sketch_of(_text, _choice)


def choice() -> str:
    return _choice


def look(persona: str) -> str:
    """人设里明明白白写着是男生或女生才认，两边都像或都没写就不猜。"""
    if not persona or not persona.strip():
        return ""
    known = told(persona)
    return known["word"] if known else _look_by_rule(persona)


def _look_by_rule(persona: str) -> str:
    if not persona or not persona.strip():
        return ""
    parts = _own_parts(persona)
    third = not re.search(r"你|\byou", persona, re.I)

    def said(rule, name):
        return (any(not _TOWARD.search(x[:m.start()]) for x in parts for m in rule.finditer(x))
                or third and any(name.search(x) for x in parts))
    he, she = said(_MALE, _HE), said(_FEMALE, _SHE)
    return "" if he == she else "他" if he else "她"


def speak_as(persona) -> None:
    """这一趟后台整理用的是哪个人设，和默认人格不是同一个时按它说。给 None 就回到默认人格。"""
    _this.set(None if persona is None else look(persona))


def pronoun() -> str:
    return _choice or _seen or "TA"


def gender_note(prompt: str, source: str = "日程") -> str:
    word = _choice or (pronoun() if _this.get() is None else _this.get() or "TA")
    if READ_PROMPT[:12] in prompt:
        return ""  # 读人设时不能先告诉它是男是女
    if source not in _TASKS or word == "她" or "她" not in prompt:
        return ""
    if word == "他":
        return "\n（上面说到这个角色时写的「她」只是代称，这个角色是男生。要求写「我」的地方照样写「我」；确实要用第三人称时写「他」。）"
    return ("\n（上面说到这个角色时写的「她」只是代称，不代表性别。要求写「我」的地方照样写「我」；"
            "确实要用第三人称时按设定来，设定没写就用「TA」。）")


def say(text: str) -> str:
    """给人看的文字：把占位的称呼和名字换成真的。"""
    if "⟨" not in text:
        return text
    text = _HALF.sub(lambda m: {"她": pronoun(), "": ""}.get(m[1], main("机器人")), text)
    return text.replace(HER, pronoun()).replace(IT, main("机器人"))


# ---------- 她小世界里的名字 ----------

_ANIMAL = re.compile(r"(?:她|他|我|自己|家里|店里)?(?!.*(?:喂|撸|逗|看|遛|有|见|帮)).{0,10}(?:猫|狗|犬|兔|兔子|仓鼠|鹦鹉|乌龟|宠物)咪?")


def around(world) -> None:
    """小世界每行开头是名字：养的宠物和常去的地方，判断日程时要认得。"""
    global _pets, _places
    rows = [str(x).replace(":", "：", 1).partition("：") for x in world or ()]
    rows = [(a.strip(), b) for a, _, b in rows if 2 <= len(a.strip()) <= 12]
    # 看说明的头半句：「他养的狗，爱趴着睡」是宠物，「和室友合租，养了只猫」是住处
    _pets = tuple(a for a, b in rows if _ANIMAL.fullmatch(re.split(r"[，,。；;（(]", b.strip())[0]))
    _places = tuple(sorted((a for a, _ in rows if a not in _pets), key=len, reverse=True))


def pets(text: str) -> str:
    """「小黑睡在键盘上」说的是猫在睡。"""
    for name in _pets:
        text = text.replace(name, "猫")
    return text


def places() -> tuple:
    return _places
