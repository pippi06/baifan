"""本机字面记忆试查。先限制可见范围，再复用聊天的卡片与群事件检索。"""

import time

from ..core import behavior, memory
from ..core.identity import ACCOUNT_ID as _NUMBER, SESSION_ID as _SESSION
from ..core.db import _parent_ids, origin_graph
from ..core.chat import budget as budgeting
from ..core.chat.language import ASK_MEMORY, BRACKETS, scene_depth
from ..core.chat.prompt_budget import _QUOTED
from ..core.chat.prompt_scene import _just_talked, _own_earlier
from ..core.route_policy import permitted
from ..core.search_reply import compact_history
from ..core.util import bigrams, cued
from .common import PanelError, redact
from .memories import _FROM, _SELECT, _integer, _item

_UNAVAILABLE = "请从可用会话和发言人列表中重新选择。"
_PAGE = {"q", "page", "size"}
_KEYS = {
    "probe_sessions": _PAGE | {"type"},
    "probe_members": _PAGE | {"sid"},
    "probe": {"sid", "uid", "text", "mode", "private_only"},
}


def known_session(db, sid: str) -> bool:
    """不从姓名、ID 或名单推测真实会话。调用者另行校验名单和权限。"""
    if not isinstance(sid, str) or not _SESSION.fullmatch(sid):
        return False
    return db._one(
        "SELECT 1 FROM messages WHERE sid=? AND is_bot=0 AND (sid LIKE 'g:%' OR sid='p:'||uid) LIMIT 1",
        (sid,),
    ) is not None


def _allowed(brain, policy, sid):
    if not isinstance(sid, str) or not _SESSION.fullmatch(sid):
        return False
    key = sid[2:]
    if sid.startswith("g:"):
        return brain.group_allowed(key) and permitted(policy, "groups", key) is True
    return brain.private_allowed() and permitted(policy, "people", key) is True


def _list(brain, policy, data, members):
    """成员和昵称都来自本会话最后一次非机器人发言，避免串入其他群名片。"""
    page = _integer(data.get("page", 1), 1_000_000)
    size = _integer(data.get("size", 30), 50)
    query = data.get("q", "")
    kind = data.get("type", "all")
    if kind not in ("groups", "people", "all") or not isinstance(query, str) or len(query) > 80 or "\0" in query:
        raise PanelError("请选择会话类型，搜索内容限 80 字。")
    query = query.strip().casefold()
    if members:
        sid = data["sid"]
        if not sid.startswith("g:"):
            raise PanelError(_UNAVAILABLE)
        sql = "SELECT MAX(id) FROM messages WHERE sid=? AND is_bot=0 GROUP BY uid"
        args = (sid,)
    else:
        sql = "SELECT MAX(id) FROM messages WHERE is_bot=0 AND (sid LIKE 'g:%' OR sid='p:'||uid) GROUP BY sid"
        args = ()
    rows = brain.db._all(f"SELECT sid,uid,name FROM messages WHERE id IN ({sql}) ORDER BY id DESC", args)
    found = []
    for row in rows:
        sid, uid = row["sid"], row["uid"]
        if members:
            if not _NUMBER.fullmatch(uid):
                continue
            item = {"uid": uid, "name": redact(row["name"])[:80]}
        else:
            group = sid.startswith("g:")
            if kind != "all" and group != (kind == "groups"):
                continue
            if not _allowed(brain, policy, sid):
                continue
            if group:
                name = brain._gnames.get(sid[2:]) or policy["groups"].get(sid[2:], {}).get("name")
            else:
                name = row["name"]
            item = {"sid": sid, "name": redact(name)[:80]}
        if not query or query in (uid if members else sid).casefold() or query in item["name"].casefold():
            found.append(item)
            if len(found) > page * size:
                break
    return dict(items=found[(page-1)*size:page*size], page=page, size=size, more=len(found) > page*size)


class _VisibleCards:
    """给真实检索函数提供收窄后的只读数据，不申请向量、不更新访问状态。"""

    def __init__(self, rows, db=None):
        self.rows, self._db = rows, db

    def vec_get(self, ids, model):
        allowed = {r["id"] for r in self.rows}
        return self._db.vec_get([i for i in ids if i in allowed], model)

    def list_memories(self, subject, scopes, limit):
        return [r for r in self.rows if r["subject"] == subject and r["scope"] in scopes][:limit]

    def pinned(self, ids):
        return {r["id"] for r in self.rows if r["pin_ts"] is not None and r["id"] in ids}

    def has_forgotten(self):
        return self._db.has_forgotten() if self._db is not None else False

    def forgotten_members(self, sid):
        return self._db.forgotten_members(sid) if self._db is not None else set()

    def forgotten_rows(self, subject):
        return self._db.forgotten_rows(subject) if self._db is not None else []

    def survives(self, row, gone):
        return self._db is None or self._db.survives(row, gone)

    def forgotten_texts(self, subject):
        return self._db.forgotten_texts(subject) if self._db is not None else []


def probe_words(brain, sid, text):
    """算向量用的那句话：和正式聊天一样，叫她的称呼和方括号标注不算。"""
    if sid.startswith("g:"):
        for name in brain.bot_names():
            text = text.replace(name, "")
        return text
    return BRACKETS.sub("", text).strip()


def _just_said(brain, sid, uid, gid):
    """群里刚才最后三句。正式聊天找群里旧事、话离不开前文时，会连它们一起拿去勾。"""
    lines = max(brain.ci("context", "transcript_lines", 15, gid=gid, uid=uid), 0)
    if not gid or not lines or not brain.cb("context", "inject_transcript", True, gid=gid, uid=uid):
        return ""
    rows = brain._visible_history(brain.db.recent_messages(sid, lines + 2)[-lines:], uid)
    texts = [compact_history(r["text"]) if r["is_bot"] and r["text"] else r["text"] for r in rows]
    return " ".join([t for t in texts if str(t or "").strip()][-3:])


def _candidates(brain, sid, uid, with_private, now, exact=False):
    """不允许把别的群或无法拆清来源的合并摘要当作本会话来源。

    仅放行有明确的会话出处或管理员单独录入的条目。过期但已归档的只作解释。
    exact 时不按出处收窄：他在别的群留下的公开印象，正式聊天本来就会带上。
    """
    who = "u:" + uid
    clauses, args = [], []
    if sid.startswith("g:"):
        clauses.append("(m.subject=? AND m.scope='public' AND m.cat='event')")
        args.append(sid)
    scopes = "('public','private')" if with_private else "('public')"
    clauses.append(f"(m.subject=? AND m.scope IN {scopes} AND m.cat IN ('profile','relation','event'))")
    args.append(who)
    # 本人公开档案由管理员添加的可随人使用。群聊原始材料不跨群，私聊只跟本人。
    source = "CASE WHEN m.scope='private' THEN ? ELSE ? END"
    clauses_sql = " OR ".join(clauses)
    # 做梦会把被合并的条目归档。归档行只用于核验来源，不能成为新的聊天候选。
    sql = _SELECT + _FROM + f""" WHERE ({clauses_sql}) AND q.mid IS NULL
        AND (a.mid IS NULL OR (a.paused=0 AND (a.only_sid='' OR a.only_sid=?)))
        AND (? OR (m.src IN ('panel','dream') OR m.src=({source}))
             AND (o.sid IS NULL OR o.sid='' OR o.sid=({source})))
        ORDER BY m.updated DESC, m.id DESC"""
    sources = ("p:" + uid, sid if sid.startswith("g:") else None)
    rows = brain.db._all(sql, (*args, sid, int(exact), *sources, *sources))
    if brain.db.has_forgotten():
        # 与 _report_content 共用遗忘判断。合并一次筛选，不为每个过期条目重查群成员。
        checks = [{"sid": sid if r["subject"] == sid else "p:" + uid,
                   "text": r["content"], "row": r} for r in rows]
        rows = [x["row"] for x in brain._visible_history(checks, uid, cards=True)]
    # 只有全部来源都通过同一次权限、会话和遗忘过滤，才承认此条。
    blocked = () if exact else origin_graph(rows)[0]
    return [r for r in rows if r["id"] not in blocked and (not r["archived"] or 0 < r["expires"] <= now)]


def _evidence(brain, row):
    """不回传未经核对的原话。只给出同会话、记录区间内最早的相关消息编号。"""
    label = "玩笑标记，" if row["kind"] == "joke" else ""
    parents = _parent_ids(row["from_ids"])
    if parents:
        kind = "做梦整理" if row["src"] == "dream" else "归纳整理"
        label += f"{kind}，已核对 {len(parents)} 条直接来源及上游记录。"
    if row["src"] == "panel" and not row["origin_sid"]:
        return label + "管理员添加，无原话。"
    first, last = row["msg_from"], row["msg_to"]
    if not first or not last or not 0 < first <= last or not row["origin_sid"]:
        return label + "未记录原话范围，无法确认说话人。"
    who = row["subject"][2:] if row["subject"].startswith("u:") else ""
    records = brain.db.messages_between(row["origin_sid"], first, last, 200)
    words = bigrams(row["content"])
    for msg in brain._visible_history(records, who):
        if msg["is_bot"] or (who and msg["uid"] != who) or not cued(words, msg["text"]):
            continue
        if not _NUMBER.fullmatch(msg["uid"]):
            continue
        author = "本人" if who else f"群成员 {msg['uid']}"
        return label + f"来源范围内{author}的相关发言 #{msg['id']}，仅供核对。"
    author = "本人" if who else "群成员"
    return label + f"在来源范围前 200 条中未找到{author}的相关原话。"


def _simulate(brain, policy, data, probe=None, exact=False):
    uid, sid = data.get("uid"), data["sid"]
    mode, text, private_only = data.get("mode", "direct"), data.get("text"), data.get("private_only", False)
    if not isinstance(text, str) or not text.strip() or len(text) > 300 or "\0" in text:
        raise PanelError("请填入 1 到 300 字的试查问题。")
    if not isinstance(uid, str) or not _NUMBER.fullmatch(uid):
        raise PanelError(_UNAVAILABLE)
    person = brain.db._one(
        "SELECT name FROM messages WHERE sid=? AND uid=? AND is_bot=0 ORDER BY id DESC LIMIT 1", (sid, uid))
    group = sid.startswith("g:")
    if person is None or (not group and (sid != "p:" + uid or mode != "direct")):
        raise PanelError(_UNAVAILABLE)
    if mode not in ("direct", "mention", "chime") or type(private_only) is not bool:
        raise PanelError("试查场景或对照选项无效。")
    enabled = brain.cb("memory", "enabled", True)
    # 缺省值与设置表、正式聊天一致（关闭）
    open_private = brain.cb("memory", "private_in_group", False)
    own = "p:" + uid
    with_private = not group or (mode == "direct" and open_private and not private_only
                                 and _allowed(brain, policy, own) and known_session(brain.db, own))
    scope = "「私下说的事，群里也记得」当前" + ("开启。" if open_private else "关闭。")
    if not group:
        scope += "本人私聊，可用本人的私聊记忆。"
    elif mode != "direct":
        scope += ("他人提到时" if mode == "mention" else "主动插话时") + "只查公开记忆。"
    elif private_only:
        scope += "本次按私聊记忆仅私聊可用进行对照，未修改设置。"
    elif open_private:
        scope += "本人直接对话时仅在私聊也获准并可核实时纳入该人的私聊记忆。"
    else:
        scope += "本次只查公开记忆。"

    now = time.time()
    query = text.strip() if group else BRACKETS.sub("", text).strip()
    tight = not (mode != "chime" and ASK_MEMORY.search(text))
    from contextlib import nullcontext
    from ..core.chat.round_settings import ReplySettings, use_settings
    gid = sid[2:] if group else ""
    ctx = use_settings(ReplySettings.capture(brain, gid, uid)) if hasattr(brain, "config") else nullcontext()
    with ctx:
        limit = 3 if mode == "mention" else max(0, brain.ci("memory", "card_limit", 6))
        group_limit = max(0, brain.ci("memory", "group_limit", 4))
        # 群聊开着动态预算和缓存优化时，自动带的条数随预算收紧，与 prompt_scene 一致。明确追问旧事时放宽。
        budget = max(0, brain.ci("context", "budget_tokens", 0)) if hasattr(brain, "config") else 0
        relations = most = None
        said, context, earlier = query, query, ""
        words = BRACKETS.sub("", probe_words(brain, sid, said)).strip() if group else said
        depth = scene_depth(words, unprompted=mode == "chime", recall=not tight, follow=(
            exact and group and mode == "direct" and len(words) <= 6 and _just_talked(brain.db, sid, uid, now, set())))
        if exact and (just := _just_said(brain, sid, uid, gid)):
            context = said + " " + just
        if group and budget and getattr(brain, "cache_active", False) and depth != "wide":
            most = None if mode == "mention" else limit
            _, cards, events = budgeting.scene_limits(budget)
            limit = min(3, max(cards, 1)) if mode == "mention" else min(limit, cards)
            group_limit, relations = min(group_limit, events), budgeting.RELATIONS
            query = words  # 与正式聊天一致：叫她的称呼和方括号标注不拿来勾
            if depth == "tight" or not exact:
                context = words
            if exact and mode != "mention":
                before = brain._visible_history(_own_earlier(brain.db, sid, uid, now, set()), uid)
                earlier = "\n".join([words, *(BRACKETS.sub("", _QUOTED.sub("", str(r["text"] or ""))) for r in before)]) if before else ""
    candidates = _candidates(brain, sid, uid, with_private, now, exact)
    active, expired = [], []
    for r in candidates:
        (expired if 0 < r["expires"] <= now else active).append(r)
    source = _VisibleCards(active, brain.db)
    sims = probe.sims(source, active) if probe else {}
    cue = query if tight else None
    # 没收紧条数时，正式聊天给记忆排先后也看刚才那几句；提到别人时连勾都看。
    person_words = context if mode == "mention" or group and relations is None else query
    if mode == "mention" and tight:
        cue = context
    window = {r["id"] for r in source.list_memories("u:" + uid, ("public", "private"), 100)}
    if group:
        window.update(r["id"] for r in source.list_memories(sid, ("public",), 150))

    # 同一份已过滤的候选，按线上函数查一次实际结果和一次放宽条数后的候选集。
    def select(person_limit, event_limit, ways=None, strict=relations is not None):
        if not enabled:
            return []
        # 与正式聊天相同：群里私下的只按本人这句话筛，泛问也不放宽
        def cards(words):
            return memory.recall_card(source, uid, with_private, words, person_limit, cue, mode != "mention", probe,
                                      own=query if group and with_private else None,
                                      relation_private=not group and behavior.enabled(brain, "growth"),
                                      relations=ways if mode != "mention" else None,
                                      most=most if ways is not None else None, strict=strict)
        rows = cards(person_words)
        if earlier and ways is not None and not any(r["cat"] != memory.CAT_RELATION for r in rows):
            rows = cards(earlier)  # 这句什么都没勾到：再看他自己刚说的一两句
        if group:
            rows += memory.recall_group(source, sid[2:], context, event_limit, probe, uid=uid, strict=strict)
        return rows

    selected = select(limit, group_limit, relations)
    matches = {r["id"] for r in select(100, 150)}
    chosen = {r["id"] for r in selected}
    pending = [r for r in active if r["id"] not in chosen] + expired
    local_name = redact(person["name"])[:80] or "QQ " + uid
    forgotten = brain.db.forgotten_rows("u:" + uid)

    def explain(row, rank):
        item = _item(row, brain)
        if item["subject"] == "u:" + uid:
            item["name"] = local_name
        event = item["subject"] == sid
        bound = group_limit if event else limit
        if rank:
            if probe and probe.hit(sims.get(row["id"], -1)):
                reason = "语义接近 · 相似度 %.3f" % sims[row["id"]]
            elif event:
                reason = "群事件与问题有共同字词"
            elif tight and mode != "mention" and row["cat"] == memory.CAT_RELATION and row["scope"] == "public":
                reason = "公开的相处方式，优先提供"
            elif tight or (group and row["scope"] == "private"):
                reason = "与问题有相关字词"
            else:
                reason = "明确追问记忆，放宽字面筛选"
            if item["pinned"]:
                reason += " · 已钉住"
        elif 0 < row["expires"] <= now:
            reason = "已过期"
        elif not enabled:
            reason = "记忆功能已关闭"
        elif not bound:
            reason = ("当前预算档位不自动带群事件" if event and relations is not None else
                      "群事件条数设置为 0" if event else "人物记忆条数设置为 0")
        elif row["id"] not in window:
            reason = "超出最近 150 条群事件" if event else "超出最近 100 条人物记忆"
        elif forgotten and not brain.db.survives(row, forgotten):
            reason = "本人已要求遗忘"
        elif row["id"] in matches:
            way = relations is not None and mode != "mention" and not event and row["cat"] == memory.CAT_RELATION
            reason = (f"相处方式自动只带 {relations} 条" if way else
                      f"超出{'群事件' if event else '人物记忆'}上限 {bound} 条")
        else:
            reason = "没有匹配到相关字词"
        if row["archived"]:
            item["version"] = ""
        return dict(item, evidence=_evidence(brain, row), reason=reason, rank=rank, archived=bool(row["archived"]))

    notice = ("仅按这一句话在本地试查，不会发送或写入。仅查当前会话、手动档案和获准的本人私聊。"
              "做梦整理须逐级核实来源、主体和范围。未使用其他群、聊天上下文、群梗或向量，真实回复可能不同。")
    if exact:
        notice = ("取记忆的办法和真实回复一样，会参考这里刚才的几句话，不会发送或写入。"
                  "没算进来的有：引用、连发合并、群梗，以及当轮预算不够时的裁剪。"
                  + ("真实回复还会按意思找，这次只按了字面。" if not probe and brain.embed.usable() else ""))
    if probe and not exact:
        notice = ("已按语义和字面一起试查。使用本机可见索引，未建索引的记录只按字面。"
                  "只把输入的问题用于嵌入检索，不会写入聊天。")
    if relations is not None and mode == "direct" and not exact:
        notice += "正式聊天这句没勾到时，还会参考他自己刚说的一两句。"
    if not enabled:
        notice = "记忆功能已关闭。" + notice
    return dict(selected=[explain(r, i) for i, r in enumerate(selected, 1)],
                skipped=[explain(r, 0) for r in pending[:30]], more=len(pending) > 30,
                scope=scope, notice=notice)


def inspect_memory(brain, data, *, probe=None, exact=False):
    """已通过面板会话校验。名单无法读取时不放行。exact 给「她会想起什么」用：和真实回复同一套取法。
    竞技场、实验室会把结果交给别的模型，仍只用核实过出处的。"""
    action = data["action"]
    if data.keys() - _KEYS[action] - {"session", "action"}:
        raise PanelError("试查包含不支持的字段。")
    policy = brain._read_policy(brain._route_path)
    if policy is None:
        raise PanelError("未能核对会话名单，请检查分流状态。", "unavailable")
    if action != "probe_sessions":
        sid = data.get("sid")
        if not _allowed(brain, policy, sid) or not known_session(brain.db, sid):
            raise PanelError(_UNAVAILABLE)
    if action == "probe":
        result = _simulate(brain, policy, data, probe, exact)
    else:
        result = _list(brain, policy, data, action == "probe_members")
    # 后台名单和聊天库的锁相互独立。查询期间管理员撤销权限时，丢弃本次结果。
    if brain.closed or brain.db._closing or policy != brain._read_policy(brain._route_path):
        raise PanelError("会话状态已变化，请重新选择。", "conflict")
    return result
