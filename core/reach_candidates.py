"""主动候选的来源、对象筛选与本轮快照。此模块只读配置并产生候选，不调用模型、不发消息。"""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import agenda, behavior, life, lunar, memory, outbound, reach, topics
from .reach_content import _gone, _hits, _likes, _local, _material
from .util import clip, tz

PRIORITY = {"agenda": 0, "topic": 1, "interest": 2, "life": 2, "shared": 3, "anniversary": 3, "greet": 4}
# 处理过（发了、放弃了、合并了、提过了）以后多久内不再为同一件事产生候选。过期的不算。
COOLDOWN = {"topic": 20 * 3600, "agenda": 0, "life": 86400, "interest": 3 * 86400, "shared": 7 * 86400,
            "anniversary": 86400, "greet": 86400}
FESTIVALS = {"春节": 60, "除夕": 55, "中秋节": 55, "元旦": 50, "元宵节": 45, "端午节": 45}
DORMANT = 30 * 86400         # 这么久没说过话的人，没具体由头的不去找
GROUP_ACTIVE = 6 * 3600
SHARED_CHANCE = 0.15         # 共同经历：每人每天掷一次，大约一周想起一回


def _at(host, ts: float, minute: int, days: int = 0) -> float:
    """ts 那天（加 days 天）本地的第 minute 分钟。"""
    d = _local(host, ts).date() + timedelta(days=days)
    return datetime(d.year, d.month, d.day, tzinfo=tz(host.tz_hours)).timestamp() + minute * 60


@dataclass
class Who:
    """一个联系对象：私聊 p:QQ，或群 g:群号（uid 是被问到的那个人）。"""

    target: str
    uid: str
    umo: str
    persona: str
    name: str
    last_human: float = 0.0
    gid: str = ""


def _queue_persona(host, umo: str) -> str | None:
    """已有成长档案时，选候选和展示档位都按投递时的口径取当前人格。"""
    journey = getattr(host, "journey260", None)
    if journey and journey.profiles:
        return journey.live_key(umo)
    return behavior.persona_key(host, umo)


class CandidateRound:
    """这一轮的公共情况：她此刻方不方便、日程、预算、日历、节日、她今天的事。"""

    def __init__(self, host, now, dt, today, book, checks):
        self.host, self.now, self.dt, self.today = host, now, dt, today
        self.book, self.checks = book, checks
        self.now_min = dt.hour * 60 + dt.minute
        self.day_start = _at(host, now, 0)
        self.day_end = _at(host, now, 1439)
        self.people: list[Who] = []
        self.groups: list[Who] = []
        self.note = ""
        self.shut: list[tuple] = []   # 有人让她闭嘴、或只在被叫时回的群：(Who, Verdict)
        self.holds: list[tuple] = []  # 这一轮按规则表拦下的：(Who, 候选行, Verdict)，回到事件循环再记账

    async def open(self, targets) -> None:
        host, db = self.host, self.host.db
        self.row = await db.run(db.life_get, self.today) if host.life_on() else None
        slots = life.load_slots(self.row) if host.life_on() else []
        self.quiet = str(host.c("air", "quiet_hours", "") or "")
        self.gate_ok, self.state_text, self.gate_why = reach.gate(self.dt, self.quiet, slots)
        self.gate_until = self._gate_until(slots) if not self.gate_ok else self.now
        self.budget_ok = not await host.over_budget() and not behavior.task_over(host, "主动私聊")
        self.rules = reach.plan(host, self.row, self.dt)
        try:
            self.calendar = await db.run(agenda.read, db)
            self.events = agenda.due(self.calendar, self.today, self.now_min)
        except (ValueError, TypeError, KeyError):
            self.calendar, self.events = {}, {}   # 坏数据不能触发外发
        self.states = await db.run(reach.load, db, reach.STATE_KEY)
        self.share_stamp = host._life_stamp("reach")
        _, names = lunar.labels(self.dt.date())
        self.festivals = [n for n in names if n in FESTIVALS]
        self.material = (await db.run(_material, db, self.row, self.now_min, self.day_start, self.rules["share"])
                         if host.life_on() else [])
        self.idle_days = host.cf("reach", "idle_days", 3.0)
        for uid in targets:
            umo = host._private_umo(uid)
            if not umo:
                self.checks[uid] = "尚无可用的私聊通道"
                continue
            last = await db.run(db.last_human_ts, uid)
            if not last:
                self.checks[uid] = "还没有聊天记录"
                continue
            persona = _queue_persona(host, umo)
            if persona is None:
                self.checks[uid] = "暂时无法确认私聊人格"
                continue
            name = str((self.book.get(uid) or {}).get("name") or "") or host.names.get(uid, uid)
            self.people.append(Who("p:" + uid, uid, umo, persona, name, last))
        if behavior.setting(host, "reach", "group"):
            self.groups = await self._groups()

    def _gate_until(self, slots) -> float:
        """她什么时候又方便了：今天往后每十五分钟看一次，今天都不方便就明早九点半再看。"""
        for k in range(1, 97):
            t = self.dt + timedelta(minutes=15 * k)
            if t.date() != self.dt.date():
                break
            if reach.gate(t, self.quiet, slots)[0]:
                return self.now + 15 * 60 * k
        return _at(self.host, self.now, 570, 1)

    async def _groups(self) -> list[Who]:
        """最近活跃、开着、没被禁言、不是只在点名时说话的群。"""
        host, out = self.host, []
        scope = getattr(host, "connection_scope", None)
        policy = await asyncio.to_thread(host._read_policy, host._route_path)
        for sid, sess in list(host.sess.items()):
            gid = sid[2:]
            if (not sid.startswith("g:") or not sess.umo or self.now - sess.last_msg_ts > GROUP_ACTIVE
                    or (scope is not None and not scope.can_send(sess.umo))):
                continue
            found = outbound.look(host, "group_ask", gid=gid, only=("list", "mute", "called"), policy=policy)
            persona = _queue_persona(host, sess.umo)
            if persona is None or found.code == "list":
                continue
            who = Who(sid, "", sess.umo, persona, "", 0.0, gid)
            if found.ok:
                out.append(who)
            else:
                self.shut.append((who, found))
        return out

    # ---------- 产生候选 ----------

    async def collect(self) -> int:
        return await self.host.db.run(self._insert)

    def _insert(self) -> int:
        db, n = self.host.db, 0
        rows = []
        mine = {who.uid for who in self.people}
        for who in self.people:
            items = topics.queue_items(self.host, who.persona, self.now, uid=who.uid)
            rows.extend(self._person(db, who, items))
        for who in self.groups:
            items = topics.queue_items(self.host, who.persona, self.now, group_sid=who.target, exclude=mine, limit=20)
            rows.extend(self._candidate(who, "topic", t["line"], self._topic_value(t), topic=t, scope="public",
                                        allow_group=True, uid=t["uid"], links=db.topic_links(t["id"]))
                        for t in items)
        for who, found in self.shut:   # 不排进来，但本来有话要问的记一笔为什么没问
            if topics.queue_items(self.host, who.persona, self.now, group_sid=who.target, exclude=mine, limit=1):
                self.holds.append((who, None, found))
        for c in rows:
            if db.reach_add(**c, now=self.now):
                n += 1
        if n:
            behavior.count(self.host, "reach_new", n)
        return n

    def _topic_value(self, t) -> float:
        value = 80 + 5 * (int(t["importance"]) - 1)
        if t["kind"] in ("promise", "paused"):
            value += 5
        if int(t["asked"]):
            value -= 10
        return value

    def _candidate(self, who: Who, source: str, reason: str, value: float, *, topic=None, scope="private",
                   allow_group=False, uid=None, links=(), key="", suggest_at=None, latest_at=None) -> dict:
        return dict(persona=who.persona, target=who.target, uid=who.uid if uid is None else uid, scope=scope,
                    source=source, reason=clip(reason, 120), topic_id=int(topic["id"]) if topic else 0,
                    suggest_at=self.now if suggest_at is None else suggest_at,
                    latest_at=(self.now + 36 * 3600) if latest_at is None else latest_at,
                    priority=PRIORITY[source], value=float(value), allow_group=allow_group,
                    match_key=key or f"topic:{topic['id']}", cooldown=COOLDOWN[source],
                    any_target=source == "topic", links=links)

    def _person(self, db, who: Who, topic_items) -> list[dict]:
        uid, now, today = who.uid, self.now, self.today
        since = now - who.last_human
        idle = self.idle_days > 0 and self.idle_days * 86400 <= since < DORMANT
        dormant = since >= DORMANT
        forgotten = db.forgotten_texts("u:" + uid)
        out = []

        def add(source, reason, base, **kw):
            value = base
            if source not in ("agenda", "greet"):
                value += 10 if idle else 0           # 好久没聊，正好有个由头
            if source not in ("agenda", "topic"):
                value -= 15 if dormant else 0
                value -= 10 if db.reach_log_recent_kind(who.target, source, now - 48 * 3600) else 0
            out.append(self._candidate(who, source, reason, value, **kw))

        key = self.events.get(uid)
        if key:
            item = self.calendar[key]
            add("agenda", str(item.get("title") or ""), 100, scope="private", key=f"agenda:{key}:{today}",
                latest_at=self.day_end)
        for t in topic_items:
            add("topic", t["line"], self._topic_value(t), topic=t, scope=t["scope"], links=db.topic_links(t["id"]))
        share = self.rules["share"]
        if share and self.share_stamp is not None and not _gone(share, forgotten):
            add("life", f"你自己有件事有了新情况——{share}", 50, scope="public", key=f"life:{today}",
                latest_at=min(self.day_end, now + 6 * 3600))
        rng = random.Random(f"{today}:{uid}:shared")
        share_due = (rng.random() < SHARED_CHANCE
                     and not db.reach_log_recent_kind(who.target, "shared", now - COOLDOWN["shared"]))
        # 今天没有可分享的素材且未抽中共同经历时，无需调用完整的印象卡查询。
        cards = db.list_memories("u:" + uid, ("public", "private"), 60) if self.material or share_due else ()
        likes = [(m, w) for m in cards if self.material and m["cat"] == memory.CAT_PROFILE and m["kind"] != "joke"
                 for w in _likes(m["content"])]
        found = False
        for her, origin in self.material:
            if found:
                break
            if _gone(her, forgotten):
                continue
            for m, word in likes:
                if _hits(word, her) and not _gone(m["content"], forgotten):
                    add("interest", f"你今天的事「{clip(her, 30)}」和他「{clip(m['content'], 30)}」沾边", 60,
                        scope=m["scope"], key=f"interest:{m['id']}",
                        links=[int(m["id"])] + ([origin] if origin else []), latest_at=now + 24 * 3600)
                    found = True
                    break
        if share_due:
            pool = [m for m in cards if m["tier"] == "long" and m["kind"] != "joke" and "我" in m["content"]
                    and m["cat"] in (memory.CAT_EVENT, memory.CAT_PROFILE, memory.CAT_RELATION)
                    and not _gone(m["content"], forgotten)]
            at = _at(self.host, now, 1140 + int(rng.random() * 150))   # 晚上七点到九点半之间想起
            if pool and now <= at:
                m = rng.choice(pool)
                add("shared", f"你忽然想起你们之前聊过的：{clip(m['content'], 50)}", 45, scope=m["scope"],
                    key=f"shared:{uid}:{m['id']}", links=[int(m["id"])], suggest_at=at, latest_at=_at(self.host, now, 1320))
        if not dormant:
            for name in self.festivals:
                add("anniversary", f"今天是{name}", FESTIVALS[name], scope="public", key=f"festival:{name}:{today}",
                    suggest_at=max(now, _at(self.host, now, 600)), latest_at=_at(self.host, now, 1290))
        period = self._greet(uid)
        if period:
            add("greet", f"{reach.GREETS[period]}，想跟他说一声", 30, scope="public", key=f"greet:{today}",
                latest_at=_at(self.host, now, self.rules["windows"][period][1]))
        return out

    def _greet(self, uid: str) -> str:
        """2.3.2 的问候时刻（概率、窗口跟着日程）。队列里每天最多一条。"""
        for period, prob in self.rules["probs"].items():
            if prob > 0 and reach.greet_due(uid, self.today, period, self.rules["windows"][period], self.now_min, prob):
                return period
        return ""
