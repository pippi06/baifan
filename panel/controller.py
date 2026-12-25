"""白饭控制台。只使用已加载的聊天实例，不自己打开第二条数据库连接。"""
import asyncio
import json
import secrets
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
from statistics import median

from astrbot.api import logger
from astrbot.api.web import json_response, request
try:
    from astrbot.core import DEMO_MODE
    from astrbot.core.workspace import API_KEY_USERNAME_PREFIX
except ImportError:
    # 失去宿主鉴权标记时不猜测身份。
    DEMO_MODE = True
    API_KEY_USERNAME_PREFIX = ""


from .common import PanelError, nicknames, redact, worker_inputs
from .memories import memories, change
from .traces import Traces

from ..core import myself
from ..runtime import ROOT, VERSION, LABELS
from ..settings import enabled

PAGES = {"overview": "运行概览", "memories": "查找记忆", "recent": "最近回复", "change": "管理记忆",
         "diagnostics": "模型诊断", "module": "模块开关",
         "config": "设置与备份", "roster": "群聊与私聊名单", "memory": "记忆操作与来源",
         "cache": "缓存分析", "analytics": "历史用量与预算"}


async def _change_pwd_hint() -> bool:
    """只用宿主的布尔提示，兼容没有这一内部服务的版本。仅供已鉴权的概览请求。"""
    try:
        stats = request._request.app.state.services.stats
        return await asyncio.wait_for(stats.is_default_cred(), timeout=0.5) is True
    except Exception:
        # 不记录宿主异常，也不对当前口令是否安全作推断。
        return False


async def _body(limit):
    """4.30.4 的公开接口只有整包读取。优先逐块计数，宿主缺少流接口时须有长度。"""
    declared = request.headers.get("content-length")
    if declared is not None:
        if not (1 <= len(declared) <= 16 and declared.isascii() and declared.isdecimal()):
            raise PanelError("请求长度无效。")
        if int(declared) > limit:
            raise PanelError("请求内容过长。")
    stream = getattr(getattr(request, "_request", None), "stream", None)
    if callable(stream):
        raw = bytearray()
        async for chunk in stream():
            if len(raw) + len(chunk) > limit:
                raise PanelError("请求内容过长。")
            raw.extend(chunk)
    elif declared is not None:
        raw = await request.body()
        if len(raw) > limit:
            raise PanelError("请求内容过长。")
    else:
        raise PanelError("请提供请求长度。")
    try:
        return len(raw), json.loads(raw)
    except (ValueError, RecursionError):
        raise PanelError("请求格式无效。") from None


def _summary(db, offset):
    # 与聊天插件的账单使用同一个时区。只读统计，不查询聊天正文。
    now = datetime.now(timezone(timedelta(hours=offset)))
    day = now.strftime("%Y-%m-%d")
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    calls = db.usage_by_source(day)
    usage = [dict(name=redact(r["source"])[:36], calls=r["calls"],
                  tokens=sum(int(r[k] or 0) for k in ("io", "ic", "o"))) for r in calls]
    counts = db._one(
        "SELECT count(*) AS total, count(k.mem_id) AS pinned FROM memories m "
        "LEFT JOIN pins k ON m.id=k.mem_id WHERE m.archived=0 AND m.scope IN ('public','private') "
        "AND (m.subject LIKE 'g:%' OR m.subject LIKE 'u:%')")
    # 只按小时汇总，避免把任何会话正文带出数据库。
    hourly = [dict(received=0, sent=0) for _ in range(24)]
    for row in db._all(
        "SELECT CAST((ts - ?) / 3600 AS INTEGER) AS hour, count(*) AS total, "
        "sum(is_bot) AS sent FROM messages WHERE ts>=? AND ts<? GROUP BY hour",
        (start, start, start + 86400),
    ):
        hourly[row["hour"]] = dict(received=row["total"] - row["sent"], sent=row["sent"])
    return dict(today=day, tz=offset, memory=counts["total"], pinned=counts["pinned"],
                received=sum(h["received"] for h in hourly), sent=sum(h["sent"] for h in hourly), hourly=hourly,
                usage=usage, tokens=sum(r["tokens"] for r in usage))


def _rate_limit(context, brain):
    """AstrBot 自己的限速排在白饭前面，闲聊也占名额，@ 她也要跟着等。只读不改，读不到就不提示。"""
    try:
        groups = [(s.last_msg_ts, s.umo) for sid, s in brain.sess.items() if s.umo and sid.startswith("g:")]
        # 不同的群可以用不同的配置文件，看最近在聊的群实际用的那份。
        for umo in [umo for _, umo in sorted(groups, reverse=True)[:16]] or [None]:
            row = context.get_config(umo=umo)["platform_settings"]["rate_limit"]
            count, seconds = int(row["count"]), int(row["time"])
            if count > 0 and seconds > 0:
                return dict(count=count, seconds=seconds, discard=row.get("strategy") == "discard")
    except Exception:  # noqa: BLE001 - 宿主版本不同就不提示
        pass
    return None


class PanelController:
    """管理页随当前聊天实例一起启停，直接复用它的配置和数据库。"""

    def __init__(self, owner):
        self.owner = owner
        self._revision = secrets.token_urlsafe(18)
        self.context = owner.context
        self.brain = owner.brain
        self.traces = Traces()
        if self.brain is not None:
            self.brain._traces = self.traces
        self._closed = False
        self._config_pending = False
        self._settings_lock = asyncio.Lock()
        self._vault_lock = asyncio.Lock()
        self._session = secrets.token_urlsafe(24)

    async def initialize(self):
        try:
            for endpoint, label in PAGES.items():
                self.context.register_web_api(
                    f"/{ROOT}/{endpoint}", getattr(self, "api_" + endpoint),
                    ["POST"], "白饭控制台 · " + label)
        except Exception:
            # 一部分路由注册成功后出错时也要清理。
            await self.terminate()
            raise

    async def terminate(self):
        self._closed = True
        self._session = ""
        if getattr(self.brain, "_traces", None) is self.traces:
            self.brain._traces = None
        async with self._vault_lock, self._settings_lock:
            pass  # 不在一项已开始的配置写入中途关闭数据库或释放路由。
        from .vault import end_preview
        end_preview(self)
        timer = getattr(self.brain, "_lab_expiry", None)
        if timer is not None:
            timer.cancel()
            self.brain._lab_expiry = None
        for name in ("_arena_previews", "_arena_series", "_automation_previews", "_flow_previews", "_care_previews", "_lab_previews"):
            getattr(self, name, {}).clear()
        try:
            self.traces.close()
        finally:
            # AstrBot 4.30.4 没有单路由注销接口。重载时只移除自己绑定的回调。
            handlers = getattr(self.context, "registered_web_apis", None)
            if isinstance(handlers, list):
                handlers[:] = [row for row in handlers if not (
                    isinstance(row, (tuple, list)) and len(row) >= 2 and getattr(row[1], "__self__", None) is self
                )]

    def _chat(self):
        if self._closed or self.brain is None or self.brain.closed:
            raise PanelError("白饭正在重载，请稍后刷新。", "offline")
        return self.brain

    def _modules(self):
        owner = self.owner
        rows = []
        for key, label in LABELS.items():
            obj = owner.modules.get(key)
            active = owner.chat_active if key == "chat" else obj is not None and owner._running[key]
            notice = owner._notices.get(key, "")
            if key == "chat" and not notice:
                notice = getattr(owner, "schema_warning", "") or getattr(owner.brain, "_owner_note", "")
            if not notice and key == "route" and obj is not None and obj._readonly:
                notice = obj._readonly
            if not notice and key == "route" and (router := getattr(owner.brain, "router", None)) is not None and router.enabled:
                notice = router.error or router.muted_note()
            if active and key in ("chat", "cache", "fun", "route") and (key != "chat" or owner.brain is not None):
                cfg = owner.brain.config if key == "chat" else obj.config
                section = cfg.get("basic", {}) if key in ("chat", "fun") else cfg
                if not section.get("enabled", True) and not notice:
                    if key == "cache":
                        notice = "通用缓存优化和统计已关闭。" + (
                            "提示词仍使用优化排序。" if getattr(self.brain, "prompt_sorted", False) else "提示词使用原始顺序。")
                    else:
                        notice = "模块已加载，但细项配置中的开关已关闭。"
            rows.append(dict(id=key, name=label, installed=True, active=active, enabled=enabled(owner.config, key),
                             version=VERSION, notice=notice))
        return rows

    def _writable(self):
        cfg = self.owner.config
        return (not self.owner._stopping and callable(getattr(cfg, "save_config", None))
                and bool(getattr(cfg, "config_path", None))
                and isinstance(cfg.get("modules", {}), dict))

    def _set_module(self, data):
        """在同一设置锁内校验、保存、换版本。运行状态保留到重载，避免中断进行中的发送。"""
        key, requested = data.get("id"), data.get("enabled")
        if (set(data) != {"id", "enabled", "revision", "session", "confirm"} or
                not isinstance(key, str) or key not in LABELS or type(requested) is not bool or
                data.get("confirm") is not True):
            raise PanelError("请确认要修改的模块开关。")
        if not self._writable():
            raise PanelError("当前配置不可写，请在 AstrBot 中检查配置。", "unavailable")
        if data["revision"] != self._revision:
            raise PanelError("其他页面已保存过开关，请刷新后再改。", "conflict")
        cfg = self.owner.config
        if enabled(cfg, key) == requested:
            raise PanelError("这项开关已经是目标状态，请刷新。", "conflict")
        from .configuration import save_module
        save_module(self, key, requested)
        self._revision = secrets.token_urlsafe(18)
        return {"message": "已保存，重载白饭后生效。" if requested != self.owner._running[key]
                else "已恢复当前运行设置。"}

    async def _overview(self):
        return dict(await self._stats(), me=await self._me())

    async def _me(self):
        """页面上怎么称呼机器人、叫什么名字。人设还没读过就先读一次。"""
        brain = self.brain
        if brain is not None and not brain.closed:
            brain.bot_names()
            await brain.llm.persona_prompt(None)
        return dict(name=myself.main("机器人"), ta=myself.pronoun())

    async def _stats(self):
        plugins = self._modules()
        if getattr(self.owner, "settings_error", ""):
            # 只是聊天数据库打不开时，仍给备份页一个会话，好从备份恢复。
            rescue = bool(getattr(self.owner, "data_error", ""))
            basic = self.owner.config.get("basic") if hasattr(self.owner.config, "get") else None
            offset = basic.get("tz_offset") if isinstance(basic, dict) else None
            return dict(available=False, notice=self.owner.settings_error, plugins=plugins, vault=rescue,
                        session=self._session if rescue else "", tz=offset if type(offset) is int else 8)
        try:
            brain = self._chat()
        except PanelError as exc:
            return dict(available=False, notice=str(exc), plugins=plugins, session="")
        session, revision = self._session, self._revision
        stats = await brain.db.run(_summary, brain.db, brain.tz_hours)
        times = [r["model"] for rows in brain.metrics.samples.values() for r in rows if "model" in r]
        return dict(available=True, notice=getattr(self.owner, "schema_warning", ""),
                    plugins=plugins, session=session, **stats,
                    writable=self._writable(), revision=revision, config_pending=self._config_pending,
                    latency=round(median(times), 2) if times else None,
                    paused=len(brain.llm._paused), enabled=self.owner.chat_active and brain.enabled())

    def _check_restore(self, endpoint, action):
        if (getattr(self.owner, "vault_queued", False)
                and endpoint in ("config", "change", "module", "roster", "memory")
                and not (endpoint == "config" and action in (
                    "vault_get", "vault_cancel", "vault_restore", "vault_export", "vault_chunk_download", "automation_get", "flow_get"
                ))):
            if getattr(self, "_vault_deadline", 0):
                raise PanelError("正在预览恢复并暂停收信。请在备份页确认、取消暂停或等暂停到期后再操作。", "conflict")
            raise PanelError("已安排恢复。请重载白饭或在备份页取消恢复后再操作。", "conflict")

    def _snapshot(self, action):
        """只把本次操作需要的宿主数据交给工作线程。调用方持有设置锁。"""
        if action.startswith(("scope_", "tune_")):
            from .scopes import _providers
            try:
                actor = request.username
            except (AttributeError, RuntimeError, LookupError):
                actor = ""
            return {"actor": actor, "routes": _providers(self.brain)}
        if action.startswith("preset_"):
            from .presets import _links
            return {"links": _links(self.brain)}
        if action in ("get", "save", "restore", "backup") or action.startswith("history_"):
            from .configuration import _provider_ids, _get, _KEY
            secret = _get(getattr(self.owner, "config", {}), _KEY)
            from .setting_layout import _safe, voice_ready
            return {**{key: _provider_ids(self.context, key, secret)
                       for key in ("get_all_providers", "get_all_embedding_providers")},
                    "tts": _safe("语音", lambda: voice_ready(self), True)}
        return {}

    async def _serial(self, endpoint, data, fn, *, background=True):
        # 备份文件操作另排队。预览、恢复、取消和停用按同一顺序取锁。
        action = data.get("action")
        action = action if isinstance(action, str) else ""
        async with AsyncExitStack() as locks:
            if action.startswith("vault_") and endpoint == "config":
                # 刷新列表和分块下载只读现有文件，由 _PACKET_LOCK 短暂互斥，不等整包压缩或校验。
                if action not in ("vault_get", "vault_chunk_download"):
                    await locks.enter_async_context(self._vault_lock)
                if action in ("vault_restore", "vault_cancel") or (action == "vault_preview" and data.get("freeze") is True):
                    await locks.enter_async_context(self._settings_lock)
            else:
                await locks.enter_async_context(self._settings_lock)
            if not getattr(self.owner, "data_error", ""):
                self._chat()
            PanelController._check_restore(self, endpoint, data.get("action"))
            if not secrets.compare_digest(data["session"], self._session):
                raise PanelError("插件已重载，请刷新页面再操作。", "conflict")
            if background:
                # create_task 捕获当前上下文。立刻重置，避免后续请求复用身份或过期线路。
                token = worker_inputs.set(self._snapshot(action))
                try:
                    job = asyncio.create_task(asyncio.to_thread(fn, self, data))
                finally:
                    worker_inputs.reset(token)
            else:
                job = asyncio.create_task(fn(self, data))
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                while not job.done():
                    try:
                        await asyncio.shield(job)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not job.cancelled():
                    job.exception()
                raise

    async def _native_search(self, data):
        from ..core import web_native
        write = data["action"] in ("native_search_set", "native_search_demand")
        keys = {"action", "session"}
        if write:
            keys.update(("confirm", "enabled"))
        if set(data) != keys or (write and (data["confirm"] is not True or type(data["enabled"]) is not bool)):
            raise PanelError("官方联网请求参数无效。")
        if write:
            if not self._writable():
                raise PanelError("当前只读，无法修改官方联网。", "unavailable")
            if data["action"] == "native_search_demand":
                await web_native.set_demand(self.brain, data["enabled"])
            else:
                await web_native.switch(self.brain, data["enabled"])
        return await web_native.panel_status(self.brain)

    async def _result(self, endpoint, data):
        if (endpoint == "config" and getattr(self.owner, "data_error", "")
                and isinstance(data.get("action"), str) and data["action"].startswith("vault_")):
            session = data.get("session")
            if (self._closed or not isinstance(session, str) or not session.isascii()
                    or not secrets.compare_digest(session, self._session)):
                raise PanelError("插件已重载，请刷新页面再操作。", "conflict")
            from .vault import handle
            return await self._serial(endpoint, data, handle, background=False)
        if endpoint != "overview" and getattr(self.owner, "settings_error", ""):
            raise PanelError(self.owner.settings_error, "unavailable")
        if endpoint == "overview":
            result = await self._overview()
            result["change_pwd_hint"] = await _change_pwd_hint()
            if result.get("available"):
                from .presets import summary
                result["preset"] = summary(self.brain)
                if limit := _rate_limit(self.context, self.brain):
                    result["rate_limit"] = limit
                if getattr(self.owner, "vault_queued", False):
                    from .vault import hold
                    result["vault_hold"] = await asyncio.to_thread(hold, self)
                scope_obj = getattr(self.owner, "connection_scope", None)
                active_ep = getattr(scope_obj, "active", None)
                qq_obj = getattr(self.brain, "qq", None)
                qq_bind = getattr(qq_obj, "_binding", None)
                if active_ep is not None and getattr(active_ep, "account", ""):
                    bot_qq = str(active_ep.account)
                elif isinstance(qq_obj, (str, int)):
                    bot_qq = str(qq_obj)
                elif isinstance(qq_bind, tuple) and len(qq_bind) >= 3 and qq_bind[2]:
                    bot_qq = str(qq_bind[2])
                else:
                    bot_qq = ""
                result["bot_qq"] = bot_qq
                automation = getattr(self.brain, "automation", None)
                if automation:
                    result["automation"] = automation.badge()
                finance = getattr(self.brain, "finance", None)
                if finance is not None:
                    if callable(getattr(finance, "today_brief", None)):
                        result["today_finance"] = await finance.today_brief()
                    if getattr(finance, "warning", ""):
                        result["finance_warning"] = finance.warning
                from .laboratory import _over_budget
                if await _over_budget(self.brain):
                    result["finance_warning"] = "今天的预算用完了，主动插话、识图、搜索和语音先停，@ ⟨她⟩照常回。" + result.get("finance_warning", "")
                studio = getattr(self.owner.modules.get("paint"), "studio", None)
                if studio is not None:
                    notice = studio.home_alert()
                    if notice:
                        result["paint_alert"] = notice
                scope = getattr(self.owner, "connection_scope", None)
                if scope is not None:
                    result["connection"] = scope.report(self.brain.qq)
            return result
        brain = self._chat()
        if endpoint == "recent":
            return await self.traces.recent(brain, data)
        if endpoint == "diagnostics":
            details = await brain.model_diagnostics()
            return {"lines": [redact(s)[:512] for s in details.splitlines() if s.strip()],
                    "paused": len(brain.llm._paused)}
        if endpoint == "memories":
            return await memories(brain, data)
        if endpoint in ("change", "module", "config", "roster", "memory", "cache", "analytics"):
            session = data.get("session")
            if not isinstance(session, str) or not session.isascii() or not secrets.compare_digest(session, self._session):
                raise PanelError("插件已重载，请刷新页面再操作。", "conflict")
            PanelController._check_restore(self, endpoint, data.get("action"))
            if endpoint == "cache":
                if set(data) != {"session"}:
                    raise PanelError("缓存请求参数无效。")
                cache = self.owner.modules.get("cache")
                if cache is None:
                    return dict(available=False, enabled=False, native=False,
                                notice=self.owner._notices.get("cache") or "缓存模块已停用。")
                return dict(available=True, promptSorted=brain.prompt_sorted, **cache.snapshot())
            if endpoint == "analytics":
                from .analytics import analytics
                report = await analytics(brain, data)
                from .laboratory import ledger
                try:
                    report["laboratory"] = ledger(brain)
                except PanelError:
                    report["laboratory"] = None
                return report
            if endpoint == "module":
                return await self._serial(endpoint, data, type(self)._set_module)
            if endpoint == "config":
                action = data.get("action")
                if isinstance(action, str):
                    if action in ("performance_get", "performance_detail"):
                        from .performance import performance
                        return await performance(self, data)
                    if action in ("native_search_get", "native_search_set", "native_search_demand"):
                        return await self._serial(endpoint, data, type(self)._native_search, background=False)
                    if action in ("web_cache_get", "web_cache_clear"):
                        clear = action == "web_cache_clear"
                        keys = {"action", "session", "confirm"} if clear else {"action", "session"}
                        if set(data) != keys or (clear and data["confirm"] is not True):
                            raise PanelError("搜索缓存请求参数无效。")
                        if clear:
                            if not self._writable():
                                raise PanelError("当前只读，无法清空搜索缓存。", "unavailable")
                            brain.web_cache.clear()
                        return brain.web_cache.stats()
                    if action.startswith(("dispatch_", "finance_", "arena_", "cacheplus_", "care_", "vault_", "automation_", "flow_")):
                        try:
                            if action.startswith("vault_"):
                                from .vault import handle
                                return await self._serial(endpoint, data, handle, background=False)
                            if action.startswith("care_"):
                                from .care import handle
                                return await handle(self, data)
                            if action.startswith("flow_"):
                                return await brain.automation.flow_handle(self, data)
                            if action.startswith("automation_"):
                                return await brain.automation.handle(self, data)
                            if action.startswith("arena_"):
                                from .arena import handle
                                return await handle(self, data)
                            service = {"dispatch": getattr(brain, "router", None),
                                       "finance": getattr(brain, "finance", None),
                                       "cacheplus": self.owner.modules.get("cache")}[action.split("_")[0]]
                            if service is None:
                                raise PanelError("对应模块未运行，请在「运行状态」核对开关和重载提示。", "unavailable")
                            if action.startswith("dispatch_"):
                                # 选路扣轮也在事件循环上同步完成。这里不能把路由器交给工作线程。
                                return await self._serial(endpoint, data, service.handle, background=False)
                            return await service.handle(self, data)
                        except ValueError as exc:
                            raise PanelError(redact(str(exc))[:256]) from None
                        except OSError:
                            raise PanelError("数据无法保存，请检查数据目录。", "unavailable") from None
                    if action.startswith(("journey_","living_")):
                        try:
                            # 手动刷新在库内先预扣额度，网络等待期间允许另一管理员关闭授权。
                            service = self.owner.journey260
                            if action=="journey_set" and data.get("section") == "reading" and data.get("op") == "refresh":
                                return await service.handle(self, data)
                            result = await self._serial(endpoint, data, service.handle, background=False)
                            if isinstance(bonds := result.get("bonds"), dict):
                                rows = bonds.get("items") or []
                                bonds.update(await nicknames(self, [r["uid"] for r in rows],
                                                             [r["sid"][2:] for r in rows if r["sid"].startswith("g:")]))
                            return result
                        except ValueError as exc:
                            raise PanelError(redact(str(exc))[:256]) from None
                        except OSError:
                            raise PanelError("成长数据暂时不可用，请核对存储空间。", "unavailable") from None
                    if action.startswith("voice_"):
                        lab = getattr(brain, "voice_lab", None)
                        if not lab:
                            raise PanelError("语音实验室未就绪，请核对聊天模块。")
                        if action == "voice_save":
                            return await self._serial(endpoint, data, lab.handle, background=False)
                        return await lab.handle(self, data)
                    if action.startswith("social_"):
                        try:
                            return await self._serial(endpoint, data, self.owner.social250.handle, background=False)
                        except ValueError as exc:
                            raise PanelError(redact(str(exc))[:256]) from None
                        except OSError:
                            raise PanelError("娱乐数据读写失败，请检查可用空间和目录权限。", "unavailable") from None
                    if action.startswith(("music_", "fun_", "zone_")):
                        try:
                            if action.startswith("zone_"):
                                from .qstudio import handle
                                return await handle(self, data)
                            if action.startswith("fun_"):
                                from .fun import handle
                                return await handle(self, data)
                            player = getattr(self.owner.modules.get("fun"), "music", None)
                            if player is None:
                                notice = "点歌未加载，请开启娱乐模块并重载，或检查音乐配置。"
                                if action=="music_get":
                                    return dict(available=False,message=notice)
                                raise PanelError(notice, "unavailable")
                            return await player.panel(data)
                        except ValueError as exc:
                            raise PanelError(redact(str(exc))[:256]) from None
                        except OSError:
                            raise PanelError("无法读写数据，请检查目录和可用空间。","unavailable") from None
                    if action.startswith("art_"):
                        paint = self.owner.modules.get("paint")
                        studio = getattr(paint, "studio", None)
                        if not studio:
                            notice = "画图模块未启用，请在设置中开启并重载白饭。"
                            if action == "art_get":
                                return dict(available=False, message=notice)
                            raise PanelError(notice, "unavailable")
                        args = {k: v for k, v in data.items() if k not in ("action", "session")}
                        try:
                            return await studio.handle(action[4:], args, self)
                        except ValueError as exc:
                            raise PanelError(redact(str(exc))[:256]) from None
                        except OSError:
                            raise PanelError("无法读写画图数据，请检查文件权限和磁盘空间。", "unavailable") from None
                    if action == "connection_select":
                        if (set(data) != {"action", "key", "confirm", "session"} or data["confirm"] is not True
                                or self.owner._stopping or self._closed):
                            raise PanelError("请先确认目标连接与数据归属。")
                        try:
                            self.owner.connection_scope.select(data["key"])
                        except ValueError:
                            raise PanelError("连接已变动或选择已过期，请刷新后再试。", "conflict") from None
                        except OSError:
                            raise PanelError("不能写入连接档案，请检查存储空间和权限。", "unavailable") from None
                        return {"message": "已保存连接选择。请停止旧连接并重载白饭。"}
                    if action.startswith("scope_"):
                        from .scopes import handle
                        return await self._serial(endpoint, data, handle)
                    if action.startswith("tune_"):
                        from .tune import handle
                        return await self._serial(endpoint, data, handle)
                    if action.startswith("carry_"):
                        from .carry import handle
                        return await self._serial(endpoint, data, handle)
                    if action.startswith("tells_"):
                        from .tells import handle
                        return await self._serial(endpoint, data, handle)
                    if action.startswith("judge_"):
                        from .judge import handle
                        return await self._serial(endpoint, data, handle)
                    if action == "pulse_get":
                        from .pulse import snapshot
                        return await snapshot(self, data)
                    if action.startswith("persona_"):
                        from .personas import personas
                        return await self._serial(endpoint, data, personas)
                    if action.startswith("lab_"):
                        from .laboratory import laboratory
                        return await laboratory(self, data)
                    if action.startswith("debug_"):
                        from .debug import debug_action
                        return await debug_action(self, data)
                    if action.startswith("behavior_") and action not in ("behavior_quick", "behavior_quick_undo", "behavior_lock"):
                        from .autonomy import WRITES, read
                        if action in WRITES:
                            return await self._serial(endpoint, data, read, background=False)
                        return await read(self, data)
                if isinstance(data.get("action"), str) and data["action"].startswith("gallery_"):
                    from .gallery import gallery
                    if action == "gallery_layout":
                        async def layout(panel, payload):
                            return await gallery(panel.brain, payload)
                        return await self._serial(endpoint, data, layout, background=False)
                    return await gallery(brain, data)
                from .configuration import configuration
                result = await self._serial(endpoint, data, configuration)
                if action == "get":
                    from .personas import summary
                    if active := summary(brain):
                        result["workshop"] = active
                return result
            if endpoint == "roster":
                from .roster import roster
                return roster(self, data)
            if endpoint == "memory":
                action = data.get("action")
                if isinstance(action, str) and action.startswith("life_"):
                    from .life import life_center
                    return await life_center(brain, data, chat_active=bool(getattr(self.owner, "chat_active", True)), route_ready=not (
                        getattr(self.owner, "_blocked", False) or self.owner._stopping
                        or getattr(self.owner, "modules", {}).get("route") is None))
                if isinstance(action, str) and (action in ("probe", "atlas_probe", "atlas_view") or action.startswith(("probe_", "learn_"))):
                    if (getattr(self.owner, "_blocked", False) or self.owner._stopping
                            or getattr(self.owner, "modules", {}).get("route") is None):
                        raise PanelError("分流或名单暂不可用，请检查后再试。", "unavailable")
                    if action.startswith("learn_"):
                        from .learning import learning
                        return await learning(brain, data)
                from .memories import memory_plus
                return await memory_plus(brain, data, actor=request.username if action in ("forget_preview", "batch") and data.get("operation") == "forget" else "")
            return await change(brain, data)
        raise PanelError("未知请求。")

    async def _dispatch(self, endpoint):
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        try:
            user = request.username
            admin = self.context.get_config().get("dashboard", {}).get("username")
            if (DEMO_MODE or not isinstance(user, str) or not user.strip() or user.startswith(API_KEY_USERNAME_PREFIX)
                    or user != admin or request.plugin_name != ROOT
                    or request.headers.get("sec-fetch-site", "").lower() not in ("", "same-origin", "none")):
                return json_response({"status": "error", "message": "仅限当前后台管理员。"},
                                     status_code=403, headers=headers)
            if self._closed:
                raise PanelError("面板已停用。", "offline")
            if (request.content_type or "").split(";")[0].strip().lower() != "application/json":
                raise PanelError("请从白饭控制台发起请求。")
            limit = 12*1024*1024 if endpoint == "config" else 131072 if endpoint == "memory" else 8192
            size, data = await _body(limit)
            if not isinstance(data, dict):
                raise PanelError("请求格式无效。")
            action = data.get("action")
            extended = isinstance(action,str) and (
                (endpoint == "config" and (action.startswith("gallery_") or action in ("art_ref_save","social_sticker_create","fun_save","vault_chunk_upload","vault_upload_start"))) or
                (endpoint == "memory" and action.startswith(("life_", "learn_"))))
            if ((action == "vault_chunk_upload" and size > 2*1024*1024)
                    or (action == "vault_upload_start" and size > 3*1024*1024)):
                raise PanelError("备份分块过大。")
            if not extended and size > (131072 if endpoint == "config" else 8192):
                raise PanelError("请求内容过长。")
            payload = {"ok": True, **await self._result(endpoint, data)}
            if isinstance(action, str) and action in (
                "vault_export", "vault_restore", "vault_delete", "debug_start", "debug_stop",
                "forget", "batch", "connection_select"
            ):
                logger.info("[白饭] 后台管理员完成操作 %s/%s", endpoint, action)
        except PanelError as exc:
            payload = dict(ok=False, code=exc.code, message=str(exc))
        except ModuleNotFoundError as exc:
            missing = (exc.name or "").split(".")[0]
            label = {"PIL": "Pillow", "cryptography": "cryptography", "psutil": "psutil",
                     "aiohttp": "aiohttp", "yarl": "yarl"}.get(missing)
            payload = dict(ok=False, code="unavailable", message=(
                f"当前功能需要安装 {label}，请核对运行环境并重载。" if label else "当前功能缺少依赖，请核对安装包和运行环境。"))
        except Exception as exc:
            logger.warning("白饭控制台 %s 操作失败，类型 %s", endpoint, type(exc).__name__)
            payload = dict(ok=False, code="unavailable", message="暂时无法读取白饭数据，请核对插件状态后刷新。")
        return json_response({"status": "ok", "data": payload}, headers=headers)

    async def api_overview(self):
        return await self._dispatch("overview")

    async def api_memories(self):
        return await self._dispatch("memories")

    async def api_change(self):
        return await self._dispatch("change")

    async def api_recent(self):
        return await self._dispatch("recent")

    async def api_diagnostics(self):
        return await self._dispatch("diagnostics")

    async def api_module(self):
        return await self._dispatch("module")

    async def api_config(self):
        return await self._dispatch("config")

    async def api_roster(self):
        return await self._dispatch("roster")

    async def api_memory(self):
        return await self._dispatch("memory")

    async def api_cache(self):
        return await self._dispatch("cache")

    async def api_analytics(self):
        return await self._dispatch("analytics")
