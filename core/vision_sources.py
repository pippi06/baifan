"""解析 Responses 的网页和图片检索结果。这里不发请求，不从回答正文猜测图片地址。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from unicodedata import normalize
from urllib.parse import parse_qsl, unquote, urlsplit

from . import web_results

_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})")
_LOCAL = (
    ".local",
    ".lan",
    ".localhost",
    ".home.arpa",
    ".internal",
    ".localdomain",
    ".onion",
    ".intranet",
    ".arpa",
    ".nip.io",
    ".sslip.io",
    ".xip.io",
)
_HIDDEN = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ud800-\udfff\ufeff]")
_SECRET = re.compile(
    r"@|://|\d{5,}|(?:\d[ -]*){8}|(?:qq|微信|群号|邮箱|手机|住址|身份证|验证码|密码|密钥|口令)"
    r"\s*[:=是为]?\s*\S+|\b(?:password|token|cookie|authorization|api[_ -]?key|secret)\b|"
    r"[A-Za-z0-9_-]{32,}",
    re.I,
)
_AUTH_ARG = re.compile(
    r"(?:^|[-_])(?:accesskeyid|auth|authorization|key|password|session|sid|sig|sign|"
    r"signature|token|uid|uin|credential|apikey|rkey)(?:$|[-_])",
    re.I,
)


def _get(obj, field):
    """兼容字典、SDK 对象及旧版 SDK 的未声明字段。"""
    if isinstance(obj, Mapping):
        value, extra = obj.get(field), obj.get("model_extra")
    else:
        value, extra = getattr(obj, field, None), getattr(obj, "model_extra", None)
    return extra.get(field) if value is None and isinstance(extra, Mapping) else value


def _items(obj, field):
    value = _get(obj, field)
    return value if isinstance(value, (tuple, list)) else ()


def _url(value, *, media=False):
    # 宿主不下载图片，只允许服务商返回的公网域名 HTTP(S) 地址进入候选集。
    if not isinstance(value, str) or len(value) > 2048 or _HIDDEN.search(value) or re.search(r'[\s<>"\\]', value):
        return ""
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").encode("idna").decode("ascii").lower()
        if (
            parts.scheme not in ("https", "http")
            or parts.username is not None
            or not _DOMAIN.fullmatch(host)
            or len(host) > 253
            or host.endswith(_LOCAL)
            or parts.port not in (None, 80, 443)
            or any(_AUTH_ARG.search(key) for key, _ in parse_qsl(parts.query, keep_blank_values=True))
        ):
            return ""
    except (ValueError, UnicodeError):
        return ""
    decoded = unquote(value)
    if _HIDDEN.search(decoded) or web_results.sensitive(decoded):
        return ""
    # CDN 可能依赖原始参数的编码和顺序。网页来源用已有逻辑清理跟踪参数。
    if not media:
        return web_results.public_url(value)
    netloc = host
    if parts.port and parts.port != (443 if parts.scheme == "https" else 80):
        netloc += ":" + str(parts.port)
    return parts._replace(netloc=netloc, fragment="").geturl()


def _label(value):
    text = normalize("NFKC", _HIDDEN.sub(" ", web_results._clean(value)))
    if web_results.sensitive(text) or web_results._COMMAND.search(text):
        return ""
    return text[:140]


def _query(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    text = " ".join(_HIDDEN.sub("", normalize("NFKC", unquote(value[:1024]))).split())
    if len(value) > 1024 or _SECRET.search(text) or web_results.sensitive(text):
        return "（已隐藏敏感关键词）"
    return text[:100]


def page_notes(response):
    """只用服务返回的网页标题和摘要关联页面。图注来自图片索引，单独传递。"""
    notes = {}
    for call in _items(response, "output"):
        if _get(call, "type") != "web_search_call":
            continue
        for row in _items(call, "results") or _items(_get(call, "action"), "results"):
            if _get(row, "type") != "text_result":
                continue
            page = _url(_get(row, "url"))
            parts = [_label(_get(row, k)) for k in ("title", "snippet")]
            if page and any(parts):
                notes[page] = " ".join(v for v in parts if v)[:220]
            if len(notes) == 16:
                return notes
    return notes


def parse(response) -> dict:
    """results 统计接口实际给出的条数，没返回明细就保持 None，便于区分空结果和未知。"""
    calls, results = 0, None
    queries, images, sources = [], [], {}
    seen = set()

    def source(raw_url, raw_title=None):
        url = _url(raw_url)
        if url and not sources.get(url):
            sources[url] = _label(raw_title)
        return url

    output = _items(response, "output")
    for item in output:
        if _get(item, "type") == "message":
            for part in (item, *_items(item, "content")):
                for note in _items(part, "annotations"):
                    if _get(note, "type") == "url_citation":
                        source(_get(note, "url"), _get(note, "title"))

    for call in output:
        if _get(call, "type") != "web_search_call":
            continue
        calls += 1
        action = _get(call, "action")
        for parent in (action, call):
            terms = _get(parent, "queries")
            if not isinstance(terms, (list, tuple)):
                terms = (terms,)
            for value in (*terms, _get(parent, "query")):
                q = _query(value if isinstance(value, str) else _get(value, "query"))
                if q and q not in queries and len(queries) < 6:
                    queries.append(q)

        # 官方形态为 web_search_call.results，兼容把明细放在 action 下的适配器。
        rows = _get(call, "results")
        if not isinstance(rows, (list, tuple)):
            rows = _get(action, "results")
        if isinstance(rows, (list, tuple)):
            results = (results or 0) + len(rows)
            for row in rows:
                kind = _get(row, "type")
                if kind != "image_result" and not (
                    kind in (None, "image") and (_get(row, "image_url") or _get(row, "thumbnail_url"))
                ):
                    source(_get(row, "url"), _get(row, "title"))
                    continue
                page = source(_get(row, "source_website_url"), _get(row, "title"))
                url = _url(_get(row, "image_url"), media=True)
                thumbnail = _url(_get(row, "thumbnail_url"), media=True)
                links = {url, thumbnail} - {""}
                if not links or links & seen or len(images) >= 12:
                    continue
                seen.update(links)
                images.append(
                    dict(
                        url=url or thumbnail,
                        thumbnail=thumbnail,
                        source=page,
                        caption=_label(_get(row, "caption")),
                    )
                )
        for parent in (action, call):
            for ref in _items(parent, "sources"):
                source(ref if isinstance(ref, str) else _get(ref, "url"), _get(ref, "title"))

    return dict(
        queries=queries,
        results=results,
        images=images,
        sources=[dict(url=url, title=title) for url, title in list(sources.items())[:16]],
        calls=calls,
    )
