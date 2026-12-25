"""白饭的模块生命周期与运行状态。注册表中只有主插件一个 Star。"""
import asyncio
from importlib import import_module
from pathlib import Path
from time import monotonic

from astrbot.api import logger
from astrbot.api.platform import MessageType

LABELS = {"chat": "聊天", "route": "分流", "cache": "缓存", "paint": "画图", "fun": "娱乐", "qzone": "空间"}
VERSION = "1.0.0"
ROOT = "astrbot_plugin_baifan"

# 只发固定句子。异常、路径、配置及名单内容都不进入私信。
_ADMIN_ALERTS = {
    "conflict": "旧版分流插件冲突，白饭已暂停。请保留数据和配置，移走旧分流插件代码后重载白饭。",
    "unavailable": "名单服务不可用，白饭已暂停。请在白饭控制台的「运行状态」检查分流模块。",
    "data": "白饭的聊天数据库打不开，已经暂停，群聊私聊都不回。原文件没有动。请打开白饭控制台的「备份与恢复」，选一份备份恢复，再重载白饭。",
    "dispatch": "白饭的分流设置文件坏了，⟨她⟩先不说话，免得用错模型。原文件没有动，你的 / 命令和控制台照常能用。请在控制台首页「需要关注」里看怎么修。",
    "owner": "白饭找到了以前的名单、娱乐等数据，但分不清是哪个 QQ 号的，所以先不说话。请打开白饭控制台「运行状态 → 平台兼容与迁移」，选好账号再重载白饭。",
    "check": "白饭检查名单时出错，已拦下这条消息。请检查分流模块和后台日志。",
    "readonly": "白饭的名单文件异常，普通会话可能受限。请核对名单，修复后重载白饭。",
    "save": "白饭未能保存名单，修改没有生效。请检查存储空间和写入权限。",
}


def legacy_code(key):
    """仅检查代码目录。旧数据目录和旧配置文件应一直保留。"""
    return (Path(__file__).resolve().parents[1] / (ROOT + "_" + key) / "main.py").is_file()


def configure_tool(context, name, enabled):
    """只调整本实例的工具，不覆写管理员在宿主工具页设置的权限。

    4.30.4 加载结束时会再次应用加载前的快照。禁用时直接撤下本插件的工具，
    避免旧设置意外启用它。下一次重载由装饰器重新注册。
    """
    try:
        manager = getattr(context, "get_llm_tool_manager", None)
        if not callable(manager):
            setter = context.activate_llm_tool if enabled else context.deactivate_llm_tool
            setter(name)
        elif not enabled:
            tools = manager()
            tool = tools.get_func(name)
            if tool is not None and tool.handler_module_path == __package__ + ".main":
                tools.remove_func(name)
    except Exception as exc:
        logger.warning("[白饭] 工具 %s 状态同步异常，类型 %s", name, type(exc).__name__)


def _host_admin_dm(owner, event):
    """仅信任当前生效配置明确列出的管理员与真实私信事件。"""
    if (event.event_kind != "message" or event.is_admin() is not True
            or event.get_extra("_api_key_allow_admin_role") is False
            or event.is_private_chat() is not True or event.get_group_id()
            or event.message_obj.group is not None
            or event.message_obj.type != MessageType.FRIEND_MESSAGE
            or event.session.message_type != MessageType.FRIEND_MESSAGE):
        return False
    uid, bot = event.get_sender_id(), event.get_self_id()
    admins = owner.context.get_config(umo=event.unified_msg_origin).get("admins_id")
    return (isinstance(uid, str) and bool(uid) and uid == uid.strip()
            and isinstance(bot, str) and bool(bot.strip()) and uid != bot.strip()
            and isinstance(admins, list) and uid in admins)


class Suite:
    def _init_suite(self):
        self.modules = {}
        self._started = self._stopping = False
        self._blocked = False
        self._notices = {}
        self._running = {"chat": True}
        self._stop_task = None
        self._collisions = set()
        self._alert_until = {}

    @property
    def vault_queued(self):
        return getattr(self, "_vault_queued", False)

    @vault_queued.setter
    def vault_queued(self, value):
        self._vault_queued = bool(value)
        if getattr(self, "brain", None):
            self.brain.restore_pending = self._vault_queued

    @vault_queued.deleter
    def vault_queued(self):
        self.vault_queued = False

    def _service_fault(self, event):
        """仅服务故障时保留宿主管理员私聊排障通道。名单拒绝或连接错配仍完整拦截。"""
        event.set_extra("baifan_service_fault", True)
        event.should_call_llm(True)
        try:
            from .main import COMMANDS
            text = event.message_str.strip()
            name = text[1:].split(maxsplit=1)[0] if text.startswith("/") and text[1:].strip() else ""
            if (name and name not in COMMANDS and name not in ("别学我", "可以学我")
                    and not getattr(self, "_stopping", False)
                    and _host_admin_dm(self, event)):
                return
        except Exception:
            pass
        event.stop_event()

    @property
    def chat_active(self):
        return not self._stopping and not self._blocked and self._running["chat"]

    @staticmethod
    def _deny(event):
        event.should_call_llm(True)
        event.stop_event()

    async def _alert_admin(self, event, issue):
        """仅答复本次私信。和宿主唤醒阶段一样使用当前会话配置，不能凭昵称、主人号或单独的角色放行。"""
        try:
            if self._stopping or event.get_extra("baifan_admin_alert") or not _host_admin_dm(self, event):
                return
            uid = event.get_sender_id()
            # 在第一次 await 前登记，连发、重复回调和发送失败都不会触发重试风暴。
            key, now = (uid, issue), monotonic()
            if now < self._alert_until.get(key, 0):
                return
            self._alert_until = {k: t for k, t in self._alert_until.items() if t > now}
            self._alert_until[key] = now + 3600
            event.set_extra("baifan_admin_alert", True)
            from .core.myself import say
            await event.send(event.plain_result(say(_ADMIN_ALERTS[issue])))
        except Exception:
            # 身份或发送接口不可用时，维持拦截结果，不转发到其他会话。
            logger.debug("[白饭] 本次管理员私聊提醒已跳过。")

    def _legacy_active(self, key):
        lookup = getattr(self.context, "get_registered_star", None)
        if not callable(lookup):
            return False
        meta = lookup(ROOT + "_" + key)
        return bool(meta and meta.activated and meta.star_cls)

    async def _start_suite(self):
        from . import settings
        self._started = True
        self._collisions = {k for k in LABELS if k != "chat" and
                            (legacy_code(k) or self._legacy_active(k))}
        try:
            self._notices = settings.prepare(self.config)
        except Exception as exc:
            logger.warning("[白饭] 旧配置检查失败，类型 %s", type(exc).__name__)
            self._notices = {k: "配置读取失败，请核对旧配置并重载。" for k in LABELS if k != "chat"}
        for key in self._collisions:
            self._notices[key] = "检测到旧独立插件，请保留配置和数据、移除旧插件代码后重载。"
        self._running = {k: settings.enabled(self.config, k) for k in LABELS}
        # 名单服务仍需运行。模型选择关闭不改变群和私聊的许可。
        for key in ("route", "cache", "paint", "fun", "qzone"):
            if key != "route" and "route" not in self.modules:
                self._notices.setdefault(key, "名单服务不可用，已暂停。请先解决分流模块提示。")
                continue
            if key in self._notices or (key != "route" and not self._running[key]):
                continue
            try:
                mod = import_module(f".modules.{key}.main", package=__package__)
                cls = getattr(mod, "Baifan" + key.capitalize())
                cfg = self.config.get(key) or {}
                if key == "route" and not self._running[key]:
                    cfg = dict(cfg, enabled=False)
                from .access import module_profile
                with module_profile(self.connection_scope.module_root):
                    obj = cls(self.context, cfg)
                obj.platform_adapter = self.brain.qq
                obj.suite = self
                obj.connection_scope = self.connection_scope
                self.modules[key] = obj
                if key == "fun":
                    try:
                        from .modules.music.service import Music
                        obj.music = Music(self, obj)
                    except Exception as exc:
                        logger.warning("[白饭] 点歌已停用，请检查音乐配置和依赖。类型 %s", type(exc).__name__)
                        self._notices[key] = "点歌未启动，请检查音乐配置与依赖。"
                if key in ("paint","qzone") and hasattr(obj, "studio"):
                    obj.studio.bind(self)
                if hasattr(obj, "initialize"):
                    await obj.initialize()
            except Exception as exc:
                logger.warning("[白饭] %s模块启动失败，类型 %s", LABELS[key], type(exc).__name__)
                self._notices[key] = "启动失败，请检查配置和日志后重载。"
                await self._stop_module(key)
        self._blocked = "route" not in self.modules
        if self._blocked:
            self._notices["chat"] = "名单不可用，已暂停消息处理。请先解决分流模块提示。"
        if "paint" not in self.modules and "paint" not in self._collisions:
            configure_tool(self.context, "draw_picture", False)
        for key in self._notices:
            logger.warning("[白饭] %s：%s", LABELS[key], self._notices[key])

    async def _stop_module(self, key):
        obj = self.modules.pop(key, None)
        if key == "fun" and getattr(obj,"music",None) is not None:
            await obj.music.stop()
        if obj is not None and hasattr(obj, "terminate"):
            try:
                await obj.terminate()
            except Exception as exc:
                logger.warning("[白饭] %s清理异常，类型 %s", LABELS[key], type(exc).__name__)

    async def _shutdown_suite(self):
        try:
            for key in reversed(tuple(self.modules)):
                await self._stop_module(key)
        finally:
            await self.brain.stop()

    async def _stop_suite(self):
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._shutdown_suite())
        await asyncio.shield(self._stop_task)
