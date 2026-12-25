"""白饭：聊天、分流、缓存、画图、娱乐、空间。

这里统一注册指令和事件。runtime.py 管理模块启停，modules/ 保存五项独立业务。
想改行为，去 core/ 里找：
  brain.py     总流程
  air.py       读空气（要不要开口）
  memory.py    记忆的整理和取用
  stickers.py  表情包
  qq.py        贴表情、QQ 状态、签名
  markers.py   回复里的 [发表情] [贴] [PASS] 标记
  tells.py     她在回复末尾标的「听懂了什么」，和词表对照
  db.py        数据库
"""

# 注意：这个文件不要加 `from __future__ import annotations`。
# AstrBot 靠读取函数签名里的真实类型来解析指令参数（比如 GreedyStr）。
import asyncio
import sqlite3
import time
from functools import wraps
from pathlib import Path
from sys import maxsize

from .access import module_profile
from .connections import ConnectionScope, Endpoint, PLATFORMS

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star

from .core.brain import Brain
from .core.behavior import before_open
from .core import chat_meter, command_words, myself, outgoing, tells, web_native
from .core.chat import pictures
from .core.stickers import image_key
from .runtime import _ADMIN_ALERTS, Suite, legacy_code
from .lifecycle import Lifecycle

from .access import StarTools as StarTools, module_data_dir

try:
    from astrbot.core.star.filter.command import GreedyStr
except Exception:  # pragma: no cover - 老版本没有，就退化成只收一个词
    GreedyStr = str

__all__ = ["BaifanChat", "StarTools"]
PLUGIN_NAME = "astrbot_plugin_baifan"

# 自己的指令名，用来在监听里认出"这是一条指令"，不当聊天记录存
COMMANDS = {
    "白饭", "白饭状态", "白饭诊断", "账单", "记忆", "忘记", "改记忆", "记住", "整理记忆", "闭嘴", "张嘴",
    "表情库", "表情待审", "表情通过", "表情删除", "收表情", "日程", "生活",
    "主动名单", "主动开", "主动关", "主动找", "向量", "做梦", "来源", "白饭帮助", "官方联网",
    "分流", "模型分流", "私聊名单", "私聊开", "私聊关", "群名单", "群开", "群关", "缓存", "缓存状态",
    "画图", "画图帮助", "画", "改图", "取消画图", "画图额度", "画图测试", "发图测试", "设形象", "画图记录",
    "点歌", "图鉴", "签到", "积分", "称号", "抽签", "解签", "猜数字", "猜词", "接龙", "猜", "结束游戏",
    "水群榜", "发言榜", "存语录", "上墙", "语录", "黑历史", "删语录", "抽卡", "十连", "抽卡榜", "欧皇榜",
    "娱乐", "娱乐帮助", "发说说", "说说预览", "删说说", "空间状态", "空间", "空间帮助",
}  # fmt: skip

HELP_TEXT = """🍚 白饭·聊天
/分流　/缓存　/画图　/娱乐　/点歌　/空间
@我 或叫我名字正常聊；没叫我，我也会看气氛插话
/记忆 [@某人]  看我记了你什么
/忘记 编号…　/改记忆 编号 新内容　/来源 编号（私聊）
/记住 内容  让我记住一件关于你的事
/闭嘴 [分钟]  让我别主动插话　/张嘴  解除
/别学我　/可以学我  退出或恢复本群说法学习
/表情库  看我有多少表情包
管理（账单、日程、生活、向量、主动私聊设置和空间操作请私聊）：
　　　/账单 [天数]　/白饭状态　/白饭诊断（私聊）　/整理记忆 [积压或补]（查看积压或补一页，可能计费）
　　　/表情删除 上一张（⟨她⟩刚发的那张不合适时用）
　　　/表情待审　/表情通过 编号…|全部 [类别]　/表情删除 编号…
　　　/收表情 [类别]（引用一张表情再发）
　　　/日程 [重排]（看⟨她⟩今天怎么过）　/生活（⟨她⟩的小世界和没做完的事）
　　　/主动名单（私聊）　/主动开 序号…　/主动关 序号…（⟨她⟩可以主动私聊谁）
　　　/主动找 序号 [说什么]（私聊，让⟨她⟩现在就去找某个人）
　　　/向量 [一句话]（按意思找记忆的状态；带一句话就看它和哪些记忆最像）
　　　/官方联网 [开|关]（GPT 官方线路的联网搜索和搜图，OpenAI 另外按次计费）
　　　/做梦 [现在]（私聊，看上次夜里整理记忆改了什么；带「现在」马上整理一次）"""


def _plain(fn):
    """保留内部方法，但不注册与旧插件冲突的指令或工具。"""
    return fn


def _command(key, name, **kwargs):
    if legacy_code(key):
        return _plain
    return filter.command(name, **kwargs)


def _bound_command(fn):
    """保留 AstrBot 用于解析指令的真实签名，独立调度的指令同样要核对身份。"""
    @wraps(fn)
    async def dispatch(self, event, *args, **kwargs):
        if self._accept_connection(event):
            if command_words.talking(event, event.message_str):
                return  # 没打斜杠、后面跟的是闲话：当普通消息，交给她正常回
            if fn.__name__.startswith("fun_cmd_"):
                # 静默、冷却或总开关关闭时，留空的指令不再转给默认模型。
                event.should_call_llm(True)
                if "fun" not in self.modules or not self.modules["fun"]._enabled():
                    return
            brain = getattr(self, "brain", None)
            if brain is not None and not brain.closed:
                await brain.meet_self()  # 提示里怎么称呼机器人，按人设来
            async for result in fn(self, event, *args, **kwargs):
                for part in getattr(result, "chain", None) or ():
                    if isinstance(part, Comp.Plain):
                        part.text = myself.say(part.text)
                yield result
    return dispatch


def _request_busy(owner, event):
    """即使会话关闭了排队，宿主在途的模型请求也必须先记账再进入恢复预览。"""
    active = getattr(getattr(owner, "brain", None), "_vault_requests", None)
    task = asyncio.current_task()
    if active is None or task is None:
        return
    key, token = id(event), object()
    active[key] = token

    def finished(_):
        # 宿主异常或提前取消时可能不再回调响应钩子，不保留消息对象。
        if active.get(key) is token:
            active.pop(key)

    task.add_done_callback(finished)


def _request_done(owner, event):
    active = getattr(getattr(owner, "brain", None), "_vault_requests", None)
    if active is not None:
        active.pop(id(event), None)


class BaifanChat(Lifecycle, Star, Suite):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        from .local_settings import open_settings
        root = self._data_dir()
        self.config = open_settings(root, config)
        # 旧目录手动覆盖可能保留宿主表单。仅提醒，不删除插件代码、旧表单或旧配置。
        legacy_form = Path(__file__).with_name("_conf_schema.json")
        self.schema_warning = ""
        if legacy_form.exists() or legacy_form.is_symlink():
            self.schema_warning = ("发现旧版设置表单。请只在白饭控制台修改设置，并从 AstrBot 后台重新上传"
                                   "完整的安装包替换插件。保留原有配置和数据。")
            logger.warning("[白饭] %s", self.schema_warning)
        self.settings_error = getattr(self.config, "startup_error", "")
        self.data_error = ""  # 设置正常、聊天数据库打不开时的说明。消息照样全拦，但控制台能恢复备份
        if getattr(self, "settings_error", ""):
            logger.error("[白饭] %s", self.settings_error)
        elif getattr(self.config, "recovered", False):
            logger.warning("[白饭] 配置写入中断或原件损坏，已使用上次完整提交。")
        self._init_suite()
        self._fun_warned = 0.0
        self.panel = self.brain = None
        self._root = root
        self.vault_restore = ""
        vault = root.parent / (PLUGIN_NAME + "_vault")
        # 尚有恢复意图或上次事务未结束时，不得先打开数据库或构建档案。
        self._lifecycle = asyncio.Lock()
        self._restore_task = self._termination = None
        self._deferred = (
            (vault / "transaction").exists() or (vault / "transaction").is_symlink()
            or (not self.settings_error and ((vault / "pending").exists() or (vault / "pending").is_symlink()))
        )
        if not self._deferred and not self.settings_error:
            self._open_profile()

    def _open_profile(self):
        """打不开数据库也要让插件加载成功：加载失败的话名单、控制台都没了，AstrBot 会拿默认模型直接回话。"""
        try:
            self._open_data()
        except Exception as exc:  # noqa: BLE001 - 无论哪种原因，都比裸奔安全
            self.brain = None
            broken = type(exc) is sqlite3.DatabaseError
            self.data_error = self.settings_error = (
                ("聊天数据库坏了" if broken else "聊天数据库打不开（可能磁盘满了、没有读写权限或正被占用）")
                + "，白饭已暂停，群聊私聊都不回。原文件没有动。"
                + ("请到「备份与恢复」选一份备份恢复，再重载白饭。没有备份的话，把 baifan_chat.db 改个名字再重载，会从空白开始。"
                   if broken else "请先检查磁盘空间和权限，再重载白饭。还不行就到「备份与恢复」用备份恢复。"))
            logger.error("[白饭] %s类型 %s", self.data_error, type(exc).__name__, exc_info=not isinstance(exc, (sqlite3.Error, OSError)))

    def _open_data(self):
        root = self._root
        self.connection_scope = ConnectionScope(root)
        self.connection_scope.leave_note()
        self._connection_stamp = object()
        with module_profile(self.connection_scope.module_root):
            directory = module_data_dir(PLUGIN_NAME) if self.connection_scope.module_root else root
            before_open(root, self.config, directory)
            self.brain = Brain(self.context, self.config, directory, PLUGIN_NAME)
        self.brain._vault_requests = {}
        self.brain.connection_scope = self.connection_scope
        self.brain.qq.connection_scope = self.connection_scope

    @staticmethod
    def _data_dir() -> Path:
        """数据放在 data/plugin_data 下面，更新或重装插件不会丢。"""
        return module_data_dir(PLUGIN_NAME)

    async def terminate(self):
        # AstrBot 4.30.x 只在插件类自身的 __dict__ 查找停用方法。
        await super().terminate()

    def _warn_connection(self):
        message = self.connection_scope.warning_due()
        if message:
            logger.warning("[白饭] %s", message)

    def _accept_connection(self, event):
        if (self._stopping or self.settings_error or self._deferred
                or event.get_extra("baifan_service_fault")):
            return False
        stamp = event.get_extra("baifan_connection_stamp")
        # 恢复暂停只拦新消息。暂停前已收下的这轮由排空等待收尾，后续钩子照常处理。
        if self.vault_queued and stamp is None:
            return False
        if event.get_platform_name() not in PLATFORMS:
            return False
        # 请求、响应、工具与指令可能由框架分别调度。后续钩子复用本轮结论，
        # 不用慢回包把新客户端重新切回旧的客户端。重载后旧事件不交给新档案。
        if stamp is not None:
            return stamp is self._connection_stamp and Endpoint.from_event(event) == self.connection_scope.active
        was_unbound = self.connection_scope.active is None
        if was_unbound:
            self.connection_scope.crowded = self._several_accounts()
        ok = self.connection_scope.observe(event)
        if not ok:
            self._warn_connection()
        if ok and was_unbound:
            self.connection_scope.leave_note()
            if self.connection_scope._orphan:
                logger.info("[白饭] 主数据是空的，已沿用这个账号以前留下的名单、娱乐和画图数据。")
            # 旧库可能已被后台读入。与首条来信同时更换连接名时，同步刷新内存中的路由。
            for sess in self.brain.sess.values():
                if sess.umo:
                    sess.umo = self.connection_scope.session_address(sess.umo)
        event.set_extra("baifan_connection_stamp", self._connection_stamp if ok else False)
        if ok:
            self.brain.qq.capture(event)
            self.brain.know_self()
        return ok

    def _several_accounts(self) -> bool:
        """AstrBot 上是不是接了不止一个 QQ。看不清时按有处理，留给主人确认。"""
        try:
            found = [p for p in self.context.platform_manager.get_insts() if p.meta().name in PLATFORMS]
            return len(found) > 1
        except Exception:
            return True

    def _admin_command(self, event) -> bool:
        """主人或管理员发来的命令。「白饭 在吗」是在叫她，不算。"""
        return bool(self.brain is not None and self.brain.is_admin(event)
                    and self.brain.is_command(event, str(event.message_str or "").strip(), COMMANDS))

    async def _explain_owner(self, event):
        """旧数据归属没定时谁都不回，但主人发命令、管理员私聊要能知道原因。"""
        scope = getattr(self, "connection_scope", None)
        if self._stopping or self._deferred or scope is None or scope.attention()[0] != "legacy":
            return
        try:
            words = str(event.message_str or "").split(maxsplit=1)
            if words and words[0].lstrip("/") in COMMANDS and self._admin_command(event):
                event.set_extra("baifan_admin_alert", True)
                await event.send(event.plain_result(myself.say(_ADMIN_ALERTS["owner"])))
                return
        except Exception:
            logger.debug("[白饭] 归属说明没发出去。")
        await self._alert_admin(event, "owner")

    def _observe(self, phase, *args):
        """复用已有四个事件。默认只记录统计，按会话临时调试单独管理。"""
        try:
            if self.panel is not None:
                getattr(self.panel.traces, phase)(*args)
        except Exception as exc:
            logger.debug("[白饭] 未取得本次回复数据。类型 %s", type(exc).__name__)

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=maxsize)
    async def on_first_look(self, event: AstrMessageEvent):
        """赶在宿主处理「只 @ 机器人」之前：QQ 重复推送的丢掉，空 @ 先排队。"""
        if (event.get_platform_name() not in PLATFORMS or self.brain is None or not self.chat_active
                or not self._accept_connection(event)):
            return
        if self.brain.repeated_push(event) or not await self.brain.queue_bare_call(event):
            self._deny(event)

    @staticmethod
    def _song_rest(event, action):
        """宿主见这条已经发过东西（歌），就不再替她请求模型。本来该宿主发起的，由这里发起。"""
        rest = event.get_extra("bf_song_rest")
        if action or not rest or not event.is_at_or_wake_command or event.call_llm or event.is_stopped():
            return action
        return "llm", rest

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent):
        """每条群消息都经过这里：存下来，再决定要不要开口。"""
        if not self._accept_connection(event):
            return
        if not self.chat_active:
            return
        try:
            music = getattr(self.modules.get("fun"), "music", None)
            if music is not None and (answer := await music.natural(event, COMMANDS)) is not None:
                if answer:
                    yield event.plain_result(answer)
                if not event.get_extra("bf_song_rest"):
                    return
                event.should_call_llm(False)  # 「来一首晴天，再画一只猫」：歌办完了，后半句照常回
            self._observe("arrival", event, "收到消息")
            action = await self.brain.handle_group(event, COMMANDS)
            action = self._song_rest(event, action)
        except Exception as e:
            self._observe("note_arrival", event, "处理失败", "", "", "", dict(code="fault"))
            logger.warning(f"[白饭] 处理群消息出错，类型 {type(e).__name__}")
            return
        if not action:
            return
        kind, text = action
        if kind == "skip":
            # 这条并进他前面那条一起回了；它要是 @ 了她，别让 AstrBot 再单独回一次
            if event.is_at_or_wake_command:
                event.should_call_llm(True)
        elif kind == "say":
            result = event.plain_result(text)
            if not event.get_extra("bf_learning_receipt"):
                event.set_extra("baifan_repeat_result", result)
            yield result
        elif kind == "llm":
            conversation = await self.brain.current_conversation(event)
            # 已显式交给模型。即使回包为空或没能发出，也不再走第二次默认推理。
            event.should_call_llm(True)
            yield event.request_llm(prompt=text, conversation=conversation,
                                    image_urls=await self.brain.group_image_refs(event))

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def on_private_message(self, event: AstrMessageEvent):
        """私聊消息：存下来。回复一般由 AstrBot 正常处理，只有单发转发记录时由这里发起。"""
        if not self._accept_connection(event):
            return
        if not self.chat_active:
            return
        try:
            music = getattr(self.modules.get("fun"), "music", None)
            if music is not None and (answer := await music.natural(event, COMMANDS)) is not None:
                if answer:
                    yield event.plain_result(answer)
                if not event.get_extra("bf_song_rest"):
                    return
                event.should_call_llm(False)  # 「来一首晴天，再画一只猫」：歌办完了，后半句照常回
            self._observe("arrival", event, "收到消息")
            action = await self.brain.handle_private(event, COMMANDS)
            action = self._song_rest(event, action)
        except Exception as e:
            self._observe("note_arrival", event, "处理失败", "", "", "", dict(code="fault"))
            logger.warning(f"[白饭] 处理私聊消息出错，类型 {type(e).__name__}")
            return
        if not action:
            return
        if action[0] == "skip":
            # 这条已经并进对方的上一条里一起回了，别让 AstrBot 再单独回一次
            event.should_call_llm(True)
        elif action[0] == "llm":
            conversation = await self.brain.current_conversation(event)
            # 已显式交给模型。即使回包为空或没能发出，也不再走第二次默认推理。
            event.should_call_llm(True)
            yield event.request_llm(prompt=action[1], conversation=conversation,
                                    image_urls=self.brain.chat_image_refs(event))

    @filter.on_waiting_llm_request()
    async def meter_waiting(self, event: AstrMessageEvent):
        if event.get_platform_name() in PLATFORMS and (said := chat_meter.bare_call(self.brain, event)):
            # 宿主抢在前面替「只 @ 不说话」发起的回复，也照样过名单、选模型，由白饭裁历史和记账。
            await self.route_on_message(event)
            if event.is_stopped() or self.brain is None:
                self._leave_queue(event)
                return
            request, gid = event.get_extra("provider_request"), str(event.get_group_id() or "")
            if self.chat_active:
                if not self.brain.answer_bare_call(event):
                    self._deny(event)
                    self._leave_queue(event)
                    return
                if event.get_platform_name() == "aiocqhttp":
                    event.set_extra("enable_streaming", False)  # 和普通消息一样，等说完再整理动作标记
            if (self.chat_active and self.brain.enabled() and chat_meter.host_greeting(request)
                    and (self.brain.group_allowed(gid) if gid else self.brain.private_allowed())):
                # 宿主那段一百多字的说明会存进历史，换成一句短的；该怎么接放在当轮现场里，用完就没。
                request.prompt = said
                event.set_extra("bf_bare_call", True)
        if event.get_extra(chat_meter.ROUND) and (self._stopping or not self._accept_connection(event) or not chat_meter.prepare(self, event)):
            if self.brain is not None:
                self.brain._note_diag(event, "没有可用线路", code="line_refused")
            self._deny(event)
            self._leave_queue(event)

    def _leave_queue(self, event):
        """空 @ 排到了又决定不回：马上让给后面的人。"""
        if self.brain is not None and event.get_extra("bf_bare_turn"):
            self.brain.release_turn(event)

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self._accept_connection(event):
            if event.get_extra(chat_meter.ROUND):
                self._deny(event)
            return
        if not chat_meter.start(self, event):
            self.brain._note_diag(event, "没有可用线路", code="line_refused")
            self._deny(event)
            return
        _request_busy(self, event)
        if self.chat_active:
            try:
                await self.brain.inject(event, req)
                await chat_meter.record_search(self, event)
            except Exception as e:
                logger.warning(f"[白饭] 注入现场信息失败，类型 {type(e).__name__}")
        # 关闭聊天模块后，独立缓存模块仍可为宿主会话服务。
        cache = self.modules.get("cache")
        if cache is not None and not self._stopping:
            try:
                await cache.on_llm_request(event, req)
            except Exception as exc:
                logger.debug("[白饭] 缓存请求分析已跳过。类型 %s", type(exc).__name__)
        if self.chat_active:
            self._observe("request", event, req)

    @filter.on_agent_begin()
    async def meter_begin(self, event: AstrMessageEvent, run_context):
        if not self._stopping:
            try:
                chat_meter.bind(self, event, run_context)
            except Exception as exc:
                logger.debug("[白饭] 本轮仅统计宿主返回的最终结果。类型 %s", type(exc).__name__)

    @filter.on_agent_done()
    async def meter_done(self, event: AstrMessageEvent, run_context, response):
        try:
            await chat_meter.done(self, event, run_context, response)
        finally:
            _request_done(self, event)

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if not self._accept_connection(event):
            return
        try:
            await chat_meter.finish(self, event, resp)
            if not self.chat_active:
                return
            try:
                await self.brain.after_llm(event, resp)
                pictures.confirm(self.brain, event, resp)
            except Exception as e:
                logger.warning(f"[白饭] 处理模型回复出错，类型 {type(e).__name__}")
            self._observe("response", event, resp)
        finally:
            if not getattr(resp, "is_chunk", False) and not getattr(resp, "tools_call_name", None):
                _request_done(self, event)

    @filter.on_decorating_result()
    async def on_decorating_result(self, event: AstrMessageEvent):
        if not self._accept_connection(event):
            result = event.get_result()
            if event.get_extra("bf_guard") and result is not None and result.is_llm_result():
                # 重载前收下的那条，写完时已经换了实例。没人整理它的动作，至少不把标记发出去、念出来。
                if not outgoing.tidy_stray(event, result):
                    result.chain.clear()
            return
        if not self.chat_active:
            return
        tells.scrub(event)
        try:
            await self.brain.decorate(event)
        except Exception as e:
            logger.warning(f"[白饭] 处理要发出的消息时出错，类型 {type(e).__name__}")
        self._observe("decorated", event)

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent):
        if not self._accept_connection(event):
            return
        if not self.chat_active:
            return
        # after_sent 会释放本轮发送凭据。只在临时调试时读取已确认的文字。
        if self.panel is not None and self.panel.traces.debug.sid:
            self._observe("receipt", event)
        self._observe("counted", event)
        try:
            await self.brain.after_sent(event)
        except Exception as e:
            logger.warning(f"[白饭] 记录发送结果时出错，类型 {type(e).__name__}")
        self._observe("sent", event)
        # 名单只读时管理员仍可正常聊天。等正文发送、记账完成再提示，避免抢走宿主回复或污染记忆。
        # 名单指令自带告警，不会产生 baifan_bot_msg。
        route = self.modules.get("route")
        if (route is not None and (route._readonly or route._save_error)
                and event.get_extra("baifan_bot_msg") and not event.is_stopped()):
            await self._alert_admin(event, "readonly" if route._readonly else "save")

    @filter.llm_tool(name="search_memory")
    async def search_memory(self, event: AstrMessageEvent, keyword: str) -> str:
        """翻旧账：按关键词查找你记得的、关于群友或群里的旧事，以及这里最近聊天记录里的原话。只有眼前的背景信息不够用时才查。

        Args:
            keyword(string): 要查的关键词，比如人名、游戏名或某件事
        """
        if not self._accept_connection(event):
            return "该连接未启用白饭。"
        if not self.chat_active:
            return "聊天模块未启用。"
        if not self.brain.cb("memory", "search_tool", False):
            return "这个功能没有开启。"
        return await self.brain.search(event, keyword)

    # ------------------------------------------------------------------
    # 记忆指令。编号、天数这些都收成文字自己认：交给宿主认的话，写错了它只回一句「mem_id(int)」
    # ------------------------------------------------------------------

    @filter.command("记忆")
    @_bound_command
    async def cmd_memory(self, event: AstrMessageEvent, page: GreedyStr):
        """看看它记了你什么；管理员可以 @某人 看别人的。/记忆 2 看第 2 页"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        yield event.plain_result(await self.brain.cmd_memory(event, str(page)))

    @filter.command("忘记")
    @_bound_command
    async def cmd_forget(self, event: AstrMessageEvent, mem_id: GreedyStr):
        """删掉记忆，可以一次写几个编号。自己的可以自己删，其他的要管理员"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        yield event.plain_result(await self.brain.cmd_forget(event, str(mem_id)))

    @filter.command("改记忆")
    @_bound_command
    async def cmd_edit(self, event: AstrMessageEvent, text: GreedyStr):
        """改一条记忆的内容：/改记忆 编号 新内容"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        number, _, words = str(text).strip().partition(" ")
        found = command_words.ids(number)
        if not found or len(found) > 1:
            yield event.plain_result("用法：/改记忆 编号 新内容，比如 /改记忆 3 我爱喝茶。编号发 /记忆 看。")
            return
        yield event.plain_result(await self.brain.cmd_edit(event, found[0], words))

    @filter.command("记住")
    @_bound_command
    async def cmd_remember(self, event: AstrMessageEvent, text: GreedyStr):
        """让它记住一件关于你的事：/记住 内容"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        yield event.plain_result(await self.brain.cmd_remember(event, str(text)))

    @filter.command("来源")
    @_bound_command
    async def cmd_origin(self, event: AstrMessageEvent, mem_id: GreedyStr):
        """看一条记忆出自哪段聊天、由哪几条整理而来：/来源 编号"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        found = command_words.ids(str(mem_id)) or [0]
        if len(found) > 1:
            yield event.plain_result("一次只能看一条。用法：/来源 编号")
            return
        yield event.plain_result(await self.brain.cmd_origin(event, found[0]))

    @filter.command("做梦")
    @_bound_command
    async def cmd_dream(self, event: AstrMessageEvent, arg: GreedyStr):
        """看上次夜里整理记忆改了什么；/做梦 现在 马上整理一次（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("这个指令请在私聊里用")
            return
        yield event.plain_result(await self.brain.cmd_dream(str(arg)))

    @filter.command("整理记忆")
    @_bound_command
    async def cmd_summarize(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """整理当前会话。/整理记忆 积压 查看，/整理记忆 补 手动补一页（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        yield event.plain_result(await self.brain.cmd_summarize(event, str(arg)))

    # ------------------------------------------------------------------
    # 闭嘴 / 张嘴
    # ------------------------------------------------------------------

    @filter.command("闭嘴")
    @_bound_command
    async def cmd_mute(self, event: AstrMessageEvent, minutes: GreedyStr):
        """让它在这个群先别主动插话，默认 30 分钟（被 @ 还是会回）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result("这个指令要在群里用。")
            return
        if not self.brain.group_allowed(gid):
            return
        # 时间没写或看不懂就按 30 分钟，回话里写明了几分钟
        span = command_words.minutes(str(minutes))
        minutes = 30 if span is None else max(1, min(span, 24 * 60))
        await self.brain.mute(gid, time.time() + minutes * 60)
        yield event.plain_result(f"行，{minutes} 分钟内我不主动插话。@我还是会回。")

    @filter.command("张嘴")
    @_bound_command
    async def cmd_unmute(self, event: AstrMessageEvent):
        """解除闭嘴"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result("这个指令要在群里用。")
            return
        if not self.brain.group_allowed(gid):
            return
        await self.brain.mute(gid, 0.0)
        yield event.plain_result("我又可以说话了。")

    # ------------------------------------------------------------------
    # 表情包指令
    # ------------------------------------------------------------------

    @filter.command("表情库")
    @_bound_command
    async def cmd_sticker_stats(self, event: AstrMessageEvent):
        """看表情包库里有多少张、都是什么类别"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        rows = await self.brain.stickers.category_counts(str(event.get_group_id() or ""))
        pending = len(await self.brain.stickers.review_rows(str(event.get_group_id() or "")))
        if not rows and not pending:
            yield event.plain_result(
                "表情包库还是空的。"
                + ("群友发的表情出现两次以上我会自动收，或者" if self.brain.cb("sticker", "steal", False)
                   else "自动收表情没开，管理员可以到控制台「全部设置」搜「表情」打开；也可以")
                + "引用一张表情发 /收表情。"
            )
            return
        total = sum(int(r["c"]) for r in rows)
        cats = "、".join(f"{r['category']} {r['c']}" for r in rows) or "无"
        text = f"🗂 表情包库：可用 {total} 张（{cats}）"
        if pending:
            text += f"\n待审 {pending} 张，管理员发 /表情待审 查看"
        yield event.plain_result(text)

    @filter.command("表情待审")
    @_bound_command
    async def cmd_sticker_pending(self, event: AstrMessageEvent, page: str = "1"):
        """管理员看待审表情。私聊还可按页复查来源不明的旧图，每页 6 张。"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        # 私聊才展示历史来源不明的条目。批量指令始终只作用于正常待审区。
        bucket = "review" if event.is_private_chat() and not event.get_group_id() else "pending"
        found = command_words.ids(page)  # 页码写错就从第一页看
        page = max(1, min(found[0], 2**31 - 1)) if found and bucket == "review" else 1
        visible = await self.brain.stickers.review_rows(str(event.get_group_id() or ""), review=bucket == "review")
        rows = visible[(page - 1) * 6:page * 6]
        if not rows:
            yield event.plain_result("没有待审的表情。" if page == 1 else "这页没有表情，请从 /表情待审 重新查看。")
            return
        chain = []
        for r in rows:
            if not await self.brain.stickers.may_review(r, str(event.get_group_id() or "")):
                continue
            unknown = r["origin"] == "unknown"
            if unknown:
                state = "已通过，可自动发送" if r["status"] == "approved" else "待审，暂不发送"
                chain.append(Comp.Plain(text=f"\n旧图来源不明，{state}。"))
            if not r["path"] or not Path(r["path"]).exists():
                if unknown:
                    chain.append(Comp.Plain(text=f"#{r['id']} 文件失效，可按编号删除。"))
                    continue
                await self.brain.stickers.retire_missing(r)
                continue
            label = r["descr"] or "未识别"
            cat = r["category"] or "未分类"
            chain.append(Comp.Plain(text=f"\n#{r['id']} {label}（{cat}）\n"))
            chain.append(Comp.Image.fromFileSystem(r["path"]))
        if not chain:
            yield event.plain_result("这页没有可在当前会话展示的表情，请私聊查看。")
            return
        left = len(visible)
        if bucket == "review":
            summary = f"共 {left} 张待审或可复查的表情。旧图按编号处理。"
            if left > page * 6:
                summary += f"\n下一页用 /表情待审 {page + 1}"
        else:
            summary = f"共 {left} 张待审。"
        chain.append(
            Comp.Plain(
                text=f"\n{summary}\n/表情通过 编号…（或「全部」）[类别]，/表情删除 编号…"
            )
        )
        yield event.chain_result(chain)

    async def _review(self, event: AstrMessageEvent, args: str, status: str) -> str:
        words = str(args or "").replace("，", " ").replace(",", " ").split()
        ids = [int(w.lstrip("#")) for w in words if w.lstrip("#").isdigit()]
        rest = [w for w in words if not w.lstrip("#").isdigit() and not w.startswith("@")]
        do_all = "全部" in rest
        category = next((w for w in rest if w not in ("全部", "上一张")), "")
        if do_all:
            visible = await self.brain.stickers.review_rows(str(event.get_group_id() or ""))
            ids = [int(r["id"]) for r in visible[:200]]
        if "上一张" in rest:
            # 它刚发了张不合适的：不用查编号，直接说"上一张"
            gid = str(event.get_group_id() or "")
            sid = f"g:{gid}" if gid else f"p:{event.get_sender_id()}"
            last = self.brain.get_sess(sid).last_sticker_id
            if not last:
                return "我在这儿还没发过表情包。"
            ids.append(last)
            self.brain.get_sess(sid).last_sticker_id = 0
        if not ids:
            verb = "通过" if status == "approved" else "删除"
            tail = "（或「全部」）[类别]" if status == "approved" else "，或 /表情删除 上一张"
            return f"用法：/表情{verb} 编号…{tail}"
        results = []
        for image_id in ids[:200]:
            msg = await self.brain.stickers.set_status(
                image_id, status, category, gid=str(event.get_group_id() or ""),
                allow_unknown=event.is_private_chat() and not event.get_group_id() and not do_all,
            )
            results.append(msg or f"#{image_id} 没找到")
        self.brain._cats_cache = (0.0, [])  # 库变了，让可用类别重新统计
        if len(results) > 8:
            verb = "通过" if status == "approved" else "删除"
            return f"处理了 {len(results)} 张（{verb}）。"
        return "\n".join(results)

    @filter.command("表情通过")
    @_bound_command
    async def cmd_sticker_approve(self, event: AstrMessageEvent, args: GreedyStr):
        """通过待审的表情：/表情通过 3 5 [类别]，或 /表情通过 全部（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        yield event.plain_result(await self._review(event, str(args), "approved"))

    @filter.command("表情删除")
    @_bound_command
    async def cmd_sticker_delete(self, event: AstrMessageEvent, args: GreedyStr):
        """从库里删掉表情：/表情删除 3 5，或 /表情删除 上一张（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        yield event.plain_result(await self._review(event, str(args), "rejected"))

    @filter.command("收表情")
    @_bound_command
    async def cmd_sticker_add(self, event: AstrMessageEvent, category: str = ""):
        """引用一张表情再发这个指令，直接收进库里（管理员）：/收表情 [类别]"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if not event.get_group_id() or event.is_private_chat():
            yield event.plain_result("私聊图片不收进公共表情库，请在群里引用公开表情。")
            return
        reply = next(
            (c for c in (event.get_messages() or []) if isinstance(c, Comp.Reply)), None
        )
        image = None
        if reply is not None:
            image = next(
                (c for c in (getattr(reply, "chain", None) or []) if isinstance(c, Comp.Image)),
                None,
            )
        if image is None:
            yield event.plain_result("要先引用一张表情（图片），再发 /收表情 [类别]。")
            return
        file = str(getattr(image, "file", "") or "")
        url = str(getattr(image, "url", "") or "")
        if not url and file.startswith(("http://", "https://")):
            url = file
        category = str(category or "").strip()
        if category.startswith("@"):
            category = ""
        ok, msg = await self.brain.stickers.add_manual(
            image_key(file, url), url, category, event.unified_msg_origin
        )
        self.brain._cats_cache = (0.0, [])
        yield event.plain_result(msg)

    # ------------------------------------------------------------------
    # 账单、状态、帮助
    # ------------------------------------------------------------------

    @filter.command("日程")
    @_bound_command
    async def cmd_schedule(self, event: AstrMessageEvent, action: str = ""):
        """看它今天的日程（管理员）。/日程 重排 会重新安排今天"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("为保护会话隐私，请管理员私聊使用。")
            return
        yield event.plain_result(await self.brain.cmd_schedule(action.strip() == "重排"))

    @filter.command("主动名单")
    @_bound_command
    async def cmd_reach_list(self, event: AstrMessageEvent):
        """看她可以主动私聊谁（管理员）。会顺便把她的 QQ 好友补进名单"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("这个指令请在私聊里用")
            return
        self.brain.qq.capture(event)
        yield event.plain_result(await self.brain.cmd_reach_list(str(event.get_self_id() or "")))

    @filter.command("主动开")
    @_bound_command
    async def cmd_reach_on(self, event: AstrMessageEvent, targets: GreedyStr):
        """让她可以主动私聊某些人。/主动开 1 3 或 /主动开 QQ号（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("为保护会话隐私，请管理员私聊使用。")
            return
        yield event.plain_result(await self.brain.cmd_reach_switch(str(targets or ""), True))

    @filter.command("主动找")
    @_bound_command
    async def cmd_reach_now(self, event: AstrMessageEvent, args: GreedyStr):
        """让她现在就主动私聊某个人。/主动找 1 或 /主动找 QQ号 问问他周末来不来（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("这个指令请在私聊里用")
            return
        self.brain.qq.capture(event)
        yield event.plain_result(await self.brain.cmd_reach_now(str(args or "")))

    @filter.command("主动关")
    @_bound_command
    async def cmd_reach_off(self, event: AstrMessageEvent, targets: GreedyStr):
        """不让她主动私聊某些人。/主动关 2 或 /主动关 QQ号（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("为保护会话隐私，请管理员私聊使用。")
            return
        yield event.plain_result(await self.brain.cmd_reach_switch(str(targets or ""), False))

    @filter.command("生活")
    @_bound_command
    async def cmd_life(self, event: AstrMessageEvent):
        """看它的小世界、没做完的事和最近几天（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("为保护会话隐私，请管理员私聊使用。")
            return
        yield event.plain_result(await self.brain.cmd_life())

    @filter.command("账单")
    @_bound_command
    async def cmd_bill(self, event: AstrMessageEvent, days: str = "1"):
        """看 token 花费（管理员）。/账单 7 看最近 7 天"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("账单只有管理员能看。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("为保护会话隐私，请管理员私聊使用。")
            return
        days = str(days).strip().rstrip("天日")
        if not days.isdecimal():
            yield event.plain_result("用法：/账单 天数，比如 /账单 7，最多看 30 天。")
            return
        yield event.plain_result(await self.brain.cmd_bill(int(days[:4])))

    @filter.command("官方联网")
    @_bound_command
    async def cmd_native_search(self, event: AstrMessageEvent, state: str = ""):
        """开关 GPT 官方线路的联网搜索和搜图；不带参数看状态（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        state = str(state or "").strip()
        if state in ("开", "关"):
            await web_native.switch(self.brain, state == "开")
        elif state:
            yield event.plain_result("用法：/官方联网 开|关，不带参数看状态。")
            return
        yield event.plain_result(await web_native.report(self.brain))

    @filter.command("向量")
    @_bound_command
    async def cmd_vec(self, event: AstrMessageEvent, text: GreedyStr):
        """看按意思找记忆的状态；带一句话时看它和哪些记忆最像（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("为保护会话隐私，请管理员私聊使用。")
            return
        yield event.plain_result(await self.brain.cmd_vec(event, str(text)))

    @filter.command("白饭诊断")
    @_bound_command
    async def cmd_diagnostics(self, event: AstrMessageEvent):
        """仅管理员私聊查看各阶段耗时、上下文大小和后台任务状态。"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if event.get_group_id() or not self.brain.is_admin(event):
            yield event.plain_result("请管理员私聊使用。")
            return
        yield event.plain_result(self.brain.diagnostics() + "\n" + await self.brain.model_diagnostics())

    @filter.command("白饭状态")
    @_bound_command
    async def cmd_status(self, event: AstrMessageEvent):
        """看插件在这个群的运行情况（管理员）"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        gid = str(event.get_group_id() or "")
        if not self.brain.is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if not gid:
            yield event.plain_result("这个指令要在群里用。")
            return
        yield event.plain_result(await self.brain.cmd_status(gid))

    @filter.command("白饭", alias={"白饭帮助"})
    @_bound_command
    async def cmd_help(self, event: AstrMessageEvent):
        """显示指令列表"""
        if not self.chat_active:
            yield event.plain_result("白饭的聊天模块未启用。")
            return
        if self.brain.calls_her(event, event.message_str):
            return  # 「白饭 在吗」是在叫她：不弹帮助，交给她正常回
        yield event.plain_result(HELP_TEXT)

    async def _forward_command(self, key, method, event, *args):
        """仅转发代码中明确注册的命令。权限检查与宿主签名保留在各入口。"""
        module = self.modules.get(key)
        if module is None:
            label = {"route": "分流", "cache": "缓存", "paint": "画图", "qzone": "空间"}[key]
            yield event.plain_result(f"白饭的{label}模块未启用。")
            return
        async for result in getattr(module, method)(event, *args):
            yield result

    # 名单与模型分流

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1000)
    async def route_on_message(self, event: AstrMessageEvent):
        """先看这个人、这个群让不让聊；让的话，给消息标上该用的提供商"""
        if event.get_platform_name() not in PLATFORMS:
            return
        if getattr(self, "settings_error", ""):
            self._service_fault(event)
            await self._alert_admin(event, "data" if self.data_error else "unavailable")
            return
        if not self._accept_connection(event):
            self._deny(event)
            await self._explain_owner(event)
            return
        if self._stopping:
            self._deny(event)
            return
        route = self.modules.get("route")
        if self._blocked or route is None:
            self._service_fault(event)
            await self._alert_admin(event, "conflict" if "route" in self._collisions else "unavailable")
            return
        try:
            router = getattr(self.brain, "router", None)
            if router is not None and router.error and router.enabled:
                # 分流设置读不出来时照旧谁都不回，只放行主人和管理员的命令。名单照常先过。
                if not await route.gate(event):
                    if self._admin_command(event):
                        event.should_call_llm(True)
                    else:
                        if event.is_at_or_wake_command or not event.get_group_id():
                            self.brain._note_diag(event, "没有可用线路", code="line_broken")
                        self._deny(event)
                        await self._alert_admin(event, "dispatch")
                return
            await route.on_message(event)
        except Exception as exc:
            self._service_fault(event)
            logger.warning("[白饭] 名单检查异常，已拦截本次消息。类型 %s", type(exc).__name__)
            await self._alert_admin(event, "check")

    @_command("route", "分流", alias={"模型分流"})
    @_bound_command
    async def route_cmd_show(self, event: AstrMessageEvent):
        """看群聊、私聊、管理员私聊现在各用哪个模型（管理员）"""
        async for result in self._forward_command("route", "cmd_show", event):
            yield result

    @_command("route", "私聊名单")
    @_bound_command
    async def route_cmd_people(self, event: AstrMessageEvent):
        """看谁私聊过她、每个人现在是开还是关（管理员私聊）"""
        async for result in self._forward_command("route", "cmd_people", event):
            yield result

    @_command("route", "私聊开")
    @_bound_command
    async def route_cmd_people_on(self, event: AstrMessageEvent, targets: GreedyStr):
        """允许某些人私聊她。/私聊开 1 3 或 /私聊开 QQ号（管理员）"""
        async for result in self._forward_command("route", "cmd_people_on", event, targets):
            yield result

    @_command("route", "私聊关")
    @_bound_command
    async def route_cmd_people_off(self, event: AstrMessageEvent, targets: GreedyStr):
        """不让某些人私聊她。/私聊关 2 或 /私聊关 QQ号（管理员）"""
        async for result in self._forward_command("route", "cmd_people_off", event, targets):
            yield result

    @_command("route", "群名单")
    @_bound_command
    async def route_cmd_groups(self, event: AstrMessageEvent):
        """看她在哪些群、每个群现在是开还是关（管理员）"""
        async for result in self._forward_command("route", "cmd_groups", event):
            yield result

    @_command("route", "群开")
    @_bound_command
    async def route_cmd_groups_on(self, event: AstrMessageEvent, targets: GreedyStr):
        """让她在某些群里说话。/群开 1 或 /群开 群号（管理员）"""
        async for result in self._forward_command("route", "cmd_groups_on", event, targets):
            yield result

    @_command("route", "群关")
    @_bound_command
    async def route_cmd_groups_off(self, event: AstrMessageEvent, targets: GreedyStr):
        """让她在某些群里闭嘴。/群关 2 或 /群关 群号（管理员）"""
        async for result in self._forward_command("route", "cmd_groups_off", event, targets):
            yield result


    # 缓存

    @filter.on_llm_response()
    async def cache_on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        """记下每次回复用了多少缓存"""
        if not self._accept_connection(event):
            return
        module = self.modules.get("cache")
        if module is not None and not self._stopping:
            try:
                await module.on_llm_response(event, resp)
            except Exception as exc:
                logger.debug("[白饭] 缓存用量统计已跳过。类型 %s", type(exc).__name__)

    @_command("cache", "缓存", alias={"缓存状态"})
    @_bound_command
    async def cache_cmd_cache(self, event: AstrMessageEvent):
        """看各模型的输入、缓存命中和未上报次数（管理员）"""
        async for result in self._forward_command("cache", "cmd_cache", event):
            yield result


    # 画图

    @_command("paint", "画图", alias={"画图帮助"})
    @_bound_command
    async def paint_cmd_help(self, event: AstrMessageEvent):
        """画图插件的指令列表"""
        async for result in self._forward_command("paint", "cmd_help", event):
            yield result

    @_command("paint", "画")
    @_bound_command
    async def paint_cmd_draw(self, event: AstrMessageEvent, prompt: GreedyStr):
        """画一张图。/画 一只在书堆上睡觉的橘猫"""
        async for result in self._forward_command("paint", "cmd_draw", event, prompt):
            yield result

    @_command("paint", "改图")
    @_bound_command
    async def paint_cmd_edit(self, event: AstrMessageEvent, prompt: GreedyStr):
        """按描述改一张图。先引用一张图（或 @ 某人用他的头像）再发 /改图 描述"""
        async for result in self._forward_command("paint", "cmd_edit", event, prompt):
            yield result

    @_command("paint", "取消画图")
    @_bound_command
    async def paint_cmd_cancel(self, event: AstrMessageEvent, target: GreedyStr):
        """取消自己正在画的图。管理员可以 @某人 或写 QQ 号取消别人的"""
        async for result in self._forward_command("paint", "cmd_cancel", event, target):
            yield result

    @_command("paint", "画图额度")
    @_bound_command
    async def paint_cmd_quota(self, event: AstrMessageEvent):
        """看今天还能画几张"""
        async for result in self._forward_command("paint", "cmd_quota", event):
            yield result

    @_command("paint", "画图测试")
    @_bound_command
    async def paint_cmd_test(self, event: AstrMessageEvent):
        """检查画图接口通不通（管理员）"""
        async for result in self._forward_command("paint", "cmd_test", event):
            yield result

    @_command("paint", "发图测试")
    @_bound_command
    async def paint_cmd_probe(self, event: AstrMessageEvent):
        """查发图这一步卡在哪：本地现做几张全新的图依次发出来，不调画图接口、不花钱（管理员）"""
        async for result in self._forward_command("paint", "cmd_probe", event):
            yield result

    @_command("paint", "设形象")
    @_bound_command
    async def paint_cmd_look(self, event: AstrMessageEvent, action: str = ""):
        """把一张图设成她自己的长相参考（管理员）。引用一张图再发；/设形象 上一张；/设形象 清除"""
        async for result in self._forward_command("paint", "cmd_look", event, action):
            yield result

    @_command("paint", "画图记录")
    @_bound_command
    async def paint_cmd_last(self, event: AstrMessageEvent, action: GreedyStr):  # 写了默认值，宿主只传第一个词
        """看上一张图实际交给画图接口的提示词（管理员）"""
        async for result in self._forward_command("paint", "cmd_last", event, action):
            yield result

    @(filter.llm_tool(name="draw_picture") if not legacy_code("paint") else _plain)
    async def draw_picture(self, event: AstrMessageEvent, prompt: str, about_self: bool = False) -> str:
        """画一张图发到当前聊天里。只有对方明确要你画画、要看照片、要你发自拍或看看你那边的时候才用。

        Args:
            prompt(string): 自拍只写「自拍」，不要从日程、历史或上一张照片添加场景、活动、宠物、道具或穿着。自拍画风及人物按本次明确要求和授权形象处理。明确要画生活场景或其他内容时才写相应描述
            about_self(boolean): 对方想看你本人、你的自拍或你的日常时填 true。仅拍身边的物品、晚饭、宠物时描述画面主体，不写自拍。普通创作、其他人的照片填 false
        """
        if not self._accept_connection(event):
            return "该连接未启用白饭。"
        module = self.modules.get("paint")
        if module is None:
            return "画图功能没有开启。"
        return await module.draw_picture(event, prompt, about_self)


    # 娱乐

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def fun_on_group_message(self, event: AstrMessageEvent):
        """每条群消息记一笔：谁、哪天、几点。不存内容。"""
        if not self._accept_connection(event):
            return
        module = self.modules.get("fun")
        if module is not None:
            try:
                await module.on_group_message(event)
            except Exception as exc:
                # 只是发言统计。抛出去的话宿主会停掉这条消息，她就不回了。磁盘满时每条都会错，十分钟记一次。
                if time.monotonic() >= self._fun_warned:
                    self._fun_warned = time.monotonic() + 600
                    logger.warning("[白饭] 娱乐统计没写进去，这条不计入发言榜，回复不受影响。请检查磁盘空间。类型 %s",
                                   type(exc).__name__)

    @_command("fun", "点歌")
    @_bound_command
    async def fun_cmd_music(self, event: AstrMessageEvent, args: GreedyStr):  # 写了默认值，宿主只传第一个词
        """按歌名或心情点歌，可选语音、文件、卡片及时间范围。"""
        event.should_call_llm(True)
        music = getattr(self.modules.get("fun"), "music", None)
        if music is not None:
            result = await music.command(event, args)
            if result:
                yield event.plain_result(result)

    @_command("fun", "图鉴")
    @_bound_command
    async def fun_cmd_collection(self, event: AstrMessageEvent):
        """查看本群个人卡片收藏。"""
        module = self.modules.get("fun")
        if module is not None:
            async for result in module.cmd_collection(event):
                yield result

    async def _leisure(self, event, name, args):
        module = self.modules.get("fun")
        if module is not None and module._enabled():
            from .modules.fun.leisure import handle
            result = await handle(module, event, name, args)
            if result:
                yield event.plain_result(result)

    @_command("fun", "签到")
    @_bound_command
    async def fun_cmd_sign(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 签到"""
        async for result in self._leisure(event, "签到", args):
            yield result

    @_command("fun", "积分")
    @_bound_command
    async def fun_cmd_points(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 积分"""
        async for result in self._leisure(event, "积分", args):
            yield result

    @_command("fun", "称号")
    @_bound_command
    async def fun_cmd_title(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 称号"""
        async for result in self._leisure(event, "称号", args):
            yield result

    @_command("fun", "抽签")
    @_bound_command
    async def fun_cmd_fortune(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 抽签"""
        async for result in self._leisure(event, "抽签", args):
            yield result

    @_command("fun", "解签")
    @_bound_command
    async def fun_cmd_explain(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 解签"""
        async for result in self._leisure(event, "解签", args):
            yield result

    @_command("fun", "猜数字")
    @_bound_command
    async def fun_cmd_number(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 猜数字"""
        async for result in self._leisure(event, "猜数字", args):
            yield result

    @_command("fun", "猜词")
    @_bound_command
    async def fun_cmd_word(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 猜词"""
        async for result in self._leisure(event, "猜词", args):
            yield result

    @_command("fun", "接龙")
    @_bound_command
    async def fun_cmd_chain(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 接龙"""
        async for result in self._leisure(event, "接龙", args):
            yield result

    @_command("fun", "猜")
    @_bound_command
    async def fun_cmd_guess(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 猜"""
        async for result in self._leisure(event, "猜", args):
            yield result

    @_command("fun", "结束游戏")
    @_bound_command
    async def fun_cmd_finish(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """群娱乐 · 结束游戏"""
        async for result in self._leisure(event, "结束游戏", args):
            yield result

    @_command("fun", "水群榜", alias={"发言榜"})
    @_bound_command
    async def fun_cmd_rank(self, event: AstrMessageEvent, scope: str = "今日"):
        """发言排行。可选：今日、昨日、本周"""
        module = self.modules.get("fun")
        if module is None:
            return
        async for result in module.cmd_rank(event, scope):
            yield result

    @_command("fun", "存语录", alias={"上墙"})
    @_bound_command
    async def fun_cmd_quote_save(self, event: AstrMessageEvent):
        """引用一条消息再发这个指令，把它存进语录"""
        module = self.modules.get("fun")
        if module is None:
            return
        async for result in module.cmd_quote_save(event):
            yield result

    @_command("fun", "语录", alias={"黑历史"})
    @_bound_command
    async def fun_cmd_quote(self, event: AstrMessageEvent, keyword: str = ""):
        """随机翻一条语录。可以带关键词，或者 @某人"""
        module = self.modules.get("fun")
        if module is None:
            return
        async for result in module.cmd_quote(event, keyword):
            yield result

    @_command("fun", "删语录")
    @_bound_command
    async def fun_cmd_quote_delete(self, event: AstrMessageEvent, quote_id: GreedyStr):
        """删除一条语录（管理员、存这条的人、或被存的人）"""
        module = self.modules.get("fun")
        if module is None:
            return
        async for result in module.cmd_quote_delete(event, quote_id):
            yield result

    @_command("fun", "抽卡", alias={"十连"})
    @_bound_command
    async def fun_cmd_gacha(self, event: AstrMessageEvent, mode: str = ""):
        """模拟抽卡，默认十连；/抽卡 单抽 抽一发"""
        module = self.modules.get("fun")
        if module is None:
            return
        async for result in module.cmd_gacha(event, mode):
            yield result

    @_command("fun", "抽卡榜", alias={"欧皇榜"})
    @_bound_command
    async def fun_cmd_gacha_board(self, event: AstrMessageEvent):
        """欧皇榜和非酋榜（至少抽够 30 抽才上榜）"""
        module = self.modules.get("fun")
        if module is None:
            return
        async for result in module.cmd_gacha_board(event):
            yield result

    @_command("fun", "娱乐", alias={"娱乐帮助"})
    @_bound_command
    async def fun_cmd_help(self, event: AstrMessageEvent):
        """显示娱乐插件的指令列表"""
        module = self.modules.get("fun")
        if module is None:
            return
        async for result in module.cmd_help(event):
            yield result


    # 空间

    @_command("qzone", "发说说")
    @_bound_command
    async def qzone_cmd_post(self, event: AstrMessageEvent, text: GreedyStr):
        """发一条说说（管理员）。带内容就原样发，不带就让它自己写"""
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("空间管理请由管理员私聊使用。")
            return
        async for result in self._forward_command("qzone", "cmd_post", event, text):
            yield result

    @_command("qzone", "说说预览")
    @_bound_command
    async def qzone_cmd_preview(self, event: AstrMessageEvent):
        """让它写一条说说给你看，不发（管理员）"""
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("空间管理请由管理员私聊使用。")
            return
        async for result in self._forward_command("qzone", "cmd_preview", event):
            yield result

    @_command("qzone", "删说说")
    @_bound_command
    async def qzone_cmd_delete(self, event: AstrMessageEvent):
        """删掉它发的上一条说说（管理员）"""
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("空间管理请由管理员私聊使用。")
            return
        async for result in self._forward_command("qzone", "cmd_delete", event):
            yield result

    @_command("qzone", "空间状态")
    @_bound_command
    async def qzone_cmd_status(self, event: AstrMessageEvent):
        """检查空间登录是否正常、今天的自动发送安排（管理员）"""
        if event.get_group_id() or not event.is_private_chat():
            yield event.plain_result("空间管理请由管理员私聊使用。")
            return
        async for result in self._forward_command("qzone", "cmd_status", event):
            yield result

    @_command("qzone", "空间", alias={"空间帮助"})
    @_bound_command
    async def qzone_cmd_help(self, event: AstrMessageEvent):
        """显示空间插件的指令列表"""
        async for result in self._forward_command("qzone", "cmd_help", event):
            yield result
