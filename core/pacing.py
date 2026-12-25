"""群里主动消息的间隔。规则和状态都在 outbound.py，这里只留旧名字给外部脚本和测试用，插件自己不走这里。"""
from .outbound import KEY, LEAD, _state, release, spoke, take, wait  # noqa: F401


def give(brain, gid: str, who: str) -> None:
    release(brain, who, gid)
