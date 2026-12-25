"""系统维护。预览票据只驻留于签发它的管理员会话，清理以复核后的清单为准。"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from pathlib import Path

from . import care_checks as checks
from . import care_files as files
from .common import PanelError

_FIELDS = {
    "care_get": set(),
    "care_scan": set(),
    "care_preview": {"mode", "spec", "revision"},
    "care_apply": {"mode", "token", "confirm"},
}
_EXPIRED = "确认已失效，请重新预览。"
_STALE = "保留设置、当前档案或清理范围已改变，请刷新后重新预览。"


async def _run(owner, fn, *args):
    # 网络请求取消不会结束工作线程。锁也在工作线程持有，避免取消后另一个请求提前进入。
    lock = owner.brain.__dict__.setdefault("_care_lock", threading.Lock())

    def run():
        with lock:
            if owner._stopping or owner.brain.closed:
                raise PanelError("白饭正在重载，请稍后刷新。", "unavailable")
            try:
                return fn(Path(owner.brain.data_dir), *args)
            except (OSError, RuntimeError):
                raise PanelError("维护目录不可用，请检查文件、权限与磁盘空间。", "unavailable") from None

    return await asyncio.to_thread(run)


def _scope(owner):
    scope = getattr(owner, "connection_scope", None)
    active = getattr(scope, "active", None)
    if getattr(owner, "vault_queued", False):
        raise PanelError("备份恢复已排队，请在重载并核对档案后再操作。", "conflict")
    if scope and (scope.error or scope.pending or not active or scope.attention()[0] == "shared"):
        raise PanelError("当前档案待核对，请先在运行状态确认连接并重载。", "conflict")
    return files.digest([str(Path(owner.brain.data_dir).absolute()), getattr(active, "identity", None)])


def _actor(panel):
    # 控制器已经验证 request.username 等于宿主管理员。这里只取该字段，绝不读取或比较密码。
    name = panel.context.get_config().get("dashboard", {}).get("username")
    if not isinstance(name, str) or not name.strip() or panel._closed or not panel._session:
        raise PanelError(_EXPIRED, "conflict")
    return files.digest([name, panel._session, panel._revision, _scope(panel.owner)])


def _automatic(root, owner, execute, digest):
    policy = files.policy(root)
    spec = files.validate({k: policy[k] for k in files.DEFAULT})
    allowed = bool(spec["kinds"])
    if allowed:
        _scope(owner)
    if not execute:
        return dict(**files.plan(root, spec)[0], allowed=allowed)
    if not allowed:
        return {"removed": 0, "bytes": 0, "skipped": True, "failed": 0, "logged": False}
    if digest is not None and (not isinstance(digest, str) or len(digest) != 64):
        raise PanelError(_STALE, "conflict")
    return files.clean(root, spec, digest, "auto")


async def preview(owner):
    """供自动化中心预览当前档案。摘要只适用于此次列出的数据。"""
    return await _run(owner, _automatic, owner, False, None)


async def scheduled(owner, digest=None):
    """定时仅运行已授权的类别。面板手动运行时须传入对应预览的摘要。"""
    return await _run(owner, _automatic, owner, True, digest)


def _change(root, panel, entry, apply):
    if entry["actor"] != _actor(panel) or files.policy(root)["revision"] != entry["revision"]:
        raise PanelError(_STALE, "conflict")
    mode, spec = entry["mode"], entry["spec"]
    if not apply:
        return files.plan(root, spec)[0]
    if entry["until"] <= time.monotonic():
        raise PanelError(_EXPIRED, "conflict")
    if mode == "clean":
        return files.clean(root, spec, entry["digest"], mode)
    if files.plan(root, spec)[0]["digest"] != entry["digest"]:
        raise PanelError(_STALE, "conflict")
    files.save(root, spec)
    return {"saved": True, "logged": files.log(root, mode, len(spec["kinds"]))}


async def handle(panel, data):
    action = data.get("action")
    if (
        action not in _FIELDS
        or set(data) != _FIELDS[action] | {"action", "session"}
        or not panel._session
        or data["session"] != panel._session
        or panel._closed
    ):
        raise PanelError("维护请求无效，请刷新后重试。")
    if action in {"care_get", "care_scan"}:
        from .controller import _change_pwd_hint

        report = checks.runtime(panel, await _change_pwd_hint())
        return await _run(
            panel.owner, checks.inspect, report, action == "care_scan", panel.owner.modules.get("route")
        )

    mode = data["mode"]
    if mode not in ("clean", "policy"):
        raise PanelError("请核对操作类型。")
    slots = panel.__dict__.setdefault("_care_previews", {})
    if action == "care_preview":
        spec = files.validate(data["spec"])
        if mode == "clean" and not spec["kinds"]:
            raise PanelError("请先选择要清理的类别。")
        entry = {"mode": mode, "spec": spec, "revision": data["revision"], "actor": _actor(panel)}
        result = await _run(panel.owner, _change, panel, entry, False)
        if len(slots) >= 8:
            slots.pop(next(iter(slots)))
        token = secrets.token_urlsafe(24)
        slots[token] = dict(**entry, digest=result.pop("digest"), until=time.monotonic() + 120)
        asyncio.get_running_loop().call_later(120, slots.pop, token, None)
        return dict(**result, mode=mode, token=token)
    token = data["token"]
    entry = slots.pop(token, None) if isinstance(token, str) else None
    if not entry or entry["mode"] != mode or data["confirm"] is not True:
        raise PanelError(_EXPIRED, "conflict")
    return await _run(panel.owner, _change, panel, entry, True)
