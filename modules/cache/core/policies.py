"""按适配器和实际地址选择单一缓存策略。线路档案只存设置和不可逆指纹。"""
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from ....core.usage import safe_id
from ....panel.common import PanelError

TARGET_TYPE = "anthropic_chat_completion"
CHAT = "openai_chat_completion"
RESPONSES = "openai_responses"
GOOGLE = "googlegenai_chat_completion"
_OFFICIAL = {
    TARGET_TYPE: {"api.anthropic.com": "Claude"},
    GOOGLE: {"generativelanguage.googleapis.com": "Gemini"},
    CHAT: {"api.openai.com": "OpenAI", "api.deepseek.com": "DeepSeek",
           "generativelanguage.googleapis.com": "Gemini"},
    RESPONSES: {"api.openai.com": "OpenAI Responses"},
}
_DEEPSEEK_ANTHROPIC = "DeepSeek Anthropic"
_BASE_PATHS = {
    "OpenAI": ("", "/v1"),
    "OpenAI Responses": ("", "/v1"),
    "DeepSeek": ("", "/v1"),
    "Claude": ("", "/v1"),
    "Gemini": ("", "/v1", "/v1beta", "/v1alpha"),
}
_PROFILE = {"Claude": "custom", "OpenAI": "gpt", "OpenAI Responses": "gpt",
            "Gemini": "gemini", "DeepSeek": "deepseek"}
_LABELS = {TARGET_TYPE: "Anthropic 原生", CHAT: "OpenAI Chat 兼容",
           RESPONSES: "Responses", GOOGLE: "Gemini 原生"}
_SUPPORTED = {TARGET_TYPE: ("custom",), CHAT: ("gpt", "gemini", "deepseek"),
              RESPONSES: ("gpt",), GOOGLE: ("gemini",)}
_COMMON = ("general", "host")
_MODES = (*_COMMON, "custom", "gpt", "gemini", "deepseek")
_UNAVAILABLE = "缓存线路档案无法读写。请检查 cache_routes.json 和 cache_profiles.json，暂用宿主原有的缓存标记。"
_LIMIT = 256 * 1024


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _endpoint(provider):
    """兼顾运行中的客户端及磁盘配置。任意一端变化都会使中转确认失效。"""
    try:
        cfg = provider.provider_config
        kind = cfg.get("type")
        endpoints = _OFFICIAL.get(kind)
        if not endpoints:
            return "", ""
        client = getattr(provider, "client", None)
        actual = (getattr(getattr(getattr(client, "_api_client", None), "_http_options", None),
                          "base_url", None) if kind == GOOGLE else getattr(client, "base_url", None))
        names = [actual, getattr(provider, "base_url", None), getattr(provider, "api_base", None),
                 cfg.get("api_base"), cfg.get("base_url")]
        parts = [str(s).strip().rstrip("/") if s else "" for s in names]
        official = set()
        for raw in parts:
            if not raw:
                continue
            url = urlsplit(raw)
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or url.password is not None or url.query or url.fragment or "\\" in raw
                    or not raw.isprintable() or " " in raw):
                return "", ""
            family = endpoints.get(url.hostname, "") if url.port in (443, None) else ""
            if kind == TARGET_TYPE and url.hostname == "api.deepseek.com" and url.port in (443, None):
                # 该主机提供 Anthropic 格式的兼容接口，不能通过手动勾选中转绕过。
                family = _DEEPSEEK_ANTHROPIC
            elif kind == CHAT and family == "Gemini":
                if url.path not in ("/v1beta/openai", "/v1/openai"):
                    family = ""
            elif family and url.path not in _BASE_PATHS[family]:
                family = ""
            official.add(family)
        if not official:
            # 无可验证的地址时不激活新增专项。原生 Anthropic 初始化时始终写入 base_url。
            if kind != TARGET_TYPE:
                return "", ""
            from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic
            if not isinstance(provider, ProviderAnthropic) or client is not None:
                return "", ""
            official.add("Claude")
        digest = _hash(json.dumps([kind, *parts], ensure_ascii=True))
        if _DEEPSEEK_ANTHROPIC in official:
            return (_DEEPSEEK_ANTHROPIC, digest) if len(official) == 1 else ("", "")
        return next(iter(official)) if len(official) == 1 else "", digest
    except Exception:
        return "", ""


def capability(provider):
    return _endpoint(provider)[0]


def _key(pid, kind=TARGET_TYPE):
    return _hash(f"{kind}\n{pid}")


def _valid(p):
    return (isinstance(p, dict) and set(p) == {"system_ttl", "history", "history_ttl"}
            and type(p["history"]) is bool and p["system_ttl"] in ("5m", "1h")
            and p["history_ttl"] in ("5m", "1h"))


def _entry(value):
    # 1.8 原有两种格式原地读取。直到用户修改线路时才写入新格式。
    if value == "host" or _valid(value):
        return dict(mode="host" if value == "host" else "custom",
                    custom=None if value == "host" else value, bound="")
    if value is None:
        return dict(mode="auto", custom=None, bound="")
    return _profile_entry(value)


def _profile_entry(value):
    if (not isinstance(value, dict) or set(value) != {"mode", "custom", "bound"}
            or value["mode"] not in _MODES
            or value["custom"] is not None and not _valid(value["custom"])
            or value["mode"] == "custom" and value["custom"] is None
            or not isinstance(value["bound"], str)
            or value["bound"] and not re.fullmatch("[0-9a-f]{64}", value["bound"])):
        raise ValueError
    return value


def _mirror(entry):
    # 1.8 仅在官方 Anthropic 上识别旧时长和 host。中转确认不能借旧档悄悄生效。
    return entry["custom"] if entry["mode"] == "custom" and not entry["bound"] else "host"


def _read(path, *, profiles=False):
    if path is None:
        return {}
    if path.is_symlink():
        raise ValueError
    if not path.exists():
        return {}
    if path.stat().st_size > (_LIMIT if profiles else _LIMIT // 2):
        raise ValueError
    data = json.loads(path.read_text("utf-8"))
    if not isinstance(data, dict) or len(data) > 512:
        raise ValueError
    for key, value in data.items():
        if not re.fullmatch("[0-9a-f]{64}", key) or value is None:
            raise ValueError
        if profiles:
            if not isinstance(value, dict) or set(value) != {"native", "choice"}:
                raise ValueError
            if type(value["native"]) is not bool or not isinstance(value["choice"], dict):
                raise ValueError
            entry = _profile_entry(value["choice"])
            if entry["mode"] not in _COMMON and value["native"] != (entry["mode"] == "custom"):
                raise ValueError
        elif value != "host" and not _valid(value):
            raise ValueError
    return data


class Policies:
    def __init__(self):
        self.path = self.profile_path = None
        self.legacy = {}
        self.profiles = {}
        self.entries = {}
        self.notice = ""
        self.ready = lambda _provider, _kind: False

    def attach(self, root):
        self.path = Path(root) / "cache_routes.json"
        self.profile_path = Path(root) / "cache_profiles.json"
        try:
            self.legacy = _read(self.path)
            self.profiles = _read(self.profile_path, profiles=True)
            self.entries = self.legacy.copy()
            for key, record in self.profiles.items():
                entry = record["choice"]
                # 降级期间若用户在 1.8 改了设置或恢复默认，以那次修改为准。
                if not record["native"] or self.legacy.get(key) == _mirror(entry):
                    self.entries[key] = entry
            self.notice = ""
        except (ValueError, OSError, RecursionError):
            self.entries = {}
            self.notice = _UNAVAILABLE

    def _state(self, provider, *, native=True):
        cfg = provider.provider_config
        kind, pid = cfg.get("type"), cfg.get("id")
        family, binding = _endpoint(provider)
        key = _key(pid, kind)
        entry = _entry(self.entries.get(key)) if isinstance(pid, str) and pid else _entry(None)
        mode = entry["mode"]
        available = []
        if kind == TARGET_TYPE:
            ready = native
            if not ready:
                family = ""
        else:
            ready = self.ready(provider, kind)
        if ready and binding and not self.notice and family != _DEEPSEEK_ANTHROPIC:
            available = [_PROFILE[family]] if family else list(_SUPPORTED.get(kind, ()))
        auto_mode = _PROFILE[family] if family and available else "general"
        confirmed = bool(binding and binding == entry["bound"] and not family and mode in available)
        if mode == "auto":
            active = auto_mode
        elif mode in _COMMON or (mode in available and (confirmed or family and not entry["bound"])):
            active = mode
        else:
            active = "general"
        return dict(family=family, interface=_LABELS.get(kind, "未识别接口"),
                    mode=mode, custom=entry["custom"], active=active, auto_mode=auto_mode,
                    available=available, relay=bool(not family and available),
                    confirmed=confirmed, _binding=binding, _key=key, _native=kind == TARGET_TYPE)

    def effective(self, provider, default):
        state = self._state(provider)
        if state["active"] == "custom":
            return state["custom"] or default
        return None

    def profile(self, provider):
        return self._state(provider)["active"]

    def _routes(self, panel, native):
        from ....panel.configuration import _get, _KEY, _provider_ids, _sensitive

        secret = _get(panel.brain.config, _KEY)
        allowed = _provider_ids(panel.context, "get_all_providers", secret)
        route = getattr(getattr(panel, "owner", None), "modules", {}).get("route")
        scopes = {"group": "群聊", "private": "普通私聊", "admin_private": "管理员私聊"}
        chosen = {label: route.wanted(k) for k, label in scopes.items()} if route else {}
        results = {}
        if not allowed:
            return []
        for provider in panel.context.get_all_providers():
            try:
                cfg = provider.provider_config
                pid = cfg.get("id")
                if pid not in allowed or safe_id(pid) != pid:
                    continue
                if pid in results:
                    results[pid] = None
                    continue
                try:
                    model = safe_id(provider.get_model())
                except Exception:
                    model = safe_id(cfg.get("model"))
                if _sensitive(model, secret):
                    model = ""
                hook = "_apply_explicit_prompt_cache_breakpoints"
                can_mark = bool(native and isinstance(provider, native) and next(
                    (base for base in type(provider).__mro__ if hook in vars(base)), None) is native)
                state = self._state(provider, native=can_mark)
                results[pid] = dict(provider=pid, model=model, **state,
                                    scopes=[label for label, selected in chosen.items() if selected == pid])
            except Exception:
                continue
        return [row for row in results.values() if row]

    def handle(self, panel, data, native, defaults, enabled=True):
        from ....panel.configuration import _encoded

        routes = self._routes(panel, native)
        revision = hashlib.sha256(_encoded([routes, self.entries, defaults, enabled])).hexdigest()
        if data.get("action") == "cacheplus_get":
            for row in routes:
                row.pop("_key")
                row.pop("_binding")
                row.pop("_native")
                if not enabled:
                    row["active"] = "host"
            return dict(routes=routes, revision=revision, defaults=defaults, notice=self.notice)
        if data.get("action") != "cacheplus_save" or data.get("confirm") is not True:
            raise PanelError("请先核对缓存线路。")
        if self.notice or self.path is None:
            raise PanelError(_UNAVAILABLE, "unavailable")
        if data.get("revision") != revision:
            raise PanelError("接口或缓存设置已变动，请重新核对。", "conflict")
        pid, mode = data.get("provider"), data.get("mode")
        row = next((r for r in routes if r["provider"] == pid), None)
        if not row or mode not in ("auto", *_COMMON, *row["available"]):
            raise PanelError("该线路不支持所选优化。请核对实际接口。")
        entries, key = self.entries.copy(), row["_key"]
        if mode == "auto":
            entries.pop(key, None)
        else:
            custom = row["custom"]
            if mode == "custom":
                if not _valid(data.get("custom")):
                    raise PanelError("请核对缓存时长和对话历史标记。")
                custom = data["custom"].copy()
            bound = ""
            if row["relay"] and mode not in _COMMON:
                if data.get("confirm_relay") is not True:
                    raise PanelError("请先确认当前中转接口支持该专项。")
                bound = row["_binding"]
            entries[key] = dict(mode=mode, custom=custom, bound=bound)
        if len(entries) > 512:
            raise PanelError("已保存 512 套线路设置，请先恢复不常用线路的默认值。")
        self._commit(entries, key, row["_native"])
        return dict(message="已保存。该线路的下一次请求生效。" if enabled else "设置已保留。请启用缓存总开关。")

    def _commit(self, entries, key, native):
        from ....panel.configuration import _encoded, _replace_bytes

        legacy = self.legacy.copy()
        # 已被降级期间的新设置覆盖的档案，不能在下次保存时重新激活。
        profiles = {k: row for k, row in self.profiles.items()
                    if self.entries.get(k) == row["choice"]}
        if key not in entries:
            profiles.pop(key, None)
            if native:
                legacy.pop(key, None)
        else:
            profiles[key] = dict(native=native, choice=entries[key])
            if native:
                legacy[key] = _mirror(entries[key])
        try:
            if (_read(self.path) != self.legacy
                    or _read(self.profile_path, profiles=True) != self.profiles):
                raise PanelError("磁盘上的设置已变动，请重载白饭。", "conflict")
            data, old = _encoded(profiles), _encoded(legacy)
            if len(data) > _LIMIT or len(profiles) > 512 or len(old) > _LIMIT // 2:
                raise ValueError
            # 先写 1.9 策略，最后更新兼容镜像。若中途断电，两份不一致时以旧镜像为准。
            if profiles != self.profiles:
                _replace_bytes(self.profile_path, data)
            try:
                if legacy != self.legacy:
                    _replace_bytes(self.path, old)
            except OSError:
                if profiles != self.profiles:
                    _replace_bytes(self.profile_path, _encoded(self.profiles))
                raise
        except (OSError, ValueError, RecursionError):
            raise PanelError("线路设置未能保存，请检查本机存储。", "unavailable") from None
        self.entries, self.profiles, self.legacy = entries, profiles, legacy
