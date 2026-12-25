"""会话行为面板。预览只计算，不让试验写入正式会话。"""

import secrets
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from ..core import scoped as sc
from ..core.util import day_str
from ..preset_clock import _DAY, _clock, _windows, deadline, describe, valid_period
from .common import PanelError, redact, worker_inputs
from .configuration import _FIELDS, _HELP, _encoded, _get
from .presets import _BUILTIN, route_override


def _providers(brain):
    snapshot = worker_inputs.get()
    if snapshot is not None and "routes" in snapshot:
        return list(snapshot["routes"])
    router = getattr(brain, "router", None)
    if not callable(getattr(router, "_providers", None)):
        return []
    return sorted(
        k for k in router._providers() if type(k) is str and len(k) <= 256 and redact(k) == k and "://" not in k
    )


def _albums(brain):
    from ..core.gallery import choices

    if not getattr(brain, "stickers", None):
        return {}
    return {a["id"]: redact(a["name"])[:48] for a in choices(brain)}


def _fields(scope, providers, brain):
    applicable = sc.applicable(scope)
    fields = {
        k: dict(name=f["name"], type=f["type"], default=f["default"], options=f.get("options", []), **_HELP[k])
        for k, f in _FIELDS.items()
        if k in applicable
    }
    for k, (name, hints) in sc.TONES.items():
        fields[k] = {
            "name": name,
            "type": "string",
            "default": None,
            "options": list(hints),
            "summary": "按本轮输入调整口吻。严肃场景仍遵循正事开关。",
        }
    for k, name in zip(sc.MODELS, ("聊天模型", "备用模型")):
        fields[k] = {
            "name": name,
            "type": "string",
            "default": None,
            "options": providers,
            "summary": "仍须通过线路许可、限轮、预算和能力检查。请在模拟分流核对。",
        }
    fields["paint.limit"] = {
        "name": "每日画图上限",
        "type": "int",
        "min": 0,
        "max": 10000,
        "step": 1,
        "default": None,
        "summary": "填 0 停止本范围新画图。群上限按全群合计，个人按当前会话。工作室额度仍有效。",
    }
    names = _albums(brain)
    fields["sticker.album"] = {
        "name": "指定表情图库",
        "type": "string",
        "default": None,
        "options": list(names),
        "names": names,
        "summary": "只在已获准的主备图库内缩小范围。无符合条件的图片时不发图。",
    }
    if "reach.cap" in applicable:
        fields["reach.cap"] = {
            "name": "每日主动联系上限",
            "type": "int",
            "min": 0,
            "max": 168,
            "step": 1,
            "default": None,
            "summary": "0 暂停主动问候和自动跟进，不影响正常回复。不能放宽全局上限。",
        }
        fields["reach.gap"] = {
            "name": "主动联系至少间隔",
            "type": "int",
            "min": 0,
            "max": 168,
            "step": 1,
            "unit": "小时",
            "default": None,
            "summary": "同时限制问候和主动分享。若全局间隔更长则按全局。",
        }
    return fields


def _presets(brain):
    store = getattr(brain, "_preset_store", None)
    if not store or store.error:
        return sc.empty()
    return store.state


def _rev(panel, store):
    config = {k: _get(panel.brain.config, k) for k in sc.NEXT_KEYS}
    parts = [
        _presets(panel.brain),
        config,
        sc.offset(panel.brain),
        _providers(panel.brain),
        _albums(panel.brain),
    ]
    return sha256((store.raw or b"") + _encoded(parts)).hexdigest()


def _format_until(end_ts, offset, now):
    tz_info = timezone(timedelta(hours=offset))
    now_dt = datetime.fromtimestamp(int(now), tz_info)
    end_dt = datetime.fromtimestamp(int(end_ts), tz_info)
    return end_dt.strftime("%H:%M" if end_dt.date() == now_dt.date() else "%m-%d %H:%M")


def _called_end(windows, stamp, fallback=None):
    """按优先级检查未来一天的边界。换了来源但值相同，仍是同一段安静时间。"""
    windows = [(a, b, row) for a, b, row in windows if "air.called_only" in row["values"]]

    def value(t):
        return next((row["values"]["air.called_only"] for a, b, row in windows if a <= t < b), fallback)

    initial = value(stamp)
    for point in sorted({t for a, b, _ in windows for t in (a, b) if stamp < t < stamp + _DAY}):
        if value(point) != initial:
            return point
    # 预览仅覆盖一天，不能把预览边界当成真实结束时间。
    if windows and windows[0][0] == stamp and windows[0][2].get("until", 0) >= stamp + _DAY:
        return windows[0][2]["until"]
    return 0


def _rule_ends(brain, target, items, now):
    applicable = sc.applicable(target)
    offset = sc.offset(brain)
    layers = [("全局", _presets(brain))]
    if target.count(":") == 2:
        layers.append(("所在群", items.get(target.rsplit(":", 1)[0], sc.empty())))
    layers.append(("本范围", items.get(target, sc.empty())))
    clock = _clock(offset, now)
    ends, windows = {}, []
    for _label, row in layers:
        for key in row.get("values", {}):
            ends.pop(key, None)
        layer = list(_windows(row["rules"], row["temporary"], clock, _DAY))
        for start, end, rule in reversed(layer):
            if start == clock[0]:
                for key in applicable.intersection(rule["values"]):
                    ends[key] = _format_until(rule.get("until", end), offset, now)
        if "air.called_only" in row.get("values", {}):
            windows = [(clock[0], clock[0] + _DAY, row)]
        windows = layer + windows
    if "air.called_only" in applicable:
        end = _called_end(windows, clock[0], _get(brain.config, "air.called_only"))
        if end:
            ends["air.called_only"] = _format_until(end, offset, now)
        else:
            ends.pop("air.called_only", None)
    return ends


def _resolve(brain, target, items, now):
    config = {k: _get(brain.config, k) for k in sc.NEXT_KEYS}
    applicable = sc.applicable(target)
    offset = sc.offset(brain)
    values = {k: config.get(k) for k in applicable}
    sources = {k: ("全局" if k in config else "无专属设置") for k in applicable}
    layers = [("全局", _presets(brain))]
    if target.count(":") == 2:
        layers.append(("所在群", items.get(target.rsplit(":", 1)[0], sc.empty())))
    layers.append(("本范围", items.get(target, sc.empty())))
    for label, row in layers:
        for key, value in row.get("values", {}).items():
            if key in applicable:
                values[key], sources[key] = value, label
        plan = describe(row["rules"], row["temporary"], offset, now)
        for key, value in plan["values"].items():
            if key in applicable:
                values[key], sources[key] = value, label + " · " + plan["sources"][key]
    return {"values": values, "sources": sources, "timeline": plan["timeline"]}


def _regular(item, scope, changes, providers):
    updated = {k: v for k, v in changes.items() if v is not None}
    sc._validate_values(scope, updated, providers)
    sc.validate(changes.keys() <= sc.applicable(scope))
    for k, v in changes.items():
        if v is not None:
            item["values"][k] = v
        else:
            item["values"].pop(k, None)


def _op(item, key, command, providers, now, tz):
    kind, changes = command["kind"], command.get("changes")
    if kind in ("regular", "temporary", "rule"):
        sc.validate(type(changes) is dict and changes, "请先指定要修改的设置。")
        if kind == "regular":
            _regular(item, key, changes, providers)
            return item
        sc._validate_values(key, changes, providers)
        if kind == "temporary":
            item["temporary"] = {
                "values": changes,
                "name": "临时",
                "until": deadline(command["minutes"], tz, now),
            }
            return item
    if kind == "reset":
        return sc.empty()
    if kind == "stop":
        item["temporary"] = None
        return item
    if kind in ("rule", "remove", "toggle", "up"):
        i = command["index"]
        rules = item["rules"]
        sc.validate(type(i) is int and (0 <= i < len(rules) or (kind == "rule" and i == len(rules))))
        if kind == "rule":
            days, start, end = command["days"], command["start"], command["end"]
            sc.validate(valid_period(days, start, end), "请选择星期并填写不同的起止时间。")
            rules[i : i + 1] = [
                {"days": days, "start": start, "end": end, "enabled": True, "values": changes, "name": ""}
            ]
        elif kind == "remove":
            rules.pop(i)
        elif kind == "up":
            sc.validate(i > 0)
            rules[i - 1], rules[i] = rules[i], rules[i - 1]
        else:
            rules[i]["enabled"] = not rules[i]["enabled"]
        for i, row in enumerate(rules):
            row["name"] = f"定时 {i + 1}"
        return item
    raise PanelError("未知会话操作。")


def _change(panel, target, data, state, now):
    command = data["command"]
    sc.validate(type(command) is dict)
    op = command["kind"]
    op_label = {
        "regular": "常规",
        "temporary": "临时",
        "stop": "临时",
        "rule": "定时",
        "remove": "定时",
        "toggle": "定时",
        "up": "定时",
        "reset": "清除",
        "undo": "撤销",
    }[op]
    items = state["items"]
    providers = _providers(panel.brain)
    keys = list(state["undo"]) if op == "undo" else command.get("targets", [target])
    sc.validate(
        type(keys) is list
        and 1 <= len(keys) <= 50
        and all(sc.valid_target(k) for k in keys)
        and len(set(keys)) == len(keys),
        "请选择 1 至 50 个不同的范围。",
    )
    sc.validate(
        op == "undo"
        or (
            op == "regular"
            and all(k.split(":")[0] == target.split(":")[0] and k.count(":") == target.count(":") for k in keys)
        )
        or keys == [target],
        "批量复制只支持同类会话的常规设置。",
    )
    changes = command.get("changes")
    if type(changes) is dict and changes.get("sticker.album") is not None:
        sc.validate(changes["sticker.album"] in _albums(panel.brain), "图库已变更，请重新选择。")
    updates = {}
    undo = {}
    details = {}
    diffs = []
    for key in keys:
        before = items.get(key, sc.empty())
        after = (
            state["undo"][key]
            if op == "undo"
            else _op(deepcopy(before), key, command, providers, now, sc.offset(panel.brain))
        )
        sc.validate_item(key, after)
        if after == before:
            continue
        undo[key] = before
        updates[key] = after
        old = _resolve(panel.brain, key, items, now)
        new = _resolve(panel.brain, key, {**items, key: after}, now)
        changed = sorted(
            k
            for k in old["values"]
            if new["values"][k] != old["values"][k] or new["sources"][k] != old["sources"][k]
        )
        diffs.append(
            {
                "key": key,
                "changes": {k: [old["values"][k], new["values"][k]] for k in changed},
                "saved": {
                    k: [before["values"].get(k), after["values"].get(k)]
                    for k in before["values"].keys() | after["values"].keys()
                    if before["values"].get(k) != after["values"].get(k)
                },
            }
        )
        local = set(diffs[-1]["saved"])
        if before["temporary"] != after["temporary"]:
            for tab in (before, after):
                if tab["temporary"]:
                    local.update(tab["temporary"]["values"])
        if before["rules"] != after["rules"]:
            for tab in (before, after):
                for i, row in enumerate(tab["rules"]):
                    if (
                        op in ("toggle", "rule", "remove", "up")
                        and i != command["index"]
                        and not (op == "up" and i == command["index"] - 1)
                    ):
                        continue
                    if op == "remove" and tab is after:
                        continue
                    local.update(row["values"])
        details[key] = local
    sc.validate(updates, "没有变化，请核对范围和选项。")
    for key, row in updates.items():
        if row == sc.empty():
            items.pop(key, None)
        else:
            items[key] = row
    state["undo"] = {} if op == "undo" else undo
    sc.log(state, op_label, updates, set().union(*details.values()), details)
    return {"label": op_label, "diffs": diffs, "affected": len(updates), "first": next(iter(updates.values()))}


_FOLLOW_HOST = "跟随 AstrBot 当前默认模型"


def _host_admins(brain):
    """宿主当前配置列出的管理员。读不到时返回 None，不把未知当成不是管理员。"""
    try:
        admins = brain.context.get_config().get("admins_id")
    except Exception:
        return None
    # 宿主用 str(发送者) == 名单项 逐项比较，名单里的整数永远匹配不上，这里也不替它转换。
    return {a for a in admins if isinstance(a, str)} if isinstance(admins, list) else None


def _identity(brain, target):
    """诊断用的身份依据，与 modules/route/main.py 的 gate、kind_of 同一口径。

    实际放行和选路只认宿主管理员角色，白饭主人 QQ 不等于管理员。面板没有事件可看，
    这里只读宿主管理员名单。读不到就记为未知，由调用方写明假设。
    """
    is_group = target.startswith("g:")
    parts = target.split(":")
    gid = parts[1] if is_group and len(parts) >= 2 else ""
    uid = parts[2] if is_group and len(parts) == 3 else (parts[1] if target.startswith("p:") and len(parts) == 2 else "")
    owner_qq = str(getattr(brain, "owner", "") or "")
    admins = _host_admins(brain) if uid else None
    host_admin = None if not uid or admins is None else uid in admins
    return dict(
        is_group=is_group, gid=gid, uid=uid,
        owner=bool(uid and owner_qq and uid == owner_qq),
        host_admin=host_admin,
        route_scope="group" if is_group else ("admin_private" if host_admin else "private"),
    )


def _simulated_route(brain, ident):
    """复用分流模块的只读模拟。simulate=True 不扣临时轮次，也不占冷却探测名额。"""
    router = getattr(brain, "router", None)
    if router is None or not callable(getattr(router, "plan", None)):
        return None
    try:
        plan = router.plan("chat", scope=ident["route_scope"], group=ident["gid"], user=ident["uid"], simulate=True)
    except Exception:
        return None
    if not isinstance(plan, dict):
        return None
    assumed = ["按一条不带图片、不需要工具的普通文字消息推演"]
    if not ident["is_group"] and ident["host_admin"] is None:
        assumed.append("未能读取 AstrBot 管理员名单，按普通私聊推演")
    elif ident["uid"]:
        assumed.append("管理员名单取 AstrBot 默认配置档")
    assumed.append("宿主默认线路与宿主备用取默认配置档")
    steps = [redact(str(step))[:120] for step in (plan.get("steps") or [])][:12]
    # 首选线路为什么没被选中，往往只写在步骤里（未加载、冷却、不在许可内）。挑出来给界面直接显示。
    marks = ("未加载", "冷却", "许可", "缺少", "暂挂", "预算", "余额", "不可用", "异常", "没有符合")
    why = list(dict.fromkeys(step for step in steps if any(mark in step for mark in marks)))
    return dict(
        enabled=bool(getattr(router, "enabled", False)),
        why="；".join(why[:4]),
        provider=str(plan.get("provider") or ""),
        model=str(plan.get("model") or ""),
        fallback=str(plan.get("fallback") or ""),
        reason=str(plan.get("reason") or ""),
        steps=steps,
        blocked=bool(plan.get("blocked")),
        assumptions="；".join(assumed) + "。冷却、预算和临时分流取此刻状态。",
    )


def _recent_call(panel, ident):
    """本次运行里最近一次真正请求过模型的回复。没有请求过就返回 None，不拿配置值顶替。"""
    traces = getattr(panel, "traces", None) if panel is not None else None
    if traces is None:
        return None
    sid = "g:" + ident["gid"] if ident["is_group"] else "p:" + ident["uid"]
    for item in reversed(list(getattr(traces, "_rows", {}).values())):
        row = item.get("row") or {}
        if row.get("sid") != sid or (ident["is_group"] and ident["uid"] and row.get("uid") != ident["uid"]):
            continue
        if not row.get("calls"):
            continue
        return dict(
            ts=row.get("ts"),
            provider=str(row.get("provider") or ""),
            model=str(row.get("model") or ""),
            models=[str(m) for m in (row.get("models") or [])][:8],
            outcome=str(row.get("outcome") or ""),
        )
    return None


def _context_budget(brain, ident, effective):
    """按会话当前生效的设置试算本次预算，保留原值供编辑与对照。"""
    values = effective["values"]
    original = int(values.get("context.budget_tokens") or 0)
    finance = getattr(brain, "finance", None)
    result = (finance.adjust_context(original, group=ident["gid"], user=ident["uid"]) if finance else
              dict(original=original, tokens=original, steps=0, limit=0, reason=""))
    tier = next((p["name"] for p in _BUILTIN if p["id"].startswith("cost-")
                 and p["values"].get("context.budget_tokens") == result["tokens"]),
                "自定义" if result["tokens"] else "按条数")
    return dict(result, tier=tier, thinking=values.get("context.thinking") or "不指定",
                source=effective["sources"].get("context.budget_tokens", "全局"))


def _resolved_model(brain, target, effective, now=None, panel=None):
    """聊天线路的三种口径：配置首选、当前只读模拟、最近实际调用。只读，不调用模型。

    顶层 model / source / reason 给出此刻模拟会选的线路。configured 是静态配置的首选，
    simulated 是分流模块的只读模拟（分流未启用时为 None），recent 是最近一次真实调用。
    """
    now = int(time.time()) if now is None else now
    ident = _identity(brain, target)
    configured = _configured_model(brain, target, effective, now, ident)
    simulated = _simulated_route(brain, ident)
    result = dict(
        configured,
        configured={k: configured[k] for k in ("model", "source", "reason")},
        simulated=simulated,
        recent=_recent_call(panel, ident),
        context_budget=_context_budget(brain, ident, effective),
    )
    if simulated is None:
        return result
    chosen = simulated["provider"]
    result["fallback"] = simulated["fallback"]
    if simulated["blocked"]:
        result.update(model="", source="当前模拟", reason=simulated["reason"] or "没有可用线路")
    elif chosen == configured["model"]:
        pass
    elif configured["model"] == _FOLLOW_HOST and simulated["reason"] == "跟随 AstrBot":
        if chosen:
            result.update(model=chosen, reason="未单独指定线路，沿用 AstrBot 当前默认线路")
    else:
        if not simulated["enabled"]:
            why = "模型分流未启用，分流里指定的线路此刻不生效"
        else:
            why = simulated["why"] or simulated["reason"] or "分流规则改选"
        result.update(
            model=chosen or _FOLLOW_HOST,
            source="当前模拟 · " + (simulated["reason"] or "分流规则"),
            reason=f"配置首选「{configured['model']}」此刻没有被选中：{why}",
        )
    return result


def _configured_model(brain, target, effective, now, ident):
    """静态配置的首选线路与来源。不判断线路是否已加载、是否在冷却。"""
    values = effective.get("values") or {}
    sources = effective.get("sources") or {}
    is_group, gid, uid = ident["is_group"], ident["gid"], ident["uid"]
    route_scope = ident["route_scope"]
    is_admin_pm = route_scope == "admin_private"

    router = getattr(brain, "router", None)
    router_enabled = bool(getattr(router, "enabled", False)) if router is not None else False
    d_state = getattr(router, "state", None) if router_enabled else None
    d_cfg = (d_state.get("config") or {}) if isinstance(d_state, dict) else {}

    scoped_fallback = values.get("chat.fallback")
    if scoped_fallback is not None:
        fallback = str(scoped_fallback or "")
    else:
        fallback = str((d_cfg.get("fallbacks") or {}).get(route_scope) or "")

    # 1. 分流模块临时分流
    if router_enabled and callable(getattr(router, "_temporary", None)):
        temp = router._temporary(now)
        if (
            isinstance(temp, dict)
            and temp.get("id") != getattr(router, "paused_temp_id", None)
            and temp.get("scope") == route_scope
            and temp.get("provider")
        ):
            return {
                "model": str(temp["provider"]),
                "fallback": fallback,
                "source": "分流 · 临时分流",
                "reason": "当前处于分流模块的临时分流规则",
            }

    # 2. 会话范围专属模型
    model = values.get("chat.model")
    if model:
        source = sources.get("chat.model") or "本范围"
        return {
            "model": str(model),
            "fallback": fallback,
            "source": source,
            "reason": f"由「{source}」指定聊天模型",
        }

    # 3. 分流模块按群 / 按个人单独指定
    if router_enabled and d_cfg:
        exc_model = (d_cfg.get("groups") or {}).get(gid) if is_group else (d_cfg.get("people") or {}).get(uid)
        if exc_model:
            src = "分流 · 指定群聊" if is_group else "分流 · 指定个人"
            return {
                "model": str(exc_model),
                "fallback": fallback,
                "source": src,
                "reason": f"由分流模块{('为该群' if is_group else '为该用户')}单独指定线路",
            }

    # 4. 预设分流覆盖或分流模块类别默认（group / private / admin_private）
    if router_enabled:
        ov = route_override(brain, now)
        defaults = ov or (router._defaults() if callable(getattr(router, "_defaults", None)) else {})
        if isinstance(defaults, dict):
            chosen = str(defaults.get(route_scope) or "").strip()
            inherited = False
            if not chosen and route_scope == "admin_private":
                chosen = str(defaults.get("private") or "").strip()
                inherited = bool(chosen)
            if chosen:
                if ov:
                    src, why = "预设 · 分流默认", "限时或定时预设指定聊天默认线路"
                elif inherited:
                    src, why = "分流 · 管理员私聊跟随私聊", "管理员私聊未单独指定，跟随普通私聊默认线路"
                else:
                    label_map = {"group": "群聊默认", "private": "私聊默认", "admin_private": "管理员私聊默认"}
                    src = "分流 · " + label_map[route_scope]
                    why = f"由分流模块「{label_map[route_scope]}」指定"
                return {
                    "model": chosen,
                    "fallback": fallback,
                    "source": src,
                    "reason": why,
                }

    # 5. 兼容轻量桩对象（如 router.cfg）或直接读取全局 route 配置
    default_model = ""
    if router is not None:
        cfg_r = getattr(router, "cfg", None)
        if isinstance(cfg_r, dict):
            default_model = str(
                cfg_r.get(route_scope)
                or (cfg_r.get("owner") if is_admin_pm else "")
                or cfg_r.get("chat")
                or cfg_r.get("default")
                or cfg_r.get("primary")
                or ""
            ).strip()
    if default_model:
        return {
            "model": default_model,
            "fallback": fallback,
            "source": "全局默认",
            "reason": "沿用分流配置默认聊天线路",
        }
    return {
        "model": _FOLLOW_HOST,
        "fallback": fallback,
        "source": "全局默认",
        "reason": "未单独指定范围模型，沿用当前默认聊天线路",
    }


def _optional_paused(brain, gid, uid, now):
    """与 over_budget 对齐，只使用已有账本，不刷新数据库。"""
    finance = getattr(brain, "finance", None)
    if finance and finance.decide("可选任务", optional=True, simulate=True, group=gid, user=uid)["blocked"]:
        return True
    today = brain._today
    if today["day"] != day_str(now, sc.offset(brain)):
        return False
    tokens = brain.ci("bill", "daily_token_budget", 0) * 10_000
    cost = brain.cf("bill", "daily_cost_budget", 0)
    return 0 < tokens <= today["tokens"] or 0 < cost <= today["cost"]


def _asleep_now(brain, uid, host_admin):
    """她此刻在睡、而且睡眠策略会影响这个人时，返回策略；醒着、照常回或例外的人返回空。"""
    from ..core import behavior, life_state
    try:
        mode = life_state.sleep_mode(brain)
        if mode == "no_reach" or not life_state.asleep(brain):
            return ""
        exempt = uid and uid in behavior.setting(brain, "life", "sleep_exempt")
        admin = behavior.setting(brain, "life", "sleep_admin_exempt") and (host_admin or uid and uid == brain.owner)
        return "" if exempt or admin else mode
    except Exception:
        return ""


def _diagnose(panel, target, store, now):
    """回答「为什么没回」：严格区分历史证据与当前设置只读推演，不调用任何模型。"""
    brain = panel.brain
    items = store.state["items"]
    effective = _resolve(brain, target, items, now)
    values = effective["values"]
    sources = effective["sources"]
    ident = _identity(brain, target)
    is_group, gid, uid = ident["is_group"], ident["gid"], ident["uid"]
    sid = f"g:{gid}" if is_group else f"p:{uid}"

    # 1. 历史证据（严格来自本次运行期间 traces.arrivals 与 traces._rows）
    traces = getattr(panel, "traces", None)
    arrivals = []
    replies = []
    if traces is not None:
        for row in list(getattr(traces, "arrivals", ())):
            if row.get("sid") != sid:
                continue
            if uid and is_group and row.get("uid") != uid:
                continue
            arrivals.append(dict(row))
            if len(arrivals) >= 6:
                break
        rows_map = getattr(traces, "_rows", {})
        for item in reversed(list(rows_map.values())):
            r = item.get("row") or {}
            if r.get("sid") != sid:
                continue
            if uid and is_group and r.get("uid") != uid:
                continue
            replies.append({
                "id": r.get("id"),
                "ts": r.get("ts"),
                "reason": r.get("reason", ""),
                "outcome": r.get("outcome", ""),
                "model": r.get("model", ""),
                "elapsed": r.get("elapsed"),
                "calls": r.get("calls"),
            })
            if len(replies) >= 6:
                break

    # 2. 当前设置检查（明确标注为「当前设置」，不冒充历史当时状态）
    plugin_enabled = brain.enabled()
    basic_allowed = brain.group_allowed(gid) if is_group else brain.private_allowed()
    owner = getattr(panel, "owner", None)
    route_mod = (getattr(owner, "modules", None) or {}).get("route") if owner is not None else None
    route_running = bool(getattr(owner, "_running", {}).get("route", True)) if owner is not None else True
    # 与实际 gate 同一口径：名单放行，或发言人是宿主管理员。白饭主人没有单独的例外。
    host_admin = ident["host_admin"]
    if route_mod is not None and route_running and callable(getattr(route_mod, "allowed", None)):
        roster_listed = bool(route_mod.allowed("groups", gid) if is_group else route_mod.allowed("people", uid))
        route_allowed = roster_listed or host_admin is True
    else:
        roster_listed = route_allowed = True
    roster_allowed = bool(basic_allowed and route_allowed)
    admin_passed = bool(route_allowed and not roster_listed)
    if not uid:
        identity_note = ""
    elif host_admin is True:
        identity_note = "该账号在 AstrBot 管理员名单内，不受会话名单限制。"
    elif host_admin is None:
        identity_note = "未能读取 AstrBot 管理员名单。若该账号是 AstrBot 管理员，则不受会话名单限制。"
    elif ident["owner"]:
        identity_note = "该账号是白饭主人，但不在 AstrBot 管理员名单内，会话名单对其同样生效。"
    else:
        identity_note = ""

    unavailable = ""
    if not getattr(owner, "chat_active", True) or getattr(owner, "settings_error", ""):
        unavailable = "白饭聊天模块当前未运行"
    elif (connection := getattr(owner, "connection_scope", None)):
        code, note = connection.attention()
        if code == "error" or (not connection.active and code):
            unavailable = note

    called_only = bool(values.get("air.called_only")) if is_group else False
    called_source = sources.get("air.called_only", "全局") if is_group else ""
    called_until = _rule_ends(brain, target, items, now).get("air.called_only", "") if (is_group and called_only) else ""
    max_per_hour = values.get("air.max_per_hour") if is_group else None
    cool_seconds = values.get("air.cooldown") if is_group else None
    air_state = None
    air_enabled = is_group and bool(_get(brain.config, "air.enabled"))
    muted_until = 0
    if is_group and gid:
        a = brain.airs.get(gid)
        if a is not None:
            if callable(getattr(a, "hourly_chimes", None)):
                replies_last_hour = int(a.hourly_chimes(now))
            else:
                replies_last_hour = sum(1 for t in getattr(a, "chimes", ()) if now - t <= 3600)
            last_bot_ts = getattr(a, "last_bot_ts", 0)
            since_last = max(0, int(now - last_bot_ts)) if last_bot_ts else None
            muted_until = a.muted_until if a.muted_until > now else 0
            air_state = {
                "muted_until": muted_until,
                "pending": a.pending_until > now,
                "replies_last_hour": replies_last_hour,
                "max_per_hour": max_per_hour,
                "seconds_since_last_reply": since_last,
                "cool_seconds": cool_seconds,
            }

    resolved = _resolved_model(brain, target, effective, now, panel)
    route_sim = resolved.get("simulated") or {}
    route_blocked = bool(route_sim.get("blocked"))
    route_block_reason = str(route_sim.get("reason") or "没有可用线路")

    # 3. 结论汇总（优先基于最近一条历史证据；若无记录则走只读推演）
    has_history = bool(arrivals or replies)
    headline = ""
    evidence_items = []
    next_actions = []

    no_hist_prefix = "" if has_history else "本次运行期间暂无该会话的收信或回复记录；"
    if not plugin_enabled:
        headline = no_hist_prefix + "白饭总开关当前已关闭"
        next_actions.append({"id": "open_config", "label": "去设置开启总开关"})
    elif unavailable:
        headline = no_hist_prefix + unavailable
        next_actions.append({"id": "open_status", "label": "查看运行状态与连接"})
    elif not roster_allowed:
        if not basic_allowed:
            headline = no_hist_prefix + ("当前该群不在白饭允许名单中" if is_group else "私聊总开关当前已关闭")
        else:
            headline = no_hist_prefix + (
                "当前该群不在会话名单放行范围内（已被分流名单拦截）"
                if is_group
                else "当前该私聊不在会话名单放行范围内（已被分流名单拦截）"
            )
        next_actions.append({"id": "open_roster", "label": "检查群聊与私聊名单"})
    elif route_blocked:
        headline = no_hist_prefix + f"模型分流此刻没有可用线路（{route_block_reason}），消息进来也不会回"
        next_actions.append({"id": "open_routing", "label": "检查模型与线路状态"})

    latest_arr = arrivals[0] if arrivals else None
    latest_rep = replies[0] if replies else None

    if latest_arr:
        evidence_items.append({
            "kind": "arrival",
            "ts": latest_arr.get("ts"),
            "outcome": latest_arr.get("outcome", ""),
            "detail": latest_arr.get("detail", ""),
            "to_bot": bool(latest_arr.get("to_bot", False)),
            "rule_source": latest_arr.get("rule_source", ""),
            "rule_until": latest_arr.get("rule_until", ""),
        })
    if latest_rep:
        evidence_items.append({
            "kind": "reply",
            "ts": latest_rep.get("ts"),
            "outcome": latest_rep.get("outcome", ""),
            "reason": latest_rep.get("reason", ""),
            "model": latest_rep.get("model", ""),
        })

    if has_history or not headline:
        # 有历史时，标题只说明最近的记录。现时开关、名单和线路另见只读推演。
        arr_ts = latest_arr["ts"] if latest_arr else 0
        rep_ts = latest_rep["ts"] if latest_rep else 0
        if latest_arr and arr_ts >= rep_ts:
            out = latest_arr.get("outcome", "")
            det = latest_arr.get("detail", "")
            if out == "仅被叫未点名":
                src = latest_arr.get("rule_source") or "当时未记录"
                headline = f"最近一条消息未点名⟨白饭⟩，当时处于「只在被叫时回复」（来源：{src}）"
            elif out == "读空气跳过":
                headline = f"最近一条消息被群聊读空气跳过（原因：{det or '当前未触发插话条件'}）"
                next_actions.append({"id": "open_scope", "label": "调整本群活跃度"})
            elif "忽略" in out or "拦截" in out or "名单" in out:
                headline = f"最近一条消息未进入回复流程（{out}）"
                next_actions.append({"id": "open_roster", "label": "检查名单与权限"})
            else:
                headline = f"最近一条收信记录：{out}" + (f"（{det}）" if det else "")
        elif latest_rep:
            out = latest_rep.get("outcome", "")
            if out == "已发" or out == "已发送":
                headline = "最近一轮已确认发出，未见被拦或报错记录"
            elif "未确认" in out and latest_rep.get("calls") == 0:
                headline = "最近一轮没等到模型回话，也没有发出去的记录"
                next_actions.append({"id": "open_routing", "label": "检查模型与线路状态"})
            elif "未确认" in out or "发送失败" in out:
                headline = f"最近一轮模型已生成但投递状态为「{out}」，请检查 QQ 端连接与风控"
                next_actions.append({"id": "open_status", "label": "查看运行状态与连接"})
            elif "静默" in out or "空" in out or "不回" in out:
                headline = f"最近一轮已请求模型，但模型选择静默/返回空内容（{out}）"
                next_actions.append({"id": "open_recent", "label": "去回复记录查看详情"})
            elif "错" in out or "败" in out or "超时" in out or "限" in out:
                headline = f"最近一轮调用模型失败（{out}）"
                next_actions.append({"id": "open_routing", "label": "检查模型与线路状态"})
            else:
                headline = f"最近一轮回复状态：{out}"
        else:
            headline = "本次运行期间暂无该会话的收信或回复记录，以下为按当前设置的只读推演"

    if is_group and called_only:
        next_actions.append({"id": "disable_called_only", "label": "关闭「只在被叫时回复」"})
    if not any(a["id"] == "open_recent" for a in next_actions):
        next_actions.append({"id": "open_recent", "label": "查看该会话回复记录"})

    # 4. 只读推演。宿主唤醒、昵称或引用、普通群消息在 incoming 中走不同分支。
    sim_named = sim_quoted = ""
    if not plugin_enabled:
        sim_unmentioned = "不会回复：白饭总开关已关闭"
        sim_mentioned = "不会回复：白饭总开关已关闭"
    elif unavailable:
        sim_unmentioned = sim_mentioned = "不会回复：" + unavailable
    elif not roster_allowed:
        if not basic_allowed:
            why_block = "不会回复：当前群不在白饭生效群号内" if is_group else "不会回复：私聊总开关当前已关闭"
        else:
            why_block = "不会回复：当前会话被会话名单拦截（未放行）"
            if identity_note and host_admin is not True:
                why_block += "。" + identity_note
        sim_unmentioned = why_block
        sim_mentioned = why_block
    elif route_blocked:
        sim_unmentioned = sim_mentioned = f"不会回复：模型分流此刻没有可用线路（{route_block_reason}）"
    elif is_group:
        sim_mentioned = "会进入回复流程：由 AstrBot 识别为 @⟨白饭⟩或唤醒词"
        if muted_until:
            until = _format_until(muted_until, sc.offset(brain), now)
            sim_named = sim_quoted = sim_unmentioned = f"不会回复：本群临时闭嘴至 {until}"
        elif _optional_paused(brain, gid, uid, now):
            sim_named = sim_quoted = sim_unmentioned = "已达到预算门槛，暂停可选模型回复"
        else:
            sim_named = "识别到⟨白饭⟩的名字且没在叫别人，会进入回复流程"
            sim_quoted = "引用的是⟨白饭⟩自己的消息，会进入回复流程"
            if called_only:
                until_note = f"（至 {called_until}）" if called_until else ""
                sim_unmentioned = f"不会主动插话：当前生效「只在被叫时回复」（来源：{called_source}{until_note}）"
            elif not air_enabled:
                sim_unmentioned = "主动插话已关闭，刚聊完接着说仍可能收到回复"
            elif air_state and air_state["pending"]:
                sim_unmentioned = "上一句还没说完，暂不主动插话"
            elif air_state and max_per_hour and air_state["replies_last_hour"] >= max_per_hour:
                sim_unmentioned = f"可能被限频跳过：近 1 小时已插话 {air_state['replies_last_hour']}/{max_per_hour} 次"
            elif (air_state and cool_seconds and air_state["seconds_since_last_reply"] is not None
                  and air_state["seconds_since_last_reply"] < cool_seconds):
                sim_unmentioned = (
                    f"可能被冷却跳过：距上次发言 {air_state['seconds_since_last_reply']} 秒（冷却 {cool_seconds} 秒）"
                )
            elif values.get("air.talkativeness") == 0:
                sim_unmentioned = "群聊活跃度为 0，普通消息不会增加插话意愿，仍可能续聊"
            else:
                sim_unmentioned = "按当前群聊活跃度与读空气条件决定是否插话"
    else:
        sim_unmentioned = sim_mentioned = "会正常进入私聊回复流程"
    if sim_mentioned.startswith("会") and (nap := _asleep_now(brain, uid, host_admin)):
        # 她这会儿按日程在睡：和 life_state.verdict 同一口径，只读不叫醒
        skip = "不会回复：⟨她⟩在睡觉，"
        if nap == "silent" or nap == "private" and is_group:
            sim_unmentioned = sim_mentioned = skip + ("睡着时谁都不回" if nap == "silent" else "睡着时群里不回")
            sim_named = sim_quoted = ""
        elif nap in ("called", "delay", "wake"):
            if is_group:
                sim_unmentioned = skip + "这条没叫到⟨她⟩"
            if nap != "called":
                sim_mentioned = "⟨她⟩在睡觉，" + ("醒了再回" if nap == "delay" else "会被叫醒来回")
                sim_named = sim_quoted = ""
                if not is_group:
                    sim_unmentioned = sim_mentioned
    if admin_passed and plugin_enabled and roster_allowed and not route_blocked and not unavailable:
        passed = "（名单未放行，因 AstrBot 管理员身份通过）"
        sim_unmentioned += passed
        sim_mentioned += passed

    return {
        "target": target,
        "sid": sid,
        "now": now,
        "has_history": has_history,
        "headline": headline,
        "history": {
            "note": "仅统计本次白饭启动后的真实收信与回复痕迹，不反推重载前历史。",
            "arrivals": arrivals,
            "replies": replies,
            "evidence": evidence_items,
        },
        "current": {
            "note": "以下为当前生效配置与运行状态，不代表历史消息发生时的旧设置。",
            "plugin_enabled": plugin_enabled,
            "roster_allowed": roster_allowed,
            "roster_listed": roster_listed,
            "identity": {"owner": ident["owner"], "host_admin": host_admin, "note": identity_note},
            "called_only": called_only,
            "called_only_source": called_source,
            "called_only_until": called_until,
            "air_enabled": air_enabled,
            "air_state": air_state,
            "route_blocked": route_blocked,
            "resolved_model": resolved,
        },
        "simulation": {
            "note": "基于当前设置的只读推演，不调用模型，不写入聊天记录。",
            "if_unmentioned": sim_unmentioned,
            "if_mentioned": sim_mentioned,
            "if_named": sim_named or sim_mentioned,
            "if_quoted": sim_quoted or sim_mentioned,
        },
        "next_actions": next_actions,
    }


def _tones(item, clock):
    """这个范围常规和正在生效的定时、临时取值。"""
    return [item["values"], *(row["values"] for start, _, row in _windows(item["rules"], item["temporary"], clock, 1)
                              if start == clock[0])] if item else []


def _scope_summary(brain, items, now, tz):
    """只读两项当前覆盖，不逐个查询会话、模型或成员。"""
    clock = _clock(tz, now)
    groups, tones = [], []
    tone_count = members = 0
    next_change = clock[0] + _DAY
    defaults = _presets(brain)
    global_windows = list(_windows(defaults["rules"], defaults["temporary"], clock, _DAY))
    global_called = _get(brain.config, "air.called_only")
    for target, item in items.items():
        windows = list(_windows(item["rules"], item["temporary"], clock, _DAY))
        active = []
        for start, end, row in windows:
            if "air.called_only" not in row["values"] and "context.personality" not in row["values"]:
                continue
            if start == clock[0]:
                active.append(row)
                next_change = min(next_change, end)
            else:
                next_change = min(next_change, start)
        active.append(item)
        for row in active:
            if "context.personality" in row["values"]:
                tone_count += 1
                if len(tones) < 12:
                    tones.append(dict(target=target, value=row["values"]["context.personality"]))
                break
        if not target.startswith("g:"):
            continue
        for row in active:
            if "air.called_only" not in row["values"]:
                continue
            if target.count(":") == 2:
                members += 1
                break
            temp = row is item["temporary"]
            if "air.called_only" in item["values"]:
                until = _called_end(windows, clock[0], item["values"]["air.called_only"])
            else:
                until = _called_end(windows + global_windows, clock[0], global_called)
            groups.append(dict(target=target, called=row["values"]["air.called_only"],
                               until=until, temporary=temp,
                               only=len(row["values"]) == 1))
            break
    from ..core import scope_persona
    store = scope_persona.attach(brain)
    for target in store.state["items"] if store else ():
        # 绑了工坊性格的范围也算单独设过性格，显示绑着的名字，不显示被它盖住的档位。
        _, snap = scope_persona.choose(items, store.state["items"], [target], tz, now)
        if snap and not snap["level"]:
            listed = any("context.personality" in v for v in _tones(items.get(target), clock))
            tone_count += not listed
            tones = [dict(target=target, value=redact(snap["name"])), *(t for t in tones if t["target"] != target)][:12]
    groups.sort(key=lambda g: (not g["called"], not g["temporary"], g["until"] or float("inf")))
    return dict(air=bool(_get(brain.config, "air.enabled")), groups=groups[:32],
                quietCount=len(groups), quietActive=sum(g["called"] for g in groups),
                members=members, tones=tones, toneCount=tone_count, next=next_change)


def _get_view(panel, target, store, now):
    brain = panel.brain
    state = store.state
    items = state["items"]
    result = {
        "target": target,
        "revision": _rev(panel, store),
        "now": now,
        "tz": sc.offset(brain),
        "undo": list(state["undo"]),
        "history": sc.public_history(state),
        "writable": panel._writable(),
    }
    from .tune import bindings, bound_keys
    result["keys"] = sorted({*items, *bound_keys(brain, now)})
    result["labels"] = {k: f["name"] for k, f in _FIELDS.items() if k in sc.NEXT_KEYS}
    result["labels"].update({k: t[0] for k, t in sc.TONES.items()})
    result["labels"].update(
        {
            "chat.model": "聊天模型",
            "chat.fallback": "备用模型",
            "paint.limit": "每日画图上限",
            "sticker.album": "指定表情图库",
            "reach.cap": "每日主动联系上限",
            "reach.gap": "主动联系至少间隔",
        }
    )
    if not target:
        result["summary"] = _scope_summary(brain, items, now, result["tz"])
        return result
    fields = _fields(target, _providers(brain), brain)
    presets = []
    for preset in _BUILTIN + _presets(brain).get("items", []):
        selected = {k: v for k, v in preset["values"].items() if k in fields}
        if selected:
            presets.append(
                {
                    "name": redact(preset["name"]),
                    "values": selected,
                    "omitted": len(preset["values"]) - len(selected),
                }
            )
    effective = _resolve(brain, target, items, now)
    return dict(
        result,
        fields=fields,
        presets=presets,
        persona=bindings(brain, target, now),
        item=items.get(target, sc.empty()),
        effective=effective,
        resolved_model=_resolved_model(brain, target, effective, now, panel),
    )


def handle(panel, data):
    try:
        return _handle(panel, data)
    except (TypeError, KeyError, IndexError, OverflowError, ValueError, RecursionError):
        raise PanelError("会话设置格式错误，请核对对象、时间和选项。") from None


def _preview_signature(brain, before, after, targets, now):
    # 批量复制及整批撤回时同时核对每个目标。等待确认期间时段发生变化须重新预览。
    fingerprint = sha256()
    for target in targets:
        for state in (before, after):
            point = _resolve(brain, target, state["items"], now)
            fingerprint.update(_encoded([point["values"], point["sources"]]))
    return fingerprint.digest()


def _handle(panel, data):
    if panel is None or getattr(panel, "brain", None) is None or getattr(panel.brain, "closed", False):
        raise PanelError("白饭正在重载，请稍后刷新。", "offline")
    store = sc.attach(panel.brain)
    sc.validate(store is not None and not store.error, store.error if store else "会话目录不可用。")
    action, target = data["action"], data.get("target", "")
    now = int(time.time())
    with store.lock:
        if action == "scope_get":
            sc.validate(target == "" or sc.valid_target(target))
            return _get_view(panel, target, store, now)
        if action == "scope_diagnose":
            sc.validate(sc.valid_target(target))
            return _diagnose(panel, target, store, now)
        sc.validate(panel._writable(), "当前会话设置只读。")
        if data.get("revision") != _rev(panel, store):
            raise PanelError("设置已更新，请重新载入后核对。", "conflict")
        if action == "scope_preview":
            sc.validate(sc.valid_target(target))
            state = deepcopy(store.state)
            details = _change(panel, target, data, state, now)
            token = secrets.token_hex(16)
            result = _resolve(panel.brain, target, state["items"], now)
            keys = tuple(row["key"] for row in details["diffs"])
            digest = _preview_signature(panel.brain, store.state, state, keys, now)
            panel._scope_preview = (token, now + 120, state, target, data["revision"], keys, digest)
            return dict(token=token, expires=now + 120, effective=result, **details)
        if action == "scope_save":
            pending = getattr(panel, "_scope_preview", None)
            sc.validate(
                pending
                and pending[0] == data.get("token")
                and now < pending[1]
                and target == pending[3]
                and pending[4] == data["revision"]
                and data.get("confirm") is True,
                "预览已经失效，请重新核对。",
            )
            digest = _preview_signature(panel.brain, store.state, pending[2], pending[5], now)
            sc.validate(digest == pending[6], "定时设置已发生变化，请重新预览。")
            panel._scope_preview = None
            entry = pending[2]["history"][0]
            entry["ts"] = now
            if entry["actor"]:
                entry["actor"] = sc._operator(entry["actor"][:24])
            store.commit(pending[2])
            return {"message": "已保存，从下一轮生效。"}
        raise PanelError("未知会话操作。")
