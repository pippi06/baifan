"""群里没 @ 她的图片。

有人点名她时：同一个人刚发的几张原图直接随这条消息交给对话模型；
其余还没看过的图交给单独的识图模型补一句描述，每张只识别一次。
"""
from __future__ import annotations

import asyncio
import re
import time

import astrbot.api.message_components as Comp
from astrbot.api import logger

from .. import recall
from ..memory import IMG_TOKEN
from .state import EXTRA_IDS, EXTRA_CHIME, FOLLOW_REASON, is_chime

RECENT_SECONDS = 120    # 「刚发的」算多久
RECENT_MAX = 3          # 最多带几张原图
DESCRIBE_SECONDS = 1800  # 多久以内的图才值得补识别
DESCRIBE_MAX = 3        # 一次最多补识别几张
DESCRIBE_WAIT = 12.0    # 最多为识图等多久；超时的在后台做完，下次再用
ROWS = 40
ATTACHED = "[图片:原图已附在这条消息里]"
EARLIER = "[图片:之前看过]"
EXTRA_LABELS = "bf_picture_labels"
EXTRA_ATTACHED = "bf_picture_attached"
EXTRA_ROWS = "bf_picture_rows"  # 附了原图的那几条消息；生成期间被撤回就不发（core/recall.py 的 void 会查）


def _sent(host, sid: str, uid: str, now: float) -> dict:
    """这个人在这个群里，哪些图的原图已经交给过对话模型。只记在内存里。"""
    book = getattr(host, "_pictures_sent", None)
    if book is None:
        book = host._pictures_sent = {}
    for owner in [k for k, v in book.items() if all(now - ts > DESCRIBE_SECONDS for ts in v.values())]:
        del book[owner]
    mine = book.setdefault((sid, uid), {})
    for key in [k for k, ts in mine.items() if now - ts > DESCRIBE_SECONDS]:
        del mine[key]
    return mine


def _sees_images(host, event) -> bool:
    """和宿主同一套判断：没写能力清单（空列表）算能看。"""
    try:
        provider = host._budget_provider(event)
        modalities = provider.provider_config.get("modalities", None)
    except Exception:
        return False
    return modalities is None or modalities == [] or (isinstance(modalities, list) and "image" in modalities)


# 只保留本账号、本会话、同一提问者刚刚收到的看图回复。只在内存中保留网络原图。
_THREAD = "bf_image_thread"
_PICTURE = re.compile(r"这[张幅个组]?图|那张图|图中|图里|图上|照片|截图|原图|刚才那张|刚那张|上张图|这人|这(?:个|位|个人)?是(?:哪位|谁)|图的出处|表情包|搜图|找原图")
_SHORT = re.compile(r"(?:那|再|你|请|帮我|去|给我|麻烦|联网|上网|网上|重新|仔细|好好|能不能|就|想想|查|搜|索|找|核实|确认|一|下|看|猜|认|他|她|它|这|个|是|谁|呢|吧|啊|呀|吗|啥|什么|出处|来源|链接|到底|从哪来|[，。！？?!\s])+")


def asking_picture(text):
    """只为问图的点名补原图，不因聊天提到天气、用量就捎上两分钟内的图片。"""
    text = text.strip()
    return (not text or bool(_PICTURE.search(text)) or bool(re.search(
        r"这个(?:人|是|谁|看|怎么样|咋|什么|什么梗|啥|牌子)|这(?:张|几张|幅|个图|组|两张|是|啥|谁|位)|"
        r"那(?:张|个图|几张)|他是[谁哪]|她是[谁哪]|识图|图[片像]|看图|图文|拍的|图从|图源|图像|"
        r"看得清|看得见|看出来|看到了?吗|认出来|认得|认识[他她这]|读一下|什么梗|表情包|画面", text
    )) or bool(re.fullmatch(
        r"(?:你|帮我|请|来|去|一下|仔细|再|给我|麻烦|能不能|给|点|说说|评价|看看|看|查|找|搜|识别|"
        r"猜|认|这|个|是|谁|那|他|她|它|啥|什么|觉得|怎么样|咋样|好看|好不好看|如何|哪位|干嘛的|"
        r"从哪来|出处|来源|呢|啊|呀|吗|吧|[\s,，？！?!。]){1,36}", text
    )))


def _goal(text):
    # 只沿用问题类型，不为「再查一下」把上一轮聊天正文带出会话。
    for words, label in ((r"谁|哪位|人名", "查找人物相关公开报道和原帖标注"),
                         (r"电影|剧名|哪一集|哪部|番名", "查找作品或剧集"),
                         (r"梗|表情包", "查找梗图出处和含义"),
                         (r"牌子|品牌|型号|商品", "查找商品品牌与型号"),
                         (r"地点|哪儿|在哪里|哪座", "查找公共地标")):
        if re.search(words,text):
            return label
    return "查找图片公开出处"


def _owner(event, sid, uid):
    return (str(event.get_self_id()), str(event.unified_msg_origin), sid, uid)


def _clean(text):
    return re.sub(r"[\W_]", "", str(text or ""))[:512]


def remember(host, event, sid, uid, said, mid):
    book = getattr(host, "_image_threads", None)
    if book is None:
        book = host._image_threads = {}
    now = time.time()
    for key in list(book):
        if now - book[key][0] > RECENT_SECONDS:
            del book[key]
    owner = _owner(event, sid, uid)
    book.pop(owner, None)
    thread = event.get_extra(_THREAD)
    if thread and mid and said:
        if len(book) >= 128:
            del book[next(iter(book))]
        record = (*thread, mid, _clean(said), event.get_extra("bf_image_goal") or _goal(spoken(event)))
        book[owner] = record
        # 延迟任务只引用键和编号，不额外保留图片地址。
        def expire():
            if book.get(owner, (None,None,None,None))[3] == mid:
                book.pop(owner, None)
        asyncio.get_running_loop().call_later(max(0, RECENT_SECONDS-(now-thread[0])), expire)


def spoken(event):
    # Reply.chain 中的历史原话不作为本轮指令。
    words = " ".join(str(c.text or "") for c in event.get_messages() or () if isinstance(c, Comp.Plain))
    return words.strip() or str(event.message_str or "").strip()


async def follow(host, event, req, sid, uid, now):
    if event.get_extra("baifan_forward") or event.get_extra("bf_addressed_others"):
        return
    if event.get_extra("bf_picture_follow") and event.get_extra(_THREAD):
        _attach(req,event.get_extra(_THREAD)[1])
        return
    ids = tuple(event.get_extra(EXTRA_IDS) or ())
    refs = list(getattr(req, "image_urls", None) or ())
    if not refs and host._has_image(event):
        refs = host.chat_image_refs(event)
    if refs or host._has_image(event):
        urls = tuple(dict.fromkeys(u for u in refs if isinstance(u, str)
                     and u.startswith(("https://", "http://")) and len(u)<=8192))[-RECENT_MAX:]
        if not urls:
            # 宿主可能将引用图改成本地路径，优先使用消息组件中的原始网络地址。
            urls = tuple(u for u in host.chat_image_refs(event) if isinstance(u,str)
                         and u.startswith(("https://","http://")) and len(u)<=8192)[:RECENT_MAX]
        if not urls and refs:
            raw = host._raw_images(event)
            urls = tuple(str(c.get("url") or c.get("file") or "") for c in raw)
            urls = tuple(u for u in urls if u.startswith(("https://","http://")) and len(u)<=8192)[:RECENT_MAX]
            if not urls:
                # 宿主用临时文件交付的引用图只在追问时重新向本群取图。
                reply = next((c for c in event.get_messages() or () if isinstance(c,Comp.Reply)), None)
                if reply and reply.id and (reply.sender_id or reply.qq):
                    urls = (("quoted", str(reply.id), str(reply.sender_id or reply.qq)),)
        if urls and ids:
            event.set_extra(_THREAD, (now, urls, tuple(dict.fromkeys((*ids, *(event.get_extra(EXTRA_ROWS) or ()))))))
        return
    old = getattr(host, "_image_threads", {}).get(_owner(event, sid, uid))
    if not old:
        return
    ts, urls, rows, bot_mid, said, goal = old
    if not 0 <= now-ts <= RECENT_SECONDS:
        return
    text = spoken(event)
    for nick in host.bot_names():
        if text.startswith(nick):
            text = text[len(nick):].lstrip(" ，,：:")
            break
    if not ((len(text) <= 120 and _SHORT.fullmatch(text) and re.search(r"查|搜|找|确认|核实|想想|看看|猜|认|谁|出处|来源|链接|什么|啥",text))
            or _PICTURE.search(text)):
        return
    for r in event.get_messages() or ():
        if isinstance(r, Comp.Reply):
            sender = str(getattr(r,"sender_id",None) or getattr(r,"qq",""))
            quote = _clean(host._quoted_text(r) or getattr(r,"text",""))
            if sender != str(event.get_self_id()) or not quote or quote not in said:
                return
    check = (*rows, bot_mid)
    for mid in check:
        if recall.recalled(host,mid):
            return
        row = await host.db.run(host.db.get_message,mid)
        if not row or row["sid"] != sid or not await host.db.run(host._visible_history,[row],uid):
            return
    if isinstance(urls[0], tuple):
        _, msg, sender = urls[0]
        reply = Comp.Reply(id=msg, sender_id=sender)
        resolved = await asyncio.wait_for(host.qq.quoted_images(event, reply, require_source=True), 5)
        urls = tuple(resolved[:RECENT_MAX])
        if not urls or any(recall.recalled(host,mid) for mid in check):
            return
    _attach(req, urls)
    event.set_extra(EXTRA_ROWS, list(check))
    event.set_extra(_THREAD, (ts,urls,rows))
    event.set_extra("bf_picture_follow", True)
    event.set_extra("bf_image_goal", goal)


def _quotes(event) -> bool:
    try:
        return any(isinstance(c, Comp.Reply) for c in event.get_messages() or ())
    except Exception:
        return False


async def _quoted_keys(host, event) -> set:
    """被引用那条消息里的图。宿主已经把引用里的图换成本地文件，只能向 QQ 问回原来的名字。"""
    from ..stickers import image_key
    found = set()
    try:
        for reply in event.get_messages() or ():
            if not (isinstance(reply, Comp.Reply) and any(isinstance(c, Comp.Image) for c in reply.chain or ())
                    and host.qq.matches(event)):
                continue
            mid = str(reply.id or "")
            got = await asyncio.wait_for(host.qq.fetch("get_msg", message_id=int(mid) if mid.isdigit() else mid), 3)
            for seg in (got or {}).get("message") or ():
                if isinstance(seg, dict) and seg.get("type") == "image":
                    data = seg.get("data") or {}
                    found.add(image_key(str(data.get("file") or ""), str(data.get("url") or "")))
    except Exception as exc:
        logger.debug("[白饭] 没认出引用的是哪张图。类型 %s", type(exc).__name__)
    return found


def _attach(req, urls) -> None:
    have = list(getattr(req, "image_urls", None) or ())
    req.image_urls = have + [u for u in urls if u not in have]


async def prepare(host, event, req, gid: str, uid: str, sid: str, now: float) -> dict:
    if not gid or not uid or (is_chime(event) and event.get_extra(EXTRA_CHIME) != FOLLOW_REASON):
        return {}
    # 先处理明确引用，或最近的独立新图。新图永远优先于旧图。
    labels = await _prepare(host, event, req, gid, uid, sid, now)
    if _sees_images(host,event):
        await follow(host,event,req,sid,uid,now)
    return labels


async def _prepare(host, event, req, gid: str, uid: str, sid: str, now: float) -> dict:
    """返回 {图片编号: 这一轮聊天记录里该怎么写}。只在群里有人点名她时做事。"""
    if not gid or not uid or is_chime(event):
        return {}
    sent = _sent(host, sid, uid, now)
    again = event.get_extra(EXTRA_ATTACHED)
    if again is not None:
        # 同一条消息重试：原样带上第一次选好的图，不重新挑。
        _attach(req, again.values())
        return {**{k: EARLIER for k in sent}, **{k: ATTACHED for k in again}}

    mine = set(event.get_extra(EXTRA_IDS) or [])
    rows = await host.db.run(host.db.recent_messages, sid, ROWS + len(mine))
    current = {k for r in rows if r["id"] in mine for k in IMG_TOKEN.findall(r["text"])}
    rows = [r for r in rows if r["id"] not in mine and not r["is_bot"] and now - r["ts"] <= DESCRIBE_SECONDS
            and "[img:" in r["text"] and not recall.recalled(host, r["id"])]
    labels = {k: EARLIER for k in sent}
    event.set_extra(EXTRA_ATTACHED, {})
    if not rows:
        return labels
    rows = await host.db.run(host._visible_history, rows, uid)
    stickers = host.stickers
    sees = _sees_images(host, event)

    def is_sticker(key):
        return stickers.cache.get(key, (False, ""))[0]

    if sees:
        for r in rows:
            # 他当时就 @ 了她的那条：图已经跟着那一轮交给过对话模型，不重复带，也不另花钱识别。
            if r["uid"] == uid and r["to_bot"]:
                for key in IMG_TOKEN.findall(r["text"]):
                    if not is_sticker(key):
                        labels.setdefault(key, EARLIER)

    attached, sources = {}, []
    words = spoken(event)
    for nick in host.bot_names():
        if words.startswith(nick):
            words = words[len(nick):].lstrip(" ，,：:")
            break
    discussing = asking_picture(words)
    if (sees and discussing and not _quotes(event) and not current
            and not getattr(req, "image_urls", None) and not host._has_image(event)):
        # 从最新的往回找，凑够能用的几张为止；表情包和拿不到地址的不占名额。
        for r in reversed(rows):
            if r["uid"] != uid or r["to_bot"] or now - r["ts"] > RECENT_SECONDS:
                continue
            for key in reversed(IMG_TOKEN.findall(r["text"])):
                if len(attached) >= RECENT_MAX:
                    break
                if key in current or key in labels or key in attached or is_sticker(key):
                    continue
                row = await host.db.run(host.db.get_image, key)
                url = str(row["url"] or "") if row is not None else ""
                if row is None or row["is_sticker"] or not url.startswith(("http://", "https://")):
                    continue
                attached[key] = url
                sources.append(r["id"])
        if attached:
            attached = dict(reversed(attached.items()))  # 按发出的先后顺序交给模型
            _attach(req, attached.values())
            labels.update({key: ATTACHED for key in attached})
            event.set_extra(EXTRA_ATTACHED, attached)
            event.set_extra(EXTRA_ROWS, sorted(set(sources)))

    if (discussing or current or getattr(req, "image_urls", None) or host._has_image(event)) and stickers.picture_ready():
        todo = []
        for r in reversed(rows):
            for key in reversed(IMG_TOKEN.findall(r["text"])):
                if key in labels or key in current or key in todo or stickers.picture_given_up(key):
                    continue
                sticker, descr = stickers.cache.get(key, (False, ""))
                if not sticker and not descr:
                    todo.append(key)
        if todo and sees and getattr(req, "image_urls", None):
            # 引用着问的那张，原图已经跟着这条消息去了，不再另花钱认一遍。
            for key in await _quoted_keys(host, event):
                if key in todo:
                    todo.remove(key)
                    labels[key] = ATTACHED
        if todo:
            await stickers.describe_pictures(todo[:DESCRIBE_MAX], event.unified_msg_origin, DESCRIBE_WAIT)
    return labels


def confirm(host, event, resp) -> None:
    """模型确实收到了这一轮（有了回应）才记下「原图给过了」。请求失败的话，下次点名还会再带。"""
    attached = event.get_extra(EXTRA_ATTACHED)
    if not attached or getattr(resp, "role", "") == "err":
        return
    gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
    now = time.time()
    _sent(host, f"g:{gid}", uid, now).update({key: now for key in attached})


def resolvers(event, display, tag):
    """给这一轮的聊天记录用：原图已经交给模型的那几张换个写法。"""
    labels = event.get_extra(EXTRA_LABELS)
    if not labels:
        return display, tag
    return (lambda key: labels.get(key) or display(key)), (lambda key: labels.get(key) or tag(key))
