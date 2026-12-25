"""统一管理员判断与原有各模块的数据目录。主人权限只用于明确传入该选项的模块。"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

try:
    from astrbot.api.star import StarTools
except Exception:  # pragma: no cover
    StarTools = None


def is_admin(event, owner="") -> bool:
    try:
        if owner and str(event.get_sender_id() or "") == owner and event.get_platform_name() == "aiocqhttp":
            return True
        return bool(event.is_admin())
    except Exception:
        return False


def module_data_dir(name: str) -> Path:
    root = _profile_root.get()
    if root is not None:
        path = root / name
        path.mkdir(parents=True, exist_ok=True)
        return path
    if StarTools is not None:
        try:
            return Path(StarTools.get_data_dir(name))
        except Exception:
            pass
    path = Path("data") / "plugin_data" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


_profile_root = ContextVar("baifan_profile_root", default=None)


@contextmanager
def module_profile(root):
    """只在同步构造模块时选目录，不改 StarTools 或其他插件的全局状态。"""
    token = _profile_root.set(root)
    try:
        yield
    finally:
        _profile_root.reset(token)
