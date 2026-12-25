"""全插件共用的时区。只在「基础设置」里填一处，聊天、画图、娱乐和空间都按它算。"""

_hours = 8


def clean(value) -> int:
    try:
        return max(-12, min(14, int(value)))
    except (TypeError, ValueError):
        return 8


def use(value) -> None:
    global _hours
    _hours = clean(value)


def hours() -> int:
    return _hours
