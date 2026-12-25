"""火山方舟（豆包 Seedream）的图片生成接口。

只做一件事：把提示词（和可选的参考图）发过去，拿回一张图的地址。
出错时把原因翻成人话，同时保留接口返回的原文，方便排查。
"""

from __future__ import annotations

import json
import re



class ArkError(Exception):
    """kind 是给程序看的分类，hint 是给人看的一句话，raw 是接口的原话。"""

    def __init__(self, kind: str, hint: str, raw: str = ""):
        super().__init__(hint)
        self.kind = kind
        self.hint = hint
        self.raw = raw


# 接口报错里出现这些字眼时，分别是什么原因。从上往下，先对上的算数
REASONS = (
    ("blocked", ("sensitive", "risk", "moderation", "敏感", "违规", "审核"),
     "内容没过审核，换个说法试试"),
    ("auth", ("authentication", "unauthorized", "invalidapikey", "invalid api key", "api key", "apikey"),
     "API Key 不对或者失效了"),
    ("money", ("overdue", "balance", "arrear", "insufficient", "欠费", "余额"),
     "账户没钱了，或者欠费了"),
    ("model", ("notfound", "not found", "does not exist", "notopen", "not open", "invalidendpoint", "未开通"),
     "模型名不对，或者这个模型还没开通；服务地址填错了也会这样"),
    ("limit", ("ratelimit", "rate limit", "quota", "too many", "限流", "exceeded"),
     "调用太频繁或者额度用完了，等会儿再试"),
    ("param", ("invalidparameter", "invalid parameter", "missingparameter", "参数"),
     "请求参数不对（多半是尺寸或模型不匹配）"),
)  # fmt: skip
BY_STATUS = {401: "auth", 403: "auth", 404: "model", 429: "limit"}


def explain(status: int, body: str) -> ArkError:
    """把接口的报错翻成 ArkError。"""
    code = message = ""
    try:
        err = json.loads(body).get("error") or {}
        code, message = str(err.get("code", "")), str(err.get("message", ""))
    except Exception:
        message = str(body or "")[:300]
    raw = f"HTTP {status} {code} {message}".strip()
    text = f"{code} {message}".lower()
    for kind, words, hint in REASONS:
        if any(w in text for w in words):
            return ArkError(kind, hint, raw)
    kind = BY_STATUS.get(status, "other")
    hint = next((h for k, _, h in REASONS if k == kind), "接口报错了")
    return ArkError(kind, hint, raw)


def refused(status: int, body: str) -> bool:
    """是不是要画的内容本身没过审。密钥、限流、超时、服务商出错都和发指令的人无关，一律不算。"""
    if status in (401, 408, 429, 499) or status >= 500:
        return False
    try:
        data = json.loads(body)
        parts = [data.get("error"), *(x.get("error") for x in data.get("data") or () if isinstance(x, dict))]
        text = json.dumps([p for p in parts if p], ensure_ascii=False).lower()
    except Exception:
        text = str(body or "")[:2000].lower()
    words = ("sensitive", "moderation", "content policy", "content_policy", "safety", "敏感", "违规", "审核")
    # 403 里的 risk 多半是账号风控，不是内容。
    return any(w in text for w in words) or status != 403 and "risk" in text


OPTIONAL = ("size", "response_format", "watermark")  # 有参考图时，image 也必须保留


def unsupported_param(body: str) -> str:
    """接口说"某个参数当前模型不支持"时，返回那个参数名；别的报错返回空。"""
    try:
        message = str((json.loads(body).get("error") or {}).get("message", ""))
    except Exception:
        return ""
    if "not supported" not in message.lower():
        return ""
    m = re.search(r"parameter\s+[`'\"]?([A-Za-z_][A-Za-z0-9_]*)[`'\"]?", message, re.I)
    return m.group(1) if m else ""


def build_payload(model: str, prompt: str, images: list[str], size: str, watermark: bool) -> dict:
    payload = {
        "model": model,
        "prompt": prompt,
        "size": size,
        "response_format": "url",
        "watermark": bool(watermark),
    }
    if images:
        payload["image"] = images[0] if len(images) == 1 else list(images)
    return payload


def pick_url(body: str) -> str:
    """从成功的返回里取出图片地址。"""
    data = json.loads(body)
    for item in data.get("data") or []:
        if isinstance(item, dict) and item.get("url"):
            return str(item["url"])
        if isinstance(item, dict) and item.get("b64_json"):
            return "base64://" + str(item["b64_json"])
    err = data.get("error")
    if err:
        raise explain(200, body)
    raise ArkError("other", "接口没返回图片", str(body)[:300])


async def http_post(url: str, headers: dict, payload: dict, timeout: float) -> tuple[int, str]:
    from ...media import model_session

    async with model_session(url, timeout) as session:
        async with session.post(url, headers=headers, json=payload, allow_redirects=False) as resp:
            buf = bytearray()
            async for block in resp.content.iter_chunked(65536):
                buf.extend(block)
                if len(buf) > 46 * 1024 * 1024:
                    raise ArkError("network", "画图回执过大，请先核对服务商记录。")
            return resp.status, bytes(buf).decode("utf-8", errors="replace")


async def generate(
    api_key: str, model: str, prompt: str, *, images: list[str] | None = None,
    size: str = "2K", watermark: bool = False, base_url: str,
    timeout: float = 150, post=http_post,
) -> str:  # fmt: skip
    """生成一张图，返回它的地址。失败抛 ArkError。"""
    if not str(api_key or "").strip():
        raise ArkError("auth", "还没填 API Key", "")
    if not str(model or "").strip():
        raise ArkError("model", "还没填模型名", "")
    url = str(base_url).rstrip("/") + "/images/generations"
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"}
    payload = build_payload(model.strip(), prompt, images or [], size, watermark)
    # 只允许去掉接口明确拒绝的可选参数，最多重试两次。
    for _ in range(3):
        try:
            status, body = await post(url, headers, payload, timeout)
        except ArkError:
            raise
        except Exception as e:
            raise ArkError(
                "network", "连不上火山引擎，或者等太久超时了", f"{type(e).__name__}: {e}"
            ) from e
        name = unsupported_param(body) if status == 400 else ""
        if name.lower() == "image" and "image" in payload:
            raise ArkError("param", "当前模型不支持参考图，已停止生成，请换用支持改图的模型", explain(status, body).raw)
        if name in OPTIONAL and name in payload:
            payload = {k: v for k, v in payload.items() if k != name}
            continue
        break
    if status != 200:
        raise explain(status, body)
    try:
        return pick_url(body)
    except ArkError:
        raise
    except Exception as e:
        raise ArkError("other", "接口返回的内容看不懂", str(body)[:300]) from e
