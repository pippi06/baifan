"""按账号保存娱乐设置。手动预览没有发送权限，主动任务只认本版明确保存的开关和名单。"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import re
import secrets
import time

from astrbot.api import logger

from . import automation_hooks as jobs, myself, outbound, recall, tells
from .chat.language import NO_STICKER
from .platform_adapter import target_matches
from .util import now_local

SWITCHES = ("music", "stickers", "generate", "digest", "comic",
            "voice_emotion", "voice_mix", "voice_cache", "interests")
TARGETS = ("music_groups", "music_people", "sticker_groups", "sticker_people", "digest_groups")
LIMITS = {"daily": (1, 20), "interval": (5, 1440), "rate": (1, 100), "voice_daily": (-1, 1000)}
KINDS = ("音乐", "游戏", "美食", "电影", "运动", "其他")
ID = re.compile(r"[1-9][0-9]{0,23}")
MUSIC = re.compile(r"音乐|听歌|歌曲|歌单|旋律|唱片|乐队|民谣|摇滚|有点累|想放松|这首歌|耳机|歌手")
EMOTE = re.compile(r"哈哈|笑死|开心|好耶|好棒|有道理|同意|赞同|疑惑|为什么|没错|收到|震惊|真的假的|摆烂|哼哼|拒绝|太好|委屈|难过|抱抱|生气|无语|晚安|早安|可爱|嘿嘿|害羞|吃瓜|[😂🤣🥺😋😭😴😡❤️]")
SKIP = re.compile(r"别(再)?(发|推|分享|找)|不要(再)?(发|推|分享|找)|别烦|闭嘴|急救|抢救|报警|救命|去世|自杀|重病|急诊|住院|病危|葬礼|正经点")
MOODS = (("陪伴", "不开心|难过|伤心|低落|委屈"), ("睡前", "睡前|失眠|晚安"),
         ("雨天", "下雨|雨天"), ("浪漫", "约会|浪漫"), ("放松", "压力|好累|有点累|放松|累死"), ("开心", "开心|哈哈|好耶|庆祝|好棒|笑死"),
         ("摇滚", "摇滚|乐队|燃"), ("民谣", "民谣"), ("轻音乐", "钢琴|轻音乐|纯音乐"))


def defaults():
    return {**dict.fromkeys(SWITCHES, False), **dict.fromkeys(TARGETS, ""),
            "time": "21:30", "voice_daily": 0, "daily": 2, "interval": 90, "rate": 15, "likes": []}


def validate(raw):
    if not isinstance(raw, dict) or set(raw) != set(defaults()):
        raise ValueError("娱乐设置不完整，请刷新后重试。")
    cfg = dict(raw)
    if any(type(cfg[k]) is not bool for k in SWITCHES):
        raise ValueError("娱乐开关需要明确选择开启或关闭。")
    for k in TARGETS:
        if not isinstance(cfg[k], str) or len(cfg[k]) > 2600:
            raise ValueError("请检查群号和私聊名单。")
        ids = list(dict.fromkeys(x for x in re.split(r"[,，、\s]+", cfg[k]) if x))
        if len(ids) > 100 or any(not ID.fullmatch(x) for x in ids):
            raise ValueError("每份名单最多 100 个号码，请用逗号或空格分隔。")
        cfg[k] = ",".join(ids)
    for k, (lo, hi) in LIMITS.items():
        if type(cfg[k]) is not int or not lo <= cfg[k] <= hi:
            raise ValueError("请检查每日次数、最短间隔和触发概率。")
    if not isinstance(cfg["time"], str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", cfg["time"]):
        raise ValueError("请使用 24 小时制填写推送时间。")
    if cfg["music"] and not (cfg["music_groups"] or cfg["music_people"]):
        raise ValueError("开启音乐分享前，请指定群号或私聊 QQ 号。")
    if cfg["stickers"] and not (cfg["sticker_groups"] or cfg["sticker_people"]):
        raise ValueError("开启自创表情分享前，请指定群号或私聊 QQ 号。")
    if cfg["generate"] and not cfg["stickers"]:
        raise ValueError("自动制作只用于已开启的自创表情分享。")
    if cfg["digest"] and not cfg["digest_groups"]:
        raise ValueError("开启日报前，请指定接收群。")
    if cfg["comic"] and not cfg["digest"]:
        raise ValueError("自动附漫画需要同时开启日报推送。")
    if not isinstance(cfg["likes"], list) or len(cfg["likes"]) > 30:
        raise ValueError("最多保留 30 项个人兴趣。")
    seen = set()
    for row in cfg["likes"]:
        if (not isinstance(row, dict) or set(row) != {"kind", "name", "locked"}
                or row["kind"] not in KINDS or type(row["locked"]) is not bool
                or not isinstance(row["name"], str) or not re.fullmatch(r"[^<>\[\]{}\x00-\x1f]{1,28}", row["name"])
                or not row["name"].strip() or row["name"] in seen):
            raise ValueError("兴趣名称请填写 1 至 28 个字，避免重复。")
        seen.add(row["name"])
    return copy.deepcopy(cfg)


class Social:
    def __init__(self, owner):
        self.owner, self.brain = owner, owner.brain
        self.path = self.brain.data_dir / "social250.json"
        self.cfg, self.log, self.stats = defaults(), [], {}
        self.revision = secrets.token_hex(12)
        self.busy = set()
        self._consent_lock = asyncio.Lock()
        self._pending_consent = {}
        self.bad = False
        self._lab = self._digest = None
        self._load()

    def _load(self):
        try:
            if self.path.is_symlink():
                raise ValueError
            if not self.path.exists():
                return
            if self.path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError
            d = json.loads(self.path.read_bytes())
            if d["version"] != 1 or not isinstance(d["log"], list) or not isinstance(d["stats"], dict):
                raise ValueError
            cfg = validate(d["config"])
            if any(not isinstance(r, dict) or type(r.get("ts")) not in (int, float)
                   or not isinstance(r.get("day"), str) or r.get("kind") not in ("music", "sticker", "digest", "reading") or not isinstance(r.get("sid"), str)
                   or r.get("status") not in ("sent", "unknown", "failed", "skipped")
                   for r in d["log"]):
                raise ValueError
            if any(not isinstance(v, dict) or type(v.get("hits")) is not int or not isinstance(v.get("day"),str)
                   for v in d["stats"].values()):
                raise ValueError
            self.cfg, self.log, self.stats = cfg, d["log"], d["stats"]
        except (KeyError, OSError, ValueError, TypeError, RecursionError):
            self.bad = True
            logger.warning("[白饭] 娱乐设置文件异常，本版新增的主动分享已暂停。")

    def _commit(self, cfg=None, log=None, stats=None):
        from ..panel.configuration import _replace_bytes
        if self.bad:
            raise ValueError("娱乐设置损坏，已关闭新增主动功能，请先核对账号目录中的 social250.json。")
        state = dict(version=1, config=self.cfg if cfg is None else cfg,
                     log=self.log if log is None else log, stats=self.stats if stats is None else stats)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _replace_bytes(self.path, json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode())
        self.cfg, self.log, self.stats = state["config"], state["log"], state["stats"]

    def view(self):
        today = now_local(self.brain.tz_hours).date().isoformat()
        player = getattr(self.owner.modules.get("fun"), "music", None)
        return dict(config=copy.deepcopy(self.cfg), revision=self.revision, log=copy.deepcopy(self.log[:30]),
                    stats=copy.deepcopy(self.stats), today=today, zone=self.brain.tz_hours,
                    count=sum(r["status"] == "sent" and r.get("day") == today for r in self.log),
                    music_ready=bool(player and player.config.get("enabled")), bad=self.bad,
                    groups=sorted(s[2:] for s in self.brain.sess if s.startswith("g:") and ID.fullmatch(s[2:]))[:100])

    def update(self, data):
        if data.get("revision") != self.revision or data.get("confirm") is not True:
            raise ValueError("当前设置已更新，请刷新核对后再保存。")
        cfg = validate(data["config"] if "config" in data else None)
        stats = {x["name"]: self.stats[x["name"]] for x in cfg["likes"] if x["name"] in self.stats}
        self._commit(cfg=cfg, stats=stats)
        if not cfg["voice_cache"]:
            from .voice250 import clear_cache
            clear_cache(self.brain)
        self.revision = secrets.token_hex(12)
        return dict(self.view(), message="已保存，新的娱乐设置立即生效。")

    def voice(self, gid="", uid=""):
        return {k: self.cfg[k] for k in SWITCHES if k.startswith("voice_")}

    async def claim_voice(self):
        """仅在白饭准备真正调用合成接口时占一次。缓存命中不占次数，失败也计尝试。"""
        limit = self.cfg["voice_daily"]
        if not limit:
            return True
        brain = self.brain
        if limit == -1:
            budget = brain.ci("context", "budget_tokens", 5000) or 5000
            limit = next((n for k,n in ((1000,2),(3000,5),(5000,10),(10000,20)) if budget <= k), 40)
        day = now_local(brain.tz_hours).date().isoformat()
        db = brain.db
        def reserve():
            with db.transaction():
                key = "social250:tts"
                saved, _, count = db.kv_get(key, "").partition("/")
                used = int(count) if saved == day else 0
                if used >= limit:
                    return False
                db.kv_set(key, f"{day}/{used+1}")
                return True
        return await db.run(reserve)

    def _ordered(self):
        def score(item):
            return (item["locked"], self.stats.get(item["name"], {}).get("hits", 0))
        return sorted(self.cfg["likes"], key=score, reverse=True)

    def interests(self, text):
        if not self.cfg["interests"] or not self.cfg["likes"] or not text:
            return ""
        items = self._ordered()
        if not re.search("兴趣|爱好|最喜欢|你喜欢|你爱听|推荐|爱吃|你平时|你想玩", text):
            items = [x for x in items if x["kind"] in text or x["name"] in text]
        if not items:
            return ""
        return (myself.main("你") + "自己的兴趣（只作偏好，不能据此声称听过、吃过或玩过，也不代表对方喜欢）："
                + "、".join(x["kind"] + "·" + x["name"] for x in items[:4]))

    def _notice(self, text):
        # 只统计管理员预设主题的跨日互动，不存聊天原文、联系人、群名，也不从他人喜好创建人设。
        if not self.cfg["interests"] or not self.cfg["likes"]:
            return
        day = now_local(self.brain.tz_hours).date().isoformat()
        stats = self.stats.copy()
        for item in self.cfg["likes"]:
            name = item["name"]
            prev = stats.get(name, {})
            if not item["locked"] and name in text and prev.get("day") != day:
                stats[name] = {"hits": min(999, prev.get("hits", 0) + 1), "day": day}
        if stats != self.stats:
            self._commit(stats=stats)

    @property
    def lab(self):
        if self._lab is None:
            from .sticker_lab import StickerLab
            self._lab = StickerLab(self.owner)
        return self._lab

    @property
    def digest(self):
        if self._digest is None:
            from .digest250 import Digest
            self._digest = Digest(self.owner)
        return self._digest

    async def handle(self, panel, data):
        action = data["action"]
        if action == "social_get":
            return dict(self.view(), writable=panel._writable())
        args = {k: v for k, v in data.items() if k not in ("action", "session")}
        if action not in ("social_sticker_get", "social_sticker_image", "social_digest_preview", "social_digest_history") and not panel._writable():
            raise ValueError("当前控制台只读。")
        if action == "social_save":
            return dict(self.update(args), writable=True)
        if action.startswith("social_sticker_"):
            return await self.lab.handle(dict(args, action=action.removeprefix("social_sticker_")))
        if action in ("social_digest_preview", "social_digest_regenerate", "social_digest_history"):
            result = await self.digest.handle(dict(args, action=action.removeprefix("social_digest_")))
            return result
        raise ValueError("未知娱乐操作。")

    def on(self, kind):
        """这一种自己的开关，不管发给谁。"""
        if kind == "reading":
            journey = getattr(self.brain, "journey260", None)
            return bool(journey) and any(p["features"]["reading"] and p["reading"].get("share_enabled")
                                         for p in journey.profiles.values())
        return self.cfg["stickers" if kind == "sticker" else kind]

    def _listed(self, kind, sid):
        group = sid.startswith("g:")
        if kind == "reading":
            journey = getattr(self.brain, "journey260", None)
            if not group or not journey or not ID.fullmatch(sid[2:]):
                return False
            p = journey.profile(journey.live_key(self._umo(sid)))
            return bool(p and p["features"]["reading"] and p["reading"]["share_enabled"]
                        and sid[2:] in p["reading"]["share_groups"].split(","))
        if not (self.cfg["stickers" if kind == "sticker" else kind] and ID.fullmatch(sid[2:])):
            return False
        if kind == "digest" and not group:
            return False
        return sid[2:] in self.cfg[kind + ("_groups" if group else "_people")].split(",")

    def observe_consent(self, sid, uid, p, msg_id, now, umo=""):
        """两条主动联系路径共用同一个收件顺序，写入前也先阻止在途投递。"""
        if not uid or (sid.startswith("g:") and not (getattr(p,"at_bot",False) or getattr(p,"reply_is_bot",False))):
            return
        from . import reach_queue
        text = getattr(p, "text", "")
        # 「今晚别给我发消息」「这俩月别主动找我」：停到那时候为止，到点自己解除
        until = reach_queue.pause(text, now, self.brain.tz_hours)
        flag = "stop" if until else reach_queue.consent(text)
        # 「别找我了」这类要核对她是不是主动找过他，只看私聊；核对完之前也先拦住在途投递
        kind = "" if flag or sid.startswith("g:") else reach_queue.refusal(text)
        if flag or kind:
            self._consented(uid, flag, kind, now, int(msg_id or 0), until=until)

    def stop(self, uid, now, msg_id):
        """她从话里听出来他不想被主动找。只有停，没有放开：放开只认他亲口说的那几种说法。"""
        self._consented(uid, "stop", "", now, msg_id, told=True)

    def _consented(self, uid, flag, kind, now, msg_id, told=False, until=0.0):
        from . import reach_queue
        # 写入排队时也先阻止已在选曲或制图的任务。
        token = self._pending_consent[uid] = object()
        async def remember():
            async with self._consent_lock:
                db = self.brain.db
                if flag or await db.run(reach_queue._refused, db, uid, kind, now, msg_id):
                    if flag != "allow" and not told:
                        tells.heard(db, msg_id, "leave")
                    await db.run(reach_queue._consent, db, uid, flag or "stop", now, msg_id, told, until if flag else 0.0)
                if self._pending_consent.get(uid) is token:
                    self._pending_consent.pop(uid, None)
        self.brain.spawn(remember())

    async def refused(self, uid, gid):
        """点歌那边在最后一刻再问一次。"""
        return not outbound.look(self.brain, "music", gid=gid, uid=uid, stage="send", only=("list", "refuse")).ok

    def _epoch(self, sid):
        manager = jobs.manager(self.brain)
        return manager.generations["share" if sid.startswith("g:") else "reach"] if manager else 0

    def _judge(self, kind, sid, umo, revision, event=None, stage="send"):
        """这一刻能不能发。规矩归 outbound，这里只管它自己的：名单、连接、设置有没有变、本群的娱乐设置。"""
        b, owner, group = self.brain, self.owner, sid.startswith("g:")
        ident = sid[2:]
        if self.bad or self.revision != revision:
            return outbound.Verdict(False, "module", "娱乐设置刚改过，这次先不发")
        if not self._listed(kind, sid):
            return outbound.Verdict(False, "list", "不在它自己的名单里，或开关关着")
        rule = outbound.look(b, kind, gid=ident if group else "", uid=self._who(sid, event), stage=stage)
        if not rule.ok:
            return rule
        if (owner._stopping or owner._deferred or owner.vault_queued or not owner.chat_active
                or not owner.connection_scope.can_send(umo)
                or not target_matches(umo, gid=ident if group else "", uid="" if group else ident)
                or b.qq.client is None or b.qq._binding[:2] != ("aiocqhttp", umo.partition(":")[0])
                or not b.qq._binding[2]):
            return outbound.Verdict(False, "link", "QQ 连接这会儿用不了")
        if event is not None:
            if (not owner._accept_connection(event) or not b.qq.matches(event) or recall.void(b, event)
                    or event.unified_msg_origin != umo):
                return outbound.Verdict(False, "link", "那句话撤回了，或 QQ 连接换了")
        journey = getattr(b, "journey260", None)
        if journey and journey.profiles and event is not None:
            person = journey.live_key(umo)
            if (person is None or person != event.get_extra("bf_journey_persona", person)
                    or journey.contact(person, sid, str(event.get_sender_id())) <= 0):
                return outbound.Verdict(False, "refuse", "对方希望暂停联系，或人格换了")
        if not group and not b.reach_on():
            return outbound.Verdict(False, "module", "主动私聊关着")
        fun = owner.modules.get("fun")
        shut = outbound.Verdict(False, "module", "娱乐里关了这一项，或本群设了静默时段")
        if kind in ("digest", "music", "reading"):
            if not fun or not fun._open(ident if group else "private", "music" if kind == "music" else "report"):
                return shut
        if kind == "sticker":
            if not b.cb("sticker", "enabled", True):
                return shut
            # 自创表情有独立开关，但仍遵守本群保存的娱乐静默时段。
            setting = fun.group_rules.get(ident) if group and fun else None
            if setting is not None:
                from ..modules.fun.core.rules import quiet
                if not setting.get("enabled") or quiet(setting, now_local(fun.tz_hours)):
                    return shut
        return outbound.OK

    @staticmethod
    def _who(sid, event):
        return sid[2:] if sid.startswith("p:") else str(event.get_sender_id()) if event is not None else ""

    def _hold(self, kind, sid, found, event=None, **k):
        group = sid.startswith("g:")
        outbound.held(self.brain, kind, found, gid=sid[2:] if group else "",
                      uid="" if group else self._who(sid, event), **k)

    def _due(self, kind, sid):
        return self._quota(kind, sid).ok and not (
            kind != "digest" and sid.startswith("g:") and outbound.wait(self.brain, sid[2:], kind))

    def _quota(self, kind, sid):
        """它自己的次数和间隔：音乐、表情、见闻共用「每天次数」和「间隔」，日报、见闻另外每天一次。"""
        now = now_local(self.brain.tz_hours)
        today = now.date().isoformat()
        events = [r for r in self.log if r["sid"] == sid and r["status"] != "skipped"]
        if kind in ("digest", "reading") and any(r["kind"] == kind and r["day"] == today for r in events):
            return outbound.Verdict(False, "cap", "今天发过了")
        if kind == "digest":
            return outbound.OK
        if sum(r["day"] == today and r["kind"] != "digest" for r in events) >= self.cfg["daily"]:
            return outbound.Verdict(False, "cap", f"音乐、表情和见闻今天共发了 {self.cfg['daily']} 次，到上限了")
        left = max((r["ts"] + min(self.cfg["interval"], 90 if r["kind"] == "digest" else 1440) * 60 - now.timestamp()
                    for r in events), default=0)
        return outbound.Verdict(False, "gap", "离上次发还不够久", left) if left > 0 else outbound.OK

    def _mark(self, kind, sid):
        now = now_local(self.brain.tz_hours)
        row = dict(kind=kind, sid=sid, ts=now.timestamp(), day=now.date().isoformat(),
                   at=now.strftime("%m-%d %H:%M"), status="unknown")
        self._commit(log=[row] + [x for x in self.log if now.timestamp()-x["ts"] < 2*86400][:16999])
        return row

    async def _finish(self, row, status, note=""):
        if status not in ("sent", "failed", "refused", "skipped", "unknown"):
            status = "unknown"
        # 娱乐自己的档案旧版还要读，只写它认识的结果
        self._commit(log=[dict(x, status="failed" if status == "refused" else status) if x is row else x for x in self.log])
        if status != "skipped":
            group = row["sid"].startswith("g:")
            why = "没找到能发的歌，或 QQ 没收" if row["kind"] == "music" and status == "failed" else ""
            await outbound.sent(self.brain, row["kind"], status, gid=row["sid"][2:] if group else "",
                                uid="" if group else row["sid"][2:], note=note, why=why)

    async def _send(self, sid, text="", image=None):
        parts = []
        if text:
            parts.append(dict(type="text", data={"text": text}))
        if image:
            parts.append(dict(type="image", data={"file": "base64://" + base64.b64encode(image).decode("ascii")}))
        if not parts:
            return "skipped"
        group = sid.startswith("g:")
        target = {"group_id" if group else "user_id": int(sid[2:])}
        try:
            await self.brain.qq.request("send_group_msg" if group else "send_private_msg",
                                        timeout=25, message=parts, **target)
            return "sent"
        except Exception as exc:
            return outbound.status_of(exc)

    async def after_reply(self, event, text):
        cfg = self.cfg
        if not (cfg["music"] or cfg["stickers"] or cfg["interests"]):
            return
        if not text or recall.void(self.brain, event) or self.owner.vault_queued or self.owner._stopping:
            return
        incoming = str(getattr(event, "message_str", "") or "")[:500]
        from .reach_queue import consent
        from .contact_consent import pause
        if consent(incoming) == "stop" or pause(incoming, time.time(), self.brain.tz_hours) or tells.obeyed(event, "leave"):
            return
        self._notice(incoming)
        if (not (cfg["music"] or cfg["stickers"]) or not incoming or SKIP.search(incoming + text)
                or tells.obeyed(event, "care")):
            return
        gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
        sid = "g:" + gid if gid else "p:" + uid
        if not ID.fullmatch(uid) or sid in self.busy or event.get_extra("baifan_gallery_item"):
            return
        if self._listed("music", sid) and MUSIC.search(incoming):
            kind = "music"
        elif self._listed("sticker", sid) and EMOTE.search(incoming + text) and not NO_STICKER.search(incoming):
            kind = "sticker"
        else:
            return
        if secrets.randbelow(100) >= cfg["rate"]:
            return
        revision, umo = self.revision, event.unified_msg_origin
        found = self._quota(kind, sid)
        if found.ok:
            found = self._judge(kind, sid, umo, revision, event, "plan")
        if not found.ok:
            return self._hold(kind, sid, found, event, later=False)
        self.busy.add(sid)
        self.brain.spawn(self._share(event, kind, sid, uid, umo, revision, incoming, text, self._epoch(sid)))

    async def _share(self, event, kind, sid, uid, umo, revision, incoming, text, epoch):
        b = self.brain
        group, stopped, result, claimed = sid[2:] if sid.startswith("g:") else "", outbound.OK, "", False
        def allowed():
            nonlocal stopped
            stopped = (self._judge(kind, sid, umo, revision, event) if epoch == self._epoch(sid)
                       else outbound.Verdict(False, "master", "主动行为刚暂停过"))
            return stopped.ok
        try:
            if not allowed():
                return
            with jobs.watch(b, "share" if sid.startswith("g:") else "reach", "娱乐分享") as outcome:
                if outcome is None or not allowed() or not self._quota(kind, sid).ok:
                    return
                if group:
                    claimed = outbound.claim(b, kind, group)
                    if not claimed:
                        return
                if kind == "music":
                    player = getattr(self.owner.modules.get("fun"), "music", None)
                    if not player or not player.config.get("enabled"):
                        return
                    pref = next((x["name"] for x in self._ordered() if x["kind"] == "音乐"), "") if self.cfg["interests"] else ""
                    journey = getattr(self.brain, "journey260", None)
                    if journey:
                        pref = journey.music(umo) or pref
                    mood = next((word for word, pat in MOODS if re.search(pat, incoming)), pref or
                                ("舒缓" if now_local(b.tz_hours).hour >= 21 else "开心"))
                    row = self._mark(kind, sid)
                    result = await player.proactive(event, mood=mood, allowed=allowed)
                else:
                    image = await self.lab.pick(event, text=text, generate=self.cfg["generate"], allowed=allowed)
                    if not image or not allowed():
                        return
                    row = self._mark(kind, sid)
                    result = await self._send(sid, image=image)
                await self._finish(row, result, "发了一张自己做的表情" if kind == "sticker" else "")
                outcome[:] = self._outcome(result)
        except Exception as exc:
            logger.warning("[白饭] 主动分享中止：%s", type(exc).__name__)
        finally:
            self.busy.discard(sid)
            if claimed:
                outbound.release(b, kind, group)
            if not stopped.ok and result in ("", "skipped"):
                self._hold(kind, sid, stopped, event, stage="send", later=False)

    @staticmethod
    def _outcome(result):
        return {"sent": ["ok", "已收到娱乐分享回执。"], "skipped": ["skip", "没有合适的分享内容。"],
                "failed": ["failed", "分享未发出。"], "refused": ["failed", "QQ 没有接受这次分享。"]}.get(result, ["unknown", "发送结果未确认，请核对会话。"])

    def scheduled(self, dt):
        hour,minute=map(int,self.cfg["time"].split(":"))
        return self.cfg["digest"] and 0 <= dt.hour*60 + dt.minute - hour*60 - minute < 10

    def tick_job(self):
        revision, epoch = self.revision, self._epoch("g:")
        async def run():
            if revision == self.revision and epoch == self._epoch("g:"):
                await self.tick()
        return run

    async def tick(self):
        dt = now_local(self.brain.tz_hours)
        if not self.scheduled(dt):
            return
        rev, epoch = self.revision, self._epoch("g:")
        for group in self.cfg["digest_groups"].split(","):
            sid = "g:" + group
            if rev != self.revision or epoch != self._epoch(sid) or self.owner._stopping:
                return
            if sid in self.busy or not self._due("digest", sid):
                continue
            try:
                await self._daily(group, rev, dt.date().isoformat())
            except Exception as exc:
                logger.warning("[白饭] 群日报跳过：%s", type(exc).__name__)

    def _umo(self, sid):
        return getattr(self.brain.sess.get(sid), "umo", "")

    async def _daily(self, group, rev, today):
        b, sid = self.brain, "g:" + group
        umo = self._umo(sid)
        def allowed(stage="send"):
            if today != now_local(b.tz_hours).date().isoformat():
                return False
            found = (self._judge("digest", sid, umo, rev, stage=stage) if umo and umo == self._umo(sid)
                     else outbound.Verdict(False, "link", "还不知道往哪发，群里有人说过话才行"))
            if not found.ok:
                self._hold("digest", sid, found, stage=stage)
            return found.ok
        if not allowed("plan"):
            return
        self.busy.add(sid)
        outbound.claim(b, "digest", group)
        try:
            with jobs.watch(b, "share", "群聊日报") as outcome:
                if outcome is None or not allowed():
                    return
                text, image = await self.digest.prepare(group, comic=self.cfg["comic"])
                if not text or not allowed() or not self._quota("digest", sid).ok:
                    return
                row = self._mark("digest", sid)
                status = await self._send(sid, text, image if self.cfg["comic"] else None)
                await self._finish(row, status, "发了今天的群日报")
                outcome[:] = self._outcome(status)
        finally:
            self.busy.discard(sid)
            outbound.release(b, "digest", group)
