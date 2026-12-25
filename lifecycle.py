"""单实例启停、恢复与资源交接。宿主事件和命令仍由 main 注册。"""
import asyncio

from astrbot.api import logger

from .runtime import configure_tool
from .settings import sort_prompt


async def _settle(task):
    """取消不能停止已经运行的目录交换线程，重复取消也要等到交接点。"""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            if not cancelled:
                raise
            break
    if cancelled:
        if not task.cancelled():
            task.exception()  # 即使线程后来失败，也要优先还原外层取消。
        raise asyncio.CancelledError
    return task.result()


class Lifecycle:
    async def initialize(self):
        """同一次启停只能有一个调用者进入初始化或资源释放阶段。"""
        owner = False
        try:
            async with self._lifecycle:
                if not self._started and not self._stopping:
                    owner = True
                    await self._initialize()
        except BaseException:
            if owner:
                await self.terminate()
            raise

    async def _initialize(self):
        # 宿主在 initialize 前已启用事件。名单、分流和恢复提交完成前不接收消息，
        # 恢复后的新数据在 finish 移除回滚凭据前也不接纳会被回滚的新写入。
        restoring, self._deferred = self._deferred, True
        if restoring:
            from .panel.vault import startup
            self._restore_task = asyncio.create_task(asyncio.to_thread(startup, self._root, self.config))
            self.vault_restore = await _settle(self._restore_task)
            if self._stopping:
                return
            if self.settings_error:
                # 事务回滚可能同时修复了损坏的独立配置。再次读取提交副本后才允许打开档案。
                from .local_settings import open_settings
                self.config = open_settings(self._root)
                self.settings_error = getattr(self.config, "startup_error", "")
            if not self.settings_error:
                self._open_profile()
        if self.settings_error:
            # 保留只读的故障提示与宿主排障指令，不进入业务数据库或启动任何子模块。
            self._started = self._blocked = True
            for tool in ("search_memory", "draw_picture"):
                configure_tool(self.context, tool, False)
            await self._start_panel()
            return
        from .core.automation import Automation
        # 子模块可能在初始化时启动自己的轮询。恢复提交前与备份预览共用暂停门。
        committing = self.vault_restore == "pending"
        if committing:
            self.vault_queued = True
        self.brain.automation = Automation(self)
        self._warn_connection()
        await self._start_suite()
        if self._stopping:
            return
        start_background = await self._start_chat()
        if self._stopping:
            return
        if committing:
            from .panel.vault import finish
            self._restore_task = asyncio.create_task(asyncio.to_thread(finish, self.connection_scope.root))
            self.vault_restore = await _settle(self._restore_task)
        if not self._stopping:
            if committing:
                self.vault_queued = False
            if start_background:
                start_background()
            await self._start_panel()
            if self._stopping:
                return
            self._deferred = False
            self.brain.automation.start()

    async def _start_chat(self):
        from .core.finance import Finance
        from .modules.route.dispatch import Dispatch
        from .core.social250 import Social
        self.social250 = Social(self)
        self.brain.social250 = self.social250
        self.brain.voice250_config = self.social250.voice
        from .core.voice_lab import VoiceLab
        self.brain.voice_lab = VoiceLab(self)
        await self.brain.voice_lab.load()
        from .core.journey260 import Journey
        self.journey260 = self.brain.journey260 = Journey(self)
        await self.journey260.load()
        self.brain.finance = Finance(self)
        if not self._blocked:
            self.brain.router = Dispatch(self)
            self.brain.llm.brain = self.brain
        cache = self.modules.get("cache")
        if cache is not None:
            cache.attach(self.brain)
        # 跟随当前加载的模块，避免切换开关后提前改变进行中的请求。
        self.brain.cache_active = cache is not None and bool(cache.config.get("enabled", True))
        self.brain.prompt_sorted = cache is not None and sort_prompt(cache.config)
        self.brain.cache_policies = cache.policies if self.brain.cache_active else None
        self.brain.cache_defaults = cache.settings if self.brain.cache_active else None
        self.brain.llm.cache_observer = cache.record_auxiliary if self.brain.cache_active else None
        from .core import thinking
        thinking.install()
        from .panel.presets import attach
        attach(self.brain)
        from .panel.personas import attach as attach_personas
        attach_personas(self.brain)
        from .core.scope_persona import attach as attach_bindings
        attach_bindings(self.brain)
        await self.brain.migrate_defaults()
        await self.brain.migrate_dream_last()
        configure_tool(self.context, "search_memory",
                       self.chat_active and self.brain.cb("memory", "search_tool", False))

        return self.brain.ensure_background if self.chat_active else None

    async def _start_panel(self):
        # 管理页独立于聊天逻辑。没有后台接口或面板加载失败时聊天仍可运行。
        if self.panel is None and callable(getattr(self.context, "register_web_api", None)):
            try:
                from .panel.controller import PanelController

                panel = PanelController(self)
                await panel.initialize()
                self.panel = panel
            except Exception as exc:
                logger.warning("[白饭] 内置面板加载失败，聊天继续运行。类型 %s", type(exc).__name__)

    async def terminate(self):
        """停用面板并释放聊天资源。"""
        self._stopping = True
        if self._termination is None:
            self._termination = asyncio.create_task(self._terminate_after_init())
        await _settle(self._termination)

    async def _terminate_after_init(self):
        async with self._lifecycle:
            if self.brain is None:
                panel, self.panel = self.panel, None
                if panel is not None:
                    await panel.terminate()
                return
            await self._release_resources()

    async def _release_resources(self):
        # 即便语音会话关闭失败或被取消，数据库、面板和后台也必须停止。
        try:
            if getattr(self.brain, "voice_lab", None):
                await self.brain.voice_lab.shutdown()
        except Exception as exc:
            logger.warning("[白饭] 语音停止异常，类型 %s", type(exc).__name__)
        finally:
            await Lifecycle._release_services(self)

    async def _release_services(self):
        # CancelledError 与普通异常分开处理，先依次释放资源，再向调度者传递取消。
        try:
            if getattr(self.brain, "automation", None):
                await self.brain.automation.stop()
        except Exception as exc:
            logger.warning("[白饭] 自动化停止异常 %s", type(exc).__name__)
        finally:
            panel, self.panel = self.panel, None
            try:
                self.brain.llm.cache_observer = None
                from .core import thinking
                thinking.uninstall()
            except Exception as exc:
                logger.warning("[白饭] 思考参数清理异常。类型 %s", type(exc).__name__)
            finally:
                try:
                    if panel is not None:
                        try:
                            await panel.terminate()
                        finally:
                            from .panel.vault import end_preview
                            end_preview(panel)
                except Exception as exc:
                    logger.warning("[白饭] 内置面板清理异常。类型 %s", type(exc).__name__)
                finally:
                    await self._stop_suite()
