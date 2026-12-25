"""从 AstrBot 事件获取当前连接，集中处理 OneBot 调用与回执。

不扫描平台列表，不主动发消息做探测。能力只来自本连接的实际调用，
不存消息或接口返回正文。每个白饭实例拥有一个适配器。
"""

from __future__ import annotations

import asyncio
import re
import time


def _event_text(event, method):
    try:
        return str(getattr(event, method)() or "").strip()
    except Exception:
        return ""


def is_onebot(event) -> bool:
    """AstrBot 的 OneBot v11 入口。平台实例名由管理员填写，不能拿来判协议。"""
    return _event_text(event, "get_platform_name") == "aiocqhttp"


def _caller(client):
    if client is not None:
        try:
            call = getattr(client, "call_action", None)
            if not callable(call):
                call = getattr(getattr(client, "api", None), "call_action", None)
            if callable(call):
                return call
        except Exception:
            pass
    return None


def _cqhttp(client):
    """包括基于 CQHttp 的子类，不要求其他 AstrBot 平台安装此库。"""
    return any(base.__module__.split(".")[0] == "aiocqhttp" for base in type(client).__mro__)


def client_for(event):
    """只接受这条 OneBot 消息自己的客户端。"""
    if is_onebot(event):
        try:
            client = event.bot
            if _caller(client) is not None:
                return client
        except Exception:
            pass
    return None


# 每个动作分开计数。群里能用、私聊受限时不能用一条绿色标记覆盖两者。
_FEATURES = (
    ("send_private_msg", "主动私聊", "standard"),
    ("send_group_msg", "定时群消息", "standard"),
    ("get_friend_list", "好友列表", "standard"),
    ("get_group_list", "群列表", "standard"),
    ("get_group_info", "群资料", "standard"),
    ("get_msg", "引用原图", "standard"),
    ("get_forward_msg", "读取合并转发", "standard"),
    ("get_login_info", "账号核对", "standard"),
    ("get_cookies", "空间凭证接口", "standard"),
    ("set_msg_emoji_like", "贴表情", "extension"),
    ("group_poke", "群内戳一戳", "extension"),
    ("friend_poke", "私聊戳一戳", "extension"),
    ("send_poke", "备用戳一戳", "extension"),
    ("set_online_status", "在线状态", "extension"),
    ("set_self_longnick", "个性签名", "extension"),
    ("upload_group_file", "群文件补发", "extension"),
    ("upload_private_file", "私聊文件补发", "extension"),
)
_REASON = {
    "unavailable": "当前连接没有此调用入口",
    "unsupported": "平台明确不支持该动作",
    "paused": "暂时停用，稍后在正常使用时重试",
    "changed": "连接已变化，丢弃旧回执",
    "failed": "上次调用未成功",
    "unknown": "上次调用未收到可确认的回执",
    "invalid": "上次返回格式不完整",
    "mismatch": "登录账号与当前连接不一致",
}

# 只在平台明确表示动作不存在时才允许切换动作名。传输超时可能已经执行。
_UNSUPPORTED = re.compile(
    r"^(?:unsupported|not implemented)$|unknown action|(?:action|api|method|接口|操作|动作)"
    r".{0,48}?(?:not (?:found|supported|implemented)|不存在|不支持|未实现)|"
    r"(?:unsupported|不支持|未知|未实现)\s*(?:的|此|该)?\s*(?:action|api|method|接口|操作|动作)", re.I,
)
_AMBIGUOUS = re.compile(r"timed?\s*out|socket|network|connection|async|pending|超时|断连|网络|回执|连接中断", re.I)


class ActionError(Exception):
    """只保留已知的状态码，避免把响应内容或请求参数交给日志和面板。"""

    def __init__(self, code: str):
        self.code = code
        super().__init__(_REASON[code])


def _failure(error) -> str:
    if isinstance(error, OSError) or isinstance(error, Exception) and (error.__cause__ or error.__context__):
        return "unknown"
    result = getattr(error, "result", error)
    if isinstance(result, dict):
        text = " ".join(str(result.get(k, "")) for k in ("message", "msg", "wording", "error")).strip()
    else:
        text = str(result).strip()
    if _AMBIGUOUS.search(text):
        return "unknown"
    if _UNSUPPORTED.search(text):
        return "unsupported"
    if isinstance(result, dict) and str(result.get("status", "")).lower() == "failed":
        return "failed"
    return "unknown"


def _unpack(action: str, reply):
    """同时接受 aiocqhttp 解包后的数据和原始 OneBot status/retcode/data。"""
    if reply is False:
        raise ActionError("failed")
    if isinstance(reply, dict) and ("status" in reply or "retcode" in reply):
        status = str(reply.get("status", "ok")).lower()
        if status in ("async", "pending"):
            raise ActionError("unknown")
        if status != "ok" or str(reply.get("retcode", 0)) != "0":
            raise ActionError(_failure(reply))
        if "data" in reply:
            reply = reply["data"]
    if reply is False or isinstance(reply, dict) and reply.get("success") is False:
        raise ActionError("failed")
    if isinstance(reply, dict) and reply.get("error"):
        raise ActionError(_failure(reply))
    if action in ("send_private_msg", "send_group_msg"):
        # 只为有实际消息编号的主动发送记账。异步受理、空回执都不能补发。
        valid = isinstance(reply, dict) and re.fullmatch(r"-?[1-9][0-9]{0,23}", str(reply.get("message_id", "")))
    elif action in ("get_friend_list", "get_group_list"):
        key = "user_id" if action == "get_friend_list" else "group_id"
        valid = isinstance(reply, list) and all(isinstance(row, dict) and row.get(key) for row in reply)
    elif action == "get_forward_msg":
        valid = isinstance(reply, list) or isinstance(reply, dict) and any(
            isinstance(reply.get(k), list) for k in ("messages", "message", "content", "data")
        )
        if isinstance(reply, dict) and isinstance(reply.get("data"), dict):
            valid = any(isinstance(reply["data"].get(k), list) for k in ("messages", "message", "content"))
    elif action in ("get_msg", "get_login_info", "get_group_info", "get_cookies"):
        key = {"get_msg": "message", "get_login_info": "user_id",
               "get_group_info": "group_id", "get_cookies": "cookies"}[action]
        valid = isinstance(reply, dict) and (key in reply or action == "get_group_info" and "group_name" in reply)
    else:
        # aiocqhttp 对执行成功但无数据的动作会返回 None 或 {}。
        valid = reply is None or reply is True or isinstance(reply, dict)
    if not valid:
        raise ActionError("invalid")
    return reply


class PlatformAdapter:
    TIMEOUT = 4.0
    MAX_FAILS = 3
    COOLDOWN = 300.0

    def __init__(self, client=None):
        self._client = client
        self._binding = ("", "", "")
        self._generation = 0
        self._retry: dict[str, float] = {}
        self._fails: dict[str, int] = {}
        self._observed: dict[str, str] = {}

    @property
    def client(self):
        return self._client

    @client.setter
    def client(self, client):
        self._bind(client, self._binding)

    @property
    def generation(self):
        return self._generation

    def _bind(self, client, binding):
        if client is not self._client or binding != self._binding:
            self._client, self._binding = client, binding
            self._generation += 1
            self._retry.clear()
            self._fails.clear()
            self._observed.clear()

    @staticmethod
    def _event_key(event):
        return tuple(_event_text(event, name) for name in ("get_platform_name", "get_platform_id", "get_self_id"))

    def matches(self, event):
        return self.client is not None and client_for(event) is self.client and self._event_key(event) == self._binding

    def capture(self, event) -> None:
        """由通过白饭连接校验的事件更新。连接切换时清除旧客户端及冷却状态。"""
        self._bind(client_for(event), self._event_key(event))

    def _scope_valid(self):
        scope = getattr(self, "connection_scope", None)
        if scope is None:
            return True
        active = scope.active
        return (active is not None and (active.platform, active.instance, active.account) == self._binding
                and scope.can_use_api())

    def available(self, action: str) -> bool:
        if not self._scope_valid() or _caller(self.client) is None:
            return False
        if action in self._retry:
            if self._retry[action] > time.monotonic():
                return False
            self._retry.pop(action, None)
            self._fails.pop(action, None)
            self._observed.pop(action, None)
        return True

    def report(self):
        """只读本地快照。未调用的能力保持未知，无需读取好友或请求凭证。"""
        platform = self._binding[0]
        if platform not in ("", "aiocqhttp", "qq_official", "qq_official_webhook"):
            platform = "other"
        ready = self.client is not None
        features = [dict(key="event", label="AstrBot 收到事件", kind="astrbot",
                         state="available" if platform else "unknown",
                         detail="已收到消息，送达情况另看回复记录" if platform else "等待首条消息")]
        now = time.monotonic()
        for action, label, kind in _FEATURES:
            code = self._observed.get(action)
            left = self._retry.get(action, 0) - now
            if not ready:
                state, detail = ("unavailable", _REASON["unavailable"]) if platform else ("unknown", "等待首条消息")
            elif not self._scope_valid():
                state, detail = "paused", "当前连接尚未核实或正在切换"
            elif left > 0:
                state = "unavailable" if code == "unsupported" else "paused"
                detail = f"{_REASON[code]}，约 {int(left) + 1} 秒后可再试"
            elif code == "ok":
                state, detail = "available", "本次连接上次调用成功"
            elif action in self._retry:
                state, detail = "unknown", "待下次正常使用确认"
            else:
                state, detail = "unknown", _REASON.get(code, "尚未调用")
            features.append(dict(key=action, label=label, kind=kind, state=state, detail=detail))
        return dict(platform=platform, connected=ready if platform == "aiocqhttp" else bool(platform),
                    features=features)

    async def request(self, action: str, *, timeout=None, **params):
        """只发起一次请求。连接变化、非成功回执和调用异常都不会当作成功。"""
        call = _caller(self.client)
        if call is None:
            raise ActionError("unavailable")
        if not self.available(action):
            raise ActionError("unsupported" if self._observed.get(action) == "unsupported" else "paused")
        epoch = self.generation
        # AstrBot 4.30.4 使用 CQHttp 反向 WebSocket。按绑定账号明确路由，
        # 断开后不能改用同一实例中恰好剩下的另一个账号。
        if _cqhttp(self.client):
            if not self._binding[2]:
                raise ActionError("unavailable")
            params["self_id"] = self._binding[2]
        try:
            raw = await asyncio.wait_for(call(action, **params), timeout if timeout is not None else self.TIMEOUT)
            result = _unpack(action, raw)
            if action == "get_login_info" and self._binding[2] and str(result.get("user_id")) != self._binding[2]:
                raise ActionError("mismatch")
        except Exception as exc:
            if epoch != self.generation:
                raise ActionError("changed") from None
            code = exc.code if isinstance(exc, ActionError) else _failure(exc)
            self._observed[action] = code
            # 某个群无资料、原消息不存在或转发已过期，不应连带暂停其他会话。
            if (code in ("failed", "invalid") and action in ("get_group_info", "get_msg", "get_forward_msg")
                    or code == "failed" and action in ("send_private_msg", "send_group_msg")):
                raise ActionError(code) from None
            self._fails[action] = self._fails.get(action, 0) + 1
            if code == "unsupported" or self._fails[action] >= self.MAX_FAILS:
                self._retry[action] = time.monotonic() + self.COOLDOWN
            raise ActionError(code) from None
        if epoch != self.generation or not self._scope_valid():
            raise ActionError("changed")
        self._observed[action] = "ok"
        self._retry.pop(action, None)
        self._fails.pop(action, None)
        return result

    async def quoted_images(self, event, reply, *, require_source=False) -> list[str]:
        """从当前 OneBot 连接读取一条被引用消息，只取原消息里的网络图片。"""
        mid = str(reply.id or "")
        if not mid or not self.matches(event):
            return []
        got = await self.fetch("get_msg", message_id=int(mid) if re.fullmatch(r"-?\d{1,24}", mid) else mid)
        if not got:
            return []
        uid, gid = str(event.get_sender_id() or ""), str(event.get_group_id() or "")
        bot = str(event.get_self_id() or "")
        group = str(got.get("group_id") or "")
        kind = got.get("message_type")
        if (group and group != gid) or (kind == "private" and gid) or (kind == "group" and not gid):
            return []
        member = got.get("sender")
        sender = str(got.get("user_id") or (member.get("user_id") if isinstance(member, dict) else "") or "")
        if not gid:
            target = str(got.get("target_id") or "")
            if (sender and sender not in (uid, bot)) or (target and target not in (uid, bot)):
                return []
        # 绘图兼容旧适配器只返回 message。自动补图必须能确认来源。
        if require_source:
            expected = str(reply.sender_id or reply.qq or "")
            known = (expected,) if expected and expected != "0" else (uid, bot)
            if not sender or sender not in known or group != gid or str(got.get("message_id", mid)) != mid:
                return []
        found = []
        segs = got.get("message")
        for seg in segs if isinstance(segs, list) else []:
            if not isinstance(seg, dict) or seg.get("type") != "image":
                continue
            data = seg.get("data")
            if isinstance(data, dict):
                for key in ("url", "file"):
                    value = str(data.get(key) or "")
                    if value.startswith(("https://", "http://")):
                        found.append(value)
                        break
        return found

    async def call(self, action: str, **params) -> bool:
        try:
            await self.request(action, **params)
        except ActionError:
            return False
        return True

    async def fetch(self, action: str, **params):
        try:
            return await self.request(action, **params)
        except ActionError:
            return None


def event_adapter(module, event) -> PlatformAdapter:
    """独立加载的模块使用事件临时连接。运行中的套件禁止回退到旧的客户端。"""
    shared = getattr(module, "platform_adapter", None)
    if shared is None:
        local = PlatformAdapter()
        local.capture(event)
        return local
    if not shared.matches(event):
        return PlatformAdapter()
    return shared


def target_matches(umo, *, uid="", gid="") -> bool:
    """白饭的主动投递只认完整 QQ 号码。群聊隔离的前缀不能当作实际群号。"""
    if bool(uid) == bool(gid) or not isinstance(umo, str):
        return False
    target = str(gid or uid)
    if not re.fullmatch(r"[1-9][0-9]{0,23}", target):
        return False
    parts = umo.split(":")
    if len(parts) != 3 or not parts[0].strip() or parts[0].strip() != parts[0]:
        return False
    if uid:
        return parts[1] == "FriendMessage" and parts[2] == target
    return parts[1] == "GroupMessage" and bool(re.fullmatch(r"(?:[1-9][0-9]{0,23}_)?" + target, parts[2]))


async def send_text(owner, umo, text, *, uid="", gid="", strict=False) -> bool:
    """已知目标的主动正文只提交一次。任何不明确的回执都不能再转交宿主补发。
    strict：提交过却没成时抛 ActionError，让调用方分得清「明确被拒」和「结果不明」；False 只表示没提交。"""
    if not isinstance(text, str) or not text.strip() or not target_matches(umo, uid=uid, gid=gid):
        return False
    scope = getattr(owner, "connection_scope", None)
    adapter = getattr(owner, "platform_adapter", None) or getattr(owner, "qq", None)
    if scope is not None and not scope.can_send(umo):
        return False
    if adapter is not None:
        name, instance, account = adapter._binding
        if (name != "aiocqhttp" or instance != umo.partition(":")[0] or not account
                or not adapter._scope_valid() or adapter.client is None):
            return False
        if _cqhttp(adapter.client):
            # 宿主 send_by_session 没有原始事件，不能确定共用反向连接的账号。
            # 用纯文本消息段，正文中的 CQ 码不会被重新解析。
            action = "send_group_msg" if gid else "send_private_msg"
            target = {"group_id": int(gid)} if gid else {"user_id": int(uid)}
            submit = adapter.request if strict else adapter.call
            done = await submit(action, **target, message=[{"type": "text", "data": {"text": text}}], timeout=20.0)
            return True if strict else done
    elif scope is not None:
        return False
    # 独立模块和未使用 CQHttp 的宿主客户端仍使用 AstrBot 的消息链。
    from astrbot.api.event import MessageChain
    return await owner.context.send_message(umo, MessageChain().message(text)) is not False
