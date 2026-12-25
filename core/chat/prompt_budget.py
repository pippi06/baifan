"""提示词的预算规划、历史窗口和本轮可裁剪内容。不存放对话正文。"""
from __future__ import annotations

import asyncio
from collections import Counter
import hashlib
import json
import re
import time

from astrbot.api import logger

from .. import behavior, cache_ttl, history_light, markers, recall, tokens
from . import budget as budgeting, carry
from .language import EMOJI, SENT_END, strip_last_period
from .render import render_context
from .state import EXTRA_IDS
from ..util import tz

_OUTPUT_RESERVE = 2048  # 线路有上下文窗口上限时，给输出预留的 token


def _clip_forward(text: str, cap: int, family: str) -> tuple[str, int]:
    """转发记录超过 cap 时只留最后那部分，并在开头写明没带的行数。返回 (文字, 没带的行数)。"""
    if tokens.estimate(text, family) <= cap:
        return text, 0
    lines = text.split("\n")
    kept, used = [], 0
    for line in reversed(lines):
        size = tokens.estimate(line, family) + 1
        if kept and used + size > cap:
            break
        kept.append(line)
        used += size
    missing = len(lines) - len(kept)
    if missing <= 0:
        return text, 0
    note = f"〔转发的聊天记录太长，这里只带了最后 {len(kept)} 行，前面 {missing} 行没有带〕"
    return note + "\n" + "\n".join(reversed(kept)), missing


def _delivered_text(text: str) -> str:
    line = " ".join(text.split())
    if line.endswith("。") and not line.endswith("。。"):
        return line[:-1]
    return line


def _spare_repeats(piece, history, *, compact=False, normalize=True) -> int:
    """已带的长句按角色和全文一对一抵扣。短句或部分重合只在空间不足时让位。"""
    rows, draw = piece.source, piece.draw
    seen = {True: [], False: []}
    exact = Counter()
    for message in history:
        role = message.get("role") if isinstance(message, dict) else getattr(message, "role", "")
        if role in ("assistant", "user"):
            text = budgeting.text_of(message).strip()
            seen[role == "assistant"].append("".join(text.split()))
            # 入库时 clip 会把多行合为单空格，聊天分句也可能去掉最后一个句号。
            # 仅对已选中的白饭整条回复适用，保留单词间空格和语音、表情、引用标记。
            if compact and normalize and role == "assistant":
                text = _delivered_text(text)
            exact[role == "assistant", text] += 1
    # 宿主历史可能只有角色、没有群友 ID。同一句有多个发言人时，不能猜是哪一位。
    speakers = {}
    for row in rows:
        if row["to_bot"] and not row["is_bot"]:
            uid = row["uid"] if "uid" in row.keys() else ""
            speakers.setdefault(str(row["text"] or "").strip(), set()).add(uid)
    repeats, unique = [], []
    for row in rows:
        body = str(row["text"] or "").strip()
        text = "".join(body.split())
        bot = bool(row["is_bot"])
        if bot or row["to_bot"]:
            key = _delivered_text(body) if compact and normalize and bot else body
            if (len("".join(key.split())) >= (4 if compact and bot else 10)
                    and exact[bot, key] and (bot or len(speakers[body]) == 1)):
                exact[bot, key] -= 1
                continue
            if len(text) >= 4 and any(text in past for past in seen[bot]):
                repeats.append(len(unique))
        unique.append(row)
    removed = len(rows) - len(unique)
    if removed:
        rows[:] = unique
        piece.count = len(rows)
        piece.render = lambda n: draw(rows[-n:]) if n else ""
    if not repeats:
        return removed
    marked = set(repeats)
    order = repeats + [i for i in range(len(rows)) if i not in marked]  # 越靠前越先让出

    def render(n):
        keep = set(order[len(rows) - n:])
        return draw([row for i, row in enumerate(rows) if i in keep])

    piece.render = render
    return removed + len(repeats)


# 回复详情里「其他」的分项名称。没标名称的块按标记归类。
_LABELS = {"clock": "时间和状态", "life": "⟨她⟩的日子", "life_state": "此刻的状态", "journey": "成长与连续生活"}
_REMINDER = "<system_reminder>"
_SPEAKER = re.compile(r"<system_reminder>\s*User ID:\s*([^,\s<]{1,64})", re.I)
_QUOTED = re.compile(r"^\s*〔回「[^」]*」〕")
_SHOWN = re.compile(r"\[(?:表情|图片|视频|文件)[^\]\n]*\]")
_VOICE = "〔语音〕"
_AFTER_NAME = re.compile(r"[\s,，:：、。!！~～…]+")
_WORD = re.compile(r"\w")


def _key(text) -> str:
    """比对用：只把连续空白当成一个空格（入库时就是这样存的），其余一个字、一个标点都不能差。

    「不同意」和「同意」、1.5 万和 15 万、5 度和 -5 度都是两回事，漏掉改口比多带一行贵得多。"""
    return " ".join(str(text or "").split())


def _bare(text, names, wakes=()) -> set[str]:
    """这句话的写法，和去掉开头叫她的称呼之后的写法。

    名字后面要有空格或标点才算称呼，「白饭多少钱一份」里的不算。wakes 是宿主设置的唤醒前缀，宿主会直接切掉。"""
    text = _key(text)
    keys = {text}
    at = text.startswith("@")
    head = text[1:].lstrip() if at else text
    for name in names:
        if head.startswith(name):
            rest = head[len(name):]
            if at or _AFTER_NAME.match(rest):
                keys.add(_AFTER_NAME.sub("", rest, count=1) if _AFTER_NAME.match(rest) else rest)
    keys.update(text[len(wake):].strip() for wake in wakes if text.startswith(wake))
    return keys - {""}


def _texts(message) -> list[str]:
    body = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if isinstance(body, str):
        return [body]
    out = []
    for part in body or ():
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        kind = part.get("type") if isinstance(part, dict) else getattr(part, "type", "")
        if kind == "text" and isinstance(text, str) and not budgeting.is_carried(part):
            out.append(text)
    return out


def _sentences(text) -> list[str]:
    """按发送时的规矩断句（见 language.split_sentences）：换行、句末标点处断开，去掉句末的句号和表情符号。"""
    out = []
    for line in EMOJI.sub("", str(text or "")).split("\n"):
        at = 0
        for m in SENT_END.finditer(line):
            out.append(m[0])
            at = m.end()
        out.append(line[at:])
    return [part for x in out if (part := strip_last_period(_key(x)))]


def _sent_as(row: str, parts, clipped=False) -> bool:
    """row 是不是由 parts 里连着的几句发出来的。

    发送只会做这几件事：在断句处分条（入库时用空格连起来）、去掉句末的句号、把太短的一句用逗号并到前一句、
    去掉表情符号。除此之外一个字都不能差，「不，同意」「不。同意」「不同意」不会混。"""
    total = sum(map(len, parts))
    for first in range(len(parts)):
        at = size = 0
        for i in range(first, len(parts)):
            part = parts[i]
            if not row.startswith(part, at):
                if clipped and first == 0 and part.startswith(row[at:].rstrip()):
                    return True
                break
            at, size = at + len(part), size + len(part)
            if row.startswith("。", at) and not part.endswith("。"):
                at += 1
            if at >= len(row):
                # 去重、分条失败时实际发出的可能只有一部分。少了一半以上就留着这一行，它才是对方真正看到的。
                if size == total or (len(row) >= 4 and 2 * size >= total):
                    return True
                break
            gap = at
            while gap < len(row) and row[gap] == " ":
                gap += 1
            if gap == at and row[gap - 1] != "。":
                if row[gap] == "，" and i + 1 < len(parts) and not parts[i + 1].startswith("，"):
                    gap += 1
                elif _WORD.match(part[-1]):
                    break  # 两句之间什么都没有，那是连着写的另一句话
            at = gap
    return False


def _said(history):
    """对话历史里双方说过的话，从新到旧。用户那边按行拆开（连发的几条会并成一条），附上宿主标明的 QQ。

    入库时换行会变成空格，所以整条消息也算一种写法。她那边按发送时的断句拆开，见 _sent_as。"""
    users, bots = [], []
    for message in reversed(history):
        role = message.get("role") if isinstance(message, dict) else getattr(message, "role", "")
        if role == "assistant":
            parts = _sentences(markers.strip("\n".join(_texts(message))))
            if parts:
                bots.append(parts)
        elif role == "user":
            texts = _texts(message)
            uid = next((m[1] for t in texts if (m := _SPEAKER.match(t))), "")
            lines = [line for t in texts if not t.startswith(_REMINDER) for line in t.split("\n") if line.strip()]
            if lines:
                users.append((uid, lines))
    return users, bots


def _take_user(row, users, speakers, names=(), wakes=()) -> bool:
    """这一行是不是历史里那个人说过的同一句。认到就从历史里划掉，同一句说过两次时不会两行都去掉。

    宿主的历史没有消息编号，只能核对说话人和全文。只有整句相同才算，前面、中间多一个字都不算。"""
    raw = str(row["text"] or "")
    body = _QUOTED.sub("", raw)
    if "[img:" in body:
        return False  # 历史里旧图只剩「[图片]」，这里的图片描述是唯一的一份
    keys = _bare(body, names, wakes)
    if not any(_WORD.search(k) for k in keys):
        return False
    short = min(map(len, keys)) < 10
    if not row["to_bot"] and (body != raw or row["reply_to"] or short):
        return False  # 不是冲着她说的：回别人的，或「不去」「可以」这类短句，多半是另一回事
    if body != raw and short:
        return False  # 引用着别的话说「我同意」：同意的是哪件事，只有这一行写着
    shared = any(len(speakers.get(k, ())) > 1 for k in keys)
    who = str(row["uid"] or "")
    for uid, lines in users:
        if uid:
            if uid != who:
                continue
        elif not row["to_bot"] or shared or short:
            continue  # 宿主没标明是谁说的：只认冲着她说的长句，且近期没有第二个人说过一样的
        for i, line in enumerate(lines):
            if keys & _bare(line, names):
                del lines[i]
                return True
        if len(lines) > 1 and keys & _bare("\n".join(lines), names):
            lines.clear()
            return True
    return False


def _take_bot(row, bots) -> str | None:
    """她说过、历史里也有的一句。返回去掉正文后还要留下的标注（发过什么图、是不是语音），认不到返回 None。"""
    text = str(row["text"] or "")
    voice = _VOICE in text
    body = _SHOWN.sub("", text.replace(_VOICE, ""))
    clipped = body.rstrip().endswith("…") and len(text) >= 400
    key = _key(EMOJI.sub("", body))
    if len(key) < 2 or not _WORD.search(key):
        return None
    if clipped:
        key = key[:-1]
    for i, parts in enumerate(bots):
        if _sent_as(key, parts, clipped):
            del bots[i]
            notes = _SHOWN.findall(text)
            if voice:
                notes.insert(0, _VOICE + " ".join(body.split())[:8] + "……")
            return "".join(notes)
    return None


def _drop_repeats(piece, history, names=(), wakes=()) -> int:
    """「群里刚才」里去掉对话历史已经带着的句子，再按条数收紧。返回去掉的行数。

    从新到旧一一抵消。群友的话按宿主附的 QQ 认人，不会把别人说的同一句当成他的。
    她自己的话按发送前后都不变的文字比对，表情包和语音的标注留下，「你刚才发的什么」仍答得上来。
    """
    rows, draw = piece.source, piece.draw
    users, bots = _said(history)
    speakers = {}
    names = sorted((n for n in names if n), key=len, reverse=True)
    wakes = [w for w in wakes if isinstance(w, str) and w]
    for row in rows:
        if not row["is_bot"]:
            for key in _bare(_QUOTED.sub("", str(row["text"] or "")), names, wakes):
                speakers.setdefault(key, set()).add(row["uid"])
    same = lambda row: _take_user(row, users, speakers, names, wakes)
    # 先配冲着她说的，再配其余的：同一句先后对她和对别人各说过一次时，历史里那份是对她说的。
    taken = {id(row) for direct in (True, False) for row in reversed(rows)
             if not row["is_bot"] and bool(row["to_bot"]) is direct and same(row)}
    kept = []
    for row in reversed(rows):
        if row["is_bot"]:
            left = _take_bot(row, bots)
            if left is None:
                kept.append(row)
            elif left:
                kept.append(dict(row, text=left))
        elif id(row) not in taken:
            kept.append(row)
    kept.reverse()
    removed = len(rows) - len(kept)
    if piece.lines > 0:
        kept = kept[-piece.lines:]
    rows[:] = kept
    piece.count = len(rows)
    piece.render = lambda n: draw(rows[-n:]) if n else ""
    return removed


class _Blocks(list):
    """本轮临时背景的各块，按加入顺序排版。

    旧方式（预算为 0）全部照带。开了动态预算时，标了类别的块交给规划器裁剪，必带的块不动。
    """

    def put(self, text, kind="other", required=True, tag="", name=""):
        self.append(budgeting.Piece(kind, lambda n, text=text: text, required=required, tag=tag, name=name))

    def rows(self, kind, rows, render, keep="head", tag=""):
        """可按条目裁剪的块。render(子集) 给出只带这几条时的整块文字，keep 决定留哪一端。"""
        full = list(rows)
        piece = budgeting.Piece(
            kind, lambda n: render(full[-n:] if keep == "tail" else full[:n]),
            count=len(full), keep=keep, tag=tag, source=full, draw=render,
        )
        self.append(piece)
        return full

    def texts(self, planned: bool, *, clock_last=False) -> list[str]:
        pieces = self
        if clock_last and self and self[0].tag == "clock":
            pieces = (*self[1:], self[0])
        if planned:
            return [piece.text for piece in pieces if piece.text]
        return [piece.render(piece.count) for piece in pieces]


def _own_context(part):
    return (getattr(part, "_no_save", False)
            and str(getattr(part, "text", "")).startswith(("<群聊现场>\n（这些是你自己", "<对话背景>\n（这些是你自己")))


def _current_tokens(req, family, modalities):
    """按宿主实际组装顺序估算用户原文、其他插件的块和媒体。重试将替换的旧现场不计。"""
    images = len(getattr(req, "image_urls", None) or ())
    audio = len(getattr(req, "audio_urls", None) or ())
    prompt = str(req.prompt or "")
    if not prompt.strip():
        if images and (not modalities or "image" in modalities):
            prompt = "[图片]"
        elif audio and (not modalities or "audio" in modalities):
            prompt = "[音频]"
        else:
            prompt = ""
    total = tokens.estimate(prompt, family)
    total += images * tokens.part_tokens({"type": "image_url"}, family, modalities)
    total += audio * tokens.part_tokens({"type": "audio_url"}, family, modalities)
    for part in getattr(req, "extra_user_content_parts", None) or ():
        if not _own_context(part):
            total += tokens.part_tokens(part, family, modalities)
    return total


_ANCHOR_KEY = "history_anchor:"
_ANCHOR_DAYS = 14


def _freeze(value):
    return tuple(_freeze(v) for v in value) if isinstance(value, list) else value


def dump_anchor(entry, now: float) -> str:
    """只含内容指纹、下标和线路人格标识，不含聊天正文。"""
    return json.dumps({"v": 1, "ts": int(now), "slots": [[scope, mark, start] for scope, (mark, start)
                                                         in entry[2].items()]}, ensure_ascii=False)


def load_anchor(raw: str, now: float):
    """读不懂、过期或结构不对就当没有：下一轮照常重新切一次，不影响聊天。"""
    try:
        data = json.loads(raw)
        if data["v"] != 1 or not 0 <= now - data["ts"] <= _ANCHOR_DAYS * 86400 or not data["slots"]:
            return None
        slots = {}
        for scope, mark, start in data["slots"][-8:]:
            if not isinstance(scope, list) or not isinstance(mark, str) or type(start) is not int or start < 0:
                return None
            slots[_freeze(scope)] = (mark, start)
        mark, start = next(reversed(slots.values()))
        return data["ts"], (mark, start, slots)
    except (ValueError, TypeError, KeyError, StopIteration, RecursionError):
        return None


class PromptBudget:
    async def _load_anchors(self) -> None:
        """重载后接着用上次的历史起点。以前只在内存里，每重载一次，各会话的第一轮都要整段重算历史。"""
        job = self.__dict__.get("_anchors_job")
        if job is None:
            job = self._anchors_job = asyncio.ensure_future(self._read_anchors())
        # 几个群同时来消息时都等这一次读完，谁也不会用空的起点抢先重切。
        await asyncio.shield(job)

    async def _read_anchors(self) -> None:
        anchors = self.__dict__.setdefault("_history_anchors", {})
        try:
            saved = await self.db.run(self.db.kv_prefix, _ANCHOR_KEY)
            now, found, stale = time.time(), [], []
            for key, raw in saved.items():
                entry = load_anchor(raw, now)
                if entry is None:
                    stale.append(key)
                else:
                    found.append((entry[0], key[len(_ANCHOR_KEY):], entry[1]))
            found.sort(key=lambda item: item[0])
            stale += [_ANCHOR_KEY + sid for _, sid, _ in found[:-256]]
            for _, sid, entry in found[-256:]:
                anchors.setdefault(sid, entry)
            if stale:
                await self.db.run(self.db.kv_delete, stale)
        except Exception as exc:
            logger.debug("[白饭] 历史起点未读取，本次重新选取。类型 %s", type(exc).__name__)

    def _save_anchor(self, sid: str, before) -> None:
        """起点变了才写。平时历史只在尾部增长，起点几十轮才动一次。"""
        entry = self._history_anchors.get(sid)
        if entry is None or before is not None and before == entry[2]:
            return
        try:
            self.spawn(self.db.run(self.db.kv_set, _ANCHOR_KEY + sid, dump_anchor(entry, time.time())))
        except Exception as exc:
            logger.debug("[白饭] 历史起点未保存。类型 %s", type(exc).__name__)

    def _prefix_lost(self, req, sid, scope, profile, conf) -> bool:
        """这一轮的缓存前缀是不是反正要重写：人设、规则或工具换成了没用过的，或者隔得太久已经过期。

        每个会话记最近几份指纹和时间：两份轮着用的都还热着，不算丢。接连两轮都是新的，说明每轮都在变，
        提前切也没用，不管它。只记在内存里，重载后的第一轮不知道，按没变处理。"""
        try:
            tools = sorted([t.name, t.description, t.parameters] for t in getattr(req.func_tool, "tools", None) or ()
                           if getattr(t, "active", True)) if req.func_tool else []
            mark = hashlib.blake2b(json.dumps([req.system_prompt or "", tools], ensure_ascii=False,
                                              default=repr).encode("utf-8", "replace"), digest_size=12).digest()
        except Exception:
            return False
        now = time.time()
        seen = self.__dict__.setdefault("_prefix_seen", {})
        marks, fresh = seen.pop((sid, scope), None) or ({}, 0)
        last = marks.pop(mark, None)
        known = bool(marks) or last is not None
        fresh = fresh + 1 if last is None and known else 0
        marks[mark] = now
        while len(marks) > 4:
            marks.pop(next(iter(marks)))
        seen[(sid, scope)] = (marks, fresh)
        while len(seen) > 512:
            seen.pop(next(iter(seen)))
        if last is None:
            return known and fresh == 1
        # 只认说得准的时长。其他线路没有写明，宁可当作还在。
        life = None
        if profile == "gpt":
            state = self.__dict__.get("_cache_ttl") or {}
            long = conf.get("type") == "openai_responses" and (state.get("long") or {}).get(sid)
            life = cache_ttl.LONG if long else cache_ttl.SHORT
        elif profile == "custom":
            life = 3600
        return life is not None and now - last > life

    def _budget_provider(self, event):
        pid = event.get_extra("selected_provider")
        return (self.context.get_provider_by_id(pid) if isinstance(pid, str) and pid
                else self.context.get_using_provider(event.unified_msg_origin))

    def _history_cache_active(self, event):
        if not getattr(self, "cache_active", False):
            return False
        policies = getattr(self, "cache_policies", None)
        if policies is None or not getattr(policies, "entries", True):
            return True
        try:
            provider = self._budget_provider(event)
            return provider is not None and policies.profile(provider) != "host"
        except Exception:
            return False

    def _cache_profile(self, event) -> str:
        """本轮线路实际生效的缓存专项（deepseek、gpt、custom、gemini、general、host）。拿不到时为空串。"""
        if not getattr(self, "cache_active", False):
            return ""
        policies = getattr(self, "cache_policies", None)
        if policies is None:
            return ""
        try:
            provider = self._budget_provider(event)
            return str(policies.profile(provider)) if provider is not None else ""
        except Exception:
            return ""

    async def _cache_long(self, event, sid: str, req=None) -> bool:
        """这个会话的 GPT 断点要不要留 12 小时。只有官方 Responses 线路有这一档。"""
        try:
            if self._cache_profile(event) != "gpt" or self._budget_route(event)[0].get("type") != "openai_responses":
                return False
            info = event.get_extra("bf_budget")
            fixed = info.get("fixed") if isinstance(info, dict) else None
            if not isinstance(fixed, dict):
                return False  # 没开动态预算时历史不裁，量级不好估，沿用 30 分钟
            tools = fixed.get("tools")
            if tools is None:
                from ..chat_meter import _tool_tokens
                conf, model = self._budget_route(event)[:2]
                try:
                    tools = _tool_tokens(getattr(req, "func_tool", None), conf, model)
                except (AttributeError, TypeError, ValueError, RecursionError):
                    tools = 0
            # 追加的群聊记录在缓存过期时会收掉，不会跟着重写，不算进「留 12 小时能省下的」。
            history = ((info.get("used") or {}).get("history") or 0) - (info.get("carried") or 0)
            return await cache_ttl.choose(self, sid, (fixed.get("system") or 0) + (tools or 0), history)
        except Exception as exc:
            logger.debug("[白饭] 缓存时长沿用 30 分钟。类型 %s", type(exc).__name__)
            return False

    def _old_thinking_dropped(self, profile, conf, req) -> bool:
        """历史里的旧思考会不会进入本次请求的上下文。只认官方 DeepSeek 的 Chat 接口。

        DeepSeek 文档：请求不带工具时，以前各轮的 reasoning_content 会被忽略，不拼进上下文；
        带工具时全部拼入，照常计入。
        """
        if (profile != "deepseek" or conf.get("type") != "openai_chat_completion"
                or "api.deepseek.com" not in str(conf.get("api_base") or "")):
            return False
        modalities = conf.get("modalities")
        tools = getattr(req, "func_tool", None) if not modalities or "tool_use" in modalities else None
        return not getattr(tools, "tools", None)

    def _wake_prefixes(self, event) -> tuple:
        """宿主认的唤醒前缀。消息以它开头时，宿主切掉之后才放进对话历史。"""
        try:
            found = self.context.get_config(umo=event.unified_msg_origin).get("wake_prefix") or ()
            return (found,) if isinstance(found, str) else tuple(found)
        except Exception:
            return ()

    def _budget_route(self, event):
        try:
            provider = self._budget_provider(event)
            conf = getattr(provider, "provider_config", None) or {}
            model = ""
            try:
                model = provider.get_model()
            except Exception:
                model = conf.get("model", "")
            return conf, model or conf.get("model", "")
        except Exception:
            return {}, ""

    def _route_profile(self, event, route=None, *, req=None) -> tuple[str, int]:
        """本轮线路的分词口径和上下文窗口。拿不到线路信息就用通用系数、不限窗口。"""
        conf, model = route or self._budget_route(event)
        if getattr(req, "model", None) and self._history_cache_active(event):
            model = req.model
        size = conf.get("max_context_tokens")
        return tokens.family_of(conf.get("type", ""), model), size if type(size) is int and size > 0 else 0

    def _plan_budget(self, event, req, sid: str, group: bool, limit: int, blocks, shared: int, *, compact=False) -> dict:
        """给本轮的可裁剪内容分配预算，并定下宿主历史从哪一条开始发。

        这里只做规划。宿主历史不在请求对象上删，发给模型的那一刻才从副本里去掉窗口之前的部分
        （见 core/chat_meter.py），宿主保存的会话不受影响。
        """
        optimize = self._history_cache_active(event)
        conf, model = self._budget_route(event)
        chosen = getattr(req, "model", None) or model
        if optimize:
            model = chosen
        family, size = self._route_profile(event, (conf, model))

        def count_text(text):
            return tokens.estimate(text, family)

        # 选历史窗口、统计原始长度和已选长度共用本轮计数。节选临时副本单独估算。
        past = recall.strip(list(getattr(req, "contexts", None) or []), event.get_extra(recall.EXTRA_CUTS))
        history = history_light.compact(past, event.get_extra("bf_history_mode"))
        # 「往后追加」的几截另有上限，不占历史的额度：她和人说过的话留多少轮，和没开时一样。
        moved = event.get_extra(carry.EXTRA)
        if moved is not None:
            history = carry.hide(history)
        profile = self._cache_profile(event) if optimize else ""
        # 服务商不会读到的旧思考不占窗口，否则几条回复的思考就能把历史挤到只剩一两轮。
        thinking = not self._old_thinking_dropped(profile, conf, req)
        sizes = [tokens.message_tokens(message, family, thinking=thinking) for message in history]
        measured = dict(zip(map(id, history), sizes))

        def count_message(message):
            value = measured.get(id(message))
            return value if value is not None else tokens.message_tokens(message, family, thinking=thinking)

        # 读缓存便宜的线路放宽历史额度、重切切得更深。多出来的历史不向其他类别收费（见下面的 charged）。
        boost, low = budgeting.tuning(profile)

        modalities = conf.get("modalities")
        fixed = dict(system=count_text(req.system_prompt or ""), prompt=_current_tokens(req, family, modalities))
        # 线路写明了上下文窗口时，预算再大也要给固定部分和输出留出位置。
        # 以配置档位识别会话。线路的临时余量会随本轮正文和媒体长度变化，
        # 它只约束当前截取上限，不能每变一个字就换掉历史起点。
        scope_budget = normal = shared
        windowed = bool(shared)
        clamped = False
        if size:
            from ..chat_meter import _tool_tokens
            # 规划时按当前可见的工具留位；发送时由 chat_meter 按实际工具覆盖这一项，不再扣一次。
            tools = getattr(req, "func_tool", None) if not modalities or "tool_use" in modalities else None
            try:
                fixed["tools"] = _tool_tokens(tools, conf, model)
            except (AttributeError, TypeError, ValueError, RecursionError):
                fixed["tools"] = None
            wrapper = count_text(render_context(in_group=group, blocks=[""] * len(blocks), compact=compact))
            overhead = tokens.MESSAGE_OVERHEAD * (1 + bool(req.system_prompt)) + wrapper
            available = max(size - fixed["system"] - overhead - _OUTPUT_RESERVE, 0)
            normal = min(shared, available)
            room = max(available - fixed["prompt"] - (fixed["tools"] or 0), 0)
            if room < limit:
                limit, clamped = room, True
            # 群级窗口只按线路的余量收紧。不能按个人预算收：那样同群一个预算小的人会把全群的窗口带着来回变。
            shared = min(shared, room)

        # shared 为 0：群级没开预算，只有这个人开了，历史不裁。
        allowance = nominal = int(budgeting.history_allowance(shared, group) * boost)
        if size:
            required = sum(count_text(p.render(p.count)) for p in blocks if p.required)
            allowance = min(allowance, max(room - required, 0))
        anchors = self.__dict__.setdefault("_history_anchors", {})
        start, anchor, recut, selected = 0, "", False, history
        if windowed:
            cid = str(getattr(getattr(req, "conversation", None), "cid", "") or "")
            # 临时图片、长问题或工具可能把额度压到普通窗口的下限以下。
            # 这种请求另记一个起点，恢复普通聊天仍能沿用上次的历史。
            # 仍按实际额度选取完整轮次，host 与关闭优化时沿用原来的分区。
            partition = shared
            if optimize:
                narrow = allowance < budgeting.FLOOR * int(budgeting.history_allowance(normal, group) * boost)
                # 必填块挤占历史时只借用受限窗口，实际额度仍逐轮按完整内容计算。
                window = "narrow" if narrow else "required" if allowance < nominal else "normal"
                persona = getattr(getattr(req, "conversation", None), "persona_id", None)
                if not persona:
                    persona = behavior.persona_key(self, getattr(event, "unified_msg_origin", None))
                partition = (scope_budget, window, str(persona))
            scope = (cid, str(conf.get("id") or ""), str(chosen), family, partition)
            before = dict(anchors[sid][2]) if sid in anchors else None
            early = budgeting.EARLY if optimize and self._prefix_lost(req, sid, scope, profile, conf) else None
            start, anchor, recut, selected = budgeting.scoped_history(
                anchors, sid, scope, history, allowance, count_message, low=low, early=early)
            if moved is not None and recut:
                moved.clear(req)  # 整段历史反正要重写，旧的几截趁这时收掉
            self._save_anchor(sid, before)
        # 历史窗口是全群共用的，按群级预算定。某个人的预算比群级小（或只有他开了预算）时，
        # 历史只按他自己那份额度记账，不然窗口内的历史会把他的记忆、群聊记录和摘要全部挤掉。
        within = sum(map(count_message, selected))
        charged = min(within, budgeting.history_allowance(limit, group))
        if size:
            # 个人档位不承担的群历史仍然占用真实窗口。
            charged = max(charged, within + (moved.weigh(count_text) if moved is not None else 0) - (room - limit))
        # 只限制每轮变化的群聊背景，不改变全群共用的历史窗口。
        repeated = cap = 0
        for piece in blocks:
            if piece.tag == "transcript":
                piece.cap = cap = max(budgeting.transcript_allowance(limit), 1)
                if optimize:
                    repeated = _drop_repeats(piece, selected, [*self.bot_names(), str(event.get_self_id() or "")], self._wake_prefixes(event))
                else:
                    repeated = _spare_repeats(piece, selected, compact=getattr(self, "cache_active", False),
                                               normalize=False)
                    if piece.lines > 0 and piece.count > piece.lines:
                        piece.count = piece.lines
        plan = budgeting.allocate(blocks, limit, charged, count_text)
        held = 0
        if moved is not None:
            held = self._carry(event, req, moved, blocks, plan, shared, allowance, within, selected, fixed, count_text)
        others = {}
        for piece in blocks:
            if piece.kind == "other" and piece.text and piece.tag != "search":
                label = piece.name or _LABELS.get(piece.tag, "其他提示")
                others[label] = others.get(label, 0) + (piece.tokens or count_text(piece.text))
        return dict(
            others=others,
            budget=limit, allowance=allowance, transcript_cap=cap, windowed=windowed, anchor=anchor, start=start,
            messages=len(history), planned_excerpt=any(a is not b for a, b in zip(selected, history[start:])),
            recut=recut, history_all=sum(sizes) + held, used=dict(plan.used, history=within + held), caps=plan.caps,
            dropped=plan.dropped, total=plan.total - charged + within + held, over=plan.over, family=family,
            exact=tokens.EXACT, fixed=fixed, clamped=clamped, repeated=repeated, history_extra=within + held - charged,
            low=low, boost=boost, thinking=thinking, profile=profile, carried=held,
        )

    def _carry(self, event, req, moved, blocks, plan, shared, allowance, within, selected, fixed, count_text) -> int:
        """「群里刚才」选好之后，定下哪几行追加进历史。返回历史里已有的几截占多少 token。"""
        piece = next((p for p in blocks if p.tag == "transcript"), None)
        moved.room = budgeting.history_allowance(shared, True)
        before = piece.tokens if piece is not None else 0
        rounds = sum(map(budgeting._starts_turn, selected))
        turns = max((allowance - within) / (within / rounds if rounds > 3 else carry.PER_TURN), 1)
        mine = event.get_extra(EXTRA_IDS) or ()
        if piece is not None and (since := event.get_extra("bf_bare_since")):
            # 他只叫了一声、排队时才补的话：现场里写着「就在群里刚才里」，这几句要留在那儿
            mine = [r["id"] for r in piece.source if r["uid"] == str(event.get_sender_id() or "") and r["ts"] >= since]
        try:
            carry.place(moved, piece, mine, count_text, turns,
                        (fixed.get("system") or 0) + (fixed.get("tools") or 0) + within, tz(self.tz_hours))
        except Exception as exc:
            moved.text = ""  # 「群里刚才」原样留在临时现场，最多和历史里的重一次
            logger.warning("[白饭] 群聊往后追加这一轮没用上，照原来的写法。类型 %s", type(exc).__name__)
        if piece is not None:
            change = piece.tokens + (moved.note.get("tokens") or 0) - before
            plan.used["recent"] += change
            plan.total += change
        return 0 if moved.aside else moved.weigh(count_text)

    def _apply_prompt_budget(self, scene, forward_cut, settings):
        event, req = scene.event, scene.req
        gid, uid, sid = scene.gid, scene.uid, scene.sid
        budget, blocks = scene.budget, scene.blocks
        # 动态预算：按类别裁剪可选内容。被裁掉的记忆不算本轮带过，口头禅也只给留下的那几条记冷却。
        event.set_extra("bf_history_mode", history_light.mode_for(event, req, bool(gid)))
        event.set_extra("bf_budget", None)
        event.set_extra("bf_thinking", None)  # 重试时不沿用上一次的思考记录
        # 思考强度随本轮快照定下来。发请求时（core/chat_meter.py）用这一份，中途改设置下一轮才生效。
        level = self.c("context", "thinking", "不指定", gid=gid, uid=uid)
        if gid and self._history_cache_active(event):
            # 思考强度是多数服务商缓存前缀的一部分，同群里随发言人变一次，整段历史就白缓存一次。
            # 开着缓存优化时群聊按群级取，个人覆盖只在私聊生效。
            try:
                level = self._group_settings().get("context", "thinking", "不指定")
            except (AttributeError, TypeError, ValueError):
                pass
        event.set_extra("bf_thinking_level", level)
        if budget:
            # 群里的历史窗口按群级预算定。同群有人单独设了预算时，窗口也不跟着来回变，前缀缓存才稳。
            shared = budget
            if gid:
                try:
                    shared = max(int(self._group_settings().get("context", "budget_tokens", 0)), 0)
                except (AttributeError, ValueError, TypeError):
                    shared = budget
            try:
                info = self._plan_budget(event, req, sid, bool(gid), budget, blocks, shared, compact=scene.compact)
            except Exception as error:
                # 规划出错不能让整轮的临时背景一起丢（里面有身份核验行）。这一轮只带必带的块，历史不裁。
                logger.warning(f"[白饭] 动态上下文规划出错，这一轮只带必带内容（{type(error).__name__}）")
                plan = budgeting.allocate(blocks, 0, 0, len)
                info = dict(budget=budget, failed=True, windowed=False, dropped=plan.dropped,
                            used=dict(plan.used, history=None))  # 历史这一轮全量发出，没有估
            info["forward_cut"] = forward_cut
            if settings and settings.reduction:
                info["original"], info["adjustment"] = settings.reduction
            event.set_extra("bf_budget", info)
            for piece in blocks:
                if piece.source is not None:
                    piece.source[:] = piece.source[-piece.kept:] if piece.keep == "tail" and piece.kept else piece.source[:piece.kept]
            scene.attached = [pair for pair in scene.attached if pair[1]]
            if any(piece.tag == "life" and not piece.text for piece in blocks):
                scene.attached = [pair for pair in scene.attached if pair[0] != "life"]
            kept = {r["id"] for piece in blocks if piece.tag in ("saying", "style") for r in piece.source}
            scene.sayings = [r for r in scene.sayings if r["id"] in kept]
        for piece in blocks:
            if piece.tag == "style":
                for r in piece.source:
                    self._style_used[int(r["id"])] = scene.now
