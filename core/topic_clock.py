"""未完话题使用的本地时间解释、跟进节奏与显示。无消息发送逻辑。"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import lunar
from .util import in_window, normalize_numerals, tz


# ----------------------------------------------------------------------
# 时间：原话的说法 → 绝对时间 → 最早跟进时间
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class When:
    at: float        # 事件时间。只知道哪天时取那天本地 0 点（存库时 due_at 恰为 0 点即「只知道日期」）
    timed: bool      # 说了几点或哪个时段
    fuzzy: bool      # 月底、过两天这类说不准的


_DAY_WORDS = (("大后天", 3), ("后天", 2), ("明天", 1), ("明早", 1), ("明晚", 1), ("明儿", 1), ("明日", 1),
              ("今天", 0), ("今晚", 0), ("今早", 0), ("今儿", 0), ("今日", 0), ("昨天", -1), ("昨晚", -1))
_FUZZY_DAYS = (("过两天", 2), ("过2天", 2), ("这两天", 1), ("这2天", 1), ("过几天", 3), ("这几天", 2),
               ("改天", 3), ("回头", 3))
_SLOTS = (("凌晨", 180), ("清早", 480), ("一早", 480), ("早上", 480), ("早晨", 480), ("今早", 480), ("明早", 480),
          ("上午", 600), ("中午", 720), ("下午", 900), ("傍晚", 1080), ("晚上", 1200), ("今晚", 1200),
          ("明晚", 1200), ("昨晚", 1200), ("夜里", 1380), ("半夜", 1380), ("深夜", 1380))
_PM = {"下午", "傍晚", "晚上", "今晚", "明晚", "昨晚", "夜里", "半夜", "深夜"}
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "末": 5,
            "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6}
_DATE_RE = re.compile(r"(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})[日号]?")
_PLUS_RE = re.compile(r"\+\s*(\d{1,3})|(\d{1,3})\s*天(?:以?后|之后)")
_WEEKS_RE = re.compile(r"(\d{1,2})\s*个?(?:周|星期|礼拜)(?:以?后|之后)")
_WEEK_RE = re.compile(r"(下下|下|这|本)?个?(?:周|星期|礼拜)([一二三四五六日天末1-7])")
_NEXT_WEEK_RE = re.compile(r"(下下|下)个?(?:周|星期|礼拜)")
_CLOCK_RE = re.compile(r"(\d{1,2})\s*(?:[:：]\s*(\d{2})|点\s*(半|一刻|三刻|\d{1,2}\s*分?)?)")
# 「25号」「下个月5号」。5号线、3号楼、2日游这类不是日子。
_DAY_RE = re.compile(r"(上上|上|下下|下|这|本)?个?(月)?(?<![\d.:：])(\d{1,2})[号日]"
                     r"(?![线楼店桌位选机码房门院厅馆车仓球员种床柜台窗口内游间常服鼠字])(左右|前后|之前|以前|前|之后|以后|后)?")
_LATE = {"晚上", "今晚", "明晚", "昨晚", "夜里", "半夜", "深夜"}
# 节日：说法 → 日历上的名字、是不是连着好几天（说不准哪天，等过了再问）
_FEASTS = tuple((re.compile(p), name, long) for p, name, long in (
    (r"除夕|大年三十|年三十|年夜饭", "除夕", False), (r"春节|(?<!超)过年(?![龄底末度])|大年初[一二三]|年初一", "春节", True),
    (r"元旦", "元旦", False), (r"元宵", "元宵节", False), (r"情人节", "情人节", False), (r"妇女节|三八节", "妇女节", False),
    (r"劳动节|(?<![周期拜第])五一(?=$|假|节|放|期间|去|回|出|前|后|那)", "劳动节", True),
    (r"青年节|(?<![周期拜第])五四(?=$|青年|节|那|放)", "青年节", False), (r"儿童节|(?<![周期拜第])六一(?=$|节|去|回|前|后|那)", "儿童节", False),
    (r"端午", "端午节", False), (r"七夕", "七夕", False), (r"教师节", "教师节", False), (r"中秋", "中秋节", False),
    (r"国庆|(?<![周期拜第二三四五六七八九])十一(?=$|假|节|放|期间|去|回|出|前|后|那)", "国庆节", True), (r"重阳", "重阳节", False),
))
_FIXED = (("平安夜", 12, 24), ("圣诞", 12, 25), ("跨年", 12, 31), ("双十一", 11, 11), ("双11", 11, 11),
          ("双十二", 12, 12), ("双12", 12, 12), ("万圣", 10, 31))
_AFTER = re.compile(r"(?:之后|以后|过后|过完|后)")
MORNING, EVENING = 600, 1170   # 次日上午 10:00；当晚 19:30


def _clock(s: str) -> int | None:
    slot = next(((w, v) for w, v in _SLOTS if w in s), None)
    m = _CLOCK_RE.search(s)
    if not m:
        return slot[1] if slot else None
    hour, minute = int(m.group(1)), 0
    if m.group(2):
        minute = int(m.group(2))
    elif m.group(3):
        extra = m.group(3)
        minute = {"半": 30, "一刻": 15, "三刻": 45}.get(extra) or int(re.sub(r"\D", "", extra) or 0)
    if hour > 24 or minute > 59:
        return slot[1] if slot else None
    if slot and slot[0] in _LATE and hour in (0, 12, 24):
        return 1440 + minute if minute else 1439  # 「今晚12点」是这一晚的最后，不是中午。记成 23:59，恰好 0 点表示只知道日期
    if hour > 23:
        return slot[1] if slot else None
    if slot and slot[0] in _LATE and hour <= 4:
        return 1440 + hour * 60 + minute  # 「半夜2点」是这一晚过了零点
    if slot and slot[0] == "凌晨" and hour == 12:
        return 1 + minute
    if slot and slot[0] in _PM and hour < 12:
        hour += 12
    elif slot and slot[0] == "中午" and hour < 5:
        hour += 12
    elif not slot and 1 <= hour <= 6:
        hour += 12  # 「3点开会」多半是下午
    return hour * 60 + minute


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _next_month(d: date) -> date:
    return (_month_end(d) + timedelta(days=1)).replace(day=1)


def _day_number(s: str, d0: date) -> tuple[date | None, bool]:
    """「25号」：这个月还没过就是这个月，过了算下个月。说了下个月、这个月的照说的算；说的是以前的不算。"""
    m = _DAY_RE.search(s)
    if not m or not 1 <= int(m[3]) <= 31:
        return None, False
    first, n, month = d0.replace(day=1), int(m[3]), m[1] if m[2] else ""
    if month in ("上", "上上"):
        return None, False
    if "日" in m[0] and (m[4] or "").endswith("后") and m[4] != "前后":
        return d0 + timedelta(days=n), False  # 「3日后」是过三天，不是 3 号以后
    for _ in range({"下": 1, "下下": 2}.get(month, 0)):
        first = _next_month(first)
    for _ in range(3):
        if n <= _month_end(first).day and first.replace(day=n) >= d0:
            return first.replace(day=n), bool(m[4])
        if month:
            break
        first = _next_month(first)
    return None, False


def _feast(s: str, d0: date) -> tuple[date | None, bool]:
    """「元旦」「春节」换算成最近的那一天。刚过去半个月以内的多半在说已经过了的，不猜。"""
    hit = next(((re.search(w, s), None, (mo, da), False) for w, mo, da in _FIXED if w in s), None)
    hit = hit or next(((m, name, None, long) for p, name, long in _FEASTS if (m := p.search(s))), None)
    if hit is None:
        return None, False
    m, name, fixed, long = hit
    same = lambda d: (d.month, d.day) == fixed if fixed else name in lunar.labels(d)[1]  # noqa: E731
    if any(same(d0 - timedelta(days=n)) for n in range(1, 16)):
        return None, False
    day = next((d for n in range(400) if same(d := d0 + timedelta(days=n))), None)
    if day is None:
        return None, False
    if _AFTER.match(s[m.end():]) or s[:m.start()].endswith("过完"):
        return day + timedelta(days=7 if long else 2), True
    return day, long or "前" in s[m.end():m.end() + 3]


def resolve_when(text, src_ts: float, tz_hours: int) -> When | None:
    """模型照抄的时间说法（明天下午、下周三、周五晚上、月底、过两天、+3、12-25）按来源消息那一刻换算。

    没说时间返回 None。只说了时段没说哪天的，按当天；那个时段已经过去一个多小时就算第二天。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    s = normalize_numerals(raw).replace(" ", "")
    zone = tz(tz_hours)
    src = datetime.fromtimestamp(src_ts, zone)
    d0 = src.date()
    monday = d0 - timedelta(days=d0.weekday())
    day, fuzzy = None, False
    if m := _DATE_RE.search(s):
        year = int(m.group(1)) if m.group(1) else d0.year
        try:
            day = date(year, int(m.group(2)), int(m.group(3)))
            if not m.group(1) and day < d0 - timedelta(days=30):
                day = date(year + 1, day.month, day.day)  # 年底说「1-5」
        except ValueError:
            day = None
    if day is None and (m := _PLUS_RE.search(s)):
        day = d0 + timedelta(days=int(m.group(1) or m.group(2)))
    if day is None and (m := _WEEKS_RE.search(s)):
        day, fuzzy = d0 + timedelta(weeks=int(m.group(1))), True
    if day is None:
        day = next((d0 + timedelta(days=n) for w, n in _DAY_WORDS if w in s), None)
    if day is None:
        day, fuzzy = _day_number(s, d0)
    if day is None:
        day, fuzzy = _feast(s, d0)
    if day is None:
        hit = next((n for w, n in _FUZZY_DAYS if w in s), None)
        if hit is not None:
            day, fuzzy = d0 + timedelta(days=hit), True
    if day is None and (m := _WEEK_RE.search(s)):
        prefix = m.group(1) or ""
        day = monday + timedelta(days={"下下": 14, "下": 7}.get(prefix, 0) + _WEEKDAY[m.group(2)])
        if prefix in ("", "这", "本") and day < d0:
            day += timedelta(days=7)
    if day is None and (m := _NEXT_WEEK_RE.search(s)):
        day, fuzzy = monday + timedelta(days=(14 if m.group(1) == "下下" else 7) + 2), True
    if day is None and ("月底" in s or "月末" in s):
        day, fuzzy = _month_end(d0), True
    if day is None and ("下个月" in s or "下月" in s):
        day, fuzzy = _next_month(d0), True
    if day is None and "月初" in s:
        day, fuzzy = (d0 if d0.day <= 5 else _next_month(d0)), True
    if day is None and ("年底" in s or "年末" in s):
        day, fuzzy = date(d0.year, 12, 31), True
    minute = _clock(s)
    if minute is not None and minute >= 1440:
        minute -= 1440
        if day is not None and not (day == d0 and src.hour < 5):  # 已经过了零点再说「半夜2点」，就是今天
            day += timedelta(days=1)
    if day is None:
        if minute is None:
            return None
        day = d0
        if datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=zone) < src - timedelta(hours=1):
            day += timedelta(days=1)
    if minute is None:
        return When(datetime(day.year, day.month, day.day, tzinfo=zone).timestamp(), False, fuzzy)
    return When(datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=zone).timestamp(),
                True, fuzzy)


def _rhythm(db, uid: str, tz_hours: int, now: float) -> tuple[int, int]:
    """对方大概几点起、几点睡（分钟，睡得晚的记成 24 点以后）。最近 30 天发言不到 20 条就按 9 点、23 点。"""
    times = db.topic_user_times(uid, now - 30 * 86400)
    if len(times) < 20:
        return 540, 1380
    zone = tz(tz_hours)
    mins = []
    for ts in times:
        t = datetime.fromtimestamp(ts, zone)
        m = t.hour * 60 + t.minute
        mins.append(m + 1440 if m < 300 else m)
    mins.sort()
    wake, sleep = mins[len(mins) // 10], mins[len(mins) * 9 // 10]
    return min(max(wake, 360), 720), min(max(sleep, 1260), 1560)


def plan_follow(when: When | None, kind: str, tz_hours: int, quiet: str = "",
                rhythm: tuple[int, int] = (540, 1380)) -> float:
    """最早什么时候问合适。没有预计时间的不主动问（返回 0）。

    暂停的讨论、约好的事到点就提；说不准日子的等过了那天的次日上午；白天的事当晚问（至少隔两小时），
    傍晚以后的事次日上午问。再避开安静时段和对方睡觉的时间。"""
    if when is None:
        return 0.0
    zone = tz(tz_hours)
    at = datetime.fromtimestamp(when.at, zone)
    day, minute = at.date(), at.hour * 60 + at.minute
    wake, sleep = rhythm
    morning = min(max(MORNING, wake + 60), 780)
    if kind in ("paused", "promise"):
        target = (day, minute if when.timed else EVENING)
    elif when.fuzzy:
        target = (day + timedelta(days=1), morning)
    elif not when.timed:
        target = (day, EVENING)
    elif minute < 17 * 60:
        target = (day, max(minute + 120, EVENING))
    else:
        target = (day + timedelta(days=1), morning)
    return _settle(target, zone, quiet, morning, max(9 * 60, wake), min(22 * 60, sleep - 30))


def _settle(target, zone, quiet, morning, early, late) -> float:
    day, minute = target
    if minute < early:
        minute = early
    elif minute > late:
        day, minute = day + timedelta(days=1), morning
    point = datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=zone)
    for _ in range(96):  # 落在安静时段里就往后挪，每次半小时，最多两天
        local = point.hour * 60 + point.minute
        if early <= local <= late and not in_window(point, quiet):
            break
        point += timedelta(minutes=30)
    return point.timestamp()


def when_text(at: float, now: float, tz_hours: int) -> str:
    """给模型和面板看的时间：今天下午、明天、昨天晚上、12-20 上午。"""
    if not at:
        return ""
    zone = tz(tz_hours)
    t = datetime.fromtimestamp(at, zone)
    gap = (t.date() - datetime.fromtimestamp(now, zone).date()).days
    head = {0: "今天", 1: "明天", 2: "后天", -1: "昨天", -2: "前天"}.get(gap, t.strftime("%m-%d") + " ")
    if t.hour == 0 and t.minute == 0:
        return head.strip()
    m = t.hour * 60 + t.minute
    slot = ("凌晨" if m < 300 else "早上" if m < 540 else "上午" if m < 690 else "中午" if m < 810
            else "下午" if m < 1050 else "傍晚" if m < 1140 else "晚上" if m < 1380 else "夜里")
    return head + slot
