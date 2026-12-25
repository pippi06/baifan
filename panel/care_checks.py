"""只做本地检查。诊断结果限于确定的分类、统计与处置建议。"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import time
from contextlib import closing
from importlib.util import find_spec

from ..core.automation_store import TASKS
from ..runtime import LABELS, ROOT, VERSION
from . import care_files as files
from .common import PanelError

_MODELS = {"鉴权失败", "提供商不存在", "请求限流", "请求超时", "临时故障", "调用失败"}
_TASKS = {v[0] for v in TASKS.values()}
_ALERTS = {
    "conflict": "旧分流插件冲突。保留配置和数据，移走旧插件代码后重载。",
    "readonly": "名单文件异常。请对照备份检查文件，修复后重载。",
    "unavailable": "名单服务不可用。检查分流模块和启动状态。",
    "check": "名单校验失败。消息已拦截，请检查分流模块。",
    "save": "名单保存失败。请检查可用空间和写入权限。",
}
_DB = {
    "chat": ("聊天与记忆", "", "baifan_chat.db", {"messages", "memories", "usage"}),
    "finance": ("财务账本", "", "finance.sqlite3", {"ledger", "actions", "config"}),
    "fun": ("娱乐记录", "_fun", "baifan_fun.db", {"counts", "quotes", "kv"}),
    "paint": ("画图账本", "_paint", "art.sqlite3", {"art", "policy"}),
}


def item(label, state, note, nav=""):
    return {"label": label, "state": state, "note": note, "nav": nav}


def _when(ts):
    return int(ts) if type(ts) in (int, float) and 0 < ts < 253402300799 else 0


def _event(ts, source, label, note, level):
    return {"ts": _when(ts), "source": source, "label": label, "note": note, "state": level}


def _models(panel, events):
    brain = panel.brain
    router = getattr(brain, "router", None)
    health = getattr(router, "health", None)
    rows = getattr(health, "rows", [])[:96]
    failed = 0
    for r in rows:
        if r.get("error"):
            error = r["error"]
            failed += 1
            events.append(
                _event(r.get("time"), "model", "模型调用", error if error in _MODELS else "调用失败", "bad")
            )
    cooling = sum(1 for r in getattr(health, "stats", {}).values() if r.get("until", 0) > time.time())
    paused = len(getattr(getattr(brain, "llm", None), "_paused", {}))
    try:
        from .laboratory import _providers

        routes = len(_providers(panel))
    except Exception:  # noqa: BLE001 - 兼容宿主的不同提供商实现，绝不回传异常内容。
        routes = None
    if routes is None:
        return item("模型接口", "watch", "无法核对已加载的线路，请检查宿主提供商设置。", "routing")
    if not routes:
        return item("模型接口", "bad", "未识别到可用文本模型，请核对提供商类型和线路标识。", "routing")
    message = f"{routes} 条已加载，{paused} 条暂停，{cooling} 条冷却。"
    message += f"最近 {len(rows)} 次调用中 {failed} 次失败。" if rows else "暂无最近调用记录。"
    if getattr(router, "error", "") or getattr(health, "warning", ""):
        message += "调度设置或历史记录异常，请核对分流页。"
        return item("模型接口", "watch", message, "routing")
    warn = cooling or paused or (rows and rows[0].get("error"))
    return item("模型接口", "watch" if warn else "ok" if rows else "wait", message, "routing")


def _connection(owner):
    scope = getattr(owner, "connection_scope", None)
    if scope is None:
        return item("平台连接", "wait", "宿主暂未提供连接状态。", "status")
    code, _ = scope.attention()
    if code:
        states = {
            "error": "连接档案异常。请核对备份并修复后重载。",
            "pending": "连接变更待重载。请暂停旧连接并核对新账号。",
            "shared": "连接实例与账号不匹配。请为每个账号使用独立实例。",
            "legacy": "旧档案归属待确认。请在运行状态中核对账号。",
            "unbound": "等待确认连接，暂不回复。",
            "other": "发现另一连接，原档案保持不变。",
        }
        return item(
            "平台连接",
            "bad" if code in {"shared", "error"} else "watch",
            states.get(code, "请在运行状态中核对连接。"),
            "status",
        )
    if scope.active and scope.verified:
        return item("平台连接", "ok", "本次启动已收到绑定账号的消息。在线状态以平台为准。", "status")
    return item("平台连接", "wait", "等待绑定账号发来消息，暂不判断是否在线。", "status")


def _modules(panel):
    rows = []
    owner = panel.owner
    for raw in panel._modules():
        key = raw["id"]
        state = "ok" if raw["active"] else "off"
        note = "运行中。" if raw["active"] else "已关闭。"
        if key in owner._collisions:
            state, note = "bad", "检测到旧插件冲突。请保留配置和数据，只移走旧版插件代码后重载。"
        elif key == "route" and getattr(owner.modules.get("route"), "_readonly", None):
            state, note = "bad", _ALERTS["readonly"]
        elif key == "chat" and owner._blocked:
            state, note = "bad", "名单服务不可用，白饭已暂停。请先处理分流异常。"
        elif key in owner._notices or raw["enabled"] and not raw["active"]:
            state, note = "watch", "模块未按设置启动，请核对运行状态，检查配置并重载。"
        elif raw["active"] != raw["enabled"]:
            state, note = "watch", "开关已修改，重载后生效。"
        elif raw["notice"]:
            state, note = "wait", "模块已加载，部分功能关闭。"
        rows.append(item(LABELS[key], state, note, "status"))
    return rows


def _days(config, default, floor):
    try:
        return max(int(config.get("basic", {}).get("keep_days", default)), floor)
    except (AttributeError, ValueError, OverflowError, TypeError):
        return None


def runtime(panel, pwd_hint=False):
    """仅在事件循环读取内存状态，绝不向平台或模型发送探测请求。"""
    owner, brain = panel.owner, panel.brain
    events = []
    modules = _modules(panel)
    checks = [_connection(owner), _models(panel, events)]
    if pwd_hint is True:
        checks.append(item("后台账号", "bad", "宿主提示仍在使用默认凭据，请尽快在 AstrBot 后台修改密码。"))
    if "route" in owner._collisions:
        checks.append(item("会话名单", "bad", _ALERTS["conflict"], "status"))
    elif "route" not in owner.modules or owner._blocked:
        checks.append(item("会话名单", "bad", _ALERTS["unavailable"], "status"))
    elif getattr(owner.modules["route"], "_save_error", ""):
        checks.append(item("会话名单", "bad", _ALERTS["save"], "roster"))
    elif owner.modules["route"]._readonly:
        checks.append(item("会话名单", "bad", _ALERTS["readonly"], "roster"))
    else:
        checks.append(item("会话名单", "ok", "名单服务已加载，管理员私聊故障提示沿用一小时限频。", "roster"))
    for (_, issue), until in getattr(owner, "_alert_until", {}).items():
        delta = until - time.monotonic()
        if issue in _ALERTS and 0 < delta <= 3600:
            events.append(
                _event(time.time() + delta - 3600, "admin", "管理员私聊提醒已触发", _ALERTS[issue], "watch")
            )
    if getattr(getattr(brain, "finance", None), "error", ""):
        checks.append(item("财务服务", "bad", "账本服务初始化失败，请检查数据库和存储权限。", "wallet"))
    auto = getattr(brain, "automation", None)
    if getattr(owner, "vault_queued", False):
        checks.append(item("备份恢复", "watch", "恢复已排队，请核对备份与重载状态。", "vault"))
    if auto is None or getattr(auto, "error", ""):
        checks.append(item("自动化服务", "watch", "自动化记录不可用，请核对任务和存储状态。", "automation"))
    if auto is not None:
        try:
            for row in auto.recent(50):
                status = row["status"]
                if status not in {"failed", "unknown"}:
                    continue
                task = row["task"] if row["task"] in _TASKS else "自动化任务"
                message = "执行失败，请查看任务记录。" if status == "failed" else "结果未知，请核对后再操作。"
                events.append(
                    _event(row.get("ts"), "task", task, message, "bad" if status == "failed" else "watch")
                )
        except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError):
            checks.append(item("任务记录", "watch", "暂时无法读取最近任务，请在自动化页面核对。", "automation"))
    book = getattr(getattr(owner.modules.get("paint"), "studio", None), "_book", None)
    if getattr(book, "_trim_told", False):
        try:
            if not book.trim_allowed():
                checks.append(item("画廊空间", "watch", "原图超过空间上限。请到画图的额度页核对要清的图，确认后才会自动清。", "art"))
        except (ValueError, OSError, sqlite3.Error):
            pass  # 账本读不了另有检查项报告
    active = {k for k, v in owner.modules.items() if v is not None} | {"chat", "finance"}
    # 画图账本首次接单才创建。读取 studio.book 属性本身会创建数据库。
    if getattr(getattr(owner.modules.get("paint"), "studio", None), "_book", None) is None:
        active.discard("paint")
    return {
        "version": VERSION,
        "modules": modules,
        "checks": checks,
        "events": events,
        "keep": {"chat": _days(brain.config, 30, 1), "fun": _days(owner.config.get("fun", {}), 90, 8)},
        "configured": panel._writable(),
        "pending": panel._config_pending,
        "active": active,
    }


def _database(path, expected, active, deep):
    try:
        if not files.directory(path.parent) or not files._safe(path):
            raise FileNotFoundError
        size = path.stat().st_size
        for suffix in ("-wal", "-shm", "-journal"):
            info = files._safe(path.with_name(path.name + suffix))
            if info:
                size += info.st_size
        if not deep:
            return "wait", "体检时核对数据库结构与完整性。", size
        if not path.stat().st_size:
            return "bad", "数据库为空，请检查备份。", size
        # 独立短时只读查询，不占用聊天连接的锁，不修改业务连接的中断回调。
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            end = time.monotonic() + 1.3
            db.set_progress_handler(lambda: int(time.monotonic() > end), 10000)
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table' LIMIT 512")}
            if not expected <= tables:
                return "bad", "缺少必要的数据表。升级前请核对版本和备份。", size
            if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                return "bad", "快速检查未通过，请先保留副本并核对备份。", size
        return "ok", "必要表齐全，SQLite 快速检查通过。", size
    except FileNotFoundError:
        return (
            ("bad", "找不到当前数据文件，请核对档案。", None)
            if active
            else ("off", "该账本尚未启用，暂无文件。", None)
        )
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) in {
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_INTERRUPT,
            sqlite3.SQLITE_LOCKED,
        }:
            return "watch", "数据库忙或检查超时，请在空闲时重试。", None
        return "watch", "无法只读检查，请核对文件权限。", None
    except (OSError, RuntimeError, sqlite3.Error):
        return "bad", "无法核对文件或数据库损坏，请检查备份和权限。", None


def _resources(root):
    cpu = mem = disk = free = total = None
    try:
        import psutil

        cpu = psutil.cpu_percent(interval=0.12)
        mem = psutil.virtual_memory().percent
    except (ImportError, AttributeError, RuntimeError, OSError, ValueError):
        pass
    try:
        total, _, free = shutil.disk_usage(root)
        disk = round(100 * (total - free) / total, 1) if total else None
    except OSError:
        pass
    return {"cpu": cpu, "memory": mem, "disk": disk, "free": free, "total": total}


def _compatibility(root, report):
    try:
        from astrbot import __version__

        host = __version__ if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){2}", __version__) else ""
    except (ImportError, TypeError):
        host = ""
    if not host:
        version = item("宿主兼容性", "wait", "未识别宿主版本，请核对 AstrBot 4.30.4 至 4.30.x。")
    elif not (4, 30, 4) <= tuple(map(int, host.split("."))) < (4, 31, 0):
        version = item("宿主兼容性", "bad", f"AstrBot {host} 未在兼容范围内。请核对 4.30.4 至 4.30.x。")
    else:
        version = item("宿主兼容性", "ok", f"AstrBot {host} 在白饭声明的版本范围内。")
    try:
        writable = (
            files.directory(root)
            and os.access(root, os.W_OK | os.R_OK | os.X_OK)
            and bool(root.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        )
    except (RuntimeError, OSError):
        writable = False
    permissions = item(
        "数据目录权限",
        "ok" if writable else "bad",
        "当前档案目录具备读写权限。" if writable else "无法核对读写权限。请检查目录路径、权限和挂载状态。",
    )
    storage = report["resources"]
    free = storage["free"]
    if free is None:
        space = item("磁盘空间", "watch", "未读到磁盘信息，升级前请检查可用空间。")
    elif free < 256 * 1024**2 or (storage["disk"] or 0) >= 95:
        space = item("磁盘空间", "watch", "可用空间偏低，请先腾出空间，另留备份所需容量。")
    else:
        space = item("磁盘空间", "ok", "未触发低空间提醒。完整备份还需预留副本空间。", "vault")
    settings = item(
        "配置与重载",
        "watch" if report["pending"] or not report["configured"] else "ok",
        "配置有待重载的改动。"
        if report["pending"]
        else "已识别保存接口和配置路径。"
        if report["configured"]
        else "无法确认宿主配置保存能力。",
        "config",
    )
    results = [version, permissions, settings, space]
    missing = []
    for module, name in (("PIL", "Pillow"), ("cryptography", "cryptography"),
                         ("aiohttp", "aiohttp"), ("yarl", "yarl"), ("psutil", "psutil")):
        try:
            if find_spec(module) is None:
                missing.append(name)
        except (ImportError, AttributeError, ValueError, OSError):
            missing.append(name)
    if not shutil.which("ffmpeg"):
        missing.append("FFmpeg（点歌转码可选）")
    if not shutil.which("ffprobe"):
        missing.append("ffprobe（音频时长检查）")
    if missing:
        results.append(item("运行依赖", "watch", "未发现 " + "、".join(missing) + "，对应功能可能受限。"))
    return results


def _roster(route):
    # 列表服务的 _writable 会更新运行状态。此处独立做同样的核对，只返回故障类别。
    path = getattr(route, "list_path", None)
    if path is None or route._readonly or getattr(route, "_save_error", ""):
        return None
    try:
        if not files.directory(path.parent):
            raise OSError
        info = files._safe(path)
        if not info and route._fresh:
            return None
        if not info or info.st_size > 16 * 1024**2 or route._read(path, legacy=True) != route._committed:
            raise ValueError
        if route._pending.exists():
            return item("名单备份", "watch", "有未完成的名单写入，请先核对主文件与快照。", "roster")
        mirror = files._safe(route._backup)
        if not mirror or mirror.st_size > 16 * 1024**2 or route._read(route._backup) != route._committed:
            return item("名单备份", "watch", "名单快照未能核对，请检查备份与目录权限。", "roster")
    except (OSError, TypeError, ValueError, AttributeError, RecursionError, RuntimeError):
        return item("会话名单", "bad", "名单文件异常或与运行中的名单不同。请核对备份，修复后重载。", "roster")
    return None


def inspect(root, report, deep, route=None):
    report["time"] = int(time.time())
    report["deep"] = deep
    if deep and route and (issue := _roster(route)):
        report["checks"] = [r for r in report["checks"] if r["label"] != issue["label"]] + [issue]
    report["resources"] = _resources(root)
    report["compat"] = _compatibility(root, report)
    report["cache"] = files.inventory(root)
    active = report.pop("active")
    report["databases"] = []
    for key, (title, suffix, name, expected) in _DB.items():
        folder = root.parent / (ROOT + suffix) if suffix else root
        state, note, size = _database(folder / name, expected, key in active, deep)
        report["databases"].append(dict(**item(title, state, note), bytes=size))
    if any(r["bytes"] is None for r in report["cache"]):
        report["checks"].append(item("缓存目录", "watch", "部分目录无法安全读取，请检查链接、权限与目录大小。"))
    try:
        policy = files.policy(root)
    except PanelError as exc:
        report["checks"].append(item("保留设置", "bad", str(exc)))
        policy = None
    try:
        records = files.logs(root)
    except PanelError as exc:
        report["checks"].append(item("维护记录", "watch", str(exc)))
        records = []
    pending = [
        r
        for group in ("modules", "checks", "compat", "databases")
        for r in report[group]
        if r["state"] in {"bad", "watch"}
    ]
    if deep:
        if files.log(root, "scan", len(pending), bool(pending)):
            records = files.logs(root)
        else:
            report["checks"].append(item("体检记录", "watch", "本次结果未写入维护记录，请核对文件和权限。"))
    for row in records:
        action, n = row["action"], row["count"]
        note = (
            f"{n} 项需关注"
            if action == "scan"
            else f"保存 {n} 个自动清理类别"
            if action == "policy"
            else f"清理 {n} 项" + ("，部分未处理" if row["warn"] else "")
        )
        report["events"].append(
            _event(row["ts"], "care", files.LOG_ACTIONS[action], note, "watch" if row["warn"] else "ok")
        )
    report["events"].sort(key=lambda row: -row["ts"])
    report["records"] = len(records)
    report["policy"] = policy
    return report
