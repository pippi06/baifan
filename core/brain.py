"""聊天核心的统一入口。每个插件实例只有一个 Brain。

这里创建并关闭资源，保留事件分派、配置迁移、名单及计费接口。
core.chat 下的各部分共享本实例的锁、会话、回执与任务，没有独立生命周期。
来信依次经过 incoming / turns、prompt / recall、response / sending。"""

from __future__ import annotations

import asyncio
import re
import json
import time
from collections import deque
from contextlib import AsyncExitStack
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import MessageChain

from ..access import is_admin
from . import air, command_words, myself, zone
from .db import Database
from .usage import unpriced
from .web_cache import WebCache
from .delivery import Delivery
from .diagnostics import Diagnostics
from .scheduler import JobScheduler
from .embed import Embedder
from .llm import LLMGateway, extract_usage
from .qq import DEFAULT_REACTIONS, QQ, parse_table
from .route_policy import permitted, read_policy, route_allowed
from .stickers import StickerLib
from .util import clip, day_str, model_body, now_local, parse_json_loose
from .chat.config import ChatConfig
from .chat.round_settings import use_settings
from .chat.messages import OTHER_LABELS, MessageParsing
from .chat.incoming import IncomingMessages
from .chat.turns import ConversationTurns
from .chat.prompt import PromptAssembly
from .chat.recall import ContextRecall
from .chat.response import ResponseHandling
from .chat.sending import ReplyDelivery
from .chat.summaries import MemorySummaries
from .chat.dreams import DreamProcessing
from .chat.schedule import DailyLife
from .chat.outreach import PrivateOutreach
from .chat.background import BackgroundJobs
from .chat.memory_commands import MemoryCommands
from .chat.reports import ChatReports

# 老指令和集成仍从 core.brain 引用以下名称。定义只保留在各自的模块中。
from .chat.state import (
    EXTRA_MERGE_TEXT, EXTRA_PRIVATE_DONE, EXTRA_IDS, EXTRA_GROUP_INPUT, EXTRA_GROUP_WAIT,
    EXTRA_CHIME, DIRECT_REASONS, FOLLOW_REASON, is_chime, EXTRA_PASS, EXTRA_STICKER,
    EXTRA_REACT, EXTRA_VOICE, EXTRA_POKED, EXTRA_POKE_BACK, EXTRA_BOT_MSG, EXTRA_QUOTE_TS,
    EXTRA_TURN, EXTRA_GATE, Sess, PrivateWait, GroupInput, GroupWait, Parsed,
)
from .chat.language import (
    BLOCK_RE, VOICE_TAG, ASKISH, ASK_DAY, ELSEWHERE_REF, BRACKETS, SPEAKABLE,
    LEGACY_RULES_PREFIX, DEFAULT_GROUP_RULES, EMBED_THR, BASE_RULES, LEGEND,
    DEFAULT_PRIVATE_RULES, SPICES, ASK_VOICE, NO_VOICE, ASK_STICKER, ASK_SELF, ASK_MEMORY,
    SHORT_NOISE, SHORT_BUT_REAL, PUNCT_REPLY, HEAVY, is_short, SENT_END, SOFT_END, LIST_LINE,
    EMOJI, join_pieces, same_key, raw_sentences, split_sentences, strip_last_period, OWN_NOISE,
    DEFAULT_ROAST_WORDS, WEEKDAYS,
)

__all__ = [
    "Brain", "MessageChain", "now_local", "QQ", "read_policy", "day_str", "EXTRA_MERGE_TEXT",
    "EXTRA_PRIVATE_DONE", "EXTRA_IDS", "EXTRA_GROUP_INPUT", "EXTRA_GROUP_WAIT", "EXTRA_CHIME",
    "DIRECT_REASONS", "FOLLOW_REASON", "is_chime", "EXTRA_PASS", "EXTRA_STICKER",
    "EXTRA_REACT", "EXTRA_VOICE", "EXTRA_POKED", "EXTRA_POKE_BACK", "EXTRA_BOT_MSG",
    "EXTRA_QUOTE_TS", "EXTRA_TURN", "EXTRA_GATE", "Sess", "PrivateWait", "GroupInput",
    "GroupWait", "Parsed", "BLOCK_RE", "VOICE_TAG", "ASKISH", "ASK_DAY", "ELSEWHERE_REF",
    "BRACKETS", "SPEAKABLE", "OTHER_LABELS", "LEGACY_RULES_PREFIX", "DEFAULT_GROUP_RULES",
    "EMBED_THR", "BASE_RULES", "LEGEND", "DEFAULT_PRIVATE_RULES", "SPICES",
    "ASK_VOICE", "NO_VOICE", "ASK_STICKER", "ASK_SELF", "ASK_MEMORY", "SHORT_NOISE",
    "SHORT_BUT_REAL", "PUNCT_REPLY", "HEAVY", "is_short", "SENT_END", "SOFT_END", "LIST_LINE",
    "EMOJI", "join_pieces", "same_key", "raw_sentences", "split_sentences",
    "strip_last_period", "OWN_NOISE", "DEFAULT_ROAST_WORDS", "WEEKDAYS",
]

from . import topics  # 2.4.0 未完话题：导入时登记挂钩。主动联系和面板用 core.topics 的函数
__all__ += ["topics"]
from . import growth, reflect  # 2.4.0 角色成长、自我反思：导入时登记挂钩。面板用这两个模块里的管理函数
__all__ += ["growth", "reflect"]
from . import reach_queue  # 2.4.0 主动联系候选队列：导入时登记挂钩。面板用 core.reach_queue 的 admin_ 函数
__all__ += ["reach_queue"]


MUTE = "mute:"  # kv 里记每个群闭嘴到什么时候


JUDGE = "决策"  # 「判断」线路在分流里的名字。沿用老名字，升级后原来给它选的模型、预算、用量记录都接得上
NAME_SYSTEM = "你在帮一个聊天机器人判断群里这句话是不是在叫它。只输出一行 JSON，不要解释。"
NAME_PROMPT = """机器人的名字：{names}
群里刚才的几句：
{before}
现在这句：{text}

这句话里出现了它的名字，但也可能只是平常的词碰巧一样（比如名字叫老周，「老周末了还加班」里的不是在叫它；名字叫星星，「天上的星星真亮」说的是星星）。
是在叫它、对它说话、或者在说它，输出 {{"called": true}}；只是碰巧出现这几个字，输出 {{"called": false}}。"""

class Brain(
    ChatConfig,
    MessageParsing,
    IncomingMessages,
    ConversationTurns,
    PromptAssembly,
    ContextRecall,
    ResponseHandling,
    ReplyDelivery,
    MemorySummaries,
    DreamProcessing,
    DailyLife,
    PrivateOutreach,
    BackgroundJobs,
    MemoryCommands,
    ChatReports,
):
    def __init__(self, context, config, data_dir: Path, plugin_name: str) -> None:
        self.context = context
        self.config = config if config is not None else {}
        self.data_dir = Path(data_dir)
        self.web_cache = WebCache()
        zone.use(self.ci("basic", "tz_offset", 8))
        self.db = Database(self.data_dir / "baifan_chat.db")
        self._nick, self._nick_at = myself.begin(self.db), 0.0  # 她的 QQ 昵称，没填名字时用
        self._met_at = 0.0  # 上次读默认人设的时间
        self._unsure_at: dict = {}  # 群号 → 最近一小时把拿不准的名字交给模型看的时间
        self._reading_seen: dict = {}  # 人设摘要 → 头一回见到它的时间
        self._reading_now, self._reading_tries = set(), {}  # 正在让模型读的人设；读过几回、下回什么时候再试
        self.bot_names()
        myself.around(self.c("life", "world", []))
        self.llm = LLMGateway(context, self.record_usage)
        self.embed = Embedder(context, lambda key, default: self.c("embed", key, default), self.db)
        self._voice_checked = False
        self._backlog_restored = False
        self._summing: set[str] = set()  # 正在整理的会话：同一个会话同一时间只整理一次
        self._dreaming = False
        self.metrics = Diagnostics()
        self._bill_lock = asyncio.Lock()
        self._people_lock = asyncio.Lock()
        self._umo_lock = asyncio.Lock()
        self._reach_lock = asyncio.Lock()
        self._reaching = set()
        self._reach_waiting: set[str] = set()  # 正在发送或记账，期间尚未收到对方私聊
        self._auto_summaries = set()
        self._jobs = set()
        self.scheduler = JobScheduler(self)
        self._planning = set()
        self.qq = QQ()
        self.stickers = StickerLib(
            self.db, self.data_dir, self.llm,
            lambda k, d: self.c("sticker", k, d), self.over_budget,
        )  # fmt: skip
        self.sess: dict[str, Sess] = {}
        self.airs: dict[str, air.GroupAir] = {}
        self.names: dict[str, str] = {}  # uid -> 最近用的昵称
        self.with_bot: dict[str, int] = {}  # uid -> 和机器人聊过多少次
        self._people_loaded = False
        self._umos_loaded = False
        self._tasks: set[asyncio.Task] = set()
        # 已交框架发送的本轮回复和正在写库的收尾。与停用时可取消的后台任务分开。
        self._observed: dict[int, tuple[object, Delivery]] = {}
        self._delivery_jobs: dict[int, asyncio.Task] = {}
        self._bg_task: asyncio.Task | None = None
        self._worker_task: asyncio.Task | None = None
        self._today = {"day": "", "tokens": 0, "cost": 0.0}
        self._cats_cache: tuple[float, list[str]] = (0.0, [])
        self._roasts: deque = deque(maxlen=50)
        self._private_pokes: dict[str, list] = {}
        self._gates: dict[str, asyncio.Lock] = {}  # 每个群的发送顺序
        self._gate_owner: dict[str, object] = {}
        self._last_bot_any = 0.0
        self._last_spice: dict[str, str] = {}
        self._style_used: dict[int, float] = {}  # 每条说话习惯上次带上的时间
        self._life_try = ("", 0.0)  # 上次尝试安排日程：(哪一天, 什么时候)
        self._world_synced: tuple | None = None
        self._world_own: list | None = None  # 换过人格、设置里的小世界还是别人的：用库里这份
        self._owner_seen = ("", 0.0)  # 上次核对到的人格和时间
        self._owner_ok = ""
        self._owner_note = ""
        self._life_fails: dict[str, int] = {}
        self._life_sleeping = False
        self._pwait: dict[str, PrivateWait] = {}  # 私聊里正在等对方把话说完的人
        self._gwait: dict[tuple, GroupWait] = {}  # 群里正在等某个人把话说完：(群, 人)
        self._reach_mark = 0.0  # 上次检查要不要主动私聊的时间
        self._turns: dict[str, asyncio.Lock] = {}  # 每个会话的轮次：一次只写一条回复
        self._turn_owner: dict[str, object] = {}
        self._turn_stuck: dict[str, int] = {}  # 会话 → 模型连着卡死了几轮，写成一条就清零
        self._twait: dict[tuple[str, str], PrivateWait | GroupWait] = {}  # 排队等轮次的人，后面又发的话并给他
        self._members: dict[str, tuple[float, set]] = {}  # 每个群里说过话的人（缓存十分钟）
        self._gnames: dict[str, str] = {}  # 群号 → 群名
        self._reach_order: list[str] = []  # 上次 /主动名单 列出来的顺序，按序号开关时用
        self._status = {"name": "", "ts": 0.0, "day": "", "count": 0}
        self._status_loaded = False
        self._hour_mark = 0.0
        self._backfill_mark = 0.0
        self._purged = False
        self.closed = False
        self._stop_task: asyncio.Task | None = None
        self._restore_mutes()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def migrate_defaults(self) -> None:
        """初始化时处理旧默认值。已明确选过的值不改，保存未成功则下次重载再试。"""
        specs = (
            ("context", "private_merge_wait", 2.0, 4.0, "pmerge_moved"),
        )
        changes, markers = [], []
        # 在启动阶段统一保存。聊天线程只读，不能与控制台共同写入独立配置。
        legacy = (self.config.get("context") or {}).get("group_rules")
        if isinstance(legacy, str) and legacy.strip().startswith(LEGACY_RULES_PREFIX):
            changes.append(("context", "group_rules", legacy, DEFAULT_GROUP_RULES))
        for section, key, old, new, marker in specs:
            if await self.db.run(self.db.kv_get, marker) == "1":
                continue
            markers.append(marker)
            if abs(self.cf(section, key, new) - old) < 1e-9:
                changes.append((section, key, self.config[section][key], new))
        if changes:
            for section, key, _, new in changes:
                self.config[section][key] = new
            saved = False
            try:
                save = getattr(self.config, "save_config_async", None)
                if callable(save):
                    result = await save()
                else:
                    result = await asyncio.to_thread(self.config.save_config)
                saved = result is not False
            except Exception as exc:
                logger.warning(f"[白饭] 旧配置迁移保存出错：{type(exc).__name__}")
            finally:
                if not saved:
                    for section, key, original, new in changes:
                        if self.config[section].get(key) == new:
                            self.config[section][key] = original
            if not saved:
                logger.warning("[白饭] 旧配置未成功保存，保留原值，下次重载重试")
                return
        for marker in markers:
            await self.db.run(self.db.kv_set, marker, "1")

    def ensure_background(self) -> None:
        if self.closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        # 启动常驻任务时清除当前聊天的设置，避免后台长期持有该轮信息。
        with use_settings(None):
            if self._bg_task is None or self._bg_task.done():
                self._bg_task = loop.create_task(self._bg_loop())
            if self._worker_task is None or self._worker_task.done():
                self._worker_task = loop.create_task(self.stickers.worker())

    async def stop(self) -> None:
        if self._stop_task is None:
            self.closed = True
            self._stop_task = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._stop_task)

    async def _shutdown(self) -> None:
        tasks = list(self._tasks) + list(self.stickers._picture_tasks)
        for t in (self._bg_task, self._worker_task):
            if t:
                tasks.append(t)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 先排空投递，最后关库。任一清理异常都不能中止余下资源的回收。
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.db.run, self.db.close)
            cleanup.push_async_callback(self.embed.close)
            cleanup.callback(self.web_cache.clear)
            health = getattr(getattr(self, "router", None), "health", None)
            if health is not None and hasattr(health, "close"):
                cleanup.push_async_callback(health.close)
            await self.drain_deliveries()

    def spawn(self, coro) -> asyncio.Task | None:
        if self.closed:
            coro.close()
            return
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        def complete(t):
            self._tasks.discard(t)
            if not t.cancelled() and (exc := t.exception()) is not None:
                self.metrics.faults["异步任务"] += 1
                logger.warning(f"[白饭] 后台任务失败：{type(exc).__name__}")
        task.add_done_callback(complete)
        return task

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------

    def group_rules(self) -> str:
        """群聊说话规则。配置里还是旧版默认值的话，换成新的。"""
        rules = str(self.c("context", "group_rules", DEFAULT_GROUP_RULES) or "").strip()
        return DEFAULT_GROUP_RULES if rules.startswith(LEGACY_RULES_PREFIX) else rules

    @property
    def tz_hours(self) -> int:
        return zone.clean(self.ci("basic", "tz_offset", 8))

    @property
    def owner(self) -> str:
        scope = getattr(self, "connection_scope", None)
        if scope is not None and not scope.is_onebot:
            return ""
        return str(self.c("basic", "owner_qq", "") or "").strip()

    def enabled(self) -> bool:
        return self.cb("basic", "enabled", True) and not self.closed

    def group_allowed(self, gid: str) -> bool:
        if not gid or not self.enabled():
            return False
        groups = [str(g).strip() for g in (self.c("basic", "groups", []) or [])]
        groups = [g for g in groups if g]
        return not groups or str(gid) in groups

    def private_allowed(self) -> bool:
        return self.enabled() and self.cb("basic", "private_enabled", True)

    def _filled_names(self) -> tuple[str, ...]:
        return tuple(str(n).strip() for n in self.c("basic", "bot_names", []) or [] if str(n).strip())

    def bot_names(self) -> tuple[str, ...]:
        """她认得的名字。没填就用她的 QQ 昵称。"""
        myself.judge(self.cb("basic", "model_judge", True))
        names = self._filled_names() or tuple(dict.fromkeys(x for x in (*myself.persona_names(), self._nick) if x))
        myself.use(names, str(self.c("basic", "pronoun", "") or ""))
        return names

    def name_called(self, text: str) -> tuple[bool, bool]:
        """这句话有没有叫到她的名字：（算不算叫到, 是不是拿不准、要她自己看上下文）。"""
        names = [n for n in self.bot_names() if n]
        if not self.cb("basic", "name_judge", True):
            return any(myself.called(n, text) for n in names), False
        found = {myself.calling(n, text) for n in names}
        return "yes" in found or "maybe" in found, "yes" not in found and "maybe" in found

    def judge_model(self) -> str:
        """「判断」线路是不是单独选了模型：选了返回它的名字，没选（跟着聊天模型走）返回空串。"""
        try:
            router = self.router
            if router is not None and router.enabled:
                return str(router.state["config"]["tasks"].get(JUDGE, "") or router._task_default(JUDGE) or "")
            return str(self.c("decision", "provider_id", "") or "").strip()
        except Exception:
            return ""

    async def name_meant(self, sid: str, text: str, msg_id: int = 0) -> bool | None:
        """话里碰巧带上了名字、规则拿不准：先让「判断」线路的模型看一眼是不是在叫它。
        只在这条线路单独选了模型时才问——判断说不是，就省下一次聊天模型；它跟聊天模型是同一个时，
        直接交给聊天模型自己决定回不回，不多问一遍。返回 True/False；没问、没问成返回 None。"""
        if not self.judge_model():
            return None
        try:
            rows = await self.db.run(self.db.recent_messages, sid, 6, msg_id or None)
            names = "、".join(n for n in self.bot_names() if n)
            lines = "\n".join(f"{'你' if r['is_bot'] else r['name'] or '群友'}：{clip(str(r['text'] or ''), 80)}" for r in rows)
            prompt = myself.say(NAME_PROMPT.format(names=names, before=lines or "（没有）", text=clip(text, 200)))
            reply = await self.llm.chat(JUDGE, prompt, NAME_SYSTEM, optional=True, timeout=5, thinking="最低")
            if getattr(reply, "error_kind", "") or not reply:
                return None
            data = parse_json_loose(model_body(str(reply)))
            called = data.get("called") if isinstance(data, dict) else None
            return called if type(called) is bool else None
        except Exception as e:
            logger.debug(f"[白饭] 问是不是在叫它没问成：{type(e).__name__}")
            return None

    async def read_persona(self, text: str) -> None:
        """让模型把人设读一遍，记下名字、性别、年纪、是不是人。每份人设只读一次，读不出来过半小时再试，最多三回。"""
        key = myself.digest(text)
        if (not text.strip() or not self.cb("basic", "model_judge", True) or myself.told(text) is not None
                or key in self._reading_now):
            return
        self._reading_seen.setdefault(key, time.time())
        self._reading_now.add(key)
        try:
            saved = await self.db.run(self.db.kv_get, "bf_self:" + key, "")
            data = myself.stored(parse_json_loose(saved)) if saved else None
            if data is None:
                tries, wait = self._reading_tries.get(key, (0, 0.0))
                if tries >= 3 or time.time() < wait:
                    return
                self._reading_tries[key] = (tries + 1, time.time() + 1800)  # 先记一回：发出去之后本地出了岔子也不会没完没了地重读
                reply = await self.llm.chat(JUDGE, myself.READ_PROMPT.format(myself.excerpt(text)), myself.READ_SYSTEM, optional=True, timeout=60, thinking="最低")
                if getattr(reply, "error_kind", "") and not getattr(reply, "model", ""):
                    # 没配模型、预算停了、线路不可用：根本没发出去，不算一回，过半小时再看
                    self._reading_tries[key] = (tries, time.time() + 1800)
                data = None if getattr(reply, "error_kind", "") or not reply else myself.reading(text, parse_json_loose(model_body(str(reply))))
                if data is None:
                    return
                await self.db.run(self.db.kv_set, "bf_self:" + key, json.dumps(data, ensure_ascii=False))
                logger.info("[白饭] 让模型读了一遍人设：名字「%s」，%s", "、".join(data["names"]) or "没写", "不是人" if not data["human"] else data["word"] or "没写性别")
            myself.learn(text, data)
            self.bot_names()
        except Exception as e:
            logger.debug(f"[白饭] 读人设没成：{type(e).__name__}")
        finally:
            self._reading_now.discard(key)

    def reading_soon(self, text: str) -> bool:
        """这份人设是不是马上就会被模型读出来：开着、还没读过、头一回见到它不到十分钟。过了十分钟还没读成的，就按规则认的办。"""
        key = myself.digest(text)
        return (bool(text.strip()) and myself.judging() and myself.told(text) is None
                and time.time() - self._reading_seen.get(key, time.time()) < 600)

    def unsure_allowed(self, gid: str) -> bool:
        """拿不准的名字交给聊天模型看，一个群一小时最多六回，多了就按规则，免得名字容易撞的把安静的群变成句句都调模型。"""
        now = time.time()
        seen = [t for t in self._unsure_at.get(gid, ()) if now - t < 3600]
        if len(seen) >= 6:
            self._unsure_at[gid] = seen
            return False
        self._unsure_at[gid] = seen + [now]
        return True

    async def meet_self(self) -> None:
        """人设里写的名字和性别。启动后头一回用到前先读一次，之后隔半分钟看一眼有没有改。"""
        now = time.time()
        if now - self._met_at > 30:
            self._met_at = now
            await self.llm.persona_prompt(None)
            self.bot_names()

    def know_self(self) -> None:
        """每条消息进来时看一眼自己叫什么：聊天模块关着、只在私聊里用的，也要认得名字。没填名字就问 QQ 昵称，一天一次。"""
        self.bot_names()
        now = time.time()
        if now - self._met_at > 30:
            self.spawn(self.meet_self())
        if now - self._nick_at > 86400 and self.qq.client is not None and not self._filled_names():
            self._nick_at = now
            self.spawn(self.learn_nick())

    async def learn_nick(self) -> None:
        info = await self.qq.fetch("get_login_info")
        if not isinstance(info, dict):
            self._nick_at = time.time() - 86400 + 600  # 没问到，十分钟后再问
        nick = myself.nick(info.get("nickname")) if isinstance(info, dict) else ""
        if nick and nick != self._nick:
            self._nick = nick
            await self.db.run(self.db.kv_set, myself.NICK, nick)

    def is_admin(self, event) -> bool:
        return is_admin(event, self.owner)

    def get_sess(self, sid: str) -> Sess:
        s = self.sess.get(sid)
        if s is None:
            s = self.sess[sid] = Sess()
        return s

    def get_air(self, gid: str) -> air.GroupAir:
        a = self.airs.get(gid)
        if a is None:
            a = self.airs[gid] = air.GroupAir()
        return a

    def _restore_mutes(self) -> None:
        """重载前群友让她闭嘴的，没到点的接着算。存的是到点的时刻，过期的顺手清掉。旧版不认这几行，不影响。"""
        try:
            now, stale = time.time(), []
            for key, value in self.db.kv_prefix(MUTE).items():
                try:
                    until = float(value)
                except ValueError:
                    until = 0.0
                if now < until <= now + 86400:
                    self.get_air(key[len(MUTE):]).muted_until = until
                else:
                    stale.append(key)
            if stale:
                self.db.kv_delete(stale)
        except Exception as exc:
            logger.warning("[白饭] 没读到上次的闭嘴时间。类型 %s", type(exc).__name__)

    async def mute(self, gid: str, until: float) -> None:
        """闭嘴到什么时候，0 是解除。先生效再存盘，存不进去也只是重载后失效。"""
        self.get_air(gid).muted_until = until
        try:
            await (self.db.run(self.db.kv_set, MUTE + gid, repr(until)) if until
                   else self.db.run(self.db.kv_delete, [MUTE + gid]))
        except Exception as exc:
            logger.warning("[白饭] 闭嘴时间没存进去，重载后会失效。类型 %s", type(exc).__name__)

    def reactions(self) -> dict[str, int]:
        table = parse_table(str(self.c("air", "reactions", DEFAULT_REACTIONS)), 1)
        return {k: v[0] for k, v in table.items()}

    # ------------------------------------------------------------------
    # 记账和预算
    # ------------------------------------------------------------------

    def cost(self, io: int, ic: int, out: int) -> float:
        return (
            io * self.cf("bill", "price_in_miss", 0)
            + ic * self.cf("bill", "price_in_hit", 0)
            + out * self.cf("bill", "price_out", 0)
        ) / 1_000_000

    def has_price(self) -> bool:
        return any(
            self.cf("bill", k, 0) > 0
            for k in ("price_in_miss", "price_in_hit", "price_out")
        )

    async def refresh_today(self) -> None:
        async with self._bill_lock:
            await self._refresh_today()

    async def _refresh_today(self) -> None:
        today = day_str(time.time(), self.tz_hours)
        if self._today["day"] != today:
            (io, ic, out), priced = await self.db.run(self.db.day_totals, today)
            ui, uc, uo, known = unpriced(io, ic, out, priced)
            self._today = {
                "day": today,
                "tokens": io + ic + out,
                "cost": known + self.cost(ui, uc, uo),
            }

    async def record_usage(self, source: str, resp) -> None:
        await self.record_quoted(source,resp,None)

    async def record_quoted(self, source, resp, quote):
        if resp is None:
            return
        io, ic, out, model = extract_usage(resp)
        async with self._bill_lock:
            await self._refresh_today()
            cost = self.cost(io,ic,out)
            amount = quote.get("cost") if isinstance(quote,dict) and quote.get("currency")=="CNY" and quote.get("complete") else None
            priced = type(amount) in (int,float) and 0 <= amount < 1e12
            day = self._today["day"]
            if priced:
                await self.db.run(self.db.quoted_usage, day, source, model, io, ic, out, amount)
                cost = amount
            else:
                await self.db.run(self.db.add_usage, day, source, model, io, ic, out)
            self._today["tokens"] += io + ic + out
            self._today["cost"] += cost

    async def over_budget(self, gid: str = "", uid: str = "") -> bool:
        """超预算后停掉"可有可无"的调用，被 @ 的正常回复不受影响。"""
        finance = getattr(self, "finance", None)
        if finance and finance.decide("可选任务", optional=True, simulate=True, group=gid, user=uid)["blocked"]:
            return True
        return await self.over_daily_budget()

    FREE_VOICE = ("edge_tts", "genie_tts", "gsvi_tts_api")  # 微软免费的、自己电脑上跑的，不花钱

    async def voice_spent(self, event) -> bool:
        """有语音可发、要花钱、而且预算已经到顶。"""
        lab = getattr(self, "voice_lab", None)
        if not (lab and lab.active):
            try:
                provider = self.context.get_using_tts_provider(umo=event.unified_msg_origin)
                if provider is None or provider.provider_config.get("type") in self.FREE_VOICE:
                    return False
            except Exception:
                return False
        return await self.over_budget(str(event.get_group_id() or ""), str(event.get_sender_id() or ""))

    async def over_daily_budget(self) -> bool:
        token_budget = self.ci("bill", "daily_token_budget", 0) * 10_000
        cost_budget = self.cf("bill", "daily_cost_budget", 0)
        if token_budget <= 0 and cost_budget <= 0:
            return False
        await self.refresh_today()
        if token_budget > 0 and self._today["tokens"] >= token_budget:
            return True
        return cost_budget > 0 and self._today["cost"] >= cost_budget

    # 后台分享和主动私聊在同一个入口读取分流名单快照。
    @staticmethod
    def _read_policy(path: Path):
        return read_policy(path)

    @property
    def _route_path(self) -> Path:
        return self.data_dir.parent / "astrbot_plugin_baifan_route" / "lists.json"

    async def _route_allowed(self, book: str, key: str) -> bool | None:
        return await asyncio.to_thread(route_allowed, self._route_path, book, key)

    def _route_private_off(self, candidates=()) -> set[str]:
        """一次读取快照核对所有候选对象。缺失、旧版或损坏时暂停自动发送。"""
        policy = self._read_policy(self._route_path)
        return {u for u in candidates if permitted(policy, "people", u) is not True}

    # 保留指令匹配和分句入口，供主插件与发送流程共用。
    @staticmethod
    def is_command(event, text: str, commands: set[str]) -> bool:
        if Brain.calls_her(event, text) or command_words.talking(event, text):
            return False
        try:
            if event.get_extra("handlers_parsed_params"):
                return True
        except Exception:
            pass
        first = text.split(" ", 1)[0].lstrip("/") if text else ""
        return bool(event.is_at_or_wake_command and first in commands)

    HELP_WORDS = ("白饭", "白饭帮助")

    @staticmethod
    def calls_her(event, text: str) -> bool:
        """「白饭 在吗」这种：开头是她的名字、后面还有话，是在叫她，不是要看 /白饭 帮助。

        AstrBot 只看开头就会把它当成 /白饭 指令。这里认出来，帮助不弹，消息照常记、照常回。
        撞上别的指令（比如别的插件也叫这个名字）时不算。
        """
        head, _, rest = re.sub(r"\s+", " ", str(text or "").strip()).partition(" ")
        if head.lstrip("/") not in Brain.HELP_WORDS or not rest.strip():
            return False
        try:
            parsed = event.get_extra("handlers_parsed_params") or {}
        except Exception:
            parsed = {}
        return all(str(k).endswith("cmd_help") for k in parsed)

    def split_lines(self, text: str) -> list[str]:
        """一段话分成几条发。空列表＝原样发；一条＝只压平换行；多条＝分开发。"""
        if not self.cb("context", "split_lines", True):
            return []
        return split_sentences(text, most=self.ci("context", "split_max", 3))
