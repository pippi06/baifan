"""在内存中比较同一路线、同一会话的请求。只保留带随机密钥的片段校验值。"""
import math
import re
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from ....access import is_admin
from ....core.chat.language import BASE_RULES
from ....core.usage import safe_id
from ....panel.common import PanelError
from .prefix import CHAR_LIMIT, SESSION_LIMIT, PrefixTracker, _history

_TICKET = "baifan_cache_sample"
_PERSONA_START, _PERSONA_END = "<persona_instructions>", "</persona_instructions>"
_CATS = re.compile(r"\[发表情:类别\] 配一张表情包，单独发它就是只发图（类别：([^）]*)）")
_FIELDS = ("系统提示", "人设原文", "共用规则", "表情包分类", "工具列表")
_UNKNOWN = ("", "未知", "（已隐藏）", "〔已隐藏〕")
_SOURCES = ("openai", "responses", "anthropic", "gemini", "deepseek", "astrbot")
_SUMMARY = "Our previous history conversation summary: "


def _number(value):
    if type(value) in (int, float) and 0 <= value < 2**53 and math.isfinite(value):
        return round(value, 1)
    return None


def _duration(resp):
    for obj in (resp, getattr(resp, "raw_completion", None)):
        for name in ("first_token_ms", "ttft_ms"):
            value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
            if _number(value) is not None:
                return _number(value)
    return None


def _channel(event):
    try:
        if event.get_group_id():
            return "群聊"
        return "管理员私聊" if is_admin(event) else "普通私聊"
    except Exception:
        return "对话"


def _summary(messages):
    """只识别宿主压缩器使用的摘要标记与确认对。"""
    for before, after in zip(messages, messages[1:]):
        if (isinstance(before, dict) and before.get("role") == "user"
                and isinstance(before.get("content"), str)
                and before["content"].startswith(_SUMMARY)
                and isinstance(after, dict) and after.get("role") == "assistant"
                and after.get("content") == "Acknowledged the summary of our previous conversation history."):
            return True
    return False


@dataclass(slots=True)
class Sample:
    session: bytes
    digests: tuple
    tools: dict | None
    history: object
    summary: bool
    started: float
    first: float | None = None


def _change(a, b):
    if a is None or b is None:
        return "无法判断"
    return "相同" if a == b else "有变化"


def _diff(old, new):
    fields = {name: _change(a, b) for name, a, b in zip(_FIELDS, old.digests, new.digests)}
    if old.tools is not None and new.tools is not None:
        changes = []
        for name in sorted(old.tools.keys() | new.tools.keys()):
            if name not in old.tools or name not in new.tools:
                changes.append((f"工具 · {name}", "新增" if name in new.tools else "移除"))
            else:
                for idx, label in enumerate(("说明", "参数或状态")):
                    state = _change(old.tools[name][idx], new.tools[name][idx])
                    if state != "相同":
                        changes.append((f"{name} · {label}", state))
        fields.update(changes[:20])
        if len(changes) > 20:
            fields["其余工具变动"] = f"另有 {len(changes)-20} 项"

    a, b = old.history, new.history
    state, shared = _history(a, b)
    if state == "changed" and (len(a.history) != a.count or len(b.history) != b.count):
        fields["聊天历史"] = f"第 {shared+1} 条有变化，后续未核对"
    elif state == "changed":
        if new.summary and (not old.summary or shared == 0):
            fields["聊天历史"] = "检测到摘要替换"
        elif shared == b.count:
            fields["聊天历史"] = f"尾部截断 {a.count-b.count} 条"
        elif shared == 0 and any(a.history[i:] == b.history[:a.count-i] for i in range(1, a.count)):
            fields["聊天历史"] = "前部截断，保留后文"
        else:
            fields["聊天历史"] = f"第 {shared+1} 条起有改写或替换"
    elif state == "extended":
        fields["聊天历史"] = f"正常追加 {b.count-a.count} 条"
    else:
        fields["聊天历史"] = "相同" if state == "same" else "无法判断"
    return fields


class Timeline(PrefixTracker):
    """不从前端接收会话、工具名或指纹。选定参照时仍由服务端核对比较范围。"""
    def __init__(self, tracker=None):
        super().__init__()
        # 仅复用整段请求的摘要。会话分组、工具细项与规则片段仍用时间线自身的密钥。
        self._tracker = tracker
        self.pending = OrderedDict()
        self.rows = deque(maxlen=200)
        self.seq = 0

    def _parts(self, text):
        if not isinstance(text, str) or len(text) > CHAR_LIMIT:
            return None, None, None
        persona = rules = cats = None
        if text.count(_PERSONA_START) == text.count(_PERSONA_END) == 1:
            prompt, end, _ = text.partition(_PERSONA_START)[2].partition(_PERSONA_END)
            if end:
                persona = self._digest(prompt)[0]
        if text.count(BASE_RULES) == 1:
            section = text[text.index(BASE_RULES):]
            rules = self._digest(_CATS.sub("", section))[0]
            cats = self._digest(_CATS.findall(section))[0]
        return persona, rules, cats

    def start(self, event, req, *, captured=None):
        """在 PrefixTracker 排好本轮工具后取样。大图和不支持的对象不纳入比较。"""
        try:
            started = time.monotonic()
            session = event.unified_msg_origin
            if not isinstance(session, str) or not session:
                return
            identity = self._digest([session, getattr(req, "session_id", "") or "",
                                     getattr(getattr(req, "conversation", None), "cid", "")])[0]
            if not identity:
                return
            history, schemas, _ = captured or (self._tracker or self).capture(req, sort_tools=False)
            names = self._digest([row[0] for row in schemas])[0] if schemas is not None else None
            pieces = (history.system, *self._parts(req.system_prompt), names)
            tools = None
            if schemas is not None and history.tools is not None:
                tools = {}
                for name, description, parameters, active, *rest in schemas:
                    if safe_id(name) != name:
                        continue
                    tools[name] = (self._digest(description)[0], self._digest((parameters, active, *rest))[0])
            ticket = secrets.token_hex(10)
            item = Sample(identity, pieces, tools, history,
                          _summary((req.contexts or [])[:len(history.history)]), started)
            self.pending[ticket] = item
            if len(self.pending) > SESSION_LIMIT:
                self.pending.popitem(last=False)
            event.set_extra(_TICKET, ticket)
        except Exception:
            # 未识别的结构不影响原有请求，仍可按响应统计用量。
            return

    def chunk(self, event, resp):
        if not getattr(resp, "completion_text", None):
            return
        ticket = event.get_extra(_TICKET)
        item = self.pending.get(ticket) if type(ticket) is str else None
        if item is not None and item.first is None:
            item.first = (time.monotonic()-item.started)*1000

    def response(self, event, resp, pid, requested, usage):
        ticket = event.get_extra(_TICKET)
        sample = self.pending.pop(ticket, None) if type(ticket) is str else None
        actual = safe_id(event.get_extra("baifan_actual_provider") or getattr(resp, "provider_id", None))
        elapsed = (time.monotonic()-sample.started)*1000 if sample else None
        first = _number(event.get_extra("baifan_first_ms"))
        if first is None:
            first = _duration(resp)
        if first is None and sample:
            first = sample.first
        self.append("对话", actual or pid, requested, usage, channel=_channel(event), sample=sample,
                    elapsed_ms=elapsed, first_ms=first, confirmed=bool(actual))

    def append(self, task, pid, requested, usage, *, elapsed_ms=None, first_ms=None,
               channel="后台", sample=None, confirmed=True):
        self.seq += 1
        pid, model = safe_id(pid), safe_id(usage.get("model"))
        source = usage.get("source")
        row = dict(id=self.seq, ts=time.time(), task=task, channel=channel, confirmed=confirmed,
                   provider=pid or "未知", requested=safe_id(requested), model=model or "未知",
                   elapsed_ms=_number(elapsed_ms), first_ms=_number(first_ms),
                   source=source if source in _SOURCES else "unknown")
        for name in ("input", "output", "cached", "write", "write_5m", "write_1h", "write_30m", "write_12h"):
            row[name] = _number(usage.get(name))
        key = None
        if not sample:
            status = "没有可比较的请求快照"
        elif model in _UNKNOWN:
            status = "实际模型未知"
        elif pid in _UNKNOWN:
            status = "提供商未知"
        elif not confirmed:
            status = "仅知请求线路，未确认实际提供商"
        else:
            key = (sample.session, pid, model, task, channel)
            status = "本组首轮"
        self.rows.append((row, key, sample, status))

    def export(self, base=None):
        if base is not None and (type(base) is not int or base <= 0):
            raise PanelError("请选择有效的参照轮次。")
        pin = None
        rows = list(self.rows)
        if base is not None:
            pin = next((item for item in rows if item[0]["id"] == base and item[1]), None)
            if pin is None:
                raise PanelError("参照轮次不可比较或已过期，请刷新后重新选择。", "conflict")
        last, result = {}, []
        for item in rows:
            row, key, sample, status = item
            prev = None
            if key:
                if pin:
                    if pin is item:
                        status = "固定参照"
                    elif key != pin[1]:
                        status = "与参照不在同一组"
                    else:
                        prev = pin
                else:
                    prev = last.get(key)
                last[key] = item
            result.append(dict(row, canPin=bool(key), state="可比较" if prev else status,
                               compared=prev[0]["id"] if prev else None,
                               fields=_diff(prev[2], sample) if prev else {}))
        return dict(rows=result[::-1], base=base, limit=self.rows.maxlen)
