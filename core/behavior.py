"""2.4.0 新功能的公共地基：开关、人格键、设置读取、当日计数和八个挂钩。

决策、未完话题、角色成长、自我反思、主动联系候选都只通过这里接进原有流程。原文件在对应位置
各调一次本文件的函数；没有注册者或新功能全部关闭时，这些函数直接返回，不读写数据库、不调用模型，
提示词与 2.3.2 逐字节相同。

挂钩在功能模块导入时用 hook() 注册，元素是 (功能名, 函数)。功能名为 None 的总是调用，否则只在
该功能开启时调用。注册者自己出错只记一次故障，不影响原流程。
"""

from __future__ import annotations

import copy
import inspect
import json
import time
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import logger

from .memory import GROUP_DATA, PRIVATE_DATA
from .util import day_str
from .usage import unpriced

FEATURES = ("decision", "topics", "growth", "reflect", "queue")

# 挂钩注册表，签名见交付说明。sess、ctx 是下面的 Scene。
TEMP_BLOCKS: list = []     # async (host, ctx) -> list[块]，块是 chat.budget.Piece，可用 block() 生成
STABLE_TAIL: list = []     # (host, sid, persona) -> str
SUMMARY_RULES: list = []   # (host, sess) -> str
SUMMARY_COMMIT: list = []  # (host, tx, sess, parsed, ctx) -> None，parsed["ops"] 可原地取走自己的操作
TICKERS: list = []         # async (host, now) -> None
ON_MESSAGE: list = []      # (host, sess, p, msg_id, now) -> None，同步且便宜
ON_BOT_SENT: list = []     # (host, sid, msg_id, kind, now) -> None，kind 为 reply / reach / share
ON_FORGET: list = []       # (tx, mids, texts, *, subject) -> None；旧挂钩不接收 subject
LINK_GONE: dict = {}       # owner → (db, oid) -> bool：引用的记忆没了（不是经 /忘记 删的），这条说的是不是用户让忘掉的事
SUMMARY_CATS: dict = {}    # 功能名 → 整理回包里归它认领的分类（这类 add 不要求 text），见 summary_cats


def hook(registry: list, feature: str | None = None):
    """注册挂钩。用法：@behavior.hook(behavior.TEMP_BLOCKS, "topics")。"""
    if feature is not None and feature not in FEATURES:
        raise ValueError(feature)

    def register(fn):
        registry.append((feature, fn))
        return fn
    return register


@dataclass(frozen=True)
class Scene:
    """挂钩拿到的本轮情况。private_ok 为 False 时，scope='private' 的内容一律不能用。"""

    sid: str               # g:群号 / p:QQ
    uid: str               # 发言人或对象 QQ；整理和后台场合为空
    is_group: bool
    persona: str           # persona_key()
    now: float
    umo: str
    private_ok: bool       # 私聊为 True；群聊同 prompt 里的私聊记忆闸门（memory.private_in_group 等）
    text: str = ""         # 本轮对方说的话（TEMP_BLOCKS、ON_MESSAGE）
    chime: bool = False    # 本轮是她自己插话或续聊
    state: object = None   # 原有的 Sess
    event: object = None   # 本轮宿主事件（只有 TEMP_BLOCKS 有），读决策结论 baifan_decision 用


# ----------------------------------------------------------------------
# 设置
# ----------------------------------------------------------------------

_SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "settings_schema.json").read_text("utf-8"))
_NEW = {
    "decision": None, "topics": None, "growth": None, "reflect": None,
    "reach": ("queue", "level", "group"),
    "bill": ("memory_daily_cost", "reflect_daily_cost", "reach_daily_cost"),
    # 生活与日程增强、消息撤回：这两组是 2.3.2 就有的，只认新增的几项。
    "life": ("state_effects", "state_sim", "sleep_mode", "sleep_delay", "sleep_exempt", "sleep_admin_exempt"),
    "context": ("recall_cancel",),
}
_SPEC = {(group, key): spec for group, keys in _NEW.items()
         for key, spec in _SCHEMA[group]["items"].items() if keys is None or key in keys}
# 选项在面板上是中文，模块里用代号。
_CODES = {
    ("decision", "mode"): {"关闭": "off", "规则判断": "rule", "混合判断": "hybrid", "智能判断": "model",
                           "主模型判断": "main"},
    ("growth", "review"): {"手动": "manual", "半自动": "semi", "全自动": "auto"},
    ("reflect", "every"): {"每周": "weekly", "每天": "daily", "每12小时": "12h", "每6小时": "6h"},
    ("reach", "level"): {"自定义": "custom", "高冷": "cold", "慢热": "slow", "自然": "natural", "主动": "active",
                         "黏人": "clingy"},
    ("life", "sleep_mode"): {"只停主动联系": "no_reach", "完全不回": "silent", "只回被@的": "called",
                             "私聊照常回": "private", "晚点再回": "delay", "会被叫醒": "wake"},
}
# 运行时范围。面板滑块只是方便调节，手填越界时按这里收回。None 表示不设上限。
_RANGES = {
    ("decision", "context_tokens"): (0, 4000), ("decision", "timeout"): (2, 30),
    ("decision", "daily_calls"): (0, None), ("decision", "daily_cost"): (0, None),
    ("decision", "merge_window"): (0, 15), ("decision", "share_cap"): (5, 60),
    ("decision", "topic_repeat"): (1, 10), ("decision", "log_days"): (1, 30),
    ("topics", "max_asks"): (1, 5), ("topics", "expire_days"): (3, 180), ("topics", "inject_max"): (0, 5),
    ("growth", "min_evidence"): (1, 10), ("growth", "summary_chars"): (100, 800), ("growth", "decay_days"): (7, 180),
    ("reflect", "min_messages"): (20, 500), ("reflect", "daily_calls"): (1, 12),
    ("bill", "memory_daily_cost"): (0, None), ("bill", "reflect_daily_cost"): (0, None),
    ("bill", "reach_daily_cost"): (0, None),
    ("life", "sleep_delay"): (5, 120),
}
_SWITCH = {"decision": ("decision", "mode"), "topics": ("topics", "enabled"), "growth": ("growth", "enabled"),
           "reflect": ("reflect", "enabled"), "queue": ("reach", "queue")}


def setting(brain, group: str, key: str):
    """读一项 2.4.0 新设置：类型不对用默认值，数值收进范围，选项换成代号（思考档位仍是中文）。"""
    spec = _SPEC[(group, key)]
    default = spec["default"]
    # 离线检查里的简化 Brain 没有配置读取，按默认值（全关、不限）处理。
    read = getattr(brain, "c", None)
    value = read(group, key, default) if read else default
    kind = spec["type"]
    if "options" in spec:
        value = value if value in spec["options"] else default
        return _CODES.get((group, key), {}).get(value, value)
    if kind == "bool":
        return value if type(value) is bool else default
    if kind in ("int", "float"):
        try:
            value = (int if kind == "int" else float)(value)
        except (TypeError, ValueError, OverflowError):
            value = default
        if value != value:
            value = default
        low, high = _RANGES.get((group, key), (None, None))
        if low is not None:
            value = max(value, low)
        if high is not None:
            value = min(value, high)
        return value
    if kind == "list":
        return [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else []
    return str(value or "").strip()


def ready(brain) -> bool:
    """新表已建好。升级前备份失败或建表失败时为 False，新功能一律当作关闭。"""
    return bool(getattr(getattr(brain, "db", None), "behavior_ready", False))


def enabled(brain, feature: str) -> bool:
    if feature not in _SWITCH:
        raise ValueError(feature)
    if not ready(brain):
        return False
    value = setting(brain, *_SWITCH[feature])
    return value != "off" if feature == "decision" else bool(value)


def any_enabled(brain) -> bool:
    return any(enabled(brain, f) for f in FEATURES)


def state(brain) -> dict:
    """面板读取：新表是否可用、没建成的原因、各功能开关。"""
    db = getattr(brain, "db", None)
    return dict(ready=ready(brain), note=str(getattr(db, "behavior_note", "") or ""),
                features={f: enabled(brain, f) for f in FEATURES})


# ----------------------------------------------------------------------
# 人格键
# ----------------------------------------------------------------------

_PERSONA_TTL = 30.0
_PENDING = object()


def _settle(value):
    """宿主的 get_default_persona_v3 声明为协程，但只读内存配置、从不挂起，在这里直接跑完。

    真的挂起了（以后的宿主改成查库）就放弃这一次，返回 _PENDING，由调用方沿用缓存。"""
    if not inspect.isawaitable(value):
        return value
    if not inspect.iscoroutine(value):
        if hasattr(value, "close"):
            value.close()
        return _PENDING
    try:
        value.send(None)
    except StopIteration as done:
        return done.value
    value.close()
    return _PENDING


def _persona_now(brain, umo, *, strict=False):
    getter = getattr(getattr(getattr(brain, "context", None), "persona_manager", None), "get_default_persona_v3", None)
    if getter is None:
        return ""
    try:
        persona = _settle(getter(umo or None))
    except Exception as exc:
        logger.debug("[白饭] 取人设编号失败：%s", type(exc).__name__)
        return None if strict else ""
    if persona is _PENDING or (strict and persona is None):
        return None
    name = persona.get("name") if isinstance(persona, dict) else getattr(persona, "name", "")
    return str(name or "")


def persona_key(brain, umo: str | None = None) -> str:
    """当前人设的编号：宿主按会话配置选出的默认人设名（与 llm.persona_prompt 同源），取不到为空串。

    不看对话里用 /persona 临时切换的人设，也不看人格工坊口吻和性格档位。同一会话 30 秒内复用结果。"""
    st = _state(brain)
    key = str(umo or "")
    now = time.monotonic()
    hit = st.personas.get(key)
    if hit and now - hit[0] < _PERSONA_TTL:
        return hit[1]
    value = _persona_now(brain, umo)
    if value is None:
        return hit[1] if hit else ""
    if key not in st.personas and len(st.personas) >= 512:
        st.personas.pop(min(st.personas, key=lambda ident: st.personas[ident][0]))
    st.personas[key] = (now, value)
    return value


# ----------------------------------------------------------------------
# 当日计数和分来源上限
# ----------------------------------------------------------------------

class _State:
    def __init__(self) -> None:
        self.personas: dict[str, tuple[float, str]] = {}
        self.counts: dict[str, dict[str, int]] = {}
        self.flushed = (0.0, "")


def _state(brain) -> _State:
    st = brain.__dict__.get("_behavior")
    if st is None:
        st = brain.__dict__["_behavior"] = _State()
    return st


def _today(brain, now=None) -> str:
    return day_str(time.time() if now is None else now, brain.tz_hours)


def count(brain, name: str, n: int = 1) -> None:
    """今日计数，只在内存累加。flush 定时合并落盘。"""
    bucket = _state(brain).counts.setdefault(_today(brain), {})
    bucket[name] = bucket.get(name, 0) + int(n)


def _merge_days(db, pending) -> None:
    with db.transaction():
        for day, items in pending.items():
            key = "bhv:day:" + day
            try:
                old = json.loads(db.kv_get(key) or "{}")
            except ValueError:
                old = {}
            old = old if isinstance(old, dict) else {}
            for name, n in items.items():
                old[name] = int(old.get(name, 0) or 0) + n
            db.kv_set(key, json.dumps(old, ensure_ascii=False, sort_keys=True))


async def flush(brain) -> None:
    """把内存计数合并写进 kv bhv:day:<日期>。新功能全关时不写。"""
    st = _state(brain)
    st.flushed = (time.monotonic(), _today(brain))
    if not st.counts:
        return
    if not ready(brain) or not any_enabled(brain):
        st.counts.clear()
        return
    pending, st.counts = st.counts, {}
    try:
        await brain.db.run(_merge_days, brain.db, pending)
    except Exception as exc:
        for day, items in pending.items():
            bucket = st.counts.setdefault(day, {})
            for name, n in items.items():
                bucket[name] = bucket.get(name, 0) + n
        logger.warning(f"[白饭] 行为统计未能落盘：{type(exc).__name__}")


# 来源名 → (调用次数上限设置, 当日费用上限设置)。费用按账单单价、旧日账 usage 表估算。
_LIMITS = {
    "决策": (("decision", "daily_calls"), ("decision", "daily_cost")),
    "反思": (("reflect", "daily_calls"), ("bill", "reflect_daily_cost")),
    "记忆整理": (None, ("bill", "memory_daily_cost")),
    "主动私聊": (None, ("bill", "reach_daily_cost")),
}
# 按「轮」计次数的来源：来源名 → (brain, 日期) -> 这天一轮里多调的次数。反思一轮按群聊、私聊分两次调用，
# 「每天最多反思几次」数的是轮，算上限和面板显示的次数都从调用次数里扣掉这些。由功能模块导入时登记，
# 登记的函数只读内存（反思模块自己的当日计数），和下面的内存账一样不在事件循环上查表。
ROUND_EXTRA: dict = {}


def _calls(brain, source: str, calls, day: str) -> int:
    extra = ROUND_EXTRA[source](brain, day) if source in ROUND_EXTRA else 0
    return max(int(calls or 0) - extra, 0)


def _fill(db, day: str) -> dict:
    """（同步）把当天各来源用量读进内存账。和 db.add_usage 同一把锁，读完到放好之间不会漏记或重记。"""
    with db._lock:
        rows = {}
        for r in db.usage_by_source(day):
            io, ic, out = (int(r[k] or 0) for k in ("io", "ic", "o"))
            priced = db.priced_totals(day, r["source"])
            rows[r["source"]] = (int(r["calls"] or 0), *unpriced(io, ic, out, priced))
        tally = db.__dict__["_usage_tally"] = {"day": day, "rows": rows}
    return tally


async def warm(brain, now: float | None = None) -> None:
    """后台每 30 秒那一轮在线程里先把当天的内存账读好，task_over 在事件循环上只读内存。"""
    day = _today(brain, now)
    tally = brain.db.__dict__.get("_usage_tally")
    if tally is None or tally.get("day") != day:
        await brain.db.run(_fill, brain.db, day)


def _spent(brain, day) -> dict:
    """今日各来源的调用次数和估算费用。只在设了上限时才看，读的是内存账（db.add_usage 同步记一笔）。
    当天的账平时由后台那一轮在线程里读好；刚启动、刚过零点、后台还没轮到时才同步读一次表（按日期索引）。
    按轮计次数的来源（ROUND_EXTRA）扣掉一轮里多调的次数。"""
    db = brain.db
    tally = db.__dict__.get("_usage_tally")
    if tally is None or tally.get("day") != day:
        tally = _fill(db, day)
    return {source: (_calls(brain, source, v[0], day), v[4] + brain.cost(v[1], v[2], v[3]))
            for source, v in list(tally["rows"].items())}


def task_over(brain, task: str, *, pending: int = 0) -> bool:
    """这个来源今天是否已到次数或费用上限。上限都为 0 时不查库。"""
    limits = _LIMITS.get(task)
    if not limits:
        return False
    calls_cap = setting(brain, *limits[0]) if limits[0] else 0
    cost_cap = setting(brain, *limits[1])
    if calls_cap <= 0 and cost_cap <= 0:
        return False
    calls, cost = _spent(brain, _today(brain)).get(task, (0, 0.0))
    if calls_cap > 0 and calls + pending >= calls_cap:
        return True
    return cost_cap > 0 and cost >= cost_cap


async def today(brain) -> dict:
    """面板今日统计：本地计数、各来源调用与费用、是否到上限、新表状态。只读。"""
    day = _today(brain)
    counts = {}
    if ready(brain):
        try:
            counts = json.loads(await brain.db.run(brain.db.kv_get, "bhv:day:" + day) or "{}")
        except ValueError:
            counts = {}
    for name, n in _state(brain).counts.get(day, {}).items():
        counts[name] = int(counts.get(name, 0) or 0) + n
    await warm(brain)
    used = _spent(brain, day)
    tasks = {}
    for source in _LIMITS:
        calls, cost = used.get(source, (0, 0.0))
        tasks[source] = dict(calls=calls, cost=cost, over=task_over(brain, source))
    return dict(day=day, counts=counts, tasks=tasks, **state(brain))


def diagnostic_tasks(brain, umo) -> list[tuple]:
    """「模型诊断」里补上已开启的决策和反思两条通道。关闭时不列，输出与 2.3.2 相同。"""
    rows = []
    for feature, source, label, group in (("decision", "决策", "群聊决策", "decision"),
                                          ("reflect", "反思", "自我反思", "reflect")):
        if enabled(brain, feature):
            pid = setting(brain, group, "provider_id")
            rows.append((source, label, pid, umo, "指定" if pid else "跟随分流，参考默认"))
    return rows


# ----------------------------------------------------------------------
# 挂钩调用点。原文件各加一行调用下面的函数。
# ----------------------------------------------------------------------

def _fault(host, fn, exc) -> None:
    name = getattr(fn, "__qualname__", "挂钩")
    metrics = getattr(host, "metrics", None)
    if metrics is not None:
        metrics.faults["行为挂钩"] += 1
    logger.warning(f"[白饭] 行为挂钩 {name} 出错：{type(exc).__name__}")


def _active(host, registry) -> list:
    if not registry or not any_enabled(host):
        return []
    return [fn for feature, fn in registry if feature is None or enabled(host, feature)]


def block(text: str, kind: str = "memory", tag: str = ""):
    """给 TEMP_BLOCKS 用的可选块，和 prompt 里 blocks.put(..., required=False) 相同，参与动态预算裁剪。"""
    from .chat.budget import Piece
    return Piece(kind, lambda n, text=text: text, required=False, tag=tag)


async def temp_blocks(host, event, sid: str, uid: str, now: float, chime: bool, text: str) -> list:
    """prompt.inject 组装当轮临时块时调用，结果并在人格档位提示之前。"""
    hooks = _active(host, TEMP_BLOCKS)
    if not hooks:
        return []
    from .chat.budget import Piece
    group = sid.startswith("g:")
    # 和 inject 里私聊记忆进群的闸门同一口径：本人直接对她说、没指向别人、开了 private_in_group、私聊仍开放。
    private_ok = not group or (not chime and not event.get_extra("bf_addressed_others")
                               and host.cb("memory", "private_in_group", False)
                               and await host._private_open(event, uid))
    umo = str(event.unified_msg_origin or "")
    ctx = Scene(sid, uid, group, persona_key(host, umo), now, umo, bool(private_ok), text, chime, host.get_sess(sid), event)
    out = []
    for fn in hooks:
        try:
            items = await fn(host, ctx)
        except Exception as exc:
            _fault(host, fn, exc)
            continue
        for item in items or ():
            out.append(item if isinstance(item, Piece) else block(str(item)))
    return out


def _tail_parts(host, hooks, sid: str, persona: str) -> list[str]:
    parts = []
    for fn in hooks:
        try:
            parts.append(str(fn(host, sid, persona) or "").strip())
        except Exception as exc:
            _fault(host, fn, exc)
    return parts


async def stable_tail(host, rules: str, sid: str, umo: str) -> str:
    """系统规则末尾接全局成长摘要。只应在审核生效时变化，否则同群缓存前缀会失效。
    注册者是同步的，缓存没命中时要读库，所以放到线程里跑，后台长事务占着库时不卡事件循环。"""
    hooks = _active(host, STABLE_TAIL)
    if not hooks:
        return rules
    persona = persona_key(host, umo)
    try:
        parts = [rules] + await host.db.run(_tail_parts, host, hooks, sid, persona)
    except Exception as exc:  # 库正在关闭之类：和单个注册者出错一样，只记故障，规则照原样
        _fault(host, stable_tail, exc)
        return rules
    return "\n".join(p for p in parts if p)


def _summary_scene(host, sid, sess) -> Scene:
    group = sid.startswith("g:")
    return Scene(sid, "" if group else sid[2:], group, persona_key(host, sess.umo), time.time(), sess.umo,
                 not group, state=sess)


def _rules(host, hooks, ctx) -> list[str]:
    extra = []
    for fn in hooks:
        try:
            text = str(fn(host, ctx) or "").strip()
        except Exception as exc:
            _fault(host, fn, exc)
            continue
        if text:
            extra.append(text)
    return extra


async def summary_rules(host, sid: str, sess, prompt: str, backfill: bool = False) -> str:
    """给记忆整理的规则段末尾追加说明，放在各段资料之前，固定规则仍在提示词最前面。历史补整理不加。
    注册者同步读库（话题列已有的），放到线程里跑，不卡事件循环。"""
    hooks = [] if backfill else _active(host, SUMMARY_RULES)
    if not hooks:
        return prompt
    ctx = _summary_scene(host, sid, sess)
    try:
        extra = await host.db.run(_rules, host, hooks, ctx)
    except Exception as exc:
        _fault(host, summary_rules, exc)
        return prompt
    if not extra:
        return prompt
    head, mark, tail = prompt.partition(PRIVATE_DATA if sid.startswith("p:") else GROUP_DATA)
    return head + "\n" + "\n".join(extra) + mark + tail


def summary_cats(host, backfill: bool = False) -> tuple:
    """解析整理回包时交给功能模块认领的分类。新功能全关、补整理时为空，解析与 2.3.2 相同。"""
    if backfill or not SUMMARY_CATS or not any_enabled(host):
        return ()
    return tuple(cat for feature, cats in SUMMARY_CATS.items() if enabled(host, feature) for cat in cats)


def summary_commit(host, sid: str, ops: list, ctx: dict, backfill: bool = False) -> list:
    """在整理页的事务里、截断和写记忆之前调用。注册者从 parsed["ops"] 原地取走自己的操作并落库。

    每个注册者各占一个保存点，出错只撤回它自己的写入；它对操作列表的改动（取走、追加）也一并还原，
    免得库里撤回了、追加的记忆操作却照样写进去。返回剩下交给 apply_ops 的操作。"""
    hooks = [] if backfill else _active(host, SUMMARY_COMMIT)
    if not hooks:
        return ops
    sess = _summary_scene(host, sid, host.get_sess(sid))
    parsed = {"ops": list(ops)}
    for fn in hooks:
        before = copy.deepcopy(parsed["ops"])
        try:
            with host.db.transaction():
                fn(host, host.db, sess, parsed, ctx)
        except Exception as exc:
            parsed["ops"] = before
            _fault(host, fn, exc)
    return parsed["ops"]


async def tick(host, now: float, background: bool = False) -> None:
    """后台循环每 30 秒一次：到点合并计数，再逐个跑定时挂钩（同名同时只跑一份）。"""
    if not ready(host):
        return
    await warm(host, now)
    st = _state(host)
    if st.counts and (time.monotonic() - st.flushed[0] >= 600 or st.flushed[1] != _today(host, now)):
        await flush(host)
    for fn in _active(host, TICKERS):
        await host._job("行为·" + getattr(fn, "__name__", "定时"), fn, host, now, background=background)


def on_message(host, sid: str, uid: str, p, msg_id: int, now: float, umo: str) -> None:
    """群聊、私聊消息落库后立刻调用，在合并等待和开口判断之前。同步、不等待。"""
    social = getattr(host, "social250", None)
    if social is not None:
        try:
            social.observe_consent(sid, uid, p, msg_id, now, umo)
        except Exception as exc:
            _fault(host, social.observe_consent, exc)
    read = getattr(host, "cb", None)
    if uid and read and (read("basic", "restore_judge", False) or read("basic", "relearn_judge", False)):
        # 两项放宽类的判断（默认都关着）：只看本人对它说的话
        from . import judge_more
        directed = not sid.startswith("g:") or bool(getattr(p, "at_bot", False) or getattr(p, "reply_is_bot", False))
        host.spawn(judge_more.heard(host, sid, uid, getattr(p, "text", ""), int(msg_id or 0), now, directed))
    hooks = _active(host, ON_MESSAGE)
    if not hooks:
        return
    group = sid.startswith("g:")
    sess = Scene(sid, uid, group, persona_key(host, umo), now, str(umo or ""), not group,
                 str(getattr(p, "text", "") or ""), False, host.get_sess(sid))
    for fn in hooks:
        try:
            fn(host, sess, p, msg_id, now)
        except Exception as exc:
            _fault(host, fn, exc)


def bot_sent(host, sid: str, msg_id: int, kind: str, now: float) -> None:
    """机器人消息落库后调用。kind：reply 正常回复（含插话），reach 主动私聊，share 群里主动分享。"""
    for fn in _active(host, ON_BOT_SENT):
        try:
            fn(host, sid, msg_id, kind, now)
        except Exception as exc:
            _fault(host, fn, exc)


def forgotten(db, mids: list[int], texts: list[str], *, subject: str = "") -> None:
    """/忘记 和面板遗忘的同一事务里调用。不看开关：功能关掉后，以前留下的数据也要跟着清。

    只有这条路（用户让忘）才作废条目：先按关联的记忆编号作废话题、候选、成长条目并清掉链接，再交给各模块按原文
    比对。整理模型、做梦删记忆不走这里，只在每日清理和启动时解除关联（db.behavior_sweep）。"""
    if getattr(db, "journey260", None):
        # 成长档案使用原有 kv 表，与旧行为模块的迁移状态无关。
        from .journey_store260 import forgotten as forget_journey
        forget_journey(db, mids, texts, subject=subject)
    if not getattr(db, "behavior_ready", False):
        return
    try:
        with db.transaction():
            db.behavior_unlink(mids)
    except Exception as exc:
        logger.warning(f"[白饭] 遗忘级联出错：{type(exc).__name__}")
    for _, fn in ON_FORGET:
        try:
            with db.transaction():
                # 旧挂钩仍只接收三个位置参数。主体来自本次已授权的记忆，不能按同文反查最后一个人。
                extra = {"subject": subject} if "subject" in inspect.signature(fn).parameters else {}
                fn(db, list(mids), list(texts), **extra)
        except Exception as exc:
            logger.warning(f"[白饭] 行为挂钩 {getattr(fn, '__qualname__', '挂钩')} 出错：{type(exc).__name__}")


# ----------------------------------------------------------------------
# 每日清理与升级前备份
# ----------------------------------------------------------------------

def _expiry_args(brain, now, keep):
    days = min(setting(brain, "decision", "log_days"), max(int(keep), 1))
    return now, days, _today(brain, now - 60 * 86400)


def link_gone(db, owner: str, oid: int) -> bool:
    """db.behavior_sweep 用：这条话题、候选或成长条目引用的记忆已不在库里，它的内容是不是用户让忘掉的事。
    比对出错时按「是」处理，宁可少记。"""
    fn = LINK_GONE.get(owner)
    if fn is None:
        return False
    try:
        return bool(fn(db, int(oid)))
    except Exception as exc:
        logger.warning(f"[白饭] 遗忘比对 {owner} 出错：{type(exc).__name__}")
        return True


def purge(brain, now: float, keep: int) -> None:
    """后台每日清理的同一事务里调用（同步）。表是空的就什么都不改。

    到期的删完，再把指向已不存在记忆的链接清掉（是被忘的那件事的条目作废，留到下一次清理时删）。"""
    if ready(brain):
        db = brain.db
        db.behavior_purge(*_expiry_args(brain, now, keep))
        db.behavior_sweep(lambda owner, oid: link_gone(db, owner, oid))


def expired(brain, stamp: float, keep: int, digest) -> list[str]:
    """自动化面板「过期记录清理」预览和执行前的复核：到期行并进同一个摘要，只列出有到期行的表。"""
    labels = []
    if not ready(brain):
        return labels
    db = brain.db
    scope = db.behavior_expiry(*_expiry_args(brain, stamp, keep))
    for table, label, where, args in scope:
        total = 0
        for row in db._conn.execute(f"SELECT rowid,* FROM {table} WHERE {where} ORDER BY rowid", args):
            if not total:
                digest.update(table.encode())
            digest.update(repr(tuple(row)).encode())
            total += 1
        if total:
            labels.append(f"{label} {total} 条")
    return labels


def _has_schema(path: Path) -> bool:
    import sqlite3
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bf_mem_links'").fetchone() is not None
    finally:
        conn.close()


def before_open(root, config, folder) -> None:
    """2.4.0 第一次打开 2.3.2 的库、建新表之前，用现有整库备份做一份「before」备份。

    新装（还没有库）或已建过新表的不做。备份失败就记下原因：这次不建新表，新功能保持关闭，
    原有功能照常；下次启动再试。恢复事务进行中时不另做（恢复本身已留了 before 备份）。"""
    from .db import BEHAVIOR_HOLD
    path = Path(folder) / "baifan_chat.db"
    key = str(path.resolve())
    BEHAVIOR_HOLD.pop(key, None)
    try:
        if not path.exists() or _has_schema(path):
            return
    except Exception as exc:
        BEHAVIOR_HOLD[key] = f"升级前无法读取数据库（{type(exc).__name__}），新功能保持关闭。"
        logger.warning("[白饭] %s", BEHAVIOR_HOLD[key])
        return
    from ..panel import vault
    if not vault._LOCK.acquire(timeout=15):
        BEHAVIOR_HOLD[key] = "升级前备份正被其他备份任务占用，新功能保持关闭，下次启动重试。"
        logger.warning("[白饭] %s", BEHAVIOR_HOLD[key])
        return
    try:
        home = vault._home(root)
        if (home / "transaction").exists():
            return
        started = time.monotonic()
        vault._create(root, config, home, "before")
        logger.info(f"[白饭] 启用自主行为数据表前已做整库备份（{time.monotonic() - started:.1f} 秒），可在「备份与恢复」找到。")
    except Exception as exc:  # noqa: BLE001 - 原因只给固定说明，不带路径和配置
        reason = str(exc) if isinstance(exc, vault.PanelError) else type(exc).__name__
        BEHAVIOR_HOLD[key] = (f"升级前整库备份未完成（{reason}），新功能保持关闭，原有功能照常。"
                              "请检查磁盘空间和 cryptography 依赖后重载。")
        logger.warning("[白饭] %s", BEHAVIOR_HOLD[key])
    finally:
        vault._LOCK.release()
