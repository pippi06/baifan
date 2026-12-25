"""她自己的日子。

思路：生活要提前定好、存下来，不能在回复时现编——现编的每次都不一样，问两遍就穿帮。

- 每天调一次模型，生成当天 5~7 个时间段（在做什么、心情、一个小细节）。
- 素材来自一份固定的"小世界"（常去的地方、常出现的人）和几件没做完的事，
  所以同一家店、同一件事会反复出现，而不是天天新鲜事。
- 每一天都从前一天长出来：昨天怎么过的、她自己说过什么、群友跟她说过什么，都会喂进去。
- 过去的日子不丢也不无限涨：近几天留一句话概括，再早的压成"那一周"一句。

小世界、没做完的事、她说过的话、更早的概括，都存在记忆表里，主体是 SELF。
这个文件里的函数都是同步的纯逻辑，调模型和定时由 brain 负责。
"""

from __future__ import annotations

import json
import re
import time

from . import myself
from .util import bigrams, clip, parse_json_loose, relevance, similarity

SELF = "self"  # 记忆表里代表"她自己"的主体
CAT_WORLD = "world"  # 小世界：常去的地方、常出现的人
CAT_THREAD = "thread"  # 没做完的事
CAT_SAID = "said"  # 她自己说过的、群友跟她说过的关于她生活的话
CAT_PAST = "past"  # 更早的日子，一周压成一句
LABEL = {CAT_WORLD: "小世界", CAT_THREAD: "没做完的事", CAT_SAID: "说过的话", CAT_PAST: "更早"}

WORLD_KEEP = 14
DEFAULT_WORLD = ()  # 新装的留空：排第一天的日程时按人设定一份，之后锁住。填了就以填的为准
THREAD_KEEP = 4
IDEAS = "life_ideas"  # kv：排日程时顺带想的几件空闲小事，给自主活动用
PAST_KEEP = 10
SAID_KEEP = 40
SAID_TTL_DAYS = 10
WEEKDAYS = "一二三四五六日"

GEN_SYSTEM = "你在替一个角色安排她自己的一天。只输出 JSON，不要解释。"

GEN_RULES = """要求：
1. 这是她自己的日子，平淡、具体、前后连得上。上班、休息、睡觉的时间必须符合设定。
2. 从 00:00 排到 24:00，分 5 到 7 个时间段。每段写清：在做什么（doing，15 字内）、对外的短状态（status，2 到 6 个字，像"睡觉中""上班中""吃饭中""在家歇着"）、这段时间手头忙不忙（busy，true 是忙着不方便一直看手机，false 是闲着）、她自己是不是睡着（asleep，只有她本人在睡觉、午睡、补觉时是 true；睡前、醒来以后、别人在睡都是 false）、心情（mood，几个字）、一个具体的小细节（detail，一件小事、小意外或小乐子，25 字内）。睡觉的时间段 mood 和 detail 可以留空。可补充她自己的地点（place）和衣着（outfit），相邻时段连贯，不含聊天者信息、真实住址或隐私。
3. 昨天的日程只是当时的打算，她说出口的话才算真的发生过；两边对不上时以她说过的为准。今天要从昨天接着过：昨天睡得晚今天就困，昨天没做完的今天可以接着做；她说过要做的事、群友跟她约好的事，今天得有下文。
4. 常去的地方和熟人只从"小世界"里取。路人、只出现一次的客人可以有，但不要再冒出新的常去的地方和新的熟人。
5. 没做完的事每天最多往前推一小步，也可以好几天没动静；做完了就标 done。群友给过的建议她可以照着试，改写时把是谁提的留在内容里。
6. 不要大起大落：不写生病、事故、恋爱这类大事，不出现真实的地名和店名，不让群友出现在她的线下生活里。
7. threads、line、week 是她自己记的备忘：要写主语时写「我」，不要写「她」。
只输出 JSON：
{"slots":[{"start":"00:00","end":"08:00","doing":"……","status":"……","busy":false,"asleep":true,"mood":"……","detail":"……","place":"","outfit":""}],
 "line":"一句话概括这一天，30 字内",
 "threads":[{"id":编号,"text":"改写后的完整内容：什么事、现在到哪一步、谁提过什么"},{"id":编号,"done":true},{"new":"新的一件事"}],
%s "share":"今天要是有一件她会想主动跟群友说一声的小事（通常是没做完的事有了进展），写成「HH:MM 事情」；没有就留空"%s}"""


def minutes(hhmm: str) -> int:
    """"08:30" -> 510；写错返回 -1。24:00 算一天的结尾。"""
    m = re.fullmatch(r"\s*(\d{1,2})[:：](\d{1,2})\s*", str(hhmm or ""))
    if not m:
        return -1
    h, mi = int(m.group(1)), int(m.group(2))
    if h == 24 and mi == 0:
        return 1440
    if h > 23 or mi > 59:
        return -1
    return h * 60 + mi


# 带「睡」字却不是她在睡：睡前睡后、睡不着、还没睡、睡衣一类的东西、别人或猫在睡。先去掉这些再看剩下的
_NOT_SLEEP = re.compile(
    r"(?:临|入|午)?睡(?:觉|着)?(?:之|以)?前|(?<!没)(?:午?睡|补觉|午休)(?:了|完|过)*(?:一|个)?(?:午|懒|回笼)?觉?(?:醒|起来|起床|完|之?后|过后)"
    r"|睡不(?:着|好|踏实|安稳|下)|难以?入睡|入睡困难|睡(?:眠不足|眼|意|过头|迟)|瞌睡|睡(?:够|饱)了|(?:补觉|睡?回笼觉)失败|要不要睡|睡眠(?=质量|革命|播客|电台|类|书|的|问题|知识|研究|数据|论文|课|监测|记录|音乐|障碍|周期|科学)"
    r"|(?:研究|学习|讨论|改善|调整|关于|聊聊?)[^，,。、；;\s]{0,6}睡眠"
    r"|(?:没有?|不|不想|准备|打算|想|快要?|马上要?)(?:去|上床|躺下|早点|再|入)*睡(?:觉|着|了)*"
    r"|睡(?:衣|裤|裙|袍|袋|帽|枕|莲|姿|相|颜|美人)|睡(?:着|觉)的(?!时)"
    r"|(?:哄|催|劝)着?(?!自己)[^，,。、；;\s]{0,8}?睡(?:觉|着|下|了)*"
    r"|(?<![抱搂和跟陪与同被让带妹弟姐哥妈爸])(?<![抱搂带]着)(?:猫|狗|孩子|小孩|宝宝|客人|邻居|室友|舍友|同事|同学|朋友|闺蜜|老板|店长|家人|大家|别人|对方|妹妹?|弟弟?|姐姐?|哥哥?|妈妈?|爸爸?|奶奶|爷爷|外婆|外公)(?:(?!自己|她)[^，,。、；;\s挤压趴]){0,4}睡(?:觉|着|下|了)*"
    r"|睡到[^，,。、；;\s]{0,6}?(?:才|就)?起(?:来|床)?(?=[，,。、；;\s]|$)|昨晚[^，,。、；;\s]{0,6}睡[^，,。、；;\s]{0,4}"
    r"|午休(?:时间?|期间|间隙)?(?=[^，,。、；;\s时期间一中睡])"
)


# 活动写的就是睡觉。模型偶尔照抄格式里的真假值，跟这几个字对不上时以字为准
_PLAIN_SLEEP = re.compile(r"(?:正?在?(?:家|床上|宿舍|被窝)?里?)?(?:睡大?觉|睡懒觉|补觉|午睡|午休|睡着了?|熟睡|呼呼大睡|睡梦)(?:中|了)?")


def is_sleep(slot: dict) -> bool:
    """这一段她是不是在睡。所有地方都用这一个。排日程时写明了的（asleep）照它，

    以前排的、手改过活动的没有这一项，按文字认，拿不准时按醒着：错当成睡着会整段不理人。"""
    if isinstance(slot.get("asleep"), bool):
        return slot["asleep"]
    doing = myself.pets(str(slot.get("doing", "")))
    return bool(re.search(r"睡|补觉|午休", doing) and re.search(r"睡|补觉|午休", _NOT_SLEEP.sub("", doing)))


def clean_slots(raw, *, minimum=3) -> list[dict]:
    """模型给的时间段：去掉写坏的，按时间排好。完整日程默认至少 3 段，补空档时允许更少。"""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        start, end = minutes(item.get("start")), minutes(item.get("end"))
        doing = clip(str(item.get("doing", "") or "").strip(), 30)
        if start < 0 or end <= start or not doing:
            continue
        out.append({
            "start": f"{start // 60:02d}:{start % 60:02d}",
            "end": f"{end // 60:02d}:{end % 60:02d}",
            "doing": doing,
            "status": clip(str(item.get("status", "") or "").strip(), 8),
            "busy": item.get("busy") if isinstance(item.get("busy"), bool) else None,
            "mood": clip(str(item.get("mood", "") or "").strip(), 12),
            "detail": clip(str(item.get("detail", "") or "").strip(), 60),
        })  # fmt: skip
        for key, limit in (("place", 24), ("outfit", 36)):
            if isinstance(item.get(key), str) and item[key].strip():
                out[-1][key] = clip(item[key].strip(), limit)
        if isinstance(item.get("asleep"), bool):
            out[-1]["asleep"] = item["asleep"] or _PLAIN_SLEEP.fullmatch(doing) is not None
    out.sort(key=lambda s: minutes(s["start"]))
    return out if len(out) >= minimum else []


def parse_day(text: str, *, partial=False) -> dict | None:
    """解析模型输出。时间段不合格返回 None。"""
    data = parse_json_loose(text)
    if not isinstance(data, dict):
        return None
    slots = clean_slots(data.get("slots"), minimum=1 if partial else 3)
    if not slots:
        return None
    share = str(data.get("share", "") or "").strip()
    m = re.match(r"(\d{1,2}[:：]\d{1,2})\s*(.+)", share)
    share = f"{m.group(1).replace('：', ':')} {clip(m.group(2).strip(), 60)}" if m else ""
    if share and minutes(share.split(" ", 1)[0]) < 0:
        share = ""
    return {
        "slots": slots,
        "line": clip(str(data.get("line", "") or "").strip(), 60),
        "threads": data.get("threads") if isinstance(data.get("threads"), list) else [],
        "world": data.get("world") if isinstance(data.get("world"), list) else [],
        "idle": data.get("idle") if isinstance(data.get("idle"), list) else [],
        "share": share,
        "week": clip(str(data.get("week", "") or "").strip(), 80),
    }


def clean_ideas(raw) -> list[dict]:
    """空闲小事：太长、带联系方式或链接、写坏的都不要。"""
    out = []
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        steps = [x.strip() for x in item.get("steps") or () if isinstance(x, str) and x.strip()] if isinstance(
            item.get("steps"), list) else []
        size = item.get("minutes")
        if (not 2 <= len(title) <= 20 or not 1 <= len(steps) <= 3 or any(len(x) > 36 for x in steps)
                or any(re.search(r"[<>@\[\]`{}\x00-\x1f]|\d{5}|://|www\.", x) for x in (title, *steps))):
            continue
        out.append(dict(title=title, steps=steps, minutes=max(5, min(30, size)) if type(size) is int else 10))
    return out[:3]


def load_ideas(db, today: str) -> list[dict]:
    """今天的还没排好时先用昨天的，再早就不用了。"""
    try:
        saved = json.loads(db.kv_get(IDEAS, "") or "{}")
        return clean_ideas(saved["items"]) if 0 <= _days_between(saved["day"], today) <= 1 else []
    except (AttributeError, KeyError, TypeError, ValueError):
        return []


def split_slots(slots: list[dict], now_min: int) -> tuple[dict | None, list[dict]]:
    """此刻在哪一段、今天已经过完哪几段。时间段之间有空档时，算作还在上一段。"""
    current, passed = None, []
    for s in slots:
        a, b = minutes(s["start"]), minutes(s["end"])
        if a <= now_min < b:
            current = s
        elif b <= now_min:
            passed.append(s)
    if current is None and passed:
        current = passed.pop()
    return current, passed


def _appearance(slot: dict) -> str:
    return "".join(f"，{label}：{slot[key]}" for key, label in
                   (("place", "地点"), ("outfit", "衣着")) if slot.get(key))


def short_state(slot: dict) -> str:
    """此刻的短状态：只带活动、地点、衣着和忙闲，不带心情和细节。"""
    text = str(slot.get("status") or "").strip() or str(slot.get("doing") or "").strip()
    text += _appearance(slot)
    if is_sleep(slot):
        return text
    busy = slot.get("busy")
    if busy is True:
        text += "，手头忙"
    elif busy is False:
        text += "，闲着"
    return text


def slot_text(slot: dict, with_time: bool = True) -> str:
    text = slot["doing"] + _appearance(slot)
    if slot.get("mood"):
        text += f"，{slot['mood']}"
    if slot.get("detail"):
        text += f"。{slot['detail']}"
    return f"{slot['start']}-{slot['end']} {text}" if with_time else text


def load_slots(row) -> list[dict]:
    try:
        slots = json.loads(row["slots"]) if row is not None else []
        return slots if isinstance(slots, list) else []
    except Exception:
        return []


def self_rows(db, cat: str = "", limit: int = 80) -> list:
    """她自己的某一类东西。按类先筛再截：小世界不会被攒多了的"说过的话"挤掉。"""
    if not cat:
        return list(db.list_memories(SELF, ("public",), limit))
    rows = db.list_memories(SELF, ("public",), 2000)
    return [r for r in rows if r["cat"] == cat][:limit]


def _visible_said(db, viewer_sid: str = "") -> list:
    """私聊中提到的事只回到原私聊。公开日程和跨会话回复不能带出私聊摘录。

    旧版将她说过的话统一放在 self/public，不能只看 scope。整理后还要检查
    所有原始出处；有断链、不明出处或多个私聊来源时，不把内容带进提示词。
    """
    from .db import _parent_ids, origin_graph

    rows = self_rows(db, CAT_SAID)
    pending = {r["id"] for r in rows}
    checked = {}
    # 批量核对出处，断链、环和异常庞大的来源树均不放行。
    while pending and len(pending) + len(checked) <= 400:
        marks = ",".join("?" for _ in pending)
        sources = db._all(
            "SELECT m.id,m.subject,m.scope,m.cat,m.src,o.sid,o.from_ids,o.derived FROM memories m "
            "LEFT JOIN origins o ON m.id=o.mem_id WHERE m.subject=? AND m.cat=? "
            f"AND m.id IN ({marks})", (SELF, CAT_SAID, *pending))
        pending = set()
        for r in sources:
            private = [sid for sid in (r["src"], r["sid"]) if sid and sid.startswith("p:")]
            if any(sid != viewer_sid for sid in private):
                continue
            checked[r["id"]] = r
            pending.update(_parent_ids(r["from_ids"]) or [])
        pending.difference_update(checked)
    blocked, _ = origin_graph(checked.values())
    visible = [r for r in rows if r["id"] in checked and r["id"] not in blocked]
    if visible and db.has_forgotten():
        visible = _not_forgotten(db, visible, checked, viewer_sid)
    return visible


def _not_forgotten(db, rows, sources, viewer_sid: str) -> list:
    """有人 /忘记 过的事，她"说过的话"（"我答应过他……"）里也不再带出来。

    按出处找该看谁的遗忘名单：私聊出处看那个人的；群出处看这个群和群里留有遗忘记录的人的
    （跟群摘要同一个办法）；正在私聊的这个人的也看。字面门槛与 _visible_history 相同。"""
    cache, members, kept = {}, {}, []

    def keys(subject):
        if subject not in cache:
            cache[subject] = [k for k in (bigrams(t) for t in db.forgotten_texts(subject)) if k]
        return cache[subject]

    for r in rows:
        src = sources[r["id"]]
        subjects = {SELF}
        for sid in {str(src["src"] or ""), str(src["sid"] or ""),
                    viewer_sid if viewer_sid.startswith("p:") else ""}:
            if sid.startswith("p:"):
                subjects.add("u:" + sid[2:])
            elif sid.startswith("g:"):
                if sid not in members:
                    members[sid] = db.forgotten_members(sid)
                subjects |= {sid, *members[sid]}
        words = bigrams(r["content"])
        if not any(len(k & words) * 2 >= len(k) for s in subjects for k in keys(s)):
            kept.append(r)
    return kept


def sync_world(db, fixed: list[str]) -> bool:
    """后台填了小世界：以它为准。库里多出来的收起来，缺的补上。有改动返回 True。

    清空了：以前从后台填进来的那几行收起来，下次排日程按人设重新定；她自己定下的留着。"""
    want = [clip(str(x or "").strip(), 80) for x in fixed]
    want = [x for x in dict.fromkeys(want) if x]
    if not want:
        gone = [r["id"] for r in self_rows(db, CAT_WORLD, 200) if r["src"] == "config"]
        for i in gone:
            db.update_memory(i, archived=1)
        return bool(gone)
    have = {r["content"]: r for r in self_rows(db, CAT_WORLD, 200)}
    changed = False
    for content, row in have.items():
        if content not in want:
            db.update_memory(row["id"], archived=1)
            changed = True
    for content in want:
        if content not in have:
            db.add_memory(SELF, "public", CAT_WORLD, "fact", "long", content, src="config")
            changed = True
    return changed


# ----------------------------------------------------------------------
# 生成一天
# ----------------------------------------------------------------------


def pick_compress(db, today: str) -> list:
    """挑出该压成一句的旧日子：8 天前还没压过的，攒够 5 天才压，一次最多 7 天。"""
    rows = [r for r in db.life_recent(today, 40) if _days_between(r["day"], today) >= 8]
    if len(rows) < 5:
        return []
    return sorted(rows, key=lambda r: r["day"])[:7]


def _days_between(a: str, b: str) -> int:
    from datetime import date

    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except ValueError:
        return 0


def build_prompt(db, persona: str, today: str, weekday: int, chatter: list[str], ideas=False) -> tuple[str, dict]:
    """拼出"安排今天"的提示词。返回 (提示词, 上下文)，上下文里有这次允许改动的编号。"""
    world = self_rows(db, CAT_WORLD)
    threads = self_rows(db, CAT_THREAD)
    said = _visible_said(db)[:12]
    past = self_rows(db, CAT_PAST)[:4]
    recent = db.life_recent(today, 7)  # 新的在前
    recent = [r for r in recent if _days_between(r["day"], today) <= 7]
    compress = pick_compress(db, today)

    parts = ["这是一个角色的设定：", "<设定>", persona.strip() or "（没有设定，按一个普通上班族来）", "</设定>", ""]
    parts.append(f"请为她安排 {today}（周{WEEKDAYS[weekday]}）这一天。")
    parts.append("")
    parts.append("她的小世界（常去的地方、常出现的人）：")
    if world:
        parts += [f"- {r['content']}" for r in world]
    else:
        parts.append("（还没有。请先根据设定定下 4 到 6 个她常去的地方、身边常出现的人，写进 world，每条写成「名字：是什么地方、什么人」。）")
    parts.append("")
    parts.append("她手头没做完的事：")
    if threads:
        parts += [f"- [{r['id']}] {r['content']}" for r in threads]
    else:
        parts.append("（还没有。请给她起一两件能持续好几天的小事，写进 threads 的 new。）")
    if recent:
        yesterday = recent[0]
        parts += ["", f"最近一天（{yesterday['day']}）她是这么过的："]
        parts += [f"- {slot_text(s)}" for s in load_slots(yesterday)]
        if len(recent) > 1:
            parts += ["", "再往前几天："]
            parts += [f"- {r['day'][5:]}：{r['line']}" for r in recent[1:] if r["line"]]
    if past:
        parts += ["", "更早的日子："]
        parts += [f"- {r['content']}" for r in past]
    if said:
        parts += ["", "她这几天自己说过的、群友跟她说过的（要接上）："]
        parts += [f"- {r['content']}" for r in said]
    if chatter:
        parts += ["", "群里最近在聊（她的生活里偶尔可以沾一点边，但不要围着群转）："]
        parts += [f"- {c}" for c in chatter[:4]]
    extra = ""
    if compress:
        parts += ["", "另外，请把下面这几天压成一句话，写进 week："]
        parts += [f"- {r['day'][5:]}：{r['line']}" for r in compress]
        extra = ',\n "week":"把上面那几天压成一句话，40 字内"'
    # 小世界一旦有了就锁住：只有还空着的第一天，才让模型来定
    world_field = "" if world else ' "world":["她常去的地方、身边常出现的人，4 到 6 个"],\n'
    if ideas:
        parts += ["", "另外在 idle 里写三件她空闲时可能顺手做的小事，十来分钟能做完，一个人在当前地方就能做，"
                      "贴合她的身份、爱好和小世界。只写做什么，不写见谁、不写花钱，不要和正事重复。"]
        world_field += ' "idle":[{"title":"做什么，12 字内","steps":["第一步，20 字内","第二步"],"minutes":10}],\n'
    parts += ["", GEN_RULES % (world_field, extra)]
    ctx = {
        "thread_ids": {int(r["id"]) for r in threads},
        "compress": [r["day"] for r in compress],
        "world_open": not world,
        "ideas": ideas,
    }
    return "\n".join(parts), ctx


def apply_day(db, today: str, data: dict, ctx: dict) -> dict:
    """整份日程、记忆和压缩标记一并提交，失败时保留重排前的状态。"""
    with db.transaction():
        if "minute" in ctx:
            from . import agenda
            data = agenda.daily_merge(db, today, data, ctx["minute"])
            db._exec("DELETE FROM kv WHERE key=?", (agenda.PENDING + today,))
        return _apply_day(db, today, data, ctx)


def _apply_day(db, today: str, data: dict, ctx: dict) -> dict:
    stats = {"slots": len(data["slots"]), "thread": 0, "world": 0, "week": 0}
    db.life_put(today, json.dumps(data["slots"], ensure_ascii=False), data["line"], data["share"])

    allowed = set(ctx.get("thread_ids") or ())
    before = [r["content"] for r in self_rows(db, CAT_THREAD)]  # 改写之前的样子，查重时也要比
    for item in data["threads"][:6]:
        if not isinstance(item, dict):
            continue
        try:
            tid = int(item.get("id"))
        except (TypeError, ValueError):
            tid = -1
        if tid in allowed:
            if item.get("done"):
                db.update_memory(tid, archived=1)
            else:
                text = clip(str(item.get("text", "") or "").strip(), 100)
                if not text:
                    continue
                db.update_memory(tid, content=text)
            stats["thread"] += 1
        elif item.get("new"):
            text = clip(str(item["new"]).strip(), 100)
            open_now = self_rows(db, CAT_THREAD)
            same = _similar(text, open_now) or any(similarity(text, old) >= 0.55 for old in before)
            if text and len(open_now) < THREAD_KEEP and not same:
                db.add_memory(SELF, "public", CAT_THREAD, "fact", "long", text, src="life")
                stats["thread"] += 1

    for item in data["world"][:6] if ctx.get("world_open") else []:
        if isinstance(item, dict):  # 有的模型写成 {"name":"修车行","desc":"他上班的地方"}
            item = "：".join(str(v).strip() for v in item.values() if isinstance(v, str) and v.strip())
        text = clip(item.strip(), 50) if isinstance(item, str) else ""
        have = self_rows(db, CAT_WORLD)
        if text and len(have) < WORLD_KEEP and not _similar(text, have):
            db.add_memory(SELF, "public", CAT_WORLD, "fact", "long", text, src="life")
            stats["world"] += 1

    if ctx.get("ideas") and (items := clean_ideas(data.get("idle"))):
        db.kv_set(IDEAS, json.dumps({"day": today, "items": items}, ensure_ascii=False))

    days = ctx.get("compress") or []
    if days and data["week"]:
        label = f"{days[0][5:]} 到 {days[-1][5:]}：{data['week']}"
        db.add_memory(SELF, "public", CAT_PAST, "fact", "long", label, src="life")
        db.life_mark(days, "compressed")
        for old in self_rows(db, CAT_PAST)[PAST_KEEP:]:
            db.update_memory(old["id"], archived=1)
        stats["week"] = len(days)
    return stats


def _similar(text: str, rows, threshold: float = 0.55) -> bool:
    return any(similarity(text, r["content"]) >= threshold for r in rows)


# ----------------------------------------------------------------------
# 她说过的话写回去
# ----------------------------------------------------------------------


def add_said(
    db, text: str, src: str, now: float | None = None, msg_range: tuple[int, int] | None = None
) -> bool:
    """记下一句和她自己生活有关的话。和已有的太像就只更新那一条。

    msg_range 是这句出自的那批消息的编号范围，有就记进出处。"""
    text = clip(str(text or "").strip(), 60)
    if not text:
        return False
    now = now or time.time()
    expires = now + SAID_TTL_DAYS * 86400
    rows = self_rows(db, CAT_SAID)
    # 同一私聊内仍可去重。私聊与公开条目、不同私聊的相似文字不能互相覆盖。
    def same_scope(row):
        old = str(row["src"] or "")
        return old == src if old.startswith("p:") or src.startswith("p:") else True

    dup = next((r for r in rows if same_scope(r) and similarity(text, r["content"]) >= 0.6), None)
    if dup is not None:
        db.update_memory(dup["id"], content=text, expires=expires, archived=0)
        if msg_range:
            db.origin_set(int(dup["id"]), src, msg_range[0], msg_range[1])
        return False
    new_id = db.add_memory(SELF, "public", CAT_SAID, "fact", "short", text, expires=expires, src=src)
    if msg_range:
        db.origin_set(int(new_id), src, msg_range[0], msg_range[1])
    for old in self_rows(db, CAT_SAID)[SAID_KEEP:]:
        db.update_memory(old["id"], archived=1)
    return True


# ----------------------------------------------------------------------
# 回复时带上
# ----------------------------------------------------------------------


def reach_lines(db, today: str, now_min: int, day_start: float) -> list[str]:
    """主动找人时带给它的"你自己今天的实际情况"：此刻这一段、今天早些时候。不转述其他会话原话。

    不给的话它只有几个字的短状态，自己在哪、在干嘛全靠现编：跟这个人说在路上，跟那个人说在家。"""
    slots = load_slots(db.life_get(today))
    lines = []
    if slots:
        current, passed = split_slots(slots, now_min)
        if current is not None:
            lines.append(f"你这会儿（{current['start']}-{current['end']}）：{slot_text(current, False)}")
        awake = [s for s in passed if not is_sleep(s)][-2:]
        if awake:
            lines.append("今天早些时候：")
            lines += [f"- {slot_text(s)}" for s in awake]
    return lines


def now_lines(
    db, today: str, yesterday: str, now_min: int, day_start: float, query: str,
    thread_limit: int = 3, related_limit: int = 2, full: bool = True, probe=None,
    attached=None, viewer_sid: str = "",
) -> tuple[list[str], dict | None]:  # fmt: skip
    """回复时带给它的"你自己的日子"。只摆事实，不教它怎么用。返回 (几行文字, 此刻那一段)。

    full 是给多少：
    - False：没人问她。只给此刻的短状态（几个字 + 忙不忙）和跟这句话沾边的事，手里料太多它就总往自己身上拐；
    - "now"：问的是她这会儿（"在干嘛"）。只多给此刻这一段的细节；
    - True：问的是她今天、最近过得怎么样。今天的经过、昨天、手头没做完的事都给。"""
    brief = full == "now"
    row = db.life_get(today)
    slots = load_slots(row)
    if not slots:
        return [], None
    current, passed = split_slots(slots, now_min)
    lines = []
    if current is not None and full:
        lines.append(f"你这会儿（{current['start']}-{current['end']}）：{slot_text(current, False)}")
        lines.append("日程是早上排的打算：这一段可能才刚开始，里面的小事不一定已经发生。")
    elif current is not None:
        # 没人问到她时只给短状态：够她在哪个群都不说反（睡着还是上班），又没有细节可往外讲
        lines.append(f"你这会儿：{short_state(current)}")
    awake = [s for s in passed if not is_sleep(s)][-3:] if full and not brief else []
    if awake:
        lines.append("今天早些时候：")
        lines += [f"- {slot_text(s)}" for s in awake]
    prev = db.life_get(yesterday) if full and not brief else None
    if prev is not None and prev["line"]:
        lines.append(f"昨天：{prev['line']}")

    said = _visible_said(db, viewer_sid)
    said_today = [r for r in said if r["updated"] >= day_start][:4]
    if not full or brief:  # 精简时只带和这句话沾边的那几条：够她别说反，又不会每轮把同一件事摆在眼前
        q_said = bigrams(query)
        said_today = [r for r in said_today if relevance(q_said, r["content"]) > 0]
    if said_today:
        lines.append("今天你还说过、别人跟你说过：")
        lines += [f"- {r['content']}" for r in said_today]
        if attached is not None:
            attached.append(("life", said_today))
    threads = self_rows(db, CAT_THREAD)[: max(thread_limit, 0)] if full and not brief else []
    if threads:
        lines.append("你手头没做完的事：")
        lines += [f"- {r['content']}" for r in threads]
        if attached is not None:
            attached.append(("life", threads))

    if related_limit > 0:
        shown = {r["id"] for r in said_today} | {r["id"] for r in threads}
        q = bigrams(query)
        visible_said = {r["id"] for r in said}
        pool = [r for r in self_rows(db) if r["id"] not in shown
                and (r["cat"] != CAT_SAID or r["id"] in visible_said)]
        # 沾边：字面对上，或者（配了嵌入模型时）意思够像——"你家主子呢"对得上年糕
        sims = probe.sims(db, pool) if probe is not None else {}

        def score(r) -> float:
            sim = sims.get(int(r["id"]), 0.0)
            return relevance(q, r["content"]) + (sim * 4 if probe is not None and probe.hit(sim) else 0)

        ranked = sorted(((score(r), r) for r in pool), key=lambda x: -x[0])
        related = [r for sc, r in ranked if sc > 0][:related_limit]
        if related:
            lines.append("沾边的你自己的事：")
            lines += [f"- {r['content']}" for r in related]
            if attached is not None:
                attached.append(("life", related))
    return lines, current


def visible_self(db, viewer_sid: str = "", limit: int = 300):
    """向量检索、诊断与日程遵循相同的来源规则。"""
    allowed = {r["id"] for r in _visible_said(db, viewer_sid)}
    return [r for r in self_rows(db, limit=limit) if r["cat"] != CAT_SAID or r["id"] in allowed]


def overview(db, today: str) -> str:
    """给主人看的：她的小世界、没做完的事、最近几天。"""
    parts = []
    for cat in (CAT_WORLD, CAT_THREAD, CAT_SAID, CAT_PAST):
        rows = (_visible_said(db) if cat == CAT_SAID else self_rows(db, cat))[: 40 if cat == CAT_WORLD else 12]
        if rows:
            parts.append(f"【{LABEL[cat]}】")
            parts += [f"· {r['content']}" for r in rows]
    recent = db.life_recent(today, 6)
    if recent:
        parts.append("【最近几天】")
        parts += [f"· {r['day'][5:]} {r['line']}" for r in recent if r["line"]]
    return "\n".join(parts)
