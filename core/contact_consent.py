"""私聊授权与互动边界共用的明确拒收、恢复表达。"""
import re

from . import myself

HEARD = "heard"   # 停用记录的来源：她标了「别找」停下的，不是他亲口说的。认错了主人能在控制台恢复


def heard(stop) -> bool:
    return bool(stop) and stop.get("by") in (HEARD, "她听出来的")  # 后一种是 3.0.0 以前记下的

# ----------------------------------------------------------------------
# 明确说别主动找他 / 说可以了（本地规则，保守，只认明确的说法）
# ----------------------------------------------------------------------

_END = r"(?:了|啦|哈|啊|呀|嘛|哦|噢)?(?=[\s。！!~～…,，.、]|$)"
_STOP_RE = re.compile(
    r"(?:别|不要|不用|甭|不许|请勿|勿)(?:再|老|总|一直|没事)?主动(?:来)?(?:找我|联系我|私聊我|私信我|给我发(?:消息|信息|私信)?|发(?:消息|信息)给我)"
    + _END
    + r"|(?:别|不要|甭|不许|请勿)(?:再|老|总|一直|没事)?(?:给我发(?:消息|信息|私信)|发(?:消息|信息)给我|私聊我|私信我|骚扰我|联系我)"
    + _END
    # 单说「别打扰我」多半是这会儿忙，带上「再、老、总、一直、没事」才算
    + r"|(?:别|不要|甭)(?:再|老|总|一直|没事)打扰我" + _END
    + r"|不(?:想|希望|需要)你(?:再)?主动(?:找我|联系我|私聊我|给我发)")
# 只是这会儿、这几天不方便（「在开会别给我发消息」「先别找我」）不算明确拒绝
_FOR_NOW = re.compile(r"现在|这会|正在|在忙|开会|上课|上班|睡觉|睡了|要睡|(?<![从打])(?:今天|明天)(?!起|开始)|今晚|一会"
                      r"|待会|等会|等下|这几天|先别")
# 恢复授权须整句明确，不能从否定、转述、附条件的话中截出一个“可以”。
_ALLOW_RE = re.compile(
    r"(?:(?:好啦|好了|好吧|没事了|没关系了|没事|好|嗯)[，,、。!！ ]*)?"
    r"(?:以后|现在|今后|从今天起|从现在起)?(?:你)?(?:以后|现在|今后)?"
    r"(?:可以|欢迎|尽管|随时)(?:你)?(?:再|多|随时)?(?:主动)?(?:来)?"
    r"(?:找我|联系我|私聊我|私信我|给我发(?:消息|信息|私信)?)(?:了|啦|哈|啊|呀|哦|吧)?[。！!~～… .]*")
# 下面两组只在她主动找过他之后的私聊里才算拒绝（refusal）。停了要他说「可以找我」才恢复，所以只认整句就是拒绝的：
# 后面还跟着别的事（「不用找我了，我找到钥匙了」）、转述、让翻译的一律不算。
_END2 = r"(?:了|啦|吗|哈|啊|呀|嘛|哦|噢|吧|好吗|行吗|好不好|行不行|可以吗)*"
_NO = r"(?:别|不要|不用|不必|甭|不许|请勿|勿|不需要你|不用你|不想你)"
_OFTEN = r"(?:再|老是?|总是?|一直|没事|天天|每天|整天|成天|动不动就?)"
_NOUN = r"(?:消息|信息|私信|私聊|早安|晚安|早晚安|问候)"
_GIVE = rf"(?:(?:给我|跟我)[发说]{_NOUN}|发(?:消息|信息|私信)给我)"
_FIND = r"(?:找我(?:聊天|说话)?|私聊我?|私信我?|联系我?|骚扰我?|打扰我)"
_PRE = (r"(?:(?:哎呀?|唉|喂|那个|拜托|求你|求求你|麻烦|真的|说真的|白饭|你|请|算了|行了|好了|够了|能不能|能|可以|有事再?找我|没事(?:就|的话)?"
        r"|你?(?:好|真|太)?烦(?:死)?(?:了|啊)?|烦不烦啊?|我?不想聊了?)[，,。.！!~～…?？ ]*)*")
_POST = (r"(?:[，,。.！!~～…?？ ]*(?:真的|谢谢你?|拜托|求你了?|(?:你?(?:好|很|真|太))?烦(?:死)?(?:了|人)?|打扰到我了|我?不想聊了?|没兴趣|不需要"
         r"|再见|(?:不然|再发)?我?就?拉黑你?了?|知道吗|听到没|懂吗))*[。！!~～…,，.、?？ ]*")
# 冲着「她来找他」这件事说的：找过他就算
_LATER_RE = re.compile(_PRE + rf"(?:{_NO}(?:来|又|你)?{_OFTEN}(?:来|又|主动)*(?:{_FIND}|烦我|{_GIVE})"
                       rf"|(?:以后|今后)(?:都|就|请|你)*{_NO}(?:来|再)*(?:{_FIND}|烦我|{_GIVE})"
                       rf"|(?:别|不要|甭|不许|请勿)(?:来|你|主动)*(?:找我(?:聊天|说话)?|联系我?|私聊我?|私信我?)[了啦]"
                       rf"|{_NO}(?:再)?主动(?:来)?(?:找我|说话|私聊我?|私信我?|联系我?|发(?:消息|信息))"
                       rf"|{_NO}发?(?:早安|晚安)+[了啦]"
                       rf"|{_NO}(?:来)?(?:{_GIVE}[了啦]|给我发(?:早安|晚安|早晚安))"
                       r"|我?不想(?:再)?(?:收到|看到)你(?:的|发的|给我发的)?(?:消息|信息|私信|早安|晚安|问候))" + _END2 + _POST)
# 不带对象、也可能是说眼前这件事的：只有直接回她主动发来的那一条才算
_REPLY_RE = re.compile(_PRE + rf"(?:{_NO}(?:来|再)*(?:找我|联系我|烦我|打扰我|打扰|烦人|发(?:消息|信息)?|给我发|早安|晚安|问候我?)"
                       rf"|(?:以后|今后){_NO}再?发|退订|TD)" + _END2 + _POST, re.I)
_JOKE = re.compile(r"哈哈|嘿嘿|嘻嘻|笑死|开玩笑|逗你|😂|🤣|😄|😆|doge")
_BUSY = re.compile(r"忙|困|累|我在|还在|在[吃写看做洗开打干上]|先|等我|考试|复习|作业")
_QUOTED = re.compile(r"[\"“”「」『』‘’]")
_NOT_ME = re.compile(r"(?:没说|不是说|谁说|又没说|他说|她说|别人说)\S{0,2}$")


# 带着期限的「别找我」：「今晚别给我发消息」「这俩月别主动找我」。到点自己解除，不用他再说一遍「可以了」。
# 认得很窄：得明说别找、紧挨着明说一段时间。「以后」「从今天起」这种是长期的，不归这里管，照 consent 算。
_PAUSE_RE = re.compile(r"(?:先)?(?:别|不要|甭|不许|请勿|勿)(?:再|老|总|一直|没事|来|主动)*"
                       r"(?:找我|联系我|私聊我|私信我|给我发(?:消息|信息|私信)?|发(?:消息|信息)给我|打扰我|烦我|吵我)"
                       r"(?=了|啦|吧|哈|啊|呀|嘛|哦|噢|嗷|好吗|行吗|好不|谢谢|聊天|说话|玩|$|[\s，,。！!~～…、?？])")
_FOREVER = re.compile(r"以后|今后|往后|再也|永远|一直|每天|每晚|每次|天天|从.{0,6}(?:起|开始)|(?:今天|明天|今晚|现在|这周|下周|这个月)(?:起|开始|之后|以后)")
_RELAYED = re.compile(r"说|叫他|叫她|让他|让她|告诉|转告|问他|问她")
_UNDONE = re.compile(r"可以(?:再|来|主动)?(?:找|联系|发|私聊)|气话|开玩笑|逗你|不是真的")
_LATER = re.compile(r"明天|后天|之后|以后|到时|过几天|下周|改天|再")   # 「明天可以找我」说的是以后，不是在反悔
_DIGIT = {"一": 1, "两": 2, "俩": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
# 时间和「别找我」之间可以隔着这些话：今晚千万别找我、今天很忙别找我
_GAP = r"(?:都|就|先|也|请|你|我|暂时|千万|真的|可|求你|麻烦你?|拜托|一定|很忙|有点忙|比较忙|有事|有点事|[，, ])*$"
_SPAN = re.compile(r"(?:这|未来|接下来|最近)?(\d{1,3}|半|几|[一两俩二三四五六七八九十]{1,3})个?(小时|钟头|天|周|星期|礼拜|月|年)(?:里|内|之内|以内)?" + _GAP)
_HOURS = {"小时": 1, "钟头": 1, "天": 24, "周": 168, "星期": 168, "礼拜": 168, "月": 720, "年": 8760}
_BUSY = re.compile(r"在开会|开会呢|正在开会|开会中|在上课|上课呢|在上班|上班呢|在忙|忙着|要睡了|睡了|睡觉了|先睡|在考试|考试呢|在加班|加班呢")


def _count(raw: str) -> float:
    if raw.isdigit():
        return float(raw)
    if raw in ("半", "几"):
        return 0.5 if raw == "半" else 3.0
    tens, _, ones = raw.partition("十") if "十" in raw else ("", "", raw)
    if "十" in raw:
        return (_DIGIT.get(tens, 1) if tens else 1) * 10 + (_DIGIT.get(ones, 0) if ones else 0)
    return float(_DIGIT.get(raw, 0))


def pause(text: str, now: float, tz_hours: float = 8) -> float:
    """这句话是不是在说「这段时间别找我」。是就返回到什么时候为止（时间戳），不是返回 0。"""
    from datetime import datetime, timedelta, timezone
    text = myself.own(str(text or "").strip())
    if not text or len(text) > 60 or _QUOTED.search(text) or _JOKE.search(text) or _FOREVER.search(text):
        return 0.0
    parts = re.split(r"[，,。！!？?；;\n~～…]", text)
    if any(_UNDONE.search(c) and not _LATER.search(c) for c in parts):
        return 0.0
    m = _PAUSE_RE.search(text)
    if not m:
        return 0.0
    before = re.split(r"[，,。！!？?；;\n~～…]", text[:m.start()])
    lead, earlier = before[-1], before[-2] if len(before) > 1 else ""
    if _RELAYED.search(lead) or _NOT_ME.search(text[:m.start()]):
        return 0.0
    # 时间说在「别找我」前面：同一个半句里，或者单独说在前一个半句（今天我有事，别找我）
    scope = lead if lead.strip("先 ") else earlier + "，"
    after = text[m.end():]
    zone = timezone(timedelta(hours=tz_hours))
    here = datetime.fromtimestamp(now, zone)
    tomorrow = (here + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    # 后半夜（五点前）说「今晚别找我」「我睡了」，指的是天亮之前
    dawn = here.replace(hour=8, minute=0, second=0, microsecond=0) if here.hour < 5 else tomorrow
    if span := _SPAN.search(scope):
        hours = _count(span[1]) * _HOURS[span[2]]
        return now + min(hours, 366 * 24) * 3600 if hours > 0 else 0.0
    if re.search(r"(?:这(?:个)?月|本月)" + _GAP, scope):
        return now + 30 * 86400
    if re.search(r"(?:这(?:个)?(?:周|星期|礼拜)|本周)" + _GAP, scope):
        return (tomorrow + timedelta(days=6 - here.weekday())).timestamp()
    if re.search(r"(?:这几天|这两天|这阵子|最近)" + _GAP, scope):
        return now + 3 * 86400
    if re.search(r"明天" + _GAP, scope):
        return (tomorrow + timedelta(days=1)).timestamp()
    if re.search(r"今天" + _GAP, scope):
        return tomorrow.timestamp()
    if re.search(r"(?:今晚|今夜|今天晚上|明早之前)" + _GAP, scope):
        return dawn.timestamp()
    # 下面两种只看这会儿：「别再…了」「别主动…了」是长期的说法，前后碰巧带了「上班」「睡了」不算
    if re.search(r"再|主动", m[0]):
        return 0.0
    if re.search(r"要睡了|睡了|睡觉了|先睡", lead + earlier + after) and not re.search(r"睡了一|睡了[很好]", text):
        return dawn.timestamp()
    # 「我在开会别打扰我」「别找我，我在开会」「先别找我」：这会儿不方便，歇三个小时
    if m[0].startswith("先") or _BUSY.search(lead + earlier + after) or re.search(r"(?:这会|一会|待会|等会|等下)" + _GAP, scope):
        return now + 3 * 3600
    return 0.0


def consent(text: str) -> str:
    """'stop'：他明确说别主动找他；'allow'：明确说可以了；其余空串。太长的话（多半在转述）不认。"""
    text = myself.own(str(text or "").strip())
    if not text or len(text) > 60:
        return ""
    m = _STOP_RE.search(text)
    if m and not _NOT_ME.search(text[:m.start()]) and not _FOR_NOW.search(text):
        return "stop"
    if _ALLOW_RE.fullmatch(re.sub(r"^白饭[，, ]*", "", text)):
        return "allow"
    return ""


def refusal(text: str) -> str:
    """consent 认不出、要看她有没有主动找过他才能定的拒绝。'later'：找过他就算；'reply'：只有直接回她那条才算。"""
    said = str(text or "").strip()
    text = myself.own(said)
    if not text or len(text) > 60 or consent(said) or _FOR_NOW.search(text):
        return ""
    if _JOKE.search(text) or _QUOTED.search(text):
        return ""
    for kind, rule in (("later", _LATER_RE), ("reply", _REPLY_RE)):
        if rule.fullmatch(text):
            return "" if kind == "reply" and _BUSY.search(text) else kind
    return ""
