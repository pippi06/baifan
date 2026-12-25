"""只迁移选中的聊天线路引用。名单、临时分流、费率、许可和授权必须独立确认。"""

from __future__ import annotations

import hashlib
import secrets
import time
from collections import Counter, defaultdict
from copy import deepcopy

from ...panel.configuration import (
    _KEY,
    _LIMIT,
    _check_disk,
    _check_value,
    _commit,
    _encoded,
    _get,
    _sensitive,
)
from .dispatch_rules import LIMIT, SCOPES, TASKS, check_state, label, require

PATHS = {
    **{"route." + k: v for k, v in SCOPES.items()},
    "memory.provider_id": "记忆整理",
    "dream.provider_id": "做梦",
    "life.provider_id": "日程",
    "sticker.vision_provider_id": "识图",
    "qzone.provider_id": "空间文案",
    "decision.provider_id": "决策",
    "reflect.provider_id": "反思",
}


def inventory(router, providers):
    """只输出用途和计数。会话编号、密钥、URL、内部标识不发给浏览器。"""
    brain, saved = router.owner.brain, router.owner.config
    secret = _get(saved, _KEY)
    refs = defaultdict(lambda: [Counter(), Counter()])

    def add(pid, title, manual=False, count=1):
        if label(pid) and not _sensitive(pid, secret):
            refs[pid][int(manual)][title] += count

    for path, name in PATHS.items():
        pid = _get(saved, path)
        add(pid, name + "默认")
        active = _get(brain.config, path)
        if active != pid:
            add(active, name + "运行值（待重载）", True)
    cfg = router.state["config"]
    for part, suffix in (("tasks", "任务"), ("fallbacks", "备用")):
        for task, pid in cfg[part].items():
            add(pid, SCOPES.get(task, task) + suffix)
    for key, title in (("groups", "指定群聊"), ("people", "指定个人")):
        for pid in cfg[key].values():
            add(pid, title)
    for scope in cfg["allowed"].values():
        for pid in scope:
            add(pid, "会话线路许可", True)
    for item in router.state["schemes"].values():
        for pid in item.values():
            add(pid, "收藏分流方案")
    add(cfg["smart"]["provider"], "智能升档")
    temp = router._temporary(time.time())
    if temp:
        add(temp["provider"], "进行中的限时切换", True)
    finance = getattr(brain, "finance", None)
    for rule in (
        (getattr(finance, "_config", None) or {}).get("budget", {}).get("rules", [])
    ):
        add(rule["provider"], "月预算降档来源", True)
        add(rule["target"], "月预算降档目标", True)
    presets = getattr(brain, "_preset_store", None)
    state = getattr(presets, "state", {})
    for kind, title in (("items", "自定义全局预设"), ("rules", "全局定时预设")):
        for item in state.get(kind, []):
            for pid in item.get("routes", {}).values():
                add(pid, title, True)
    temporary = state.get("temporary")
    if temporary and temporary["until"] > time.time():
        for pid in temporary.get("routes", {}).values():
            add(pid, "生效中的全局限时预设", True)
    from ...core.scoped import dependencies

    for pid, count in dependencies(brain).items():
        add(pid, "会话专属设置", count=count)

    def lines(counts):
        return [name + (f" × {n}" if n > 1 else "") for name, n in counts.items()]

    return [
        {
            "id": pid,
            "loaded": pid in providers,
            "count": sum(automatic.values()),
            "items": lines(automatic),
            "manual": lines(manual),
        }
        for pid, (automatic, manual) in sorted(
            refs.items(), key=lambda item: (item[0] in providers, item[0])
        )
    ]


def _draft(router, providers, old, new):
    """每次都从当前状态生成，不接收客户端传来的配置快照。"""
    require(
        label(old) and label(new) and new in providers and old != new,
        "请选择不同的已加载目标线路。",
    )
    require(
        not _sensitive(new, _get(router.owner.config, _KEY)),
        "请勿使用含凭据的线路名称。",
    )
    row = next((x for x in inventory(router, providers) if x["id"] == old), None)
    require(
        not getattr(getattr(router.owner.brain, "_scope_store", None), "error", ""),
        "会话设置读取失败，无法核对完整引用。请先修复会话设置文件后重载。",
    )
    require(
        not getattr(getattr(router.owner.brain, "_preset_store", None), "error", ""),
        "无法核对预设引用。请先修复预设文件后重载。",
    )
    require(row and row["count"], "该线路没有可批量迁移的引用。")
    state, cfg = deepcopy(router.state), deepcopy(dict(router.owner.config))
    parts = state["config"]
    paths = []
    for path in PATHS:
        if _get(cfg, path) == old:
            _check_value(path, new)
            section, field = path.split(".")
            cfg[section][field] = new
            paths.append(path)
    require(len(_encoded(cfg)) <= _LIMIT, "配置文件已达上限，请先精简。")
    if (
        "sticker.vision_provider_id" in paths
        or parts["tasks"].get("识图") == old
        or parts["fallbacks"].get("识图") == old
    ):
        require(providers[new]["image"], "识图任务依赖此线路，请换用支持图片的目标。")
    if (
        parts["smart"]["provider"] == old
        and parts["smart"]["enabled"]
        and parts["smart"]["image"]
    ):
        require(providers[new]["image"], "带图升档依赖此线路，请选择支持图片的目标。")
    for mapping in (
        parts["tasks"],
        parts["fallbacks"],
        parts["groups"],
        parts["people"],
        parts["smart"],
        *state["schemes"].values(),
    ):
        for k in mapping:
            if mapping[k] == old:
                mapping[k] = new
    state["undo"] = None
    check_state(state)
    return row, state, cfg, paths


def migrate(router, panel, data, providers, revision, apply):
    from ...core.scoped import dependencies, remap

    required = {"old", "new", "revision", "action"} | (
        {"confirm", "token"} if apply else set()
    )
    require(set(data) - {"session"} == required)
    old, new = data["old"], data["new"]
    row, state, cfg, paths = _draft(router, providers, old, new)
    snapshot = getattr(getattr(router.owner.brain, "_scope_store", None), "state", None)
    fingerprint = hashlib.sha256(
        _encoded([revision, row, old, new, paths, cfg, snapshot])
    ).hexdigest()
    now = time.time()
    if not apply:
        token = secrets.token_urlsafe(24)
        router._migration = (now + 120, token, fingerprint)
        return dict(
            token=token,
            **row,
            new=new,
            reload=any(not p.startswith("route.") for p in paths),
            warning="线路许可、预算、全局预设和进行中的临时切换须单独核对。原分流撤销记录将清除。",
        )
    preview = getattr(router, "_migration", None)
    router._migration = None
    require(
        data["confirm"] is True
        and preview
        and now < preview[0]
        and data["token"] == preview[1]
        and fingerprint == preview[2],
        "迁移预览已失效，请重新核对。",
    )
    live = [p for p in paths if p.startswith("route.") and router.enabled]

    def write():
        router._write(state, (lambda: _commit(panel, cfg, live)) if paths else None)

    if dependencies(router.owner.brain).get(old):
        remap(router.owner.brain, old, new, write)
    else:
        write()
    if live:
        route = router.owner.modules["route"]
        route.config = {**route.config, **{p.split(".")[1]: new for p in live}}
    panel._revision = secrets.token_urlsafe(18)
    router._previews.clear()
    msg = "迁移完成。"
    if len(paths) > len(live):
        msg += "后台默认值或停用中的配置需重载。"
    if row["manual"]:
        msg += "请核对保留项目。"
    return router._view(panel, providers, msg)


# 批量选择只处理明确列出的语言任务。后续新增任务时，需单独确认它的能力与继承规则。
_LANGUAGE_DEFAULTS = {
    **{"route." + key: key for key in SCOPES},
    "memory.provider_id": "记忆整理",
    "dream.provider_id": "做梦",
    "life.provider_id": "日程",
    "reflect.provider_id": "反思",
    "qzone.provider_id": "空间",
    "decision.provider_id": "决策",
}
_LANGUAGE_DIRECT = {"分享", "签名", "主动私聊", "解签", "点歌", "吐槽", "绘图润色"}


def _language_draft(router, providers, provider):
    saved = router.owner.config
    require(
        label(provider) and provider in providers
        and not _sensitive(provider, _get(saved, _KEY))
        and not _sensitive(provider, _get(router.owner.brain.config, _KEY)),
        "请选择已加载的语言模型，请勿使用含凭据的提供商名称。",
    )
    state, cfg = deepcopy(router.state), deepcopy(dict(saved))
    rules = state["config"]
    defaults = set(_LANGUAGE_DEFAULTS.values())
    skip = {key for key in defaults | _LANGUAGE_DIRECT if rules["fallbacks"].get(key) == provider}
    active, stored = router._defaults(), router._defaults(False)
    # 备用冲突时整项保留。管理员还可能在重载前跟随当前普通私聊，两个时点均须检查。
    if "admin_private" in skip and (
        (not stored["admin_private"] and stored["private"] != provider)
        or (router.enabled and not active["admin_private"] and active["private"] != provider)
    ):
        skip.add("private")
    if ("做梦" in skip and not (router.enabled and rules["tasks"].get("做梦"))
            and not str(_get(saved, "dream.provider_id") or "").strip()
            and _get(saved, "memory.provider_id") != provider):
        skip.add("记忆整理")

    paths, live, tasks = [], [], []
    for path, key in _LANGUAGE_DEFAULTS.items():
        if key in skip:
            continue
        publish = key in SCOPES and router.enabled
        if _get(saved, path) == provider and (not publish or active[key] == provider):
            continue
        _check_value(path, provider)
        section, field = path.split(".")
        cfg.setdefault(section, {})[field] = provider
        paths.append(path)
        if publish:
            live.append(path)
    for task in TASKS:
        if task in skip or (task not in defaults and task not in _LANGUAGE_DIRECT):
            continue
        value = provider if task in _LANGUAGE_DIRECT else ""
        if rules["tasks"].get(task, "") != value:
            rules["tasks"][task] = value
            tasks.append(task)
    if any(path.startswith("route.") for path in paths):
        state["undo"] = None
    require(len(_encoded(cfg)) <= _LIMIT, "配置文件已达上限，请先精简。")
    require(len(_encoded(check_state(state))) <= LIMIT, "分流数据过大，请删除不需要的方案后再试。")
    # 只清空任务主选时，其已保存的默认值也有可能尚未发布到后台。
    pending_inherited = any(
        key in tasks and _get(router.owner.brain.config, path) != provider
        for path, key in _LANGUAGE_DEFAULTS.items()
    )
    result = dict(
        provider=provider, paths=paths, tasks=tasks,
        skipped=[SCOPES.get(k, k) for k in (*SCOPES, *TASKS) if k in skip],
        reload=len(paths) > len(live) or pending_inherited or bool(tasks and not router.enabled),
    )
    return result, state, cfg, live


def language(router, panel, data, providers, revision, apply):
    """仅接收目标提供商，预览与确认都从服务端当前配置构造改动。"""
    fields = {"action", "revision", "provider"} | ({"confirm", "token"} if apply else set())
    require(set(data) - {"session"} == fields)
    result, state, cfg, live = _language_draft(router, providers, data["provider"])
    fingerprint = hashlib.sha256(_encoded([revision, data.get("session"), router.owner.config, result])).hexdigest()
    now = time.time()
    if not apply:
        token = secrets.token_urlsafe(24)
        router._language_preview = (now + 120, token, fingerprint)
        return dict(token=token, **result)
    preview = getattr(router, "_language_preview", None)
    router._language_preview = None
    require(
        data["confirm"] is True and preview and now < preview[0]
        and data["token"] == preview[1] and fingerprint == preview[2],
        "语言模型预览已失效，请重新核对。",
    )
    if not result["paths"] and not result["tasks"]:
        return router._view(panel, providers, "没有需要更改的语言模型。")
    # 只改分流任务也依赖已保存的常规值。磁盘已被修改时，不能清空主选后跟随另一个模型。
    if not result["paths"]:
        _check_disk(router.owner.config)
    # 先持久化分流，常规设置写入或备份失败时由 _write 恢复原分流文件。
    router._write(state, (lambda: _commit(panel, cfg, live)) if result["paths"] else None)
    if live:
        route = router.owner.modules["route"]
        route.config = {**route.config, **{path.split(".")[1]: data["provider"] for path in live}}
    panel._revision = secrets.token_urlsafe(18)
    router._previews.clear()
    message = "已保存语言模型。"
    if result["skipped"]:
        message += "已保留" + "、".join(result["skipped"]) + "的原设置。"
    if result["reload"]:
        message += "部分设置需要重载白饭。"
    if not router.enabled:
        message += "分流未开启，任务主备和聊天分流需开启后重载。"
    return router._view(panel, providers, message)
