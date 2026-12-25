"""给发往 Claude 的请求打缓存标记。纯函数，不依赖 AstrBot，方便单独测试。

Claude 的缓存是"前缀缓存"：请求按 工具 → 系统提示词 → 对话消息 的顺序排，
在某个内容块上打了标记，从开头到这个块为止的内容就会被缓存，下次开头一模一样就能便宜地读出来。

在有效期和剩余名额允许时添加以下两个标记：
1. 系统提示词的最后一块（AstrBot 本来就打，这里只改有效期）；
2. 对话历史里"倒数第二条消息"的最后一块——也就是这一轮新消息之前的最后一句。
   不能打在最后一条上：最后一条后面附着每轮都变的现场信息，下一轮就对不上了。

规矩（接口的硬要求，违反了整个请求会报错）：
- 一个请求最多 4 个标记；
- 有效期长的标记必须排在有效期短的前面；
- 不能打在思考块和空文字块上。
"""

from __future__ import annotations

from typing import Any

MAX_MARKS = 4
LOOKBACK = 20
_CARRIED = "<群聊现场>\n（群友之间的闲聊，只当背景"  # 与 core/chat/budget.py 的 CARRIED 开头一致
OK_TYPES = ("text", "tool_use", "tool_result", "image", "document")


def control(ttl: str) -> dict:
    """ttl 是 "1h" 或 "5m"。5 分钟是接口的默认值，不用写。"""
    return {"type": "ephemeral", "ttl": "1h"} if ttl == "1h" else {"type": "ephemeral"}


def _markable(block: Any) -> bool:
    if not isinstance(block, dict) or block.get("type") not in OK_TYPES:
        return False
    if block.get("type") == "text" and not str(block.get("text") or "").strip():
        return False
    return True


def _clean(msg: Any) -> Any:
    """消息里要是残留着旧的缓存标记，去掉（返回新对象，不改原来的）。"""
    if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
        return msg
    if not any(isinstance(b, dict) and "cache_control" in b for b in msg["content"]):
        return msg
    content = [
        {k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b
        for b in msg["content"]
    ]
    return {**msg, "content": content}


def _mark_message(msg: Any, cc: dict) -> Any:
    """在这条消息最后一个能打标记的块上打标记。打不了返回 None。不改原来的对象。"""
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    if isinstance(content, str):
        if not content.strip():
            return None
        return {**msg, "content": [{"type": "text", "text": content, "cache_control": dict(cc)}]}
    if not isinstance(content, list):
        return None
    for i in range(len(content) - 1, -1, -1):
        if _markable(content[i]):
            new = list(content)
            new[i] = {**content[i], "cache_control": dict(cc)}
            return {**msg, "content": new}
    return None


def _blocks(items):
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and "cache_control" in item:
            yield item["cache_control"]


def _message_marks(messages):
    for msg in messages if isinstance(messages, list) else ():
        if isinstance(msg, dict):
            yield from _blocks(msg.get("content"))


def count_marks(payloads: dict) -> int:
    return (sum(1 for _ in _blocks(payloads.get("tools")))
            + sum(1 for _ in _blocks(payloads.get("system")))
            + sum(1 for _ in _message_marks(payloads.get("messages")))
            + int("cache_control" in payloads))


def _long(cc) -> bool:
    return isinstance(cc, dict) and cc.get("ttl") == "1h"


def _with_mark(block, cc):
    """只替换当前请求的块。工具定义、系统提示词可能来自共享对象。"""
    if cc is None:
        return {k: v for k, v in block.items() if k != "cache_control"}
    return {**block, "cache_control": cc}


def _pending_extra(payloads, extra_body):
    # 4.30.4 的流式与非流式都只在 tools 是列表时提前合并自定义工具。
    # 其余自定义字段在 SDK 最后合入。不能重复计数，也不能回写提供商配置。
    if not isinstance(extra_body, dict):
        return {}
    if isinstance(payloads.get("tools"), list) and isinstance(extra_body.get("tools"), list):
        return {k: v for k, v in extra_body.items() if k != "tools"}
    return extra_body


def safe_native_default(payloads: dict, extra_body) -> bool:
    """异常回退时，仅判断宿主新加的 5 分钟系统标记能否保留。"""
    effective = {**payloads, **_pending_extra(payloads, extra_body)}
    system = payloads.get("system")
    return (isinstance(system, list) and bool(system) and _markable(system[-1])
            and count_marks(effective) <= MAX_MARKS
            and not _long(effective.get("cache_control"))
            and not any(map(_long, _message_marks(effective.get("messages")))))


def _carried(msg: Any) -> int | None:
    """本轮这条里，紧挨在临时现场前面、会存进历史的那一截群聊记录在第几块。"""
    content = msg.get("content") if isinstance(msg, dict) and msg.get("role") == "user" else None
    if not isinstance(content, list):
        return None
    return next((i - 1 for i in range(len(content) - 1, 0, -1) if isinstance(content[i], dict)
                 and str(content[i].get("text") or "").startswith("<群聊现场>\n（这些是你自己")
                 and isinstance(content[i - 1], dict) and str(content[i - 1].get("text") or "").startswith(_CARRIED)
                 and content[i - 1]["text"].endswith("\n</群聊现场>")), None)


def _tool_step(msg: Any) -> bool:
    """最后一条只装着工具结果，说明这是同一轮里的工具续轮。"""
    if not isinstance(msg, dict) or msg.get("role") != "user" or not isinstance(msg.get("content"), list):
        return False
    blocks = [b for b in msg["content"] if _markable(b)]
    return bool(blocks) and all(b.get("type") == "tool_result" for b in blocks)


def tune(payloads: dict, system_ttl: str = "1h", history: bool = True, history_ttl: str = "1h",
         *, extra_body: dict | None = None) -> dict:
    """按请求顺序分配标记。只修改 payloads 的顶层键，不修改配置和原始内容块。"""
    done = {"system": False, "history": None}
    extra = _pending_extra(payloads, extra_body)
    tools = payloads.get("tools")
    fixed_tools = list(_blocks(extra.get("tools")))
    fixed_system = list(_blocks(extra.get("system")))
    fixed_messages = list(_message_marks(extra.get("messages")))
    automatic = ([extra.get("cache_control", payloads.get("cache_control"))]
                 if "cache_control" in extra or "cache_control" in payloads else [])
    free = MAX_MARKS - sum(map(len, (fixed_tools, fixed_system, fixed_messages, automatic)))
    short_seen = any(not _long(cc) for cc in fixed_tools)

    def take(cc, long_follows):
        nonlocal free, short_seen
        if free <= 0 or not isinstance(cc, dict):
            return None
        # 已有短标记后只能再放短标记。只缩短期限，不擅自延长用户设置。
        if short_seen and _long(cc):
            cc = {k: v for k, v in cc.items() if k != "ttl"}
        if not _long(cc):
            if long_follows:
                return None
            short_seen = True
        free -= 1
        return cc

    long_after_system = any(map(_long, fixed_messages + automatic))
    if isinstance(tools, list):
        long_after_tools = long_after_system or any(map(_long, fixed_system))
        payloads["tools"] = [
            _with_mark(tool, take(tool["cache_control"], long_after_tools))
            if isinstance(tool, dict) and "cache_control" in tool else tool
            for tool in tools
        ]
    short_seen |= any(not _long(cc) for cc in fixed_system)
    system = payloads.get("system")
    if isinstance(system, list):
        updated = list(system)
        for i, block in enumerate(system):
            if not isinstance(block, dict):
                continue
            last = i == len(system) - 1
            if not last and "cache_control" not in block:
                continue
            cc = None
            if "system" not in extra and _markable(block):
                candidate = block.get("cache_control")
                if last:
                    # 保留已有标记的其他选项，只调整有效期。
                    candidate = dict(candidate) if isinstance(candidate, dict) else {}
                    candidate.pop("ttl", None)
                    candidate.update(control(system_ttl))
                cc = take(candidate, long_after_system)
            updated[i] = _with_mark(block, cc)
            if last:
                done["system"] = cc is not None
        payloads["system"] = updated

    messages = payloads.get("messages")
    if not isinstance(messages, list):
        return done
    messages = [_clean(m) for m in messages]
    payloads["messages"] = messages
    if not history or len(messages) < 2 or "messages" in extra:
        return done
    ttl = history_ttl if system_ttl == "1h" else "5m"
    if ttl == "1h" and not long_after_system and _tool_step(messages[-1]):
        # 工具续轮：倒数第二条之前含本轮临时现场，下一轮历史里没有它，1 小时写入读不到。
        # 只在本轮后续步骤里可能复用，用 5 分钟。更早的历史断点照常由服务商向前查找命中。
        ttl = "5m"
    cc = take(control(ttl), long_after_system)
    if cc is None:
        return done
    if (spot := _carried(messages[-1])) is not None:
        # 群聊记录这轮就要存进历史（core/chat/carry.py）：标记往后挪到它末尾，下一轮直接读到，不用先按原价再按写入价付两遍。
        content = list(messages[-1]["content"])
        content[spot] = {**content[spot], "cache_control": dict(cc)}
        messages[-1] = {**messages[-1], "content": content}
        done["history"] = len(messages) - 2  # 给超长轮次补查找位置时，仍从上一条往前数
        return done
    # 从倒数第二条往前找，最多找 4 条（跳过只有思考块之类打不了标记的）
    for idx in range(len(messages) - 2, max(len(messages) - 6, -1), -1):
        marked = _mark_message(messages[idx], cc)
        if marked is not None:
            messages[idx] = marked
            done["history"] = idx
            break
    return done


def _positions(content):
    """Claude 的回看窗口按位置计数，连续的同类工具调用或结果只占一位。"""
    if not isinstance(content, list):
        return 1
    count = 0
    previous = None
    for block in content:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind != previous or kind not in ("tool_use", "tool_result"):
            count += 1
        previous = kind
    return count


def _tool_prefix(payloads, extra_body, system):
    """工具在系统块之前，同一套工具切换人设仍可复用。只为宿主普通函数定义补点。"""
    tools = payloads.get("tools")
    if not isinstance(tools, list) or not tools or (isinstance(extra_body, dict) and "tools" in extra_body):
        return
    if not all(isinstance(tool, dict) and tool.get("name")
               and isinstance(tool.get("input_schema"), dict)
               and tool.keys() <= {"name", "description", "input_schema"} for tool in tools):
        return
    # 复制已有系统断点的期限，既不提高写入档位，也不扩展缓存范围。
    cc = system["cache_control"]
    payloads["tools"] = [*tools[:-1], _with_mark(tools[-1], control("1h" if _long(cc) else "5m"))]


def support_prefixes(payloads, done, shared_rules, *, extra_body=None, original_tools=None):
    """先分配主断点，剩余位置依次照顾超长轮次、公用规则和工具定义。"""
    effective = {**payloads, **_pending_extra(payloads, extra_body)}
    free = MAX_MARKS - count_marks(effective)
    if free <= 0:
        return

    # 一次多图或多步工具调用可能跨过 20 个内容块。给它之前的完整历史补一个查找位置。
    # 与后一个历史标记同期限，不延长任何已有标记，也不向本轮临时内容之后推进。
    end = done["history"]
    if end is not None:
        messages = payloads["messages"]
        continuation = _tool_step(messages[-1])
        distance = 0
        for i in range(end, 0, -1):
            msg = messages[i]
            if not isinstance(msg, dict):
                break
            distance += _positions(msg.get("content"))
            # 同轮工具续请求的上次断点就在上一批工具结果前。跨轮时现场已变，
            # 仍应回到上一条真正的用户发言前，避免给旧现场再写一次长缓存。
            if msg.get("role") != "user" or (not continuation and _tool_step(msg)):
                continue
            if distance >= LOOKBACK:
                cc = next(_message_marks(messages[end:]))
                earlier = _mark_message(messages[i - 1], cc)
                if earlier:
                    messages[i - 1] = earlier
                    free -= 1
            break

    # 宿主将整段系统提示合为一个块。只在白饭自己的公用规则结束处拆一次，
    # 让某群的动作、图库等尾部变化时，仍有机会复用前面的人设与共用规则。
    system = payloads.get("system")
    if not free or not done["system"] or len(system) != 1:
        return
    block = system[0]
    if block.keys() != {"type", "text", "cache_control"} or block["type"] != "text":
        return
    text = block["text"]
    if shared_rules and isinstance(text, str) and text.count(shared_rules) == 1:
        head, _, tail = text.partition(shared_rules)
        if tail.startswith("\n") and tail.strip():
            payloads["system"] = [
                {**block, "text": head + shared_rules, "cache_control": dict(block["cache_control"])},
                {**block, "text": tail},
            ]
            free -= 1
    # 原标记可能因 TTL 冲突在 tune 中被移除。只为原本没有标记的普通工具补点。
    if free and isinstance(original_tools, list) and not any(True for _ in _blocks(original_tools)):
        _tool_prefix(payloads, extra_body, block)
