"""只提交当前公开主题。明确追问可以承接同一人近期查过的关键词。"""

import asyncio
from dataclasses import dataclass
import re
import time

from . import web_results
from .util import day_str

_LEVELS = {"保守": 1, "均衡": 2, "积极": 3, "极致": 4}
_OFFLINE = re.compile(
    # 明说的否定后面可以隔着「你、替我、开网页」这些字；单独一个「不」字太常见（要不你帮我查、不去 你帮我查），只认紧挨着的
    r"(?:(?:不要|(?<![特个分级性区类告离识辨鉴差])别|勿|不用|不必|无需|不许|禁止|不准|(?<!能)不能|不想|不需要)"
    r"(?:再|去|在|用|使用|给我|帮我|替我|为我|让你|叫你|麻烦你|你|进行|调用|开|打开|网页|浏览器|\s){0,10}"
    r"|不(?!联网也能)(?:再|去|在|用|使用|给我|帮我|进行|调用){0,6})"
    r"(?:联网|上网|网上[查搜]|搜|查(?!寝|岗|房|课|作业)|浏览网页|网络搜索)|离线回答|仅凭记忆|(?:只用|仅凭|用你自己)的?知识|"
    r"\b(?:do not|don't|no) (?:browse|search|use (?:the )?(?:web|internet))\b", re.I)
_LOCAL = re.compile(r"身份证号|身份证信息|的(?:电话|手机号|私人邮箱|身份证)(?:号码?|是|多少|[?？。！]|$)|家庭住址|家庭地址|私人地址|住址|住哪|住在|手机号码?|私人电话|联系方式|微信号|QQ号|个人邮箱|家在哪|家庭电话|知识库|聊天记录|群记录|我的.{0,6}(?:号码|账号|地址|邮箱|密码|资料|订单)|"
                    r"你[的那]?[记回]忆|你记得|记忆库|[我你他她]的(?:微信|QQ|快递|电话|住址)|群成员|群友|我住|我(?:之前|以前|上次|刚才)|本地文件", re.I)
_WRITE = re.compile(r"翻译|翻成|译成|翻一下|改写|润色|仿写|续写|复读|造句|写(?:个|篇|一|段|首)|总结(?:一下)?这")
# 「X 用日语怎么说」是让它自己答；前面明说了「帮我查一下」的照查
_HOW_SAY = re.compile(r"(?:日语|英语|英文|中文|韩语|法语|德语|粤语|文言文)(?:里)?(?:怎么|咋)(?:说|讲|写)")
# 这些带「不」字的说法不是在拒绝：「要不你帮我查一下」「谁说不让你查了」「又不是不让你查」
_NOT_A_NO = re.compile(r"要不要|搜不搜|查不查|能不能|可不可以|行不行|好不好|是不是|要不然?|行不|好不|可不(?![要许准能用])|能不|谁说不[让许准]?你?|(?:又|也|并)?不是不[让许准想]?你?")
# 引号里是在转述、举例的那句话：「把“帮我查天气”翻成英文」「他说“你去搜一下”」，不是在让它查
_SAID = re.compile(r"[“\"「『‘][^”\"」』’]{1,80}[”\"」』’]")
# 查的东西说在前半句，要比的说在后半句：「查查上海和杭州，比较一下明天的气温」
_AND_THEN = re.compile(r"^(?:再|并|然后|顺便)?(?:(?:比较|对比)(?:一下|下|看看|哪|谁|两|这)|比一比|比一下|比下|看看?哪|哪[个边里座家]|谁更|分别(?:是|多少|怎|查|看|有))")
_ASK = re.compile(
    r"(?:^|[。！？!?,，；;\n]|(?:帮我|给我|麻烦你?|要不要|你(?=搜不搜|查不查)|替我|请你?|你去|能不能|帮忙))"
    r"(?:请|帮我|给我|去|再|重新|上网|网上|联网|用搜索引擎|\s)*"
    r"(?:搜不搜得到|查不查得到|搜[索搜集]?|查[查找证询阅]?|检索|核实|求证|验证|扒一扒|"
    r"look up\b|(?:web )?search(?: for)?\b)(?:一下子|一?下|一次|看|一看|资料|一搜|一查)?", re.I)
_FRESH = re.compile(r"最新|实时|今日|今天|昨晚|昨天|明天|现在|最近|新闻|快讯|热搜|汇率|油价|"
                    r"金价|股价|天气|气温|降雨|下雨|台风|头条|速报|\b(?:latest|weather|news|today)\b", re.I)
_FACT = re.compile(r"真假|真的吗|是真的[吗么]?|属实|靠谱吗|辟谣|求证|真[的]?假[的]?|可信[吗么]")
_TOPIC = re.compile(r"排行榜|排名|新特性|更新|赛季|补丁|版本|上线|发布|发售|价格|定价|多少钱|参数|规格|售价|"
                    r"什么时候|几月几[日号]|是什么|(?<!为)什么是|是谁|谁是|啥意思|有啥区别|"
                    r"\b(?:version|price|specs|what is|who is)\b", re.I)
_QUESTION = re.compile(r"[?？]|怎么|几[个点]|多[少大远久高长深]|哪[里个些儿]|什么|为啥|为何|"
                       r"有没有|如何|能否|是否|会不会|[吗么]$")
_LINK = re.compile(r"链接|出处|来源|原文地址|参考资料|\bsources?\b", re.I)
_REFRESH = re.compile(r"重新(?:联网|上网)?[搜查]|再(?:帮我)?[搜查]|刷新|不要用缓存|别用缓存|跳过缓存")
# 保留否定词、型号、版本点号和 C++ 等字面值，丢掉回引、称呼、链接要求和无关分句。
_NO_SUBJECT = re.compile(r"(?:这个|那个|这|那|他|她|它|此事|这件事|上面|刚才|一下|看看|一下子|"
                         r"一下看|在吗|吗|呢|吧|的|到底|是|什么|怎么|回事|真假|真的|假的|啥意思|是谁|多少钱|[啊呀哦])+$")
# 先从数字检查的副本中去掉有明确型号、货币单位或交易标识的数值。
_PUBLIC_NUMBER = re.compile(r"(?:错误码?|报错码?|error)\s*[:：]?\s*\d{5,6}(?!\d)|\d{5,6}(?=\s*(?:报错|错误码?))|\bi[3579][ -]?\d{5}[a-z]{0,3}|(?<!\d)\d{5,7}(?=\s*(?:美元|元|块钱|人民币))|"
                            r"(?<!\d)\d{5,6}(?=\s*的?(?:股价|股票|行情))", re.I)
_PRIVATE = re.compile(r"\d{5,}|@|"
                      r"(?:密码|口令|密钥|验证码|token|access_key|api[_ -]?key)\s*[:=是为]|"
                      r"sk-[A-Za-z0-9_-]{8,}", re.I)


@dataclass(frozen=True)
class Decision:
    query: str = ""
    blocked: bool = False
    links: bool = False
    refresh: bool = False
    reason: str = ""
    private: bool = False


# 「最近忙吗」「今天你开心吗」：问的是她本人和身边的日常，网上没有答案。
# 去掉时间词、虚词和这些日常词以后什么都不剩，才算闲聊；剩下「银行」「地震」这样的主题照样去查。
_DAILY = re.compile(
    r"今日|今天|今晚|今早|昨晚|昨天|昨日|前天|明天|明早|明晚|后天|现在|这?会儿?|刚刚|刚才|最近|近来|早上|上午|中午|下午|晚上|半夜|夜里|周末|平时|"
    r"开心|高兴|快乐|难过|伤心|生气|郁闷|心情|状态|无聊|寂寞|忙[些啥]?|辛苦|累|困|饿|渴|冷|热|舒服|难受|好点|还好|顺利|精神|"
    r"睡(?:觉|醒|着|好|够)?|熬夜|失眠|起床|起来|起|醒|做梦|梦见|吃(?:早饭|午饭|晚饭|夜宵|饭|饱)?|早饭|午饭|晚饭|夜宵|喝(?:奶茶|咖啡|酒|水)?|穿|洗澡|"
    r"上班|下班|加班|上课|下课|放学|有课|没课|回家|回来|出门|在家|逛街|休息|值班|请假|摸鱼|偷懒|减肥|健身|运动|胖|瘦|早点?|晚点?|才|"
    r"干(?:嘛|啥|什么|点)?|做(?:啥|什么|点)|玩(?:啥|什么|点)?(?:游戏)?|看(?:啥|什么|点)|听(?:啥|什么|点)歌?|追(?:啥|什么)(?:剧|番)?|聊(?:天|啥|什么)?|说话|唱歌|打游戏|打本|副本|打算|安排|计划|"
    r"有空|空闲|方便|在线|冒泡|潜水|来(?:不来|玩)?|去哪|在哪|哪儿|哪里|想我|理我|陪我|见面|一起|几号|星期几|周几|礼拜几|几点|"
    r"群里|群|店里|家里|这边|那边|怎么样|怎样|如何|怎么|咋样?|为什么|为啥|什么时候|什么|啥|多久|多少|哪|几|"
    r"生意|客人|顾客|开店|迟到|作业|背单词|单词|学习|学|英语|功课|考试|考|练(?:腿|胸|背|琴|字)?|健身房|跑步|压力|紧张|失恋|恋爱|谈|对象|想家|打电话|"
    r"买|快递|衣服|火锅|遛狗|签到|抽卡|抽到|出金|安静|热闹|烦心事|事|公会|写|口味|好吃|大|卡|吵架|骂|夸|哭|笑|感冒|发烧|头疼|肚子疼|疼|外卖|奶茶|做饭|饭|点|妈妈?|爸爸?|老板|同事|室友|"
    r"你们|我们|咱们|咱俩|他们|她们|大家|你|您|我|咱|他|她|谁|人|"
    r"是不是|有没有|要不要|会不会|能不能|可不可以|还是|或者|到底|其实|"
    r"[的了吗呢啊呀吧嘛哦噢哈啦么过得地着不没有在是要想会能都还又就也再很太真好多点些那这和跟给让把被到个次下上去出完对行吧\s?？~～、]")
# 得说到时候或者正在做什么。「为什么会做梦」「怎么减肥」是在问知识，不算。
_MOMENT = re.compile(r"[今昨前明后][日天晚早]|现在|这会儿?|刚[刚才]|最近|近来|早上|上午|中午|下午|晚上|半夜|夜里|周末|平时|在(?:忙|干|做|看|玩|吃|睡|聊)")
# 「今天你看比赛了吗」：直接问她本人。让她帮忙、推荐的，和带明确主题的不算。
_HERSELF = re.compile(r"你(?!们|知道|说说|猜|看看|帮|查|搜|推荐|建议|告诉|给|能|可以|会|了解|听说|那)")
_SUBJECT = re.compile(r"最新|实时|新闻|快讯|热搜|汇率|油价|金价|股价|天气|气温|降雨|下雨|台风|头条|速报|更新|赛季|补丁|版本|上线|发布|发售|价格|多少钱|"
                      r"比分|行情|开盘|收盘|股票|降价|涨价|出新|新模型|新款|新品|新番|崩了|停服|\b(?:latest|weather|news)\b", re.I)


def chitchat(part) -> bool:
    """这句是不是在跟她寒暄。拿不准就算闲聊：不预查，她真要查还能自己用搜索工具。"""
    if _SUBJECT.search(part) or _FACT.search(part):
        return False
    return bool(_MOMENT.search(part)) and (bool(_HERSELF.search(part)) or not _DAILY.sub("", part))


def _minimum(part):
    """非点名查询优先找有实际主题的时效和事实问题。"""
    if (not part or chitchat(part) or _NO_SUBJECT.fullmatch(part.rstrip("?？"))
            or re.search(r"^(?:我|你|咱们|我们|大家|咱俩|刚才你)|哈哈|笑死|天气真好|有空吗|吃了吗|^最近怎么样", part)):
        return 0
    if re.search(r"打团|开黑|有空|开会|聚餐|没来|去哪吃|吃夜宵|吃饭吗|约吗|查寝|查岗", part):
        return 0
    if _FACT.search(part) or (_FRESH.search(part) and (
        _QUESTION.search(part) or re.search(r"天气|新闻|热搜|最新|头条|价格|汇率|气温|股价|油价|金价|实时|快讯", part)
    )):
        return 2
    if _TOPIC.search(part):
        return 3
    return 4 if len(part.rstrip("?？")) >= 5 and _QUESTION.search(part) else 0


_ASK_LOOSE = re.compile(r"(?<![调检审抽考])查(?:一[下查]|下|查|询|证)|搜(?:一[下搜]|下|搜|索)|"
                        r"(?:联网|上网|网上)[^，。！？,.!?]{0,4}[查搜找看]")
# 有客观答案的问法。「那家店好吃吗」「这把怎么输的」不在内。
_KNOWLEDGE = re.compile(
    r"多(?:高|远|久|重|长|深|快|厚|宽|大)|几个?(?:小时|分钟|天|公里|米|年|月|度)|哪一?年|"
    r"在哪(?:里|儿)?(?:举办|举行|开|买|办|看)|"
    r"怎么(?:修|治|做|弄|办理|安装|设置|去|走|用|清洗?|拆|换|选|养|煮|炖|注册|申请|下载|解决|恢复|计算?|算)|"
    r"(?:吃|用|买)什么(?:药|牌子)|什么(?:原因|原理|症状|意思|区别|牌子|药)|为什么会|如何")

_FOLLOW = re.compile(
    r"(?:那|你|请|麻烦|帮我|给我|去|再|重新|联网|上网|网上|就|\s)*"
    r"(?:[搜查](?:[搜查索]|一[搜查])?(?:一下|下|一次|看)?|核实一下|给(?:个|我)?(?:出处|链接|来源)|出处|来源)"
    r"(?:呢|啊|吧|呀|嘛|[?!？！。，,\s])*")
_ACK = re.compile(r"(?:那没有|太贵了?|再猜猜?|你再猜猜?|也不是|不对|不是|猜错了?|真的吗|真的假的|确定吗|是吗|[，。？,!?！\s])+")


def asks(spoken) -> bool:
    """这句话明确要她去查、去搜。只用来数「叫她查却没查」，认得比预查宽。"""
    return bool(_ASK.search(spoken) or _ASK_LOOSE.search(spoken)) and not _OFFLINE.search(spoken)


def factual(spoken) -> bool:
    """时效、事实或有明确主题的问句。光凭长度和问号的不算。"""
    return (_minimum(spoken) in (2, 3) or needs_native(spoken, on_demand=True)
            or _minimum(spoken) == 4 and bool(_KNOWLEDGE.search(spoken)) and not re.search("[你我咱他她]", spoken))


def needs_native(spoken, *, on_demand=False):
    """按需模式下，普通问句不单凭长度和问号就挂上联网工具。"""
    if on_demand:
        if is_followup(spoken) or wants_links(spoken):
            return True
        # 时效主题不因“你看看、我想知道”而丢失。“今天吃什么”这类日常问句不按日期触发。
        timely = re.search(
            r"最新|实时|天气(?!真好|不错)|气温|降雨|下雨|台风|新闻|头条|快讯|热搜|汇率|油价|金价|"
            r"股价|行情|赛程|战绩|票价|票房|开盘|收盘|\b(?:weather|news|latest)\b", spoken, re.I)
        level = timely or (_minimum(spoken) in (2, 3) and (_FACT.search(spoken) or _TOPIC.search(spoken)))
    else:
        level = _minimum(spoken)
    return bool(level or _ASK.search(spoken) or (not on_demand and _LINK.search(spoken)) or re.search(
        r"https?://|www\.|网页|联网|上网|网上|搜索|查[一查下询证]|搜[一搜下图]|学术|论文|找找|谁赢|比分|"
        r"打开.{0,10}网站|(?:找|求|看|发).{0,18}(?:图|照片|壁纸|视频|资料|文献)|航班|机票|\b(?:browse|google|search|url|website)\b", spoken, re.I))


def private_text(text):
    return bool(_LOCAL.search(text) or web_results.sensitive(text)
                or _PRIVATE.search(_PUBLIC_NUMBER.sub("", text))
                or any("?" in url or "#" in url or not web_results.public_url(url)
                       for url in re.findall(r"https?://\S+", text, re.I)))


def spoken_text(raw):
    return re.sub(r"〔回「.*?」〕|\[CQ:(?:at|reply),[^]]*\]", "", raw, flags=re.S).strip()


_NO_PICTURE_SEARCH = re.compile(r"(?:别|不用|不必|不要|无需|不要再)(?:去|用|上网|网上|联网|再|帮我){0,4}(?:查|搜|联网|找出处)")


_NO_LINKS = re.compile(
    r"(?:不要|别|不用|无需|不必|不需要|省略|勿|不想看|(?<!能)不)(?:再|给我|给|要|发|贴|写|带|附|附上|出示|提供|显示|列出|说明|标明|标|加|讲|说|上|任何|网站|原文|\s){0,9}"
    r"(?:链接|出处|来源|网址|引用|参考资料|网页地址)"
    r"|(?:链接|出处|来源|网址|引用|参考资料)(?:就)?(?:不用|不要|就免|省略|别|不必)|"
    r"(?:no|without) (?:links?|sources?|citations?)\b", re.I,
)
_WANT_LINKS = re.compile(
    r"出处|来源|参考资料|原文地址|(?:要|求|给|附|发|贴|带|放|查|搜|看|找|提供|有|需要|求个|分享).{0,12}(?:链接|网址|原帖|原文|官网|网站|地址)"
    r"|^(?:链接|网址|原帖|原文|官网|网站)(?:呢|在哪|是什么|发我|给我|[？?！! 。])*?$"
    r"|(?:链接|网址|原帖|官网)(?:呢|在哪|是什么|发我|给我)|哪里查的|哪儿查的|在哪搜的|\b(?:sources?|links?|citations?)\b", re.I,
)
_USAGE = re.compile(r"命中率|缓存命中|命中缓存|未命中|输入量|输入总量|上下文(?:长度|用量|开销|消耗|预算|[变涨飙])|(?<![a-z])tokens?(?![a-z])", re.I)
_MODEL_ONLY = re.compile(r"(?:(?:我用|我接|接|用|接的|我这边|现在用|是|不是|换成|这边用的|的|模型|[，, ]){0,6})"
                         r"(?:gpt[- ]?)?[56](?:\.\d+)?[- ]?(?:astra|sol|luna|terra)[。!！ ]*", re.I)


def wants_links(raw):
    text = spoken_text(raw)
    return bool(_WANT_LINKS.search(text) and not _NO_LINKS.search(text))


def local_usage(raw):
    """自己的消耗和缓存读数先就地解释，主动查价、查文档等仍然联网。"""
    text = spoken_text(raw)
    if _ASK.search(text) or re.search(
        r"联网|搜索|上网|查一下|官网|官方|文档|最新|闹钟|点歌|定时|提醒|发个图|画一张|今天|新闻|天气|实时|价格|计费标准|多少钱|报价|费率|单价|"
        r"收费标准|定价|哪家|[搜查]一?[搜查]|https?://|帮我(?:发|打开|执行|做|写|画)|提醒我", text
    ) or wants_links(text):
        return False
    if _MODEL_ONLY.fullmatch(text):
        return True
    if "命中率" in text and not re.search(r"缓存|tokens?|输入量|未命中|面板|上下文|白饭", text, re.I):
        return False
    return bool(_USAGE.search(text) and re.search(
        r"为什么|为啥|咋|怎么|怎么回事|升|降|暴|飙|[变涨跌]|多了|少了|消耗|花了|用量|读数|没命中|未命中|"
        r"面板|截图|这[张轮次条个]|我[的这]|你[的这]|算进|算入|包含|统计|对不对|正不正常", text
    ))


def model_correction(raw):
    return bool(_MODEL_ONLY.fullmatch(spoken_text(raw)))


def image_results(raw):
    return bool(re.search(r"(?:[找搜求]|发我|给我|想看|来[一张几])[^。，！？\n]{0,12}(?:照片|图片|壁纸|海报|张图|图集)|搜图", spoken_text(raw)))


def image_detail(raw, visual):
    # 读小字、细节及需要精准坐标时沿用原自动档，不压缩。
    if re.search(r"文字|小字|字样|字迹|写的|写了|上面的字|读|小票|明细|报表|截图|翻译|抄|识别码|号码|水印|型号|高清|细节|仔细|放大|坐标|像素|原画|OCR", raw, re.I):
        return None
    # 查图的首轮和核对已看过原图，最后聊天只需看整体。普通问图仍用高精度。
    return "low" if visual else "high"


def is_followup(text):
    return bool(_FOLLOW.fullmatch(text))


def picture_request(raw):
    text = spoken_text(raw)
    if not text or _WRITE.search(text) or _OFFLINE.search(text) or private_text(text):
        return False
    if is_followup(text):
        return True
    if _NO_PICTURE_SEARCH.search(text):
        return False
    # 只有调用方确认带图时才走这里。纯闲聊和普通读图不增加独立检索。
    if re.search(r"以图搜图|搜图|找原图|求原图|查出处|求出处|找出处|"
                 r"(?:这张图|这图|这个图|截图|这张照片|表情包|原图).{0,8}(?:出处|来源|哪来|哪里来|哪部|哪一集)|"
                 r"(?:图里|图中|图上|照片里|照片中|这位|这个人|这人|这个是|这是|这图|这张|他是|她是).{0,6}(?:谁|哪位)", text):
        return True
    if "谁" in text and re.fullmatch(r"[你请帮我看下一知道认得这他她是位个人哪谁啊呢吗呀吧，,。？！!?\s]{1,32}", text):
        return True
    visual = re.search(r"这[张幅个组]?图|图中|图里|图上|照片|截图|原图|这人|表情包|出处|来源|他是谁|她是谁|这是谁|这是什么|这个|这是啥|哪个|哪部|什么牌子|图的|图是哪", text)
    return bool(visual and (_ASK.search(text) or re.search(r"搜图|查一下|搜一下|找找|查查|搜搜|联网查|查出处|找出处|求出处|查来源", text)))


def decide(raw, level, *, has_image=False):
    text = spoken_text(raw)
    if _OFFLINE.search(_NOT_A_NO.sub("", text)) or (has_image and _NO_PICTURE_SEARCH.search(text)):
        return Decision(blocked=True, reason="用户要求本轮不联网")
    strength = _LEVELS.get(level, 0)
    # 引号里带着「查」「搜」的是别人的话、例句，整段不算数；引号里只是个名字的（搜一下“原神”）照常
    def said(m):
        # 紧跟在「搜一下」「查查」后面的引号里是要查的名字（搜一下“查理九世”），不是别人的话
        asked = re.search(r"(?:搜|查|检索|核实|求证|找)(?:一下子|一?下|查|搜|找|看)*\s*$", text[:m.start()])
        return m[0] if asked or not _ASK.search(m[0][1:-1]) else "　"
    text = _SAID.sub(said, text).strip()
    explicit = _ASK.search(text)
    writing = _WRITE.search(text) or (None if explicit else _HOW_SAY.search(text))
    if not strength or not text:
        return Decision()
    # “先查资料，总结一下这几条”可以查；翻译、创作中的搜索示例不触发预查。
    if writing and not (explicit and re.search("[，,。；;]", text[explicit.end():writing.start()])):
        return Decision()
    topic = ""
    if explicit:
        parts = re.split(r"[。！!；;\n，,]|(?<=[？?])", text[explicit.end():].strip(), 2)
        topic = parts[0]
        if len(parts) > 1 and topic and _AND_THEN.search(parts[1].strip()) and not _ASK.search(parts[1]):
            topic = f"{topic} {parts[1].strip()}"
        # “北京明天的天气，帮我查一下”只看同一句里紧挨着请求的事实主题。
        if not topic:
            before = re.split(r"[。！？!?；;\n，,]", text[:explicit.start()].rstrip("，, "))[-1].strip()
            if _minimum(before):
                topic = before
    else:
        # 合并的多条消息只取自己触发检索的一句。单独一句“真的假的”不借用前文。
        for part in reversed(re.split(r"[。！!；;\n，,]|(?<=[？?])", text)):
            part = re.sub(r"^(?:你觉得|你知道|帮我看看|我想知道)\s*", "", part.strip())
            # “这张图是什么”应先让模型看图，不把指代图片的句子当成检索关键词。
            if has_image and re.search(r"这张|图中|图里|图上|截图|照片里|表情包|^这(?:个|是|啥|图|什么)", part):
                continue
            if 0 < _minimum(part) <= strength:
                topic = part
                break
        if not topic:
            return Decision()
    if has_image and explicit and re.match(r"^(?:这[张幅组]|截图|照片[中里上]|图[里中上]|这个图|这图)", topic):
        # 先让模型从图中确定主题；仍保留原生搜索，显式指定的文本主题可照常预查。
        return Decision()
    if private_text(topic):
        return Decision(private=True, reason="不向网页工具提交私密或本地内容")
    topic = " ".join(topic.strip(" \t:：，,。?？!！").split())
    if len(topic) > 96:
        return Decision(reason="请用更简短的关键词搜索")
    topic = re.sub(r"\s*(?:请|并|顺便|再|给我|给|附上|附|带上|要|提供|发我)+(?:原文|出处|来源|参考)?(?:链接|出处|来源|参考资料)$", "", topic)
    if len(topic) < 2 or _NO_SUBJECT.fullmatch(topic):
        return Decision(reason="缺少简短明确的公开检索主题")
    return Decision(topic, links=wants_links(text), refresh=bool(_REFRESH.search(text)))


def continue_topic(cache, event, req, sid, text, level, decision):
    """不扫描群聊。仅在明确复查、索要出处时复用五分钟内成功查过的公开主题。"""
    uid = event.get_sender_id()
    account = event.get_self_id()
    origin = event.unified_msg_origin
    if not (uid and account and origin):
        return decision, None, False
    cid = getattr(getattr(req, "conversation", None), "cid", None)
    active = level != "关闭" and not decision.blocked and not decision.private
    text = spoken_text(text) if active else ""
    follow = bool(_FOLLOW.fullmatch(text))
    ack = bool(_ACK.fullmatch(text))
    previous, slot = cache.begin_turn((account, origin, sid, cid, uid), decision.query or follow or ack)
    if follow:
        if previous and previous.query:
            return Decision(previous.query, links=wants_links(text), refresh=True), slot, True
        return Decision(reason="请先问清要查哪个公开主题"), None, False
    if previous and previous.query and previous.replies < 2 and ack:
        slot.expires, slot.query, slot.replies = previous.expires, previous.query, previous.replies + 1
        return Decision(), None, True
    return decision, slot, False


async def lookup(brain, event, req, decision, cache, sid, *, keep_tools=False, hold=False):
    """拿掉本轮的二次搜索入口。只有授权通过才能读取缓存或交给宿主执行。

    hold 为真时不摘工具声明，只把网页工具换成调不动的替身，同一会话的工具列表保持不变。
    """
    from . import web_host

    info = dict(status="skipped", count=0, reason="", backend="", called=False, tokens=0, held=False)
    event.set_extra("bf_search", info)
    query = decision.query
    if not query:
        if not keep_tools:
            info["held"] = web_host.release(req, hold)
        if decision.blocked:
            info.update(status="blocked", reason=decision.reason)
        elif decision.private or decision.reason:
            info.update(status="private" if decision.private else "skipped", reason=decision.reason)
        return ()
    try:
        try:
            target, reason = web_host.resolve(brain.context, event, req)
        finally:
            info["held"] = web_host.release(req, hold)
        if not target:
            info.update(status="unavailable", reason=reason)
            return ()
        info["backend"] = target.name

        async def fetch():
            info["called"] = True
            return web_results.extract(await web_host.execute(target, brain.context, event, query))

        async with asyncio.timeout(10):
            await web_host.authorize(target, brain.context, event, query)
            cid = getattr(getattr(req, "conversation", None), "cid", None)
            rows, hit = await brain.web_cache.get_or_fetch(
                query, fetch, account=event.get_self_id(), session=(event.unified_msg_origin, sid, cid),
                backend=target.backend, day=day_str(time.time(), brain.tz_hours),
                locale=target.locale, filters=target.filters, enabled=cache, refresh=decision.refresh,
            )
            if hit:
                web_host.validate(target, brain.context, event)
        if rows:
            info["status"] = "hit" if hit else "ok"
            return rows
        info.update(status="empty", reason="没有找到可核实的网页资料")
    except web_host.Denied as exc:
        info.update(status="blocked", reason=str(exc))
    except TimeoutError:
        info.update(status="failed", reason="搜索超时")
    except Exception:
        # 第三方错误有时包含请求地址或密钥。只给当前回合一个明确的失败状态。
        info.update(status="failed", reason="网页搜索服务未能完成检索")
    return ()
