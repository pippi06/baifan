"""一次只追踪一个会话。正文与统计分离，按编号读取，不向事件、数据库或日志写入内容。"""
import asyncio
import logging
from collections import OrderedDict
from copy import deepcopy
import re
import secrets
import time

from astrbot.api.message_components import Plain

from ..core.identity import QQ_NUMBER
from .common import PanelError


def valid_chat_id(value, official):
    if not isinstance(value, str):
        return False
    if official:
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))
    return bool(QQ_NUMBER.fullmatch(value))


_LIMIT = 10
_HIDDEN = "〔已隐藏〕"
_SECRET = re.compile(
    r"""(?ix)
    (?:authorization|proxy-authorization|bearer|cookie|api[ _-]?key|passw(?:or)?d|secret|"""
    r"""token|session[_-]?id|密钥|密码|口令|令牌|验证码|私钥|授权码|访问凭证)"""
    r"""["']?(?:[ \t]{0,10}(?:是|为|[:=：])|\s)\s*[^\r\n]*""")
_SCRUB = re.compile(
    r"(?i)(?:https?|ftp|file|wss?|data|base64)[:：][^\s]+|"
    r"(?:sk[-_]|gh[pousr]_|github_pat_|AIza|AKIA|xox[bpars]-)[a-z0-9._~+/\-=]+|"
    r"[a-z0-9_.+\-]{1,64}@[\w.-]{1,255}|@\S+|[a-z0-9_+/=-]{24,}|"
    r"(?:\d{1,3}\.){3}\d{1,3}|(?:\d[ \t\u00a0-]?){5,}|\[CQ:[^\]\r\n]*\]?")
_INVISIBLE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ud800-\udfff\ufeff]")


def _mask(text, limit, name=""):
    if type(text) is not str or not text:
        return ""
    # 多看一点边界，避免截断后留下半个凭证；不给超长字符串做整串扫描。
    chunk = _INVISIBLE.sub("", text[:limit + 512].replace("\r", "\n"))
    if "PRIVATE KEY" in chunk.upper():
        return _HIDDEN
    masked = _SCRUB.sub(_HIDDEN, _SECRET.sub(_HIDDEN, chunk))
    if type(name) is str and name.strip() and len(name) <= 128:
        masked = masked.replace(name, "〔发言人〕")
    return masked[:limit] + ("…〔截短〕" if len(masked) > limit or len(text) > limit + 512 else "")


def _text(parts, limit):
    """不调用序列化或转字符串。只取纯文本，跳过工具结果、图片、推理、音频和转发。"""
    if type(parts) is str:
        return parts
    if not isinstance(parts, (list, tuple)):
        return ""
    result = ""
    for part in parts[:16]:
        if isinstance(part, dict):
            text = part.get("text") if part.get("type") == "text" else None
        else:
            text = getattr(part, "text", None) if getattr(part, "type", None) == "text" else None
        if type(text) is str and text:
            result += text[:limit + 512 - len(result)]
            if len(result) >= limit + 512:
                break
    return result


def _snapshot(event, req):
    name = event.get_sender_name()
    contexts = getattr(req, "contexts", None)
    history = []
    if isinstance(contexts, (list, tuple)):
        for msg in contexts[-8:]:
            if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
                continue
            item = _mask(_text(msg.get("content"), 600), 600, name)
            if item:
                history.append({"role": msg["role"], "text": item})
    # 只取本事件第一层 Plain。message_str 可能拼入 At 昵称、账号，req.prompt 还可能含转发。
    plain = ""
    for part in (event.get_messages() or ())[:32]:
        if isinstance(part, Plain) and type(part.text) is str:
            plain += part.text[:812 - len(plain)]
            if len(plain) >= 812:
                break
    return dict(
        input=_mask(plain.strip(), 300, name)[:300],
        prompt=_mask(getattr(req, "prompt", ""), 2000, name),
        system=_mask(getattr(req, "system_prompt", ""), 6000, name),
        extra=_mask(_text(getattr(req, "extra_user_content_parts", None), 3600), 3600, name),
        history=history, before="", after="", responses=0)


class DebugWindow:
    def __init__(self):
        self.items = OrderedDict()
        self.sid = self.key = ""
        self.deadline = 0
        self.timer = None

    def stop(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.sid = self.key = ""
        self.deadline = 0
        self.items.clear()

    def start(self, sid, minutes):
        self.timer = asyncio.get_running_loop().call_later(minutes * 60, self.stop)
        self.deadline = time.monotonic() + minutes * 60
        self.sid, self.key = sid, secrets.token_urlsafe(12)

    def active(self):
        if self.sid and time.monotonic() >= self.deadline:
            self.stop()
        return bool(self.sid)

    def status(self):
        if not self.active():
            return {"active": False}
        return dict(active=True, sid=self.sid, key=self.key, ids=list(reversed(self.items)),
                    left=max(0, int(1000 * (self.deadline - time.monotonic()))))

    def capture(self, row, event, req):
        if self.sid != row["sid"] or not self.active():
            return
        detail = _snapshot(event, req)
        if len(self.items) >= _LIMIT:
            self.items.popitem(last=False)
        self.items[row["id"]] = detail

    def response(self, row, resp):
        if row["id"] in self.items and self.active():
            self.items[row["id"]]["responses"] = row.get("calls", 0)
            if getattr(resp, "role", None) != "assistant":
                return
            item = self.items[row["id"]]
            item["before"] = _mask(getattr(resp, "completion_text", None), 2000, row["name"])

    def receipt(self, row, delivery):
        if row["id"] in self.items and self.active() and delivery is not None:
            item = self.items[row["id"]]
            item.update(sent_count=delivery.successes, failed_count=delivery.failures,
                        plugin_parts=len(delivery.parts))
            if not item["after"] and delivery.successes:
                item["after"] = _mask(delivery.transcript(), 2000, row["name"])


async def debug_action(panel, data):
    """外层 config 已校验后台管理员、来源和实例 session。同一事件循环内原子检查并执行。"""
    window = panel.traces.debug
    op = data.get("action")
    fields = {
        "debug_status": set(), "debug_start": {"sid", "minutes", "confirm"},
        "debug_read": {"key", "id"}, "debug_delete": {"key", "id", "confirm"},
        "debug_stop": {"key", "confirm"},
    }
    if (not isinstance(op, str) or op not in fields or set(data) != fields[op] | {"session", "action"}
            or ("confirm" in fields[op] and data.get("confirm") is not True)):
        raise PanelError("请核对调试范围并确认操作。")
    result = {}
    if op == "debug_start":
        sid, minutes = data["sid"], data["minutes"]
        if panel.traces._closed or not panel.owner.chat_active:
            raise PanelError("聊天模块未启用。", "unavailable")
        scope = getattr(panel.owner, "connection_scope", None)
        if (type(sid) is not str or sid[:2] not in ("g:", "p:")
                or not valid_chat_id(sid[2:], scope is not None and not scope.is_onebot)
                or type(minutes) is not int or minutes not in (5, 10, 15)):
            raise PanelError("请选择单个群或私聊，并设置有效的调试时长。")
        if window.active():
            raise PanelError("已有调试在进行，请先关闭并清空。", "conflict")
        window.start(sid, minutes)
        logging.getLogger(__name__).info("白饭管理员开启单会话调试，时长 %d 分钟。", minutes)
    elif op != "debug_status":
        if not window.active() or data["key"] != window.key:
            raise PanelError("这轮调试已结束，请刷新。", "conflict")
        if op == "debug_stop":
            window.stop()
            logging.getLogger(__name__).info("白饭管理员已停止调试并清空缓存。")
        else:
            key = data["id"]
            if type(key) is not int or key not in window.items:
                raise PanelError("本条调试内容已清除或未采集。", "conflict")
            if op == "debug_delete":
                del window.items[key]
            else:
                result["detail"] = deepcopy(window.items[key])
    return dict(debug=window.status(), **result)
