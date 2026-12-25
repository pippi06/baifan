"""按 AstrBot 的聊天响应统计缓存用量，按请求诊断前缀。

各线路独立选择通用或单一专项，只有原生 Claude 适配器会调整标记和有效期。
"""

import inspect
import re
import time
from collections import deque
from copy import deepcopy

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context

from ...access import is_admin
from ...core import history_light, recall, retreat, tokens
from ...core.chat import budget as budgeting
from ...core.chat.language import BASE_RULES, LEGEND
from ...core.cache_scope import Slot, cache_scope, reuse
from ...core.metering import ROUND
from ...core.usage import parse_usage, safe_id
from ...settings import sort_prompt
from .core import marks
from .core.native_usage import Capture
from .core.profiles import Profiles
from .core.prefix import HISTORY_LIMIT, PrefixTracker
from .core.policies import Policies, TARGET_TYPE
from .core.timeline import Timeline

HOOK = "_apply_explicit_prompt_cache_breakpoints"
KEEP = "_baifan_cache_original"
TTL = {"1小时": "1h", "5分钟": "5m"}
PREFIX = "baifan_cache_prefix"
ROUTE = "baifan_cache_route"
STATES = ("new", "stable", "system", "tools", "history", "multiple", "unknown")
MISS = "baifan_cache_miss"
CAUSES = ("prefix", "recut", "cold", "normal", "new")
_COLD_SECONDS = 300  # 各家缓存最短也留 5 分钟，隔得比这还近就不算冷场
# 按线路自动停用的专项：设置键 →（默认值，报错里出现它就说明接口不认这项改写）。
# 12 小时档排在前面：它依附在断点上，报错分不清是哪一项时先退它，断点照用。
# 历史多断点排在最前：它只为多几个能读到的地方，退了不影响别的。报错明说是时长问题的不算它。
_FEATURES = {"gpt_marks": (True, re.compile(r"^(?!.*(?:\bttl\b|\b12h\b)).*breakpoint", re.I | re.S)),
             "gpt_ttl": (True, re.compile(r"prompt_cache_(?:options|breakpoint)|\bttl\b|\b12h\b", re.I)),
             "gpt_breakpoints": (True, re.compile(r"prompt_cache_(?:options|breakpoint)", re.I)),
             # 下面两项主要给中转站：专项是用户手动确认开的，接口未必真认。
             "cache_key": (True, re.compile(r"prompt_cache_key", re.I)),
             "claude_cache": (True, re.compile(r"cache_control|\bttl\b", re.I))}
_FEATURE_NAMES = {"gpt_marks": "GPT 历史多断点", "gpt_ttl": "GPT 12 小时缓存", "gpt_breakpoints": "GPT 显式断点",
                  "cache_key": "GPT 缓存分组", "claude_cache": "Claude 缓存专项"}
# 断点带没带上的去向，按线路计数后显示在 /缓存 里。
_NOTE_LABELS = {
    "applied": "已带上", "no_temp": "请求里没有临时现场（后台任务属正常）", "no_text": "临时现场前没有文字",
    "no_persona": "开头没找到人设", "paused": "被接口拒绝后暂停中", "conflict": "线路自带缓存参数",
    "family": "不是官方地址或没选 GPT 专项", "premarked": "请求已自带断点", "foreign": "指令之外还夹着系统消息",
}
_REJECT_SECONDS = 6 * 3600
_COUNTED = re.compile(r"(?:too many|at most|maximum|exceed|up to|more than|limit|最多|超过|上限).{0,80}(?:cache|breakpoint|断点|缓存)"
                      r"|(?:cache|breakpoint|断点|缓存).{0,80}(?:too many|at most|maximum|exceed|up to|more than|limit|最多|超过|上限)",
                      re.I | re.S)
_DURATION = re.compile(r"\b(?:30m|12h|\d+ ?(?:minutes|hours))\b", re.I)  # 说的是时长上限，不是记号太多
_RECENT_SECONDS = 300


def _expired(miss, usage) -> bool:
    """开头和历史都没变、隔了一阵子才又有人叫她，历史却没读到：缓存过期了。

    人设那段可能被别的群续着，所以不看总命中，看历史重写了没有。接口报了写入量就按写入量算，
    没报的看现场以外还有多少没命中；这时新图片和搜索工具会混进来，带着它们的轮次不下结论。"""
    if not miss or miss["temp"] is None or miss["gap"] is None or miss["gap"] < _COLD_SECONDS:
        return False
    if usage["input"] is None or usage["cached"] is None:
        return False
    if usage.get("write") is not None:
        rest = usage["write"]
    elif miss["extra"]:
        return False
    else:
        rest = usage["input"] - usage["cached"] - miss["temp"]
    return rest > max(300, (miss["history"] or 0) // 2)


def _cause(diagnosis, recut, cold=False) -> str:
    """这一轮没命中的主要原因，只用于统计归类。"""
    if "changed" in (diagnosis["system"], diagnosis["tools"]):
        return "prefix"
    if recut or diagnosis["history"] == "changed":
        return "recut"
    if diagnosis["state"] == "new":
        return "new"
    if cold:
        return "cold"
    return "normal" if diagnosis["history"] in ("same", "extended") else ""


def _breakdown(rows) -> str:
    """对话未命中的输入按原因归类。临时现场的大小是本地估算，其余取服务商上报的数。"""
    parts = dict.fromkeys(CAUSES, 0)
    turns = dict.fromkeys(CAUSES, 0)
    total = temp = count = 0
    for row in rows:
        if row["task"] != "对话" or row["temp"] is None or row["input"] is None or row["cached"] is None:
            continue
        miss = max(row["input"] - row["cached"], 0)
        own = min(row["temp"], miss)
        count += 1
        total += miss
        temp += own
        cause = row["cause"] if row["cause"] in parts else "normal"
        parts[cause] += miss - own
        turns[cause] += 1
    if not count or not total:
        return ""
    share = lambda n: f"{100 * n / total:.0f}%"
    text = (f"对话未命中拆分 · 最近 {count} 轮共 {total}，平均每轮 {total // count}，其中临时现场约 {temp // count}。"
            f"每轮都变的临时现场约 {temp}（{share(temp)}，估算）；"
            f"工具或人设变动 {turns['prefix']} 轮 {parts['prefix']}（{share(parts['prefix'])}）；"
            f"历史重切 {turns['recut']} 轮 {parts['recut']}（{share(parts['recut'])}）；"
            f"冷场后缓存过期 {turns['cold']} 轮 {parts['cold']}（{share(parts['cold'])}）；"
            f"正常接续的新对话 {parts['normal'] + parts['new']}（{share(parts['normal'] + parts['new'])}）。")
    return text


def _diagnosis(value) -> dict:
    """事件额外字段由各插件共享，白名单以外的内容一律不保留。"""
    unknown = dict(state="unknown", system="unknown", tools="unknown", history="unknown",
                   common=None, count=None, sorted=False)
    parts = ("new", "same", "changed", "unknown")
    choices = dict(state=STATES, system=parts, tools=parts, history=(*parts, "extended"))
    if not isinstance(value, dict) or any(
        type(value.get(key)) is not str or value[key] not in options for key, options in choices.items()
    ):
        return unknown
    common, count = value.get("common"), value.get("count")
    if (type(common) is not int or type(count) is not int or not 0 <= common <= min(count, HISTORY_LIMIT)
            or count >= 2**53 or type(value.get("sorted")) is not bool):
        return unknown
    return {key: value[key] for key in unknown}


def _summary(rows) -> dict:
    """按输入量加权。某项完全没上报时返回 None，明确上报的 0 则保留。"""
    def total(items, field):
        values = [item[field] for item in items if item[field] is not None]
        return sum(values) if values else None

    known = [row for row in rows if row["cached"] is not None]
    comparable = [row for row in known if row["input"] is not None]
    tokens = total(comparable, "input")
    cached = total(comparable, "cached")
    return {
        "requests": len(rows), "known": len(known), "unknown": len(rows) - len(known),
        "input": total(rows, "input"), "cached": total(rows, "cached"),
        "output": total(rows, "output"), "write": total(rows, "write"),
        "comparable": len(comparable), "comparableInput": tokens, "comparableCached": cached,
        "ratio": cached / tokens if tokens else None,
    }


def _number(value) -> str:
    return str(value) if value is not None else "未上报"


def _line(label, item) -> str:
    text = (f"{label} · {item['requests']} 次，缓存已知 {item['known']} 次，未上报 {item['unknown']} 次。"
            f"输入 {_number(item['input'])}，读缓存 {_number(item['cached'])}。")
    if item["ratio"] is None:
        return text + "没有可计算的命中率。"
    pct = 100 * item["comparableCached"] / item["comparableInput"]
    return text + f"命中率 {pct:.1f}%（{item['comparableCached']}/{item['comparableInput']}）。"


class _Window:
    """本轮将要发出的历史窗口。只把 contexts 换成窗口内的那一段，原请求的 contexts 不动。

    其余属性的读和写都落在原请求上：排好序的工具集要写回真实请求，不能只留在这个代理上。
    """

    def __init__(self, req, start):
        object.__setattr__(self, "_req", req)
        object.__setattr__(self, "contexts", req.contexts[start:])

    def __getattr__(self, name):
        return getattr(self._req, name)

    def __setattr__(self, name, value):
        if name == "contexts":
            object.__setattr__(self, name, value)
        else:
            setattr(self._req, name, value)


def _request_window(req, shape, mode=None):
    """只给前缀诊断看本轮选中的内容。节选从最后一轮重算，不把原文放进诊断数据。"""
    start = shape.get("start") if isinstance(shape, dict) else None
    if mode is not None and start is None:
        start = 0
    if type(start) is not int or not isinstance(getattr(req, "contexts", None), list):
        return req
    if not 0 <= start <= len(req.contexts):
        view = _Window(req, len(req.contexts))
        view.contexts = None
        return view
    if not start and mode is None and not shape.get("planned_excerpt"):
        return req
    view = _Window(req, start)
    if mode is not None:
        view.contexts = history_light.compact(view.contexts, mode)
    if shape and shape.get("planned_excerpt"):
        # 节选最多包含末轮的一问一答。预算字段不完整时不猜测，也不对完整历史做二次估算。
        family, allowance = shape.get("family"), shape.get("allowance")
        if (family not in tokens.FAMILIES or type(allowance) is not int or allowance <= 0
                or not 1 <= len(view.contexts) <= 2):
            view.contexts = None
            return view
        counted = shape.get("thinking") is not False
        view.contexts = budgeting.select_history(
            view.contexts, allowance, "", lambda m: tokens.message_tokens(m, family, thinking=counted),
            low=shape.get("low"),
        )[3]
    return view


def anthropic_class():
    try:
        from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic

        return ProviderAnthropic
    except Exception as e:
        logger.warning(f"[白饭·缓存] 找不到 AstrBot 的 Anthropic 提供商，通用统计仍可用（{type(e).__name__}）")
        return None


def _compatible(original) -> bool:
    # 仅适配 4.30.4 这类同步 classmethod。宿主升级或其他插件接管时不强行替换。
    if not isinstance(original, classmethod) or inspect.iscoroutinefunction(original.__func__):
        return False
    try:
        params = list(inspect.signature(original.__func__).parameters.values())
    except (ValueError, TypeError):
        return False
    return (len(params) == 2 and params[1].name == "payloads"
            and all(p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params))


class _NativeHook:
    """保留宿主类调用方式。实例调用时才知道提供商及自定义参数。"""

    def __init__(self, original, slot):
        self._baifan_original = original
        self.slot = slot

    def __get__(self, provider, owner):
        native = self._baifan_original.__get__(provider, owner)
        if provider is None or self.slot.active() is None:
            return native

        def patched(payloads):
            plugin = self.slot.active()
            if plugin is None or not plugin.config.get("enabled", True):
                return native(payloads)
            # 4.30.4 会在最后一个系统块上原地打点，不让这个写入污染其他请求。
            system = payloads.get("system") if isinstance(payloads, dict) else None
            add_default = (isinstance(system, list) and bool(system) and isinstance(system[-1], dict)
                           and "cache_control" not in system[-1])
            if add_default:
                payloads["system"] = [*system[:-1], dict(system[-1])]
            result = native(payloads)
            plugin.adjust(provider, payloads, native_default=add_default)
            return result

        return patched


class BaifanCache:
    def __init__(self, context: Context, config: dict | None = None):
        self.context = context
        self.config = config if config is not None else {}
        self.recent = deque(maxlen=200)
        self.prefix = PrefixTracker()
        self.policies = Policies()
        self.timeline = Timeline(self.prefix)
        self.marked = {"requests": 0, "history": 0, "errors": 0}
        self.state = "还没装上"
        self._native_cls = None
        self._patched = None
        self.capture = Capture(self)
        self.scope_notice = ""
        self._used = {}
        self._rejected = {}
        self._refused = set()
        self._notes = {}
        self._last_request = {}
        self._scope_misses = 0
        self._scope_last = 0.0
        self.profiles = Profiles(self)
        self.policies.ready = self.profiles.ready
        self.install()

    # ------------------------------------------------------------------
    # 设置
    # ------------------------------------------------------------------

    def scope(self):
        return cache_scope(self)

    def attach(self, brain):
        self.policies.attach(brain.data_dir)

    def _scope_message(self):
        message = self._binding_message()
        missed = self.capture.missed
        if missed:
            message += f"重载后有 {missed} 次 Claude 用量快照读取或写入失败，缓存明细可能不全。"
        return message

    def _binding_message(self):
        if not self._scope_misses:
            return self.scope_notice
        minutes = int((time.monotonic() - self._scope_last) // 60)
        when = f"{minutes} 分钟前" if minutes > 0 else "刚刚"
        return (f"重载后有 {self._scope_misses} 次对话回包未绑定宿主运行器，最近一次是{when}。"
                "这些请求使用宿主原生设置。")

    async def handle(self, panel, data):
        native = (self._native_cls if self._native_cls is not None
                  and self._native_cls.__dict__.get(HOOK) is self._patched else None)
        result = self.policies.handle(panel, data, native, self.settings(), bool(self.config.get('enabled', True)))
        if data.get("action") == "cacheplus_get":
            if notice := self._scope_message():
                result["scope_notice"] = notice
            result.update(self.timeline.export(data.get("base")))
            result.update(available=True, enabled=bool(self.config.get("enabled", True)),
                          native=native is not None, sorted=sort_prompt(self.config))
        return result

    def feature_ready(self, name, pid) -> bool:
        """某条线路现在能不能用这项改写：设置开着，且最近没有被接口拒绝过。"""
        default = _FEATURES[name][0]
        if self.config.get(name, default) is not True or not self.config.get("enabled", True):
            return False
        until = self._rejected.get((name, pid))
        if until is None:
            return True
        if until <= time.monotonic():
            self._rejected.pop((name, pid), None)
            return True
        return False

    def feature_used(self, name, pid) -> None:
        self._used[(name, pid)] = time.monotonic()
        while len(self._used) > 256:
            self._used.pop(next(iter(self._used)))

    def feature_note(self, name, pid, code) -> None:
        """记一次去向。只有固定的原因代码和计数，不含请求内容。返回 None，便于调用方直接 return。"""
        if code not in _NOTE_LABELS:
            return None
        counts = self._notes.setdefault((name, safe_id(pid) or "默认"), {})
        counts[code] = counts.get(code, 0) + 1
        while len(self._notes) > 64:
            self._notes.pop(next(iter(self._notes)))
        return None

    def note_error(self, pid, text) -> None:
        """请求报错且点名了白饭刚加的字段时，这条线路先停用该项 6 小时再试一轮，再被拒就停到重载。

        白饭没法事先在每家接口上实测这些写法。Responses 线路会当场退一步重发（见 refuse），
        走到这里的是没法重发的接口，最多影响报错的那一轮。
        """
        now = time.monotonic()
        text = str(text or "")
        for name, (_, pattern) in _FEATURES.items():
            used = self._used.get((name, pid))
            if used is None or now - used > _RECENT_SECONDS or not pattern.search(text):
                continue
            self._reject(name, pid)
            return

    def _reject(self, name, pid) -> None:
        # 第一次先停 6 小时再试一轮；再被拒就认定这条线路不支持，停到下次重载。
        again = (name, pid) in self._refused
        self._refused.add((name, pid))
        self._rejected[(name, pid)] = float("inf") if again else time.monotonic() + _REJECT_SECONDS
        self._used.pop((name, pid), None)
        while len(self._rejected) > 256:
            self._rejected.pop(next(iter(self._rejected)))
        logger.warning(f"[白饭·缓存] 线路 {safe_id(pid) or '默认'} 不接受「{_FEATURE_NAMES[name]}」，"
                       + ("已停用到下次重载。" if again else "已停用 6 小时。"))

    def pause_feature(self, name, pid) -> None:
        """去掉这一项之后请求就通了：停用这条线路上的它。线路由重发那边给，别的群可能正同时用着别的线路。"""
        self._reject(name, pid)

    def refuse(self, pid, error, *, long=False, many=False) -> bool:
        """请求还没有输出就被拒，且报错点名了缓存字段：停用那一项，返回 True 让调用方立刻重发。

        同时发出的几次请求只退一级：别的请求已经停用过的，照新的写法重发就行。"""
        name = "gpt_ttl" if long else "gpt_breakpoints"
        # 带着四个以上断点时先怀疑数量。说「太多、超过上限」的，哪怕同时提到 ttl，也只退多出来的那些。
        if many and (_FEATURES["gpt_marks"][1].search(str(error or "")) or _COUNTED.search(str(error or ""))
                     and not _DURATION.search(str(error or ""))):
            name = "gpt_marks"
            if self.feature_ready(name, pid):
                self._reject(name, pid)
            return True
        if not _FEATURES[name][1].search(str(error or "")):
            return False
        if self.feature_ready(name, pid):
            self._reject(name, pid)
        return True

    def settings(self) -> dict:
        return {
            "system_ttl": TTL.get(str(self.config.get("system_ttl", "1小时")), "1h"),
            "history": bool(self.config.get("history", True)),
            "history_ttl": TTL.get(str(self.config.get("history_ttl", "1小时")), "1h"),
        }

    # ------------------------------------------------------------------
    # 装上 / 卸掉
    # ------------------------------------------------------------------

    def install(self) -> None:
        self.profiles.install()
        cls = anthropic_class()
        if cls is None:
            self.state = "没装上：这个版本的 AstrBot 里找不到 Anthropic 提供商"
            return
        try:
            slot = reuse([(cls, HOOK)], self)
            if slot is None:
                original = vars(cls).get(HOOK)
                if not _compatible(original) or KEEP in vars(cls):
                    raise ValueError("缓存入口已变化")
                slot = Slot()
                setattr(cls, KEEP, original)
                try:
                    slot.attach(self)
                    slot.bind(cls, HOOK, original, _NativeHook(original, slot))
                except Exception:
                    slot.release(self)
                    delattr(cls, KEEP)
                    raise
        except Exception:
            self.state = "没装上：AstrBot 这个版本打缓存标记的方式变了，现在用的是 AstrBot 原来的缓存"
            logger.warning(f"[白饭·缓存] {self.state}")
            return
        self._native_cls = cls
        self._patched = vars(cls)[HOOK]
        self.capture.install(cls)
        self.state = "已装上"
        logger.info("[白饭·缓存] 仅在白饭本轮请求中应用专项。")

    def uninstall(self) -> None:
        self.capture.uninstall()
        self.profiles.uninstall()
        cls, hook = self._native_cls, self._patched
        self._native_cls = None
        if cls is not None and hook.slot.release(self):
            if vars(cls).get(KEEP) is hook._baifan_original:
                delattr(cls, KEEP)
        # 热重载也可能复用早期版本的包装器，它们没有逐项清理上下文。
        if hasattr(self, "_cache_contexts"):
            self._cache_contexts.clear()

    def adjust(self, provider, payloads, *, native_default=False) -> None:
        """在一个即将发出的请求上调整缓存标记。出任何错都不影响请求本身。"""
        extra_body = None
        try:
            if not self.config.get("enabled", True):
                return
            cfg = getattr(provider, "provider_config", None) or {}
            if cfg.get("type") != TARGET_TYPE or not isinstance(payloads, dict):
                return
            extra_body = cfg.get("custom_extra_body")
            options = self.policies.effective(provider, self.settings())
            pid = str(cfg.get("id") or "")
            if options is None or retreat.skip(retreat.CLAUDE) or not self.feature_ready("claude_cache", pid):
                return
            # tune 按需复制工具和内容块。完成后再提交，防止异常留下半套标记。
            updated = dict(payloads)
            done = marks.tune(updated, extra_body=extra_body, **options)
            if native_default:
                shared = BASE_RULES + "\n" + LEGEND if sort_prompt(self.config) else ""
                marks.support_prefixes(updated, done, shared, extra_body=extra_body,
                                       original_tools=payloads.get("tools"))
            payloads.update(updated)
            self.feature_used("claude_cache", pid)
            retreat.sent(retreat.CLAUDE)
            self.marked["requests"] += 1
            self.marked["history"] += int(done["history"] is not None)
        except Exception as e:
            self.marked["errors"] += 1
            # 即使白饭调整失败，也不能让 AstrBot 刚加的系统标记成为第 5 个。
            if native_default:
                try:
                    safe = marks.safe_native_default(payloads, extra_body)
                except Exception:
                    safe = False
                system = payloads.get("system") if isinstance(payloads, dict) else None
                if not safe and isinstance(system, list) and system and isinstance(system[-1], dict):
                    system[-1].pop("cache_control", None)
            if self.marked["errors"] <= 3:
                logger.warning(f"[白饭·缓存] 调整缓存标记时出错，本轮跳过白饭优化（{type(e).__name__}）")

    async def terminate(self):
        self.uninstall()

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------

    async def _route(self, event, req=None) -> tuple[str, str]:
        """固化本次选择，防止收到回复前切换默认模型导致串账。"""
        selected = event.get_extra("selected_provider")
        pid = selected if isinstance(selected, str) else ""
        model = getattr(req, "model", None)
        try:
            if pid:
                provider = self.context.get_provider_by_id(pid)
            else:
                getter = getattr(self.context, "get_using_provider_async", None)
                if getter is not None:
                    provider = await getter(umo=event.unified_msg_origin)
                else:
                    provider = self.context.get_using_provider(event.unified_msg_origin)
            cfg = getattr(provider, "provider_config", None) or {}
            pid = pid or cfg.get("id")
            if not model:
                try:
                    model = provider.get_model()
                except Exception:
                    pass
                model = model or cfg.get("model")
            if not pid or not model:
                meta = provider.meta()
                pid = pid or meta.id
                model = model or meta.model
        except Exception:
            # 没有本地提供商元数据时，仍可使用响应报告的实际模型与用量。
            pass
        return safe_id(pid), safe_id(model)

    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self.config.get("enabled", True):
            return
        pid, model = await self._route(event, req)
        if not self.config.get("enabled", True):
            return
        event.set_extra(ROUTE, (pid, model))
        # 被隐去的两个名字可能不对应同一条线路，不用它们判定前缀相同。
        sort_tools = True
        try:
            provider = self.context.get_provider_by_id(pid)
            sort_tools = self.policies.profile(provider) != "host"
        except Exception:
            pass
        # 开了动态预算时，发出去的历史从窗口起点开始。前缀诊断按实际要发的那一段比较，
        # 否则重新切过窗口的那一轮会被误报成前缀稳定。
        base = req
        if (rows := event.get_extra(recall.EXTRA_CUTS)) and isinstance(getattr(req, "contexts", None), list):
            base = _Window(req, 0)
            base.contexts = recall.strip(req.contexts, rows)
        view = _request_window(base, event.get_extra("bf_budget"), event.get_extra("bf_history_mode"))
        captured = self.prefix.capture(view, sort_tools=sort_tools)
        diagnostic = self.prefix.observe(
            view, event.unified_msg_origin,
            pid if pid != "（已隐藏）" else "", model if model != "（已隐藏）" else "", captured=captured,
        )
        event.set_extra(PREFIX, _diagnosis(diagnostic))
        # 未命中拆分：本轮临时现场的估算大小、历史窗口是否重切。只取数字和布尔值。
        temp = event.get_extra("bf_dynamic_tokens")
        shape = event.get_extra("bf_budget")
        event.set_extra(MISS, dict(
            temp=temp if type(temp) is int and 0 <= temp < 2**31 else None,
            recut=bool(isinstance(shape, dict) and shape.get("recut") is True and shape.get("messages")),
            extra=bool(event.get_extra("bf_has_image") or event.get_extra("bf_web_needed")),
            gap=self._gap(event.unified_msg_origin, pid, model),
            history=history if type(history := ((shape.get("used") or {}).get("history")
                                                if isinstance(shape, dict) else None)) is int else None,
        ))
        self.timeline.start(event, view, captured=captured)

    def _gap(self, *key):
        """同一会话、同一线路和型号离上一次请求多少秒。只在内存里记时间，头一次返回 None。"""
        now = time.time()
        last = self._last_request.pop(key, None)
        self._last_request[key] = now
        while len(self._last_request) > 512:
            self._last_request.pop(next(iter(self._last_request)))
        return max(now - last, 0) if last is not None else None

    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        """一条完成的模型回复占一个样本，完全没上报用量的也要占一条。"""
        if not self.config.get("enabled", True):
            return
        if getattr(resp, "is_chunk", False):
            self.timeline.chunk(event, resp)
            return
        turn = event.get_extra(ROUND)
        if isinstance(turn, dict) and "start" in turn and not turn.get("cache_bound"):
            self._scope_misses += 1
            self._scope_last = time.monotonic()
            self.scope_notice = self._binding_message()
        route = event.get_extra(ROUTE)
        if isinstance(route, tuple) and len(route) == 2:
            pid, requested = map(safe_id, route)
        else:
            pid, requested = await self._route(event, event.get_extra("provider_request"))
        if not self.config.get("enabled", True):
            return
        usage = parse_usage(resp)
        actual = safe_id(event.get_extra("baifan_actual_provider") or getattr(resp, "provider_id", None))
        # 同一轮的工具续请求不重复归因，只记这一轮的第一次回复。
        miss = event.get_extra(MISS)
        event.set_extra(MISS, None)
        self._collect(actual or pid, requested, usage, event.get_extra(PREFIX), "对话",
                      miss if isinstance(miss, dict) else None)
        self.timeline.response(event, resp, pid, requested, usage)

    def record_auxiliary(self, source, pid, requested, usage, *, elapsed_ms=None, first_ms=None):
        """只接收网关解析后的用量，不接触后台提示、正文或会话，也不再写入账本。"""
        if self.config.get("enabled", True):
            task = source if source in ("识图", "记忆整理", "做梦", "日程", "主动私聊", "分享", "签名",
                                        "空间", "空间文案", "吐槽", "点歌", "解签", "实验室", "竞技场", "模型竞技场",
                                        "决策", "反思") else "后台"
            self._collect(safe_id(pid), safe_id(requested), usage, None, task)
            self.timeline.append(task, pid, requested, usage, elapsed_ms=elapsed_ms, first_ms=first_ms)

    def _collect(self, pid, requested, usage, prefix, task, miss=None):
        tokens, cached = usage["input"], usage["cached"]
        diagnosis = _diagnosis(prefix)
        self.recent.append({
            "temp": miss["temp"] if miss else None,
            "cause": _cause(diagnosis, miss["recut"], _expired(miss, usage)) if miss else "",
            "ts": time.time(), "provider": pid or "未知",
            "model": usage["model"] or requested or "未知",
            "modelSource": "response" if usage["model"] else ("request" if requested else "unknown"),
            "input": tokens, "cached": cached, "output": usage["output"], "write": usage["write"],
            "ratio": cached / tokens if tokens and cached is not None else None,
            "source": usage["source"], "prefix": diagnosis, "task": task,
        })

    def snapshot(self) -> dict:
        """仅导出有界的数字、枚举与安全模型标识。逐轮记录从旧到新。"""
        rows = deepcopy(list(self.recent))
        prefix = dict.fromkeys(STATES, 0)
        groups = {}
        for row in reversed(rows):
            prefix[row["prefix"]["state"]] += 1
            groups.setdefault((row["provider"], row["model"]), []).append(row)
        models = [
            {"provider": pid, "model": model, **_summary(items)}
            for (pid, model), items in groups.items()
        ]
        models.sort(key=lambda item: -item["requests"])
        return {
            "enabled": bool(self.config.get("enabled", True)),
            "native": self._native_cls is not None and self._native_cls.__dict__.get(HOOK) is self._patched,
            "limit": self.recent.maxlen, "summary": _summary(rows),
            "models": models, "recent": rows, "prefix": prefix,
        }

    def report(self) -> str:
        data = self.snapshot()
        if not data["enabled"]:
            head = "缓存优化和统计已关闭，之前的记录仍保留。"
        elif not data["native"]:
            reason = self.state if self._native_cls is None else "未生效"
            head = f"通用缓存统计已开启。Claude 标记{reason}。"
        else:
            s = self.settings()
            sys_ttl = "1 小时" if s["system_ttl"] == "1h" else "5 分钟"
            his_ttl = "1 小时" if s["history_ttl"] == "1h" and s["system_ttl"] == "1h" else "5 分钟"
            head = f"通用缓存统计已开启。Claude 标记已装上。人设缓存 {sys_ttl}，对话历史" + (f"缓存 {his_ttl}" if s["history"] else "不缓存") + "。"
            if self.policies.entries:
                head += "以上为默认值，已单独设置的线路按缓存中心的配置执行。"
            if self.policies.notice:
                head += self.policies.notice
            head += "已有标记占用名额或限制时长时，会缩短或跳过本次标记。"
        lines = ["🧊 " + head, "白饭提示词使用" + ("优化排序。" if sort_prompt(self.config) else "原始顺序。")]
        if notice := self._scope_message():
            lines.append(notice)
        if self.marked["requests"]:
            lines.append(
                f"重启后处理了 {self.marked['requests']} 个发给 Claude 的请求，"
                f"其中 {self.marked['history']} 个给对话历史打上了标记。"
            )
        if self.marked["errors"]:
            lines.append(f"有 {self.marked['errors']} 次调整出错，已跳过当轮的白饭缓存优化。")
        for (name, pid), counts in self._notes.items():
            done = counts.get("applied", 0)
            missed = [f"{_NOTE_LABELS[code]} {n} 次" for code, n in counts.items() if code != "applied"]
            lines.append(f"「{_FEATURE_NAMES[name]}」{pid}：带上 {done} 次"
                         + ("；没带上：" + "，".join(missed) if missed else "") + "。")
        now = time.monotonic()
        for name, label in _FEATURE_NAMES.items():
            paused = sum(1 for (key, _), until in self._rejected.items() if key == name and until > now)
            if paused and name == "gpt_marks":
                lines.append(f"「{label}」在 {paused} 条线路上用不了，已退回四个断点，6 小时后再试一轮，再不行就停到下次重载。")
            elif paused:
                lines.append(f"「{label}」在 {paused} 条线路上被接口拒绝，已暂停。首次暂停 6 小时后再试一轮，再被拒就停到下次重载。")
        rows = data["recent"]
        if not rows:
            lines.append(f"还没有模型回复记录。仅保留最近 {data['limit']} 次模型响应，重启后清零。")
            return "\n".join(lines)
        # 后台任务每次内容都不同，本来就难命中。先看对话，再看合计。
        for label, chat in (("对话", True), ("后台", False)):
            subset = [row for row in rows if (row["task"] == "对话") == chat]
            if chat and len(subset) > 20:
                lines.append(_line("最近 20 次对话", _summary(subset[-20:])))
            if subset:
                lines.append(_line(label, _summary(subset)))
            if chat and (split := _breakdown(rows)):
                lines.append(split)
        lines.append(_line("全部模型", data["summary"]))
        for item in data["models"][:6]:
            lines.append(_line(f"{item['provider']} / {item['model']}", item))
        if len(data["models"]) > 6:
            lines.append(f"另有 {len(data['models']) - 6} 组模型，可在面板查看。")
        row = rows[-1]
        ago = int(time.time() - row["ts"])
        when = f"{ago // 60} 分钟前" if ago >= 60 else "刚刚"
        lines.append(
            f"最后一次（{when}，{row['provider']} / {row['model']}）"
            f"输入 {_number(row['input'])}，读缓存 {_number(row['cached'])}，输出 {_number(row['output'])}。"
        )
        lines.append(f"仅保留最近 {data['limit']} 次对话和后台模型响应。命中率按同时上报输入与读缓存的样本加权，未上报不算零。")
        return "\n".join(lines)

    async def cmd_cache(self, event: AstrMessageEvent):
        """查看各模型的缓存用量与 Claude 的缓存标记状态（管理员）。"""
        if not is_admin(event):
            yield event.plain_result("这个指令只有管理员能用。")
            return
        yield event.plain_result(self.report())
