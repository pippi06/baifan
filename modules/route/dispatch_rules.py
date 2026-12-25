"""模型分流的本地数据格式。仅保存提供商 ID、规则和轮次，不保存对话。"""
from __future__ import annotations

import re
from collections.abc import Callable

from ...core.retreat import MODERATED
from ...core.usage import safe_id
from ...panel.common import PanelError

SCOPES = {"group": "群聊", "private": "普通私聊", "admin_private": "管理员私聊"}
TASKS = ("记忆整理", "做梦", "日程", "分享", "签名", "识图", "主动私聊", "解签",
         "点歌", "空间", "吐槽", "绘图润色", "决策", "反思")
CHAT = "chat"
LIMIT = 256 * 1024
# plan() 因为会话许可而拦下时写的原因。预算到顶、分流文件坏了不在内，那些各有各的提示。
MUTED = ("没有符合条件的线路", "会话未授权默认线路", "宿主备用超出会话许可，请先调整 AstrBot")
_ID = re.compile(r"[a-zA-Z0-9:_.-]{1,96}")
_JS_KEYS = {"__proto__", "constructor", "prototype"}


def require(condition, message="分流参数有误，请刷新后重新核对。"):
    if not condition:
        raise PanelError(message)


def valid_id(value):
    return label(value) and bool(_ID.fullmatch(value))


def label(value, length=96):
    return (type(value) is str and value not in _JS_KEYS and 0 < len(value) <= length
            and value != "（已隐藏）" and safe_id(value) == value)


def empty_config():
    return dict(tasks=dict.fromkeys(TASKS, ""), fallbacks=dict.fromkeys([*SCOPES, *TASKS], ""),
                groups={}, people={}, allowed={},
                smart=dict(enabled=False, provider="", min_chars=500, keywords=["分析", "推理"], image=False))


def empty_state():
    return dict(version=1, config=empty_config(), temporary=None, schemes={}, undo=None)


def check_defaults(values, check: Callable = label):
    require(type(values) is dict and values.keys() == SCOPES.keys()
            and all(v == "" or check(v) for v in values.values()), "请选择已加载的聊天模型，或留空跟随默认。")


def check_config(cfg, check: Callable = label):
    require(type(cfg) is dict and cfg.keys() == empty_config().keys())
    for key in ("tasks", "fallbacks"):
        rows = cfg[key]
        require(type(rows) is dict and rows.keys() <= empty_config()[key].keys())
        require(all(v == "" or check(v) for v in rows.values()), "存在未加载的提供商，请重新选择。")
    for task, fallback in cfg["fallbacks"].items():
        require(not fallback or cfg["tasks"].get(task) != fallback, "同一任务的主模型与备用模型重复。")
    for key in ("groups", "people", "allowed"):
        rows = cfg[key]
        require(type(rows) is dict and len(rows) <= 200, "群、个人、线路许可各最多 200 条。")
        for k, v in rows.items():
            if key == "allowed":
                require(type(k) is str)
                kind, _, uid = k.partition(":")
                require(kind in ("group", "private") and valid_id(uid),
                        "请核对许可范围，按群号或私聊用户号填写。")
                require(type(v) is list and 1 <= len(v) <= 128 and all(check(item) for item in v)
                        and len(v) == len(set(v)), "许可范围应至少包含一个已加载的提供商且不能重复。")
            else:
                require(valid_id(k) and check(v), "请核对群号、用户号和对应的提供商。")
    smart = cfg["smart"]
    require(type(smart) is dict and smart.keys() == empty_config()["smart"].keys())
    require(type(smart["enabled"]) is bool and type(smart["image"]) is bool)
    require((not smart["enabled"] and smart["provider"] == "") or check(smart["provider"]),
            "启用升档前请选择目标提供商。")
    require(type(smart["min_chars"]) is int and 20 <= smart["min_chars"] <= 20000, "升档长度请填 20 到 20000。")
    words = smart["keywords"]
    require(type(words) is list and len(words) <= 16 and all(label(w, 24) for w in words),
            "升档关键词最多 16 个，每个 1 到 24 字，请勿填入凭据。")


def check_new_ids(old, cfg):
    """保存时拒绝新增的带冒号标识。运行时按裸号匹配，带前缀的规则（如 g:800000001）永远不会生效。
    旧配置里已存在的规则原样保留，不影响启动和其他项的保存。"""
    for key in ("groups", "people", "allowed"):
        before = (old or {}).get(key) or {}
        for k in cfg[key]:
            uid = k.partition(":")[2] if key == "allowed" else k
            require(":" not in uid or k in before,
                    "群号、用户号请只填号码本身，不要带 g:、group: 等前缀或冒号。")


def check_state(state):
    require(type(state) is dict and state.keys() == empty_state().keys()
            and type(state["version"]) is int and state["version"] == 1)
    check_config(state["config"])
    schemes = state["schemes"]
    require(type(schemes) is dict and len(schemes) <= 24, "最多可收藏 24 个分流方案。")
    for name, values in schemes.items():
        require(label(name, 32))
        check_defaults(values)
    undo = state["undo"]
    if undo is not None:
        require(type(undo) is dict and set(undo) == {"before", "after"})
        check_defaults(undo["before"])
        check_defaults(undo["after"])
    temp = state["temporary"]
    if temp is not None:
        require(type(temp) is dict and set(temp) == {"scope", "provider", "remaining", "expires", "id"})
        require(type(temp["scope"]) is str and temp["scope"] in SCOPES and label(temp["provider"]))
        require(type(temp["expires"]) is int and 0 < temp["expires"] < 253402300799)
        require(type(temp["id"]) is str and re.fullmatch(r"[a-f0-9]{24}", temp["id"]))
        n = temp["remaining"]
        require(n is None or type(n) is int and 1 <= n <= 1000)
    return state


def effective(values, scope):
    return values.get(scope, "") or (values.get("private", "") if scope == "admin_private" else "")


_LEADING_STATUS = re.compile(
    r"^\s*(?:"
    r"\[([45]\d{2})\](?![0-9])"
    r"|([45]\d{2})\s+(?:bad\s+request|client\s+error|unauthorized|forbidden|not\s+found|request\s+timeout|"
    r"payment\s+required|too\s+many\s+requests|internal\s+server\s+error|bad\s+gateway|service\s+unavailable|gateway\s+timeout|overloaded)\b"
    r"|[a-z0-9_.]*error\s*[:=]\s*([45]\d{2})(?![0-9])"
    r"|[a-z0-9_.]*error\s+([45]\d{2})(?![0-9])"
    r"|[a-z0-9_.]*?([45]\d{2})error\b"
    r")",
    re.I,
)
_LEADING_BAD_REQUEST = re.compile(
    r"^\s*(?:bad\s*request(?:error)?|invalid[_\s]*(?:request|parameter|argument)(?:error)?|"
    r"validation\s*error|client\s+error\s+'bad\s+request')\b",
    re.I,
)
_STRUCTURED_STATUS = re.compile(
    r"""(?:
        "(?:code|status|status_code)"\s*:\s*([1-5]\d{2})(?![0-9])
        | \b(?:error\s*code|status(?:[_\s]*code)?)\s*[:=]\s*([1-5]\d{2})(?![0-9])
        | \bhttp(?:/[0-9.]+)?(?:\s+status)?\s+([1-5]\d{2})(?![0-9])
    )""",
    re.I | re.X,
)


def _explicit_status(error, status_code=None):
    if isinstance(status_code, int) and 100 <= status_code <= 599 and not (200 <= status_code < 300):
        return status_code
    if isinstance(status_code, str) and status_code.strip().isdigit():
        n = int(status_code.strip())
        if 100 <= n <= 599 and not (200 <= n < 300):
            return n
    text = str(error or "").strip()
    if text.isdigit() and len(text) == 3:
        n = int(text)
        if 100 <= n <= 599 and not (200 <= n < 300):
            return n
    # 兼容 SDK 直接抛出的前置状态码，正文中的 token 数字不能触发二次请求。
    prefix = re.match(r"^([45]\d{2})(?=\s|:)(?!\s*(?:tokens?\b|个|字|条))", text, re.I)
    if prefix:
        return int(prefix[1])
    m_lead = _LEADING_STATUS.search(text)
    if m_lead:
        code_str = next(g for g in m_lead.groups() if g is not None)
        return int(code_str)
    if _LEADING_BAD_REQUEST.search(text):
        return 400
    for m in _STRUCTURED_STATUS.finditer(text):
        code_str = next(g for g in m.groups() if g is not None)
        n = int(code_str)
        if 400 <= n <= 599:
            return n
    return None


# 没钱了：有的接口不回 402，回的是 400、401、403。只认明说钱不够的话。
_BROKE = re.compile(
    r"insufficient[_ ](?:user[_ ]|account[_ ])?(?:quota|balance|credits?|funds)|credit balance is too low"
    r"|billing[_ ](?:hard[_ ]limit|not[_ ]active)|exceeded your current quota|used all available credits|out of credits"
    r"|arrearage|account(?: is)?[_ ]?overdue|pre_consume_token_quota_failed"
    r"|(?:余额|额度)(?:已经?)?(?:不足|不够|用尽|用完|耗尽)|预扣费额度失败|欠费", re.I)
# 参数不对、内容没过审的报错会带着聊天原话，里面有「余额不足」也不算。
_ABOUT_REQUEST = re.compile(
    r"\b(?:messages?|input|contents?|tools?)(?:\[|\.)\s*\d|invalid[_ ](?:value|type|parameter|argument|content|json|schema)"
    r"|unsupported|not supported|max_tokens|tool_call|参数(?:错误|无效|不)", re.I)


def broke(error) -> bool:
    text = str(error or "")
    return bool(_BROKE.search(text)) and not _ABOUT_REQUEST.search(text) and not MODERATED.search(text)


def classify(error, status_code=None):
    """错误只映射到预定义类别，响应正文、地址及异常消息不进入记录。
    优先使用明确的结构化状态码，避免将 400 正文或聊天内容中的数字（如 529 tokens）误判为 529 过载。"""
    if not error and status_code is None:
        return ""
    value = str(error or "").lower()
    code = _explicit_status(error, status_code)
    if code is not None:
        if code == 402 or code in (400, 401, 403) and broke(error):
            return "余额不足"
        if code in (401, 403):
            return "鉴权失败"
        if code == 429:
            return "请求限流"
        if code == 408:
            return "请求超时"
        if code in (500, 502, 503, 504, 529) or 520 <= code <= 524:  # 520 到 524 是中转前面那层网关连不上后面
            return "临时故障"
        if code == 404 and ("notfound" in value or "提供商不存在" in value):
            return "提供商不存在"
        return "调用失败"
    for name, tokens in (
        ("鉴权失败", ("鉴权", "authentication", "unauthorized", "permissiondenied")),
        ("提供商不存在", ("notfound", "提供商不存在")),
        ("余额不足", ("余额不足", "insufficient balance", "payment required")),
        ("请求限流", ("限流", "ratelimit", "rate_limit", "rate limit", "too many requests", "resource_exhausted")),
        ("请求超时", ("timeout", "timed out", "超时")),
        ("临时故障", ("overloaded", "临时", "internalservererror",
                     "serviceunavailable", "connectionerror", "connecterror", "networkerror", "断开")),
    ):
        if any(token in value for token in tokens):
            return name
    return "余额不足" if broke(error) else "调用失败"


def retryable(error, status_code=None):
    return classify(error, status_code=status_code) in ("请求限流", "请求超时", "临时故障", "余额不足")
