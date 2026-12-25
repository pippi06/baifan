"""转发的聊天记录：从 OneBot 读取内容，摊成一行行"谁: 说了什么"。

不同 OneBot 实现返回的格式不太一样（NapCat、Lagrange、go-cqhttp 各有各的写法），
这里尽量都认；认不出来的段落写成占位符，不报错。
"""

from __future__ import annotations

from .platform_adapter import ActionError, PlatformAdapter
from .util import clip

MAX_DEPTH = 2  # 转发里套转发，最多往里看几层
MAX_FETCH = 4  # 一条消息最多向平台取几次转发内容
MAX_CHARS = 12000  # 摊开后的总字数上限，防止一条转发把上下文撑爆

PLACEHOLDER = {
    "image": "[图片]", "mface": "[表情]", "face": "[表情]", "record": "[语音]",
    "video": "[视频]", "file": "[文件]", "json": "[卡片]", "xml": "[卡片]",
    "markdown": "[卡片]",
}  # fmt: skip


def _nodes(payload) -> list:
    """从接口返回里找出消息列表。"""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("messages", "message", "content"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    data = payload.get("data")
    return _nodes(data) if isinstance(data, (dict, list)) else []


def _sender(node: dict) -> str:
    data = node.get("data") if node.get("type") == "node" else None
    src = data if isinstance(data, dict) else node
    sender = src.get("sender") if isinstance(src.get("sender"), dict) else {}
    for value in (
        sender.get("card"), sender.get("nickname"), src.get("nickname"), src.get("name"),
        sender.get("user_id"), src.get("user_id"), src.get("uin"),
    ):  # fmt: skip
        if value not in (None, "", 0, "0"):
            return str(value)
    return "某人"


def _segments(node: dict):
    data = node.get("data") if node.get("type") == "node" else None
    src = data if isinstance(data, dict) else node
    for key in ("message", "content"):
        value = src.get(key)
        if isinstance(value, (list, str)):
            return value
    return src.get("raw_message") or ""


def _render(segs, nested: list, depth: int) -> str:
    """把一条消息的各个段落拼成一行文字。里面套着的转发收集到 nested 里。"""
    if isinstance(segs, str):
        return " ".join(segs.split())
    parts = []
    for seg in segs or []:
        if not isinstance(seg, dict):
            continue
        kind = str(seg.get("type") or "")
        data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if kind == "text":
            parts.append(str(data.get("text") or ""))
        elif kind == "at":
            parts.append("@" + str(data.get("name") or data.get("qq") or ""))
        elif kind == "forward":
            inner = data.get("content")
            if isinstance(inner, list) and depth < MAX_DEPTH:
                lines = flatten(inner, nested, depth + 1)
                parts.append("[里面还转发了一段聊天记录：" + " / ".join(lines) + "]")
            else:
                if data.get("id"):
                    nested.append(str(data["id"]))
                parts.append("[聊天记录]")
        elif kind == "reply":
            continue
        else:
            parts.append(PLACEHOLDER.get(kind, "[其他消息]"))
    return " ".join(" ".join(parts).split())


def flatten(payload, nested: list | None = None, depth: int = 0) -> list[str]:
    """接口返回 -> ["名字: 内容", ...]。nested 用来接住里面套着的转发的编号。"""
    if nested is None:
        nested = []
    lines = []
    for node in _nodes(payload):
        if not isinstance(node, dict):
            continue
        text = _render(_segments(node), nested, depth)
        if text:
            lines.append(f"{_sender(node)}: {clip(text, 300)}")
    return lines


async def fetch(client, forward_id: str):
    """合并转发为只读动作，兼容 message_id 和标准的 id 参数。"""
    adapter = client if isinstance(client, PlatformAdapter) else PlatformAdapter(client)
    for key in ("message_id", "id"):
        try:
            ret = await adapter.request("get_forward_msg", **{key: forward_id})
        except ActionError as exc:
            if exc.code in ("changed", "unsupported", "unavailable", "paused"):
                break
        else:
            if _nodes(ret):
                return ret
    return None


async def read(client, forward_ids: list[str], embedded: list, max_lines: int) -> list[str]:
    """读出这些转发里的全部内容。embedded 是消息里自带的内容（有的实现会直接带上）。"""
    adapter = client if isinstance(client, PlatformAdapter) else PlatformAdapter(client)
    generation = adapter.generation
    lines: list[str] = []
    pending = [str(x) for x in forward_ids if x]
    seen: set[str] = set()
    for content in embedded:
        lines += flatten(content, pending)
    if lines:
        pending = [x for x in pending if x not in forward_ids]  # 自带内容的不用再取
    fetches = 0
    while pending and fetches < MAX_FETCH:
        fid = pending.pop(0)
        if fid in seen:
            continue
        seen.add(fid)
        fetches += 1
        payload = await fetch(adapter, fid)
        if generation != adapter.generation:
            break
        if payload:
            lines += flatten(payload, pending)
    out, total = [], 0
    for line in lines[: max(max_lines, 1)]:
        total += len(line)
        if total > MAX_CHARS:
            break
        out.append(line)
    if len(out) < len(lines):
        out.append(f"（后面还有 {len(lines) - len(out)} 条没带上）")
    return out
