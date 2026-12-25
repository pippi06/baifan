"""余额查询。仅向所选线路自己的官方 HTTPS 端点发送单个密钥。"""

import asyncio
import json
import math
import re

import aiohttp

from .common import PanelError

# 两个账户余额接口及一个密钥限额接口。绝不将前端输入或服务商基址拼进请求。
# https://api-docs.deepseek.com/api/get-user-balance/
# https://platform.kimi.com/docs/api/balance
# https://openrouter.ai/docs/api_reference/limits
_SERVICES = {
    "DeepSeek": ("https://api.deepseek.com/user/balance", (
        "https://api.deepseek.com", "https://api.deepseek.com/v1", "https://api.deepseek.com/beta",
        "https://api.deepseek.com/anthropic")),
    "Kimi 国内站": ("https://api.moonshot.cn/v1/users/me/balance", (
        "https://api.moonshot.cn", "https://api.moonshot.cn/v1")),
    "OpenRouter": ("https://openrouter.ai/api/v1/key", ("https://openrouter.ai/api/v1",)),
}
_MAX_REPLY = 32768


def _service(provider):
    config = provider.provider_config
    if config.get("proxy"):
        return ""
    targets = [config.get("api_base")]
    if config.get("base_url"):
        targets.append(config["base_url"])
    client_base = getattr(getattr(provider, "client", None), "base_url", None)
    if client_base is not None:
        targets.append(str(client_base))
    if not all(isinstance(x, str) for x in targets):
        return ""
    for name, (_, bases) in _SERVICES.items():
        if all(x.removesuffix("/") in bases for x in targets):
            return name
    return ""


def _keys(provider):
    keys = provider.provider_config.get("key")
    if isinstance(keys, str):
        keys = [keys]
    if not isinstance(keys, (list, tuple)):
        return []
    # 保持提供商原顺序。跳过空白、占位符和异常值。
    return [(i, k) for i, k in enumerate(keys[:64])
            if isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9_\-\.+=/]{8,512}", k)]


def choices(provider):
    name = _service(provider)
    return dict(service=name, slots=[i for i, _ in _keys(provider)] if name else [],
                kind="密钥剩余额度" if name == "OpenRouter" else "账户可用余额")


def _amount(value):
    if type(value) not in (str, int, float) or len(str(value)) > 40:
        raise ValueError
    number = float(value)
    if not math.isfinite(number) or abs(number) > 1e15:
        raise ValueError
    return number


def _parse(name, raw):
    if not isinstance(raw, dict) or raw.get("error"):
        raise ValueError
    if name == "DeepSeek":
        rows = raw["balance_infos"]
        if (not isinstance(rows, list) or not 1 <= len(rows) <= 2 or
                any(row["currency"] not in ("CNY", "USD") for row in rows)):
            raise ValueError
        return [dict(currency=row["currency"], amount=_amount(row["total_balance"])) for row in rows]
    data = raw["data"]
    if name == "Kimi 国内站" and raw.get("code") == 0 and raw.get("status") is True:
        return [dict(currency="CNY", amount=_amount(data["available_balance"]))]
    if name == "OpenRouter":
        value = data["limit_remaining"]
        if value is None:
            return [dict(currency="USD", amount=None)]
        return [dict(currency="USD", amount=_amount(value))]
    raise ValueError


async def query(provider, slot):
    name = _service(provider)
    key = dict(_keys(provider)).get(slot)
    if not name or not key:
        raise PanelError("余额查询配置已变化，请重新预览。", "conflict")
    url = _SERVICES[name][0]
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=8), trust_env=False, auto_decompress=False,
            cookie_jar=aiohttp.DummyCookieJar()
        ) as client:
            async with client.get(
                url, allow_redirects=False, ssl=True,
                headers={"Authorization": "Bearer " + key, "Accept-Encoding": "identity"}
            ) as response:
                if response.status in (401, 403):
                    raise PanelError("提供商拒绝查询，请检查所选密钥和读取权限。")
                if response.status == 429:
                    raise PanelError("查询过于频繁，请稍后再试。")
                if response.status != 200:
                    raise PanelError("余额接口暂不可用，本次未取得金额。", "unavailable")
                body = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    body.extend(chunk)
                    if len(body) > _MAX_REPLY:
                        raise ValueError
        return _parse(name, json.loads(body))
    except PanelError:
        raise
    except asyncio.TimeoutError:
        raise PanelError("余额查询超时，请稍后重试。", "unavailable") from None
    except Exception:
        raise PanelError("未取得可识别的余额，请检查提供商状态。", "unavailable") from None
