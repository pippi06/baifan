"""按来源隔离的记忆图、卡片限制和向量维护。无模型读取和有成本的请求分开。"""
import hmac
import time

from ..core.identity import SESSION_ID as _SID, USER_SUBJECT as _UID
from ..core.db import origin_graph, _parent_ids
from ..core.recollection import card_event
from .common import PanelError, redact
from .memories import (_FROM, _SELECT, _ONE, _item, _checked, _ready, _REVISION_KEY)
from .probe import _list, inspect_memory, probe_words

_OPERATIONS = {
    "atlas_view": {"sid", "q", "page", "type"},
    "atlas_detail": {"id", "version"},
    "atlas_rule": {"id", "version", "op", "confirm"},
    "atlas_index": set(),
    "atlas_job": {"op", "revision", "confirm"},
    "atlas_probe": {"sid", "uid", "text", "mode", "private_only", "confirm", "revision"},
}
_UNAVAILABLE = "不能读取此来源。请重新选择获准的会话。"
_EVENT = {"speaker": "本人对话", "group": "群事件", "mentioned": "被提到", "edit": "管理员修正",
          "limit": "缩小使用范围", "follow": "恢复跟随", "pause": "暂停召回", "resume": "恢复召回"}


def _restrict(row):
    """允许的额外范围只取已有来源或本人私聊，不把私密卡片发布到群。"""
    subject = row["subject"]
    if not _UID.fullmatch(subject):
        return ""
    if row["scope"] == "private":
        return "p:" + subject[2:]
    source = row["origin_sid"] or row["src"]
    if source.startswith("g:") and _SID.fullmatch(source):
        return source
    return ""


def _detail_item(brain, row):
    item = _item(row, brain)
    # 卡片可能从全局搜索或某群进入，不把来自其他群或私聊的新昵称塞回详情。
    if _UID.fullmatch(row["subject"]):
        uid = row["subject"][2:]
        name = None
        sid = item["src"]
        if ((row["scope"] == "public" and sid.startswith("g:")) or
                (row["scope"] == "private" and sid == "p:" + uid)):
            name = brain.db._one("SELECT name FROM messages WHERE sid=? AND uid=? AND is_bot=0 "
                                 "ORDER BY id DESC LIMIT 1", (sid, uid))
        item["name"] = (redact(name["name"])[:50] if name else "") or ("QQ " + uid)
    return item


def _details(brain, data):
    db = brain.db
    row = _checked(db, data.get("id"), data.get("version"))
    mid = row["id"]
    item = _detail_item(brain, row)
    stats = db._one("SELECT * FROM bf_card_stats WHERE mid=?", (mid,))
    # 只给管理员展示时间与动作。没有另一个会话的发言、身份、截图或提示词。
    events = [{"ts": x["ts"], "label": _EVENT.get(x["kind"], "带入背景")}
              for x in db._all("SELECT ts,kind FROM bf_card_events WHERE mid=? ORDER BY id DESC LIMIT 20", (mid,))]
    return dict(item=item, target=_restrict(row), editable=row["cat"] not in ("style", "meme"),
                uses=stats["uses"] if stats else 0, last=stats["last_ts"] if stats else 0, events=events)


def _rule(brain, data):
    db = brain.db
    row = _checked(db, data.get("id"), data.get("version"))
    mid = row["id"]
    op = data.get("op")
    if row["cat"] in ("style", "meme"):
        raise PanelError("群梗和句式请到群学习里管理。")
    if op not in ("pause", "resume", "limit", "follow"):
        raise PanelError("请选择记忆操作。")
    paused, sid = bool(row["paused"]), row["only_sid"] or ""
    if op in ("pause", "resume"):
        paused = op == "pause"
    else:
        sid = _restrict(row) if op == "limit" else ""
        if not sid and op == "limit":
            raise PanelError("无法核实对应来源，请改用暂停召回。")
    if paused == bool(row["paused"]) and sid == (row["only_sid"] or ""):
        raise PanelError("状态已变化，请重新查看。", "conflict")
    db._exec("INSERT INTO bf_card_rules(mid,paused,only_sid,revision) VALUES(?,?,?,1) "
             "ON CONFLICT(mid) DO UPDATE SET paused=excluded.paused, only_sid=excluded.only_sid, "
             "revision=revision+1", (mid, int(paused), sid))
    if sid or paused:
        db._exec_count("DELETE FROM vectors WHERE mem_id=?", (mid,))
    card_event(db, mid, time.time(), op)
    return dict(item=_detail_item(brain, db._one(_ONE, (mid,))), message="已" + _EVENT[op])


def _view(brain, data):
    policy = brain._read_policy(brain._route_path)
    if policy is None:
        raise PanelError(_UNAVAILABLE, "unavailable")
    # 星图不把不同群、私聊和手工添加的公共资料放在同一张图上。
    kind = data.get("type", "groups")
    if kind not in ("groups", "people", "manual"):
        raise PanelError(_UNAVAILABLE)
    sid = data.get("sid", "")
    if not isinstance(sid, str):
        raise PanelError(_UNAVAILABLE)
    if kind == "manual":
        choices = dict(items=[dict(sid="manual", name="手动公开档案")], page=1, more=False)
    else:
        choices = _list(brain, policy, {"type": kind, "size": 50, "page": data.get("page", 1),
                                       "q": data.get("q", "")}, False)
    opts = {s["sid"]: s["name"] for s in choices["items"]}
    sid = sid or next(iter(opts), "")
    if sid and sid not in opts:
        raise PanelError(_UNAVAILABLE)
    items = []
    if sid:
        items = _cards(brain, sid, opts[sid])
    if brain.closed or policy != brain._read_policy(brain._route_path):
        raise PanelError("会话权限发生变化，请重新选择。", "conflict")
    return dict(options=choices, sid=sid, items=items[:500], more=len(items) > 500, now=time.time())


def _cards(brain, sid, title):
    db = brain.db
    if sid == "manual":
        where, args = ("m.scope='public' AND m.subject LIKE 'u:%' AND m.src='panel' "
                       "AND coalesce(o.sid,'')=''", ())
    elif sid.startswith("g:"):
        where, args = ("""m.scope='public' AND (m.subject=? OR m.subject LIKE 'u:%') AND
             ((m.src=? AND coalesce(o.sid,?) IN ('',?)) OR (o.sid=? AND m.src IN ('dream','panel',''))
               OR (m.subject=? AND m.src='panel' AND coalesce(o.sid,'')=''))""", (sid,) * 6)
    else:
        where, args = ("""m.scope='private' AND m.subject=? AND m.src IN (?,'panel','dream','')
                          AND coalesce(o.sid,'') IN ('',?)""", ("u:" + sid[2:], sid, sid))
    rows = db._all(_SELECT + _FROM + " WHERE " + where + " AND q.mid IS NULL "
                   "AND m.cat NOT IN ('style','meme') ORDER BY m.updated DESC,m.id DESC LIMIT 2400", args)
    if db.has_forgotten():
        checks = [{"sid": "p:" + r["subject"][2:] if _UID.fullmatch(r["subject"]) else sid,
                   "text": r["content"], "row": r} for r in rows]
        rows = [r["row"] for r in brain._visible_history(checks, cards=True)]
    missing, _ = origin_graph(rows)
    names = {}
    if sid != "manual":
        for x in db._all("SELECT uid,name FROM messages WHERE id IN "
                         "(SELECT max(id) FROM messages WHERE sid=? AND is_bot=0 GROUP BY uid)", (sid,)):
            names[x["uid"]] = redact(x["name"])[:50]
    today = time.time()
    selected = [r for r in rows if r["id"] not in missing and not r["archived"]
                and (r["expires"] <= 0 or r["expires"] > today)
                and (r["subject"] == sid or _UID.fullmatch(r["subject"]))][:501]
    shown = {r["id"] for r in selected[:500]}
    results = []
    for row in selected:
        item = _item(row, brain)
        # 不使用其他会话更新的全局昵称。
        uid = row["subject"][2:]
        item["name"] = title or "群 " + uid if row["subject"] == sid else names.get(uid) or "QQ " + uid
        item["parents"] = [i for i in (_parent_ids(row["from_ids"]) or []) if i in shown]
        results.append(item)
    return results


def _revision(brain):
    model = brain.embed.model_key()
    raw = "|".join((model, brain.db.kv_get("atlas:pause"), brain.db.kv_get("atlas:epoch")))
    return hmac.digest(_REVISION_KEY, raw.encode(), "sha256").hex()


def _index(brain):
    emb, db = brain.embed, brain.db
    model = emb.model_key()
    ready, total = db.vec_counts(model)
    now = time.time()
    return dict(enabled=brain.cb("embed", "enabled", True), configured=bool(model),
                provider=redact(model.partition("|")[0])[:90], ready=ready if model else 0, total=total,
                paused=db.kv_get("atlas:pause") == "1", running=emb._backfill_lock.locked(),
                fallback=now < emb.paused_until, waiting=now < emb._bg_until, revision=_revision(brain),
                private=brain.cb("memory", "private_in_group", False), memory=brain.cb("memory", "enabled", True))


def _verify(brain, data):
    if data.get("revision") != _revision(brain):
        raise PanelError("模型或索引状态已变化，请刷新后再操作。", "conflict")


def _job(brain, data):
    _verify(brain, data)
    op = data.get("op")
    emb, db = brain.embed, brain.db
    if op not in ("pause", "resume", "rebuild"):
        raise PanelError("未知索引操作。")
    if op == "rebuild":
        if not emb.usable() or emb._backfill_lock.locked() or db.kv_get("atlas:pause") == "1":
            raise PanelError("请先确认已启用向量模型，待暂停解除且当前批次完成后重建。")
        # 只清除向量，不修改记忆、人设或可见范围。由已有的后台任务重新补算。
        db._exec_count("DELETE FROM vectors WHERE mem_id IN (SELECT id FROM bf_ordinary WHERE archived=0)")
    else:
        db.kv_set("atlas:pause", "1" if op == "pause" else "0")
    db.kv_set("atlas:epoch", str(time.time_ns()))
    return _index(brain)


async def atlas(brain, data):
    action, db = data["action"], brain.db
    if action not in _OPERATIONS or data.keys() - _OPERATIONS[action] - {"session", "action"}:
        raise PanelError("请核对记忆工具参数。")
    if action in ("atlas_rule", "atlas_job", "atlas_probe") and data.get("confirm") is not True:
        raise PanelError("此次操作需要确认。")
    if action == "atlas_probe":
        args = {k: v for k, v in data.items() if k not in ("confirm", "revision")}
        args["action"] = "probe"
        def inspect(probe=None):
            with db.serialized():
                _ready(brain)
                _verify(brain, data)
                return inspect_memory(brain, args, probe=probe, exact=True)
        # 发给嵌入模型的只有管理员手动输入的问题，记忆向量取自本地已有索引。
        await db.run(inspect)
        if not brain.embed.usable() or not brain.cb("memory", "enabled", True):
            raise PanelError("请确认记忆和向量模型都已启用，并检查冷却状态。")
        vec = await brain._probe(probe_words(brain, str(args.get("sid") or ""), args["text"]))
        if not vec:
            initial = await db.run(inspect)
            initial["notice"] = "本次未获得问题向量，已按字面匹配。若嵌入请求已发出，服务商仍可能计费。"
            return initial
        return await db.run(inspect, vec)

    def run():
        _ready(brain)
        with db.transaction():
            if action == "atlas_detail":
                return _details(brain, data)
            if action == "atlas_rule":
                return _rule(brain, data)
            if action == "atlas_view":
                return _view(brain, data)
            if action == "atlas_job":
                return _job(brain, data)
            return _index(brain)
    return await db.run(run)
