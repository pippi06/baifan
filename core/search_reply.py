"""只整理搜索轮的 QQ 正文。历史清理只作用于读出的副本。"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .vision_sources import _get, _url


def final_messages(output):
    """AstrBot 会把搜索前的进度也拼进正文。优先取明确标为最终答复的消息。"""
    final = [item for item in output if _get(item, "type") == "message" and _get(item, "phase") == "final_answer"]
    if final:
        return final
    # 旧线路没有 phase。取最后一次搜索后的答复，避免把中途猜测也发出去。
    last = max((i for i, item in enumerate(output) if _get(item, "type") == "web_search_call"), default=-1)
    return [
        item for item in output[last + 1:]
        if _get(item, "type") == "message" and _get(item, "phase") != "commentary"
    ]


def final_text(messages, fallback):
    parts = []
    for message in messages:
        for part in _get(message, "content") or ():
            field = {"output_text": "text", "refusal": "refusal"}.get(_get(part, "type"))
            if field:
                parts.append(str(_get(part, field) or ""))
    return "".join(parts).strip() or fallback


# 没分阶段的旧回答，只去掉句首的查找动作和确认语，不处理“没查到”“没法确定”等表述。
_START = re.compile(
    r"^我(?:先|去|再|来|帮你|给你|上网|联网){0,3}(?:搜搜|查查|搜一搜|查一查|[查搜]一?下)"
    r"[^。？！!，,：:\n\[【〔]{0,60}[。！!…\n]+\s*"
)
_CHECK = re.compile(r"^[^。？！!\n\[【〔]{0,64}[，,]我再(?:核对|对|查|搜|确认)[^。？！!\n]{0,32}[。！!\n]+\s*(?=[查搜]到了)")
_DONE = re.compile(
    r"^(?:(?:我(?:刚刚?|帮你|给你)?)?[查搜](?:到了?|了(?:一?下)?)(?:啦|啊|哈)?|这(?:张图?|次)有(?:点)?线索了)"
    r"[，,。！!：:\n]+\s*"
)


def _direct(text):
    body = text.strip()
    if _START.match(body):
        body = _CHECK.sub("", _START.sub("", body))
    return _DONE.sub("", body)


# 兼容旧版“来源：标题 URL”及第二行“标题 URL”，只认结尾的出处块，不吃掉链接后的动作。
_FOOTER = re.compile(
    r"(?:^|\s|(?<=[。！？]))(?:来源|出处|参考资料)[：:][ \t]*[^\n]{0,42}?https?://[^\s\[【〔]+"
    r"(?:\s+(?:来源[：:]\s*)?[^\n]{0,42}?https?://[^\s\[【〔]+)?(?=\s*(?:[\[【〔]|\Z))", re.IGNORECASE,
)
_URL = r'https?://(?:[^\s<>"()\[\]（）【】。！？，、：；…]|\([^()\s]{1,120}\))+'
_LINK = re.compile(
    rf"(?P<outer>[(（])?\[(?P<label>[^\]\n]{{1,160}})\]\(<?(?P<url>{_URL})>?\)"
    rf"(?(outer)[)）])|(?P<round>[(（])?<?(?P<plain>{_URL})>?(?(round)[)）])", re.IGNORECASE,
)
_LABEL = re.compile(r"(?:\d+|来源|出处|参考|链接|原文|(?:[a-z0-9-]+\.)+[a-z0-9-]+/?|https?://.*)", re.IGNORECASE)
_TRACKED = re.compile(r"[?&]utm_source=openai(?:&|#|$)", re.IGNORECASE)
_SOURCE_LINE = re.compile(r"\n[ \t]*(?:来源|出处|参考资料)[：:][^\n\[【〔]{0,100}\s*\Z")
_CITE = re.compile(r"\ue200cite(?:\ue202[^\ue201\n]{1,240})?\ue201|<ref>[\w.\[\]-]{1,48}</ref>")
_CODE = re.compile(r"(```[\s\S]*?(?:```|\Z)|`[^`\n]+`)")


def _strip_links(text, *, history=False):
    def replace(match):
        url = match["url"] or match["plain"]
        label = match["label"]
        if history and not (_TRACKED.search(url) or (match["outer"] and _LABEL.fullmatch(label))):
            return match[0]
        # “见[缓存规则](...)”保留可读标题，括号内的引用、纯域名和序号不重复显示。
        return label if label and not match["outer"] and not _LABEL.fullmatch(label) else ""

    parts = _CODE.split(_FOOTER.sub("", text))
    for i in range(0, len(parts), 2):
        body = _LINK.sub(replace, _CITE.sub("", parts[i]))
        if not history and i == len(parts) - 1:
            body = _SOURCE_LINE.sub("", body)
        if body != parts[i]:
            body = re.sub(r"[(（][ \t]*[,，、;；][\s,，、;；]*[)）]", "", body)
            body = re.sub(r"[ \t]+(?=[，。！？；、\n])", "", body)
            parts[i] = body
    return "".join(parts)


def compact_history(text: str) -> str:
    """只传白饭自己的原始文本，须在截断、折行前调用。普通分享链接照留。"""
    if "://" in text or "\ue200cite" in text or "<ref>" in text:
        body = _strip_links(text, history=True)
        if body != text:
            return _direct(body)
    # 连续出现“我搜搜……。查到了，……”才能认出没有引用的旧检索记录。
    if _START.match(text) and _DONE.match(_CHECK.sub("", _START.sub("", text))):
        return _direct(text) or text
    return text


# 单独的图注式答复偶尔仍会复述检索报告。仅处理整句完全匹配的情况，
# 不从网页抽取新名字，不把猜测改成断言，不动包含人设动作或其他信息的原话。
_CAPTION = re.compile(
    r"(?:搜到的|找到的)?(?:同款|同一张|同一幅|这张)?(?:完整)?(?:照片|图片|图)?(?:的)?图注"
    r"(?:上|里)?(?:写的是|标注为|标的是|写着|是)[「“](?P<label>[\w·. -]{1,24})[」”]"
    r"[，,。 ]*(?:不过|但)?(?:我)?(?:暂时|还)?没(?:法|能|有)?(?:核实|确认|找到)(?:原始|最初的?)?(?:出处|来源|原帖)[。！! ]*"
)


_OFFICIAL = re.compile(r"官网|官方|\bofficial\b", re.I)


def _bare(url):
    parts = urlsplit(url)
    return (parts.hostname or "").removeprefix("www."), parts.path.rstrip("/"), parts.query


def _chosen(text, urls):
    """她在回答里挑出来的那几条，按出现顺序。检索结果里没有的网站可能是编的，不给。"""
    known, hosts, found = {_bare(u): u for u in reversed(urls)}, {_bare(u)[0] for u in urls}, {}
    for match in _LINK.finditer("".join(_CODE.split(text)[::2])):
        url = _url((match["url"] or match["plain"]).rstrip(".,;:!?"))
        if url and (hit := known.get(_bare(url)) or (url if _bare(url)[0] in hosts and not any(_bare(url)[1:]) else "")):
            found[hit] = None
    return list(found)


def for_qq(text, links=False, sources=(), limit=2, *, name_only=False, wanted=None):
    """仅在确实使用检索的轮次调用。索要链接时只从这次检索提供的来源中选。

    wanted 是对方的原话，给了就先用回答里点出来的链接，要官网时先给标着官网的。"""
    if not text.strip():
        return text
    body = _direct(_strip_links(text))
    if name_only and not links and (caption := _CAPTION.fullmatch(body)):
        body = "可能是" + caption["label"]
    lines = [body] if body else []
    if links:
        urls = {}
        for source in sources:
            url = _url(source if isinstance(source, str) else _get(source, "url"))
            if url:
                urls[url] = str(_get(source, "title") or "") if not isinstance(source, str) else ""
        if wanted is not None:
            labelled = [u for u, title in urls.items() if _OFFICIAL.search(title)] if "官网" in wanted or "官方网站" in wanted else []
            urls = _chosen(text, list(urls)) or labelled or urls
        lines.extend(f"来源：{url}" for url in list(urls)[:limit])
    return "\n".join(lines) or "我还不太确定。"
