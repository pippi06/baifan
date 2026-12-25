"""未完话题：对方说过、还没有结果、以后值得问起的事（明天面试、下周出成绩、和朋友吵架了）。

识别：搭在记忆整理那一次模型调用上。打开时给整理提示词追加一段说明（SUMMARY_RULES），模型把话题操作和记忆
操作放在同一个 ops 里，提交时在同一事务里取走落库（SUMMARY_COMMIT）。不另调模型。
时间：模型照抄原话里的时间说法，程序按来源消息的时间和插件时区换算（resolve_when），再按「像人」的习惯
排出最早跟进时间（plan_follow）：当天的事当晚问，晚上的事次日上午问，避开安静时段和对方睡觉的时间；
没说时间的事不主动问，只在对方自己聊到时接得上。
跟进：她正在回这个人时作为当轮临时块提醒一句（TEMP_BLOCKS）；主动私聊一侧用 due / claim / asked /
release / still_open，发送前先等这个人的积压消息整理完（needs_digest / digest）再复核。
对方提前说了结果：ON_MESSAGE 用本地规则先暂缓，等下一次整理确认关闭；明确说不想聊就立即停止。
隐私：来自私聊的话题 scope='private'，群里只在私聊记忆进群的闸门打开、本人直接对她说时才给，
群话题只在原群和当事人私聊延续；私聊整理动了公开话题，话题整条转成私聊的。用户让忘时按关联和原文两条路作废话题，
整理模型删记忆只解除关联。
"""

from __future__ import annotations

import re
import secrets
import time
from datetime import datetime

from . import automation_hooks as jobs
from . import behavior, tells
from .behavior import ON_BOT_SENT, ON_FORGET, ON_MESSAGE, SUMMARY_COMMIT, SUMMARY_RULES, TEMP_BLOCKS, TICKERS, hook
from .memory import _source_lines, display_name
from .store_topics import LIVE
from .topic_clock import EVENING, MORNING, When, _rhythm, _settle, plan_follow, resolve_when, when_text
from .util import _COMMON, bigrams, clip, echoes, normalize_numerals, same_fact, similarity, tz

KINDS = ("plan", "result", "goal", "emotion", "life", "paused", "project", "promise")
KIND_LABEL = {"plan": "计划", "result": "等结果", "goal": "目标", "emotion": "情绪", "life": "生活",
              "paused": "暂停的话题", "project": "长期项目", "promise": "约定"}
STATUSES = ("open", "waiting", "done", "stopped", "expired", "ignored", "forgotten")
STATUS_LABEL = {"open": "进行中", "waiting": "等回应", "done": "已有结果", "stopped": "不再提", "expired": "过期",
                "ignored": "永久忽略", "forgotten": "已遗忘"}
PER_USER = 8               # 每人每个人设最多留几件没了结的事，多了把最不重要的放下
QUIET_ASKS = 2             # 连着这么多次追问没回应，不再主动问
WAIT_REPLY = 12 * 3600     # 问过之后等回应多久；过了还没回，隔两天再排一次
INJECT_GAP = 1800          # 同一件到期的事在同一个会话里多久提醒她一次
TICK_GAP = 600
USER_CACHE_LIMIT = 4096
AFTER_DUE = 7 * 86400      # 有预计时间的话题，过了那天多久算过期
OPS_PER_PAGE = 12

STOP_RE = re.compile(r"别(再)?(问|提|说|聊)了|不想(说|聊|提|讲|谈)|不(要|用)(再)?(问|提)|别管了|少管|不聊这个"
                     r"|换个话题|别打听|不关你")
RESULT_RE = re.compile(r"结果|过了|没过|通过|挂了|考完|面完|搞定|成了|黄了|取消|不去了|改期|推迟|算了|结束|出来了"
                       r"|拿到|收到|到了|完成|弄好|好了|分了|和好|录取|落榜|上岸|入职|辞职|出院|没去|回来了|办完"
                       r"|买到|买了|考砸|考得|面得|签了|定了|没成")
# 她问了、但没点名是哪件事：「后来怎么样了」。前一轮刚提醒过她，说的多半就是那件。
ASKED_RE = re.compile(r"(?:后来|结果|最后|那事|那件事|这事|现在)[^，。！？!?]{0,4}(?:怎么样|咋样|怎样|如何|呢[？?])"
                      r"|(?:怎么样|咋样)了[呀啊呢吗嘛]?[？?]|(?:有|出)(?:结果|消息|下文|进展)了?(?:吗|没|么)"
                      r"|(?:顺利|搞定|成功|弄好|办好|解决)了?(?:吗|没|么)|[考面谈办]得(?:怎么样|咋样|如何|怎样)|准备得(?:怎么样|咋样|如何)")
# 刚提醒过她、她却没被认出是在问时，要整句就是不想聊才算，「别说了笑死」不算。
HUSH_RE = re.compile(r"(?:你|求你|拜托|能不能|可不可以|真的?|先|都|咱|我们)*(?:别|不要|不用|甭)再?(?:问|提|聊|打听)(?:我|这个|这事|这件事|它|了|啦)*(?:行吗|好吗|行不行|好不好|吧|哈|谢谢)?"
                     r"|(?:我|现在|今天|真的?|暂时|有点|并)*不(?:太|是很|怎么)?想再?(?:说|聊|提|谈|讲)(?:这个|这事|这件事|它|了)*|换个话题吧?|不聊这个了?|你?别管了|少管我?|不关你的?事")
NUDGE_MAX = 3              # 同一件事一天里最多提醒她几次。她一直没问出口就先放着，不每半小时带一遍
SENSITIVE_RE = re.compile(r"病|医院|住院|手术|体检|怀孕|吃药|抑郁|焦虑|分手|离婚|表白|恋爱|前任|去世|葬礼|病危"
                          r"|欠钱|借钱|负债|欠款|贷款|裁员|失业|工资")


# 行为模拟器（面板）用的本地提示。像「打算做 / 等结果」的说法，才可能被整理成一件没下文的事。
_PLAN_HINT = re.compile(r"要|准备|打算|计划|约了|约好|报名|去|考|面试|比赛|开会|出发|搬家|体检|复查|答辩|交|见|等|"
                        r"出结果|放榜|上岸|入职|发布|上线|生日|旅游|出差|回家|看病")


def hint(text: str, src_ts: float, tz_hours: int, quiet: str = "") -> dict | None:
    """这句话像不像一件「还没下文、过后可以问一句」的事。纯函数：不读写库、不调模型，只给面板模拟器做提示。

    真记不记由记忆整理时的模型决定；这里只看：有没有以后的时间说法、像不像打算或等结果的事、
    是不是已经在说结果或不想聊。返回 when（事件时间）、follow_after（按 plan_follow 估的最早跟进时间，
    不看对方作息）、sensitive（敏感词表）、fuzzy、timed；不像时返回 None。"""
    s = str(text or "").strip()
    if len(s) < 4 or STOP_RE.search(s) or RESULT_RE.search(s) or not _PLAN_HINT.search(s):
        return None
    when = resolve_when(s, src_ts, tz_hours)
    if when is None or when.at + (0 if when.timed else 86400) <= src_ts:
        return None
    return dict(when=when.at, timed=when.timed, fuzzy=when.fuzzy, sensitive=bool(SENSITIVE_RE.search(s)),
                follow_after=plan_follow(when, "plan", tz_hours, quiet))


# ----------------------------------------------------------------------
# 本地判断：是不是在说这件事、是不是同一件事、是不是被忘掉的事
# ----------------------------------------------------------------------

def _pairs(text: str) -> set[str]:
    return bigrams(normalize_numerals(str(text or ""))) - _COMMON


def related(text: str, summary: str, key: str = "") -> bool:
    """这句话是不是在说这件事：话题关键词里的字对出现了，或者和摘要有两个以上不常见的字对重合。"""
    said = _pairs(text)
    if not said:
        return False
    if key and _pairs(key) & said:
        return True
    return len(_pairs(summary) & said) >= 2


_PAST = ("上周", "上星期", "上礼拜", "上个月", "上月", "昨天", "昨晚", "前天", "去年", "上次")
_FUTURE = ("下周", "下星期", "下礼拜", "下个月", "下月", "明天", "明晚", "明早", "后天", "明年", "下次")
_MOVED = re.compile(r"改到|改成|改在|改期|推迟|推到|延期|延后|提前|挪到|换到")


def _tense(text: str) -> set[str]:
    s = normalize_numerals(str(text or ""))
    return {name for name, words in (("past", _PAST), ("future", _FUTURE)) if any(w in s for w in words)}


def _day(ts: float, tz_hours: int):
    return datetime.fromtimestamp(ts, tz(tz_hours)).date()


def _match(text: str, key: str, due: float, row, tz_hours: int) -> bool:
    """新说法和这条话题是不是同一件事：关键词一样或内容说的是一回事，再看时间——
    一边没有预计时间、在同一天，或者摘要本来就很像、原话在说改期（改到后天），才算同一件；
    两边都有时间又不在同一天的（周一数学考试、周三英语考试）是两件事。"""
    summary = row["summary"]
    if not (key and key == row["match_key"]) and not (
            same_fact(text, summary, 0.5) or echoes(text, summary) or echoes(summary, text)):
        return False
    if not due or not row["due_at"] or _day(due, tz_hours) == _day(row["due_at"], tz_hours):
        return True
    return bool(_MOVED.search(text)) or similarity(text, summary) >= 0.5


def _forgotten(text: str, gone: list[str]) -> bool:
    """他让忘掉的事里有没有这一件：按内容比，说的是同一件事才算。新话题的 text 带上原话的时间说法；
    两边都说了时间、一个是以前一个是以后，就是两回事（忘掉上周的面试，不妨碍记下周又有的那场）。"""
    mine = _tense(text)
    for t in gone:
        theirs = _tense(t)
        if mine and theirs and not mine & theirs:
            continue
        if same_fact(text, t, 0.5) or echoes(text, t) or echoes(t, text):
            return True
    return False


def _key(value, text: str) -> str:
    key = re.sub(r"[\s\W_]+", "", normalize_numerals(str(value or "")))[:8]
    return key or re.sub(r"[\s\W_]+", "", normalize_numerals(text))[:6]


def _int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


# ----------------------------------------------------------------------
# 本进程状态
# ----------------------------------------------------------------------

class _State:
    def __init__(self) -> None:
        self.users: dict[tuple, int | None] = {}  # 只保留最近查过的对象。None 为无话题，0 有，1 等回应。
        self.injected: dict[str, tuple] = {}   # sid → (时间, uid, [(编号, 摘要, 关键词, 方式)])
        self.shown: dict[tuple, float] = {}    # (sid, 编号) → 上次作为到期提醒给她的时间
        self.nudged: dict[tuple, tuple] = {}   # (sid, 编号) → (这一天从什么时候算起, 提醒过几次)
        self.tick = 0.0
        self.boot = secrets.token_hex(6)       # 领取标记带上它；对不上的是重启前领的，算「待核对」


def _st(host) -> _State:
    st = host.__dict__.get("_topics")
    if st is None:
        st = host.__dict__["_topics"] = _State()
    return st


def _changed(host) -> None:
    # 换字典，使正在读取旧状态的异步任务不能把旧结果回填到新缓存。
    _st(host).users = {}


def _settings(brain) -> dict:
    s = lambda key: behavior.setting(brain, "topics", key)  # noqa: E731
    return dict(follow=s("follow_up"), max_asks=s("max_asks"), expire=s("expire_days"), inject=s("inject_max"),
                strict=s("sensitive_strict"))


def _proactive(brain) -> bool:
    """能不能主动跟进：功能开着、允许跟进，自动化没有暂停主动私聊（「暂停主动行为」、恢复备份后暂停都在这里拦）。"""
    return (behavior.enabled(brain, "topics") and behavior.setting(brain, "topics", "follow_up")
            and jobs.allowed(brain, "reach"))


def _quiet(brain) -> str:
    return str(brain.c("air", "quiet_hours", "02:00-08:30") or "")


def _name(host, uid: str) -> str:
    return display_name(getattr(host, "names", {}).get(uid, uid))


# ----------------------------------------------------------------------
# 记忆整理：说明和落库
# ----------------------------------------------------------------------

_RULE = """
另可用 cat=topic 记对方没了结、以后值得问起的事，type 取 plan计划|result等结果|goal目标|emotion情绪|life生活变动|paused暂停的话题|project长期项目|promise约定，琐事不记。text 不写相对时间；k 为关键词；when 照抄原话的时间（明天下午、下周三、月底、+3），没说留空；imp 取 1-3；涉及健康、感情、家庭变故、钱时 s 填 1。已有话题带 tid：有进展 act=update，有结果 act=done，不想聊 act=stop，text 写结果或原因。
{"op":"add","cat":"topic","source":5,%s"type":"plan","k":"面试","when":"明天下午","imp":2,"text":"去面试，有点紧张"}
{"op":"add","cat":"topic","tid":12,"act":"done","source":9,"text":"面试过了，下周入职"}"""
RULE_GROUP = _RULE % '"who":"QQ号",'
RULE_PRIVATE = _RULE % ""
# 开着时整理解析不要求话题操作带 text（act=stop 常常只给编号），否则只有这一条的回包会被判为无法解析、白白重试。
behavior.SUMMARY_CATS["topics"] = ("topic",)


def _topic_line(host, r, now: float, group: bool) -> str:
    who = f"{_name(host, r['uid'])}（QQ {r['uid']}）：" if group else ""
    when = when_text(r["due_at"], now, host.tz_hours)
    tail = "，".join(x for x in (when, "已问过" if r["status"] == "waiting" else "") if x)
    return f"#{r['id']} {who}{r['summary']}" + (f"〔{tail}〕" if tail else "")


@hook(SUMMARY_RULES, "topics")
def summary_rules(host, sess) -> str:
    """整理说明加上这一页的人已有的话题（群页只列公开的）。同步读一次库，走索引。"""
    db = host.db
    if sess.is_group:
        uids = db.topic_page_speakers(sess.sid)
        rows = db.topic_live(sess.persona, uids, ("public",), OPS_PER_PAGE, sid=sess.sid) if uids else []
    else:
        rows = db.topic_live(sess.persona, [sess.uid], limit=OPS_PER_PAGE)
    text = RULE_GROUP if sess.is_group else RULE_PRIVATE
    if rows:
        now = time.time()
        text += "\n已有话题（tid 只能用这里的编号）：\n" + "\n".join(_topic_line(host, r, now, sess.is_group) for r in rows)
    return text


def _detail(**items) -> str:
    return " ".join(f"{k}={v}" for k, v in items.items() if v not in ("", None))


def _stamp(ts: float, tz_hours: int) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, tz(tz_hours)).strftime("%m-%d_%H:%M")


def _close(tx, row, status: str, reason: str, *, actor: str = "auto", msg_id: int = 0, now: float | None = None):
    tx.topic_set(row["id"], now, status=status, close_reason=clip(reason, 40))
    tx.topic_unmark(row["id"])
    tx.topic_log(row["id"], "close" if status == "done" else "stop" if status == "stopped" else status,
                 actor=actor, msg_id=msg_id, detail=f"status={status}")


def _link_existing(tx, tid: int, uid: str, scopes, summary: str, key: str) -> None:
    mids = [int(m["id"]) for m in tx.list_memories("u:" + uid, scopes, 40)
            if m["cat"] == "event" and (related(m["content"], summary, key) or similarity(m["content"], summary) >= 0.4)]
    if mids:
        tx.topic_link(tid, mids)


def _evict(tx, persona: str, uid: str, now: float) -> None:
    live = sorted(tx.topic_live(persona, [uid], limit=200), key=lambda r: (r["importance"], r["updated"], r["id"]))
    for r in live[:max(len(live) - PER_USER, 0)]:
        tx.topic_set(r["id"], now, status="expired", close_reason="同时挂着的事太多，先放下")
        tx.topic_unmark(r["id"])
        tx.topic_log(r["id"], "expire", detail="reason=evicted")


@hook(SUMMARY_COMMIT, "topics")
def summary_commit(host, tx, sess, parsed, ctx) -> None:
    """取走 cat=topic 的操作，在整理页的同一事务里落库。来源行必须是话题本人的发言。"""
    ops = parsed["ops"]
    mine = [op for op in ops if str(op.get("cat", "") or "").strip().lower() == "topic"]
    if mine:
        taken = {id(op) for op in mine}
        ops[:] = [op for op in ops if id(op) not in taken]
    rng = ctx.get("msg_range")
    if not rng:
        return
    sid = str(ctx.get("src") or sess.sid)
    now = time.time()
    page = _Page(host, tx, sess, sid, rng, ctx, ops, now)
    for op in mine[:OPS_PER_PAGE]:
        page.apply(op)
    page.settle_holds()
    if page.touched:
        _changed(host)


class _Page:
    """一页整理里的话题操作。"""

    def __init__(self, host, tx, sess, sid, rng, ctx, ops, now):
        self.host, self.tx, self.sid, self.rng, self.ops, self.now = host, tx, sid, rng, ops, now
        self.persona = sess.persona
        self.group = sid.startswith("g:")
        self.speakers = ctx.get("speakers") or {}
        self.valid = {str(u) for u in ctx.get("valid_uids") or ()}
        self.default_uid = str(ctx.get("default_uid") or (sid[2:] if not self.group else ""))
        self.conf = _settings(host)
        self.touched = False

    def _source(self, op, uid):
        lines = _source_lines(op.get("source"))
        if not lines or not all(self.speakers.get(i) == uid for i in lines):
            return None, None
        msg = self.tx.topic_line(self.sid, self.rng[0], self.rng[1], lines[0])
        return lines, msg

    def apply(self, op) -> None:
        act = str(op.get("act") or "").strip().lower()
        tid = _int(op.get("tid") or (op.get("id") if act else 0))  # 不带 act 的 id 可能是记忆编号，不认
        act = act or ("update" if tid else "new")
        text = clip(str(op.get("text", "") or "").strip(), 60)
        if act in ("update", "done", "stop"):
            row = self.tx.topic_get(tid) if tid > 0 else None
            if row is None or row["status"] not in LIVE or row["persona"] != self.persona:
                return
            if self.group and (row["scope"] != "public" or row["sid"] != self.sid or row["uid"] not in self.valid):
                return  # 群页不能动私聊来的话题，也不能动这一页没出现的人的
            if not self.group and row["uid"] != self.default_uid:
                return
            lines, msg = self._source(op, row["uid"])
            if lines is None:
                return
            msg_id = int(msg["id"]) if msg else 0
            self._privatize(row)
            if act == "update":
                self._update(row, op, text, msg, merged=False)
            elif act == "done":
                _close(self.tx, row, "done", text or "对方说了结果", msg_id=msg_id, now=self.now)
                self._remember(row, text, lines)
            else:
                _close(self.tx, row, "stopped", text or "对方不想聊", msg_id=msg_id, now=self.now)
            self.touched = True
            return
        if act != "new" or not text:
            return
        uid = str(op.get("who") or "").strip() if self.group else self.default_uid
        if not uid or (self.group and uid not in self.valid):
            return
        lines, msg = self._source(op, uid)
        if lines is None:
            return
        key = _key(op.get("k"), text)
        said_when = str(op.get("when") or "").strip()
        if _forgotten(said_when + text, self.tx.forgotten_texts("u:" + uid)):
            return
        when = resolve_when(said_when, float(msg["ts"]) if msg else self.now, self.host.tz_hours)
        due, tz_hours = (when.at if when else 0.0), self.host.tz_hours
        if any(_match(text, key, due, r, tz_hours) for r in self.tx.topic_ignored(self.persona, uid)):
            return
        scopes = ("public",) if self.group else ("public", "private")
        same = next((r for r in self.tx.topic_live(self.persona, [uid], scopes, sid=self.sid if self.group else None)
                     if _match(text, key, due, r, tz_hours)), None)
        if same is not None:
            self._privatize(same)
            self._update(same, op, text, msg, merged=True)
        else:
            self._create(uid, op, text, key, msg)
        self.touched = True

    def _privatize(self, row) -> None:
        """私聊页动了群里记下的公开话题（更新、合并、标结果、不再提）：私聊里说的进展和结果都是私下的，
        这件事整条转成私聊范围，会话也改到他的私聊；挂在它上面还没发的群聊联系候选一起放弃。

        转了之后群聊提示（私聊记忆进群的闸门关着时）、群聊决策提示、群里主动联系、面板的群视图都只认
        scope='public' 且会话是那个群的话题，自然就不再出现。群页本来就不能动私聊话题，不会反过来改范围。"""
        if self.group or row["scope"] != "public":
            return
        self.tx.topic_set(row["id"], self.now, scope="private", sid=self.sid)
        self.tx.topic_log(row["id"], "update", ts=self.now, detail=_detail(scope="private", was=row["sid"]))
        for cid in self.tx.reach_for_topics([row["id"]]):
            cand = self.tx.reach_get(cid)
            if cand is not None and str(cand["target"]).startswith("g:"):
                self.tx.reach_set(cid, self.now, status="dropped")
                self.tx.reach_why_put(cid, "drop", "这件事后来在私聊里有了进展，转成私下的，不在群里提", self.now)
        self.touched = True

    def _timing(self, uid, op, kind, src_ts):
        when = resolve_when(op.get("when"), src_ts, self.host.tz_hours)
        rhythm = _rhythm(self.tx, uid, self.host.tz_hours, self.now)
        follow = plan_follow(when, kind, self.host.tz_hours, _quiet(self.host), rhythm)
        due = when.at if when else 0.0
        expires = due + AFTER_DUE if due else self.now + self.conf["expire"] * 86400
        return due, follow, expires

    def _create(self, uid, op, text, key, msg) -> None:
        kind = str(op.get("type") or "").strip().lower()
        src_ts = float(msg["ts"]) if msg else self.now
        if kind not in KINDS:
            kind = "plan" if str(op.get("when") or "").strip() else "life"
        due, follow, expires = self._timing(uid, op, kind, src_ts)
        sensitive = int(str(op.get("s", "")).strip().lower() in ("1", "true") or bool(SENSITIVE_RE.search(text)))
        tid = self.tx.topic_add(
            persona=self.persona, uid=uid, sid=self.sid, scope="public" if self.group else "private", summary=text,
            kind=kind, now=self.now, due_at=due, follow_after=follow, importance=min(max(_int(op.get("imp"), 2), 1), 3),
            sensitive=sensitive, src_msg_id=int(msg["id"]) if msg else 0, expires_at=expires, match_key=key)
        tz_hours = self.host.tz_hours
        self.tx.topic_log(tid, "create", msg_id=int(msg["id"]) if msg else 0, ts=self.now,
                          detail=_detail(kind=kind, due=_stamp(due, tz_hours), follow=_stamp(follow, tz_hours),
                                         s=sensitive or None))
        _link_existing(self.tx, tid, uid, ("public",) if self.group else ("public", "private"), text, key)
        _evict(self.tx, self.persona, uid, self.now)

    def _update(self, row, op, text, msg, merged: bool) -> None:
        """同一件事的新进展。时间以最新说法为准；对方又聊到了，算有回应。"""
        fields = {}
        if text and text != row["summary"]:
            fields["summary"] = text
        if str(op.get("when") or "").strip():
            src_ts = float(msg["ts"]) if msg else self.now
            due, follow, expires = self._timing(row["uid"], op, row["kind"], src_ts)
            if due:
                fields.update(due_at=due, follow_after=follow, expires_at=expires)
        elif not row["due_at"]:
            fields["expires_at"] = self.now + self.conf["expire"] * 86400
        if "imp" in op:
            fields["importance"] = max(row["importance"], min(max(_int(op.get("imp"), 2), 1), 3))
        if str(op.get("s", "")).strip().lower() in ("1", "true") or (text and SENSITIVE_RE.search(text)):
            fields["sensitive"] = 1
        key = _key(op.get("k"), "") if op.get("k") else ""
        if key and not row["match_key"]:
            fields["match_key"] = key
        if row["status"] == "waiting":
            fields.update(status="open", follow_after=fields.get("follow_after", 0.0))
        fields["unanswered"] = 0
        self.tx.topic_set(row["id"], self.now, **fields)
        mark = self.tx.topic_marks([row["id"]]).get(row["id"], {})
        if mark.get("claim") and mark.get("boot") != _st(self.host).boot:
            self.tx.topic_mark(row["id"], claim=None, claim_ts=None, boot=None)  # 重启前领了没下文的，有新进展就重新排
        names = ",".join(sorted(k for k in fields if k not in ("unanswered",)))
        self.tx.topic_log(row["id"], "merge" if merged else "update", msg_id=int(msg["id"]) if msg else 0,
                          ts=self.now, detail=_detail(fields=names, due=_stamp(fields.get("due_at", 0), self.host.tz_hours)))

    def _remember(self, row, result: str, lines) -> None:
        """有结果的事按重要程度转一条长期记忆，交给原来的记忆写入路径（遗忘、去重、出处、上限照常检查）。"""
        if row["importance"] < 2 or row["kind"] == "paused" or not result:
            return
        name = _name(self.host, row["uid"])
        text = clip(result if result.startswith(name) else name + result, 40)
        for op in self.ops:
            other = str(op.get("text", "") or "")
            if other and (same_fact(text, other, 0.5) or similarity(text, other) >= 0.5):
                return  # 模型这一页已经记了
        op = {"op": "add", "source": list(lines), "cat": "event", "kind": "fact", "tier": "long", "text": text}
        if self.group:
            op["who"] = row["uid"]
        self.ops.append(op)

    def settle_holds(self) -> None:
        """这一页已经看过的暂缓：整理确认过了，没关掉的就恢复。"""
        marks = self.tx.topic_marks()
        for tid, mark in marks.items():
            if mark.get("hold_sid") == self.sid and _int(mark.get("hold")) <= int(self.rng[1]):
                self.tx.topic_mark(tid, hold=None, hold_sid=None, hold_ts=None)
                self.touched = True


# ----------------------------------------------------------------------
# 聊天：当轮提醒、对方的话、她的回复
# ----------------------------------------------------------------------

def _live_for_turn(db, persona, uid, forced_id):
    rows = db.topic_live(persona, [uid])
    forced = db.topic_get(forced_id) if forced_id else None
    ids = [r["id"] for r in rows] + ([forced["id"]] if forced is not None else [])
    return rows, forced, db.topic_marks(ids)


def _remind_line(host, r, mode: str, now: float, private_in_group: bool) -> str:
    name = _name(host, r["uid"])
    summary = r["summary"]
    when = when_text(r["due_at"], now, host.tz_hours)
    fact = ("你记得" + ("" if summary.startswith(name) else name) + (when if when else "") + summary).rstrip("。")
    if mode == "related" and r["status"] == "waiting":
        tail = "。你问过他这件事，他现在说的可能就是回应，接住就好"
    elif mode == "related":
        tail = "。他这会儿说的可能就是这件事，接得上就自然接，别像在盘问"
    elif r["kind"] == "paused":
        tail = "。之前说好回头再聊，合适就接着聊，不合适就别提"
    elif r["kind"] == "promise":
        tail = "。你们约好了这件事，合适就提一句，不合适就别提"
    elif r["due_at"] > now:
        tail = "。事情还没到，聊得顺的话可以顺口问一句准备得怎么样，不合适就别提"
    else:
        tail = "。聊得顺的话可以顺口问问后来怎么样了，不合适就别提"
    line = fact + tail + "。"
    if r["sensitive"]:
        line += "这事比较私人，他不主动说就别追问细节。"
    if private_in_group and r["scope"] == "private":
        line += "（他私聊时说的，群里别点破）"
    return line


def _nudged_out(st, key, now: float) -> bool:
    since, n = st.nudged.get(key, (0.0, 0))
    return n >= NUDGE_MAX and now - since < 86400


@hook(TEMP_BLOCKS, "topics")
async def remind(host, ctx) -> list:
    """她正在回这个人：优先决策点名的那件，其次他这句话正在说的，再是到了跟进时间的。每轮最多 inject_max 条。"""
    conf = _settings(host)
    if not ctx.uid or conf["inject"] <= 0:
        return []
    verdict = ctx.event.get_extra("baifan_decision") if ctx.event is not None else None
    forced_id = _int(getattr(verdict, "topic_id", 0)) if getattr(verdict, "action", "") == "FOLLOW_UP" else 0
    db = host.db
    rows, forced, marks = await db.run(_live_for_turn, db, ctx.persona, ctx.uid, forced_id)

    def allowed(r):
        if r["scope"] == "public":
            return r["sid"] == ctx.sid if ctx.is_group else r["uid"] == ctx.uid
        return ctx.private_ok and r["uid"] == ctx.uid

    def hushed(r):
        """私聊里来的事，群里只有他本人这句话正说到才带：到点了、决策点名了都不当众提。"""
        return ctx.is_group and r["scope"] != "public" and not related(ctx.text, r["summary"], r["match_key"])

    rows = [r for r in rows if allowed(r) and not hushed(r)]
    if forced is not None and (forced["persona"] != ctx.persona or forced["status"] not in LIVE
                               or not allowed(forced) or hushed(forced)):
        forced = None
    st, now = _st(host), ctx.now
    blocked = lambda r: bool(marks.get(r["id"], {}).get("hold") or marks.get(r["id"], {}).get("claim"))  # noqa: E731
    can_ask = (lambda r: r["status"] == "open" and not blocked(r) and not (conf["strict"] and r["sensitive"])  # noqa: E731
               and r["asked"] < conf["max_asks"] and r["unanswered"] < QUIET_ASKS)
    picks: list[tuple] = []
    if forced is not None:
        if related(ctx.text, forced["summary"], forced["match_key"]):
            picks.append((forced, "related"))
        elif _proactive(host) and can_ask(forced):
            picks.append((forced, "forced"))
    for r in rows:
        if all(p[0]["id"] != r["id"] for p in picks) and related(ctx.text, r["summary"], r["match_key"]):
            picks.append((r, "related"))
    if not ctx.chime and _proactive(host):
        due = sorted((r for r in rows if 0 < r["follow_after"] <= now and can_ask(r)
                      and now - st.shown.get((ctx.sid, r["id"]), 0) >= INJECT_GAP
                      and not _nudged_out(st, (ctx.sid, r["id"]), now)),
                     key=lambda r: (-r["importance"], r["follow_after"], r["id"]))
        picks += [(r, "due") for r in due if all(p[0]["id"] != r["id"] for p in picks)]
    picks = picks[:conf["inject"]]
    if not picks:
        return []
    for r, mode in picks:
        if mode in ("due", "forced"):
            st.shown[(ctx.sid, r["id"])] = now
            since, n = st.nudged.get((ctx.sid, r["id"]), (now, 0))
            st.nudged[(ctx.sid, r["id"])] = (now, 1) if now - since >= 86400 else (since, n + 1)
    st.injected[ctx.sid] = (now, ctx.uid, [(r["id"], r["summary"], r["match_key"], mode) for r, mode in picks])
    lines = [_remind_line(host, r, mode, now, ctx.is_group) for r, mode in picks]
    return ["（他还没了结的事，只作提醒，不是任务）\n" + "\n".join(f"- {x}" for x in lines)]


@hook(ON_MESSAGE, "topics")
def heard(host, sess, p, msg_id, now) -> None:
    """便宜的本地规则：只对有没了结话题的人、带「结果 / 不想聊」说法或正等着他回应的消息起一个后台检查。"""
    text = sess.text
    if not sess.uid or not text:
        return
    hint = bool(STOP_RE.search(text) or RESULT_RE.search(text) or _hushed_now(text))
    users = _st(host).users
    key = (sess.persona, sess.uid)
    if key in users and (users[key] is None or not (hint or users[key])):
        return
    host.spawn(_inspect(host, sess, int(msg_id), now, hint))


async def _inspect(host, sess, msg_id: int, now: float, hint: bool) -> None:
    st, db = _st(host), host.db
    users, key = st.users, (sess.persona, sess.uid)
    if key not in users:
        waiting = await db.run(db.topic_user_state, *key)
        users[key] = waiting
        if len(users) > USER_CACHE_LIMIT:
            users.pop(next(iter(users)))
        # 期间有新话题或有人刚刚追问过，直接检查本条消息，避免错过拒绝或回应。
        if users is st.users and (waiting is None or not (hint or waiting)):
            return
    elif users[key] is None or not (hint or users[key]):
        return
    if await db.run(_inspect_sync, db, sess, msg_id, now, dict(st.shown)):
        _changed(host)


# 「结果还没出来」「还在等」：提到了结果两个字，其实是还没有结果
_NOT_YET = re.compile(r"还没|还未|尚未|没出|未出|在等|等通知|等消息|等结果|不知道|没消息|没下文")
# 明说了是什么结果的，上面那几个字压不住它：「面试通过了等通知入职」「不知道为啥面试通过了」
_OUTCOME = re.compile(r"通过|过了|没过|挂了|拿到|录取|落榜|上岸|考完|面完|搞定|黄了|取消|不去了|入职|签了")
# 这半句说的是别人的事：「我朋友面试过了」。「姐妹们我面试过了」「哥我面试过了」是在喊人，说的还是他自己
_SOMEONE = re.compile(r"^(?:我|咱)?(?:的)?(?:朋友|同学|同事|室友|舍友|对象|老公|老婆|男朋友|女朋友|爸|妈|哥|姐|弟|妹|儿子|女儿|老板|领导|邻居|闺蜜|兄弟)(?![们呀啊哎诶，,])(?!.{0,3}我)"
                      r"|^(?:他|她|他们|她们|人家|别人|对方)")


def _clauses(text: str) -> list[str]:
    return [c.strip() for c in re.split(r"[，,。；;！!？?\n~～…]+", text) if c.strip()]


def _has_result(clause: str) -> bool:
    if not RESULT_RE.search(clause) or _SOMEONE.search(clause):
        return False
    return not _NOT_YET.search(clause) or bool(_OUTCOME.search(clause))


def _about(text: str, r, others=()) -> tuple[bool, bool]:
    """「别问」「有结果了」落在哪件事上。平时照整句算（「面试的事，别问了」就是在说面试）；
    只有这一句同时说到了两件以上记着的事，才按半句拆：「面试别问了，考驾照可以问」只停面试，
    「驾照考完了，面试还没去」只有驾照有结果。没点名是哪件的半句（「别问了」），跟着它挨着的那半句走。
    others 是这句话里还说到的别的事。返回这件事（要不要停, 是不是有了结果）。"""
    parts = _clauses(text)
    mine = [text]
    if others and len(parts) > 1:
        rows = [r, *others]
        named = [{i for i, x in enumerate(rows) if related(c, x["summary"], x["match_key"])} for c in parts]
        said = [bool(STOP_RE.search(c) or _hushed_now(c) or _has_result(c)) for c in parts]
        for i, got in enumerate(named):   # 没点名的半句：跟前一句，开头的跟后一句
            if not got:
                back = set()
                for j in range(i - 1, -1, -1):   # 「面试，驾照，别问了」：前面连着几句只报了名字的，都算上
                    back |= named[j]
                    if said[j] or not named[j]:
                        break
                named[i] = back or next((n for n in named[i + 1:] if n), set())
        mine = [c for c, got in zip(parts, named) if 0 in got] or [text]
    stop = any(STOP_RE.search(c) or _hushed_now(c) for c in mine)
    return stop, any(_has_result(c) for c in mine)


def _hushed_now(text: str) -> bool:
    return len(text) <= 60 and any(c in text for c in "别不甭少换") and any(HUSH_RE.fullmatch(part.strip()) for part in re.split(r"[，。！？!?,.~～…\s]+", text) if part.strip())


def _meant(db, sess, rows, now: float, shown: dict, hush: bool) -> list:
    """她标的没说是哪一件：话里对得上的才算；一件都对不上，就只算刚问过他、刚提醒过她的最近那一件。"""
    if near := [r for r in rows if related(sess.text, r["summary"], r["match_key"])]:
        return near
    recent = []
    for r in rows:
        at = r["last_asked"] if (r["status"] == "waiting" and now - r["last_asked"] < 6 * 3600
                                 and db.topic_ask_sid(r["id"]) == sess.sid) else 0
        if hush and now - (seen := shown.get((sess.sid, r["id"]), 0)) < INJECT_GAP:
            at = max(at, seen)
        if at:
            recent.append((at, r["id"], r))
    return [max(recent)[2]] if recent else []


def _inspect_sync(db, sess, msg_id: int, now: float, shown=None, told=None) -> bool:
    """对方说了结果就暂缓（等整理确认），说不想聊就停，正等着他回应的记一次回应。
    told：词表没认出，她读完标了「别问」「结果」，按她说的走一遍；是不是在说这件事仍照原来的条件看。"""
    rows = (db.topic_live(sess.persona, [sess.uid], ("public",), sid=sess.sid)
            if sess.sid.startswith("g:") else db.topic_live(sess.persona, [sess.uid]))
    if not rows:
        return False
    text = sess.text
    hushed = _hushed_now(text)
    stop, result = STOP_RE.search(text) or hushed, RESULT_RE.search(text)
    if told is not None:
        hushed = stop = "drop" in told
        result = "done" in told
        rows = _meant(db, sess, rows, now, shown or {}, stop)
    changed = False
    with db.transaction():
        said_stop, said_result = stop, result
        spoken = [r for r in rows if related(text, r["summary"], r["match_key"])] if told is None else []
        for r in rows:
            near = told is not None or related(text, r["summary"], r["match_key"])
            stop, result = said_stop, said_result
            if told is None and near:
                stop, result = _about(text, r, [x for x in spoken if x["id"] != r["id"]])
            elif told is None and result and not any(_has_result(c) for c in _clauses(text) or [text]):
                result = None
            asked_here = False
            if r["status"] == "waiting" and now - r["last_asked"] < 6 * 3600:
                asked_here = db.topic_ask_sid(r["id"]) == sess.sid
            if stop and not (near or asked_here):
                # 刚拿这件事提醒过她，他紧跟着整句说别问了：多半就是在说这件
                asked_here = now - (shown or {}).get((sess.sid, r["id"]), 0) < INJECT_GAP and hushed
            if stop and (near or asked_here):
                _close(db, r, "stopped", "对方说不想聊", actor="user", msg_id=msg_id, now=now)
                if told is None:
                    tells.heard(db, msg_id, "drop")
                changed = True
                continue
            if r["status"] == "waiting" and r["unanswered"] and (near or asked_here):
                db.topic_set(r["id"], now, unanswered=0)
                db.topic_log(r["id"], "answer", actor="user", msg_id=msg_id, ts=now)
                changed = True
            if result and (near or asked_here):
                if told is None:
                    tells.heard(db, msg_id, "done")
                mark = db.topic_marks([r["id"]]).get(r["id"], {})
                if not mark.get("hold"):
                    db.topic_mark(r["id"], hold=msg_id, hold_sid=sess.sid, hold_ts=now)
                    db.topic_log(r["id"], "hold", actor="user", msg_id=msg_id, ts=now)
                    changed = True
    return changed


async def told(host, persona: str, sid: str, uid: str, ids, now: float, kinds) -> bool:
    """她标了「别问」「结果」：返回这个人在这儿有没有还记着的事；kinds 里的当场生效。"""
    db = host.db

    def run():
        scopes = dict(scopes=("public",), sid=sid) if sid.startswith("g:") else {}
        if not db.topic_live(persona, [uid], **scopes):
            return False, False
        text = " ".join(str(r["text"]) for r in map(db.get_message, ids) if r)
        sess = behavior.Scene(sid, uid, sid.startswith("g:"), persona, now, "", not sid.startswith("g:"), text)
        return True, bool(kinds) and _inspect_sync(db, sess, ids[-1], now, dict(_st(host).shown), kinds)

    live, changed = await db.run(run)
    if changed:
        _changed(host)
    return live


@hook(ON_BOT_SENT, "topics")
def bot_sent(host, sid, msg_id, kind, now) -> None:
    """她这句回复真问到了提醒过的事，才记一次追问。主动私聊由那边自己调 asked()。"""
    if kind != "reply":
        return
    entry = _st(host).injected.pop(sid, None)
    if not entry or now - entry[0] > 600:
        return
    asking = [t for t in entry[2] if t[3] in ("due", "forced")]
    if asking:
        host.spawn(_check_asked(host, int(msg_id), asking, now))


async def _check_asked(host, msg_id: int, asking, now: float) -> None:
    said = await host.db.run(host.db.topic_message_text, msg_id)
    named = [t for t in asking if related(said, t[1], t[2])]
    if not named and ASKED_RE.search(said or ""):
        named = asking[:1]  # 没点名就算在排最前的那件上，不然次数永远记不上，会一直追着问
    for tid, *_ in named:
        await asked(host, tid, msg_id, now)


# ----------------------------------------------------------------------
# 定时：过期、等回应超时、补关联、清标记
# ----------------------------------------------------------------------

@hook(TICKERS, "topics")
async def 未完话题(host, now: float) -> None:
    st = _st(host)
    if now - st.tick < TICK_GAP:
        return
    st.tick = now
    st.shown = {k: v for k, v in st.shown.items() if now - v < INJECT_GAP}
    st.nudged = {k: v for k, v in st.nudged.items() if now - v[0] < 86400}
    st.injected = {k: v for k, v in st.injected.items() if now - v[0] < 600}
    if await host.db.run(_maintain, host, host.db, now, jobs.allowed(host, "reach")):
        _changed(host)


def _maintain(host, db, now: float, proactive: bool) -> bool:
    changed = False
    with db.transaction():
        for r in db.topic_expired(now):
            db.topic_set(r["id"], now, status="expired", close_reason="过了时间没有下文")
            db.topic_unmark(r["id"])
            db.topic_log(r["id"], "expire", ts=now)
            changed = True
        if proactive:
            # 问过等了半天：回过话的交给整理和聊天去接，没回的隔两天再排；连着没回的由 due() 挡住。
            for r in db.topic_waiting_since(now - WAIT_REPLY):
                follow = 0.0
                if r["unanswered"] and r["unanswered"] < QUIET_ASKS:
                    follow = _settle_from(host, db, r, now + 2 * 86400)
                db.topic_set(r["id"], now, status="open", follow_after=follow)
                db.topic_log(r["id"], "reopen", ts=now, detail=_detail(unanswered=r["unanswered"]))
                changed = True
        for r in db.topic_unlinked(now - 3 * 86400):
            subject = "u:" + r["uid"]
            if _forgotten(r["summary"], db.forgotten_texts(subject)):
                _forget_row(db, r, now)
                changed = True
                continue
            mids = [int(m["id"]) for m in db.topic_origin_memories(subject, r["sid"], r["src_msg_id"])
                    if m["cat"] == "event" and (related(m["content"], r["summary"], r["match_key"])
                                                 or similarity(m["content"], r["summary"]) >= 0.3)]
            if mids:
                db.topic_link(r["id"], mids)
        db.topic_unmark_stale()
    return changed


def _settle_from(host, db, r, ts: float) -> float:
    zone = tz(host.tz_hours)
    t = datetime.fromtimestamp(ts, zone)
    wake, sleep = _rhythm(db, r["uid"], host.tz_hours, ts)
    morning = min(max(MORNING, wake + 60), 780)
    return _settle((t.date(), EVENING), zone, _quiet(host), morning, max(9 * 60, wake), min(22 * 60, sleep - 30))


def _forget_row(db, r, now: float) -> None:
    db.topic_set(r["id"], now, status="forgotten", close_reason="", summary="", match_key="")
    db.topic_unmark(r["id"])
    db.topic_log(r["id"], "forget", ts=now)


@hook(ON_FORGET)
def forgotten(tx, mids, texts, *, subject: str = "") -> None:
    """用户让忘（/忘记、面板遗忘）的同一事务里：关联到这些记忆的话题已由 behavior.forgotten 先作废；
    这里再按原文比对一遍（没来得及关联的）。整理模型删记忆不走这里，话题照旧。

    不看开关：功能关了以后留下的话题也要跟着忘。没有命中时什么都不写。"""
    now = time.time()
    for text in texts:
        if subject.startswith("u:"):
            rows = tx.topic_for_forget(uid=subject[2:])
        elif subject.startswith("g:"):
            rows = tx.topic_for_forget(sid=subject)
        else:
            continue
        for r in rows:
            if _forgotten(r["summary"], [text]) or (r["close_reason"] and _forgotten(r["close_reason"], [text])):
                _forget_row(tx, r, now)
    for r in tx.topic_forgotten_with_text():
        tx.topic_set(r["id"], now, close_reason="")  # 按关联作废的那些，结果文字也不留
    tx.topic_unmark_stale()


def _link_gone(db, tid: int) -> bool:
    """引用的记忆已不在库里（不是经 /忘记 删的）：这件事是不是他让忘掉的（降回 2.3.2 期间 /忘记 的情况）。"""
    r = db.topic_get(tid)
    if r is None:
        return False
    gone = db.forgotten_texts("u:" + r["uid"]) + (db.forgotten_texts(r["sid"]) if r["sid"].startswith("g:") else [])
    return _forgotten(r["summary"], gone) or bool(r["close_reason"] and _forgotten(r["close_reason"], gone))


behavior.LINK_GONE["topic"] = _link_gone


# ----------------------------------------------------------------------
# 给决策模块的提示：只给公开的
# ----------------------------------------------------------------------

async def decision_hints(host, gid: str, uids: list[str], now: float) -> list[str]:
    if not behavior.enabled(host, "topics") or not uids:
        return []
    persona = behavior.persona_key(host, host.get_sess(f"g:{gid}").umo)
    rows = await host.db.run(host.db.topic_live, persona, list(uids), ("public",), sid=f"g:{gid}")
    strict = behavior.setting(host, "topics", "sensitive_strict")
    rows = [r for r in rows if r["scope"] == "public" and not (strict and r["sensitive"])]
    rows.sort(key=lambda r: (not (0 < r["follow_after"] <= now), -r["importance"], -r["updated"]))
    out = []
    for r in rows[:4]:
        when = when_text(r["due_at"], now, host.tz_hours)
        out.append(f"#{r['id']} {_name(host, r['uid'])}：{(when + ' ') if when else ''}{r['summary']}")
    return out


try:
    from . import decision as _decision
except ImportError:  # 决策模块在另一个分支，没合进来时跳过
    _decision = None
if _decision is not None and decision_hints not in getattr(_decision, "HINTS", [decision_hints]):
    _decision.HINTS.append(decision_hints)


# ----------------------------------------------------------------------
# 对外接口（主动联系一侧调用，签名见接口约定第 4 节）
# ----------------------------------------------------------------------

def _item(host, r, now: float) -> dict:
    when = when_text(r["due_at"], now, host.tz_hours)
    return dict(id=int(r["id"]), uid=str(r["uid"]), sid=r["sid"], scope=r["scope"], persona=r["persona"],
                summary=r["summary"], kind=r["kind"], due_at=float(r["due_at"]), follow_after=float(r["follow_after"]),
                importance=int(r["importance"]), asked=int(r["asked"]), sensitive=bool(r["sensitive"]),
                created=float(r["created"]), updated=float(r["updated"]), src_msg_id=int(r["src_msg_id"]),
                name=_name(host, r["uid"]), when=when,
                line=f"{_name(host, r['uid'])}{(when + ' ') if when else ''}{r['summary']}")


def _due_rows(db, conf, persona, now, uid, limit, *, group_sid=None, exclude=(), queue=False):
    """先按用户或本群限定范围，再跳过暂缓和已领取项。不让前一页挤掉后面的有效候选。"""
    out = []
    page_size = min(100, max(12, limit * 2))
    offset = 0
    while len(out) < limit:
        rows = db.topic_due_rows(persona, now, uid, conf["max_asks"], QUIET_ASKS, conf["strict"],
                                 page_size, group_sid=group_sid, offset=offset)
        marks = db.topic_marks([r["id"] for r in rows])
        for r in rows:
            mark = marks.get(r["id"], {})
            if mark.get("claim") or mark.get("hold") or r["uid"] in exclude:
                continue
            if queue and mark.get("queue_revision") == r["revision"]:
                after = mark.get("queue_after")
                if isinstance(after, (float, int)) and (not after or after > now):
                    continue
            out.append(r)
            if len(out) >= limit:
                break
        if len(rows) < page_size:
            break
        offset += len(rows)
    return out


def queue_items(brain, persona, now, *, uid=None, group_sid=None, exclude=(), limit=3):
    """在队列工作线程中筛选，不为没有入选的候选扫描积压聊天。发送前仍由 prepare_queue 复核。"""
    if not _proactive(brain):
        return []
    rows = _due_rows(brain.db, _settings(brain), persona, now, uid, limit, group_sid=group_sid,
                     exclude=exclude, queue=True)
    return [_item(brain, r, now) for r in rows]


async def due(brain, persona: str, now: float, *, uid: str | None = None, limit: int = 5) -> list[dict]:
    """到了跟进时间、状态为 open 的话题。外部调用者仍可读取每项的待整理会话 digest。"""
    if not _proactive(brain):
        return []
    conf, db = _settings(brain), brain.db

    def fetch():
        return [(_item(brain, r, now) | {"digest": _backlog(db, r, now)})
                for r in _due_rows(db, conf, persona, now, uid, int(limit))]
    return await db.run(fetch)


async def claim(brain, topic_id: int, token: str, now: float) -> bool:
    """事务内领取，领到才能去发。重启前领了没下文的（待核对）不会再被领取，也不自动补发。"""
    if not token or not _proactive(brain):
        return False
    conf, st, db = _settings(brain), _st(brain), brain.db

    def run():
        with db.transaction():
            r = db.topic_get(topic_id)
            if (r is None or r["status"] != "open" or not 0 < r["follow_after"] <= now
                    or (r["expires_at"] and r["expires_at"] <= now)
                    or r["asked"] >= conf["max_asks"] or r["unanswered"] >= QUIET_ASKS
                    or (conf["strict"] and r["sensitive"])):
                return False
            mark = db.topic_marks([topic_id]).get(int(topic_id), {})
            if mark.get("claim") or mark.get("hold"):
                return False
            db.topic_mark(topic_id, claim=str(token), claim_ts=now, boot=st.boot)
            db.topic_log(topic_id, "claim", ts=now)
            return True
    return await db.run(run)


async def asked(brain, topic_id: int, msg_id: int, now: float) -> None:
    """追问已发出：记一次追问，转「等回应」，去掉领取标记。"""
    db = brain.db

    def run():
        with db.transaction():
            r = db.topic_get(topic_id)
            if r is None or r["status"] not in LIVE:
                return False
            db.topic_set(topic_id, now, status="waiting", asked=r["asked"] + 1, last_asked=now,
                         unanswered=r["unanswered"] + 1)
            db.topic_mark(topic_id, claim=None, claim_ts=None, boot=None)
            db.topic_log(topic_id, "ask", msg_id=int(msg_id or 0), ts=now, detail=f"n={r['asked'] + 1}")
            return True
    if await db.run(run):
        _changed(brain)


def release_claim(db, topic_id: int, token: str, *, queue_after=None, revision=None) -> None:
    """调用者持有事务。仅在话题未改变时记录本轮主动任务的冷却，不影响普通聊天或管理员改期。"""
    mark = db.topic_marks([topic_id]).get(int(topic_id), {})
    if not token or mark.get("claim") != str(token):
        return
    extra = {}
    if queue_after is not None and revision is not None and not mark.get("hold"):
        row = db.topic_get(topic_id)
        if row and row["status"] == "open" and row["revision"] == revision:
            extra = dict(queue_after=queue_after, queue_revision=revision)
    db.topic_mark(topic_id, claim=None, claim_ts=None, boot=None, **extra)
    db.topic_log(topic_id, "release")


async def release(brain, topic_id: int, token: str) -> None:
    """放弃本次追问：只认自己领的那一次。"""
    db = brain.db

    def run():
        with db.transaction():
            release_claim(db, topic_id, token)
    await db.run(run)


async def still_open(brain, topic_id: int) -> bool:
    """发送前复核：仍是 open、没被暂缓、这个人没有可能已经说了结果的积压消息，而且现在仍允许主动跟进。

    已经问过在等回应（waiting）的也返回 False。积压没整理完时返回 False，见 needs_digest / digest。"""
    if not _proactive(brain):
        return False
    db = brain.db
    r = await db.run(db.topic_get, topic_id)
    if r is None or r["status"] != "open" or (_settings(brain)["strict"] and r["sensitive"]):
        return False
    if (await db.run(db.topic_marks, [topic_id])).get(int(topic_id), {}).get("hold"):
        return False
    return not await db.run(_backlog, db, r, time.time())


def _backlog(db, r, now: float) -> list[str]:
    """这个人还没整理的话里，可能说到这件事的会话：他的私聊有就算；群里只算字面沾边的。"""
    out: list[str] = []
    for sid, _, text in db.topic_backlog(r["uid"], now - 7 * 86400):
        if sid in out:
            continue
        if sid == "p:" + r["uid"] or related(text, r["summary"], r["match_key"]):
            out.append(sid)
    return out


async def needs_digest(brain, topic_id: int) -> list[str]:
    """发送前要先整理的会话。空列表表示不用等。"""
    db = brain.db
    r = await db.run(db.topic_get, topic_id)
    return [] if r is None else await db.run(_backlog, db, r, time.time())


def _digest_size(brain, sid, from_queue):
    db = brain.db
    if from_queue:
        # 同一页连续失败，队列不能因另一个候选或新的一天重置重试上限。
        # 常规后台整理与手动整理仍按自己的规则恢复，不改失败页或进度。
        first, count, ts = db.summary_retry(sid)
        if count >= 3 and ts is not None:
            page, _ = db.summary_page(sid, 150, brain.BACKLOG_JUMP, readonly=True)
            if page and int(page[0]["id"]) == first:
                return -1
    elif brain._summary_paused(sid):
        return -1
    return min(db.topic_rows_after(sid), 150)


async def _digest_pages(brain, topic_id, sids, *, from_queue):
    """返回 (积压已清空, 本轮是否尝试过整理)。主动队列每轮至多额外整理一页。"""
    if not brain.cb("memory", "enabled", True) or not jobs.allowed(brain, "summary"):
        return False, False
    called = False
    for _ in range(1 if from_queue else 3):
        if not sids:
            return True, called
        for sid in sids:
            size = await brain.db.run(_digest_size, brain, sid, from_queue)
            if size < 0:
                return False, called
            if size:
                called = True
                if await brain.summarize(sid, limit=size) < 0:
                    return False, called
                if from_queue:
                    break
        sids = await needs_digest(brain, topic_id)
    return not sids, called


async def digest(brain, topic_id: int) -> bool:
    """主动整理积压，交给整理任务的退避策略处理失败。"""
    clean, _ = await _digest_pages(brain, topic_id, await needs_digest(brain, topic_id), from_queue=False)
    return clean


async def prepare_queue(brain, topic_id: int) -> tuple[bool, bool]:
    """候选队列专用，失败页已暂停且未调用模型时本轮可让给其他人。"""
    called = False
    sids = await needs_digest(brain, topic_id)
    if sids:
        clean, called = await _digest_pages(brain, topic_id, sids, from_queue=True)
        if not clean:
            return False, called
    return await still_open(brain, topic_id), called


async def ready_to_ask(brain, topic_id: int) -> bool:
    """对外接口。领取后整理积压、复核，调用者发送前仍需再次检查。"""
    sids = await needs_digest(brain, topic_id)
    if sids:
        clean, _ = await _digest_pages(brain, topic_id, sids, from_queue=False)
        if not clean:
            return False
    return await still_open(brain, topic_id)


async def drop_session(brain, sid: str, *, keep_topics: bool = True) -> int:
    """删除会话时调用。默认保留话题（话题跟着人走，换个窗口也接得上）；keep_topics=False 才删掉这个会话里建的。"""
    if keep_topics or not behavior.ready(brain):
        return 0
    n = await brain.db.run(brain.db.topic_drop_sid, sid)
    if n:
        _changed(brain)
    return n


# ----------------------------------------------------------------------
# 面板用的管理函数（页面由面板阶段做）。所有改动写 bf_topic_events，actor='admin'。
# 参数不对抛 ValueError（文字可直接给用户看）。
# ----------------------------------------------------------------------

def _ready(brain) -> None:
    if not behavior.ready(brain):
        raise ValueError("新功能数据表还没建好，暂时不能管理未完话题。")


def _panel_item(brain, r, mark: dict, now: float) -> dict:
    item = _item(brain, r, now)
    item.update(status=r["status"], status_label=STATUS_LABEL.get(r["status"], r["status"]),
                kind_label=KIND_LABEL.get(r["kind"], r["kind"]), unanswered=int(r["unanswered"]),
                last_asked=float(r["last_asked"]), expires_at=float(r["expires_at"]), match_key=r["match_key"],
                close_reason=r["close_reason"], revision=int(r["revision"]),
                follow_text=when_text(r["follow_after"], now, brain.tz_hours),
                claimed=bool(mark.get("claim")), unsure=bool(mark.get("claim")) and mark.get("boot") != _st(brain).boot,
                held=bool(mark.get("hold")))
    return item


async def admin_list(brain, *, status: str = "", uid: str = "", gid: str = "", persona: str | None = None,
                     page: int = 1, size: int = 20) -> dict:
    """列表。status 取 STATUSES 之一或 live（open+waiting），空为全部；gid 只看在这个群里建的。"""
    _ready(brain)
    where, args = ["status != 'forgotten'"], []
    if status == "live":
        where.append("status IN ('open','waiting')")
    elif status:
        if status not in STATUSES:
            raise ValueError("没有这个状态。")
        where.append("status = ?")
        args.append(status)
    if uid:
        where.append("uid = ?")
        args.append(str(uid))
    if gid:
        where.append("sid = ?")
        args.append("g:" + str(gid))
    if persona is not None:
        where.append("persona = ?")
        args.append(persona)
    page, size = max(_int(page, 1), 1), min(max(_int(size, 20), 1), 100)
    db = brain.db
    total, rows = await db.run(db.topic_page, where, args, page, size)
    marks = await db.run(db.topic_marks, [r["id"] for r in rows])
    now = time.time()
    return dict(total=total, page=page, size=size,
                items=[_panel_item(brain, r, marks.get(r["id"], {}), now) for r in rows])


async def admin_detail(brain, topic_id: int) -> dict:
    """单条详情：字段、事件记录、关联的记忆。"""
    _ready(brain)
    db = brain.db

    def run():
        r = db.topic_get(topic_id)
        if r is None or r["status"] == "forgotten":
            return None
        links = [(mid, db.get_memory(mid)) for mid in db.topic_links(topic_id)]
        return r, db.topic_events(topic_id), db.topic_marks([topic_id]).get(int(topic_id), {}), links
    got = await db.run(run)
    if got is None:
        raise ValueError("这条话题不存在。")
    r, events, mark, links = got
    item = _panel_item(brain, r, mark, time.time())
    item["events"] = [dict(ts=float(e["ts"]), kind=e["kind"], actor=e["actor"], msg_id=int(e["msg_id"]),
                           detail=e["detail"]) for e in events]
    item["memories"] = [dict(id=mid, content=m["content"] if m is not None else "") for mid, m in links]
    return item


def _admin_change(brain, topic_id, fn):
    _ready(brain)
    db = brain.db

    def run():
        with db.transaction():
            r = db.topic_get(topic_id)
            if r is None:
                raise ValueError("这条话题不存在。")
            return fn(db, r, time.time())
    return db.run(run)


async def admin_edit(brain, topic_id: int, *, summary: str | None = None, due_at: float | None = None,
                     follow_after: float | None = None, importance: int | None = None,
                     sensitive: bool | None = None, kind: str | None = None) -> dict:
    """改摘要和时间。只改了预计时间时按同样的习惯重排跟进时间；due_at=0 表示没有预计时间（不主动问）。"""
    fields: dict = {}
    if summary is not None:
        text = str(summary).strip()
        if not text or len(text) > 60 or re.search(r"[\x00-\x1f\x7f]", text):
            raise ValueError("摘要写一行，最长 60 字。")
        fields["summary"] = text
    for name, value in (("due_at", due_at), ("follow_after", follow_after)):
        if value is not None:
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise ValueError("时间不对。") from None
            if not 0 <= value < 4102444800:
                raise ValueError("时间不对。")
            fields[name] = value
    if importance is not None:
        if _int(importance, -1) not in (1, 2, 3):
            raise ValueError("重要程度取 1 到 3。")
        fields["importance"] = _int(importance)
    if sensitive is not None:
        fields["sensitive"] = int(bool(sensitive))
    if kind is not None:
        if kind not in KINDS:
            raise ValueError("没有这个类型。")
        fields["kind"] = kind
    if not fields:
        raise ValueError("没有要改的内容。")

    def change(db, r, now):
        if r["status"] == "forgotten":
            raise ValueError("已遗忘的话题不能再改。")
        if "due_at" in fields:
            due_at = fields["due_at"]
            if "follow_after" not in fields:
                when = None
                if due_at:
                    local = datetime.fromtimestamp(due_at, tz(brain.tz_hours))
                    when = When(due_at, bool(local.hour or local.minute), False)
                fields["follow_after"] = plan_follow(when, fields.get("kind", r["kind"]), brain.tz_hours, _quiet(brain),
                                                     _rhythm(db, r["uid"], brain.tz_hours, now))
            fields["expires_at"] = (due_at + AFTER_DUE if due_at
                                    else now + behavior.setting(brain, "topics", "expire_days") * 86400)
        db.topic_set(r["id"], now, **fields)
        db.topic_log(r["id"], "edit", actor="admin", ts=now, detail=_detail(fields=",".join(sorted(fields))))
        return db.topic_get(r["id"])
    row = await _admin_change(brain, topic_id, change)
    _changed(brain)
    return _panel_item(brain, row, {}, time.time())


async def admin_close(brain, topic_id: int, *, status: str = "done") -> None:
    """手动关闭：done（已有结果）或 stopped（不再提）。"""
    if status not in ("done", "stopped"):
        raise ValueError("只能关成「已有结果」或「不再提」。")

    def change(db, r, now):
        if r["status"] not in LIVE:
            raise ValueError("这条话题已经结束了。")
        _close(db, r, status, "管理员关闭", actor="admin", now=now)
    await _admin_change(brain, topic_id, change)
    _changed(brain)


async def admin_ignore(brain, topic_id: int) -> None:
    """永久忽略：这件事不再跟进，之后整理出同一件事也不再建。只留摘要和关键词防重，365 天后清掉。"""
    def change(db, r, now):
        if r["status"] == "forgotten":
            raise ValueError("已遗忘的话题不能忽略。")
        db.topic_set(r["id"], now, status="ignored", close_reason="")
        db.topic_unmark(r["id"])
        db.topic_log(r["id"], "ignore", actor="admin", ts=now)
    await _admin_change(brain, topic_id, change)
    _changed(brain)


async def admin_delete(brain, topic_id: int) -> None:
    """删除：连同事件记录和记忆关联（临时触发器）。之后同一件事还能被重新识别；不想再建用永久忽略。"""
    _ready(brain)
    if not await brain.db.run(brain.db.topic_delete, topic_id):
        raise ValueError("这条话题不存在。")
    behavior.count(brain, "话题删除")
    _changed(brain)


def _resolve_claim(db, r, now: float, sent: bool) -> None:
    """在调用者的写事务中处理话题领取，与主动联系历史同步提交。"""
    mark = db.topic_marks([r["id"]]).get(int(r["id"]), {})
    if not mark.get("claim"):
        raise ValueError("这条话题没有待核对的追问。")
    db.topic_mark(r["id"], claim=None, claim_ts=None, boot=None)
    if sent and r["status"] in LIVE:
        db.topic_set(r["id"], now, status="waiting", asked=r["asked"] + 1, last_asked=now,
                     unanswered=r["unanswered"] + 1)
    db.topic_log(r["id"], "ask" if sent else "release", actor="admin", ts=now, detail="待核对")


async def admin_resolve(brain, topic_id: int, *, sent: bool) -> None:
    """处理待核对的追问。若由主动联系队列发起，同一事务更新对应的发送记录。"""
    from . import reach_queue

    def change(db, r, now):
        candidate = db._one("SELECT * FROM bf_reach_queue WHERE topic_id = ? AND status = 'uncertain' "
                            "ORDER BY id DESC LIMIT 1", (r["id"],))
        _resolve_claim(db, r, now, sent)
        if candidate is not None:
            reach_queue._resolve_candidate(db, candidate, now, sent)
    await _admin_change(brain, topic_id, change)
    reach_queue._st(brain).watch = None
    _changed(brain)


async def admin_today(brain) -> dict:
    """今日统计：新建、追问、有结果、不再提、过期，以及现在进行中、等回应、到期可问、暂缓、待核对的条数。"""
    _ready(brain)
    db = brain.db
    zone = tz(brain.tz_hours)
    start = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    now = time.time()
    conf = _settings(brain)

    def run():
        events = db.topic_day_counts(start)
        status = db.topic_status_counts()
        marks = db.topic_marks()
        return events, status, marks, db.topic_due_count(now, conf["max_asks"], QUIET_ASKS)
    events, status, marks, due_now = await db.run(run)
    st = _st(brain)
    return dict(
        created=events.get("create", 0), asked=events.get("ask", 0), done=events.get("close", 0),
        stopped=events.get("stop", 0), expired=events.get("expire", 0), held=events.get("hold", 0),
        open=status.get("open", 0), waiting=status.get("waiting", 0), due=due_now,
        holding=sum(1 for m in marks.values() if m.get("hold")),
        unsure=sum(1 for m in marks.values() if m.get("claim") and m.get("boot") != st.boot),
        enabled=behavior.enabled(brain, "topics"), follow_up=bool(conf["follow"]))
