"""4.30.4 主对话的一轮选路和观测。不替换提供商、全局函数或持久化会话。"""

from __future__ import annotations

import json
import time
import weakref
from contextlib import aclosing

from astrbot.api import logger

from . import cache_ttl, mend, recall, retreat, tells, thinking, tokens, web_native, why
from .cache_scope import cache_scope
from .chat import budget as budgeting, carry
from .usage import reported, safe_id
from .metering import ROUND, elapsed, record, settle_model, turn_id
from ..modules.route.dispatch_rules import MUTED, classify


def _extract_status(exc):
    for val in (
        getattr(exc, "status_code", None),
        getattr(exc, "status", None),
        getattr(getattr(exc, "response", None), "status_code", None),
    ):
        if isinstance(val, int) and 100 <= val <= 599:
            return val
        if isinstance(val, str) and val.strip().isdigit():
            n = int(val.strip())
            if 100 <= n <= 599:
                return n
    return None


def _just_sticker(brain, event) -> bool:
    """图全是表情包，话里也没问这个表情。"""
    from .chat.pictures import asking_picture, spoken
    try:
        images, text = brain.parse_event(event).images, spoken(event)
        for nick in brain.bot_names():
            if text.startswith(nick):
                text = text[len(nick):].lstrip(" ，,：:")
                break
        return bool(images) and all(row[2] for row in images) and not (text and asking_picture(text))
    except Exception:
        return False


def _refused(owner, event, code) -> None:
    """选路时拦下的。没叫她的群聊本来也未必回，不记，免得把别的记录挤掉。"""
    if event.is_at_or_wake_command or not event.get_group_id():
        owner.brain._note_diag(event, "没有可用线路", code=code)


def select(owner, module, event):
    """名单已放行。在 AstrBot 构建本轮请求前选择，实际请求前才扣临时轮次。
    会话许可里一条能用的线路都没有时返回 True，由调用方说一声。"""
    external = event.get_extra("selected_provider")
    if event.get_extra(ROUND):
        return
    group = str(event.get_group_id() or "")
    user = str(event.get_sender_id() or "")
    umo = getattr(event, "unified_msg_origin", "")
    parts = getattr(getattr(event, "message_obj", None), "message", ()) or ()
    picture = any(type(part).__name__ in ("Image", "ImageComponent") for part in parts)
    plan = owner.brain.router.plan(
        "chat",
        scope=module.kind_of(event),
        group=group,
        user=user,
        text=getattr(event, "message_str", ""),
        image=picture,
        umo=umo,
    )
    if picture and "主线路缺少图片或工具能力" in plan["steps"] and _just_sticker(owner.brain, event):
        # 只是带了个表情：看不看得见都能接话，不为它换到备用。
        picture = False
        plan = owner.brain.router.plan(
            "chat", scope=module.kind_of(event), group=group, user=user,
            text=getattr(event, "message_str", ""), image=False, umo=umo,
        )
    if external:
        if plan.get("allowed") is not None and external not in plan["allowed"]:
            _refused(owner, event, "line")
            owner._deny(event)
            return
        plan.update(
            provider=external,
            configured=external,
            temporary="",
            fallback="",
            reason="其他插件已选",
        )
    if plan["blocked"]:
        muted = owner.brain.router.enabled and plan["reason"] in MUTED
        if muted and owner._admin_command(event):
            event.should_call_llm(True)  # 命令不用模型，主人得能在这里看状态、改设置
            return
        _refused(owner, event, "line" if muted else "line_broken" if owner.brain.router.error else "line_refused")
        owner._deny(event)
        return muted
    if plan["provider"]:
        event.set_extra("selected_provider", plan["provider"])
    event.set_extra(
        ROUND,
        dict(id=turn_id(), plan=plan, group=group, user=user, umo=umo, image=picture),
    )


def bare_call(brain, event) -> str:
    """只 @ 了她、或只发了唤醒前缀，没有别的内容，而且宿主已经替它发起了请求。返回写进历史的短句，不是就返回空。

    宿主自带的「只 @ 机器人」处理排在所有插件前面，直接拿默认模型应一声，名单、选模型都没经过。"""
    if event.get_extra(ROUND) or event.get_extra("provider_request") is None:
        return ""
    parts = [p for p in getattr(getattr(event, "message_obj", None), "message", None) or ()
             if not (type(p).__name__ == "Plain" and not str(p.text or "").strip())]
    if len(parts) != 1:
        return ""
    part = parts[0]
    if type(part).__name__ == "At" and str(part.qq) == str(event.get_self_id()):
        return "@" + (str(getattr(part, "name", "") or "").strip() or (next(iter(brain.bot_names()), "") if brain else "") or "你")
    if type(part).__name__ == "Plain" and (brain is None or part.text.strip() in brain._wake_prefixes(event)):
        return "（叫了你一声）"
    return ""


def host_greeting(request) -> bool:
    """这份请求是不是宿主那段固定说明。别的插件自己写的提示词不能动。"""
    try:
        from astrbot.builtin_stars.astrbot.i18n import MESSAGES
        return request.prompt in {m.get("empty_mention_prompt") for m in MESSAGES.values()}
    except Exception:
        return False


def _permitted(owner, event, turn):
    """局部权限可以收紧。不能借临时结束清除名单限制，也不能让其他插件改到许可外。"""
    route = owner.modules.get("route")
    if (
        route is None
        or getattr(owner, "_blocked", False)
        or getattr(owner, "_stopping", False)
        or event.is_stopped()
    ):
        return False
    router = owner.brain.router
    plan = turn["plan"]
    group, user = turn["group"], turn["user"]
    if (
        group != str(event.get_group_id() or "")
        or user != str(event.get_sender_id() or "")
        or turn["umo"] != event.unified_msg_origin
        or route.kind_of(event) != plan["scope"]
        or plan["blocked"]
        or (router.error and router.enabled)
    ):
        return False
    if (
        user
        and not route._is_admin(event)
        and not route.allowed("groups" if group else "people", group or user)
    ):
        return False
    ident = "group:" + group if group else "private:" + user
    current = router.state["config"]["allowed"].get(ident) if router.enabled else None
    limits = [ids for ids in (plan.get("allowed"), current) if ids is not None]
    if limits:
        permitted = set.intersection(*(set(ids) for ids in limits))
        if event.get_extra("selected_provider") not in permitted:
            return False
        if plan.get("fallback") and plan["fallback"] not in permitted:
            return False
        for pid in router._host_fallbacks(turn["umo"], strict=True):
            if pid not in permitted and owner.context.get_provider_by_id(pid) is not None:
                return False
    return True


def prepare(owner, event):
    """4.30.4 在 on_llm_request 前已完成选模，必须在 waiting 阶段恢复常规分流。"""
    turn = event.get_extra(ROUND)
    if not turn or "start" in turn:
        return True
    try:
        router = owner.brain.router
        plan = turn["plan"]
        if (
            plan.get("temporary")
            and event.get_extra("selected_provider") == plan["provider"]
        ):
            if not router.reserve(plan, turn["id"], event):
                # 只降回常规规则，不直接放行宿主默认，也不占用另一场临时预设。
                fresh = router.plan(
                    "chat",
                    scope=plan["scope"],
                    group=turn["group"],
                    user=turn["user"],
                    text=getattr(event, "message_str", ""),
                    image=turn["image"],
                    allowed=plan.get("allowed"),
                    umo=turn["umo"],
                    skip_temporary=True,
                )
                if fresh["blocked"]:
                    return False
                fresh["reason"] = "临时分流不可用 · " + fresh["reason"]
                fresh["steps"].insert(0, "临时分流不可用")
                turn["plan"] = plan = fresh
                # 常规选项可能为空，须明确清除先前的临时模型 ID。
                event.set_extra("selected_provider", fresh["provider"] or None)
        if not _permitted(owner, event, turn):
            router.release(plan, turn["id"])
            return False
        if plan.get("fallback") and event.get_extra("selected_provider") == plan["provider"]:
            selected = plan["provider"]
            if not router.prepare_probe(plan, turn["id"], image=turn["image"]):
                return False
            if selected != plan["provider"]:
                event.set_extra("selected_provider", plan["provider"])
                if not _permitted(owner, event, turn):
                    router.release(plan, turn["id"])
                    return False
        return True
    except Exception as exc:
        # 宿主会记录并跳过抛异常的插件钩子。这里应显式拒绝，不能退成无权限的默认请求。
        logger.warning(
            "[白饭] 模型选择核对失败，已拦截本轮。类型 %s", type(exc).__name__
        )
        return False


def start(owner, event):
    turn = event.get_extra(ROUND)
    if not turn or "start" in turn:
        return True
    try:
        router = owner.brain.router
        plan = turn["plan"]
        if not _permitted(owner, event, turn):
            router.release(plan, turn["id"])
            return False
        if (event.get_extra("selected_provider") or "") != plan.get("provider", ""):
            # 其他插件在选路之后指定了模型，不把它的请求计入本次限时额度。
            router.release(plan, turn["id"])
            plan.update(provider="", temporary="", fallback="", reason="其他插件改选")
        if not router.consume(plan, turn["id"]):
            return False
        why.route(event, router, plan)
        turn["start"] = time.monotonic()
        return True
    except Exception as exc:
        logger.warning("[白饭] 轮次结算失败，已拦截本轮。类型 %s", type(exc).__name__)
        return False


def _picture_job(owner, event, turn):
    from collections import deque
    from . import recall
    from .vision_search import Research

    brain = owner.brain
    if not hasattr(brain, "_vision_history"):
        brain._vision_history = deque(maxlen=10)
    if not hasattr(brain, "_vision_memo"):
        brain._vision_memo = {}

    async def allowed():
        if (getattr(owner, "_stopping", False) or brain is not owner.brain or event.is_stopped()
                or not owner._accept_connection(event) or recall.void(brain, event)):
            return "对话已结束或消息已撤回"
        if not await web_native.enabled(brain):
            return "官方联网已关闭"
        if await brain.over_budget(turn["group"], turn["user"]):
            return "已达预算限制"
        return ""

    async def account(model, raw, task, duration, searches):
        from .usage import parse_usage

        pid = event.get_extra("baifan_actual_provider") or ""
        usage = parse_usage(raw)
        media = turn.setdefault("media_stats", {})
        media["aux_calls"] = media.get("aux_calls", 0) + 1
        media["aux_input"] = media.get("aux_input", 0) + (usage["input"] or 0)
        media["aux_unknown"] = media.get("aux_unknown", 0) + int(usage["input"] is None)
        media["searches"] = media.get("searches", 0) + searches
        try:
            cache = getattr(owner, "modules", {}).get("cache")
            if cache is not None:
                cache.record_auxiliary("识图", pid, model, usage, elapsed_ms=duration)
        except Exception as exc:
            logger.debug("[白饭] 查图缓存统计跳过：%s", type(exc).__name__)
        keys = dict(reply=turn["id"], group=turn["group"], user=turn["user"], umo=turn["umo"])
        monthly = record(brain, "chat", pid, raw, duration=duration, configured_model=model,
                         switched=task, error="调用失败" if getattr(raw, "status", "") == "failed" else "", **keys)
        source = turn.get("daily_source") or ("对话" if turn["group"] else "私聊")
        bill, _ = await settle_model(brain, source, raw, monthly)
        _tally(turn, bill)
        for _ in range(searches):
            _tally(turn, await record(brain, "网页搜索", pid, switched=web_native.FEE, **keys))

    return Research(event.get_extra("bf_image_question"), brain._vision_history, allowed, account, web_native.stats,
                    memo=brain._vision_memo, scope=turn["umo"])


def _provider(runner):
    return str(
        (getattr(runner.provider, "provider_config", None) or {}).get("id") or ""
    )


def _configured(runner, include_model):
    """调用前拍下该候选自己的计费依据。临时覆盖不传给备用提供商。"""
    value = safe_id(_model(runner, include_model))
    return "" if value == "（已隐藏）" else value


def _tally(turn, bill):
    """同一轮只累计已入账的调用。金额取入账时的人民币估算，不保存明细或正文。"""
    if not isinstance(bill, dict) or bill.get("id") is None:
        return
    total = turn.setdefault("billing", {})
    if not total:
        total.update(models=0, searches=0, failed=0, unknown=0, unreported=0, cost=None, latest=None)
    search = bill["source"] == "search"
    total["searches" if search else "models"] += 1
    total["failed"] += int(not bill["ok"])
    if not search:
        total["latest"] = bill["cost"] if bill["complete"] else None
    if not bill["complete"]:
        missing = not search and bill["input"] is None and bill["output"] is None
        total["unreported" if missing else "unknown"] += 1
    if bill["cost"] is not None:
        total["cost"] = (total["cost"] or 0) + bill["cost"]


async def record_search(owner, event):
    """只记实际发出的搜索，缓存命中和等待同一查询的会话不重复记。"""
    turn = event.get_extra(ROUND)
    info = event.get_extra("bf_search")
    if not turn or not info or info.get("called") is not True or turn.get("search_recorded"):
        return
    turn["search_recorded"] = True
    bill = await record(
        owner.brain, "网页搜索", info.get("backend", ""), reply=turn["id"],
        group=turn["group"], user=turn["user"], umo=turn["umo"],
        error="检索未完成" if info.get("status") in ("failed", "blocked") else "",
    )
    _tally(turn, bill)


async def _save(owner, turn, pid, resp, ms, error="", configured_model=""):
    plan = turn["plan"]
    prior = turn.get("last") or plan.get("provider")
    switched = ""
    if prior and pid and prior != pid:
        switched = "备用接管" if turn.get("error") else "宿主切换"
        why.hop(turn, prior, pid, turn.get("error"))
    turn.update(last=pid, error=error)
    why.trail(turn)["error"] = error
    monthly = record(
        owner.brain,
        "chat",
        pid,
        resp,
        plan=plan,
        reply=turn["id"],
        duration=ms,
        group=turn["group"],
        user=turn["user"],
        umo=turn["umo"],
        error=error,
        switched=switched,
        configured_model=configured_model,
    )
    source = turn.get("daily_source") or ("对话" if turn["group"] else "私聊")
    bill, turn["daily_saved"] = await settle_model(owner.brain, source, resp, monthly)
    _tally(turn, bill)


_SANITIZE = "_sanitize_contexts_for_provider"


def _model(runner, include_model):
    """这一次请求实际用的型号原文，只用于查思考强度的映射表，不进日志和面板。"""
    model = getattr(runner.req, "model", "") if include_model else ""
    if not model:
        try:
            model = runner.provider.get_model()
        except Exception:
            model = ""
    if not model:
        config = getattr(runner.provider, "provider_config", None)
        model = config.get("model") if isinstance(config, dict) else ""
    return model if isinstance(model, str) else ""


def _active_tools(runner):
    """与宿主本次调用使用同一个工具选择器，遵循线路能力和轻量模式。"""
    resolve = getattr(runner, "_func_tool_for_provider", None)
    return resolve() if callable(resolve) else getattr(runner.req, "func_tool", None)


def _tool_tokens(tools, config, model):
    """只估算原生函数定义。服务端工具及自定义覆盖无法从 runner 还原。"""
    kind = config.get("type")
    extra = config.get("custom_extra_body") or {}
    if "tools" in extra or "tools" in (extra.get("extra_body") or {}):
        return None
    if kind == "googlegenai_chat_completion" and any(
        config.get(k) for k in ("gm_native_search", "gm_url_context", "gm_native_coderunner")
    ):
        return None
    if not tools:
        return 0
    if kind == "anthropic_chat_completion":
        schema = tools.anthropic_schema()
    elif kind == "googlegenai_chat_completion":
        schema = [tools.google_schema()]
    elif kind == "openai_responses":
        schema = [{"type": "function", **t["function"]} for t in tools.openai_schema()]
    elif kind == "openai_chat_completion":
        schema = tools.openai_schema()
    else:
        return None
    text = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    return tokens.estimate(text, tokens.family_of(kind, model))


def _note_cache_error(cache, pid, text) -> None:
    """接口拒绝了白饭加的缓存字段时，让缓存模块在这条线路上先停用它。"""
    try:
        if cache is not None and not getattr(text, "_baifan_retreat", False):
            cache.note_error(pid, str(text or ""))
    except Exception:
        pass


def _thinking_level(event):
    """本轮注入时按设置快照定下的档位。没走白饭的注入（聊天模块关着）就是不指定。"""
    level = event.get_extra("bf_thinking_level")
    return level if isinstance(level, str) else thinking.UNSET


def _history_cut(runner, ctx, shape, mode=None, fix=None, aside=False):
    """只整理当前用户提问之前的发送副本。工具续轮、备用线路都以同一条提问为界。"""
    windowed = isinstance(shape, dict) and shape.get("windowed")
    withdrawn = getattr(fix, "withdrawn", None)
    if (not windowed and mode is None and fix is None
            or _SANITIZE in vars(runner) or not callable(getattr(runner, _SANITIZE, None))):
        return None
    from .history_light import compact

    sanitize = getattr(runner, _SANITIZE)
    messages = getattr(ctx, "messages", None) or []
    current = next((m for m in reversed(messages) if budgeting._starts_turn(m)), None)
    if current is None:
        return None

    def cut(contexts):
        kept = contexts
        if windowed:
            shape["sent_cut"] = None
        try:
            at = budgeting.position(contexts, current)
            if at is not None:
                # 不改 run_context.messages、存档和本轮原图。找不到本条时不猜边界。
                history = contexts[:at]
                cleaned = recall.strip(history, withdrawn)
                if aside:
                    cleaned = carry.hide(cleaned)
                cleaned = compact(cleaned, mode) if windowed or mode is not None else cleaned
                if fix is not None:
                    cleaned = fix.history(cleaned)
                if cleaned is not history:
                    kept = [*cleaned, *contexts[at:]]
                if windowed:
                    family, thinking = str(shape.get("family") or ""), shape.get("thinking") is not False
                    start = shape.get("start")
                    kept = budgeting.trim(kept, current, str(shape.get("anchor") or ""),
                                          int(shape.get("allowance") or 0),
                                          lambda message: tokens.message_tokens(carry.bare(message), family, thinking=thinking),
                                          start if type(start) is int else None, trace=shape, low=shape.get("low"),
                                          planned=shape.get("messages"))
                    shape["sent_cut"] = len(contexts) - len(kept)
                if fix is not None:
                    # 最后才换掉本轮这条：裁历史要靠它认边界。
                    asked = fix.current(current)
                    spot = budgeting.position(kept, current)
                    if asked is not current and spot is not None:
                        kept = [*kept[:spot], asked, *kept[spot + 1:]]
                    kept = fix.whole(kept, spot)
        except Exception:
            kept = contexts
        return sanitize(kept)

    return cut


async def _mended(native, fix, args, kwargs):
    """还没有任何输出就被拒、又能换一份干净副本时，当场再发一次。"""
    while True:
        started = again = False
        try:
            async with aclosing(native(*args, **kwargs)) as items:
                async for item in items:
                    if fix is not None and not started:
                        if getattr(item, "role", "") == "err":
                            if fix.back(getattr(item, "completion_text", "")):
                                again = True
                                break
                        else:
                            fix.done()
                    started = True
                    yield item
        except Exception as exc:
            if started or fix is None or not fix.back(exc):
                raise
            again = True
        if not again:
            return


def _mend(event, turn):
    """这一轮的补救员。会话按群或私聊对象分，和现场、历史的范围一致。"""
    from .chat.state import EXTRA_IDS

    sid = f"g:{turn['group']}" if turn.get("group") else f"p:{turn.get('user') or ''}"
    return mend.Mend(sid, event.get_extra(EXTRA_IDS) or (), [*(event.get_extra("bf_scene_ids") or ()), *(event.get_extra("bf_elsewhere_ids") or ())])


def bind(owner, event, ctx):
    """仅观测本事件自己的原生 runner。其他版本/自定义 runner 只看公开回复钩子。"""
    turn = event.get_extra(ROUND)
    if not turn or "start" not in turn or "restore" in turn:
        return
    cache = getattr(owner, "modules", {}).get("cache")
    output = getattr(getattr(ctx, "context", None), "_output_turn", None)
    runner = getattr(getattr(output, "session", None), "_runner", None)
    if (
        not runner
        or getattr(runner, "run_context", None) is not ctx
        or getattr(ctx.context, "event", None) is not event
        or getattr(getattr(output, "input", None), "event", None) is not event
        or not callable(getattr(runner, "_iter_llm_responses", None))
        or not hasattr(runner, "__dict__")
        or "_iter_llm_responses" in vars(runner)
    ):
        if cache is not None:
            cache.scope_notice = "本轮宿主对话无法绑定，专项仅用于白饭后台调用。"
        return
    from . import request_check

    native = runner._iter_llm_responses
    picture_job = None
    media = turn.setdefault("media_stats", {})
    if getattr(runner.req, "image_urls", None) or event.get_extra("bf_has_image"):
        media["images"] = 1
    added = None
    budget = event.get_extra("bf_budget")
    fix = _mend(event, turn)
    fix.withdrawn = event.get_extra(recall.EXTRA_CUTS)
    recall.given(owner.brain, event, getattr(ctx, "messages", None) or [])
    moved = event.get_extra(carry.EXTRA)
    cut = _history_cut(runner, ctx, budget, event.get_extra("bf_history_mode"), fix, moved is not None and moved.aside)
    if cut is None:
        fix = None  # 发送前没地方换副本，出错就照旧交给宿主
    fixed = budget.get("fixed") if isinstance(budget, dict) else None
    directive = thinking.directive(_thinking_level(event))
    if directive is not None:
        event.set_extra("bf_thinking", directive)
    backup = turn["plan"].get("fallback")
    previous = getattr(runner, "fallback_providers", None)
    if (
        backup
        and isinstance(previous, list)
        and backup
        not in {str(p.provider_config.get("id")) for p in [runner.provider, *previous]}
    ):
        from astrbot.core.astr_agent_runtime.main_agent.providers import (
            resolve_fallback_providers,
        )

        extra = resolve_fallback_providers(runner.provider, owner.context, [backup])
        if extra:
            from astrbot.core.provider.capabilities import supports_modality

            if (not runner.req.image_urls or supports_modality(extra[0], "image")) and (
                not runner.req.func_tool or supports_modality(extra[0], "tool_use")
            ):
                added = extra[0]

    # 不接管宿主自己的备用重试。白饭追加的备用仅在明确可重试且尚无输出时进入。
    if event.get_extra("baifan_chime"):
        turn["daily_source"] = "插话"
    async def observed(*args, **kwargs):
        nonlocal picture_job
        if picture_job is None and event.get_extra(web_native.EXTRA) == "picture":
            picture_job = _picture_job(owner, event, turn)
        # 接管成功后的工具续轮是该模型的正常调用，并非另一轮重试。
        first_candidate = kwargs.get("include_model", True)
        if first_candidate:
            # 上一步的工具调用已结束。下一步尚无输出，可以独立判定备用接管。
            turn["partial"] = False
        if (
            runner.provider is added
            and not first_candidate
            and (
                turn.get("partial")
                or turn.get("extra_used")
                or not (turn.get("error") == "内容被拒" or owner.brain.router.retryable(turn.get("error", "")))
            )
        ):
            return
        if runner.provider is added:
            turn["extra_used"] = True
            # 下一步若从这条备用开始，不再把它列为自己的备用。
            runner.fallback_providers = previous
        pid = _provider(runner)
        configured_model = _configured(runner, first_candidate)
        if directive is not None:
            # 思考强度按这一次实际发出的线路和型号查表。备用接管后重新匹配。
            directive["provider"], directive["model"] = pid, _model(runner, first_candidate)
        # 备用接管和工具续轮都可能改变工具集合。只写本轮诊断，账本仍用提供商上报数据。
        # 用户要求本轮不联网时，其他工具仍可能发送。
        active = directive is not None and bool(event.get_extra("bf_search"))
        tools = _active_tools(runner) if active or fixed is not None else None
        if isinstance(fixed, dict):
            try:
                fixed["tools"] = _tool_tokens(tools, runner.provider.provider_config, configured_model)
            except (AttributeError, TypeError, ValueError, RecursionError):
                fixed["tools"] = None
        if directive is not None:
            directive["tools"] = active and bool(tools)
        event.set_extra("baifan_actual_provider", pid)
        # 只给这一次候选调用一个新的数字摘要，切换备用或工具续轮时不沿用上次的结果。
        check = {}
        event.set_extra("bf_request_check", check)
        start_time = time.monotonic()
        error, final, snapshot, paid = "", None, None, 0
        seen = len(directive["results"]) if directive is not None else 0
        try:
            if turn.get("answered"):  # 上一步成了、工具也跑完了，才又来问下一步
                turn["steps"], turn["answered"] = turn.get("steps", 0) + 1, False
            if fix is not None:
                fix.aim(runner.provider, _model(runner, first_candidate))
            async with aclosing(_mended(native, fix, args, kwargs)) as results:
                while True:
                    # 仅在读取底层响应期间带入白饭缓存策略，不跨越向宿主的 yield。
                    try:
                        with cache_scope(cache), cache_ttl.scope(event.get_extra("bf_cache_long")), \
                                thinking.scope(directive), request_check.scope(check), web_native.scope(
                            event.get_extra(web_native.EXTRA), picture_job,
                            links=event.get_extra("bf_search_links"),
                            tail=event.get_extra("bf_native_tail"), asked=event.get_extra("bf_web_asked"),
                            detail=event.get_extra("bf_picture_detail"),
                        ):
                            resp = await anext(results)
                    except StopAsyncIteration:
                        break
                    if getattr(resp, "is_chunk", False):
                        # 部分适配器只在流式分片上报告累计用量。保留最近一次，不累加快照。
                        if reported(resp):
                            snapshot = resp
                        if not turn.get("first_chunk"):
                            event.set_extra("baifan_first_ms", elapsed(turn["start"]))
                            turn["first_chunk"] = True
                        turn["partial"] = True
                    else:
                        final = resp
                        tells.take(event, resp)  # 宿主写对话历史之前
                        if (count := web_native.searches(resp)) is not None:
                            media["searches"] = media.get("searches", 0) + count
                            paid += web_native.billed(resp)
                        if getattr(resp, "role", "") == "err":
                            error = (
                                classify(getattr(resp, "completion_text", ""))
                                or "调用失败"
                            )
                            if retreat.moderated(getattr(resp, "completion_text", "")):
                                error = "内容被拒"
                            thinking.note_error(directive, getattr(resp, "completion_text", ""))
                            _note_cache_error(cache, pid, getattr(resp, "completion_text", ""))
                        else:
                            turn["answered"] = True
                        if getattr(resp, "tools_call_name", None):
                            why.trail(turn)["tools"] += len(resp.tools_call_name)
                            from .history_light import is_search_tool
                            if any(is_search_tool(name) for name in resp.tools_call_name):
                                event.set_extra("bf_search_function", True)
                            turn["partial"] = True
                    yield resp
        except Exception as exc:
            if type(exc).__name__ in (
                "_ModelInterruptedBySteering",
                "ConversationPersistenceError",
            ):
                raise
            code = _extract_status(exc)
            thinking.note_error(directive, exc)
            _note_cache_error(cache, pid, exc)
            error = classify(
                type(exc).__name__
                + " "
                + (str(code) if code is not None else "")
                + " "
                + str(exc),
                status_code=code,
            )
            if retreat.moderated(exc):
                error = "内容被拒"
            raise
        finally:
            if snapshot is not None and (final is None or not reported(final)):
                if final is None and not error:
                    error = "流式响应未完成"
                final = snapshot
            if directive is not None and (final is not None or error) and len(directive["results"]) == seen:
                # 原生 Gemini 等线路没有可改写的入口，照实记为未应用。
                directive["results"].append(dict(applied=False, value="", reason="这类线路暂不支持按轮设置思考强度"))
            if final is not None or error:
                turn["observed"] = True
                await _save(
                    owner,
                    turn,
                    pid,
                    final,
                    elapsed(start_time),
                    error,
                    configured_model,
                )
                for _ in range(paid):
                    _tally(turn, await record(
                        owner.brain, "网页搜索", pid, reply=turn["id"], group=turn["group"], user=turn["user"],
                        umo=turn["umo"], switched=web_native.FEE))

    ref = weakref.ref(runner)

    def restore():
        delegate = ref()
        if (
            delegate is not None
            and getattr(delegate, "_iter_llm_responses", None) is observed
        ):
            del delegate._iter_llm_responses
            if added is not None:
                delegate.fallback_providers = previous
        if delegate is not None and cut is not None and vars(delegate).get(_SANITIZE) is cut:
            delattr(delegate, _SANITIZE)

    runner._iter_llm_responses = observed
    if cut is not None:
        setattr(runner, _SANITIZE, cut)
    if added is not None:
        runner.fallback_providers = [*previous, added]
    turn["restore"] = restore
    why.trail(turn)["tools"] = 0  # 接得上宿主的运行器才数得到用了几次工具
    if cache is not None:
        turn["cache_bound"] = True
        cache.scope_notice = ""


async def finish(owner, event, resp, error=""):
    turn = event.get_extra(ROUND)
    if (
        not turn
        or "start" not in turn
        or turn.get("observed")
        or getattr(resp, "is_chunk", False)
    ):
        return
    # 没有 runner 的兼容路径：公开钩子按响应去重，不把工具后的新一步吞掉。
    # done 可能再次交回同一对象，只保存最后一个对象的弱引用。
    previous = turn.get("public_last")
    if previous is not None and previous() is resp:
        return
    if resp is None and previous is not None:
        return
    try:
        turn["public_last"] = weakref.ref(resp)
    except TypeError:
        # 极少数对象不支持弱引用。只跟踪当前一条，不复制正文。
        turn["public_last"] = lambda: resp
    pid = (
        getattr(resp, "provider_id", "")
        or event.get_extra("baifan_actual_provider")
        or ""
    )
    if getattr(resp, "role", "") == "err":
        error = classify(getattr(resp, "completion_text", "")) or "调用失败"
    await _save(owner, turn, pid, resp, elapsed(turn["start"]), error)


async def done(owner, event, ctx, resp):
    turn = event.get_extra(ROUND)
    if not turn:
        return
    restore = turn.pop("restore", None)
    if restore:
        restore()
    if getattr(ctx, "run_end_reason", None) == "error":
        await finish(
            owner, event, resp, classify(getattr(ctx, "run_error", "")) or "调用失败"
        )
    elif resp is not None:
        await finish(owner, event, resp)
    turn.pop("public_last", None)
