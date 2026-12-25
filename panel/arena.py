"""模型竞技场与余额。只有短时有效、一次性的预览确认可以发出请求。"""

import asyncio
import secrets
import time
from copy import deepcopy

from ..core.finance_prices import Prices
from ..core.cache_scope import cache_call
from ..core.markers import TELL_RE
from ..core.util import model_body
from ..core.usage import parse_usage, safe_id
from . import arena_balance, arena_context
from .common import redact, why_failed
from .configuration import _KEY, _get
from .laboratory import _charge_day, _check_budget, _providers, _require, _revision, _route

_FIELDS = {
    "arena_get": set(),
    "arena_preview": {"providers", "prompt"},
    "arena_follow": {"series", "round", "prompt"},
    "arena_vote": {"series", "round", "choice"},
    "arena_end": {"series"},
    "arena_cancel": {"token"},
    "arena_run": {"token", "confirm"},
    "arena_balance_preview": {"provider", "slot"},
    "arena_balance": {"token", "confirm"},
}
_CHANGED = "提供商或模型已更改，请重新选择。"
_EXPIRED = "确认已使用或已过期，请重新预览。"
_LIMIT = 2000
_TIMEOUT = 35
_ROUNDS = 6
_TTL = 600
_GONE = "这场比较已结束或已变化，请重新开场。"
_REVIEW = "人设、会话内容或权限已变化，请重新开场核对。"
_LETTERS = "ABCD"


def _credentials(panel, providers):
    values = [_get(panel.brain.config, _KEY), _get(getattr(panel.owner, "config", {}), _KEY), panel._session]
    for provider in providers.values():
        values.append(provider.provider_config.get("api_key", ""))
        key = provider.provider_config.get("key", "")
        values.extend(key if isinstance(key, (tuple, list)) else [key])
    return sorted({k for k in values if isinstance(k, str) and len(k) >= 6}, key=len, reverse=True)


def _visible(text, credentials):
    text = redact(text)
    for key in credentials:
        if key in text:
            text = text.replace(key, "〔已隐藏〕")
    return text


def _model(provider):
    getter = getattr(provider, "get_model", None)
    try:
        name = getter() if callable(getter) else provider.provider_config.get("model")
        return safe_id(name)
    except Exception:
        return ""


def _stamp(provider):
    return _revision(provider), _model(provider), arena_balance.choices(provider)


def _stage(panel, action, selected, **args):
    slots = panel.__dict__.setdefault("_arena_previews", {})
    if len(slots) >= 8:
        slots.pop(next(iter(slots)))
    token = secrets.token_urlsafe(24)
    slots[token] = (action, time.monotonic() + 120, selected, args)
    asyncio.get_running_loop().call_later(120, slots.pop, token, None)
    return token


def _take(panel, data, providers):
    _require(data["confirm"] is True, "请先核对并确认这次操作。")
    token = data["token"]
    _require(isinstance(token, str) and len(token) <= 64, _EXPIRED)
    entry = getattr(panel, "_arena_previews", {}).pop(token, None)
    _require(entry and entry[0] == data["action"] and entry[1] > time.monotonic(), _EXPIRED)
    _, _, selected, args = entry
    _require(all(pid in providers and _stamp(providers[pid]) == stamp for pid, stamp in selected.items()),
             _CHANGED)
    return {pid: providers[pid] for pid in selected}, args


async def _invoke(finance, pid, provider, prompt, group, credentials, configured, system, history):
    start = time.monotonic()
    text, error, response = "", "", None
    try:
        # 纯文本单次调用，各模型独立，禁用工具。不会走消息事件、自动升降档、备用或记忆。
        brain = getattr(finance, "brain", None)
        response = await asyncio.wait_for(cache_call(brain, provider.text_chat(
            prompt=prompt, system_prompt=system, contexts=history, func_tool=None,
            session_id=None, request_max_retries=1,
        )), timeout=_TIMEOUT)
        answer = getattr(response, "completion_text", None)
        if isinstance(answer, str):
            answer = TELL_RE.sub("", model_body(answer))
        if getattr(response, "role", None) == "err":
            error = "没答上来：" + why_failed(answer)
        elif isinstance(answer, str) and answer.strip():
            text = _visible(answer[:16500], credentials)
            if len(text) > 16000:
                text = text[:16000] + "\n〔已截断〕"
        else:
            error = "没有收到可显示的文字。"
    except asyncio.TimeoutError:
        error = "已超时，服务商仍可能计费。"
    except asyncio.CancelledError:
        error = "请求被中断，服务商仍可能计费。"
        raise
    except Exception as exc:
        error = "没答上来：" + why_failed(exc)
    finally:
        elapsed = round((time.monotonic() - start) * 1000)
        usage = parse_usage(response)
        usage["model"] = _visible(usage["model"], credentials)
        try:
            bill = await finance.record("竞技场", pid, usage=usage, model=usage["model"], reply=group,
                                        selected=pid, configured_model=configured, latency_ms=elapsed, ok=not error)
        except Exception:
            # 记账失败时保留已获得的回复，不重新发请求。
            bill = None
        await _charge_day(brain, "竞技场", response)
        observer = getattr(getattr(brain, "llm", None), "cache_observer", None)
        if observer and not error:
            try:
                observer("竞技场", pid, "", usage, elapsed_ms=elapsed)
            except Exception:
                pass
    return dict(provider=pid, model=usage["model"], configured=configured, text=text, error=error,
                elapsed_ms=elapsed, input=usage["input"], output=usage["output"], cached=usage["cached"],
                billed=(bill or {}).get("id") is not None, cost=(bill or {}).get("cost"),
                upper=(bill or {}).get("upper"), complete=(bill or {}).get("complete", False),
                by_config=(bill or {}).get("byConfig", False), currency=(bill or {}).get("currency", "CNY"))


async def handle(panel, data):
    action = data.get("action")
    extra = {"options"} if action == "arena_preview" and "options" in data else set()
    _require(isinstance(action, str) and action in _FIELDS
             and set(data) == _FIELDS[action] | {"action", "session"} | extra, "请检查竞技场参数。")
    session = data["session"]
    _require(isinstance(session, str) and session and session.isascii()
             and secrets.compare_digest(session, panel._session) and not panel._closed, "插件已重载，请刷新页面。")
    raw = _providers(panel)
    credentials = _credentials(panel, raw)
    providers = {pid: p for pid, p in raw.items() if _visible(pid, credentials) == pid}
    finance = getattr(panel.brain, "finance", None)
    ready = finance is not None and getattr(finance, "enabled", True)
    if action == "arena_get":
        return dict(finance=ready, limit=_LIMIT, rounds=_ROUNDS, providers=[
            dict(id=pid, model=_visible(_model(p), credentials), **arena_balance.choices(p))
            for pid, p in providers.items()
        ])
    if action == "arena_balance_preview":
        pid, slot = data["provider"], data["slot"]
        _require(isinstance(pid, str) and pid in providers, _CHANGED)
        p = providers[pid]
        choice = arena_balance.choices(p)
        _require(type(slot) is int and slot in choice["slots"], "当前线路暂不支持查询。")
        token = _stage(panel, "arena_balance", {pid: _stamp(p)}, slot=slot)
        return dict(token=token, provider=pid, slot=slot, service=choice["service"], kind=choice["kind"])
    if action == "arena_balance":
        _require(not getattr(panel, "_arena_querying", False), "正在查询，请稍候。")
        selected, args = _take(panel, data, providers)
        panel._arena_querying = True
        try:
            pid, provider = next(iter(selected.items()))
            slot = args["slot"]
            stamp = _stamp(provider)
            rows = await arena_balance.query(provider, slot)
            _require(stamp == _stamp(provider), _CHANGED)
            if ready and any(r["provider"] == pid and r["slot"] == slot for r in finance._balance_rules()):
                finance.balance.manual_result(pid, slot, provider, rows)
            return dict(rows=rows, time=int(time.time()))
        finally:
            panel._arena_querying = False

    pool = panel.__dict__.setdefault("_arena_series", {})
    slots = getattr(panel, "_arena_previews", {})
    if action == "arena_end":
        series = data["series"]
        _require(isinstance(series, str) and len(series) <= 64, _GONE)
        pool.pop(series, None)
        for token, entry in list(slots.items()):
            if entry[3].get("series") == series:
                slots.pop(token, None)
        return {}
    if action == "arena_cancel":
        token = data["token"]
        _require(isinstance(token, str) and len(token) <= 64, _EXPIRED)
        entry = slots.get(token)
        if entry and entry[0] == "arena_run":
            slots.pop(token)
            if not entry[3]["round"]:
                pool.pop(entry[3]["series"], None)
        return {}

    _require(not getattr(panel, "_arena_running", False), "已有一场比较正在进行。")
    if action == "arena_vote":
        game = _current(pool, data)
        choice = data["choice"]
        _require(_blind(game) and (choice == "tie" or choice in [
            x["letter"] for x in game["rounds"][-1]["results"] if not x["error"]]), "请为有效回答投票。")
        game["choice"] = choice
        return dict(choice=choice, rounds=deepcopy(game["rounds"]))

    _require(ready, "暂时无法记录费用，竞技场已暂停，请检查财务中心。")
    if action in ("arena_preview", "arena_follow"):
        return await _preview(panel, pool, data, providers, credentials, finance)
    selected, args = _take(panel, data, providers)
    game = _current(pool, args, allow_start=True)
    _require(args["blind"] == _blind(game), _GONE)
    panel._arena_running = True
    try:
        await _review(panel, game, credentials)
        await _check_budget(panel.brain, "竞技场")
        _current(pool, args, allow_start=True)
        _require(getattr(finance, "enabled", True) and panel.brain.finance is finance
                 and getattr(finance, "_revision", "") == args["prices"], "计费设置已变动，请重新预览。")
        _check_live(panel, game, args["prompt"], providers, credentials)
        # 在确认期限的最后一秒提交，仍应有完整的等待回答时间。
        _arm(pool, args["series"], game, _TTL)
        group = "arena-" + secrets.token_hex(12)
        context = game["context"]
        # 只传本线路自己的问答副本。适配器即使原地改写历史，也不能影响下轮预览。
        results = await asyncio.gather(*(
            _invoke(finance, pid, provider, args["prompt"] + context["extra"], group, credentials,
                    _visible(game["stamps"][pid][1], credentials), context["system"],
                    deepcopy(game["history"][pid]))
            for pid, provider in selected.items()
        ))
        if panel._closed or pool.get(args["series"]) is not game:
            return dict(ended=True)
        # 仍在等待时管理员可更换密钥；同时检查新旧配置，避免回包暴露新值。
        current = _credentials(panel, _providers(panel))
        for row in results:
            for field in ("text", "model", "configured"):
                row[field] = _visible(row[field], current)
        by_id = {x["provider"]: x for x in results}
        answers = []
        for i, pid in enumerate(game["order"]):
            row = by_id[pid]
            row["letter"] = _LETTERS[i]
            answers.append(row)
            if not row["error"]:
                game["history"][pid].extend([
                    dict(role="user", content=args["prompt"]),
                    dict(role="assistant", content=row["text"]),
                ])
        result = dict(round=len(game["rounds"]) + 1, prompt=args["prompt"], results=answers, reply=group)
        game["rounds"].append(result)
        _arm(pool, args["series"], game, _TTL)
        if _blind(game):
            # 盲测阶段不把映射、费用、实际型号、用量和耗时发给浏览器。
            result = dict(result, results=[{k: x[k] for k in ("letter", "text", "error")} for x in answers])
        return dict(deepcopy(result), series=args["series"], blind=_blind(game))
    finally:
        panel._arena_running = False


def _blind(game):
    return game["options"]["blind"] and not game["choice"]


def _arm(pool, series, game, seconds):
    deadline = game["expiry"] = time.monotonic() + seconds

    def expire():
        if pool.get(series, {}).get("expiry") == deadline:
            pool.pop(series)

    asyncio.get_running_loop().call_later(seconds, expire)


def _current(pool, data, *, allow_start=False):
    series = data["series"]
    game = pool.get(series) if isinstance(series, str) else None
    _require(game and game["expiry"] > time.monotonic() and type(data["round"]) is int
             and data["round"] == len(game["rounds"]) and (allow_start or data["round"] > 0), _GONE)
    return game


def _check_routes(panel, options, question, selected):
    # 真实会话的上下文只能发往该会话允许的提供商，包括盲测与追问。
    if not options["sid"]:
        return
    scene = dict(sid=options["sid"], uid=options["uid"], text=question,
                 scope="group" if options["sid"].startswith("g:") else "private")
    decision = _route(panel, scene)
    permits = decision.get("allowed")
    _require(not decision.get("blocked") and (permits is None or all(pid in permits for pid in selected)),
             "当前会话未授权本次比较的全部线路，请检查分流许可。")


def _check_live(panel, game, question, providers, credentials):
    _check_routes(panel, game["options"], question, game["stamps"])
    live = _providers(panel)
    _require(not panel._closed and all(
        pid in live and live[pid] is providers.get(pid) and _stamp(live[pid]) == stamp
        for pid, stamp in game["stamps"].items()), _CHANGED)
    _require(_credentials(panel, live) == credentials and _visible(question, credentials) == question
             and all(_visible(msg["content"], credentials) == msg["content"]
                     for history in game["history"].values() for msg in history), _REVIEW)


async def _review(panel, game, credentials):
    context = await arena_context.build(panel, game["options"], game["first"],
                                        lambda text: _visible(text, credentials), game["context"]["before"])
    _require(game["context"] == context, _REVIEW)


def _estimate(finance, pid, model, chars):
    # 统一按最长背景估算。盲测时不能由每条线路的长度反推出字母与服务商的对应关系。
    if not model or not hasattr(finance, "_config"):
        return None
    day = finance._now().date().isoformat()
    price = Prices(finance._config, "CNY").quote(dict(
        provider=pid, model=model, day=day, source="unknown", images=None,
        input=chars, cached=0, write=0, output=256))
    return float(price["cost"]) if price["complete"] else None


async def _preview(panel, pool, data, providers, credentials, finance):
    text = data["prompt"]
    _require(isinstance(text, str) and 0 < len(text.strip()) and len(text) <= _LIMIT
             and "\0" not in text, "请填写 1 到 2000 字的题目。")
    _require(_visible(text, credentials) == text, "题目中疑似含有凭据，请移除后再比较。")
    first = data["action"] == "arena_preview"
    if first:
        ids = data["providers"]
        _require(isinstance(ids, list) and 2 <= len(ids) <= 4
                 and all(isinstance(i, str) and i in providers for i in ids)
                 and len(set(ids)) == len(ids), "请选择 2 到 4 个不同的提供商。")
        # 旧页面没有人设确认环节，必须继续保持原来的纯题语义。
        opt = arena_context.options(data.get("options", {"persona": False}))
        selected = {pid: _stamp(providers[pid]) for pid in ids}
        _check_routes(panel, opt, text, selected)
        context = await arena_context.build(panel, opt, text, lambda s: _visible(s, credentials))
        series = secrets.token_urlsafe(24)
        order = list(ids)
        if opt["blind"]:
            secrets.SystemRandom().shuffle(order)
        game = dict(first=text, stamps=selected, options=opt, order=order, context=context,
                    choice="", history={pid: [] for pid in order}, rounds=[])
    else:
        game = _current(pool, data)
        _require(len(game["rounds"]) < _ROUNDS, "这场已满 6 轮，请重新开场。")
        await _review(panel, game, credentials)
        _current(pool, data)
        series, selected, context = data["series"], game["stamps"], game["context"]

    _check_live(panel, game, text, providers, credentials)
    history = [dict(letter=_LETTERS[i], messages=deepcopy(game["history"][pid]))
               for i, pid in enumerate(game["order"])]
    longest = max(sum(len(msg["content"]) for msg in h["messages"]) for h in history)
    _require(longest <= 32000, "本场问答已超过 32000 字，请重新开场。")
    chars = len(text) + len(context["system"]) + len(context["extra"]) + longest
    targets = [dict(id=pid, model=_visible(stamp[1], credentials),
                    estimate=_estimate(finance, pid, stamp[1], chars)) for pid, stamp in selected.items()]
    if first:
        if len(pool) >= 8:
            pool.pop(min(pool, key=lambda key: pool[key]["expiry"]))
        pool[series] = game
        _arm(pool, series, game, 120)
    token = _stage(panel, "arena_run", selected, prompt=text, series=series, blind=_blind(game),
                   round=len(game["rounds"]), prices=getattr(finance, "_revision", ""))
    return dict(token=token, series=series, prompt=text, providers=targets, history=history,
                chars=chars, round=len(game["rounds"]) + 1, blind=_blind(game),
                **{k: v for k, v in context.items() if k != "before"})
