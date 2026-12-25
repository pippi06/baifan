"""不带斜杠的「抽卡 手气太差了」是在聊天，不是命令。宿主只看开头那个词，这里再看一眼后面跟的是什么。

宿主会先剥掉唤醒前缀，所以私聊里、群里 @ 她时，带不带斜杠到插件手里是一样的。写了斜杠的一律照旧当命令。
只有表里这些命令、后面跟的又明显不是它的参数时才当聊天；拿不准的照旧。
"""

from __future__ import annotations

import re

from .util import normalize_numerals

_MARKS = " \t\r\n，,。.！!？?~～…、；;：:"
_AT = re.compile(r"@[^@]*?\([0-9]{5,}\)")  # 宿主把 @某人 写成「@昵称(QQ号)」放进正文
_DAYS = re.compile(r"(?:最近|近)?\s*[0-9]{1,4}\s*(?:天|日)?")
_SOME = re.compile(r"(?:^|\s)#?[0-9]+(?=$|[\s,，、])|全部|所有|上一张|(?:^|\s)[0-9A-Za-z_-]{16,}")
_NUMBER = re.compile(r"[0-9]{1,3}")
_PULL = re.compile(r"(?:再?来)?(?:[0-9]{1,4}|一|十|百)?\s*(?:单抽|连抽?|发|抽|次|十连抽?)?")
_GO = re.compile(r"(?:一下|下|看看|一个|来?一次|再来一次|来一个|谢谢|走起|冲+|启动|打卡|来了|来咯|啦|咯|喽)")  # 「签到 一下」是真要签到
_CHINESE = re.compile(r"[\u3400-\u9fff]+")
_PARTICLE = re.compile(r"[吗呢吧啊呀嘛么啦呗哈了难玩你我他她它]|^好|^(?:一下|猜看|看看|不到|不出|不着|不对|到了?|对|错|中|不中|玩|来不来)$")
_HOLLOW = re.compile(r"^(?:[了啦吗呢嘛呀哦](?=$|[吗呢啊吧没哈呀嘛哦\s，。！？!?])|没$|没有$|不了$|不住$|没啊$)")  # 「画 了吗」「记住 了」
_DRAW = re.compile(r"^(?:得(?:真|好|太|很|不|怎么|咋|像|挺|有点|可以|一般|漂亮|丑|如何)|的(?:什么|啥|真|好|太|很|不|是|怎么)|完了|好了|过(?=$|[了吗没啊呢])|不出来|不了|错了|歪了"
                   r"|(?:什么|啥)(?!都)|(?:多少|几)张?[了吗啊呢呀]*$|怎么(?=$|[样这那还不了没又画回]))")
_UNITS = {"": 1, "分": 1, "分钟": 1, "min": 1, "m": 1, "小时": 60, "个小时": 60, "h": 60, "天": 1440}
_WORDED = {"半小时": 30, "半个小时": 30, "一小时": 60, "一个小时": 60, "两小时": 120, "两个小时": 120,
           "一会儿": 30, "一会": 30, "一下": 30, "一天": 1440, "今天": 1440}


def minutes(text: str) -> int | None:
    """「30」「10分钟」「半小时」是多少分钟，看不懂返回 None。"""
    s = normalize_numerals(str(text or "").strip(_MARKS).lower().replace(" ", ""))
    if s in _WORDED:
        return _WORDED[s]
    m = re.fullmatch(r"([0-9]{1,6})(分钟|分|min|m|小时|个小时|h|天|)", s)
    return int(m[1]) * _UNITS[m[2]] if m else None


def ids(text: str) -> list[int] | None:
    """「#3」「3 5」「3，5」里的编号，去重保序。混了别的字返回 None：删东西不能靠猜。"""
    words = re.split(r"[\s,，、]+", _AT.sub(" ", str(text or "")).strip(_MARKS))
    found: list[int] = []
    for word in filter(None, words):
        m = re.fullmatch(r"[#＃]?([0-9]{1,18})", word)
        if not m:
            return None
        if int(m[1]) not in found:
            found.append(int(m[1]))
    return found


def _only(*words):
    return lambda s: s in words


def _free(s):
    return not _HOLLOW.search(s)


def _short(s):
    return len(s.split()) == 1 and len(s) <= 8 and not _PARTICLE.search(s)


def _guess(s):
    return bool(_NUMBER.fullmatch(s) or _CHINESE.fullmatch(s) and len(s) <= 3 and not _PARTICLE.search(s))


def _none(s):
    return False


def _go(takes):
    return lambda s: bool(_GO.fullmatch(s)) or takes(s)


_TAKES = {
    **dict.fromkeys(("签到", "积分", "称号", "抽签", "图鉴", "抽卡榜", "欧皇榜"), _go(_none)),
    **dict.fromkeys(("结束游戏", "娱乐", "娱乐帮助", "存语录", "上墙", "表情库", "张嘴", "生活", "主动名单", "白饭状态",
                     "白饭诊断", "分流", "模型分流", "私聊名单", "群名单", "缓存", "缓存状态", "画图", "画图帮助",
                     "画图额度", "画图测试", "发图测试", "说说预览", "删说说", "空间状态", "空间", "空间帮助"), _none),
    **dict.fromkeys(("抽卡", "十连"), _go(lambda s: bool(_PULL.fullmatch(s)))),
    **dict.fromkeys(("水群榜", "发言榜"), _go(_only("今日", "今天", "昨日", "昨天", "本周", "周榜", "本月", "月榜", "这个月",
                                             "一周", "7天", "七天", "近七天", "近7天"))),
    "猜": _guess,
    "猜词": _go(_guess),
    "猜数字": _go(lambda s: bool(_NUMBER.fullmatch(s))),
    "接龙": lambda s: bool(_CHINESE.fullmatch(s)) and (
        2 <= len(s) <= 4 and not _PARTICLE.search(s) or len(s) == 4 and not re.search(r"怎么|什么|[吗呢啊吧呀了]$", s)),
    "解签": _go(lambda s: s.upper() == "AI"),
    **dict.fromkeys(("语录", "黑历史", "收表情"), _short),
    **dict.fromkeys(("忘记", "来源", "删语录"), lambda s: bool(ids(s))),
    "改记忆": lambda s: bool(re.match(r"[#＃]?[0-9]+(?:\s|$)", s)),
    **dict.fromkeys(("记忆", "表情待审", "取消画图"), lambda s: s.isdigit()),
    "账单": lambda s: bool(_DAYS.fullmatch(s)),
    "闭嘴": lambda s: minutes(s) is not None,  # 「闭嘴 吧你」按聊天回
    "日程": _only("重排"),
    "做梦": _only("现在", "马上", "now"),
    "整理记忆": _only("积压", "补"),
    "官方联网": _only("开", "关"),
    "设形象": _only("清除", "上一张", "上张", "刚才那张"),
    "画图记录": lambda s: s.startswith(("补发", "确认补发")),
    **dict.fromkeys(("主动开", "主动关", "主动找", "私聊开", "私聊关", "群开", "群关", "表情通过", "表情删除"),
                    lambda s: bool(_SOME.search(s))),
    **dict.fromkeys(("记住", "改图", "点歌", "向量", "发说说"), _free),
    "画": lambda s: _free(s) and not _DRAW.search(s),
}  # fmt: skip


def _slashed(event, text: str) -> bool:
    """对方真打了斜杠（或别的符号前缀）。唤醒前缀设成名字时，「白饭 抽卡 …」仍是在跟她说话。"""
    prefix = event.get_extra("_consumed_wake_prefix")
    if prefix is None:
        # 旧宿主不留记号，看原文是不是比现在多出开头一截
        raw = str(getattr(getattr(event, "message_obj", None), "message_str", "") or "").strip()
        prefix = raw[:-len(text)] if text and raw != text and raw.endswith(text) else ""
    prefix = str(prefix).strip()
    return text.startswith("/") or bool(prefix) and not re.search(r"\w", prefix)


def talking(event, text: str) -> bool:
    """宿主当成了命令，其实是在聊天。撞上别的插件的同名命令时不管，照旧。"""
    try:
        text = str(text or "").strip()
        head, _, rest = re.sub(r"\s+", " ", text).partition(" ")
        takes = _TAKES.get(head)
        if takes is None or _slashed(event, text):
            return False
        rest = _AT.sub(" ", rest).strip(_MARKS)
        if not re.search(r"\w", rest) or takes(rest):
            return False
        parsed = event.get_extra("handlers_parsed_params") or {}
        return all("astrbot_plugin_baifan" in str(name) for name in parsed)
    except Exception:
        return False
