"""统一的模型出口：插件自己发起的所有模型调用都从这里走，顺手记账。"""

from __future__ import annotations

import inspect
import asyncio
import re
import time
from contextvars import ContextVar
from datetime import datetime
from functools import wraps

from astrbot.api import logger

from . import myself
from .cache_scope import cache_call
from .finance_budget import OPTIONAL_TASKS
from .markers import TELL_RE
from .thinking import directive as _think, scope as _think_scope
from .util import model_body
from .usage import budget_usage, parse_usage, reported, safe_id as _safe_id


def extract_usage(resp) -> tuple[int, int, int, str]:
    """旧日预算接口要求整数。未分出命中量时，按总输入保守计费。

    仅在写入旧账本时兼容整数列。面板和缓存报告直接读 parse_usage，
    不把账本中的占位零当作服务商上报的真实命中量。
    """
    return budget_usage(resp)


class ModelFailure(str):
    def __new__(cls, kind: str, provider_id: str, model: str, auth: bool):
        result = super().__new__(cls, "")
        result.error_kind = kind
        result.provider_id = provider_id
        result.model = model
        result.auth_error = auth
        return result


class MissingProvider(Exception):
    pass


# 服务商的内容审核拒绝（如 DeepSeek 的 Content Exists Risk）。换一天重发同样的内容还是会被拒。
_REFUSED = re.compile(r"(?i)content.{0,20}risk|content[_ ]filter|content[_ ]policy|inspection|"
                      r"moderation|sensitive|safety|敏感|违规|审核")


def _classify(exc: Exception, *, image=False) -> tuple[str, bool]:
    """保留分类，不记录错误正文、请求地址、响应体或密钥。"""
    cause = exc
    for _ in range(5):
        code = (getattr(cause, "status_code", None) or getattr(cause, "status", None)
                or getattr(getattr(cause, "response", None), "status_code", None))
        name = type(cause).__name__
        message = str(cause)
        if name in ("MissingProvider", "ProviderNotFoundError", "ChatProviderNotFoundError") or re.search(
            r"(?i)provider.{0,100}not found|未找到.{0,10}提供商|找不到.{0,10}提供商", message
        ):
            return "提供商不存在", True
        from ..modules.route.dispatch_rules import _explicit_status, broke
        code = _explicit_status(message, code)
        if code in (400, 401, 403) and broke(message):
            return f"余额不足 {code}", False
        if str(code) in ("401", "403"):
            return f"鉴权失败 {code}", True
        if name in ("AuthenticationError", "PermissionDeniedError", "UnauthorizedError", "ForbiddenError"):
            return "鉴权失败", True
        if str(code) == "402":
            return "余额不足 402", False
        if str(code) == "429":
            return "请求限流 429", False
        if code is None and re.search(r"(?i)\brate limit", message):  # Gemini 的钥匙都被限流后，宿主只留下这半句
            return "请求限流", False
        # 529 是 Anthropic 的过载状态码（SDK 的 OverloadedError），与 503 同属临时故障。
        if (str(code) in ("500", "502", "503", "504", "520", "521", "522", "523", "524", "529") or name == "OverloadedError"
                or isinstance(cause, ConnectionError)):
            return "临时故障", False
        if str(code) == "408" or isinstance(cause, TimeoutError):
            return "请求超时", False
        if (str(code) == "400" or name == "BadRequestError") and _REFUSED.search(message):
            return "内容被拒", False
        if image and str(code) == "400":
            return "请求无效", False
        if code is not None:
            # 结构化拒绝优先于历史异常链中的暂时故障。
            return name, False
        cause = cause.__cause__ or cause.__context__
        if cause is None:
            break
    return type(exc).__name__, False


def _describe(provider, pid: str) -> tuple[str, str, int]:
    """仅读取 AstrBot 本地元数据。配置指纹只用于本进程检查热更新。"""
    conf = getattr(provider, "provider_config", None) or {}
    model = ""
    if provider is not None:
        try:
            model = provider.get_model()
        except Exception:
            pass
        if not pid or not model:
            try:
                meta = provider.meta()
                pid = pid or meta.id
                model = model or meta.model
            except Exception:
                pass
    pid = str(pid or conf.get("id") or "")
    model = str(model or conf.get("model") or "")
    # 不保留配置或密钥。切换模型、重建提供商或改密钥，下一次正常任务即可重试。
    revision = hash((id(provider) if pid else 0, model, repr(conf.get("key")), repr(conf.get("api_key"))))
    return pid, model, revision


async def _thought(level, coro):
    """思考档位挂在 ContextVar 上，宿主的 llm_generate 和 text_chat 都在同一个任务里拼请求体。"""
    with _think_scope(_think(level)):
        return await coro


def _daily_slot(call):
    """有限次的可选任务在首次等待前占位，取消、被拦截或完成后都释放。"""
    @wraps(call)
    async def guarded(self, source, *args, **kwargs):
        brain = getattr(self, "brain", None)
        if brain is None or source not in ("决策", "反思") or kwargs.get("optional") is False:
            return await call(self, source, *args, **kwargs)
        from .behavior import task_over
        pending = self._pending.get(source, 0)
        if pending and task_over(brain, source, pending=pending):
            return ModelFailure("预算已暂停可选任务", "", "", False)
        self._pending[source] = pending + 1
        try:
            return await call(self, source, *args, **kwargs)
        finally:
            self._pending[source] -= 1
    return guarded


def _retry_options(provider, generate=None):
    """4.30.x 原生线路把此参数作为总尝试次数。避免向只转发 **kwargs 的兼容站传私有参数。"""
    method = getattr(provider, "text_chat", None)
    try:
        if not method or "request_max_retries" not in inspect.signature(method).parameters:
            return {}
        if generate is not None:
            params = inspect.signature(generate).parameters
            if "request_max_retries" not in params and not any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                return {}
        return {"request_max_retries": 1}
    except (TypeError, ValueError):
        return {}


class LLMGateway:
    TIMEOUT = 120.0
    AUTH_PAUSE = 15 * 60.0
    PROBE_PAUSE = 60.0

    def __init__(self, context, record_usage) -> None:
        """record_usage(source, resp) 是主程序给的记账回调。"""
        self.context = context
        self._record_usage = record_usage
        # 宿主 4.30.4 的 llm_generate 直接调用提供商，不经过聊天事件。
        self.cache_observer = None
        self._paused: dict[str, tuple[int, str, float]] = {}
        self._last: dict[str, tuple[str, str]] = {}
        self._failures: dict[str, tuple[float, str, str, str]] = {}
        self._pending: dict[str, int] = {}
        self._call = ContextVar("bf_aux_route", default=None)

    async def _provider_id(self, umo: str | None, provider_id: str) -> str:
        if provider_id:
            return provider_id
        getter = getattr(self.context, "get_current_chat_provider_id", None)
        if getter and umo:
            return str(await getter(umo=umo) or "")
        return ""

    async def _resolve(self, umo, provider_id):
        """请求与诊断走同一条选路。没有会话时读全局默认提供商。"""
        pid = await self._provider_id(umo, provider_id)
        provider = None
        missing = False
        if pid:
            registry = getattr(getattr(self.context, "provider_manager", None), "inst_map", None)
            lookup = getattr(self.context, "get_provider_by_id", None)
            if isinstance(registry, dict):
                provider = registry.get(pid)
                missing = provider is None
            elif lookup:
                provider = lookup(pid)
                missing = provider is None
        else:
            getter = getattr(self.context, "get_using_provider_async", None)
            if getter:
                provider = await getter(umo=umo)
            elif hasattr(self.context, "get_using_provider"):
                provider = self.context.get_using_provider(umo=umo)
            missing = provider is None
        resolved = _describe(provider, pid)
        if not provider_id and resolved[0] and not missing:
            self._paused.pop("", None)  # 先前无法解析的默认提供商已恢复
        return (*resolved, provider, missing)

    async def is_paused(self, umo, provider_id: str) -> bool:
        """避免定时器反复生成同一份失败报告。修复后允许下个周期重试。"""
        if not self._paused or (provider_id and provider_id not in self._paused):
            return False
        try:
            async with asyncio.timeout(2):
                pid, _, revision, _, _ = await self._resolve(umo, provider_id)
            return bool(self._blocked(pid, revision))
        except Exception as exc:
            return provider_id in self._paused and _classify(exc)[1]

    def _blocked(self, pid, revision, *, claim=False):
        state = self._paused.get(pid)
        if not state:
            return ""
        if state[0] != revision:
            self._paused.pop(pid, None)
        elif time.monotonic() < state[2]:
            return state[1]
        elif claim:
            # 只让冷却后的第一个真实任务尝试；诊断页、定时器不会消费这个机会。
            self._paused[pid] = (revision, state[1], time.monotonic() + self.TIMEOUT + 5)
        return ""

    def note_failure(self, source: str, reason: str) -> None:
        """reason 为调用方给出的固定分类，不能传入模型输出或异常正文。"""
        current = self._call.get()
        pid, model = current[1:] if current and current[0] == source else self._last.get(source, ("", ""))
        self._failures[source] = (time.time(), reason, pid, model)

    def _failed(self, source, reason, pid, model, revision, auth):
        if auth:
            # 缺少默认提供商时，选路本身就会抛出异常。重复检查不刷新首次失败时间。
            blocked = self._blocked(pid, revision)
            if blocked:
                return ModelFailure(blocked, _safe_id(pid), _safe_id(model), True)
            self._paused[pid] = (revision, reason, time.monotonic() + self.AUTH_PAUSE)
        ident = _safe_id(pid)
        model = _safe_id(model)
        self._call.set((source, ident, model))
        self.note_failure(source, reason)
        logger.warning(
            f"[白饭] {'判断' if source == '决策' else source} 提供商 {ident or '默认'}，模型 {model or '未知'}，{reason}"
            + ("。后台请求已暂停，修改配置或 15 分钟后由新任务重试。" if auth else "")
        )
        return ModelFailure(reason, ident, model, auth)

    @_daily_slot
    async def chat(
        self,
        source: str,
        prompt: str,
        system_prompt: str = "",
        umo: str | None = None,
        provider_id: str = "",
        image_paths: list[str] | None = None,
        *,
        user: str = "",
        optional: bool | None = None,
        authorize=None,
        direct: bool = False,
        timeout: float | None = None,
        thinking: str | None = None,
    ) -> str:
        """仅重试无工具、无投递的独立请求。鉴权、空回答和结果解析错误不换线。

        timeout 为单次线路的超时秒数，不传时沿用 120 秒（direct 为 40 秒）。thinking 为思考档位
        （最低、低、中、高），只在这次请求里生效，认不出的型号不传；不传或「不指定」时请求体不变。"""
        from .behavior import task_over
        from .automation_hooks import current, workflow_ready
        from .metering import elapsed, local_sender, record, settle_model, split_scope, turn_id, workflow_request
        user = user or local_sender.get()
        brain = getattr(self, "brain", None)
        plan, reply = None, turn_id()
        if thinking is None and source in OPTIONAL_TASKS and source not in ('决策','反思'):
            thinking = "最低"
        gid, uid = split_scope(umo)

        async def budget_paused(*, fallback=False):
            if not optional or brain is None:
                return False
            daily = getattr(brain, "over_daily_budget", None)
            if daily is not None and await daily():
                return True
            if brain.finance.decide(source, optional=True, group=gid, user=user or uid)["blocked"]:
                return True
            # 此轮自己的占位在第一次失败后已经写入流水。换线时还要给别的在途任务留名额。
            concurrent = max(0, self._pending.get(source, 0) - 1) if fallback else 0
            return task_over(brain, source, pending=concurrent) if concurrent else task_over(brain, source)

        if brain is not None:
            if optional is None:
                optional = source in OPTIONAL_TASKS
            if await budget_paused():
                return ModelFailure("预算已暂停可选任务", "", "", False)
            plan = brain.router.plan(source, group=gid, user=user or uid, umo=umo, default=provider_id,
                                     image=bool(image_paths))
            if plan.get("blocked"):
                return ModelFailure("任务线路不可用", "", "", False)
            provider_id = plan.get("provider") or provider_id
        prompt, system_prompt = myself.say(prompt), myself.say(system_prompt or "")
        prompt += myself.gender_note(system_prompt + prompt, source)
        alternate = plan.get("fallback") if plan else None
        previous_pid = None
        for index, selected in enumerate([provider_id] + ([alternate] if alternate else [])):
            pid, model, revision = selected, "", 0
            resp, error, auth, attempted = None, "", False, False
            probe = None
            cancelled = None
            verified = False
            start = time.monotonic()
            try:
                async with asyncio.timeout(timeout or (min(40, self.TIMEOUT) if direct else self.TIMEOUT)):
                    pid, model, revision, provider, missing = await self._resolve(umo, selected)
                    if index and previous_pid == pid:
                        # 会话默认线路在解析前可能没有 ID，同一提供商不能再当自己的备用。
                        return failed
                    previous_pid = pid
                    blocked = self._blocked(pid, revision)
                    if blocked:
                        return ModelFailure(blocked, _safe_id(pid), _safe_id(model), True)
                    if missing:
                        raise MissingProvider()
                    self._last[source] = (_safe_id(pid), _safe_id(model))
                    generate = getattr(self.context, "llm_generate", None)
                    if authorize is not None and not await authorize():
                        return ModelFailure("任务授权已变更", _safe_id(pid), "", False)
                    if workflow_request(brain, source) and not await workflow_ready(brain):
                        return ModelFailure("任务授权已变更", _safe_id(pid), "", False)
                    # 解析线路、授权和先前请求期间都可能暂停，包含备用在内逐次核对。
                    # 首次失败可能已产生用量，不能让备用调用越过刚到达的上限。
                    if await budget_paused(fallback=bool(index)):
                        return ModelFailure("预算已暂停可选任务", "", "", False)
                    if not current(brain):
                        return ModelFailure("自动化任务已暂停", _safe_id(pid), "", False)
                    blocked = self._blocked(pid, revision, claim=True)
                    if blocked:
                        return ModelFailure(blocked, _safe_id(pid), _safe_id(model), True)
                    probe = self._paused.get(pid)
                    start = time.monotonic()
                    if generate and pid and (not direct or image_paths):
                        kwargs = _retry_options(provider, generate)
                        if image_paths:
                            kwargs["image_urls"] = list(image_paths)
                        attempted = True
                        resp = await cache_call(self, _thought(thinking, generate(
                            chat_provider_id=pid, prompt=prompt, system_prompt=system_prompt or None, **kwargs)))
                    elif provider is not None and not image_paths:
                        args = dict(contexts=[], session_id=None, func_tool=None, request_max_retries=1) if direct else _retry_options(provider)
                        attempted = True
                        resp = await cache_call(self, _thought(thinking, provider.text_chat(
                            prompt=prompt, system_prompt=system_prompt or None, **args)))
                    elif image_paths:
                        return ModelFailure("未找到可用的识图线路",_safe_id(pid),"",False)
                    else:
                        raise MissingProvider()
                    text = str(getattr(resp, "completion_text", "") or "").strip()
                    if getattr(resp, "role", None) == "err":
                        from ..modules.route.dispatch_rules import _explicit_status, classify
                        error = classify(text) or "调用失败"
                        if image_paths and _explicit_status(text) == 400:
                            error = "请求无效"
                        auth = error == "鉴权失败"
                    elif not (text := TELL_RE.sub("", model_body(text))):
                        error = "响应为空"
                    else:
                        verified = True
            except asyncio.CancelledError as exc:
                if not attempted:
                    raise
                # 已进入模型调用，是否产生费用未知。只写一次调用和未上报标记，不触发备用。
                cancelled = exc
                error = "请求取消"
            except Exception as exc:
                error, auth = _classify(exc, image=bool(image_paths))
                if attempted and resp is None and reported(exc):
                    # 不保存异常正文。仅提取适配器异常直接附带的结构化用量。
                    resp = exc
            finally:
                if probe is not None and self._paused.get(pid) is probe:
                    # 已确认成功才解除暂停。明确鉴权失败由下方 _failed
                    # 重新登记完整冷却。超时、取消和不确定回包只短暂停留。
                    if verified or auth:
                        self._paused.pop(pid, None)
                    else:
                        self._paused[pid] = (revision, "鉴权复核未完成", time.monotonic() + self.PROBE_PAUSE)
            # 先登记鉴权失败，再异步记账；避免另一任务在写盘期间抢到同一线路。
            failed = self._failed(source, error, pid, model, revision, auth) if error else None
            duration = elapsed(start)
            if attempted:
                monthly = record(
                    brain, source, pid, resp, plan=plan, user=user, umo=umo, duration=duration,
                    reply=reply, error=error, configured_model=model, switched="备用接管" if index else "",
                ) if brain is not None else None
                await settle_model(brain, source, resp, monthly, callback=self._record_usage)
            if cancelled is not None:
                raise cancelled
            if error:
                if (not index and alternate and attempted and not auth and not workflow_request(brain, source)
                        and (error == "内容被拒" or brain.router.retryable(error))
                        and not getattr(resp, "tools_call_name", None)):
                    continue
                return failed

            stats = parse_usage(resp)
            if self.cache_observer is not None:
                try:
                    timing = {"elapsed_ms": duration} if brain is not None else {}
                    self.cache_observer(source, _safe_id(pid), _safe_id(model), stats, **timing)
                except Exception as exc:
                    logger.debug("[白饭] 后台用量观察已跳过。类型 %s", type(exc).__name__)
            model = stats["model"] or model
            self._last[source] = (_safe_id(pid), _safe_id(model))
            self._call.set((source, *self._last[source]))
            return text
        return ModelFailure("线路不可用", "", "", False)

    async def describe_tasks(self, tasks, zone) -> list[str]:
        """只查本地提供商及最近请求，不主动调用模型。"""
        lines = []
        for source, label, pid, umo, via in tasks:
            model = ""
            try:
                async with asyncio.timeout(2):
                    pid, model, revision, _, missing = await self._resolve(umo, pid)
                current = f"{_safe_id(pid) or '默认'} / {_safe_id(model) or '模型未知'}"
                if missing:
                    current = f"{_safe_id(pid) or '默认'} / 提供商不存在，后台暂停"
                elif self._blocked(pid, revision):
                    current += "（后台已暂停，请核对配置，冷却后自动重试）"
            except Exception as exc:
                reason, auth = _classify(exc)
                current = f"{_safe_id(pid) or '默认'} / {reason}" + ("，后台暂停" if auth else "")
            line = f"{label}（{via}）：{current}"
            if source in self._last:
                previous, name = self._last[source]
                if (previous, name) != (_safe_id(pid), _safe_id(model)):
                    line += f"。上次 {previous or '默认'} / {name or '模型未知'}"
            if source in self._failures:
                stamp, cause, failed_pid, failed_model = self._failures[source]
                when = datetime.fromtimestamp(stamp, zone).strftime("%m-%d %H:%M:%S")
                line += f"。上次失败 {when} {cause}（{failed_pid or '默认'} / {failed_model or '模型未知'}）"
            else:
                line += "。尚无失败记录"
            lines.append(line)
        for paused_id, (_, reason, until) in self._paused.items():
            if time.monotonic() >= until:
                continue
            lines.append(f"暂停中的提供商 {_safe_id(paused_id) or '默认'}（{reason}），请核对配置，冷却后自动重试。")
        return lines

    async def persona_prompt(self, umo: str | None) -> str:
        """取当前会话的人设提示词，写签名这类场合要用机器人自己的口吻。"""
        mgr = getattr(self.context, "persona_manager", None)
        getter = getattr(mgr, "get_default_persona_v3", None)
        if not getter:
            return ""
        async def read(where):
            persona = getter(where)
            if inspect.isawaitable(persona):
                persona = await persona
            return str((persona.get("prompt", "") if isinstance(persona, dict) else getattr(persona, "prompt", "")) or "")
        try:
            text = await read(umo)
            if umo:
                try:
                    myself.meet(await read(None))
                except Exception:
                    pass  # 只影响控制台里的称呼，不连累这一趟
            else:
                myself.meet(text)
            myself.speak_as(text if umo else None)
            brain = getattr(self, "brain", None)
            if brain is not None and text.strip() and myself.judging() and myself.told(text) is None:
                brain.spawn(brain.read_persona(text))  # 头一回见到这份人设：让模型读一遍，读完之前先按规则
            return text
        except Exception as e:
            logger.debug(f"[白饭] 取人设失败：{type(e).__name__}")
            return ""
