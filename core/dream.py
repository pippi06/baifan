"""做梦：每天夜里把一个人（或一个群、她自己）的记忆摊开来重看一遍。

平时的整理（memory.py）是聊到哪记到哪，只顺手改眼前相关的几条。时间长了同一件事会存好几种说法，
新旧说法互相矛盾，一句话里塞两件事，同一类近况记了很多遍又各自过期。做梦干四件事：

- 合并（merge）：说的是同一件事的几条并成一条
- 拆开（split）：一条里塞了两件不相干的事，拆成各自完整的句子
- 归纳（observe）：同一类事在不同日子反复出现，归成一条带时间的观察；连已经过期归档的近况也能拿来归纳
- 转长期（keep）/ 归档（drop）：其实长期不变的短期记忆转长期；被推翻的、没信息量的归档

防它改坏的几道：
- 只整理、不发挥。新写的句子里的字得大半来自原来那几条（grounded），对不上的整条不执行
- 不评价人。规则里写明不写"他是个……的人"；归纳只写发生过什么、多久一次、怎么变的
- 什么都不真删：被合并、被归纳、被 drop 的原记忆只归档，出处（origins 表）里记着新的那条是从哪几条来的
- 玩笑和认真的不混，私下说的和公开的不混；一次最多动 max_ops 条，drop 另有上限
- 归纳不叠归纳：以前归纳过的可以带着新事重写，但不能两条归纳再归纳成更笼统的一条
- 他明确让记的（/记住、/改记忆）一律不动
- 没执行的每一条都记下原因（stats["skips"]），只在当前调用中保留，日志与历史报告不保存模型原话
- 每一处改动是一个事务：核对、写新记忆、记出处、归档旧记忆，要么全成要么全不成

grounded 只是挡"凭空发挥"的粗筛：按字面算，分不出"喜欢"和"不喜欢"。所以另有一道 negation_ok：
新句子里用到的否定字（不、没、别、未、非），原文里也得有同一个字，凭空多出来就不执行。
只比"有没有这个字"，不比它后面跟的是什么——原文"没时间"写成"没空"是正常的改写，不该拦。
代价是原文别处有个"不"时，新句子里把另一件事改反了也拦不住。它和 grounded 一样只是粗筛。
反过来（原文有否定、新句子没了）不查：新旧矛盾时以新的为准，否定被去掉可能是对的。

等模型的这会儿，记忆可能被别处改了（平时整理刚好更新了同一条）。gather 时记下每条的样子，
apply 时逐条核对，变过的不动（"来源已变化"），免得拿旧内容做的决定盖掉新内容。
"""

from __future__ import annotations

import math
import re
import time

from . import life as life_mod
from .memory import CAT_EVENT, CAT_LABEL, CAT_PROFILE, CAT_RELATION, CAT_STYLE, CAT_MEME
from .util import bigrams, clip, day_str, negation_spots, parse_json_loose

DREAM_SYSTEM = "你是一个细心的记忆整理员，只输出 JSON，不输出任何多余的话。"
SRC = "dream"  # 做梦写出来的记忆，src 记这个
ARCHIVE_LOOKBACK_DAYS = 120  # 归纳时往回看多久以内过期的近况
ARCHIVE_SHOW = 30  # 最多给它看多少条过期的近况
ACTIVE_SHOW = 70  # 最多给它看多少条有效的记忆
GROUND = 0.34  # 新句子的字对里至少这么大比例得在原来那几条里出现过
SELF_LABEL = {
    life_mod.CAT_SAID: "说过的话",
    life_mod.CAT_WORLD: "小世界",
    life_mod.CAT_THREAD: "没做完的事",
    life_mod.CAT_PAST: "更早的日子",
}

# 规则放在最前面且固定不变，后面才是每次不同的内容，这样做梦的调用也能吃到缓存
RULES = """你要重新整理一份记忆。这些记忆是平时从聊天里一条条零散记下来的，时间长了会有重复的、互相矛盾的、一句话塞了两件事的、同一类事记了很多遍的。只输出 JSON，格式：
{"ops":[
 {"op":"merge","ids":[编号,编号],"text":"合并后的一句"},
 {"op":"split","id":编号,"texts":["一句","另一句"]},
 {"op":"observe","ids":[编号,编号,编号],"text":"带时间的归纳"},
 {"op":"keep","id":编号},
 {"op":"drop","id":编号,"why":"一句话原因"}
]}

规则：
1. merge：几条说的是同一件事、只是说法不同，合成一条。信息取并集，互相冲突的地方以日期新的为准。
2. split：一条里塞了两件不相干的事（比如「在花店上班，今年30岁」），拆成各自完整的句子。
3. observe：同一类事在不同的日子反复出现（至少 3 条，而且不是同一天的），归纳成一条带时间的观察，写清从什么时候起、多久一次、怎么变的，比如「从9月起常抱怨加班，11月说想换工作」。重要的转折点（辞职了、搬家了、分手了）不要放进 ids，让它单独留着。标着〔归纳〕的是以前归纳出来的：有新的同类事时，把它的编号和新事的编号一起放进 ids，重写这条归纳；不要把两条〔归纳〕再归纳成更笼统的一条。
4. keep：标着〔短期〕但其实长期不变的（反复被提到的习惯、身份、固定的关系），改成长期。
5. drop：被更新的事实推翻了的旧记忆，或者已经没有任何信息量的废话。拿不准就不要 drop。
6. 只整理，不发挥：text 里只能出现原来那几条记忆里有的事实。不要推测，不要评价这个人的性格、心理、人品，不写「他是个……的人」。
7. 标着〔玩笑〕的和没标的不要合到一起；标着〔私下〕的和没标的不要合到一起。
8. 每条 text 不超过 40 个字（observe 不超过 60 个字），写成带主语的陈述句，主语照原来那几条的写法。
9. 「已经过期的近况」只能在 observe 的 ids 里引用，别的 op 不要动它们。
10. 标着〔他让记的〕的是本人明确要求记住的，原样留着，任何 op 都不要动它。
11. 没什么要整理的就给空数组，不要为了整理而整理。ops 最多 {max_ops} 条，一个编号只能出现在一个 op 里。
12. 这些记忆是用机器人自己的口吻记的：里面的「我」就是机器人自己，不是哪个群友。合并、拆分、归纳时照样写「我」；原来那几条里写着「机器人」的，新的 text 里也换成「我」。"""

SELF_RULES = """
补充：这次整理的是机器人自己「说过的话」，只能用 merge、split、drop，不要用 observe 和 keep。主语写「我」（原来写「她」的也换成「我」）。
「固定的小世界」没有编号，只供对照，不要动；某条「说过的话」只是把小世界里已经有的内容又说了一遍、没有新信息的，可以 drop。"""


def _date(row, tz_hours: int, today: str) -> str:
    day = str(row["day"] or "") or day_str(row["created"], tz_hours)
    return day[5:] if day[:4] == today[:4] else day


def _line(row, derived: set[int], tz_hours: int, today: str, pins: set[int] | None = None) -> str:
    label = CAT_LABEL.get(row["cat"]) or SELF_LABEL.get(row["cat"], row["cat"])
    tags = ""
    if pins and int(row["id"]) in pins:
        tags += "〔他让记的〕"
    if int(row["id"]) in derived:
        tags += "〔归纳〕"
    if row["tier"] == "short" and row["subject"] != life_mod.SELF:
        tags += "〔短期〕"
    if row["kind"] == "joke":
        tags += "〔玩笑〕"
    if row["scope"] == "private":
        tags += "〔私下〕"
    return f"#{row['id']} [{label}]{tags}（{_date(row, tz_hours, today)}）{row['content']}"


def gather(db, subject: str, tz_hours: int, now: float | None = None) -> dict:
    """把一个对象做梦要看的东西取出来。（同步，放线程里跑）

    返回 {"active": 有效的记忆, "archived": 可以拿来归纳的过期近况, "derived": 归纳出来的那些的编号,
    "pins": 他明确让记的那些的编号, "world": 她固定的小世界（只在整理她自己时有）}"""
    now = now or time.time()
    world: list = []
    if subject == life_mod.SELF:
        # 公开整理只取可公开的原始条目和衍生条目，私聊仍在各自会话里可用。
        active = life_mod._visible_said(db)[:ACTIVE_SHOW]
        world = life_mod.self_rows(db, life_mod.CAT_WORLD, 40)
        archived: list = []
    else:
        active = [
            r for r in db.list_memories(subject, ("public", "private"), ACTIVE_SHOW + (100 if subject.startswith("g:") else 20))
            if r["cat"] not in (CAT_STYLE, CAT_MEME)
        ][:ACTIVE_SHOW]  # fmt: skip
        # 已经被哪条有效记忆"吃"进去的过期近况不再拿出来，免得同一批事归纳两遍
        used = db.origin_closure([int(r["id"]) for r in active])
        archived = [
            r for r in db.archived_events(subject, now - ARCHIVE_LOOKBACK_DAYS * 86400, ARCHIVE_SHOW * 3)
            if int(r["id"]) not in used
        ][:ARCHIVE_SHOW]  # fmt: skip
    origins = db.origins_for([int(r["id"]) for r in active])
    derived = {i for i, o in origins.items() if o["derived"]}
    pins = db.pinned([int(r["id"]) for r in active])
    return {"active": active, "archived": archived, "derived": derived, "pins": pins, "world": world}


def build_prompt(subject: str, label: str, data: dict, today: str, tz_hours: int, max_ops: int) -> str:
    rules = RULES.replace("{max_ops}", str(max_ops))
    if subject == life_mod.SELF:
        rules += SELF_RULES
    parts = [rules, f"\n整理对象：{label}（今天是 {today}）"]
    if data["world"]:
        parts.append("固定的小世界：\n" + "\n".join(f"- {r['content']}" for r in data["world"]))
    parts.append(
        "现在有效的记忆：\n"
        + "\n".join(
            _line(r, data["derived"], tz_hours, today, data.get("pins"))
            for r in reversed(data["active"])
        )
    )
    if data["archived"]:
        parts.append(
            "已经过期的近况：\n"
            + "\n".join(_line(r, set(), tz_hours, today) for r in reversed(data["archived"]))
        )
    return "\n\n".join(parts)


def parse(text: str) -> list[dict] | None:
    """模型的输出 → ops。看不懂返回 None。"""
    data = parse_json_loose(text)
    if not isinstance(data, dict) or not isinstance(data.get("ops"), list):
        return None
    return [op for op in data["ops"] if isinstance(op, dict)]


def _ids(value) -> list[int]:
    out: list[int] = []
    for x in value if isinstance(value, (list, tuple)) else []:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if i not in out:
            out.append(i)
    return out


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def grounded(text: str, sources: list[str]) -> bool:
    """新写的这句是不是从原来那几条里来的：它的字对里有足够大的比例在原文里出现过。"""
    tb = bigrams(text)
    if not tb:
        return False
    pool: set[str] = set()
    for s in sources:
        pool |= bigrams(s)
    return len(tb & pool) / len(tb) >= GROUND


def _negations(text: str) -> set[str]:
    """这句话里真在否定什么的那几个字。"不过""特别""未来"这类词里的不算。"""
    return {text[i] for i in negation_spots(text)}


def negation_ok(text: str, sources: list[str]) -> bool:
    """新句子里用到的否定字，原文里是不是也有。凭空多出一个"不""没"，意思多半就反了。"""
    have: set[str] = set()
    for s in sources:
        have |= _negations(s)
    return _negations(text) <= have


def finish(db, subject: str, ops: list[dict], data: dict, **options) -> dict:
    """模型已返回。等模型时新来的留到下轮，做梦自身的写入不触发下一轮。"""
    seen = max(((float(r["updated"]), int(r["id"])) for r in data["active"]), default=(0.0, 0))
    # 这里只锁落库阶段。不能套外层事务，每个操作仍须能单独撤回。
    with db.serialized():
        latest = db.dream_latest(subject)
        stats = apply(db, subject, ops, data, **options)
        if latest > seen:
            # 挑选条件是 updated > dream_at。时间戳相同的新编号也要留到下轮。
            until = min(seen[0], math.nextafter(latest[0], 0.0))
        else:
            until = time.time()
        db.kv_set(f"dream_at:{subject}", str(until))
        return stats


def apply(
    db, subject: str, ops: list[dict], data: dict, *,
    today: str, tz_hours: int, ttl_days: float = 5, max_ops: int = 12, now: float | None = None,
) -> dict:  # fmt: skip
    """执行做梦的结果。返回 {"merge","split","observe","keep","drop","skipped": 各多少,
    "lines": 改了什么, "skips": 没执行的各是为什么}。

    （同步，放线程里跑。）每个 op 都重新核对一遍：编号得是这次给它看过的、现在还有效的、还没被别的 op 用过的。"""
    now = now or time.time()
    is_self = subject == life_mod.SELF
    shown_active = {int(r["id"]) for r in data["active"]}
    if is_self:
        shown_active.intersection_update(int(r["id"]) for r in life_mod._visible_said(db))
    shown_archived = {int(r["id"]) for r in data["archived"]}
    derived = set(data["derived"])
    pins = set(data.get("pins") or ())
    # 给模型看的时候每条记忆的样子。等模型的这会儿被别处改过的，执行前核对出来
    snap = {
        int(r["id"]): (float(r["updated"]), int(r["archived"]), str(r["content"]))
        for r in list(data["active"]) + list(data["archived"])
    }
    used: set[int] = set()
    stats = {
        "merge": 0, "split": 0, "observe": 0, "keep": 0, "drop": 0, "skipped": 0,
        "lines": [], "skips": [], "changes": [],
    }  # fmt: skip
    drop_cap = max(2, len(shown_active) // 4)
    names = {"merge": "合并", "split": "拆开", "observe": "归纳", "keep": "转长期", "drop": "归档"}

    def skip(op: dict, why: str) -> None:
        """这条没执行，记下是哪条、为什么。"""
        stats["skipped"] += 1
        kind_ = str(op.get("op", "") or "").strip().lower()
        ids_ = _ids(op.get("ids")) or ([_int(op.get("id"))] if op.get("id") is not None else [])
        text_ = str(op.get("text", "") or "") or "｜".join(
            str(t) for t in (op.get("texts") if isinstance(op.get("texts"), list) else [])
        )
        stats["skips"].append(
            f"{names.get(kind_, kind_ or '?')} {' '.join(f'#{i}' for i in ids_)}"
            + (f"「{clip(text_, 24)}」" if text_ else "")
            + f"：{why}"
        )

    def why_not(mem_id: int, allow_archived: bool = False) -> str:
        """这条现在为什么不能动；能动返回空字符串。"""
        if mem_id in used:
            return f"#{mem_id} 已经被前面的改动用过了"
        if mem_id in pins:
            return f"#{mem_id} 是他让记的，不动"
        if mem_id in shown_archived and not allow_archived:
            return f"#{mem_id} 是过期的近况，只能拿来归纳"
        if mem_id not in shown_active and mem_id not in shown_archived:
            return f"#{mem_id} 不是这次给它看的编号"
        row = db.get_memory(mem_id)
        if row is None or row["subject"] != subject:
            return f"#{mem_id} 已经不在了"
        if db.card_limited(mem_id):
            return f"#{mem_id} 使用范围已受限，跳过"
        if row["archived"] and mem_id in shown_active:
            return f"#{mem_id} 做梦这会儿被别处归档了"
        if (float(row["updated"]), int(row["archived"]), str(row["content"])) != snap.get(mem_id):
            return f"#{mem_id} 在等模型的这会儿被改过了（来源已变化），这次不动"
        if mem_id in db.pinned([mem_id]):
            return f"#{mem_id} 是他让记的，不动"
        return ""

    def bad_ids(ids_: list[int], allow_archived: bool = False) -> str:
        return next((w for w in (why_not(i, allow_archived) for i in ids_) if w), "")

    def span(rows) -> tuple[str, int, int]:
        """几条来源如果出自同一个会话，新的那条也记上那段聊天的范围。"""
        got = db.origins_for([int(r["id"]) for r in rows])
        sids = {o["sid"] for o in got.values() if o["sid"]}
        if len(sids) != 1 or len(got) != len(rows):
            return "", 0, 0
        return (
            sids.pop(),
            min(o["msg_from"] for o in got.values()),
            max(o["msg_to"] for o in got.values()),
        )

    def expiry(tier: str, rows) -> float:
        if is_self:
            return now + life_mod.SAID_TTL_DAYS * 86400
        if tier == "long":
            return 0.0
        return max([float(r["expires"] or 0) for r in rows] + [now + ttl_days * 86400])

    def retire(rows) -> None:
        for r in rows:
            used.add(int(r["id"]))
            if not r["archived"]:
                db.update_memory(int(r["id"]), archived=1)

    def one(op: dict) -> None:
        """执行一处改动。调用的地方把它包在一个事务里：核对、写新的、记出处、归档旧的，
        要么全成要么全不成——写到一半出错不会留下"新的旧的同时有效"的重复记忆。"""
        kind = str(op.get("op", "") or "").strip().lower()

        if kind in ("merge", "observe"):
            if kind == "observe" and is_self:
                skip(op, "⟨她⟩自己说过的话不做归纳")
                return
            ids = _ids(op.get("ids"))
            text = clip(str(op.get("text", "") or "").strip(), 60 if kind == "observe" else 40)
            need = 3 if kind == "observe" else 2
            if len(ids) < need or not text:
                skip(op, f"至少要 {need} 条、还要有新写的句子")
                return
            bad = bad_ids(ids, allow_archived=kind == "observe")
            if bad:
                skip(op, bad)
                return
            rows = [db.get_memory(i) for i in ids]
            texts_src = [r["content"] for r in rows]
            if len({r["scope"] for r in rows}) != 1:
                skip(op, "私下说的和公开的不能合到一起")
                return
            if len({r["kind"] for r in rows}) != 1:
                skip(op, "玩笑和认真的不能合到一起")
                return
            if not grounded(text, texts_src):
                skip(op, "新写的句子和原来那几条对不上，像是自己发挥的")
                return
            if not negation_ok(text, texts_src):
                skip(op, "新句子里多了原文没有的否定")
                return
            old_derived = [r for r in rows if int(r["id"]) in derived]
            if kind == "observe":
                days = {str(r["day"] or "") or day_str(r["created"], tz_hours) for r in rows}
                # 两条归纳不再往上归纳；都是同一天的事不算"反复出现"
                # （带着一条旧归纳重写时不查日子：旧归纳本身就是跨了日子的）
                if len(old_derived) > 1:
                    skip(op, "两条归纳不再往上归纳")
                    return
                if not old_derived and len(days) < 2:
                    skip(op, "都是同一天的事，不算反复出现")
                    return
                cats = {r["cat"] for r in rows}
                if subject.startswith("g:"):
                    cat = CAT_EVENT
                else:
                    cat = CAT_RELATION if cats == {CAT_RELATION} else CAT_PROFILE
                tier, day = "long", ""
            else:
                cat = rows[0]["cat"]
                tier = "long" if any(r["tier"] == "long" for r in rows) else "short"
                day = max(str(r["day"] or "") for r in rows) if cat == CAT_EVENT else ""
            if is_self:
                tier = "short"
            new_id = db.add_memory(
                subject, rows[0]["scope"], cat, rows[0]["kind"], tier, text,
                day=day, expires=expiry(tier, rows), src=SRC,
            )  # fmt: skip
            sid, a, b = span(rows)
            db.origin_set(
                new_id, sid, a, b, from_ids=ids,
                derived=1 if kind == "observe" or old_derived else 0,
            )  # fmt: skip
            retire(rows)
            stats["changes"].append({"op": kind, "ids": [new_id]})
            stats[kind] += 1
            verb = "归纳" if kind == "observe" else "合并"
            stats["lines"].append(f"{verb} {' '.join(f'#{i}' for i in ids)} → #{new_id}：{text}")
            return

        if kind == "split":
            mem_id = _int(op.get("id"))
            texts = [
                clip(str(t or "").strip(), 40)
                for t in (op.get("texts") if isinstance(op.get("texts"), list) else [])
            ]
            texts = [t for t in texts if t][:3]
            bad = why_not(mem_id)
            if bad or len(texts) < 2:
                skip(op, bad or "要拆成至少两句")
                return
            row = db.get_memory(mem_id)
            if not all(grounded(t, [row["content"]]) for t in texts):
                skip(op, "拆出来的句子和原来那条对不上，像是自己发挥的")
                return
            if not all(negation_ok(t, [row["content"]]) for t in texts):
                skip(op, "拆出来的句子里多了原文没有的否定")
                return
            sid, a, b = span([row])
            new_ids = []
            for t in texts:
                new_id = db.add_memory(
                    subject, row["scope"], row["cat"], row["kind"], row["tier"], t,
                    day=str(row["day"] or ""), expires=expiry(row["tier"], [row]), src=SRC,
                )  # fmt: skip
                db.origin_set(
                    new_id, sid, a, b, from_ids=[int(row["id"])],
                    derived=1 if int(row["id"]) in derived else 0,
                )  # fmt: skip
                new_ids.append(new_id)
            retire([row])
            stats["changes"].append({"op": kind, "ids": new_ids})
            stats["split"] += 1
            stats["lines"].append(
                f"拆开 #{row['id']} → {' '.join(f'#{i}' for i in new_ids)}：{'｜'.join(texts)}"
            )
            return

        if kind == "keep":
            mem_id = _int(op.get("id"))
            bad = "⟨她⟩自己说过的话不转长期" if is_self else why_not(mem_id)
            row = None if bad else db.get_memory(mem_id)
            if row is not None and row["tier"] != "short":
                bad = f"#{mem_id} 本来就是长期的"
            if bad:
                skip(op, bad)
                return
            db.update_memory(int(row["id"]), tier="long", expires=0.0)
            used.add(int(row["id"]))
            stats["changes"].append({"op": kind, "ids": [mem_id]})
            stats["keep"] += 1
            stats["lines"].append(f"转长期 #{row['id']}：{clip(row['content'], 30)}")
            return

        if kind == "drop":
            mem_id = _int(op.get("id"))
            bad = why_not(mem_id)
            if not bad and stats["drop"] >= drop_cap:
                bad = f"一次最多归档 {drop_cap} 条，超了"
            if bad:
                skip(op, bad)
                return
            row = db.get_memory(mem_id)
            retire([row])
            stats["changes"].append({"op": kind, "ids": [mem_id]})
            stats["drop"] += 1
            why = clip(str(op.get("why", "") or "").strip(), 24)
            stats["lines"].append(
                f"归档 #{row['id']}：{clip(row['content'], 30)}" + (f"（{why}）" if why else "")
            )
            return

        skip(op, "不认识的操作")

    for op in ops[:max_ops]:
        mark = (len(stats["lines"]), len(stats["skips"]), {k: stats[k] for k in names}, stats["skipped"])
        try:
            with db.transaction():
                one(op)
        except Exception as e:
            # 库里的改动事务已经撤回了；这一处在统计里记的也撤回，改记成没执行
            del stats["lines"][mark[0] :]
            del stats["changes"][mark[0] :]
            del stats["skips"][mark[1] :]
            stats.update(mark[2])
            stats["skipped"] = mark[3]
            used.difference_update(_ids(op.get("ids")) + [_int(op.get("id"))])
            skip(op, f"写库出错，已撤回（{clip(str(e), 30)}）")

    if len(ops) > max_ops:
        stats["skipped"] += len(ops) - max_ops
        stats["skips"].append(f"后面还有 {len(ops) - max_ops} 条：一次最多改 {max_ops} 处，没轮到")
    return stats


CHANGE_NAMES = {"merge": "合并", "split": "拆开", "observe": "归纳", "keep": "转长期", "drop": "归档"}


def compact_report(report: dict) -> dict:
    """白名单重建报告，不复制旧报告里的原话、模型理由和姓名。旧格式只留计数。"""
    if not isinstance(report, dict) or not isinstance(report.get("items"), list):
        raise ValueError("梦境报告格式不正确")

    def count(value) -> int:
        return value if type(value) is int and value >= 0 else 0

    ts = report.get("ts")
    clean = {
        "version": 2, "ts": ts if type(ts) in (float, int) and 0 <= ts < 253402000000 else 0,
        "items": [], "failed": count(report.get("failed")),
        "budget": report.get("budget") is True,
    }
    for item in report["items"]:
        if not isinstance(item, dict):
            continue
        counts = item.get("counts")
        counts = counts if isinstance(counts, dict) else {}
        out = {
            "n": count(item.get("n")), "skipped": count(item.get("skipped")),
            "counts": {k: count(counts.get(k)) for k in CHANGE_NAMES},
        }
        subject = str(item.get("subject", ""))
        if report.get("version") == 2 and re.fullmatch(r"self|[ug]:(?:[0-9]+|[a-zA-Z0-9]{32})", subject):
            out.update(subject=subject, changes=[])
            edits = item.get("changes")
            for edit in edits if isinstance(edits, list) else []:
                if not isinstance(edit, dict) or not isinstance(edit.get("ids"), list):
                    continue
                name = str(edit.get("op", ""))
                ids = [i for i in edit["ids"] if 0 < count(i) < 2**63]
                if name in CHANGE_NAMES and ids:
                    out["changes"].append({"op": name, "ids": ids[:3]})
        clean["items"].append(out)
    return clean


def changed(stats: dict) -> int:
    return sum(stats[k] for k in ("merge", "split", "observe", "keep", "drop"))
