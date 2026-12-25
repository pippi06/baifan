"""常规统计不保存正文。管理员选择单个会话限时调试时，脱敏片段在独立窗口内存中保存。"""
import asyncio
from collections import OrderedDict, deque
from copy import deepcopy
import math
import time
from weakref import WeakKeyDictionary, ref

from ..core import why as causes
from ..core.metering import ROUND
from ..core.outgoing import EXTRA_FAULT
from ..core.usage import parse_usage, safe_id
from ..core.learning import REASONS
from .common import redact
from .debug import DebugWindow, valid_chat_id
from ..connections import OFFICIAL


def _current_task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _number(value):
    if type(value) in (int, float) and 0 <= value < 2**53 and math.isfinite(value):
        return value
    return None


def _tokens(n):
    return n if type(n) is int and 0 <= n < 2**53 else None


def _sum(a, b):
    return _tokens(a + b) if a is not None and b is not None else None


def _prefix(event):
    """只复制前缀诊断的枚举与数量，不透传工具定义、请求、摘要或散列。"""
    data = event.get_extra("baifan_cache_prefix")
    if not isinstance(data, dict):
        return None
    parts = ("new", "same", "changed", "unknown")
    choices = {
        "state": ("new", "stable", "system", "tools", "history", "multiple", "unknown"),
        "system": parts, "tools": parts, "history": (*parts, "extended"),
    }
    if any(type(data.get(k)) is not str or data[k] not in options for k, options in choices.items()):
        return None
    common, count = _tokens(data.get("common")), _tokens(data.get("count"))
    if common is None or count is None or common > min(128, count) or type(data.get("sorted")) is not bool:
        return None
    return {k: data[k] for k in (*choices, "common", "count", "sorted")}


def _add_usage(row, stats):
    """只合并各回包都能确认的字段，避免把分段数据当成本轮总量。"""
    # 全轮统计依旧要求每段都已知。另存可核对的小计，防止一个缺字段的工具回包抹掉其他段。
    sample = row.setdefault("cache_sample", dict(calls=0, input=0, cached=0))
    count, read = _tokens(stats.get("input")), _tokens(stats.get("cached"))
    # 主对话可能因工具续轮而多次响应。末次与已知输入另存，不改变完整用量或缓存口径。
    inputs = row.setdefault("main_inputs", dict(last=None, known=0, reported=0))
    inputs["last"] = count
    if count is not None:
        inputs["known"] = _sum(inputs["known"], count)
        inputs["reported"] += 1
    if count and read is not None and read <= count:
        sample["calls"] += 1
        sample["input"] = _sum(sample["input"], count)
        sample["cached"] = _sum(sample["cached"], read)
    for field in ("write", "write_5m", "write_1h", "write_30m", "write_12h"):
        amount = _tokens(stats.get(field))
        if amount is not None:
            sample[field] = _sum(sample.get(field, 0), amount)
            key = field + "_calls"
            sample[key] = sample.get(key, 0) + 1
    usage = {k: stats[k] for k in ("input", "cached", "output", "total")}
    cache = {k: stats[k] for k in ("other", "write", "source")}
    if not any(v is not None for v in usage.values()):
        usage = None
        if cache["write"] is None:
            cache = None
    if row["calls"]:
        previous = row["usage"]
        usage = {k: _sum(previous[k], v) for k, v in usage.items()} if previous and usage else None
        previous = row["cache"]
        if previous and cache:
            for k in ("other", "write"):
                cache[k] = _sum(previous[k], cache[k])
            if previous["source"] != cache["source"]:
                cache["source"] = "mixed"
        else:
            cache = None
    row["usage"], row["cache"] = usage, cache


def _reason(event, group, merged):
    if event.get_extra("baifan_poked"):
        return "戳一戳"
    if not group:
        return "私聊消息"
    reason = event.get_extra("baifan_chime")
    if reason in ("引用了我的话", "有人提到我", "接着刚才的话聊", "聊到感兴趣的", "像是在跟我说话",
                  "可能在接我的话", "沾到群里的梗", "冷场了来暖暖场", "群里正热闹", "随缘", "这个问题没人理"):
        return reason
    if event.get_extra("baifan_quote_ts"):
        return "引用了我的话"
    if any(type(c).__name__ == "At" and str(c.qq) == str(event.get_self_id())
           for c in event.get_messages() or ()):
        return "群里 @ 机器人"
    if event.is_at_or_wake_command or merged > 1:
        # 合并后最初的 At 组件可能已替换为 Plain。不能据此认定是点名或 @。
        return "@ 或唤醒词"
    return "群聊消息"


def _counts(req, dynamic, group):
    """只统计白饭本轮临时块中列出的个人、群记忆条目。背景中没有具体记忆编号。"""
    tag = "群聊现场" if group else "对话背景"
    for part in reversed(getattr(req, "extra_user_content_parts", None) or []):
        if not getattr(part, "_no_save", False):
            continue
        text = getattr(part, "text", "")
        if not (isinstance(text, str) and len(text) == dynamic and len(text) <= 65536
                and text.startswith(f"<{tag}>\n（这些是你自己") and text.endswith(f"\n</{tag}>")):
            continue
        cards = groups = 0
        section = None
        for line in text.splitlines():
            if section and line.startswith("- "):
                if section == "card":
                    cards += 1
                else:
                    groups += 1
            elif line == "这个群以前发生过的事，沾边的：":
                section = "group"
            elif line.startswith(("关于", "话里提到的")) and "，你记得这些" in line and line.endswith("："):
                section = "card"
            else:
                section = None
        return cards, groups
    return None, None


def _memories(event, req, sample, gid):
    """编号只取同一份请求上的记录，禁止从文字或事后查询结果配对。"""
    data = event.get_extra("bf_memory_refs")
    if data is None:
        cards, groups = _counts(req, sample.get("dynamic"), gid)
        return None, False, cards, groups, None
    missing = None, False, None, None, None
    try:
        key, start, refs, counts = data
        if not isinstance(key, ref) or key() is not req or start != sample["start"] or len(refs) > 64:
            return missing
        kinds = {"speaker", "mentioned", "group", "style", "life"}
        if not isinstance(counts, dict) or not counts.keys() <= kinds:
            return missing
        if any(_tokens(n) is None for n in counts.values()):
            return missing
        total = sum(counts.values())
        if len(refs) != min(total, 64):
            return missing
        remaining = counts.copy()
        memories = []
        for kind, mid in refs:
            if not _tokens(mid) or not remaining.get(kind):
                return missing
            remaining[kind] -= 1
            memories.append(dict(kind=kind, id=mid))
        cards = counts.get("speaker", 0) + counts.get("mentioned", 0)
        return memories, total > 64, cards, counts.get("group", 0), counts.get("style", 0)
    except (TypeError, KeyError, ValueError):
        return missing


_KINDS = ("recent", "memory", "digest", "other")


def _count(value):
    return value if type(value) is int and 0 <= value < 2**40 else None


def _request_check(info):
    """不保存原始请求、参数、标识或正文。缺核对数据时隐藏这一块。"""
    keys = ("system", "system_count", "repeats", "history", "current", "functions",
            "native", "images", "hidden", "group", "total")
    if not isinstance(info, dict) or _count(info.get("total")) is None:
        return None
    return {k: _count(info.get(k)) for k in keys}


# 回复详情里「其他」的分项。只认这些固定名称，别的一律归到「其他提示」，不会带出消息内容。
_OTHERS = ("说话口吻", "语气微调", "说话的是谁", "时间和状态", "⟨她⟩的日子", "此刻的状态", "成长与连续生活", "引用的内容",
           "接话说明", "话头提醒", "联网说明", "图片说明", "语音说明", "本人可用动作", "偶尔的念头", "换个句式", "兴趣")


def _others(rows):
    out = {}
    for name, n in (rows.items() if isinstance(rows, dict) else ()):
        if n := _count(n):
            name = name if name in _OTHERS else "其他提示"
            out[name] = out.get(name, 0) + n
    return sorted(out.items(), key=lambda item: -item[1])


def _budget(info):
    """本轮动态预算的摘要。只留数字和固定标记，不留任何消息内容或指纹。"""
    if not isinstance(info, dict) or _count(info.get("budget")) is None:
        return None
    used, caps, dropped = (info.get(k) if isinstance(info.get(k), dict) else {} for k in ("used", "caps", "dropped"))
    fixed = info.get("fixed") if isinstance(info.get("fixed"), dict) else {}
    result = dict(
        budget=info["budget"], total=_count(info.get("total")), over=bool(info.get("over")),
        clamped=bool(info.get("clamped")), repeated=_count(info.get("repeated")),
        failed=bool(info.get("failed")), history_extra=_count(info.get("history_extra")),
        forward_cut=_count(info.get("forward_cut")), transcript_cap=_count(info.get("transcript_cap")),
        used={k: _count(used.get(k)) for k in (*_KINDS, "history")},
        caps={k: _count(caps.get(k)) for k in _KINDS},
        dropped={k: _count(dropped.get(k)) for k in _KINDS}, others=_others(info.get("others")),
        history=dict(messages=_count(info.get("messages")), start=_count(info.get("start")),
                     all=_count(info.get("history_all")), allowance=_count(info.get("allowance")),
                     recut=bool(info.get("recut")), excerpted=bool(info.get("excerpted")),
                     # None 表示没能接上宿主的发送入口，历史这一轮没有裁。
                     sent_cut=_count(info.get("sent_cut")) if "sent_cut" in info else None,
                     bound="sent_cut" in info),
        fixed={k: _count(fixed.get(k)) for k in ("system", "prompt", "tools")},
        estimated=not info.get("exact"),
    )
    original = _count(info.get("original"))
    if original is not None and info.get("adjustment"):
        result.update(original=original, adjustment=redact(info["adjustment"])[:100])
    return result


def _search(info):
    """只保留搜索摘要，查询内容和网页原文不进回复记录。"""
    if not isinstance(info, dict) or info.get("status") not in (
        "hit", "ok", "empty", "failed", "blocked", "unavailable", "private", "skipped"
    ):
        return None
    return dict(status=info["status"], called=info.get("called") is True,
                count=_count(info.get("count")), tokens=_count(info.get("tokens")),
                backend=redact(info.get("backend"))[:60], reason=redact(info.get("reason"))[:100])


def _thinking(directive):
    """思考强度的请求值和每次调用的实际结果。"""
    if not isinstance(directive, dict) or type(directive.get("level")) is not str:
        return None
    results = []
    for item in (directive.get("results") or [])[-8:]:
        if isinstance(item, dict):
            results.append(dict(applied=bool(item.get("applied")), value=str(item.get("value") or "")[:60],
                                reason=str(item.get("reason") or "")[:60]))
    return dict(level=directive["level"][:8], results=results)


class Traces:
    """一个事件占一行。只用弱引用观察未完成的投递，不占有事件或回复内容。"""

    def __init__(self):
        self._rows = OrderedDict()
        self._events = WeakKeyDictionary()
        self._pipelines = WeakKeyDictionary()  # 事件 → 处理这条消息的流水线任务（弱引用）
        self._arrival_events = WeakKeyDictionary()
        self._arrival_map = OrderedDict()
        self._arrival_tasks = {}  # 收信序号 → 处理它的任务（弱引用），用来分清还没处理完和没记到
        self._arrival_seq = 0
        self._next = 0
        self._closed = False
        self.debug = DebugWindow()
        self.arrivals = deque(maxlen=160)

    def _bind_arrival_seq(self, event, seq: int) -> None:
        try:
            event._baifan_arrival_seq = seq
        except Exception:
            pass
        if callable(getattr(event, "set_extra", None)):
            try:
                event.set_extra("_baifan_arrival_seq", seq)
            except Exception:
                pass
        try:
            self._arrival_events[event] = seq
        except TypeError:
            pass

    def _get_arrival_seq(self, event) -> int | None:
        seq = getattr(event, "_baifan_arrival_seq", None)
        if type(seq) is int:
            return seq
        if callable(getattr(event, "get_extra", None)):
            try:
                seq = event.get_extra("_baifan_arrival_seq")
                if type(seq) is int:
                    return seq
            except Exception:
                pass
        try:
            seq = self._arrival_events.get(event)
            if type(seq) is int:
                return seq
        except TypeError:
            pass
        return None

    def arrival(self, event, outcome, detail="", rule_source="", rule_until="", why=None):
        if event is None or self._closed:
            return
        # 消息入口运行在宿主为这条消息开的流水线任务里，它从收到一直活到发完。
        task = _current_task()
        if task is not None:
            try:
                self._pipelines[event] = ref(task)
            except TypeError:
                pass
        gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
        if uid and not self._closed:
            self._arrival_seq += 1
            seq = self._arrival_seq
            self._bind_arrival_seq(event, seq)
            to_bot = bool(getattr(event, "is_at_or_wake_command", False))
            row = dict(
                ts=time.time(),
                sid=("g:" + gid if gid else "p:" + uid)[:98],
                uid=uid[:96],
                kind="in",
                reason="群聊" if gid else "私聊",
                outcome=outcome,
                detail=str(detail or "")[:120],
                to_bot=to_bot,
                rule_source=str(rule_source or "")[:80],
                rule_until=str(rule_until or "")[:40],
                name=redact(event.get_sender_name()).strip()[:48] or uid[:48],
            )
            self._explain(event, row, why)
            self.arrivals.appendleft(row)
            self._arrival_map[seq] = row
            self._arrival_tasks[seq] = ref(task) if task is not None else None
            while len(self._arrival_map) > 160:
                self._arrival_tasks.pop(self._arrival_map.popitem(last=False)[0], None)

    @staticmethod
    def _explain(event, row, why):
        """把当场记的原因收进收信记录。只收码、来源和数字。"""
        seen = (event.get_extra(causes.EXTRA) or {}).get("seen")
        row["called"] = row["sid"].startswith("p:") or row["to_bot"] or bool(seen and seen.get("called"))
        if (go := causes.refusal(why)) is not None:
            row["why"] = dict(go=go)

    def missed(self) -> list:
        """没进回复流程的收信，最近的在前。并进别的消息、命令和通知本来就不用单独回，不列。"""
        out = []
        for seq, row in reversed(self._arrival_map.items()):
            go = (row.get("why") or {}).get("go")
            if row.get("reply") or go is not None and go["code"] in causes.SILENT:
                continue
            if go is None:
                task = self._arrival_tasks.get(seq)
                task = task() if task is not None else None
                if task is not None and not task.done():
                    continue  # 还在处理
                go = dict(code="unknown")
            out.append(dict(id=f"in-{seq}", ts=row["ts"], sid=row["sid"], uid=row["uid"], name=row["name"],
                            scope="group" if row["sid"].startswith("g:") else "private", called=row["called"],
                            why=dict(go=dict(go))))
        return out

    def note_arrival(self, event, outcome, detail="", rule_source="", rule_until="", why=None):
        """补充记录本条消息被拦或跳过时的现场证据（不改聊天行为，仅用于诊断）。"""
        if event is None or self._closed:
            return
        uid = str(event.get_sender_id() or "")
        if not uid:
            return
        seq = self._get_arrival_seq(event)
        if seq is not None:
            row = self._arrival_map.get(seq)
            if row is not None:
                row["outcome"] = outcome
                if detail:
                    row["detail"] = str(detail)[:120]
                if rule_source:
                    row["rule_source"] = str(rule_source)[:80]
                if rule_until:
                    row["rule_until"] = str(rule_until)[:40]
                self._explain(event, row, why)
                return
        self.arrival(event, outcome, detail=detail, rule_source=rule_source, rule_until=rule_until, why=why)

    def _detach(self, record):
        self.debug.items.pop(record["row"]["id"], None)
        event = record["event"]()
        if event is not None:
            self._events.pop(event, None)
        owner = record["owner"]()
        if owner is not None:
            owner.remove_done_callback(record["done"])

    def close(self):
        self._closed = True
        self.debug.stop()
        self.arrivals.clear()
        self._arrival_map.clear()
        self._arrival_tasks.clear()
        self._arrival_events.clear()
        for record in self._rows.values():
            self._detach(record)
        self._rows.clear()

    def request(self, event, req):
        sample = event.get_extra("bf_sample")
        owner = _current_task()
        if self._closed or not isinstance(sample, dict) or owner is None:
            return
        # AstrBot 4.30.4 的请求钩子运行在独立的轮次任务里，它在消息发出之前就结束了。
        # 认得出流水线任务时由它的结束来结算，这时发送结果已经确定。
        home = self._pipelines.get(event)
        home = home() if home is not None else None
        moved = home is not None and not home.done()
        if moved:
            owner = home
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        official = getattr(event, "get_platform_name", lambda: "")() in OFFICIAL
        if not valid_chat_id(uid, official) or (gid and not valid_chat_id(gid, official)):
            return
        ids = event.get_extra("baifan_msg_ids") or ()
        count = len(ids)
        memories, truncated, cards, groups, styles = _memories(event, req, sample, gid)
        started = _number(event.get_extra("bf_start"))
        previous = self._rows.pop(self._events.get(event), None)
        if previous is not None:
            self._detach(previous)
        if len(self._rows) >= 100:
            self._detach(self._rows.popitem(last=False)[1])
        self._next += 1
        key = self._next
        row = dict(
            id=self._next, ts=time.time(), scope="group" if gid else "private",
            sid="g:" + gid if gid else "p:" + uid, uid=uid,
            name=redact(event.get_sender_name()).strip()[:48] or uid, reason=_reason(event, gid, count),
            model="", outcome="处理中", elapsed=None, model_time=None,
            prepare_time=_number(sample.get("pre")) if started is not None else None, post_time=None,
            memories=memories, memories_truncated=truncated, styles=styles,
            usage=None, cache=None, prefix=_prefix(event), calls=0, models=[],
            history=_number(sample.get("history")), dynamic=_number(sample.get("dynamic")),
            system=_number(sample.get("system")), merged=count, cards=cards, groups=groups, bot_id=None,
        )
        row["budget"] = _budget(event.get_extra("bf_budget"))
        row["thinking"] = None
        row["search"] = _search(event.get_extra("bf_search"))
        # 不保存来源例句和词义，只在原请求编号验证成功后接收有限的触发原因。
        if event.get_extra("bf_careful") is True:
            row["careful"] = True
        triggered = event.get_extra("bf_group_sayings")
        if gid and memories and isinstance(triggered, tuple):
            valid = {r["id"] for r in memories if r["kind"] in ("style", "group")}
            row["learning"] = [
                dict(id=r[0], reason=r[1]) for r in triggered[:8]
                if isinstance(r, tuple) and len(r) == 2 and type(r[0]) is int and r[0] in valid
                and isinstance(r[1], str) and r[1] in REASONS
            ]
        # 合并进这一轮的消息在 messages 表里的编号。只存编号，原话要用时再去库里取。
        row["msg_ids"] = [i for i in ids if type(i) is int and i > 0][:32]
        try:
            row["why"] = causes.collect(event, gid)
        except Exception:
            row["why"] = None
        if isinstance(carried := event.get_extra("bf_carry_note"), dict):
            # 群聊记录往后追加：历史里已有几句、这轮新存几句。只有数字和原因码。
            row["carry"] = dict({k: _count(carried.get(k)) for k in ("shown", "new")}, code=str(carried.get("code"))[:12])
        if (arrival := self._arrival_map.get(self._get_arrival_seq(event))) is not None:
            arrival["reply"] = key
        start = started or _number(sample.get("start")) or time.monotonic()

        def done(task):
            record = self._rows.get(key)
            if record is None or record["row"] is not row or row["elapsed"] is not None:
                return
            # 没认出流水线任务时退回轮次任务。它结束时回复可能还在等发送，
            # 这时不结算，交给发送后钩子或装饰钩子换上的流水线任务。
            if record["owner"]() is task and (record["moved"] or task.cancelled() or not self._waiting(record)):
                self._finish(record, task.cancelled())

        self._events[event] = key
        turn = event.get_extra(ROUND)
        billing = turn.setdefault("billing", {}) if turn else None
        media_stats = turn.setdefault("media_stats", {}) if isinstance(turn, dict) else None
        trail = causes.trail(turn) if isinstance(turn, dict) else None
        self._rows[key] = dict(billing=billing, media_stats=media_stats, trail=trail, row=row, start=start,
                               event=ref(event), owner=ref(owner), done=done,
                               delivery=None, prefix=0, watched=False, error=False, responses=[], moved=moved,
                               sample_start=_number(sample.get("start")))
        owner.add_done_callback(done)
        self.debug.capture(row, event, req)

    def _find(self, event):
        record = self._rows.get(self._events.get(event))
        sample = event.get_extra("bf_sample")
        if (record and record["event"]() is event and isinstance(sample, dict)
                and sample.get("start") == record["sample_start"]):
            return record
        return None

    def response(self, event, resp):
        record = self._find(event)
        if not record or record["row"]["elapsed"] is not None or getattr(resp, "is_chunk", False):
            return
        sample = event.get_extra("bf_sample")
        if any(previous() is resp for previous in record["responses"]):
            return
        try:
            record["responses"] = record["responses"][-15:] + [ref(resp)]
        except TypeError:
            pass  # 不能弱引用的响应也绝不保留原对象。
        row = record["row"]
        stats = parse_usage(resp)
        row["model"] = stats["model"]
        row["provider"] = safe_id(event.get_extra("baifan_actual_provider") or getattr(resp, "provider_id", ""))
        if row["model"] and row["model"] not in row["models"] and len(row["models"]) < 8:
            row["models"].append(row["model"])
        _add_usage(row, stats)
        row["calls"] += 1
        row["model_time"] = _number(sample.get("model"))
        row["budget"] = _budget(event.get_extra("bf_budget")) or row.get("budget")
        row["request_check"] = _request_check(event.get_extra("bf_request_check"))
        row["thinking"] = _thinking(event.get_extra("bf_thinking"))
        row["search"] = _search(event.get_extra("bf_search")) or row.get("search")
        causes.looked(event, row)
        record["error"] = getattr(resp, "role", "") == "err"
        if event.get_extra("baifan_pass"):
            row["outcome"] = "选择不回"
        self.decorated(event)
        self.debug.response(row, resp)

    def receipt(self, event):
        record = self._find(event)
        if record and record["row"]["elapsed"] is None:
            self.debug.receipt(record["row"], event.get_extra("baifan_delivery"))

    @staticmethod
    def _waiting(record):
        """模型已回话、还没走到发送前的装饰钩子：这条回复仍在等流水线去发。

        Brain 结清发送结果时会摘掉事件上的凭据；装饰钩子在本任务里跑过（watched）说明结束的就是流水线任务。"""
        event = record["event"]()
        delivery = record["delivery"] and record["delivery"]()
        return (not record["watched"] and event is not None and delivery is not None
                and event.get_extra("baifan_delivery") is delivery)

    def decorated(self, event):
        record = self._find(event)
        if (record and record["row"]["outcome"] in ("未确认发送", "已取消", "无消息正文")
                and event.get_extra(EXTRA_FAULT)):
            record["row"]["outcome"] = "模型报错"  # 轮次先结了、报错随后才交过来
        delivery = event.get_extra("baifan_delivery")
        if record and delivery is not None:
            record["delivery"] = ref(delivery)
            if getattr(delivery, "observer", None) is not None:
                record["watched"] = True
                record["prefix"] = delivery.successes
        # 入口没登记过流水线任务时的后备：装饰钩子同样运行在流水线任务里，改由它的结束来兜底，
        # 没走到发送后钩子（整段发送失败、被取消）时也能在发送凭据仍可读时结算。
        task = _current_task()
        if (record and not record["moved"] and record["row"]["elapsed"] is None
                and task is not None and record["owner"]() is not task):
            owner = record["owner"]()
            if owner is not None:
                owner.remove_done_callback(record["done"])
            record["owner"], record["moved"] = ref(task), True
            task.add_done_callback(record["done"])

    def counted(self, event):
        """发送收尾会摘掉凭据，在那之前数一下：QQ 收了几段、退了几段。"""
        record, delivery = self._find(event), event.get_extra("baifan_delivery")
        if record and delivery is not None:
            record["sent"] = dict(ok=delivery.successes, bad=delivery.failures)

    def sent(self, event):
        record = self._find(event)
        # 发送后钩子是最直接的证据。此前按“未见发送”暂记的结果以它为准。
        if record and (record["row"]["elapsed"] is None or record["row"]["outcome"] in ("未确认发送", "已取消")):
            self._finish(record, False)

    def _finish(self, record, cancelled):
        event = record["event"]()
        delivery = record["delivery"] and record["delivery"]()
        row = record["row"]
        row["elapsed"] = round(max(0.0, time.monotonic() - record["start"]), 3)
        status = getattr(delivery, "outcome", "")
        if row.get("why"):
            counts = record.get("sent") or (delivery and dict(ok=delivery.successes, bad=delivery.failures))
            row["why"]["sent"] = counts or None
        sample = event.get_extra("bf_sample") if event is not None else None
        if isinstance(sample, dict) and sample.get("start") == record["sample_start"]:
            row["post_time"] = _number(sample.get("post"))
            row["bot_id"] = _number(event.get_extra("baifan_bot_msg"))
            if event.get_extra("baifan_pass"):
                status = "选择不回"
            elif event.get_extra("baifan_private_done") in ("回了", "部分发送失败", "发送失败"):
                status = event.get_extra("baifan_private_done")
            elif (status == "回了" and event.get_extra("baifan_delivery") is delivery and
                  record["prefix"] > 0 and delivery.successes == record["prefix"]):
                # 本回调可能先于 Brain._watch_delivery 的任务结束回调。
                # 仅前段成功、框架没有投递末段，与白饭的中断判定一致。
                status = "部分发送失败"
            elif (not status and not record["watched"] and row["bot_id"] is None
                  and event.get_extra("bf_finished") and event.get_extra("baifan_llm_back")):
                status = "无消息正文"
        if row["outcome"] == "选择不回":
            status = "选择不回"
        elif record["error"] or event is not None and event.get_extra(EXTRA_FAULT):
            status = "模型报错"  # 宿主常把报错当普通文字交过来，那时已经换成人话或静默，不能说「可能已送达」
        elif cancelled and status in ("", "未确认发送"):
            status = "已取消"
        row["outcome"] = "已发送" if status == "回了" else (status or "未确认发送")

        if self.debug.sid:
            try:
                self.debug.receipt(row, delivery)  # 没有走到宿主发送后钩子时，只取仍可确认的部分。
            except Exception:
                pass

    async def recent(self, brain, data: dict) -> dict:
        # 取副本，让前端筛选，重载即清空。没有追踪的旧回复不反推。
        items = []
        for item in reversed(self._rows.values()):
            # 协程等待者可能先于任务结束回调恢复。只读已经完成的任务。
            owner = item["owner"]()
            if (owner and owner.done() and item["row"]["elapsed"] is None
                    and (item["moved"] or owner.cancelled() or not self._waiting(item))):
                self._finish(item, owner.cancelled())
            row = deepcopy(item["row"])
            if row.get("why") and isinstance(item.get("trail"), dict):
                row["why"].update(error=causes.error(item["trail"]), tools=_tokens(item["trail"].get("tools")))
                if row["why"]["route"]:
                    row["why"]["route"]["hops"] = deepcopy(item["trail"]["hops"])
            # 轮次统计在请求钩子后补齐。只拷贝数字，排除图片、地址和搜索词。
            media = item.get("media_stats")
            if isinstance(media, dict) and media:
                row["media_stats"] = {k: _tokens(media.get(k, 0)) for k in
                                      ("images", "searches", "aux_calls", "aux_input", "aux_unknown")}
            if item.get("billing"):
                row["billing"] = {k: _number(item["billing"].get(k)) for k in
                                  ("models", "searches", "failed", "unknown", "unreported", "cost", "latest")}
            items.append(row)
        result = {"items": items, "missed": self.missed()}
        if self.debug.active():
            result["debug"] = self.debug.status()
        return result
