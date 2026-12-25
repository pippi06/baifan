"""自主行为页（2.4.0）：新功能总览、智能决策设置、行为日志、一键开启、锁定和预设联动。

读操作在事件循环上查（今日统计要 await）；写操作经 configuration() 进设置锁，改设置一律走
_apply，备份、校验、修改历史和「下一轮生效」都沿用原路径。

一键开启和预设联动的「恢复」记录、锁定名单存在数据目录的 behavior_links.json，不改 presets.json
的格式，降回 2.3.2 时这个文件会被忽略。升级上来的用户不会被自动套用联动：只有主动切换消费档位或
点「一键开启」时才改这些设置。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..core import behavior, tells
from ..live_settings import NEXT_KEYS
from .common import PanelError, redact
from .configuration import _FIELDS, _HELP, _KEY, _apply, _check_value, _encoded, _get, _provider_ids, _replace_bytes

# 2.4.0 新增的 35 项，按设置表顺序。
# 「自主行为」页只管 2.4.0 的五个功能的 35 项；生活睡眠和撤回取消（life、context 组）在 behavior._SPEC 里但不属于本页。
KEYS = tuple(k for k in _FIELDS if tuple(k.split(".")) in behavior._SPEC and k.split(".")[0] not in ("life", "context"))

# 本页也管、但不算「五个功能」的项：生活增强（生活状态标签）和撤回取消（总览开关）。只拿来显示和修改，
# 其中 state_effects、state_sim 进预设联动和一键开启；睡眠策略和撤回不联动。
EXTRA = ("context.recall_cancel", "life.state_effects", "life.state_sim", "life.sleep_mode", "life.sleep_delay",
         "life.sleep_admin_exempt", "life.sleep_exempt")

# 计划第九节，按现有五档从低到高。「生活模拟」一列只联动状态影响和数值模拟；其余没写的项（睡眠策略、决策模型等）一律不动。
LINKS = {
    "cost-min": {"decision.mode": "规则判断", "decision.context_tokens": 0, "topics.enabled": True,
                 "topics.follow_up": False, "topics.inject_max": 1, "growth.enabled": False,
                 "reflect.enabled": False, "reach.queue": False,
                 "life.state_effects": False, "life.state_sim": False},
    "cost-low": {"decision.mode": "混合判断", "decision.context_tokens": 500, "topics.enabled": True,
                 "topics.follow_up": True, "topics.inject_max": 2, "growth.enabled": True, "growth.min_evidence": 4,
                 "reflect.enabled": True, "reflect.every": "每周", "reach.queue": True, "reach.level": "慢热",
                 "life.state_effects": False, "life.state_sim": False},
    "cost-mid": {"decision.mode": "混合判断", "decision.context_tokens": 1000, "topics.enabled": True,
                 "topics.follow_up": True, "topics.inject_max": 2, "growth.enabled": True, "growth.min_evidence": 3,
                 "reflect.enabled": True, "reflect.every": "每天", "reach.queue": True, "reach.level": "自然",
                 "life.state_effects": True, "life.state_sim": False},
    "cost-high": {"decision.mode": "智能判断", "decision.context_tokens": 2000, "topics.enabled": True,
                  "topics.follow_up": True, "topics.inject_max": 2, "growth.enabled": True, "growth.min_evidence": 2,
                  "reflect.enabled": True, "reflect.every": "每12小时", "reach.queue": True, "reach.level": "主动",
                  "life.state_effects": True, "life.state_sim": True},
    "cost-max": {"decision.mode": "智能判断", "decision.context_tokens": 4000, "topics.enabled": True,
                 "topics.follow_up": True, "topics.inject_max": 2, "growth.enabled": True, "growth.min_evidence": 2,
                 "reflect.enabled": True, "reflect.every": "每6小时", "reach.queue": True, "reach.level": "黏人",
                 "life.state_effects": True, "life.state_sim": True},
}
# 一键开启的推荐组合：混合判断、未完话题、半自动成长、每日反思、自然档主动联系，以及状态影响（本地计算、不花钱）。
QUICK = {"decision.mode": "混合判断", "topics.enabled": True, "growth.enabled": True, "growth.review": "半自动",
         "reflect.enabled": True, "reflect.every": "每天", "reach.queue": True, "reach.level": "自然",
         "life.state_effects": True}
# 可以锁定的项：会被批量操作（切换档位、一键开启）改到的那些。
LOCKABLE = tuple(k for k in (*KEYS, *EXTRA) if any(k in v for v in (*LINKS.values(), QUICK)))
SWITCHES = ("decision.mode", "topics.enabled", "growth.enabled", "reflect.enabled", "reach.queue", "context.recall_cancel")
VERDICTS = ("REPLY", "IGNORE", "WAIT", "REACT", "JOIN", "FOLLOW_UP")

_FILE = "behavior_links.json"
_LIMIT = 64 * 1024
_ACTIONS = {"behavior_quick": set(), "behavior_quick_undo": set(), "behavior_lock": {"key", "locked"}}


def _require(ok, message="请核对提交的内容。"):
    if not ok:
        raise PanelError(message)


# ----------------------------------------------------------------------
# behavior_links.json
# ----------------------------------------------------------------------

def _empty():
    return {"format": 1, "locks": [], "preset": None, "quick": None}


def _changes_ok(values, after):
    return (type(values) is dict and type(after) is dict and values.keys() == after.keys()
            and values.keys() <= set(LOCKABLE))


def _valid(raw):
    _require(type(raw) is dict and raw.keys() == _empty().keys() and raw["format"] == 1)
    _require(type(raw["locks"]) is list and set(raw["locks"]) <= set(LOCKABLE)
             and len(set(raw["locks"])) == len(raw["locks"]))
    preset, quick = raw["preset"], raw["quick"]
    _require(preset is None or type(preset) is dict and preset.keys() == {"tag", "name", "values", "after"}
             and type(preset["tag"]) is str and type(preset["name"]) is str
             and _changes_ok(preset["values"], preset["after"]))
    _require(quick is None or type(quick) is dict and quick.keys() == {"values", "after"}
             and _changes_ok(quick["values"], quick["after"]))
    for record in (preset, quick):
        for key, value in ((record or {}).get("after") or {}).items():
            _check_value(key, value)
    return raw


def _path(brain):
    return Path(brain.data_dir) / _FILE


def load(brain):
    """读不到或内容异常时按空记录处理（不挡预设页），写入时会整份重写。"""
    path = _path(brain)
    try:
        if path.is_symlink() or path.exists() and path.stat().st_size > _LIMIT:
            return _empty(), b""
        raw = path.read_bytes()
    except FileNotFoundError:
        return _empty(), None
    except OSError:
        return _empty(), b""
    try:
        return _valid(json.loads(raw.decode("utf-8"))), raw
    except (ValueError, TypeError, RecursionError, PanelError):
        return _empty(), raw


def _write(brain, state):
    try:
        _replace_bytes(_path(brain), _encoded(state))
    except OSError:
        raise PanelError("自主行为记录写入失败，请检查插件数据目录。", "unavailable") from None


def _restore(brain, raw):
    try:
        if raw is None:
            _path(brain).unlink(missing_ok=True)
        else:
            _replace_bytes(_path(brain), raw)
    except OSError:
        pass


def tag(undo) -> str:
    """把一次预设切换的撤销记录压成短标记，联动记录凭它认领「是同一次切换」。"""
    return hashlib.sha256(_encoded(undo)).hexdigest()[:24]


# ----------------------------------------------------------------------
# 计算改动
# ----------------------------------------------------------------------

def field(key):
    spec = _FIELDS[key]
    return dict(key=key, name=spec["name"], type=spec["type"], options=spec.get("options", []), ui=_HELP[key],
                apply="next" if key in NEXT_KEYS else "reload")


def rows(cfg, values, locks):
    """一组目标值与当前已保存值的对照。锁定的项照列，但不会改。"""
    return [dict(field(k), before=_get(cfg, k), after=v, locked=k in locks)
            for k, v in values.items()]


def planned(cfg, values, locks):
    return {k: v for k, v in values.items() if k not in locks and _get(cfg, k) != v}


def _restorable(cfg, record):
    """只恢复之后没再被手动改过的项。"""
    if not record:
        return {}
    return {k: v for k, v in record["values"].items() if _get(cfg, k) == record["after"][k]}


def _relink(cfg, gone, other):
    """gone 这份恢复记录要作废了。有几项后来又被另一次批量操作改过，这次没轮到恢复；另一份记着的「改之前」
    正是 gone 改出来的值，得换成 gone 之前的，不然两边都点了恢复也回不到最初。返回换好的另一份。"""
    if not gone or not other:
        return other
    values, after = dict(other["values"]), dict(other["after"])
    for key, value in gone["values"].items():
        if key in after and _get(cfg, key) == after[key] and values[key] == gone["after"][key]:
            if value == after[key]:
                del values[key], after[key]  # 最初就是现在这个值，不用再恢复
            else:
                values[key] = value
    return dict(other, values=values, after=after) if values else None


def preset_plan(panel, pid):
    """切换到某个内置档位时，联动要改的新设置（锁定和已相同的不算）。"""
    if pid not in LINKS:
        return {}, None
    state, raw = load(panel.brain)
    return planned(panel.owner.config, LINKS[pid], set(state["locks"])), (state, raw)


def preset_record(panel, loaded, name, changes, undo):
    """切换档位前先落联动的恢复记录。返回失败时用来还原的原文件内容。"""
    state, raw = loaded
    cfg = panel.owner.config
    state["preset"] = (dict(tag=tag(undo), name=name, values={k: _get(cfg, k) for k in changes}, after=changes)
                       if changes else None)
    _write(panel.brain, state)
    return raw


def preset_undo(panel, undo):
    """撤销上次切换时，联动部分要恢复的值。必须是同一次切换留下的记录。"""
    state, raw = load(panel.brain)
    record = state["preset"]
    if not record or record["tag"] != tag(undo):
        return {}, None, (state, raw)
    return _restorable(panel.owner.config, record), record, (state, raw)


def preset_left(panel, loaded):
    """撤销切换之前先算好：没轮到恢复的那几项，「一键开启」的记录该改成什么。撤销之后值已变，就分不清了。"""
    state, _ = loaded
    record, cfg = state["preset"], panel.owner.config
    done = _restorable(cfg, record)
    left = dict(record, values={k: v for k, v in record["values"].items() if k not in done})
    return dict(quick=_relink(cfg, left, state["quick"]))


def preset_done(panel, loaded, link=None):
    state, _ = loaded
    if state["preset"] is not None:
        state["preset"] = None
        if link is not None:
            state["quick"] = link["quick"]
        try:
            _write(panel.brain, state)
        except PanelError:
            pass  # 记录留着也无害：值已恢复，下次核对时不会再有可恢复的项


def preset_view(panel, undo):
    """预设页用：五档各自的联动对照、本次可撤销的联动项、锁定名单。"""
    state, _ = load(panel.brain)
    cfg, locks = panel.owner.config, set(state["locks"])
    restore, record, _ = preset_undo(panel, undo)
    return dict(tiers={pid: rows(cfg, values, locks) for pid, values in LINKS.items()},
                undo=[dict(field(k), before=_get(cfg, k), after=v, locked=False) for k, v in restore.items()],
                undo_name=record["name"] if record and restore else "",
                locks=sorted(locks))


# ----------------------------------------------------------------------
# 写操作（configuration() 调用，已在设置锁内、已核对会话）
# ----------------------------------------------------------------------

def manage(panel, data):
    action = data.get("action")
    _require(action in _ACTIONS and data.keys() == {"action", "session", "revision", "confirm"} | _ACTIONS[action]
             and data["confirm"] is True, "请先核对并确认。")
    if not panel._writable():
        raise PanelError("当前配置不可写。", "unavailable")
    if data["revision"] != panel._revision:
        raise PanelError("设置已经更改，请刷新后重试。", "conflict")
    brain, cfg = panel.brain, panel.owner.config
    state, raw = load(brain)
    locks = set(state["locks"])
    if action == "behavior_lock":
        key, locked = data["key"], data["locked"]
        _require(key in LOCKABLE and type(locked) is bool)
        locks = (locks | {key}) if locked else (locks - {key})
        state["locks"] = [k for k in LOCKABLE if k in locks]
        _write(brain, state)
        return dict(ok=True, locks=state["locks"], revision=panel._revision)
    if action == "behavior_quick":
        changes = planned(cfg, QUICK, locks)
        _require(changes, "推荐的几项已经是开启状态，不用再改。")
        # 上次一键开启还没恢复又点一次：仍开着的几项接着记最初的值，被换档改掉的把最初的值交给换档那份。
        last, kept = state["quick"], _restorable(cfg, state["quick"])
        if last:
            rest = dict(last, values={k: v for k, v in last["values"].items() if k not in kept})
            state["preset"] = _relink(cfg, rest, state["preset"])
        state["quick"] = dict(values={**kept, **{k: _get(cfg, k) for k in changes}},
                              after={**{k: last["after"][k] for k in kept}, **changes})
        _write(brain, state)
        try:
            applied = _apply(panel, changes)
        except BaseException:
            _restore(brain, raw)
            raise
    else:
        changes = _restorable(cfg, state["quick"])
        _require(changes, "没有可恢复的项：一键开启后这些设置都改过了。如果后来换过消费档，先撤销那次切换。")
        rest = dict(state["quick"], values={k: v for k, v in state["quick"]["values"].items() if k not in changes})
        state["preset"] = _relink(cfg, rest, state["preset"])
        applied = _apply(panel, changes)
        state["quick"] = None
        try:
            _write(brain, state)
        except PanelError:
            pass
    panel._revision = secrets.token_urlsafe(18)
    nxt = len(set(applied) & NEXT_KEYS)
    return dict(ok=True, revision=panel._revision, changed=sorted(changes), next=nxt,
                reload=len(changes) - nxt)


# ----------------------------------------------------------------------
# 读操作（控制器直接 await，不进设置锁）
# ----------------------------------------------------------------------

def _day_bounds(offset):
    now = datetime.now(timezone(timedelta(hours=offset)))
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return now.strftime("%Y-%m-%d"), start


def _group_traffic(db, start):
    row = db._one(
        "SELECT sum(is_bot=0) AS received, sum(is_bot=1) AS sent FROM messages "
        "WHERE ts>=? AND ts<? AND sid LIKE 'g:%'", (start, start + 86400))
    return dict(received=int(row["received"] or 0), sent=int(row["sent"] or 0))


def _reach_old(db, day):
    """按以前的规则（候选队列关着时）今天主动私聊了几次：取 2.3.2 一直在记的 reach:state 当日计数。"""
    from ..core import reach
    states = reach.load(db, reach.STATE_KEY)
    return sum(int(st.get("count") or 0) for st in states.values()
               if isinstance(st, dict) and st.get("count_day") == day)


def _fields(panel, keys=KEYS):
    saved, running = panel.owner.config, panel.brain.config
    out = []
    for key in keys:
        value = _get(saved, key)
        out.append(dict(field(key), value=value, pending=value != _get(running, key),
                        tier=_tier(key)))
    return out


def _tier(key):
    from ..live_settings import _REGISTRY
    return _REGISTRY[key]["tier"]


def _decision_line(brain) -> str:
    """群聊判断走哪条线路，面板据此提示：own 单独选了模型；route 模型分流里给「决策」配了线路；
    chat 两样都没有，跟着群聊模型走（群聊用贵模型时判断也一样贵）。只读设置，不改行为。"""
    if behavior.setting(brain, "decision", "provider_id"):
        return "own"
    router = getattr(brain, "router", None)
    try:
        if router.enabled and str(router.state["config"]["tasks"].get("决策") or "").strip():
            return "route"
    except (AttributeError, KeyError, TypeError):
        pass
    return "chat"


async def _overview(panel):
    brain = panel.brain
    cfg = panel.owner.config
    st = behavior.state(brain)
    today = await behavior.today(brain)
    day, start = _day_bounds(brain.tz_hours)
    traffic = await brain.db.run(_group_traffic, brain.db, start)
    usage = await brain.db.run(brain.db.usage_by_source, today["day"])
    known = set(today["tasks"])
    other = [r for r in usage if r["source"] not in known]
    others = dict(calls=sum(int(r["calls"] or 0) for r in other),
                  cost=sum(brain.cost(int(r["io"] or 0), int(r["ic"] or 0), int(r["o"] or 0)) for r in other))
    loaded, _ = load(brain)
    locks = set(loaded["locks"])
    secret = _get(cfg, _KEY)
    caps = {k: _get(cfg, k) for k in ("decision.daily_calls", "decision.daily_cost", "reflect.daily_calls",
                                      "bill.memory_daily_cost", "bill.reflect_daily_cost", "bill.reach_daily_cost")}
    extra = dict(life=await _life(brain), topics_today=None, growth_today=None, reach_today=None,
                 reach_old=await brain.db.run(_reach_old, brain.db, day))
    if st["ready"]:
        from ..core import growth, reach_queue, topics
        extra.update(topics_today=await topics.admin_today(brain), growth_today=await growth.today(brain),
                     reach_today=await reach_queue.admin_today(brain))
    return dict(**extra,
        ok=True, revision=panel._revision, writable=panel._writable(), tz=brain.tz_hours, day=today["day"],
        ready=st["ready"], note=redact(st["note"])[:300], features=st["features"],
        counts={k: int(v or 0) for k, v in today["counts"].items() if isinstance(v, (int, float))},
        traffic=traffic, tasks=today["tasks"], others=others, priced=bool(brain.has_price()), caps=caps,
        fields=_fields(panel), extra_fields=_fields(panel, EXTRA), switches=list(SWITCHES),
        quick=dict(rows=rows(cfg, QUICK, locks), undo=[dict(field(k), before=_get(cfg, k), after=v, locked=False)
                                                       for k, v in _restorable(cfg, loaded["quick"]).items()]),
        locks=sorted(locks), lockable=list(LOCKABLE),
        links={pid: rows(cfg, values, locks) for pid, values in LINKS.items()},
        providers=[p for p in _provider_ids(panel.context, "get_all_providers", secret)],
        decision_line=_decision_line(brain), marks=await brain.db.run(tells.view, brain),
    )


_LOG_KEYS = {"verdict", "sid", "q", "until", "until_key", "kind"}
KINDS = ("decision", "topic", "growth", "reflect")


def _sid_ok(sid):
    return type(sid) is str and (sid == "" or sid.startswith("g:") and sid[2:].isdigit() and len(sid) <= 26)


def _log_args(data):
    _require(data.keys() <= {"action", "session"} | _LOG_KEYS, "日志筛选参数不正确。")
    verdict, sid, q = data.get("verdict", ""), data.get("sid", ""), data.get("q", "")
    until, kind, key = data.get("until", 0), data.get("kind", ""), data.get("until_key", "")
    _require(verdict == "" or verdict in VERDICTS)
    _require(kind == "" or kind in KINDS)
    _require(_sid_ok(sid))
    _require(type(q) is str and len(q) <= 40 and "\0" not in q)
    _require(type(until) in (int, float) and until >= 0)
    _require(type(key) is str and len(key) <= 40)
    after = None
    if until:
        # 翻页位置：上一页最后一条的（时间, 类型, 编号）。同一时刻的几条不会被跳过或重复。
        name, _, num = key.partition(":")
        _require(name in KINDS and num.isdigit(), "日志筛选参数不正确。")
        after = (float(until), KINDS.index(name), int(num))
    # 按结论筛选只对决策记录有意义
    kinds = ("decision",) if verdict else ((kind,) if kind else KINDS)
    return verdict, sid, q.strip(), after, kinds


def _like(q):
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _order(r):
    return -r["ts"], KINDS.index(r["type"]), -r["id"]


def _logs(db, kinds, verdict, sid, q, after, limit):
    """决策、话题变化、成长的生效和撤销、反思，按时间排在一起。决策只来自群聊；选了某个群时，
    其余几类也只给这个群的（私聊来的话题、对个人的习惯和跨会话的反思都不进群视图）。"""
    out = []

    def page(kind, sql, args, ts="ts", ident="id"):
        cond, extra = "", ()
        if after:
            t, k, i = after
            mine = KINDS.index(kind)
            if mine < k:
                cond, extra = f" AND {ts} < ?", (t,)
            elif mine == k:
                cond, extra = f" AND ({ts} < ? OR {ts} = ? AND {ident} < ?)", (t, t, i)
            else:
                cond, extra = f" AND {ts} <= ?", (t,)
        return db._all(sql.replace("{ts}", cond), (*args, *extra, int(limit)))
    if "decision" in kinds:
        where, args = ["sid LIKE 'g:%'"], []
        for col, value in (("sid", sid), ("verdict", verdict)):
            if value:
                where.append(f"{col} = ?")
                args.append(value)
        if q:
            where.append("(excerpt LIKE ? ESCAPE '\\' OR reason LIKE ? ESCAPE '\\')")
            args += [_like(q)] * 2
        for r in page("decision", "SELECT * FROM bf_decision_logs WHERE " + " AND ".join(where)
                      + "{ts} ORDER BY ts DESC, id DESC LIMIT ?", args):
            out.append(dict(_row(r), type="decision"))
    if "topic" in kinds:
        where, args = ["e.kind NOT IN ('claim','release')", "t.status != 'forgotten'"], []
        if sid:
            where.append("t.sid = ? AND t.scope = 'public'")
            args.append(sid)
        if q:
            where.append("t.summary LIKE ? ESCAPE '\\'")
            args.append(_like(q))
        sql = ("SELECT e.id, e.ts, e.kind, e.actor, e.detail, t.id AS tid, t.summary, t.sid, t.scope, t.uid, "
               "t.close_reason, t.status FROM bf_topic_events e JOIN bf_open_topics t ON t.id = e.topic_id WHERE "
               + " AND ".join(where) + "{ts} ORDER BY e.ts DESC, e.id DESC LIMIT ?")
        for r in page("topic", sql, args, "e.ts", "e.id"):
            out.append(dict(type="topic", id=r["id"], ts=r["ts"], sid=r["sid"] if r["scope"] == "public" else "",
                            tid=r["tid"], event=r["kind"], actor=r["actor"], title=redact(r["summary"])[:60],
                            reason=redact(r["close_reason"])[:60], status=r["status"], uid=r["uid"],
                            private=r["scope"] == "private", saved=True))
    if "growth" in kinds:
        from ..core import growth
        where, args = ["decided_at > 0", "decided_by != 'forgotten'"], []
        if sid:
            where.append("scope_kind = 'group' AND scope_id = ?")
            args.append(sid)
        if q:
            where.append("after LIKE ? ESCAPE '\\'")
            args.append(_like(q))
        sql = ("SELECT * FROM bf_growth WHERE " + " AND ".join(where)
               + "{ts} ORDER BY decided_at DESC, id DESC LIMIT ?")
        for r in page("growth", sql, args, "decided_at"):
            d = growth.describe(r)
            out.append(dict(type="growth", id=d["id"], ts=d["decided_at"],
                            sid=r["scope_id"] if r["scope_kind"] == "group" else "", title=redact(d["after"])[:60],
                            scope_kind=d["scope_kind"], scope_id=d["scope_id"], scope=d["scope"],
                            category=d["category"], category_label=d["category_label"], status=d["status"],
                            status_label=d["status_label"], by=d["decided_by"], reason=d["decided_label"],
                            private=d["private"], saved=True))
    if "reflect" in kinds and not q and not sid:
        for r in page("reflect", "SELECT id, ts, trigger, status, proposed, applied FROM bf_reflections WHERE 1"
                      "{ts} ORDER BY ts DESC, id DESC LIMIT ?", ()):
            out.append(dict(type="reflect", id=r["id"], ts=r["ts"], sid="", trigger=r["trigger"], status=r["status"],
                            proposed=r["proposed"], applied=r["applied"], private=False, saved=True))
    out.sort(key=_order)
    return out[:limit]


def _log_groups(db):
    return [r["sid"] for r in db._all(
        "SELECT sid FROM bf_decision_logs WHERE sid LIKE 'g:%' GROUP BY sid ORDER BY max(id) DESC LIMIT 60")]


def _row(r):
    return dict(id=r["id"], ts=r["ts"], sid=r["sid"], excerpt=redact(r["excerpt"])[:60], verdict=r["verdict"],
                reason=redact(r["reason"])[:120], via=r["via"], mode=r["mode"], saved=True)


def _memory_ignored(brain, verdict, sid, q):
    """内存里最近被本地过滤的消息（每群最多 120 条），重启后就没了。"""
    if verdict not in ("", "IGNORE"):
        return []
    out = []
    for gid, mind in list(brain.__dict__.get("_decision_minds", {}).items()):
        key = "g:" + str(gid)
        if sid and key != sid:
            continue
        for ts, msg_id, excerpt, reason in list(getattr(mind, "ignored", ())):
            if q and q not in excerpt and q not in reason:
                continue
            out.append(dict(id=0, ts=ts, sid=key, excerpt=redact(excerpt)[:60], verdict="IGNORE",
                            reason=redact(reason)[:120], via="rule", mode="", saved=False, type="decision"))
    out.sort(key=lambda r: r["ts"], reverse=True)
    return out[:200]


async def _read_logs(panel, data, *, export=False):
    brain = panel.brain
    verdict, sid, q, after, kinds = _log_args(data)
    if not behavior.ready(brain):
        return dict(ok=True, ready=False, items=[], memory=[], groups=[], more=False, cursor=0)
    limit = 2000 if export else 40
    items = await brain.db.run(_logs, brain.db, kinds, verdict, sid, q, after, limit + (0 if export else 1))
    more = not export and len(items) > limit
    items = items[:limit]
    groups = await brain.db.run(_log_groups, brain.db) if not after else []
    memory = _memory_ignored(brain, verdict, sid, q) if not after and "decision" in kinds else []
    for key in {m["sid"] for m in memory}:
        if key not in groups:
            groups.append(key)
    last = items[-1] if items else None
    return dict(ok=True, ready=True, items=items, memory=memory, groups=groups, more=more,
                cursor=last["ts"] if last else 0, cursor_key=f"{last['type']}:{last['id']}" if last else "")


async def _clear(panel, data):
    _require(data.keys() == {"action", "session", "sid", "confirm"} and data["confirm"] is True,
             "请先确认清理范围。")
    sid = data["sid"]
    _require(type(sid) is str and (sid == "" or sid.startswith("g:") and sid[2:].isdigit() and len(sid) <= 26))
    if not panel._writable():
        raise PanelError("当前配置不可写。", "unavailable")
    brain = panel.brain
    removed = await brain.db.run(brain.db.decision_log_clear, sid) if behavior.ready(brain) else 0
    for gid, mind in list(brain.__dict__.get("_decision_minds", {}).items()):
        if not sid or sid == "g:" + str(gid):
            mind.ignored.clear()
    return dict(ok=True, removed=int(removed or 0))


# ----------------------------------------------------------------------
# 第二期：未完话题、角色成长、自我反思、生活状态、行为模拟器
# ----------------------------------------------------------------------

def _int_id(value):
    _require(type(value) is int and 0 < value < 2 ** 53, "请核对要操作的条目。")
    return value


def _writable(panel):
    if not panel._writable():
        raise PanelError("当前配置不可写。", "unavailable")


def _ready(brain):
    if not behavior.ready(brain):
        raise PanelError("新功能的数据表还没建好，暂时不能管理。原因见「自主行为 → 总览」。", "unavailable")


def _exact(data, keys, *, confirm=False):
    want = {"action", "session"} | set(keys) | ({"confirm"} if confirm else set())
    _require(data.keys() == want and (not confirm or data["confirm"] is True), "请先核对并确认。")


def _topic_groups(db):
    return [r["sid"] for r in db._all(
        "SELECT sid FROM bf_open_topics WHERE sid LIKE 'g:%' AND scope = 'public' GROUP BY sid "
        "ORDER BY max(updated) DESC LIMIT 60")]


async def _topics(panel, data):
    from ..core import topics
    brain = panel.brain
    _exact(data, {"status", "gid", "page"})
    status, gid, page = data["status"], data["gid"], data["page"]
    _require(status in ("", "live") or status in topics.STATUSES)
    _require(type(gid) is str and (gid == "" or gid.isdigit() and len(gid) <= 24))
    _require(type(page) is int and 1 <= page <= 10000)
    _ready(brain)
    out = await topics.admin_list(brain, status=status, gid=gid, page=page, size=20)
    today = await topics.admin_today(brain)
    groups = await brain.db.run(_topic_groups, brain.db)
    return dict(ok=True, writable=panel._writable(), today=today, groups=groups, **out)


async def _topic(panel, data):
    from ..core import topics
    _exact(data, {"id"})
    _ready(panel.brain)
    try:
        return dict(ok=True, item=await topics.admin_detail(panel.brain, _int_id(data["id"])))
    except ValueError as exc:
        raise PanelError(str(exc)) from None


_TOPIC_OPS = {"behavior_topic_edit": {"id", "summary", "due_at"}, "behavior_topic_close": {"id", "status"},
              "behavior_topic_ignore": {"id"}, "behavior_topic_delete": {"id"}, "behavior_topic_resolve": {"id", "sent"}}


async def _topic_change(panel, data):
    from ..core import topics
    action = data["action"]
    _exact(data, _TOPIC_OPS[action], confirm=True)
    _writable(panel)
    _ready(panel.brain)
    tid, brain = _int_id(data["id"]), panel.brain
    try:
        if action == "behavior_topic_edit":
            summary, due = data["summary"], data["due_at"]
            _require(type(summary) is str and 1 <= len(summary.strip()) <= 60 and "\0" not in summary,
                     "摘要请写 1 到 60 个字。")
            _require(type(due) in (int, float) and 0 <= due < 253402300799)
            await topics.admin_edit(brain, tid, summary=summary.strip(), due_at=float(due))
        elif action == "behavior_topic_close":
            _require(data["status"] in ("done", "stopped"))
            await topics.admin_close(brain, tid, status=data["status"])
        elif action == "behavior_topic_ignore":
            await topics.admin_ignore(brain, tid)
        elif action == "behavior_topic_delete":
            await topics.admin_delete(brain, tid)
        else:
            _require(type(data["sent"]) is bool)
            await topics.admin_resolve(brain, tid, sent=data["sent"])
    except ValueError as exc:
        raise PanelError(str(exc)) from None
    return dict(ok=True)


async def _growth(panel, data):
    from ..core import growth
    brain = panel.brain
    _exact(data, set())
    _ready(brain)
    applied = await growth.items(brain, status="applied", limit=200)
    pending = await growth.pending(brain)
    # 冲突的两条要并排给他看：把对面那条的内容一起带上
    for item in pending:
        against = []
        for other in item["conflict"][:3]:
            row = await brain.db.run(brain.db.growth_get, int(other))
            if row is not None and row["decided_by"] != "forgotten":
                d = growth.describe(row)
                against.append({k: d[k] for k in ("id", "after", "scope", "scope_kind", "scope_id", "category_label", "status",
                                                  "status_label", "evidence_n")})
        item["against"] = against
    refused = await growth.items(brain, status=("rejected", "reverted", "decayed"), limit=40)
    snaps = await growth.snapshots(brain, limit=30)
    today = await growth.today(brain)
    return dict(ok=True, writable=panel._writable(), applied=applied, pending=pending, refused=refused,
                snapshots=[dict(id=x["id"], ts=x["ts"], reason=x["reason"], applied=len(x["applied"]))
                           for x in snaps], today=today, enabled=behavior.enabled(brain, "growth"),
                review=behavior.setting(brain, "growth", "review"), reflect=behavior.enabled(brain, "reflect"))


_GROWTH_OPS = {"behavior_growth_approve": {"id"}, "behavior_growth_reject": {"id"}, "behavior_growth_revert": {"id"},
               "behavior_growth_revert_many": {"ids"}, "behavior_growth_restore": {"id"}}


async def _growth_change(panel, data):
    from ..core import growth
    action = data["action"]
    _exact(data, _GROWTH_OPS[action], confirm=True)
    _writable(panel)
    brain = panel.brain
    _ready(brain)
    if action == "behavior_growth_revert_many":
        ids = data["ids"]
        _require(type(ids) is list and 1 <= len(ids) <= 200 and len(set(ids)) == len(ids))
        result = await growth.revert_many(brain, [_int_id(i) for i in ids])
    else:
        fn = {"behavior_growth_approve": growth.approve, "behavior_growth_reject": growth.reject,
              "behavior_growth_revert": growth.revert, "behavior_growth_restore": growth.restore}[action]
        result = await fn(brain, _int_id(data["id"]))
    return dict(ok=True, result=result)


async def _reflect(panel, data):
    from ..core import reflect
    brain = panel.brain
    _exact(data, set())
    _ready(brain)
    params = await reflect.params(brain)
    params.pop("marks", None)
    params.pop("fresh", None)
    rows = await reflect.records(brain, limit=30)
    keep = ("id", "ts", "trigger", "sid", "status", "proposed", "applied", "model")
    return dict(ok=True, writable=panel._writable(), params=params,
                records=[{k: r[k] for k in keep} for r in rows])


async def _reflect_record(panel, data):
    from ..core import reflect
    _exact(data, {"id"})
    _ready(panel.brain)
    row = await reflect.record(panel.brain, _int_id(data["id"]))
    _require(row is not None, "没有这条反思记录。")
    row.pop("reply", None)  # 模型原文不进页面，只给逐条结论
    return dict(ok=True, item=row)


async def _reflect_now(panel, data):
    from ..core import reflect
    _exact(data, set(), confirm=True)
    _writable(panel)
    _ready(panel.brain)
    out = await reflect.reflect_now(panel.brain)
    return dict(ok=True, results=[{k: v for k, v in r.items() if k in ("status", "note", "id", "proposed",
                                                                      "applied", "rejected")} for r in out])


# ----------------------------------------------------------------------
# 第三期：主动联系（core/reach_queue.py 的 admin_ 函数）
# ----------------------------------------------------------------------

_REACH_STATUS = ("pending", "claimed", "sent", "uncertain", "dropped", "merged", "expired", "hinted")


def _target_ok(target):
    return type(target) is str and len(target) <= 26 and target[:2] in ("p:", "g:") and target[2:].isdigit()


async def _reach(panel, data):
    """主动联系页：规则表和最近七天的账、开关档位、今日统计；队列开着时再给候选、联系历史和每个对象的状态。"""
    from ..core import outbound, reach_queue
    from .common import nicknames
    brain = panel.brain
    _exact(data, {"status", "page", "answered", "hpage"})
    status, page, answered, hpage = data["status"], data["page"], data["answered"], data["hpage"]
    _require(status in ("", "live") or status in _REACH_STATUS)
    _require(answered in ("", "yes", "no", "waiting"))
    _require(all(type(v) is int and 1 <= v <= 10000 for v in (page, hpage)))
    _ready(brain)
    today = await reach_queue.admin_today(brain)
    out = dict(ok=True, writable=panel._writable(), queue=reach_queue.active(brain), today=today,
               private_on=bool(brain.reach_on()), groups_on=reach_queue.groups_on(brain), outbound=outbound.view(brain))
    seen = {r["target"] for r in out["outbound"]["log"]}
    out["outbound"]["who"] = await nicknames(panel, [t[2:] for t in seen if t[:2] == "p:"],
                                             [t[2:] for t in seen if t[:2] == "g:"])
    if not out["queue"]:
        return out  # 关着时只说明按以前的规则主动私聊，不给空列表
    out.update(candidates=await reach_queue.admin_list(brain, status=status, page=page, size=20),
               history=await reach_queue.admin_history(brain, answered=answered, page=hpage, size=20),
               targets=await reach_queue.admin_targets(brain))
    return out


_REACH_OPS = {"behavior_reach_drop": {"id"}, "behavior_reach_reschedule": {"id", "suggest_at"},
              "behavior_reach_send": {"id"}, "behavior_reach_resolve": {"id", "sent"},
              "behavior_reach_clear": {"target", "backoff", "decline"}}


async def _reach_change(panel, data):
    """候选和对象的管理操作。立即尝试会真的发消息（面板先二次确认，写清发给谁、什么由头）。"""
    from ..core import reach_queue
    action = data["action"]
    _exact(data, _REACH_OPS[action], confirm=True)
    _writable(panel)
    brain = panel.brain
    _ready(brain)
    try:
        if action == "behavior_reach_clear":
            target, backoff, decline = data["target"], data["backoff"], data["decline"]
            _require(_target_ok(target) and type(backoff) is bool and type(decline) is bool and (backoff or decline),
                     "请选择要解除的内容。")
            return dict(ok=True, **await reach_queue.admin_clear(brain, target, backoff=backoff, decline=decline))
        cid = _int_id(data["id"])
        if action == "behavior_reach_drop":
            await reach_queue.admin_drop(brain, cid)
            return dict(ok=True)
        if action == "behavior_reach_reschedule":
            at = data["suggest_at"]
            _require(type(at) in (int, float) and 0 < at < 4102444800, "时间不对。")
            return dict(ok=True, item=await reach_queue.admin_reschedule(brain, cid, float(at)))
        if action == "behavior_reach_resolve":
            _require(type(data["sent"]) is bool)
            await reach_queue.admin_resolve(brain, cid, sent=data["sent"])
            return dict(ok=True)
        result = await reach_queue.admin_send_now(brain, cid)
        return dict(ok=True, sent=bool(result.get("sent")), message=redact(str(result.get("message") or ""))[:200])
    except ValueError as exc:
        raise PanelError(str(exc)) from None


_STATUS_KEYS = ("熬夜中", "睡觉中", "emo中", "摸鱼中", "无聊中", "在线")


def _quiet_window(brain) -> str:
    return str(brain.c("air", "quiet_hours", "02:00-08:30") or "")


async def _life(brain):
    """此刻的生活状态，只给开着的部分：日程里当下这一段、她挂的 QQ 状态、安静时段对插话意愿的折扣。
    详细的日程到「日程与生活」页看。只读，不排日程、不改状态。"""
    from ..core import life
    from ..core.util import in_window, tz
    on, show = bool(brain.life_on()), bool(brain.cb("status", "enabled", True))
    now = time.time()
    dt = datetime.fromtimestamp(now, tz(brain.tz_hours))
    quiet = _quiet_window(brain)
    multiplier = brain._quiet_multiplier() if hasattr(brain, "_quiet_multiplier") else 1.0
    out = dict(enabled=on, status_on=show, sleeping=bool(on and getattr(brain, "_life_sleeping", False)),
               status=None, slot=None, planned=False, quiet=quiet, in_quiet=bool(quiet) and in_window(dt, quiet),
               multiplier=float(multiplier))
    if show:
        status = brain.desired_status(now, dt)
        out["status"] = status if status in _STATUS_KEYS else "在线"
    try:
        from ..core import life_state
        out["state"] = await life_state.snapshot(brain)
    except Exception:  # 生活增强出错不挡生活状态页的其他部分
        out["state"] = None
    if on:
        row = await brain.db.run(brain.db.life_get, dt.strftime("%Y-%m-%d"))
        slots = life.load_slots(row)
        out["planned"] = bool(slots)
        current, _ = life.split_slots(slots, dt.hour * 60 + dt.minute)
        if current is not None:
            out["slot"] = dict(start=current["start"], end=current["end"], doing=redact(current.get("doing", ""))[:40],
                               status=redact(current.get("status", ""))[:12], busy=bool(current.get("busy")),
                               mood=redact(current.get("mood", ""))[:12], sleep=bool(life.is_sleep(current)))
    return out


async def _sim_group(brain):
    """模拟器借用的群：最近有人说话、还在名单里、记得会话地址的群。没有时返回 ("", "")。

    问决策模型要传会话地址：没单独配决策模型时，线路要按这个会话去找，不传就找不到、直接返回空。"""
    await brain._load_umos()
    cands = [(sid, s) for sid, s in list(brain.sess.items())
             if sid.startswith("g:") and s.umo and brain.group_allowed(sid[2:])]
    if not cands:
        return "", ""
    if not any(s.last_msg_ts for _, s in cands):
        # 刚重启、还没人说话：内存里没有最近说话的时间，按库里最后一条消息排
        sids = [sid for sid, _ in cands[:60]]
        last = await brain.db.run(_last_seen, brain.db, sids)
        cands = sorted(cands[:60], key=lambda x: -last.get(x[0], 0.0))
    else:
        cands.sort(key=lambda x: -x[1].last_msg_ts)
    sid, sess = cands[0]
    return sid[2:], sess.umo


def _last_seen(db, sids):
    out = {}
    for sid in sids:
        row = db._one("SELECT max(ts) AS ts FROM messages WHERE sid = ?", (sid,))
        out[sid] = float(row["ts"] or 0) if row else 0.0
    return out


_SIM_LINE = {"text", "name", "at_bot", "is_bot", "gap"}
_SIM_HOW = {"": None, "off": "off", "rule": "rule", "hybrid": "hybrid", "model": "model", "main": "main"}


async def _simulate(panel, data):
    """行为模拟器：不发消息、不写记忆和人格数据、不动行为计数；默认不调模型，ask_model=True 才真的问一次
    决策模型（那一次照常计费、记进用量）。"""
    from ..core import decision, growth, topics
    brain = panel.brain
    _exact(data, {"lines", "ask_model", "how", "confirm"})
    lines, ask, how = data["lines"], data["ask_model"], data["how"]
    _require(type(ask) is bool and data["confirm"] is True)
    _require(type(how) is str and how in _SIM_HOW, "请核对判断方式。")
    _require(type(lines) is list and 1 <= len(lines) <= 30, "请输入 1 到 30 条消息。")
    clean, people = [], {}
    for x in lines:
        _require(type(x) is dict and x.keys() <= _SIM_LINE and "text" in x, "请核对每条消息。")
        text, name = x["text"], x.get("name", "")
        _require(type(text) is str and 1 <= len(text.strip()) <= 300 and "\0" not in text, "每条消息请写 1 到 300 字。")
        _require(type(name) is str and len(name) <= 16)
        _require(all(type(x.get(k, False)) is bool for k in ("at_bot", "is_bot")))
        gap = x.get("gap", 20)
        _require(type(gap) in (int, float) and 0 <= gap <= 86400)
        name = name.strip() or "群友"
        uid = people.setdefault(name, str(10001 + len(people)))
        clean.append(dict(text=text.strip(), name=name, uid=uid, gap=float(gap),
                          at_bot=bool(x.get("at_bot")), is_bot=bool(x.get("is_bot"))))
    gid, umo = await _sim_group(brain)
    mode = _SIM_HOW[how] or decision.mode(brain)
    if ask:
        _writable(panel)
        if not umo and not behavior.setting(brain, "decision", "provider_id"):
            raise PanelError("还没有哪个群和⟨她⟩聊过天，找不到用哪条线路去问模型。先让⟨她⟩在群里收到一条消息，"
                             "或者在「智能决策 → 用哪个模型判断」里选一个模型，再来试。", "unavailable")
        if behavior.task_over(brain, decision.SOURCE):
            raise PanelError("今天问决策模型的次数或费用已经到上限，明天再试，或在「智能决策」里调高上限。",
                             "unavailable")
    result = await decision.simulate(brain, clean, how=mode, ask_model=ask, gid=gid, umo=umo)
    # 话题和主动联系只给本地提示：不调记忆整理，也不碰主动联系模块
    now, quiet = time.time(), _quiet_window(brain)
    t, tips = now - sum(x["gap"] for x in clean), []
    for n, x in enumerate(clean, 1):
        t += x["gap"]
        if x["is_bot"]:
            continue
        h = topics.hint(x["text"], t, brain.tz_hours, quiet)
        if h:
            tips.append(dict(n=n, name=x["name"], when=h["when"], timed=h["timed"], fuzzy=h["fuzzy"],
                             sensitive=h["sensitive"], follow=h["follow_after"]))
    ready = behavior.ready(brain)
    topics_on, follow = behavior.enabled(brain, "topics"), bool(behavior.setting(brain, "topics", "follow_up"))
    strict = bool(behavior.setting(brain, "topics", "sensitive_strict"))
    for tip in tips:
        tip["reach"] = topics_on and follow and not (tip["sensitive"] and strict)
    habits = len(await growth.items(brain, status="applied", scope="global", limit=200)) if ready else 0
    tokens = int(result.get("prompt_tokens") or 0)
    cost = brain.cost(tokens, 0, 60) if tokens else 0.0
    steps = [{k: v for k, v in s.items() if k in ("n", "who", "text", "where", "note", "action", "reason", "will")}
             for s in result["steps"]]
    return dict(ok=True, mode=result["mode"], threshold=result["threshold"], discount=float(result.get("discount", 1.0)),
                steps=steps, tokens=tokens,
                cost=cost, priced=bool(brain.has_price()), asked=result["asked"], verdict=result["verdict"],
                group=gid, routed=bool(umo or behavior.setting(brain, "decision", "provider_id")),
                topics=tips, topics_on=topics_on, follow_up=follow, habits=habits,
                growth_on=behavior.enabled(brain, "growth"), life=await _life(brain))


_READ = {"behavior_get": None, "behavior_logs": None, "behavior_export": None, "behavior_clear": None,
         "behavior_topics": _topics, "behavior_topic": _topic, "behavior_growth": _growth,
         "behavior_reflect": _reflect, "behavior_reflect_record": _reflect_record,
         "behavior_reflect_now": _reflect_now, "behavior_simulate": _simulate, "behavior_reach": _reach,
         **dict.fromkeys(_REACH_OPS, _reach_change),
         **dict.fromkeys(_TOPIC_OPS, _topic_change), **dict.fromkeys(_GROWTH_OPS, _growth_change)}


async def read(panel, data):
    action = data.get("action")
    if action == "behavior_get":
        _require(data.keys() == {"action", "session"})
        return await _overview(panel)
    if action == "behavior_logs":
        return await _read_logs(panel, data)
    if action == "behavior_export":
        return await _read_logs(panel, data, export=True)
    if action == "behavior_clear":
        return await _clear(panel, data)
    if action in _READ:
        return await _READ[action](panel, data)
    raise PanelError("未知请求。")


READS = frozenset(_READ)
# 会写库或真的发消息的操作：面板按设置保存、备份恢复同一个顺序串行执行（controller._serial）。
WRITES = frozenset({"behavior_clear", "behavior_reflect_now", *_REACH_OPS, *_TOPIC_OPS, *_GROWTH_OPS})
