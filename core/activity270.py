"""连续生活的本地活动选择。只读日程与当前人格的经历，不读取消息，不推进状态。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from hashlib import blake2s
import re

from . import life, myself


# busy=False 只表示能看手机。看店、通勤、看电影等已有安排不能被替换。
_OCCUPIED = re.compile(
    r"睡|补觉|午休|打盹|小憩|起床|闭目|忙|赶|约|聚会|会面|等人|见面|接人|待命|排队"
    r"|上班|加班|工作(?!室)|值班|值守|看店|收银|理货|营业|盘点|开会|会议|办公|接待|出差"
    r"|上课|学习|作业|复习|考试|培训|就医|看病|通勤|路上|出门|乘车|坐车|开车"
    r"|吃饭|用餐|早餐|午餐|晚餐|做饭|家务|打扫|洗澡|追剧|电影|直播|打游戏|聚餐|陪同|没有空|没空|不得|禁止"
)
_FREE = re.compile(
    r"(?:早晨|上午|中午|午后|下午|傍晚|晚上|晚间)?(?:的)?"
    r"(?:空闲|空余|空白|空[档挡]|留白|闲暇|自由|自由支配|自由安排|自由活动|自由休闲|休闲|休息"
    r"|休闲放松|放松|歇着|歇会儿?|歇一会儿?|歇脚|闲着|闲下来|发呆|放空|无事|没事|随便待着)"
    r"(?:时间|时段|时光|一会儿?|一下|中)?(?:[，、或]?(?:可|可以)?(?:自由安排|自由活动|自行安排|放松|休息|发呆))?"
)
# 只输出固定类别。具体店名、住址和人物不从小世界或日程复制到公开经历。
_PLACES = {
    "书店": ("书店", "书屋", "书铺"),
    "阳台": ("阳台", "露台"),
    "花园": ("花园", "小院", "庭院"),
    "家中": ("家中", "家里", "在家", "出租屋", "住处", "宿舍", "公寓", "客厅", "卧室", "书房"),
    "图书馆": ("图书馆", "阅览室"),
    "咖啡店": ("咖啡店", "咖啡馆", "咖啡厅", "咖啡屋", "茶馆", "奶茶店"),
    "公园": ("公园", "绿地", "河畔", "湖边", "河边"),
    "工作室": ("工作室", "画室", "琴房"),
}
_ALIASES = {word: place for place, words in _PLACES.items() for word in words}
_ALIASES["家"] = "家中"
_PREFIX = re.compile(r"^(?:" + "|".join(sorted(_ALIASES, key=len, reverse=True)) + r"|店里|室内|户外)")


def _place(text):
    if text.strip() in _ALIASES:
        return _ALIASES[text.strip()]
    for name, aliases in _PLACES.items():
        if any(word in text for word in aliases):
            return name
    return ""


def _free(slot):
    if slot.get("locked") or (slot.get("busy") is not False and slot.get("busy") is not None):
        return False
    doing, status, place, detail = (slot.get(k) or "" for k in ("doing", "status", "place", "detail"))
    if not all(isinstance(x, str) for x in (doing, status, place, detail)):
        return False
    if life.is_sleep(slot) or any(_OCCUPIED.search(x) for x in (doing, status, detail)):
        return False
    # 只允许明确的留白或休闲。日程里的空洞、未知文本以及描述中顺带提到的“有空”都不算。
    text = doing.strip().removeprefix("在")
    if place and text.startswith(place):
        text = text[len(place):]
    for name in myself.places():
        if text.startswith(name):
            text = text[len(name):]
            break
    text = _PREFIX.sub("", text).strip()
    return bool(_FREE.fullmatch(re.sub(r"[\s（）()。]", "", text)))


def _minute(ctx):
    return ctx.dt.hour * 60 + ctx.dt.minute


def window(ctx):
    """找出实际覆盖此刻的自由时段，不把上一段的状态延长到空洞中。"""
    if (not getattr(ctx, "allowed", True) or type(ctx.pace) is not int or ctx.pace not in (1, 2, 4)
            or type(ctx.energy) not in (int, float) or not 16 <= ctx.energy <= 100
            or not isinstance(ctx.slots, list) or ctx.dt.date().isoformat() != ctx.day):
        return None
    minute = _minute(ctx)
    lower, upper, current = 0, 1440, None
    for index, slot in enumerate(ctx.slots):
        if not isinstance(slot, dict):
            return None
        start, end = life.minutes(slot.get("start")), life.minutes(slot.get("end"))
        if not 0 <= start < end <= 1440:
            return None
        if end <= minute:
            lower = max(lower, end)
        elif start > minute:
            upper = min(upper, start)
        else:
            # 旧日程有重叠时，当前两段都不动。未来的锁定或新安排也要截断可用时间。
            if current is not None or not _free(slot):
                return None
            lower, upper = max(lower, start), min(upper, end)
            current = index
    if current is None:
        return None
    slot = ctx.slots[current]
    place = _place(slot.get("place") or slot["doing"])
    if not slot.get("place") and not place:
        place = _place(slot.get("status") or "")
    return dict(start=lower, end=upper, place=place, index=current)


def _budget(ctx, span):
    # 调度与日程同用本地分钟。精力不足时只做短事，哪怕余下整晚都有空。
    capacity = 60 if ctx.energy >= 55 else 25 if ctx.energy >= 30 else 10
    return min(capacity, span["end"] - _minute(ctx))


def fits(ctx, span, entry):
    """续做只需容纳本步剩余时间。手写具体地点必须与当前地点完全相符。"""
    if (not span or window(ctx) != span or entry.get("state") in ("已完成", "已取消")
            or entry.get("paused")):
        return False
    minutes = entry.get("remaining") or entry.get("minutes")
    if type(minutes) is not int or not 1 <= minutes <= _budget(ctx, span):
        return False
    place = entry.get("place", "")
    if not place:
        return True
    raw = ctx.slots[span["index"]].get("place") or ""
    return place == raw.strip() or (_ALIASES.get(place) == span["place"])


@dataclass(frozen=True)
class _Story:
    tag: str
    title: str
    places: tuple[str, ...]
    minutes: int
    steps: tuple[str, ...]
    reason: str
    interests: tuple[str, ...]


# 谁都可能做的小事，和职业、宠物无关。贴合人设的由排日程时现想，见 _own。
# 每一项的步骤都只描述这一步。物件用固定键区分，阅读正文、实际操作以及投递不在这里结算。
_STORIES = (
    _Story("once:mint", "给薄荷做个小水尺", ("阳台", "花园", "家中"), 10,
           ("检查干燥的盆土，给薄荷浇透一次水", "在木签上标出土面和盆底的高度", "把量湿度的木签挂在盆边"),
           "薄荷盆里表土干了，想做个小记号，免得总凭感觉浇水。", ("园艺", "花", "种植")),
    _Story("coaster", "画一对杯垫", ("咖啡店", "家中"), 12,
           ("拿杯底描出两个月亮", "一张添上星星，另一张画片小云"),
           "桌上两个杯印挨在一起，很像一对小月亮。", ("咖啡", "奶茶", "绘画")),
    _Story("shadow", "画一页树影速写", ("公园", "花园", "阳台"), 10,
           ("用几笔描出树影里藏着的形状",),
           "树影落在地上，边缘一直在动，想试试只画几笔。", ("摄影", "绘画", "速写", "自然")),
    _Story("tune", "练习四小节小调", ("家中", "工作室"), 15,
           ("给四小节小调打好节拍", "试两种尾音，把顺口的那个记在谱上"),
           "刚才随口哼的几个音连起来，像个开头。", ("音乐", "民谣", "摇滚", "吉他", "钢琴", "小提琴", "爵士")),
    _Story("shelf", "排一排书脊的颜色", ("图书馆", "书店"), 8,
           ("把相邻书脊的颜色画成一条色带",),
           "一排书脊从深蓝慢慢变浅，想把配色记下来。", ("书", "阅读", "设计", "绘画")),
    _Story("maze", "设计口袋迷宫", (), 12,
           ("从纸角画出两条岔路", "反着走一遍，补上藏在转角的出口"),
           "小方格纸还剩一角，刚好能放下一个迷宫。", ("游戏", "解谜", "桌游", "围棋", "象棋")),
    _Story("flip", "画一本翻页动画", (), 15,
           ("在纸边画几颗起跳的小豆子", "补上落地的一格，翻动纸角试试节奏"),
           "纸角翻起来很快，想看看几颗小豆子能不能跳起来。", ("电影", "动画", "插画", "绘画")),
    _Story("verse", "写一首三行小诗", (), 8,
           ("给手边一件小物写三行短诗",),
           "空白纸条只够写三行，想试试省掉多余的字。", ("诗", "文学", "阅读", "写作")),
    _Story("journal", "添一页拼贴手账", (), 10,
           ("挑两张不同纹理的纸片", "把纸片拼成一扇小窗，给窗外添点颜色"),
           "手账里空着一页，两片碎纸正好能派上用场。", ("手账", "手工", "旅行", "摄影")),
    _Story("shape", "随手画个小图案", (), 5,
           ("把随手画的三个圆连成一个小图案",),
           "想做件不用费神的小事，画完就歇一歇。", ("设计", "绘画")),
)


def _roll(*parts):
    """同一时段使用同一份抽签结果。重启、轮询、候选遍历顺序不影响它。"""
    return int.from_bytes(blake2s(str(parts).encode(), digest_size=8).digest(), "big")


def _world_has(ctx, pattern):
    return any(isinstance(line, str) and re.search(pattern, line) and not re.search(r"没有|不养|禁止|搬走", line)
               for line in ctx.world)


def _available(ctx, span, story):
    if story.places and span["place"] not in story.places:
        return False
    if story.tag == "once:mint" and span["place"] == "家中":
        return _world_has(ctx, r"阳台|薄荷|盆栽")
    return True


def _own(ctx):
    """今天排日程时，模型按人设和小世界想的几件空闲小事。没有就只用下面这些谁都能做的。"""
    return tuple(_Story("idea:" + blake2s(item["title"].encode(), digest_size=6).hexdigest(), item["title"], (),
                        item["minutes"], tuple(item["steps"]), "正好有空，想动手试试。", ())
                 for item in getattr(ctx, "ideas", ()))


def _history(history, today):
    """未结束、停办或刚做过的项目都不另开一份。普通题材隔天后逐渐恢复权重。"""
    gaps = {}
    for entry in history:
        tag = entry.get("tag")
        if not tag:
            continue
        if tag.startswith("once:") or entry.get("state") not in ("已完成", "已取消"):
            gap = 0
        else:
            stamp = entry.get("updated") or entry.get("created") or ""
            try:
                gap = (today - date.fromisoformat(stamp[:10])).days
            except (TypeError, ValueError):
                gap = 0
        gaps[tag] = min(gaps.get(tag, gap), gap)
    return gaps


def choose(ctx, span, history):
    """只提议一件新的虚拟活动。续作、目标、每日额度和推进交给调用方。"""
    if not span or window(ctx) != span:
        return None
    budget = _budget(ctx, span)
    seed = (ctx.day, span["start"], span["end"], span["place"])
    gaps = _history(history, ctx.dt.date())
    choices = []
    for story in (*_own(ctx), *_STORIES):
        gap = gaps.get(story.tag, 7)
        if (story.minutes > budget or gap < 2 or story.tag in getattr(ctx, "retired", ())
                or not _available(ctx, span, story)):
            continue
        interested = any(word in like for like in ctx.likes for word in story.interests)
        # 排日程时按人设想的那几件最贴合，优先
        weight = 16 if story.tag.startswith("idea:") else (6 if story.places else 2) + (12 if interested else 0)
        choices.append((story, interested, weight * min(7, gap)))
    if not choices:
        return None
    chance = {1: 55, 2: 78, 4: 92}[ctx.pace]
    if ctx.energy < 30:
        chance //= 2
    if _roll("start", seed) % 100 >= chance:
        return None
    draw = _roll("pick", seed) % sum(n for _, _, n in choices)
    for story, interested, weight in choices:
        if draw < weight:
            return dict(title=story.title, tag=story.tag, steps=list(story.steps), minutes=story.minutes,
                        place=span["place"] if story.places else "",
                        reason=story.reason + ("这也正合自己的兴趣。" if interested else ""))
        draw -= weight


def incident(ctx, entry):
    """同一天、同一经历、同一步最多有一个确定的变故。调用方控制开关和每日次数。"""
    done = entry["done"]
    if (not getattr(ctx, "surprises", True) or entry.get("state") != "进行中"
            or entry.get("paused") or not 0 <= done < len(entry["steps"])
            or _roll("incident", ctx.day, entry["id"], done) % 100 >= 14):
        return ""
    tag = entry.get("tag")
    if tag == "once:mint":
        return "盆边的托盘有点歪，先把花盆安顿好。"
    if tag == "tune":
        return "嗓子有点干，先喝口水缓一缓。"
    if tag == "shadow":
        return "树影移出了画面，得重新找个角度。"
    if tag in ("coaster", "maze", "journal", "flip", "shape", "verse", "shelf"):
        return "笔尖忽然不出墨了，先找支备用笔。"
    return "有点走神，先停下来歇一会儿。"
