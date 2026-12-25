"""控制台入口。上层已验证管理员、会话与连接。"""

from .common import PanelError, redact


async def handle(panel, data):
    zone = panel.owner.modules.get("qzone")
    studio = getattr(zone, "studio", None)
    if not studio:
        reason = "请先在模块开关中启用 QQ 空间，再重载白饭。"
        if data.get("action") == "zone_get":
            return dict(available=False, message=reason)
        raise PanelError(reason, "unavailable")
    if getattr(panel, "_closed", False) or getattr(panel.owner, "_stopping", False):
        raise PanelError("插件正在重载，请刷新后再试。", "offline")
    try:
        return await studio.handle({k: v for k, v in data.items() if k != "session"})
    except ValueError as exc:
        raise PanelError(redact(str(exc))[:200]) from None
    except OSError:
        raise PanelError("无法保存空间资料，请检查存储权限与磁盘空间。", "unavailable") from None
