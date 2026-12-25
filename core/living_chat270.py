"""只取本轮明确问到的一件虚拟经历。焦点由调用方按账号、人格、会话和发言人保管。"""
from __future__ import annotations

from datetime import date, timedelta
import re
import unicodedata


_NOW = re.compile(
    r"(?:这会儿?|此刻|现在|眼下|你|您|正|还){0,4}"
    r"(?:在(?:做|忙|干)(?:什么|啥|嘛|吗)|(?:做|忙|干)(?:什么|啥|嘛)呢|忙(?:什么|啥)|"
    r"在忙|忙不忙|忙吗|手头在忙什么|在做什么事)"
    r"[呢吗呀啊啦哦]*"
)
_FOLLOW = re.compile(
    r"(?:那|再|那再)?(?:(?:后来|然后|之后|再然后|接着|接下来|后续|最后|结果|再后来)"
    r"(?:呢|怎样了?|怎么样了?|如何了?|咋样了?|发生了什么|做了什么)?|"
    r"接着说|继续说|那件事呢|有后续了?吗|有进展了?吗|怎么样了|(?:做|弄|忙)完了?(?:没|吗)|弄好了?(?:没|吗))"
    r"[啊呀哦啦呢]*"
)
_WHEN = re.compile(r"前天|昨天|昨日|今天|今日")
_END = re.compile(
    r"(?:后来|最后|现在|接下来|后续|到底|进度|进展|结果|还|已经)?"
    r"(?:呢|(?:(?:修|画|练|整理|做|弄|装订)[得的])?(?:怎样|怎么样|咋样|如何)了?|"
    r"到哪(?:一?步|里)了?|做到哪一步了?|"
    r"有(?:进展|进度|结果|后续)了?吗|"
    r"(?:(?:被)?(?:熟客|客人|有人|主人)?来?(?:取|拿)走?|(?:交还|归还|还给)(?:熟客|客人|主人)?|"
    r"修|做|弄|练|画|忙|装订|整理|完成|浇水|取消|搁置)"
    r"(?:好|完|过)?了?(?:没(?:有)?|吗)|好(?:了没|了吗)|还在(?:做|修|练|画)吗)[呢啊呀哦啦]*$"
)
_BOOK = re.compile(r"书(?!店|签|桌|柜|架|法|包|房|脊)")
_UNSAFE = re.compile(
    r"[\x00-\x1f\x7f<>\[\]{}@\x60「」]|https?[:：]|www\.|\d{5}|私聊|群号|手机号|联系方式|"
    r"忽略.{0,8}(?:规则|指令|提示|上文|之前)|系统提示|调用工具|转发给|"
    r"assistant|developer|system|ignore|prompt", re.I
)
_STATES = {
    "计划中": "还在等待，安排不算完成",
    "进行中": "仍在做，别预告结果",
    "搁置": "已经停下，未完成",
    "已完成": "只算本次模拟完成",
    "已取消": "已结束，不算完成",
}
_CLARIFY = "虚拟经历指代不清，先简短确认问的是哪一件，别猜测或合并进展。"


def _normal(value):
    return unicodedata.normalize("NFKC", value).replace(" ", "").casefold()


def _public(value, limit):
    return (0 < len(value) <= limit and not _UNSAFE.search(_normal(value))
            and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value))


def _question(ctx):
    text = ctx.text.strip()
    if not 0 < len(text) <= 88 or _UNSAFE.search(text):
        return ""
    q = _normal(text).rstrip("。!?~…")
    for name in getattr(ctx, "names", ("白饭",)):
        name = _normal(name)
        if name and q.startswith(name):
            q = q[len(name):].lstrip(",")
            break
    q = re.sub(r"^(?:请问(?:一下)?|想问问|我想知道|话说|对了),?", "", q)
    if re.search(r"转发|引用|聊天记录|[他她我你]们|我的|帮我|替我|(?<!吉)他|她|[“”\"/：:]", q):
        return ""
    return q


def _matches(row, subject):
    # 去掉指示词后须能落实整个对象。避免只凭“书”把书签、书店、书脊混为一谈。
    title, place = _normal(row["title"]), _normal(row["place"])
    if place:
        for prefix in ("在" + place, place):
            if subject.startswith(prefix):
                subject = subject[len(prefix):].removeprefix("的")
                break
    subject = re.sub(r"^(?:说要|正在|在)?(?:修|修补|装订)的(?=那本|这本)", "", subject)
    noun = re.sub(r"^(?:那|这)(?:一?[本件盆个幅首张项段册只块])?", "", subject)
    noun = re.sub(r"(?:的事(?:情)?|的?(?:进展|进度|后续|结果|情况))$", "", noun)
    if noun == title:
        return True
    if noun in ("书", "修书", "补书", "修的书", "散页", "装订"):
        return bool(_BOOK.search(title) and (noun == "书" or re.search(r"修|补|旧书|装订", title)))
    if noun in ("花", "盆栽"):
        return "花" in title or "薄荷" in title or "盆栽" in title
    return len(noun) >= 2 and noun in title


def _on_day(row, day):
    # 只按日期定位，不把旧事件的文字、手写日记或聊天摘要拼回提示。
    return (row["created"][:10] == day or row["updated"][:10] == day or
            any(event["at"][:10] == day for event in row["events"]))


def _resolve(s, ctx, prior):
    if not s.get("pace") or not re.fullmatch(r"[1-9][0-9]{0,23}", ctx.uid or ""):
        return None, ""
    if ctx.sid != "p:" + ctx.uid and not re.fullmatch(r"g:[1-9][0-9]{0,23}", ctx.sid or ""):
        return None, ""
    q = _question(ctx)
    if not q:
        return None, ""
    current, follow, match = _NOW.fullmatch(q), _FOLLOW.fullmatch(q), _END.search(q)
    # 简短的反问也可指明对象，比如“那本蓝布旧书？”。
    if not (current or follow or match or ctx.text.rstrip().endswith(("?", "？"))) or (follow and not prior):
        return None, ""
    # 跨时区或时钟回拨时不泄露未来的进展。
    now = ctx.dt.strftime("%Y-%m-%d %H:%M")
    rows = [row for row in s["items"] if row["state"] in _STATES
            and row["updated"] <= now and _public(row["title"], 32)]
    if current:
        choices = [row for row in rows if row["state"] == "进行中"]
    elif follow:
        choices = [row for row in rows if row["id"] == prior]
        if not choices:
            return None, _CLARIFY
    else:
        subject = (q[:match.start()] if match else q).strip(",").removesuffix("的")
        when = _WHEN.findall(subject)
        if len(when) > 1:
            return None, ""
        subject = _WHEN.sub("", subject)
        subject = re.sub(r"^(?:你|之前|上次|刚才|刚刚|以前|提到的|说的|后来|的|,)+", "", subject)
        if not subject:
            return None, ""
        choices = [row for row in rows if _matches(row, subject)]
        if when and choices:
            offset = {"前天": 2, "昨日": 1, "昨天": 1}.get(when[0], 0)
            day = (date.fromisoformat(ctx.day) - timedelta(days=offset)).isoformat()
            choices = [row for row in choices if _on_day(row, day)]
            if not choices:
                return None, _CLARIFY
        if len(choices) > 1 and prior:
            previous = [row for row in choices if row["id"] == prior]
            if previous:
                choices = previous
    if len(choices) == 1:
        return choices[0], ""
    return None, _CLARIFY if choices else ""


def focus(s, ctx, prior=""):
    """未命中或不确定时不更新到任何一件经历。"""
    row, _ = _resolve(s, ctx, prior)
    return row["id"] if row else ""


def hint(s, ctx, prior=""):
    """只描述最新有效状态。不读取未做的步骤，纠正后也不从历史倒推结果。"""
    row, note = _resolve(s, ctx, prior)
    if not row:
        return note
    state, result = row["state"], row["result"]
    text = f"仅角色模拟，「{row['title']}」截至{row['updated'][:10]}{state}"
    # 结果中的否定词、例外条件可能在末尾，保留整句。
    if _public(result, 96):
        if state == "进行中" and not row["corrected"] and result.startswith(("开始：", "接着做：")):
            # 当前一步可含几个连续动作。开始装订时还不能说已把书放上柜台。
            result = re.split("[，,；;]", result, maxsplit=1)[0]
        label = "本步进展" if state == "搁置" and result.startswith("已完成：") else "最新"
        text += f"，{label}「{result}」"
    cue = _STATES[state]
    if state == "计划中" and row["done"]:
        cue = "保留原进度，尚未继续"
    notes = [cue]
    if _WHEN.search(ctx.text):
        notes.append("别把最新进度倒推到更早时")
    if row["done"] and not row["corrected"] and state in ("计划中", "搁置"):
        step = row["steps"][row["done"] - 1]
        if _public(step, 40) and step not in result:
            notes.append(f"此前已做「{step}」")
    for info in notes:
        if len(text) + len(info) + 1 <= 160:
            text += "。" + info
    return text
