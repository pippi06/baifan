"""工作室的单张生成请求。保留预览参数，绝不尝试摘掉参考图、缩小尺寸或换协议重试。"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import json
import socket
import math
import os
from pathlib import Path
import re
import secrets
import tempfile
from urllib.parse import urlsplit

from .core import ark
from ..media import _url, model_session

MIB = 1024 * 1024
MAX_FILE = 32 * MIB
MIME = {"JPEG": "image/jpeg", "WEBP": "image/webp", "PNG": "image/png", "GIF": "image/gif"}
EXT = {"JPEG": "jpg", "WEBP": "webp", "PNG": "png", "GIF": "gif"}
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}")


class DownloadCancelled(asyncio.CancelledError):
    """模型已返回生成结果。取消本地取图仍按这笔回执结算。"""
    def __init__(self, cost):
        super().__init__("服务商已生成图片，取图时被取消。请勿重复生成。")
        self.cost = cost


class GenerationError(Exception):
    def __init__(self, status, note, cost=None, refused=False):
        self.refused = refused
        self.status = status
        self.note = note
        self.cost = cost
        super().__init__(note)


def check(flag, msg):
    if not flag:
        raise ValueError(msg)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def store(path: Path, value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as td:
        tmp = Path(td) / "data.json"
        with tmp.open("xb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)


def valid_price(p):
    return (type(p) in (int, float) and 0 <= p <= 10000 and math.isfinite(p)
            and abs(round(p, 6) - p) < 1e-10)


def model_name(value):
    return (type(value) is str and NAME.fullmatch(value) and "://" not in value
            and not value.lower().startswith(("sk-", "rk-")))


def default_engine(model):
    return "openai" if model.lower().startswith("gpt-image-") else "ark"


def openai_size(size):
    return {"1K":"1024x1024","2K":"2048x2048","4K":"3840x2160"}.get(size,size)


def from_inputs(inputs):
    refs = []
    for uri in inputs:
        raw = _decode(uri)
        kind, _ = checked_image(raw)
        refs.append((kind,raw))
    return refs


def clean_models(rows, default, *, engine_id=None, limit=12):
    check(type(rows) is list and 1 <= len(rows) <= limit, "请保留默认模型，最多配置 12 个模型。")
    out = []
    seen = set()
    for row in rows:
        check(type(row) is dict and set(row) <= {"model", "refs", "engine", "price", "default", "free"}, "模型项目格式不正确。")
        model, engine = row.get("model"), row.get("engine")
        price, refs = row.get("price"), row.get("refs")
        check(model_name(model) and engine in ("ark", "openai"), "请检查模型名称和接口类型。")
        check(price is None or valid_price(price), "请填写有效的人民币单价，未知请留空。")
        check(type(row.get("free", False)) is bool, "请核对免费接口确认。")
        check(type(refs) is int and 0 <= refs <= 8, "模型可用参考张数应为 0 至 8。")
        check((engine, model) not in seen, "同一接口中的模型名称不能重复。")
        seen.add((engine, model))
        out.append(dict(model=model, engine=engine, price=price, refs=refs, free=bool(price == 0 and row.get("free")),
                        default=(engine, model) == (engine_id or default_engine(default), default)))
    check((engine_id or default_engine(default), default) in seen, "请保留画图模块的默认模型。")
    return sorted(out, key=lambda row: not row["default"])


def valid_size(size):
    if not isinstance(size, str):
        return False
    if size in ("1K", "2K", "4K", "auto"):
        return True
    match = re.fullmatch(r"(\d{3,4})x(\d{3,4})", size, re.ASCII)
    if not match:
        return False
    w,h = map(int, match.groups())
    return 256 <= min(w,h) <= max(w,h) <= 8192 and w*h <= 33554432


def _pillow():
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise ValueError("缺少 Pillow，请安装后再使用画图。") from None
    return Image, ImageOps


def check_protocol(base, engine):
    host = (urlsplit(base).hostname or "").rstrip(".")
    if ((host == "api.openai.com" and engine != "openai") or
            (host.startswith("ark.") and host.endswith(".volces.com") and engine != "ark")):
        raise ValueError("模型与画图服务地址不匹配，请核对画图接口。")


def credentials(paint, engine):
    """专属地址或密钥任一项存在就使用专属配置。不跨配置拼接密钥和地址。"""
    if engine == "openai":
        url = str(paint.c("openai", "base_url", "") or "").strip()
        secret = str(paint.c("openai", "api_key", "") or "").strip()
        if url or secret:
            return url.rstrip("/"), secret
    url = str(paint.c("api", "base_url", "") or "").strip()
    return url.rstrip("/"), str(paint.c("api", "api_key", "") or "").strip()


def normalize_size(size):
    size = str(size or "").strip().replace("×", "x").replace("X", "x")
    size = re.sub(r"(?<=\d) *x *(?=\d)", "x", size)
    return size.upper() if size.upper() in ("1K", "2K", "4K") else size.lower()


def validate_base(base):
    try:
        _url(base, admin=True)
        if (urlsplit(base).query or urlsplit(base).fragment or
                base.lower().rstrip("/").endswith(("/images/generations", "/images/edits"))):
            raise ValueError
    except ValueError:
        raise ValueError("请填写画图基础地址，不带查询参数或 /images/generations、/images/edits。公网请用 HTTPS。") from None


def endpoint(paint, engine=None):
    # 生成即可能计费。在接单前确认本地具备结果解码能力。
    _pillow()
    base, key = credentials(paint, engine or "ark")
    if engine:
        check(base and key, "请在模型页配齐对应的画图服务地址和密钥，并重载白饭。")
    validate_base(base)
    if engine:
        check_protocol(base, engine)
    return base


def checked_image(data, *, thumbnail=False):
    Image, ImageOps = _pillow()
    from ..media import decodes
    if not decodes(data):
        raise ValueError("图片解码失败或超出限制。")
    with Image.open(io.BytesIO(data)) as im:
        kind = im.format
        if kind not in MIME or im.width * im.height > 40000000:
            raise ValueError("图片格式或像素数不支持。")
        im.load()
        if thumbnail:
            im.thumbnail((420, 420))
            im = ImageOps.exif_transpose(im)
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=82, optimize=True)
            return "JPEG", buf.getvalue()
        return kind, data


def dataurl(kind, data):
    return "data:" + MIME[kind] + ";base64," + base64.b64encode(data).decode("ascii")


def load_refs(paths):
    result = []
    size = 0
    for path in paths:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 8*MIB:
            raise ValueError("参考图已失效，请重新选择。")
        data = path.read_bytes()
        size += len(data)
        check(size <= 32*MIB, "参考图合计不能超过 32 MB。")
        result.append(checked_image(data))
    return result


def serialize_image(path, thumb):
    try:
        check(path and path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_FILE,"原图不可用。")
        kind, data = checked_image(path.read_bytes(), thumbnail=thumb)
        return {"image":dataurl(kind, data), "name":"baifan-"+path.stem[:40]+"."+EXT[kind]}
    except Exception:
        raise ValueError("原图不可用或格式不支持。") from None


def _store_image(folder, raw):
    if not raw or len(raw)>MAX_FILE:
        raise ValueError("文件大小不支持。")
    kind, _ = checked_image(raw)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("art_" + secrets.token_hex(16) + "." + EXT[kind])
    with path.open("xb") as f:
        f.write(raw)
    return path


def _official_base(base):
    return base.lower() in ("https://api.openai.com/v1", "https://api.openai.com:443/v1")


def check_edit_size(base, model, size):
    # 只约束已知的官方型号。第三方兼容接口可有不同的尺寸规则。
    if not _official_base(base) or not re.fullmatch(
            r"gpt-image-2(?:[.][56]-(?:sunburst|flare))?(?:-[0-9]{4}-[0-9]{2}-[0-9]{2})?", model):
        return
    size = openai_size(size)
    if size == "auto":
        return
    check(valid_size(size), "请检查改图尺寸。")
    w, h = map(int, size.split("x"))
    check(w % 16 == h % 16 == 0 and max(w, h) <= min(3840, 3 * min(w, h))
          and 655360 <= w * h <= 8294400,
          f"当前模型不支持改图尺寸 {size}，请改用 1024x1024 或 auto。未请求接口。")


def _edit_body(payload, files):
    # 原字节和顺序不变，不把 QQ 临时链接交给模型。大图编码放在线程中。
    images = [{"image_url": dataurl(kind, data)} for kind, data in files]
    return json.dumps(dict(payload, images=images), separators=(",", ":")).encode("ascii")


async def _post(url, key, payload, files):
    import aiohttp
    headers={"Authorization": "Bearer "+key}
    official_edit = (bool(files) and url.endswith("/images/edits")
                     and _official_base(url.removesuffix("/images/edits"))
                     and default_engine(payload["model"]) == "openai")
    if official_edit:
        headers["Content-Type"] = "application/json"
        args = {"data": await asyncio.to_thread(_edit_body, payload, files)}
    elif files:
        form=aiohttp.FormData()
        for field,value in payload.items():
            form.add_field(field,str(value))
        for i,(kind,b) in enumerate(files):
            form.add_field("image[]" if len(files)>1 else "image", b,
                           filename=f"ref-{i+1}."+EXT[kind], content_type=MIME[kind])
        args={"data":form}
    else:
        args={"json":payload}
    async with model_session(url, 150) as client:
        async with client.post(url,headers=headers,allow_redirects=False,**args) as resp:
            if official_edit and resp.status >= 400:
                # 供管理员核对发出的参数，不记录提示词、图片、签名链接或凭证。
                from astrbot.api import logger
                rid = resp.headers.get("x-request-id", "")
                model, size = payload["model"], payload.get("size")
                logger.warning("[白饭·改图] OpenAI HTTP %s · %s · %s · 参考图 %s 张 %s · %s",
                               resp.status,
                               model if re.fullmatch(r"gpt-image-[0-9.]+(?:-(?:flare|sunburst|mini))?(?:-[0-9-]{10})?", model) else "其他型号",
                               size if valid_size(size) else "未知尺寸", len(files),
                               "/".join(kind for kind, _ in files if kind in MIME),
                               rid if re.fullmatch(r"req_[0-9a-fA-F]{16,64}", rid) else "无请求编号")
            buf=bytearray()
            async for block in resp.content.iter_chunked(65536):
                buf.extend(block)
                if len(buf)>46*MIB:
                    raise GenerationError("unknown", "接口返回过大，请先核对服务商记录。")
            return resp.status,bytes(buf).decode("utf-8",errors="replace")


def _receipt(payload):
    # 不把 Token、美元或推算单价写成实付金额。缺少明确人民币字段就保留未知。
    for obj in (payload, payload.get("usage")):
        if isinstance(obj,dict):
            amount=obj.get("cost_cny")
            if amount is None and obj.get("currency") in ("CNY","RMB"):
                amount=obj.get("cost")
            if valid_price(amount):
                # valid_price 已校验误差，转换为账本使用的六位小数。
                return round(amount, 6)
    return None


def _decode(data):
    if data.startswith("data:image/"):
        head,_,data=data.partition(",")
        if not head.endswith(";base64"):
            raise ValueError()
    if len(data)>45*MIB:
        raise ValueError()
    try:
        return base64.b64decode(data,validate=True)
    except binascii.Error:
        raise ValueError() from None


_REASONS = {
    "invalid_api_key": "画图密钥无效，请管理员核对",
    "model_not_found": "模型不存在或未开通，请检查画图模型和接口地址",
    "unsupported_model": "当前模型不支持这项操作，请核对画图模型",
    "insufficient_quota": "画图账户额度不足",
    "billing_hard_limit_reached": "画图账户已达消费上限",
    "rate_limit_exceeded": "画图请求已达速率限制",
    "moderation_blocked": "本次请求未通过服务商的内容审核",
    "content_policy_violation": "本次请求未通过服务商的内容审核",
    "invalid_image": "参考图无法读取，请检查格式和文件大小",
    "invalid_image_format": "参考图格式不受支持，请使用静态 PNG 或 JPEG",
    "unsupported_image_format": "参考图格式不受支持，请使用静态 PNG 或 JPEG",
    "invalid_image_url": "接口无法读取参考图数据",
    "invalid_base64_image": "接口无法解码参考图数据",
    "image_too_large": "参考图太大，请缩小原图",
    "image_too_small": "参考图太小，请使用分辨率更高的原图",
    "invalid_size": "图片尺寸不受支持，请核对输出宽高",
}
_GENERIC = {"invalid_value", "invalid_request_error", "unsupported_parameter",
            "unknown_parameter", "missing_required_parameter", "invalid_type"}
_FIELDS = {"size": "图片尺寸", "quality": "画质", "model": "模型",
           "prompt": "画面描述", "n": "出图张数", "output_format": "输出格式"}


def _error_hint(code, body, receipt, refs):
    """仅输出预设文本与已知错误码。服务端消息可能含有密钥、用户原文或图片。"""
    err = receipt.get("error") if isinstance(receipt, dict) else None
    err = err if isinstance(err, dict) else {}
    codes = [c for c in (err.get("code"), err.get("type")) if isinstance(c, str)]
    reason = next((c for c in codes if c in _REASONS), "")
    if reason:
        return reason, _REASONS[reason]
    reason = next((c for c in codes if c in _GENERIC), "")
    if code not in (400, 404, 415, 422):
        return reason, ark.explain(code, body).hint
    message = err.get("message")
    msg = message[:2048].lower() if isinstance(message, str) else ""
    param = err.get("param")
    param = param.lower() if isinstance(param, str) else ""
    field = _FIELDS.get(param)
    if re.fullmatch(r"images?(?:\[[0-9]*\]|[.][0-9]+)?(?:[.]image_url)?|image_url", param):
        field = "参考图"
    if any(x in msg for x in ("safety system", "content policy", "content_policy_violation",
                              "moderation_blocked", "safety_violations", "未通过审核")):
        hint = "本次请求未通过服务商的内容审核"
    elif refs and code == 404:
        hint = "找不到改图服务，请核对模型和基础地址是否支持 /images/edits"
    elif refs and (code == 415 or "unsupported image format" in msg or "invalid image format" in msg):
        hint = "参考图格式不受支持，请使用静态 PNG 或 JPEG"
    elif field:
        hint = f"接口不接受当前{field}，请核对该模型支持的参数"
    elif refs and ("image size" in msg or "invalid size" in msg or "multiple of 16" in msg):
        hint = "图片尺寸不受支持，请检查宽高和长宽比"
    elif refs and ("image" in msg and any(x in msg for x in ("decode", "invalid image", "image_url", "missing", "required"))):
        hint = "接口未能读取参考图，请检查原图和上传格式"
    else:
        error = ark.explain(code, body)
        hint = error.hint
        if refs and error.kind in ("other", "param"):
            hint = "接口拒绝改图，未识别到具体原因。未改用无图生成"
    return reason, hint


async def generate(paint, spec, refs, post=None):
    """只发一次。收到生成凭据后取图失败也要记账。"""
    try:
        base = endpoint(paint, spec["engine"])
    except ValueError as exc:
        raise GenerationError("failed", str(exc)) from None
    _, key = credentials(paint, spec["engine"])
    route = "/images/generations"
    files = []
    if spec["engine"]=="ark":
        images=[dataurl(kind,b) for kind,b in refs]
        payload=ark.build_payload(spec["model"],spec["final"],images,spec["size"],spec["watermark"])
    else:
        payload={"model":spec["model"],"prompt":spec["final"],"size":spec["size"],"n":1}
        payload["size"]=openai_size(spec["size"])
        if default_engine(spec["model"]) == "openai":
            payload["quality"]="high"
        if refs:
            route="/images/edits"
            files=refs
    try:
        code,body=await (post or _post)(base+route,key,payload,files)
    except GenerationError:
        raise
    except Exception as exc:
        if isinstance(exc, (ConnectionRefusedError, socket.gaierror)) or type(exc).__name__ in (
                "ClientConnectorError", "ClientConnectorDNSError", "ClientConnectorCertificateError", "ConnectError"):
            raise GenerationError("failed", "连不上画图服务，请核对服务地址。请求没发出去，不会扣费。") from None
        raise GenerationError("unknown","请求中断或超时，可能已产生费用。请先核对服务商记录。") from None
    if not 200 <= code < 300:
        try:
            receipt = json.loads(body)
            cost = _receipt(receipt) if isinstance(receipt, dict) else None
        except (TypeError, ValueError, RecursionError):
            receipt, cost = None, None
        unclear=code>=500 or code in (408,499)
        reason, hint = _error_hint(code, body, receipt, refs)
        if cost:
            hint += "。接口已报告费用，请先核对账单，不要重复生成"
        detail = " " + reason if reason else ""
        hint = f"HTTP {code}{detail} · {hint}"
        raise GenerationError("unknown" if unclear else "failed", hint+("，请核对服务商记录。" if unclear else "。"), cost,
                              ark.refused(code, body))
    try:
        obj=json.loads(body)
        if not isinstance(obj,dict):raise ValueError()
        cost=_receipt(obj)
        if obj.get("error") and not obj.get("data"):
            hint = ark.explain(code, body).hint
            if cost:
                hint += "。接口已报告费用，请先核对账单，不要重复生成"
            raise GenerationError("failed", hint, cost, ark.refused(code, body))
        images=obj.get("data")
        if not isinstance(images,list) or not images or not isinstance(images[0],dict):
            raise GenerationError("unknown","接口未返回可识别的图片凭据，请检查生成记录。",cost)
        item=images[0]
        if item.get("error"):
            hint = "模型拒绝本次请求，未尝试更改参数重画。"
            if cost:
                hint += "接口已报告费用，请先核对账单，不要重复生成。"
            raise GenerationError("failed", hint, cost, ark.refused(code, body))
        source=item.get("url")
        encoded=item.get("b64_json")
        if not source and not encoded:
            raise GenerationError("unknown","接口没有返回图片内容或地址，请检查生成记录。",cost)
    except GenerationError:
        raise
    except Exception:
        raise GenerationError("unknown","未能识别接口回执，请先查服务商记录。") from None
    try:
        if encoded:
            data=await asyncio.to_thread(_decode,encoded)
        elif source.startswith("data:image/"):
            data=await asyncio.to_thread(_decode,source)
        else:
            u=urlsplit(source)
            if u.scheme not in ("http","https") or not u.hostname or u.username or u.password:
                raise ValueError()
            data=await paint.download_image(source, MAX_FILE, result_endpoint=base)
        path=await asyncio.to_thread(_store_image,paint.out_dir,data)
        return path,cost
    except asyncio.CancelledError as exc:
        raise DownloadCancelled(cost) from exc
    except Exception:
        raise GenerationError("done","服务商已返回图片，但未能下载或保存原图。未自动重新生成。",cost) from None
