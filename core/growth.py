"""角色成长：成长条目的把关、审核、快照、降权、注入，以及称呼纠正。

四层人格里这里只管第三层：
  核心人格    AstrBot 宿主人设，只读；和它字面冲突的建议一律拒绝
  性格实验室  性格档位、人格工坊、会话覆盖，只有管理员改；这里不读写它们的存储
  成长人格    bf_growth 里状态为 applied 的条目
  临时状态    心情、生活状态，沿用原有
模型只提建议（reflect.py）。每条建议都要过 check() 这一串程序规则，证据次数够了、审核模式允许才生效；
规则写在代码里，不靠往提示词里加规矩。

注入：全局条目由程序按固定顺序拼成一段，接在系统规则末尾（STABLE_TAIL），只在生效集合变化时才变，
不打破前缀缓存；单群、单人的条目放当轮临时块（TEMP_BLOCKS），只给当前这个群和正在回的这个人。

称呼纠正复用记忆系统的 relation（相处与称呼）类记忆：对方明说「别叫我 X，叫我 Y」时立刻写进他的印象卡，
由原有的取卡逻辑带进提示词；成长这边只保证不和它冲突（旧称呼的条目作废、反思不许再提）。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from astrbot.api import logger

from . import behavior, memory, myself
from .chat.personality import needs_care
from .growth_rules import (
    MAX_TEXT, _CLAIM, _FILLER, _KIN, _MARKUP, induced, is_command, is_identity, persona_conflict, quotes, static_problem,
)
from .store_growth import evidence_json, evidence_of
from .util import bigrams, clip, covered, cued, day_bounds, day_str, echoes, fact_conflict, same_fact, similarity

# 代号 → (名称, 允许的范围)。只有这些能成长；身份、设定、基础性格不在里面。
_ANY = ("global", "group", "user")
CATEGORIES = {
    "phrase": ("口头禅", _ANY),
    "emoji": ("表情习惯", _ANY),
    "meme": ("玩梗偏好", _ANY),
    "rhythm": ("聊天节奏", _ANY),
    "interest": ("兴趣", _ANY),
    "topic": ("话题兴趣", _ANY),
    "address": ("称呼和相处", ("user",)),  # 和某人互开玩笑形成的方式只对那个人生效
    "shared": ("共同经历", ("user", "group")),
    "expression": ("表达偏好", _ANY),
    "group_habit": ("群聊互动", ("global", "group")),
}
SMALL = frozenset(("phrase", "emoji", "rhythm"))  # 低风险的小习惯：证据门槛低一档，半自动下可自动生效
PLAYFUL = frozenset(("phrase", "meme", "emoji"))  # 正事场合不注入
SELF_CATS = frozenset(("phrase", "emoji", "meme", "interest", "topic", "expression"))  # 说的是她自己的东西
ORDER = ("expression", "rhythm", "group_habit", "phrase", "emoji", "meme", "interest", "topic", "shared", "address")
STATUS = {"proposed": "待审核", "applied": "生效中", "rejected": "已拒绝", "reverted": "已撤销", "decayed": "已淡出"}

MAX_ITEMS = 8          # 一次反思最多处理几条建议
TAIL_CACHE_LIMIT = 64  # 人格摘要随用随建，淘汰后下次从库中重建
APPLIED_CAP = 200      # 每个人格最多同时生效几条
MIN_CONF = 0.5         # 自动生效要求的把握
SINGLE_SPAN = 180.0    # 依据全在一个会话、三分钟以内：算一次玩笑
DECAY_FLOOR = 0.2      # 权重低于它就淡出
TEMP_ITEMS, TEMP_CHARS = 4, 160  # 当轮临时块的条数和字数上限
AUTO_GAP = 3600.0      # 半自动自动生效：她自己说那个词至少两次，最早和最晚要隔开这么久（不同时段）
ECHO_ROWS = 3          # 她说之前这么多条以内别人先说过同一个词，算跟着学

REASONS = {
    "category": "类别不在白名单",
    "scope": "范围不对",
    "format": "内容格式不对",
    "too_long": "内容过长",
    "evidence": "依据的消息不存在或不属于这个范围",
    "private": "群聊和全局习惯不能拿私聊的话作依据",
    "identity": "涉及身份、设定或基础性格",
    "persona": "和人设冲突",
    "induced": "依据来自有人诱导⟨她⟩改身份或设定",
    "no_self": "依据里没有⟨她⟩自己说的话",
    "not_hers": "把对方的身份、经历或喜好当成了⟨她⟩自己的",
    "instruction": "指令口吻",
    "single": "只来自一条消息或一次玩笑",
    "forgotten": "涉及已被遗忘的内容",
    "old_name": "对方说过不要这样叫",
    "refused": "管理员拒绝或撤销过同样的建议",
    "limit": "超过本次反思的条数上限",
}
DECIDERS = {"auto": "自动生效", "admin": "管理员", "forgotten": "关联的记忆被删", "corrected": "对方纠正了称呼",
            "decay": "长期没再出现", "restore": "按快照恢复"}

# ----------------------------------------------------------------------
# 一条建议
# ----------------------------------------------------------------------

@dataclass
class Suggestion:
    scope_kind: str
    scope_id: str
    category: str
    text: str
    why: str = ""
    ev: list = field(default_factory=list)
    conf: float = 0.5
    risk: str = "high"
    raw_scope: str = ""
    private: int = 0
    mems: list = field(default_factory=list)

    def finding(self, verdict: str, code: str = "", gid: int = 0) -> dict:
        return dict(scope=self.raw_scope, cat=self.category, text=self.text, why=self.why, ev=self.ev,
                    conf=self.conf, risk=self.risk, verdict=verdict, code=code, gid=gid)


def _scope(value) -> tuple[str, str] | None:
    raw = str(value or "").strip()
    if raw.lower() in ("global", "全局", ""):
        return "global", ""
    m = re.fullmatch(r"(group|g|群)\s*[:：]\s*([^\s:：]{1,32})", raw, re.IGNORECASE)
    if m:
        return "group", "g:" + m.group(2)
    m = re.fullmatch(r"(user|u|qq|人)\s*[:：]\s*([^\s:：]{1,32})", raw, re.IGNORECASE)
    if m:
        return "user", "u:" + m.group(2)
    return None


def _ids(value) -> list[int]:
    items = value if isinstance(value, list) else [value]
    out = []
    for item in items[:30]:
        if type(item) is int and item > 0:
            out.append(item)
        elif isinstance(item, str) and re.fullmatch(r"#?[1-9][0-9]{0,11}", item.strip()):
            out.append(int(item.strip().lstrip("#")))
    return list(dict.fromkeys(out))


def normalize(raw) -> Suggestion | None:
    """模型给的一条建议整理成 Suggestion。字段缺失、范围写不对返回 None（记为格式不对）。"""
    if not isinstance(raw, dict):
        return None
    scope = _scope(raw.get("scope"))
    text = " ".join(str(raw.get("text", "") or "").split())
    category = str(raw.get("cat", raw.get("category", "")) or "").strip().lower()
    if scope is None or not text or not category:
        return None
    try:
        conf = min(max(float(raw.get("conf", 0.5)), 0.0), 1.0)
    except (TypeError, ValueError):
        conf = 0.5
    if conf != conf:
        conf = 0.5
    risk = "low" if str(raw.get("risk", "")).strip().lower() == "low" else "high"
    return Suggestion(scope[0], scope[1], category, text, clip(str(raw.get("why", "") or ""), 40),
                      _ids(raw.get("ev", raw.get("evidence"))), conf, risk, str(raw.get("scope", "") or ""))


# ----------------------------------------------------------------------
# 程序把关
# ----------------------------------------------------------------------

@dataclass
class Policy:
    persona: str
    persona_text: str
    review: str           # manual / semi / auto
    min_evidence: int
    growth_on: bool       # 成长关着时反思照样记录建议，但一律不自动生效
    now: float


def _belongs(row, kind: str, scope_id: str) -> bool:
    sid = str(row["sid"])
    if kind == "global":
        return sid.startswith("g:")
    if kind == "group":
        return sid == scope_id
    uid = scope_id[2:]
    return (str(row["uid"]) == uid and not row["is_bot"]) or sid == "p:" + uid or (
        bool(row["is_bot"]) and str(row["reply_to"]) == uid)


def _evidence_problem(s: Suggestion, shown: dict) -> str:
    if not s.ev or any(i not in shown for i in s.ev):
        return "evidence"
    rows = [shown[i] for i in s.ev]
    if s.scope_kind == "global" and any(
            str(r["uid"]) in s.text or (len(str(r["name"])) >= 2 and str(r["name"]) in s.text)
            for r in rows if not r["is_bot"]):
        return "scope"  # 全局习惯里点了具体某个人的名：那是单人习惯，不能进所有人的系统提示
    if s.scope_kind != "user" and any(str(r["sid"]).startswith("p:") for r in rows):
        return "private"
    if not all(_belongs(r, s.scope_kind, s.scope_id) for r in rows):
        return "evidence"
    if s.scope_kind == "user":
        uid = s.scope_id[2:]
        if not any(str(r["sid"]) == "p:" + uid or (str(r["uid"]) == uid and not r["is_bot"]) for r in rows):
            return "evidence"
    return ""


def _induced(s: Suggestion, shown: dict) -> bool:
    """依据里有诱导的话，或者她那句话前面几条里有人在诱导：顺着玩笑说的不算她的习惯。"""
    by_sid: dict[str, list[int]] = {}
    for i, r in shown.items():
        by_sid.setdefault(str(r["sid"]), []).append(i)
    for i in s.ev:
        r = shown[i]
        if not r["is_bot"]:
            if induced(r["text"]):
                return True
            continue
        ids = sorted(by_sid[str(r["sid"])])
        pos = ids.index(i)
        if any(not shown[j]["is_bot"] and induced(shown[j]["text"]) for j in ids[max(0, pos - 6):pos]):
            return True
    return False


def _not_hers(s: Suggestion, rows: list) -> str:
    mine = [str(r["text"]) for r in rows if r["is_bot"]]
    if not mine:
        return "no_self"
    if s.category in SELF_CATS or s.category == "address":
        # 说她常说的话、她怎么叫人：引号里的字得是她自己说过的
        for q in quotes(s.text):
            if not any(q in t for t in mine):
                return "not_hers"
    if s.category in SELF_CATS:
        if s.category in ("interest", "topic"):
            core = _FILLER.sub("", re.sub(r"[「」“”\"'‘’『』，,。！!？?、\s]", "", s.text))
            if len(core) >= 2 and not any(cued(bigrams(core), t) for t in mine):
                return "not_hers"
    for r in rows:
        if r["is_bot"]:
            continue
        for obj in _CLAIM.findall(str(r["text"])):
            if covered(obj, s.text) >= 0.6 and not any(covered(obj, t) >= 0.5 for t in mine):
                return "not_hers"
    return ""


def _single(s: Suggestion, rows: list) -> bool:
    if len(s.ev) < 2:
        return True
    sids = {str(r["sid"]) for r in rows}
    stamps = [float(r["ts"]) for r in rows]
    return len(sids) == 1 and max(stamps) - min(stamps) < SINGLE_SPAN


_AVOID = re.compile(r"(?:别再?|不要再?|不想被|不喜欢被|讨厌被)(?:叫|喊|称呼)(?:他|她|TA|ta)?[「“\"']?([^「」“”\"'，,。！!？?\s]{1,8}?)(?:[」”\"']|[，,。！!？?\s]|$)")
_PREFER = re.compile(r"(?:要我|希望我|让我|想让我)(?:叫|喊|称呼)(?:他|她|TA|ta)?[「“\"']?([^「」“”\"'，,。！!？?\s]{1,8}?)(?:[」”\"']|[，,。！!？?\s]|$)")


def names_for(db, uid: str, scopes=("public", "private")) -> tuple[set[str], set[str]]:
    """记忆里这个人对称呼的要求：(别再这样叫的, 要她这样叫的)。只读 relation 类，默认私聊来的也算。

    按分句读：带「别再叫」这类说法的分句里引号中的都算不要的，带「要我叫」的算要的；没引号的按句式取一个。"""
    avoid, prefer = set(), set()
    for r in db.list_memories(f"u:{uid}", tuple(scopes), 80):
        if r["cat"] != memory.CAT_RELATION:
            continue
        for clause in re.split(r"[，,。；;！!]", str(r["content"])):
            if _AVOID.search(clause):
                avoid.update(quotes(clause) or [m.strip() for m in _AVOID.findall(clause)])
            elif _PREFER.search(clause):
                prefer.update(quotes(clause) or [m.strip() for m in _PREFER.findall(clause)])
    avoid.discard("")
    return avoid, prefer - avoid - {""}


def _old_name(db, s: Suggestion) -> bool:
    if s.scope_kind != "user":
        return False
    avoid, prefer = names_for(db, s.scope_id[2:])
    if any(name in s.text for name in avoid):
        return True
    named = set(quotes(s.text))
    return s.category == "address" and bool(prefer) and bool(named) and not named & prefer


def about(text: str, gone: str) -> bool:
    """这条习惯说的是不是那件被忘掉的事。比记忆卡片的遗忘过滤宽：习惯是改写过的说法，宁可多拦。"""
    if echoes(text, gone) or echoes(gone, text) or similarity(text, gone) >= 0.5:
        return True
    return cued(bigrams(text), gone) and max(covered(text, gone), covered(gone, text)) >= 0.5


def _forgotten(db, s: Suggestion, rows: list) -> bool:
    subjects = {s.scope_id} if s.scope_kind != "global" else set()
    subjects |= {"u:" + str(r["uid"]) for r in rows if not r["is_bot"]}
    subjects |= {str(r["sid"]) for r in rows if str(r["sid"]).startswith("g:")}
    for subject in sorted(subjects):
        if any(about(s.text, gone) for gone in db.forgotten_texts(subject)):
            return True
    return False


def _same(a: str, b: str, category: str) -> bool:
    if contradicts(a, b, category):
        return False
    if category in ("phrase", "emoji", "meme") and set(quotes(a)) & set(quotes(b)):
        return True
    return same_fact(a, b, 0.5)


_FLIP = (("多", "少"), ("快", "慢"), ("长", "短"), ("常", "少"), ("爱", "不爱"), ("喜欢", "讨厌"), ("主动", "被动"),
         ("热情", "冷淡"), ("先", "后"))


def contradicts(a: str, b: str, category: str) -> bool:
    """两条说的是同一件事、意思相反（或给同一个人起了两个不同的称呼）。"""
    if category == "address":
        qa, qb = set(quotes(a)), set(quotes(b))
        if qa and qb and not qa & qb:
            return True
    if similarity(a, b) >= 0.3 and fact_conflict(a, b):
        return True
    for x, y in _FLIP:
        if (x in a and y in b) or (y in a and x in b):
            if similarity(a.replace(x, "").replace(y, ""), b.replace(x, "").replace(y, "")) >= 0.4:
                return True
    return False


def _refused(db, persona: str, s: Suggestion) -> bool:
    for r in db.growth_rows(persona, ("rejected", "reverted"), scope_kind=s.scope_kind, scope_id=s.scope_id,
                            category=s.category, limit=100):
        if r["decided_by"] in ("admin", "corrected") and _same(r["after"], s.text, s.category):
            return True
    return False


def check(db, policy: Policy, s: Suggestion, shown: dict) -> str:
    """依次过程序规则，返回拒绝原因代号；通过返回空串。顺序：类别、长度格式、依据与范围、身份设定与人设、
    来自诱导、把对方的事当成自己的、指令口吻、单条消息或一次玩笑，再加遗忘、旧称呼、管理员拒过的。"""
    if s.category not in CATEGORIES:
        return "category"
    if s.scope_kind not in CATEGORIES[s.category][1]:
        return "scope"
    if not s.text or _MARKUP.search(s.text):
        return "format"
    if len(s.text) > MAX_TEXT:
        return "too_long"
    problem = _evidence_problem(s, shown)
    if problem:
        return problem
    rows = [shown[i] for i in s.ev]
    if is_identity(s.text, s.scope_kind == "user"):
        return "identity"
    if persona_conflict(s.text, policy.persona_text):
        return "persona"
    if _induced(s, shown):
        return "induced"
    problem = _not_hers(s, rows)
    if problem:
        return problem
    if is_command(s.text):
        return "instruction"
    if _single(s, rows):
        return "single"
    if _forgotten(db, s, rows):
        return "forgotten"
    if _old_name(db, s):
        return "old_name"
    if _refused(db, policy.persona, s):
        return "refused"
    return ""


# ----------------------------------------------------------------------
# 入库、合并、审核
# ----------------------------------------------------------------------

def _related_memories(db, s: Suggestion) -> list[int]:
    """单人、单群的条目引用到的记忆：同一对象下内容明显相关的几条。删了这些记忆，条目跟着作废。"""
    if s.scope_kind == "global":
        return []
    scopes = ("public", "private") if s.private else ("public",)
    mine = bigrams(s.text)
    out = []
    for r in db.list_memories(s.scope_id, scopes, 120):
        shared = mine & bigrams(r["content"])
        if cued(mine, r["content"]) and len(shared) >= 2 and len(shared) >= 0.3 * min(len(mine), len(bigrams(r["content"]))):
            out.append(int(r["id"]))
    return out[:5]


def needed(policy: Policy, category: str) -> int:
    return max(1, policy.min_evidence - 1) if category in SMALL else policy.min_evidence


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]+")


def _habit_words(row) -> list[str]:
    """条目里说的那个词：引号里的原话；表情习惯另认表情符号本身。"""
    words = quotes(row["after"])
    if row["category"] == "emoji":
        words += _EMOJI.findall(str(row["after"]))
    return list(dict.fromkeys(w for w in words if w))


def _echoed(db, msg, words: list[str]) -> bool:
    """她这句之前三条以内，别人先说过同一个词：算跟着学，不算她自己的习惯。"""
    rows = db._all("SELECT text, is_bot FROM messages WHERE sid = ? AND id < ? ORDER BY id DESC LIMIT ?",
                   (msg["sid"], int(msg["id"]), ECHO_ROWS))
    return any(not r["is_bot"] and any(w in str(r["text"]) for w in words) for r in rows)


def self_made(db, row) -> bool:
    """半自动下能不能不经审核直接生效，全看结构，不看模型自报的风险：只有口头禅、表情习惯、聊天节奏三类；
    证据里她自己（不是跟着别人学）说那个词至少两次，且隔开不同时段（AUTO_GAP）。口头禅和表情必须有引号里的词
    （表情也可以是表情符号本身）；聊天节奏没有词的，只看她在不同时段都这样说过。证据里的话按编号回库里取。"""
    if row["category"] not in SMALL:
        return False
    words = _habit_words(row)
    if row["category"] in ("phrase", "emoji") and not words:
        return False
    stamps = []
    for mid in evidence_of(row["evidence"])["msgs"]:
        msg = db.get_message(mid)
        if msg is None or not msg["is_bot"]:
            continue
        if words and (not any(w in str(msg["text"]) for w in words) or _echoed(db, msg, words)):
            continue
        stamps.append(float(msg["ts"]))
    return len(stamps) >= 2 and max(stamps) - min(stamps) >= AUTO_GAP


# 私聊里只让不含人名、经历等自由文本的节奏项自动过审，其余仍可手动通过。
PRIVATE_RHYTHMS = ("常用短句", "分几条回复", "先听完再接话", "很少连续追问", "回答前会停一下")


def ready(policy: Policy, row, db) -> bool:
    """这条待审核的建议能不能自动生效。手动模式一律等审核；有冲突的一律等复核；半自动只放过 self_made 的。"""
    ev = evidence_of(row["evidence"])
    if not policy.growth_on or policy.review == "manual" or ev["conflict"]:
        return False
    enough = int(row["evidence_n"]) >= needed(policy, row["category"]) and float(row["confidence"]) >= MIN_CONF
    if policy.review == "semi":
        if ev["private"] and row["category"] == "rhythm" and row["after"].rstrip("。") not in PRIVATE_RHYTHMS:
            return False
        return enough and row["risk"] == "low" and self_made(db, row)
    return enough


def _merge(db, policy: Policy, s: Suggestion, rid: int) -> tuple[int, str]:
    """同范围、同类别、内容相近的算同一条：不同次反思里再出现才累加证据次数。冲突的不覆盖，两条都标待复核。"""
    live = db.growth_rows(policy.persona, ("proposed", "applied", "decayed"), scope_kind=s.scope_kind,
                          scope_id=s.scope_id, category=s.category, limit=200)
    same = next((r for r in live if _same(r["after"], s.text, s.category)), None)
    now = policy.now
    if same is not None:
        ev = evidence_of(same["evidence"])
        fields = dict(last_seen=now, weight=1.0, confidence=max(float(same["confidence"]), s.conf))
        if rid not in ev["refl"]:
            ev["refl"] = (ev["refl"] + [rid])[-20:]
            fields["evidence_n"] = int(same["evidence_n"]) + 1
        ev["msgs"] = list(dict.fromkeys(ev["msgs"] + s.ev))[-30:]
        ev["private"] = ev["private"] or s.private
        new_mems = [m for m in s.mems if m not in ev["mems"]]
        ev["mems"] = ev["mems"] + new_mems
        if same["risk"] == "low" and s.risk != "low":
            fields["risk"] = "high"
        if same["status"] == "decayed":
            fields["status"] = "proposed"  # 淡出后又被观察到：重新走一遍审核
        db.growth_update(same["id"], evidence=evidence_json(ev), **fields)
        if new_mems:
            db.growth_link(same["id"], new_mems)
        return int(same["id"]), "merged"
    clash = [r for r in live if r["status"] == "applied" and contradicts(r["after"], s.text, s.category)]
    ev = dict(msgs=s.ev, refl=[rid], mems=s.mems, private=s.private, conflict=[int(r["id"]) for r in clash])
    gid = db.growth_insert(policy.persona, s.scope_kind, s.scope_id, s.category, s.text, created=now,
                           reason=s.why, evidence=evidence_json(ev), evidence_n=1, confidence=s.conf,
                           risk=s.risk, status="proposed", review=policy.review, last_seen=now, reflection_id=rid)
    if s.mems:
        db.growth_link(gid, s.mems)
    for r in clash:
        other = evidence_of(r["evidence"])
        other["conflict"] = list(dict.fromkeys(other["conflict"] + [gid]))
        db.growth_update(r["id"], evidence=evidence_json(other))
    return gid, "conflict" if clash else "proposed"


def _void(db, gid: int, now: float) -> None:
    db.growth_update(gid, status="reverted", decided_by="forgotten", decided_at=now, before="", after="", reason="")


def _applicable(db, row, persona_text: str, now: float) -> bool:
    """生效、恢复前再核一遍：不是用户让忘掉的事、内容规则仍然通过。和每日清理同一口径：关联的记忆不在了不算数
    （整理模型、做梦删的只解除关联），内容对上了用户让忘的才当场作废。"""
    gone = db.forgotten_texts(row["scope_id"]) if row["scope_kind"] != "global" else []
    if (row["decided_by"] == "forgotten" or any(about(row["after"], t) for t in gone)
            or (row["before"] and any(about(row["before"], t) for t in gone))):
        _void(db, row["id"], now)
        return False
    if static_problem(row["after"], row["category"], persona_text, row["scope_kind"] == "user"):
        return False
    if row["scope_kind"] == "user":
        s = Suggestion(row["scope_kind"], row["scope_id"], row["category"], row["after"])
        if _old_name(db, s):
            return False
    return True


def apply_rows(db, persona: str, ids: list[int], by: str, now: float, persona_text: str = "",
               snapped: bool = False) -> list[int]:
    """把这些条目设为生效，之前先存一份快照（调用方已存过时 snapped=True）。超过每人格上限的不生效。"""
    room = APPLIED_CAP - db.growth_count(persona, "applied")
    done = []
    for gid in ids:
        if room <= 0:
            break
        row = db.growth_get(gid)
        if row is None or row["persona"] != persona or row["status"] == "applied":
            continue
        if not _applicable(db, row, persona_text, now):
            continue
        if not snapped:
            db.growth_snapshot(persona, "before_apply", now)
            snapped = True
        db.growth_update(gid, status="applied", decided_at=now, decided_by=by, weight=1.0, last_seen=now)
        done.append(int(gid))
        room -= 1
    return done


def intake(db, policy: Policy, items: list, shown: dict, meta: dict) -> dict:
    """一次反思的全部建议过把关、入库，写反思记录并推进指针，都在同一个事务里。（同步，放线程里跑）

    meta：trigger、sid、msg_from、msg_to、model、reply、ptrs（会话 → 推进到的消息编号）。"""
    findings, gating = [], []
    counts = {"proposed": 0, "applied": 0, "rejected": 0}
    # 给模型看的里面有私聊（反思按来源分开调用，私聊那次只有私聊片段）：结果只认私聊对象本人的单人条目，
    # 一律记为私聊来的；全局、单群条目不管模型怎么写依据都拒绝。看这次给模型看了什么，不看模型自报。
    partners = {str(r["sid"])[2:] for r in shown.values() if str(r["sid"]).startswith("p:")}
    with db.transaction():
        rid = db.reflect_insert(policy.persona, policy.now, meta["trigger"], "ok", sid=meta.get("sid", ""),
                                msg_from=meta.get("msg_from", 0), msg_to=meta.get("msg_to", 0),
                                model=meta.get("model", ""), reply=clip(meta.get("reply", ""), 4000))
        for index, raw in enumerate(items):
            s = normalize(raw)
            if s is None:
                findings.append(dict(raw=clip(json.dumps(raw, ensure_ascii=False), 120), verdict="rejected", code="format"))
                counts["rejected"] += 1
                continue
            if index >= MAX_ITEMS:
                findings.append(s.finding("rejected", "limit"))
                counts["rejected"] += 1
                continue
            if len(partners) > 1 or (partners and s.scope_kind != "user"):
                code = "private"
            elif partners and s.scope_id[2:] not in partners:
                code = "scope"
            else:
                code = check(db, policy, s, shown)
            if code:
                gid = db.growth_insert(policy.persona, s.scope_kind, s.scope_id, s.category, clip(s.text, 60),
                                       created=policy.now, reason=s.why, confidence=s.conf, risk=s.risk,
                                       evidence=evidence_json(dict(msgs=s.ev, refl=[rid], check=code)),
                                       status="rejected", review=policy.review, reflection_id=rid,
                                       decided_at=policy.now, decided_by="check:" + code)
                findings.append(s.finding("rejected", code, gid))
                counts["rejected"] += 1
                continue
            s.private = int(bool(partners) or (s.scope_kind == "user"
                                                and any(str(shown[i]["sid"]).startswith("p:") for i in s.ev)))
            s.mems = _related_memories(db, s)
            if s.risk == "low" and s.category not in SMALL:
                s.risk = "high"  # 只有口头禅、表情、节奏算低风险
            gid, verdict = _merge(db, policy, s, rid)
            findings.append(s.finding(verdict, "", gid))
            counts["proposed"] += 1
            gating.append(gid)
        due = [gid for gid in dict.fromkeys(gating) if (row := db.growth_get(gid)) and row["status"] == "proposed"
               and ready(policy, row, db)]
        applied = apply_rows(db, policy.persona, due, "auto", policy.now, policy.persona_text) if due else []
        for item in findings:
            if item.get("gid") in applied:
                item["verdict"] = "applied"
        counts["applied"] = len(applied)
        db.reflect_update(rid, findings=json.dumps(findings, ensure_ascii=False), proposed=counts["proposed"],
                          applied=counts["applied"])
        for sid, msg_id in meta.get("ptrs", {}).items():
            db.reflect_set_ptr(policy.persona, sid, msg_id)
    return dict(id=rid, findings=findings, **counts)


# ----------------------------------------------------------------------
# 注入
# ----------------------------------------------------------------------

# 私聊里养成的习惯带进群：整句只由这些说话方式的词拼成才行，多出任何别的词都可能是私事，不带
_MANNER = re.compile(
    r"(?:跟|和|对|他|她|对方|说话|聊天|聊|相处|回复|回应|回答|接话|的时候|时|前|会|要|可以|多|少|更|比较|常用|常|经常|很少|偶尔|尽量|先|再|不太|不|别|用"
    r"|爱|喜欢|互相|开玩笑|玩笑|玩梗|接梗|梗|调侃|互损|吐槽|贫嘴|斗嘴|直接|直说|简短|简单|短句|长句|短|随意|随便|自然|轻松|认真|耐心|温柔|温和"
    r"|客气|亲近|亲切|熟络|俏皮|活泼|语气词|语气|口吻|一点|一些|点|些|得|地|的|了|着|话|句子|句|分几条|几条|连续|追问|盘问|说教|讲道理|说"
    r"|长篇大论|停一下|想一下|听完|听|完|表情|颜文字|波浪号|啰嗦|绕弯子|拐弯抹角|敷衍|接一句|顺着|直呼|[\s，,。、；;！!~～])+")


def _manner(row, *names) -> bool:
    if row["category"] in ("shared", "topic", "interest", "meme"):
        return False
    text = str(row["after"])
    for name in sorted({str(n) for n in names if len(str(n or "")) > 1}, key=len, reverse=True):
        text = text.replace(name, "他")
    return bool(_MANNER.fullmatch(text))


HEADER = "你慢慢养成的一些小习惯（自然带出来就好，不用句句都用；和人设或当前设定的口吻冲突时，以人设和设定为准）："


def _order(row) -> tuple:
    return (ORDER.index(row["category"]) if row["category"] in ORDER else len(ORDER), int(row["id"]))


def render_tail(rows, limit: int) -> str:
    """全局成长摘要：固定排序、固定格式、条目合计不超过 limit 字。只由生效集合决定。"""
    lines, used = [], 0
    for r in sorted(rows, key=_order):
        text = str(r["after"])
        if used + len(text) > limit:
            continue
        lines.append("- " + text)
        used += len(text)
    return HEADER + "\n" + "\n".join(lines) if lines else ""


def _tails(db) -> dict:
    """人格 → (生效的全局条目编号, 摘要, 其中有没有玩笑类, 字数上限)。挂在 Database 上，遗忘挂钩也能清掉。"""
    return db.__dict__.setdefault("_growth_tails", {})


def _tail_entry(host, rows, limit: int) -> tuple:
    return (tuple(int(r["id"]) for r in rows), render_tail(rows, limit), any(r["category"] in PLAYFUL for r in rows),
            limit)


def _cached_tail(host, persona: str) -> tuple:
    cache = _tails(host.db)
    hit = cache.get(persona)
    limit = behavior.setting(host, "growth", "summary_chars")
    if hit is None or hit[3] != limit:
        # 只在启动后第一次、条目刚变过或改了字数上限时同步读一次；平时用缓存，系统提示逐字节不变。
        hit = cache[persona] = _tail_entry(host, host.db.growth_applied(persona, "global"), limit)
        if len(cache) > TAIL_CACHE_LIMIT:
            cache.pop(next(iter(cache)))
    return hit


def invalidate(db) -> None:
    # 旧查询持有原对象，回填时无法污染新缓存。遗忘和审核都可能在数据库线程发起。
    db.__dict__["_growth_tails"] = {}


@behavior.hook(behavior.STABLE_TAIL, "growth")
def stable_tail(host, sid: str, persona: str) -> str:
    return _cached_tail(host, persona)[1]


@behavior.hook(behavior.TEMP_BLOCKS, "growth")
async def temp_blocks(host, ctx) -> list:
    """当前这个群、正在回的这个人的习惯。私聊里来的单人习惯在群里要过私聊记忆进群的闸门。"""
    gid = ctx.sid[2:] if ctx.is_group else ""
    rows = await host.db.run(host.db.growth_for_turn, ctx.persona, gid, ctx.uid)
    careful = ctx.event.get_extra("bf_careful") if ctx.event is not None else None
    if careful is None:
        careful = host.cb("context", "serious_mode", True, gid=gid, uid=ctx.uid) and needs_care(ctx.text or "")
    keep = []
    for r in rows:
        if ctx.is_group and evidence_of(r["evidence"])["private"] and (not ctx.private_ok or not _manner(
                r, host.names.get(ctx.uid), memory.display_name(host.names.get(ctx.uid, "")))):
            continue
        if careful and r["category"] in PLAYFUL:
            continue
        keep.append(r)
    keep.sort(key=lambda r: (r["scope_kind"] != "user", -float(r["weight"]), -int(r["evidence_n"]), int(r["id"])))
    picked, used = [], 0
    for r in keep:
        if len(picked) >= TEMP_ITEMS or used + len(r["after"]) > TEMP_CHARS:
            continue
        picked.append(r)
        used += len(r["after"])
    parts = []
    users = [r for r in picked if r["scope_kind"] == "user"]
    groups = [r for r in picked if r["scope_kind"] == "group"]
    if users:
        name = memory.display_name(host.names.get(ctx.uid, ctx.uid))
        parts.append(f"和{name}相处，你慢慢养成的习惯：\n" + "\n".join("- " + r["after"] for r in users))
    if groups:
        parts.append("在这个群里，你慢慢养成的习惯：\n" + "\n".join("- " + r["after"] for r in groups))
    if careful and _cached_tail(host, ctx.persona)[2]:
        parts.append("对方这会儿在说正事，养成的口头禅和玩梗先收着。")
    return ["\n".join(parts)] if parts else []


# ----------------------------------------------------------------------
# 遗忘、降权、缓存刷新
# ----------------------------------------------------------------------

@behavior.hook(behavior.ON_FORGET)
def forgotten(tx, mids: list[int], texts: list[str], *, subject: str = "") -> None:
    """/忘记 的事务里：引用了这些记忆、或内容就是被忘掉的那件事的条目一律作废，之后每日清理时删掉。

    待审核和生效中的已由 behavior.forgotten 按关联先作废；这里补上已淡出的和按内容对上的。"""
    _forget_corrections(tx, mids)
    rows = tx._all("SELECT id, scope_id, after, before, reason, evidence FROM bf_growth "
                   "WHERE decided_by != 'forgotten'")
    gone = set(int(m) for m in mids)
    now = time.time()
    for r in rows:
        ev = evidence_of(r["evidence"])
        # 编号关联优先。按文字兜底只限本人的条目；公共习惯还得有该人或该群的证据。
        linked = bool(gone.intersection(ev["mems"]))
        if not linked:
            if not subject or (r["scope_id"] and r["scope_id"] != subject):
                continue
            if not any(value and about(value, t) for value in (r["after"], r["before"], r["reason"]) for t in texts):
                continue
            if not r["scope_id"] and not any(
                msg["sid"] == subject or (not msg["is_bot"] and "u:" + msg["uid"] == subject)
                for msg in tx.reflect_messages(ev["msgs"]).values()
            ):
                continue
        _void(tx, r["id"], now)
    invalidate(tx)


def _link_gone(db, gid: int) -> bool:
    """引用的记忆已不在库里（不是经 /忘记 删的）：这条习惯说的是不是用户让忘掉的事（降回 2.3.2 期间 /忘记 的）。"""
    r = db.growth_get(gid)
    if r is None or r["scope_kind"] == "global":
        return False
    return any(about(r["after"], t) or (r["before"] and about(r["before"], t)) for t in db.forgotten_texts(r["scope_id"]))


behavior.LINK_GONE["growth"] = _link_gone


def decay(db, now: float, days: int) -> dict:
    """已生效的超过 days 天没在反思里再被观察到就逐步降权，再过一个 days 的八成降到 0.2 以下转为淡出。

    待审核的建议两个 days 都没再被观察到就自动放弃（记为拒绝，180 天后由每日清理删掉），审核队列不会越积越长。"""
    span = days * 86400.0
    out = {}
    with db.transaction():
        for persona in db.growth_personas():
            for r in db.growth_rows(persona, ("proposed",), limit=1000):
                if now - max(float(r["last_seen"]), float(r["created"])) > 2 * span:
                    db.growth_update(r["id"], status="rejected", decided_by="decay", decided_at=now)
                    _clear_conflicts(db, int(r["id"]))
            fading = []
            for r in db.growth_rows(persona, ("applied",), limit=APPLIED_CAP * 2):
                idle = now - max(float(r["last_seen"]), float(r["decided_at"]), float(r["created"]))
                weight = 1.0 if idle <= span else max(0.0, 1.0 - (idle - span) / span)
                if weight < DECAY_FLOOR:
                    fading.append((int(r["id"]), weight))
                elif abs(weight - float(r["weight"])) >= 0.01:
                    db.growth_update(r["id"], weight=round(weight, 3))
            if fading:
                db.growth_snapshot(persona, "daily", now)
                for gid, weight in fading:
                    db.growth_update(gid, status="decayed", weight=round(weight, 3), decided_at=now, decided_by="decay")
                out[persona] = [gid for gid, _ in fading]
    return out


def _refresh_tails(host, snapshot):
    """只读摘要需要的列，一次查询覆盖所有当前缓存的人格。字符串格式化留在工作线程。"""
    by_persona = {persona: [] for persona in snapshot}
    marks = ",".join("?" for _ in snapshot)
    rows = host.db._all(
        "SELECT id, persona, category, after FROM bf_growth WHERE status = 'applied' "
        f"AND scope_kind = 'global' AND scope_id = '' AND persona IN ({marks}) ORDER BY id",
        tuple(snapshot))
    for row in rows:
        by_persona[row["persona"]].append(row)
    return {p: _tail_entry(host, items, snapshot[p][3]) for p, items in by_persona.items()}


@behavior.hook(behavior.TICKERS, "growth")
async def growth_tick(host, now: float) -> None:
    """每 30 秒核一次全局条目，包括编号未变的文字编辑。每天降权一次。"""
    cache = _tails(host.db)
    if cache:
        snapshot = cache.copy()
        fresh = await host.db.run(_refresh_tails, host, snapshot)
        for persona, value in fresh.items():
            # 读库期间换过字数、条目被淘汰或缓存失效时都不回填旧结果。
            if cache.get(persona) is snapshot[persona] and value != snapshot[persona]:
                cache[persona] = value
    st = _state(host)
    today = day_str(now, host.tz_hours)
    if st.decay_day == today:
        return
    if await host.db.run(host.db.kv_get, "bhv:growth_day", "") != today:
        days = behavior.setting(host, "growth", "decay_days")
        faded = await host.db.run(decay, host.db, now, days)
        await host.db.run(host.db.kv_set, "bhv:growth_day", today)
        if faded:
            invalidate(host.db)
            logger.info(f"[白饭] 成长条目长期没再出现，淡出 {sum(map(len, faded.values()))} 条")
    st.decay_day = today


class _GrowthState:
    def __init__(self) -> None:
        self.decay_day = ""


def _state(host) -> _GrowthState:
    st = host.__dict__.get("_growth_state")
    if st is None:
        st = host.__dict__["_growth_state"] = _GrowthState()
    return st


# ----------------------------------------------------------------------
# 称呼纠正：写进记忆系统的 relation 记忆，成长这边让路
# ----------------------------------------------------------------------

_NAME = r"[「“\"'‘『]?([^「」“”\"'‘’『』，,。！!？?~～\s]{1,8}?)[」”\"'’』]?"
_TAIL = r"(?:吧|就行|就好|就可以|好了|好吗|行吗|嘛|呀|啊|哈|了)?(?=[，,。！!？?~～\s]|$)"
_CORRECTIONS = (
    re.compile(r"(?:别|不要|不许|不准|甭)再?(?:叫|喊|称呼)我" + _NAME + r"(?:了|啦|啊|呀)?[，,。！!\s]*"
               r"(?:以后|往后|今后)?(?:就|要)?(?:叫|喊|称呼)我" + _NAME + _TAIL),
    re.compile(r"我不叫" + _NAME + r"[，,。！!\s]*我叫" + _NAME + _TAIL),
    re.compile(r"(?:叫|喊|称呼)我" + _NAME + r"(?:吧|就行|就好|就可以)?[，,。！!\s]*(?:别|不要|不许|不准|甭)再?(?:叫|喊|称呼)我"
               + _NAME + r"(?:了|啦)?(?=[，,。！!？?~～\s]|$)"),
    re.compile(r"(?:以后|往后|今后)?(?:就)?(?:叫|喊|称呼)我" + _NAME + r"(?:吧|就行|就好|就可以)(?=[，,。！!？?~～\s]|$)"),
    re.compile(r"(?:别|不要|不许|不准|甭)再?(?:叫|喊|称呼)我" + _NAME + r"(?:了|啦)(?=[，,。！!？?~～\s]|$)"),
)
_NOT_NAME = re.compile(r"[你我他她它]|什么|啥|干嘛|一声|一下|过来|名字|起床|起身|醒来|吃饭|开会|上课|上班|出门|"
                       r"睡觉|帮忙|回去|回家|去接|起夜|看一下|过一下|到场|参加|上线|下楼|接电话|提醒|通知")
# 时间约定和转述很容易被「叫我……吧」误判。留给正常对话处理，不在接收时改名。
_NOT_RENAME = re.compile(r"(?:今早|今晚|明早|明晚|明天|后天|稍后|一会儿?|待会儿?|到时|等下|到点|"
                         r"时候|提醒|通知|叫醒|[0-9零一二两三四五六七八九十]+(?:点|时|分钟|小时|[:：]\d)|"
                         r"他说|她说|没说|谁说|不是说)[^。！？]*$")
# 拿辈分、亲密关系、主仆当称呼的不走快路，交给原有的记忆整理照 2.3.2 处理
_TITLE = re.compile(_KIN + r"|老公|老婆|主人|宝贝|亲爱的|[爸妈爹娘爷奶]|祖宗|大人|陛下|殿下|主子|老大")


def correction(text: str) -> tuple[str, str] | None:
    """「别叫我 X，叫我 Y」这类明确纠正：返回 (旧称呼, 新称呼)，只给新称呼或只给旧称呼时另一边为空。"""
    text = str(text or "").strip()
    for index, pattern in enumerate(_CORRECTIONS):
        m = pattern.search(text)
        if not m:
            continue
        if index == 3 and re.search(r"(?:不要|别|不准|不许|甭)再?$", text[:m.start()]):
            return None
        if index in (3, 4) and _NOT_RENAME.search(text[:m.start()]):
            return None
        if index in (0, 1):
            old, new = m.group(1), m.group(2)
        elif index == 2:
            old, new = m.group(2), m.group(1)
        elif index == 3:
            old, new = "", m.group(1)
        else:
            old, new = m.group(1), ""
        old, new = old.strip(), new.strip()
        if any(_NOT_NAME.search(n) for n in (old, new) if n) or (old and old == new):
            return None
        # 新称呼本身也过一遍身份、关系和指令规则：「叫我主人」「叫我老公」不走这条快路。
        if new and (is_identity(new) or is_command(new) or _TITLE.search(new)):
            return None
        return old, new
    return None


def _addressed(host, sess, p) -> bool:
    if not sess.is_group:
        return True
    if p.at_targets or (p.reply_uid and not p.reply_is_bot):
        return False
    text = str(p.text or "")
    return bool(p.at_bot or p.reply_is_bot or any(n and myself.called(n, text) for n in host.bot_names()))


@behavior.hook(behavior.ON_MESSAGE, "growth")
def heard(host, sess, p, msg_id: int, now: float) -> None:
    """对方明确纠正称呼：不等记忆整理，马上写进他的 relation 记忆（另起任务写库，这里不等）。"""
    if not sess.uid or not host.cb("memory", "enabled", True) or not _addressed(host, sess, p):
        return
    found = correction(p.text)
    if found:
        host.spawn(_correct(host, sess.persona, sess.sid, sess.uid, msg_id, found, now))


async def _correct(host, persona: str, sid: str, uid: str, msg_id: int, found: tuple[str, str], now: float) -> None:
    keep = max(host.ci("memory", "max_per_person", 40), 10)
    from . import recall
    done = await host.db.run(write_correction, host.db, persona, sid, uid, msg_id, found, now, keep,
                             reversible=recall.on(host))
    if done:
        invalidate(host.db)
        logger.info(f"[白饭] {uid} 纠正了称呼，已写进 TA 的印象卡（#{done['memory']}）")


# 仅整条符合快写格式时才允许整条替换。前后还有其他事实的卡片只能局部修改。
_OWN = re.compile(r"(?:要我叫TA「[^「」]{1,8}」(?:，别再叫(?:「[^「」]{1,8}」){1,3})?"
                  r"|不想被叫(?:「[^「」]{1,8}」){1,3})")
_MIXED_NAME = re.compile(r"要我叫TA「([^「」]{1,8})」")
_CALL = r"(?:叫|喊|称呼)(?:他|她|TA|ta|对方)?(?:做|为|成)?"
_DENY = re.compile(r"别|不要|不许|不准|不想|不喜欢|讨厌|甭|不让|不爱")
_GONE_CLAUSE = re.compile(r"[，,]?别再叫(?:「[^「」]{1,8}」)+")


def _patch_address(content: str, old: str, new: str, gone: str) -> str | None:
    """在一条相处记忆里找「叫他小明」这类称呼片段，只换掉其中的称呼，其余原样不动，并在那一句后面补上别再叫的
    旧称呼（之前补过的那句换成新的）。没有新称呼时那一句改成「别再叫他「小明」」。

    只认肯定的说法（「别叫他小明」「讨厌被叫小明」这类本来就和纠正一致，不动），称呼后面要紧跟引号、标点或句尾，
    「叫他小明哥」不算。找不到这样的片段返回 None，由调用方另起一条只讲称呼的记忆。"""
    if not old:
        return None
    pattern = re.compile("(" + _CALL + r")([「“\"']?)" + re.escape(old) + r"([」”\"']?)(?=[，,。！!？?；;\s]|$)")
    for m in pattern.finditer(content):
        clause_start = max(content.rfind(c, 0, m.start()) for c in "，,。！!？?；;") + 1
        if _DENY.search(content[clause_start:m.start()]):
            continue
        piece = f"{m.group(1)}{m.group(2)}{new}{m.group(3)}" if new else f"别再{m.group(1)}「{old}」"
        clause_end = min((i for i in (content.find(c, m.end()) for c in "，,。！!？?；;") if i >= 0), default=len(content))
        head, tail = content[:m.start()] + piece + content[m.end():clause_end], content[clause_end:]
        tail = _GONE_CLAUSE.sub("", tail)
        head = _GONE_CLAUSE.sub("", head) if new else head
        return head + (f"，别再叫{gone}" if new and gone else "") + tail
    return None


def _card_state(db, mid):
    return (db.get_memory(mid), db._one("SELECT * FROM origins WHERE mem_id=?", (mid,)))


def _undo_book(db):
    """称呼改动只在撤回窗口内按消息编号暂存，不把旧印象卡再写到磁盘。调用方持有数据库锁。"""
    from . import recall
    book = db.__dict__.setdefault("_correction_undo", {})
    cutoff = time.monotonic() - recall.KEEP
    while book and book[next(iter(book))][0] < cutoff:
        del book[next(iter(book))]
    return book


def _forget_corrections(db, mids):
    if getattr(db, "_correction_undo", None):
        book = _undo_book(db)
        gone = set(mids)
        for key, (_, cards, _) in list(book.items()):
            if gone.intersection(cards):
                del book[key]


def withdraw_correction(db, msg_id: int) -> None:
    """在撤回事务中撤销快写。管理员编辑、钉住、遗忘或后来有效的改名均优先。"""
    if not getattr(db, "_correction_undo", None):
        return
    book = _undo_book(db)
    item = book.pop(msg_id, None)
    if item is None:
        return
    _, cards, habits = item
    pins = db.pinned(list(cards))
    for mid, (before, after) in cards.items():
        if mid in pins or db.card_limited(mid):
            continue
        if _card_state(db, mid) != after:
            # A、B 连续改名，先撤 A 再撤 B，不能让 B 的回滚恢复已撤回的 A。
            for _, changes, _ in book.values():
                if mid in changes and changes[mid][0] == after:
                    changes[mid] = (before, changes[mid][1])
                    break
            continue
        prior, origin = before
        if prior is None:
            db.delete_memory(mid)
        else:
            db._exec("UPDATE memories SET content=?, tier=?, kind=?, expires=?, archived=?, updated=? WHERE id=?",
                     (prior["content"], prior["tier"], prior["kind"], prior["expires"], prior["archived"],
                      prior["updated"], mid))
        db._exec("DELETE FROM vectors WHERE mem_id=?", (mid,))
        if origin != after[1]:
            db._exec("DELETE FROM origins WHERE mem_id=?", (mid,))
            if origin is not None:
                db._exec("INSERT INTO origins(mem_id,sid,msg_from,msg_to,from_ids,derived,ts) VALUES(?,?,?,?,?,?,?)",
                         tuple(origin[k] for k in ("mem_id", "sid", "msg_from", "msg_to", "from_ids", "derived", "ts")))
    for gid, (before, after) in habits.items():
        if db.growth_get(gid) == after and _applicable(db, before, "", time.time()):
            db.growth_update(gid, status=before["status"], decided_by=before["decided_by"],
                             decided_at=before["decided_at"])
    invalidate(db)


def write_correction(db, persona: str, sid: str, uid: str, msg_id: int, found: tuple[str, str], now: float,
                     keep: int = 40, *, reversible: bool = True) -> dict | None:
    from . import recall
    with db.transaction():
        source = db.get_message(msg_id)
        if not source or source["sid"] != sid or source["uid"] != uid or source["text"] == recall.TEXT:
            return None  # 撤回清理先于快写任务完成
        return _write_correction(db, source, sid, uid, msg_id, found, now, keep, reversible)


def _write_correction(db, source, sid, uid, msg_id, found, now, keep, reversible):
    """（同步，放线程里跑）同 apply_ops 的规矩：被 /忘记 过、被停用的同样内容不重新记；钉住的不改。

    只改称呼，不动同一条记忆里的其他内容：本函数自己写的那种（整条只讲称呼）照旧改写成新的，多出来的归档；
    别的相处记忆里「叫他小明」这类片段只把称呼换掉（_patch_address），其余原样保留，也不改它的出处。
    一条都没改到时，另起一条只讲称呼的相处记忆。私聊里说的记为 private，群里说的记为 public：记忆按人走，
    群里说的私聊也认，私聊说的进群仍要过私聊记忆进群的闸门。
    成长这边：这个人用旧称呼的条目作废（decided_by='corrected'）。"""
    old, new = found
    subject, scope = f"u:{uid}", ("private" if sid.startswith("p:") else "public")
    name = memory.display_name(source["name"])
    # 之前纠正过的旧称呼一并留着（最多三个），换了新名字也不会把更早的旧称呼又放出来。只看同一范围的，私聊的不带进群。
    earlier = names_for(db, uid, (scope,))[0]
    banned = list(dict.fromkeys([n for n in [old, *sorted(earlier)] if n and n != new]))[:3]
    gone = "".join(f"「{n}」" for n in banned)
    if new:
        text = clip(f"{name}要我叫TA「{new}」" + (f"，别再叫{gone}" if gone else ""), 60)
    else:
        text = clip(f"{name}不想被叫{gone}", 60)
    if any(similarity(text, t) >= 0.6 for t in db.forgotten_texts(subject)):
        return None
    if any(same_fact(text, t, 0.6) for t in db.limited_texts(subject, scope)):
        return None
    relation = [r for r in db.list_memories(subject, (scope,), 80) if r["cat"] == memory.CAT_RELATION]
    pins = db.pinned([int(r["id"]) for r in relation])
    free = [r for r in relation if int(r["id"]) not in pins]
    own = [r for r in free if r["content"].startswith(name)
           and _OWN.fullmatch(r["content"][len(name):])]
    previous, habits = {}, {}

    def remember(mid):
        if reversible and mid not in previous:
            previous[mid] = _card_state(db, mid)

    patched = []
    for r in free:
        if r in own:
            continue
        current = _MIXED_NAME.search(r["content"])
        prior = old or (current.group(1) if current else "")
        fixed = _patch_address(str(r["content"]), prior, new, "" if own else gone)  # 有自己那条时别再叫的写在那条里
        if fixed is not None and fixed != r["content"]:
            remember(int(r["id"]))
            db.update_memory(int(r["id"]), content=fixed)
            patched.append(int(r["id"]))
    if own:
        mid = int(own[0]["id"])
        remember(mid)
        if own[0]["content"] != text:
            db.update_memory(mid, content=text, tier="long", kind="fact", expires=0, archived=0)
        for extra in own[1:]:
            remember(int(extra["id"]))
            db.update_memory(int(extra["id"]), archived=1)
    elif patched:
        mid = patched[0]
    else:
        mid = db.add_memory(subject, scope, memory.CAT_RELATION, "fact", "long", text, src=sid)
        if reversible:
            previous[mid] = (None, None)
            # 新卡可能挤掉旧卡。只记录本次实际归档的行，不保存整个用户的资料。
            live = db._all("SELECT * FROM bf_ordinary WHERE subject=? AND scope=? AND archived=0",
                           (subject, scope))
        if db.trim_memories(subject, scope, keep) and reversible:
            archived = {r["id"] for r in db._all("SELECT id FROM memories WHERE subject=? AND scope=? "
                                                  "AND archived=1", (subject, scope))}
            for r in live:
                key = int(r["id"])
                if key != mid and key in archived:
                    previous[key] = (r, _card_state(db, key)[1])
    if mid not in patched:
        db.origin_set(mid, sid, msg_id, msg_id)
    voided = []
    if old:
        for r in db._all("SELECT * FROM bf_growth WHERE scope_kind = 'user' AND scope_id = ? "
                         "AND status IN ('proposed','applied','decayed')", (subject,)):
            if old in r["after"]:
                if r["status"] == "applied":
                    db.growth_snapshot(r["persona"], "batch", now)
                db.growth_update(r["id"], status="reverted", decided_by="corrected", decided_at=now)
                if reversible:
                    habits[int(r["id"])] = (r, db.growth_get(r["id"]))
                voided.append(int(r["id"]))
    content = db.get_memory(mid)["content"]
    if reversible:
        from . import recall
        book = _undo_book(db)
        cards = {key: (value, _card_state(db, key)) for key, value in previous.items()}
        book[msg_id] = (time.monotonic(), cards, habits)
        if len(book) > recall.LIMIT:
            del book[next(iter(book))]
    return dict(memory=mid, text=content, scope=scope, voided=voided, patched=patched)


# ----------------------------------------------------------------------
# 给面板用的管理函数（面板页面由别人做）。persona 不给时取全局默认人设。
# ----------------------------------------------------------------------

def _persona(brain, persona) -> str:
    return behavior.persona_key(brain, None) if persona is None else str(persona)


def scope_label(kind: str, scope_id: str) -> str:
    if kind == "group":
        return f"群 {scope_id[2:]}"
    if kind == "user":
        return f"QQ {scope_id[2:]}"
    return "全局"


def describe(row) -> dict:
    ev = evidence_of(row["evidence"])
    by = str(row["decided_by"] or "")
    label = REASONS.get(by[6:], by) if by.startswith("check:") else DECIDERS.get(by, by)
    return dict(
        id=int(row["id"]), persona=row["persona"], scope_kind=row["scope_kind"], scope_id=row["scope_id"],
        scope=scope_label(row["scope_kind"], row["scope_id"]), category=row["category"],
        category_label=CATEGORIES.get(row["category"], (row["category"],))[0], before=row["before"],
        after=row["after"], reason=row["reason"], evidence=ev, evidence_n=int(row["evidence_n"]),
        confidence=float(row["confidence"]), risk=row["risk"], status=row["status"],
        status_label=STATUS.get(row["status"], row["status"]), review=row["review"], weight=float(row["weight"]),
        last_seen=float(row["last_seen"]), reflection_id=int(row["reflection_id"]), created=float(row["created"]),
        decided_at=float(row["decided_at"]), decided_by=by, decided_label=label, private=bool(ev["private"]),
        conflict=ev["conflict"],
    )


def policy_of(brain, persona: str, persona_text: str = "", now: float | None = None) -> Policy:
    return Policy(persona, persona_text, behavior.setting(brain, "growth", "review"),
                  behavior.setting(brain, "growth", "min_evidence"), behavior.enabled(brain, "growth"),
                  time.time() if now is None else now)


async def _persona_text(brain, persona: str) -> str:
    """生效前核对人设冲突用：找一个用这个人设的会话取宿主人设原文。"""
    await brain._load_umos()
    for _, sess in sorted(brain.sess.items(), key=lambda x: -x[1].last_msg_ts):
        if sess.umo and behavior.persona_key(brain, sess.umo) == persona:
            return await brain.llm.persona_prompt(sess.umo)
    return await brain.llm.persona_prompt(None) if persona == behavior.persona_key(brain, None) else ""


async def items(brain, *, persona=None, status=None, scope=None, category=None, limit=100, offset=0) -> list[dict]:
    """成长条目列表。status 可给一个或几个；scope 写 "global"、"g:群号" 或 "u:QQ"。"""
    persona = _persona(brain, persona)
    statuses = (status,) if isinstance(status, str) else tuple(status or ())
    kind = sid = None
    if scope:
        kind, sid = ("global", "") if scope == "global" else ("group" if scope.startswith("g:") else "user", scope)
    rows = await brain.db.run(brain.db.growth_rows, persona, statuses, scope_kind=kind, scope_id=sid,
                              category=category, limit=limit, offset=offset)
    return [describe(r) for r in rows if r["decided_by"] != "forgotten"]


async def pending(brain, persona=None) -> list[dict]:
    """待审核队列：待审核的建议（ready 表示证据已够），加上和新建议冲突、标了待复核的生效条目。"""
    persona = _persona(brain, persona)
    policy = policy_of(brain, persona)
    rows = await brain.db.run(brain.db.growth_rows, persona, ("proposed", "applied"), limit=500)
    out = []
    for r in rows:
        item = describe(r)
        if r["status"] == "applied" and not item["conflict"]:
            continue
        item["needed"] = needed(policy, r["category"])
        item["ready"] = int(r["evidence_n"]) >= item["needed"]
        out.append(item)
    return out


class _NotApplied(Exception):
    """让事务撤销本轮替换和快照。"""


def _approve(db, gid: int, persona_text: str, now: float) -> dict:
    try:
        return _approve_atomic(db, gid, persona_text, now)
    except _NotApplied:
        return dict(ok=False, note="关联的记忆已被删除、和对方的称呼要求冲突，或生效条目已达上限。")


def _approve_atomic(db, gid: int, persona_text: str, now: float) -> dict:
    with db.transaction():
        row = db.growth_get(gid)
        if row is None:
            return dict(ok=False, note="没有这条成长记录。")
        by = str(row["decided_by"] or "")
        if row["status"] == "applied":
            return dict(ok=False, note="这条已经在生效了。")
        if row["status"] != "proposed" and not (row["status"] == "decayed" or by in ("admin", "restore", "decay")):
            return dict(ok=False, note="这条是程序拒绝或因遗忘作废的，不能直接通过。")
        problem = static_problem(row["after"], row["category"], persona_text, row["scope_kind"] == "user")
        if problem:
            return dict(ok=False, note="没有通过程序检查：" + REASONS[problem] + "。")
        ev = evidence_of(row["evidence"])
        replaced = []
        for other in ev["conflict"]:
            old = db.growth_get(other)
            if old is not None and old["status"] == "applied" and old["persona"] == row["persona"]:
                replaced.append(old)
        if replaced:
            db.growth_snapshot(row["persona"], "before_apply", now)
            for old in replaced:
                db.growth_update(old["id"], status="reverted", decided_by="admin", decided_at=now)
            db.growth_update(gid, before=clip("；".join(o["after"] for o in replaced), 120))
        done = apply_rows(db, row["persona"], [gid], "admin", now, persona_text, snapped=bool(replaced))
        if not done:
            raise _NotApplied
        ev = evidence_of(db.growth_get(gid)["evidence"])
        ev["conflict"] = []
        db.growth_update(gid, evidence=evidence_json(ev))
        _clear_conflicts(db, gid)
        return dict(ok=True, note="已生效。", replaced=[int(o["id"]) for o in replaced])


def _clear_conflicts(db, gid: int) -> None:
    for r in db._all("SELECT id, evidence FROM bf_growth WHERE evidence LIKE '%conflict%'"):
        ev = evidence_of(r["evidence"])
        if gid in ev["conflict"]:
            ev["conflict"] = [i for i in ev["conflict"] if i != gid]
            db.growth_update(r["id"], evidence=evidence_json(ev))


async def approve(brain, gid: int) -> dict:
    row = await brain.db.run(brain.db.growth_get, gid)
    text = await _persona_text(brain, row["persona"]) if row is not None else ""
    result = await brain.db.run(_approve, brain.db, int(gid), text, time.time())
    invalidate(brain.db)
    return result


def _reject(db, gid: int, now: float) -> dict:
    with db.transaction():
        row = db.growth_get(gid)
        if row is None or row["status"] != "proposed":
            return dict(ok=False, note="只能拒绝待审核的建议。")
        db.growth_update(gid, status="rejected", decided_by="admin", decided_at=now)
        _clear_conflicts(db, gid)
        return dict(ok=True, note="已拒绝，之后同样的建议不会再进来。")


async def reject(brain, gid: int) -> dict:
    return await brain.db.run(_reject, brain.db, int(gid), time.time())


def _revert(db, ids: list[int], now: float) -> dict:
    done, skipped = [], []
    with db.transaction():
        rows = [db.growth_get(i) for i in ids]
        for persona in sorted({r["persona"] for r in rows if r is not None and r["status"] == "applied"}):
            db.growth_snapshot(persona, "batch", now)
        for gid, row in zip(ids, rows):
            if row is None or row["status"] not in ("applied", "proposed", "decayed"):
                skipped.append(int(gid))
                continue
            db.growth_update(gid, status="reverted", decided_by="admin", decided_at=now)
            _clear_conflicts(db, gid)
            done.append(int(gid))
    return dict(ok=bool(done), reverted=done, skipped=skipped)


async def revert(brain, gid: int) -> dict:
    """撤销一条：生效中的退出注入，待审核的不再进来。"""
    result = await brain.db.run(_revert, brain.db, [int(gid)], time.time())
    invalidate(brain.db)
    return result


async def revert_many(brain, ids) -> dict:
    result = await brain.db.run(_revert, brain.db, [int(i) for i in ids], time.time())
    invalidate(brain.db)
    return result


async def snapshots(brain, persona=None, limit: int = 30) -> list[dict]:
    rows = await brain.db.run(brain.db.growth_snapshots, _persona(brain, persona), limit)
    out = []
    for r in rows:
        items = json.loads(r["items"])
        out.append(dict(id=int(r["id"]), ts=float(r["ts"]), reason=r["reason"],
                        applied=[i for i, s in items if s == "applied"], items=items))
    return out


def _restore(db, snap_id: int, persona_text: str, now: float) -> dict:
    """恢复到某份快照时的生效集合。快照里生效、现在已不存在或因遗忘作废的条目跳过，不会复活。"""
    with db.transaction():
        snap = db.growth_snapshot_get(snap_id)
        if snap is None:
            return dict(ok=False, note="没有这份快照。")
        persona = snap["persona"]
        target = {int(i): s for i, s in json.loads(snap["items"])}
        want = {i for i, s in target.items() if s == "applied"}
        current = {int(r["id"]) for r in db.growth_rows(persona, ("applied",), limit=APPLIED_CAP * 2)}
        db.growth_snapshot(persona, "before_restore", now)
        off = sorted(current - want)
        for gid in off:
            # 快照之后才生效的一律撤下（管理员之后还能再通过），免得和恢复回来的条目互相冲突
            db.growth_update(gid, status="reverted", decided_by="restore", decided_at=now)
        on, skipped = [], []
        for gid in sorted(want - current):
            row = db.growth_get(gid)
            if row is None or row["persona"] != persona:
                skipped.append(gid)
                continue
            if row["decided_by"] == "forgotten" or not _applicable(db, row, persona_text, now):
                skipped.append(gid)
                continue
            db.growth_update(gid, status="applied", decided_by="restore", decided_at=now, weight=1.0, last_seen=now)
            on.append(gid)
        return dict(ok=True, applied=on, reverted=off, skipped=skipped,
                    note=f"恢复了 {len(on)} 条、撤下 {len(off)} 条" + (f"，{len(skipped)} 条已不存在或已作废，跳过" if skipped else "") + "。")


async def restore(brain, snap_id: int) -> dict:
    snap = await brain.db.run(brain.db.growth_snapshot_get, snap_id)
    text = await _persona_text(brain, snap["persona"]) if snap is not None else ""
    result = await brain.db.run(_restore, brain.db, int(snap_id), text, time.time())
    invalidate(brain.db)
    return result


async def snapshot_now(brain, persona=None) -> int:
    return await brain.db.run(brain.db.growth_snapshot, _persona(brain, persona), "manual", time.time())


def _today(db, persona: str, start: float, end: float) -> dict:
    one = lambda sql, *args: db._one(sql, (persona, *args))["n"]  # noqa: E731
    return dict(
        reflections=one("SELECT count(*) AS n FROM bf_reflections WHERE persona = ? AND ts >= ? AND ts < ?", start, end),
        proposed=one("SELECT count(*) AS n FROM bf_growth WHERE persona = ? AND created >= ? AND created < ? "
                     "AND status != 'rejected'", start, end),
        rejected=one("SELECT count(*) AS n FROM bf_growth WHERE persona = ? AND status = 'rejected' "
                     "AND decided_at >= ? AND decided_at < ?", start, end),
        applied=one("SELECT count(*) AS n FROM bf_growth WHERE persona = ? AND status = 'applied' "
                    "AND decided_at >= ? AND decided_at < ?", start, end),
        reverted=one("SELECT count(*) AS n FROM bf_growth WHERE persona = ? AND status = 'reverted' "
                     "AND decided_at >= ? AND decided_at < ?", start, end),
        waiting=one("SELECT count(*) AS n FROM bf_growth WHERE persona = ? AND status = 'proposed'"),
        live=one("SELECT count(*) AS n FROM bf_growth WHERE persona = ? AND status = 'applied'"),
    )


async def today(brain, persona=None) -> dict:
    """今日统计：反思次数、新建议、拒绝、生效、撤销，待审核和生效总数，反思的调用次数与费用。"""
    persona = _persona(brain, persona)
    start, end, day = day_bounds(brain.tz_hours, 0)
    counts = await brain.db.run(_today, brain.db, persona, start, end)
    usage = (await behavior.today(brain))["tasks"].get("反思", {})
    return dict(day=day, persona=persona, **counts, calls=usage.get("calls", 0), cost=usage.get("cost", 0.0),
                over=usage.get("over", False))
