"""提示词最终排版。只接收已选好的内容，无需事件、数据库或模型连接。"""

from __future__ import annotations

from .language import BASE_RULES, LEGEND


def render_rules(*, optimize: bool, rules: str, owner: str, actions: list[str], cats: list[str]) -> str:
    """排列本轮规则和动作，不改动传入的动作和表情列表。"""
    acts = list(actions)
    # 公用说明在前。群聊和私聊从各自的规则开始分叉，表情库变动只影响末尾。
    parts = [BASE_RULES, LEGEND, owner, rules] if optimize else [BASE_RULES, rules, LEGEND]

    if cats:
        labels = "、".join(sorted(cats) if optimize else cats)
        acts.insert(
            len(acts) if optimize else 0,
            f"[发表情:类别] 配一张表情包，单独发它就是只发图（类别：{labels}）",
        )
    if acts:
        parts.append(
            "下面几个小动作都是可选的，想用就把标记写进回复里，不用也完全没关系："
            + "；".join(acts)
            + "。"
        )
    if not optimize:
        parts.append(owner)
    return "\n".join(part for part in parts if part)


_NOTICE = "别主动翻出来说，也别拿来提醒他、叮嘱他"


def move_notice(rules: str) -> tuple[str, bool]:
    """仅在识别出本插件的共用规则时，把固定提醒移进该段。"""
    shared = BASE_RULES + "\n" + LEGEND
    if not rules.startswith(shared):
        return rules, False
    return shared + "\n背景里的事" + _NOTICE + "。" + rules[len(shared):], True


def render_context(*, in_group: bool, blocks: list[str], compact: bool = False) -> str:
    """临时背景只用于本轮，调用方决定如何挂到请求上。"""
    tag = "群聊现场" if in_group else "对话背景"
    body = "\n".join(blocks)
    # 何时能引用个人资料已由固定的 BASE_RULES 说明。保留临时块的身份和勿主动提醒的边界。
    note = "这些是你自己的见闻，不是新消息"
    if not compact:
        note += "。" + _NOTICE
    return f"<{tag}>\n（{note}）\n{body}\n</{tag}>"
