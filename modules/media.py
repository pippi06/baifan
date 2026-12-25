"""不可信媒体链接与图片解码的统一边界。管理员接口与媒体下载使用独立会话。"""

import asyncio
import io
import ipaddress
import re
import zlib

import aiohttp
from yarl import URL


LOCAL_NETS = tuple(
    map(
        ipaddress.ip_network,
        (
            "127.0.0.0/8",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "::1/128",
            "fc00::/7",
        ),
    )
)
BAD_HOST = re.compile(r"^(?:0x[\da-f]+|\d+)(?:\.(?:0x[\da-f]+|\d+))*$", re.I)
BLOCK_V6 = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")))


def _public(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped or ip.is_site_local or any(ip in net for net in BLOCK_V6):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _local(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in LOCAL_NETS)


def _url(raw: str, *, admin=False, page=False, result_endpoint=None) -> URL:
    """回源可用固定的内网 IP；公网 URL 在连接时还会校验实际解析地址。"""
    if not isinstance(raw, str) or len(raw) > 4096 or re.search(r"[\x00-\x20\\\x7f]", raw):
        raise ValueError("网址格式错误")
    u = URL(raw)
    host = (u.raw_host or "").rstrip(".").lower()
    if not host or u.raw_user is not None or u.raw_password is not None or u.fragment or "%" in host:
        raise ValueError("只支持无账号信息、无片段的网址")
    lan = admin and _local(host)
    if u.scheme not in {"https", "http"} or ((page or admin) and u.scheme != "https" and not lan):
        raise ValueError("服务接口和分享页请使用 HTTPS，内网接口可填写固定 IP")
    if not u.port:
        raise ValueError("端口号无效")
    if not admin and u.port != (443 if u.scheme == "https" else 80):
        # 仅已生成图片的下载允许常用 HTTPS 存储端口或管理员指定的同源 HTTPS 服务。
        # 不把这种例外授予 QQ 参考图、表情或点歌链接，逐跳重做同样的检查。
        if (not result_endpoint or u.scheme != "https" or
                (u.port not in (8443, 9000) and u.origin() != _url(result_endpoint, admin=True).origin())):
            raise ValueError("分享或媒体地址使用了不允许的端口")
    if (
        not lan
        and not _public(host)
        and (
            "." not in host
            or BAD_HOST.fullmatch(host)
            or ":" in host
            or host.endswith((".localhost", ".local", ".internal", ".home", ".lan"))
        )
    ):
        raise ValueError("不能访问本地或保留地址")
    if admin and u.query_string:
        raise ValueError("请填写不含查询参数的接口地址")
    return u


class _PublicConnector(aiohttp.TCPConnector):
    async def _resolve_host(self, host, port, *args, **kwargs):
        # 与建立连接使用同一批解析结果，拒绝混入私网地址的域名。
        resolved = await super()._resolve_host(host, port, *args, **kwargs)
        usable = []
        for row in resolved:
            if _public(row["host"]):
                usable.append(row)
                continue
            # 已知 DNS64 前缀仅容许映射公网 IPv4 的冗余记录，且不据此连接。
            addr = ipaddress.ip_address(row["host"])
            if addr in BLOCK_V6[0] and _public(str(ipaddress.IPv4Address(int(addr) & 0xffffffff))):
                continue
            raise ValueError("解析地址不可用")
        if not usable:
            raise ValueError("没有可用的公网地址")
        return usable


def model_session(url, timeout):
    """只对管理员直接设置的固定内网 IP 放行内网。模型请求不使用环境代理、Cookie 或重定向。"""
    target = _url(url, admin=True)
    connector = aiohttp.TCPConnector() if _local(target.raw_host) else _PublicConnector()
    return aiohttp.ClientSession(connector=connector, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                 timeout=aiohttp.ClientTimeout(total=timeout))


def _inflate(data, encoding, limit):
    """压缩包和展开后的正文分别限长。拒绝截断、多段流和尾随内容。"""
    # deflate 按标准带 zlib 头；个别服务直接发裸 deflate 流，头不对时用 -15 窗口再试一次，限长不变。
    for bits in ((31,) if encoding == "gzip" else (15, -15)):
        decoder = zlib.decompressobj(bits)
        try:
            result = decoder.decompress(data, limit + 1)
            break
        except zlib.error:
            continue
    else:
        raise ValueError("图片响应解压失败")
    if len(result) > limit or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError("图片响应不完整或超过大小限制")
    return result


async def fetch_bytes(url: str, limit: int, timeout: float = 40, *, result_endpoint=None) -> bytes:
    """逐跳检查目标、连接结果及字节上限，任何失败都不转交原链接。"""
    def checked(raw):
        return _url(raw) if result_endpoint is None else _url(raw, result_endpoint=result_endpoint)

    target = checked(url)
    async with asyncio.timeout(timeout), aiohttp.ClientSession(
        connector=_PublicConnector(), timeout=aiohttp.ClientTimeout(total=timeout, connect=8),
        trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
        headers={"Accept-Encoding": "identity"}, auto_decompress=False,
    ) as session:
        for _ in range(3):
            async with session.get(target, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                    new = checked(str(target.join(URL(response.headers["Location"]))))
                    if target.scheme == "https" and new.scheme != "https":
                        raise ValueError("不接受降级的图片链接")
                    target = new
                    continue
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                if encoding not in ("identity", "gzip", "deflate"):
                    raise ValueError("不支持这种图片响应编码")
                if (response.content_length or 0) > limit:
                    raise ValueError("文件太大")
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(data) + len(chunk) > limit:
                        raise ValueError("文件太大")
                    data.extend(chunk)
                if encoding != "identity":
                    return await asyncio.to_thread(_inflate, data, encoding, limit)
                return bytes(data)
    raise ValueError("图片跳转次数过多")


def decodes(data: bytes, *, sticker=False) -> bool:
    """在工作线程中逐帧检查，不通过 n_frames 预扫描整个动图。"""
    try:
        from PIL import Image
        single, total, frames = (12_000_000, 60_000_000, 300) if sticker else (40_000_000, 100_000_000, 120)
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF")) as im:
            for index in range(frames + 1):
                try:
                    im.seek(index)
                except EOFError:
                    return index > 0
                pixels = im.width * im.height
                total -= pixels
                if index >= frames or max(im.size) > 16_384 or not 0 < pixels <= single or total < 0:
                    return False
                im.load()
    except Exception:
        return False
    return False
