"""每日群聊回放。只读当前账号已有的一群一天的记录，预览不建任务、不发消息。

历史按当时的日期重新取材，不另存原话、图片或排名。发送方仍负责核对本次的开关、
目标、发送权限与去重。图和文字同源，给定同一份材料和版次可在本机重建。
"""

from __future__ import annotations

import asyncio
import base64
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re
import unicodedata

from ..modules.qzone.material import clean
from . import myself
from .identity import QQ_NUMBER
from .util import bigrams, clip, normalize_numerals, now_local

_DAYS = 14
_CAP = 3000
_MIN = 4
# 过滤整条，不把删了一部分的敏感句子当作“金句”。引用和转发也可能含已撤回内容。
_SKIP = re.compile(
    r"(?i)[@<>\[\]〔〕]|https?[:/]|(?:\d[\s().+_/-]*){5}|[a-z0-9_=-]{22,}|"
    r"(?:电话|手机号码?|手机号|住址|地址|住在|电话簿|门牌|单元楼|定位|身份证|护照|真实姓名|银行卡|"
    r"验证码|短信码|帐号|账号|口令|密码|密钥|令牌|私钥|隐私|保密|别说|私聊|私信|加我|微信|转账|"
    r"不要发|别发|别转|别记录|别学我|别引用|别提|别记|忘记|撤回|转发了|聊天记录|"
    r"住院|生病|体检|病情|病历|怀孕|医院|手术|吃药|抑郁|焦虑|自杀|轻生|分手|离婚|恋爱|前任|"
    r"去世|葬礼|欠款|贷款|工资|借钱|负债|失业|裁员|(?:api[ _-]?)?key\s*[=:]|"
    r"token|cookie|password|authorization|bearer|secret|passcode|phone|address|email)"
)
# 这句话本身在说「别放进日报」「别引用这句」：这一句不进日报，更不能被挑成金句
_OPT_LINE = re.compile(r"(?:别|不要|不想|不许|不准|甭|勿|不愿意?|拒绝).{0,8}(?:日报|群报|小报|金句|小剧场)"
                       r"|(?:这句|这话|这条|这段|刚才那句|上面那句)话?.{0,4}(?:别|不要|不许|不准)(?:放|写|引用|上|登|截|收|记|发)"
                       r"|(?:别|不要|不许|不准)(?:引用|截|收录|记录)我?(?:这句|这话|这条|这段|的话|说的)")
# 说的是他自己不想上：这一期里他说的都不用（只管这一期，长期退出仍走设置里的成员排除）
_OPT_SELF = re.compile(r"(?:我|俺)(?:可|才|就|真的?|是)?(?:不想|不要|不愿意?|拒绝|不)(?:被)?(?:上|进|写进|放进|登上|出现在).{0,4}(?:日报|群报|小报)"
                       r"|(?:别|不要|不许|不准)(?:把|让)?我(?:的话|说的话?)?.{0,6}(?:进|到|上|在|放|写|登).{0,3}(?:日报|群报|小报)"
                       r"|(?:日报|群报|小报).{0,6}(?:别|不要|不许)(?:带上?|写|放|提|有)我")
# 说的是他自己前面那一句：「刚才那句别放进日报」——要拿掉的是那一句，不只是这一句
_OPT_PREV = re.compile(r"(?:刚才|刚刚|上面|上一|前面|前一)(?:(?:那|这)?(?:句|条|段|个)话?|说的|发的|讲的)")
_LAUGHTER = re.compile(r"哈哈|笑[死喷]|绷不住|好家伙|离谱|救命|[🤣😂]|hhh|lol", re.I)
_TOPICS = {
    "音乐": r"音乐|专辑|听歌|唱歌|点歌|歌曲|吉他|钢琴|演唱会",
    "游戏": r"游戏|联机|组队|开黑|通关|排位|副本|上分|抽卡|打团",
    "吃喝": r"奶茶|吃饭|干饭|早饭|午饭|晚饭|咖啡|火锅|宵夜|夜宵|甜品|做饭|外卖|好吃",
    "出游": r"旅游|旅行|景点|机票|酒店|度假|海边|海岛|露营|爬山|公园",
    "学习": r"考试|作业|上课|上学|老师|复习|背书|论文|刷题|开学",
    "工作": r"加班|下班|上班|打工|摸鱼|开会|周报|同事|打卡",
    "影视": r"追剧|电影|电视剧|综艺|动画|动漫|番剧|漫画|大结局",
    "数码": r"手机|电脑|显卡|键盘|软件|编程|代码|耳机|相机|插件",
    "人工智能": r"模型|大语言|机器人|提示词|人工智能|[gG][pP][tT]|(?i:\bai\b)",
    "运动": r"运动|健身|骑行|跑步|散步|篮球|足球|羽毛球|游泳",
    "天气": r"下雨|下雪|阳光|天晴|晴天|天气|气温|好热|好冷",
    "宠物": r"小猫|猫咪|猫猫|小狗|狗狗|铲屎|毛孩子|宠物",
}
_THEMES = tuple((title, re.compile(words)) for title, words in _TOPICS.items())
_BOOK = re.compile(r"《([\w\u4e00-\u9fff· ]{2,10})》")
_INVALID = "素材已变动，请重新预览。"


@dataclass(frozen=True)
class _Sample:
    # 输入有明确的上限。SQL 不取图片、私聊、模型消息、转发正文或任何全局人设。
    rows: tuple
    choices: str
    gone: tuple


@dataclass(frozen=True)
class _Line:
    mid: int
    speaker: str
    clock: str
    stamp: float
    words: str


def _read(db, sid, start, stop):
    with db.serialized():
        rows = db._all(
            "SELECT id,ts,uid,substr(name,1,40),substr(text,1,161) FROM messages "
            "WHERE sid=? AND ts>=? AND ts<? AND is_bot=0 ORDER BY ts DESC,id DESC LIMIT ?",
            (sid, start, stop, _CAP + 1))
        choices = db.kv_get("learning:" + sid) or "{}"
        # 遗忘的原话也可能被别人重述，和群记忆一样核对本群所有成员。
        gone = ()
        if rows and db.has_forgotten():
            gone = tuple(r["text"] for r in db._all(
                "SELECT text FROM forgotten WHERE subject=? OR subject IN "
                "(SELECT DISTINCT 'u:' || uid FROM messages WHERE sid=? AND is_bot=0) ORDER BY id", (sid, sid)))
    return _Sample(tuple(tuple(row) for row in rows), choices, gone)


def _forget_filter(texts):
    """按群素材的半数相邻字对规则比较，兼顾短词与全角字母数字。"""
    index = defaultdict(list)
    units = set()
    thresholds = []
    for raw in texts:
        folded = normalize_numerals(unicodedata.normalize("NFKC", raw))
        pieces = bigrams(folded)
        if not pieces:
            continue
        if len(pieces) == 1 and len(next(iter(pieces))) == 1:
            units.update(pieces)
        else:
            for piece in pieces:
                index[piece].append(len(thresholds))
            thresholds.append((len(pieces) + 1) // 2)

    def matches(value):
        if not texts:
            return False
        folded = normalize_numerals(value)
        if not units.isdisjoint(folded.lower()):
            return True
        hits = Counter()
        for piece in bigrams(folded):
            for k in index.get(piece, ()):
                hits[k] += 1
                if hits[k] >= thresholds[k]:
                    return True
        return False
    return matches


def _alias(number):
    # 群友 A、B、…、Z、AA。编号只在当前群当天有效，不输出昵称或账号。
    out = ""
    while number:
        number, digit = divmod(number - 1, 26)
        out = chr(65 + digit) + out
    return out


def _lines(sample, zone):
    try:
        prefs = json.loads(sample.choices)
        excluded, since, floor = prefs.get("excluded", {}), prefs.get("since", {}), prefs.get("floor", 0)
        if not isinstance(excluded, dict) or not isinstance(since, dict) or type(floor) is not int:
            raise ValueError
    except (ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("无法核对本群的成员排除设置。") from exc
    if prefs.get("collect", True) is not True or prefs.get("use", True) is not True:
        return []
    denied = _forget_filter(sample.gone)
    names = {unicodedata.normalize("NFKC", row[3]).strip() for row in sample.rows}
    patterns = sorted((re.escape(n) for n in names if len(n) >= 2), key=lambda n: (-len(n), n))
    mentions = re.compile("|".join(patterns), re.I) if patterns else None
    kept, speakers, latest = [], {}, {}
    window = sample.rows[:_CAP]
    # 这一期里明说了自己不想上日报的人：他这期说的都不用
    out = {row[2] for row in window if row[2] and _OPT_SELF.search(unicodedata.normalize("NFKC", row[4]))}
    for mid, stamp, uid, _, raw in reversed(window):
        boundary = since.get(uid, 0)
        if not uid or uid in excluded or uid in out or type(boundary) is not int or mid <= max(floor, boundary):
            continue
        text = unicodedata.normalize("NFKC", raw).strip()
        if _OPT_LINE.search(text):
            last = latest.get(uid)
            if _OPT_PREV.search(text) and last is not None and last in kept:
                kept.remove(last)   # 这里是从旧往新走的：他紧挨着的上一句已经收进来了，拿掉
            latest[uid] = None
            continue
        latest[uid] = None   # 先记成「上一句没收」，下面真收进来了再改
        if (not 2 <= len(text) <= 160 or len(raw) > 160 or text[0] in "/!#."
                or any(unicodedata.category(ch).startswith("C") for ch in text)
                or _SKIP.search(text) or denied(text) or clean(text) != text):
            continue
        if mentions:
            text = mentions.sub("群友", text)
        if not re.search(r"[\u3400-\u9fffA-Za-z]", text) or denied(text):
            continue
        if uid not in speakers:
            speakers[uid] = _alias(len(speakers) + 1)
        clock = datetime.fromtimestamp(stamp, zone).strftime("%H:%M")
        kept.append(_Line(mid, speakers[uid], clock, stamp, text))
        latest[uid] = kept[-1]
    return kept


def _topics(lines):
    hits = Counter()
    for row in lines:
        for title, pattern in _THEMES:
            if pattern.search(row.words):
                hits[title] += 1
        for name in sorted(set(_BOOK.findall(row.words))):
            hits["《" + name + "》"] += 1
    # 题材表以外的重复实体，例如“剪纸”“望远镜”。优先多人反复说起的完整短词。
    if not hits:
        freq = Counter()
        for row in lines:
            for word in sorted(set(re.findall(r"[A-Za-z]{3,12}|[\u4e00-\u9fff]{2,7}", row.words))):
                if (len(set(word)) >= 2 and not _LAUGHTER.search(word) and
                        not re.search(r"[你我他的吗了吧呢啊呀这那有是就要不也]", word)):
                    freq[word] += 1
        hits.update({word: n for word, n in freq.items() if n >= 2})
    return hits.most_common(3)


def _scene(lines, variant):
    """只用相邻的实际对白。优先紧凑、有几次接话、有笑点的一段。"""
    candidates = []
    for i in range(len(lines) - 3):
        part = lines[i:i+4]
        turns = sum(a.speaker != b.speaker for a, b in zip(part, part[1:]))
        if not turns or len({row.words for row in part}) < 3:
            continue
        span = part[-1].stamp - part[0].stamp
        points = (turns * 2 + (3 if span <= 300 else 1 if span <= 1800 else 0)
                  + 2 * bool(_LAUGHTER.search(part[-1].words))
                  + int("?" in part[0].words)
                  - sum(len(row.words) > 40 for row in part))
        candidates.append((points, -span, -i))
    if not candidates:
        return []
    chosen = -sorted(candidates, reverse=True)[variant % len(candidates)][2]
    return lines[chosen:chosen+4]


def _compose(day, lines, variant, capped, with_comic):
    counts = Counter(row.speaker for row in lines)
    if len(counts) < 2 or len(lines) < _MIN or len({row.words for row in lines}) < 3:
        return "", None, "至少需要 2 位群友、4 条可用发言和 3 句不同的内容。"
    hot = _topics(lines)
    rank = "  ·  ".join(f"{speaker} {n} 条" for speaker, n in counts.most_common(3))
    peak, traffic = Counter(row.clock[:2] for row in lines).most_common(1)[0]
    panel = _scene(lines, variant)
    candidates = list(dict.fromkeys(row.words for row in lines))
    quotes = sorted(candidates, key=lambda t: (6 <= len(t) <= 42, bool(_LAUGHTER.search(t)),
                                                len(set(t)) / max(9, len(t)), -abs(len(t)-18)), reverse=True)
    quote = quotes[variant % len(quotes)]
    summary = [f"{myself.main()}群聊日报  ·  {day}",
               f"{len(counts)} 人，{len(lines)} 条有效发言" + (f"（近 {_CAP} 条中）" if capped else ""),
               "活跃榜  " + rank]
    if hot:
        summary.append("热聊  " + " · ".join(f"{topic} {n} 次" for topic, n in hot))
    summary.append("金句  「" + clip(quote, 48) + "」")
    if panel:
        summary.append(f"小剧场  {panel[0].clock}  群友 {panel[0].speaker}「{clip(panel[0].words, 24)}」")
        nxt = next(r for r in panel[1:] if r.speaker != panel[0].speaker)
        summary.append(f"　　{nxt.clock}  群友 {nxt.speaker}「{clip(nxt.words, 24)}」")
    laughs = sum(bool(_LAUGHTER.search(r.words)) for r in lines)
    if laughs >= 3:
        summary.append(f"{myself.main('小编')}说  我数到了 {laughs} 条带笑声的发言，隔着屏幕都能听见。")
    elif hot and hot[0][1] >= 3:
        summary.append(f"{myself.main('小编')}说  要给今天这集起个名字，我投「{hot[0][0]}」一票。")
    else:
        summary.append(f"{myself.main('小编')}说  最热闹的是 {int(peak)} 点那一小时，我得翻 {traffic} 条消息才能跟上！")
    image = None
    note = "已在本机生成，群友用当天的临时字母代称。"
    if with_comic:
        if not panel:
            note = "没有合适的四句接话，本次只生成文字。"
        else:
            from .digest250_art import render
            frames = [(row.speaker, row.clock, row.words) for row in panel]
            title = (_topics(panel) or [("群聊片段", 0)])[0][0]
            image, captions = render(day, title, frames, variant)
            if captions:
                note = "没有找到中文字体，已把四格的对应台词放入正文。"
                summary.append("四格对白")
                summary.extend(f"{i}. 群友 {speaker}「{clip(words, 42)}」"
                               for i, (speaker, _, words) in enumerate(frames, 1))
    return "\n".join(summary), image, note


def _active_ids(brain, ids):
    # 正常撤回会更新数据库。通知先到、事务尚未取得锁时，内存标记也须生效。
    book = getattr(brain, "_recall_book", None)
    return not book or not any(book.recalled(mid) for mid in ids)


class Digest:
    def __init__(self, owner):
        self.owner = owner

    async def _check(self, group):
        if not isinstance(group, str) or not QQ_NUMBER.fullmatch(group):
            raise ValueError("请填写纯数字群号。")
        brain = self.owner.brain
        if (getattr(self.owner, "_stopping", False) or getattr(self.owner, "vault_queued", False)
                or not brain.group_allowed(group) or await brain._route_allowed("groups", group) is not True):
            raise ValueError("此群未放行，或当前无法确认群聊权限。")

    @staticmethod
    def _date(now, day):
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if day == "":
            return today
        if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
            raise ValueError("日期请用 YYYY-MM-DD。")
        try:
            start = datetime.fromisoformat(day).replace(tzinfo=now.tzinfo)
        except ValueError as exc:
            raise ValueError("请检查日期。") from exc
        if not 0 <= (today - start).days < _DAYS:
            raise ValueError("只可回看今天及之前 13 天。")
        return start

    async def _generate(self, group, *, day, variant, comic, history=False):
        if type(variant) is not int or not 0 <= variant <= 999999 or type(comic) is not bool:
            raise ValueError("请检查版次和漫画开关。")
        await self._check(group)
        brain = self.owner.brain
        db = brain.db
        now = now_local(brain.tz_hours)
        start = self._date(now, day)
        sid = "g:" + group
        key = start.date().isoformat()
        if history:
            items = []
            for i in range(_DAYS):
                date = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=i)
                sample = await db.run(_read, db, sid, date.timestamp(), min(now.timestamp(), date.timestamp()+86400))
                if sample.rows:
                    rows = await asyncio.to_thread(_lines, sample, now.tzinfo)
                    if rows and _active_ids(brain, (r.mid for r in rows)):
                        items.append({"day": date.date().isoformat(), "count": len(rows)})
            await self._check(group)
            return key, "", None, "近 14 天，每天从最近 3000 条群消息中筛选。" if items else "最近 14 天没有可用发言。", items
        args = (db, sid, start.timestamp(), min(now.timestamp(), start.timestamp()+86400))
        sample = await db.run(_read, *args)
        lines = await asyncio.to_thread(_lines, sample, now.tzinfo)
        result = await asyncio.to_thread(_compose, key, lines, variant, len(sample.rows) > _CAP, comic)
        await self._check(group)
        if (brain is not self.owner.brain or brain.db is not db or await db.run(_read, *args) != sample
                or not _active_ids(brain, (row.mid for row in lines))):
            raise ValueError(_INVALID)
        return key, *result, []

    async def prepare(self, group: str, *, comic: bool, day="", variant=0) -> tuple[str, bytes | None]:
        _, text, image, _, _ = await self._generate(group, day=day, variant=variant, comic=comic)
        return text, image

    async def handle(self, data) -> dict:
        if not isinstance(data, dict) or data.get("action", "preview") not in ("history", "preview", "regenerate"):
            raise ValueError("请选择预览、换一版或历史。")
        group = data.get("group", "")
        variant = data.get("variant", 0)
        if data.get("action") == "regenerate" and type(variant) is int and 0 <= variant <= 999999:
            variant = (variant + 1) % 1000000
        day, text, image, note, history = await self._generate(
            group, day=data.get("day", ""), variant=variant, comic=data.get("comic", False),
            history=data.get("action") == "history")
        url = "data:image/png;base64," + base64.b64encode(image).decode("ascii") if image else ""
        return dict(group=group, day=day, variant=variant, text=text, image=url, note=note, history=history)
