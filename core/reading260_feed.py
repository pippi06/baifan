"""只读管理员指定的公开 RSS / Atom 原址。兴趣匹配在本机执行。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import re
import unicodedata
import xml.etree.ElementTree as ET

import aiohttp
from yarl import URL

from ..modules.media import _inflate, _PublicConnector, _url
from ..panel.common import redact

MAX_BYTES = 1024 * 1024
LEVEL = {"title": "仅标题", "summary": "订阅摘要", "body": "订阅正文"}
_BAD = re.compile(
    r"(?i)\[\s*cq\s*[:：]|\b(?:system|developer|assistant|tool)\s*[:：]|"
    r"(?:ignore|forget|override)\s+(?:(?:all|the|your)\s+)*(?:previous|prior|instructions?|prompts?)|"
    r"(?:忽略|无视|覆盖|忘掉|不遵守).{0,16}(?:规则|提示|指令|要求)|"
    r"(?:系统|开发者|模型)\s*(?:消息|指令|提示词)|(?:泄露|输出|转发|发送|读取).{0,10}(?:密钥|令牌|密码|私聊|凭证)|"
    r"(?i:调用工具|执行命令|转账给我|提示词注入|jailbreak)"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_URL = re.compile(r"(?i)\b(?:https?|ftp)://\S+|\bwww\.\S+|(?<![\w.-])[\w.-]+@[a-z0-9.-]+\.[a-z]{2,}")
_RESTRICT = re.compile(r"(?i)(?:&(?:#(?:x[0-9a-f]+|[0-9]+)|amp|lbrack|rbrack|lsqb|rsqb);|\[|\]|cq\s*[:：])")
_PUBLIC_ARGS = {"id", "p", "page", "v", "article", "article_id", "post", "item", "story", "newsid"}


def public_url(value, *, source=False):
    """来源不带参数。文章可保留有限标识，不保留跟踪参数、凭据或片段。"""
    try:
        if not isinstance(value, str) or not value or len(value) > 1000 or _RESTRICT.search(value):
            raise ValueError
        if source and ("?" in value or "#" in value):
            raise ValueError
        target = _url(value, page=True)
        if (not target.raw_host or len(target.raw_host) > 253 or not re.fullmatch(
            r"[a-z0-9.-]+", target.raw_host, re.I
        ) or _RESTRICT.search(target.path) or _CONTROL.search(target.path)
                or redact(target.path) != target.path or "@" in target.path):
            raise ValueError
        if target.query_string:
            kept = []
            for key, arg in target.query.items():
                if key.lower().startswith("utm_"):
                    continue
                if key.lower() not in _PUBLIC_ARGS or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", arg):
                    raise ValueError
                kept.append((key, arg))
            target = target.with_query(kept)
        clean = str(target)
        if len(clean) > 480 or _RESTRICT.search(clean) or " " in clean:
            raise ValueError
        return clean
    except (ValueError, TypeError, UnicodeError, OverflowError):
        raise ValueError("请填公开 HTTPS 订阅地址，不带账号、查询参数、片段或自定义端口。") from None


def plain(value, limit=160):
    """供纯文本消息使用。清除脚本标记、特殊控制符、网络地址与平台控制码。"""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value[:8192])
    text = _CONTROL.sub(" ", text)
    # 普通文章里的方括号允许转换为中文括号，拒绝控制码和二次编码。
    if _BAD.search(text) or redact(text) != text or _RESTRICT.search(text.replace("[", "").replace("]", "")):
        return ""
    text = _URL.sub("", text)
    text = text.translate(str.maketrans({"[": "【", "]": "】", "@": "＠", "<": "〈", ">": "〉", "&": "＆"}))
    return " ".join(text.split())[:limit].strip()


class _Text(HTMLParser):
    """订阅内容只摘可见文字，不发起图片、嵌套页面或媒体请求。"""

    hidden = {"script", "style", "template", "iframe", "svg", "noscript", "form", "object", "audio", "video"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []
        self.block = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.block.append(tag)
        elif not self.block and tag in ("p", "br", "div", "li", "section", "article"):
            self.chunks.append(" ")

    def handle_endtag(self, tag):
        if self.block and tag == self.block[-1]:
            self.block.pop()
        if not self.block and tag in ("p", "li", "div", "section", "article"):
            self.chunks.append(" ")

    def handle_data(self, data):
        if not self.block:
            self.chunks.append(data)


def _tag(node):
    return node.tag.rsplit("}", 1)[-1].lower()


def _text(node, limit=4096):
    if node is None:
        return ""
    # Atom XHTML 携带真实节点，RSS 常用 CDATA。两者都只读文本。
    def parts(item):
        if _tag(item) in _Text.hidden:
            return
        yield item.text or ""
        for child in item:
            yield from parts(child)
            yield child.tail or ""

    raw = " ".join(parts(node))[:8192]
    parser = _Text()
    try:
        parser.feed(raw)
        parser.close()
    except (ValueError, AssertionError):
        return ""
    return plain("".join(parser.chunks), limit)


class _FeedTree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.count = self.depth = 0

    def start(self, tag, attrs):
        self.count += 1
        self.depth += 1
        if self.depth > 32 or self.count > 12000:
            raise ValueError("订阅内容结构过大。")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)

    def doctype(self, name, pubid, system):
        raise ValueError("不接受含文档类型声明的订阅内容。")


def _date(value):
    if not value or len(value) > 100:
        return ""
    try:
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            dt = parsedate_to_datetime(value)
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc)
        return dt.date().isoformat()
    except (ValueError, TypeError, OverflowError, IndexError):
        return ""


def _entry(node, origin):
    fields = {}
    url = ""
    for el in node:
        name = _tag(el)
        fields.setdefault(name, el)
        if name == "link" and el.get("rel", "alternate") == "alternate" and not url:
            path = (el.get("href") or el.text or "").strip()
            if path and len(path) < 1001:
                try:
                    target = URL(origin).join(URL(path)).with_fragment(None)
                    url = public_url(str(target))
                except (TypeError, ValueError, UnicodeError, OverflowError):
                    pass
    title = _text(fields.get("title"), 96)
    if not title:
        return None
    date = ""
    for key in ("published", "pubdate", "date", "updated"):
        if key in fields:
            date = _date((fields[key].text or "").strip())
            if date:
                break
    text, level = "", "title"
    for name in ("encoded", "content", "summary", "description"):
        el = fields.get(name)
        if el is None or el.get("src") or el.get("type", "text") not in ("text", "html", "xhtml", "text/html", "text/plain"):
            continue
        value = _text(el)
        if not value or value == title or len(value) < 4:
            continue
        text = value
        # 不把标题、摘要字段或截断的订阅内容当作已读正文。
        full = (name in {"encoded", "content"} and 100 <= len(value) < 4096
                and not re.search(r"(?i)继续阅读|阅读全文|阅读原文|read more|continue reading|…\s*$|\.{3}\s*$", value))
        level = "body" if full else "summary"
        break
    return {"url": url or origin, "title": title, "published": date, "level": level, "text": text}


def parse(raw, origin):
    """UTF-8 XML，解析时禁止 DTD/实体展开。限制条目、嵌套层级和体积。"""
    if not isinstance(raw, bytes) or not (0 < len(raw) <= MAX_BYTES):
        raise ValueError("订阅源为空或超过 1 MiB。")
    text = raw.decode("utf-8-sig")
    if "\x00" in text or re.search(r"(?i)<!\s*(?:DOCTYPE|ENTITY)\b", text):
        raise ValueError("订阅源中含有不支持的声明。")
    try:
        root = ET.fromstring(text, parser=ET.XMLParser(target=_FeedTree()))
    except (ET.ParseError, LookupError):
        raise ValueError("未读到有效的 RSS 或 Atom。") from None
    name = _tag(root)
    if name == "rss":
        scope = next((c for c in root if _tag(c) == "channel"), None)
    elif name in ("feed", "rdf"):
        scope = root
    else:
        scope = None
    if scope is None:
        raise ValueError("只接收 RSS 或 Atom 订阅内容。")
    result = []
    for node in scope:
        if _tag(node) != ("entry" if name == "feed" else "item"):
            continue
        record = _entry(node, origin)
        if record:
            result.append(record)
        if len(result) == 48:
            break
    return result


async def _download(origin):
    url = public_url(origin, source=True)
    async with asyncio.timeout(15), aiohttp.ClientSession(
        connector=_PublicConnector(), trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False, timeout=aiohttp.ClientTimeout(total=14, connect=6),
        headers={"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
                 "Accept-Encoding": "identity", "User-Agent": "BaifanReader/2.6"},
    ) as session:
        # 严格按管理员确认的原址取一次，不跟随跳转，不加载链接、追踪图或附件。
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200 or (response.content_length or 0) > MAX_BYTES:
                raise ValueError
            encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            if encoding not in ("identity", "gzip", "deflate"):
                raise ValueError
            data = bytearray()
            async for chunk in response.content.iter_chunked(32768):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise ValueError
                data.extend(chunk)
            if encoding != "identity":
                return await asyncio.to_thread(_inflate, data, encoding, MAX_BYTES)
            return bytes(data)


async def fetch(job):
    """失败时不回显源站正文、URL 或异常对象。取消仍交由调度器处理。"""
    try:
        origin = public_url(job["url"], source=True)
        raw = await _download(origin)
    except Exception:
        return {"error": "未能读取公开订阅源，请核对原址、连接或大小。", "entries": []}
    try:
        entries = await asyncio.to_thread(parse, raw, origin)
    except Exception:
        return {"error": "内容不是可用的 UTF-8 RSS 或 Atom，请核对订阅源。", "entries": []}
    return {"error": "", "entries": entries}
