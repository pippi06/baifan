"""白饭·聊天的人物与群记忆。复用聊天数据库及遗忘规则。"""
import hmac
import json
import re
import secrets
import time

from ..core.memory import CAT_EVENT, GROUP_CATS, USER_CATS
from ..core.util import bigrams, clip, day_str, relevance, same_fact, similarity
from .common import PanelError, redact

_REVISION_KEY = secrets.token_bytes(32)
_CATEGORIES = {"profile": "档案", "relation": "相处", "event": "近况", "meme": "梗", "style": "语感"}
_VISIBLE = """m.archived = 0 AND (m.subject LIKE 'u:%' OR m.subject LIKE 'g:%')
              AND m.scope IN ('public', 'private')"""
_FROM = """FROM memories AS m
           LEFT JOIN bf_card_rules AS a ON a.mid=m.id
           LEFT JOIN pins AS k ON k.mem_id = m.id
           LEFT JOIN origins AS o ON o.mem_id = m.id
           LEFT JOIN bf_saying_derivatives AS q ON q.mid = m.id
           LEFT JOIN people AS p ON p.uid = substr(m.subject, 3) AND m.subject LIKE 'u:%'"""
_SELECT = """SELECT m.*, a.paused, a.only_sid, a.revision AS card_revision, k.ts AS pin_ts, o.sid AS origin_sid, o.ts AS origin_ts,
                    o.derived AS derived, o.msg_from, o.msg_to, o.from_ids, q.reason AS isolation, p.name AS nickname """
_ONE = _SELECT + _FROM + " WHERE " + _VISIBLE + " AND m.id = ?"
_CONFLICT = "这条记忆已变更或移除，请刷新后再操作。"


def _integer(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise PanelError("记忆编号或分页参数无效。")
    return value


def _version(row):
    # 内容迁移未必更新时间，钉住和来源也在其他表，不能只比对 updated。
    fields = [row[k] for k in row.keys() if k != "nickname"]
    return hmac.digest(_REVISION_KEY, json.dumps(fields, ensure_ascii=False).encode(), "sha256").hex()


def _item(row, brain):
    subject = row["subject"]
    sid = row["origin_sid"] or row["src"]
    src = sid if re.fullmatch(r"[gp]:(?:[0-9]+|[A-Za-z0-9]{32})", sid) else ""
    if subject.startswith("g:"):
        name = brain._gnames.get(subject[2:]) or "群 " + subject[2:]
    else:
        name = row["nickname"] or brain.names.get(subject[2:]) or "QQ " + subject[2:]
    source = "来源未记录"
    if src:
        source = ("私聊 " if src.startswith("p:") else "群聊 ") + src[2:]
    if row["src"] == "dream":
        source = "做梦整理" + (" · " + source if src else "")
    elif row["src"] == "panel" and not row["origin_ts"]:
        source = "控制台手动添加"
    if row["isolation"] == "saying":
        source += " · 来自群梗或句式，已暂停召回"
    elif row["isolation"] == "missing":
        source += " · 来源缺失或无法核实，已暂停召回"
    content = redact(row["content"])
    return {
        "paused": bool(row["paused"]), "only_sid": row["only_sid"] or "",
        "id": row["id"], "subject": subject, "name": redact(name)[:80],
        "category": _CATEGORIES.get(row["cat"], "其他"), "content": content,
        "redacted": content != row["content"],
        "scope": row["scope"], "pinned": row["pin_ts"] is not None, "derived": bool(row["derived"]),
        "source": source, "src": src, "tier": row["tier"], "created": row["created"],
        "updated": row["updated"], "version": _version(row), "expires": row["expires"],
    }


def _ready(brain):
    if brain.closed or brain.db._closing:
        raise PanelError("白饭聊天正在停用，请重载后再试。", "offline")


def _checked(db, mid, version):
    mid = _integer(mid, 2**53 - 1)
    if not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version):
        raise PanelError("缺少有效的记忆版本，请刷新后重试。", "conflict")
    row = db._one(_ONE, (mid,))
    if row is None or not hmac.compare_digest(_version(row), version):
        raise PanelError(_CONFLICT, "conflict")
    return row


def _set_pin(db, mid, pinned):
    if pinned:
        db.update_memory(mid, tier="long", expires=0.0)
        db.pin(mid)
    else:
        db._exec("DELETE FROM pins WHERE mem_id = ?", (mid,))
        db.update_memory(mid)


async def memories(brain, data: dict) -> dict:
    """只查询有效人物、群记忆。不读聊天原文、密钥配置或白饭的日程。"""
    page = _integer(data.get("page", 1), 1_000_000)
    size = _integer(data.get("size", 20), 50)
    q = data.get("q", "")
    scope, subject = data.get("scope", "all"), data.get("subject", "")
    if not isinstance(q, str) or len(q) > 100 or "\0" in q:
        raise PanelError("请输入 100 字以内的关键词。")
    if scope not in ("all", "public", "private", "pinned") or type(data.get("pinned", False)) is not bool:
        raise PanelError("记忆筛选条件无效。")
    if not isinstance(subject, str) or (subject and not re.fullmatch(r"[ug]:(?:[0-9]{1,24}|[A-Za-z0-9]{32})", subject)):
        raise PanelError("请选择人物或群组。")
    _ready(brain)
    q = q.strip()
    clauses, params = [_VISIBLE], []
    if subject:
        clauses.append("m.subject = ?")
        params.append(subject)
    if scope in ("public", "private"):
        clauses.append("m.scope = ?")
        params.append(scope)
    if scope == "pinned" or data.get("pinned"):
        clauses.append("k.mem_id IS NOT NULL")
    if re.fullmatch(r"#[0-9]+", q):
        clauses.append("m.id = ?")
        params.append(q[1:])
    elif q:
        # 所有内容按字面匹配，昵称可以使用当前或过去的名字。
        fields = ("m.content", "p.name", "p.aliases", "m.subject", "m.src", "o.sid")
        terms = [f"instr(lower({field}), lower(?)) > 0" for field in fields]
        params.extend([q] * len(fields))
        groups = ["g:" + gid for gid, name in brain._gnames.items() if name and q.casefold() in name.casefold()]
        if groups:
            marks = ",".join("?" for _ in groups)
            terms.extend(f"{field} IN ({marks})" for field in ("m.subject", "m.src", "o.sid"))
            params.extend(groups * 3)
        clauses.append("(" + " OR ".join(terms) + ")")
    sql = _FROM + " WHERE " + " AND ".join(clauses)

    def read():
        _ready(brain)
        db = brain.db
        with db.transaction():
            total = db._one("SELECT count(*) AS n " + sql, tuple(params))["n"]
            current = min(page, max(1, (total + size - 1) // size))
            rows = db._all(_SELECT + sql + " ORDER BY m.updated DESC, m.id DESC LIMIT ? OFFSET ?",
                           (*params, size, (current - 1) * size))
        return {"items": [_item(r, brain) for r in rows], "total": total, "page": current, "size": size}

    return await brain.db.run(read)


async def change(brain, data: dict) -> dict:
    """只允许指定的四种动作。读取当前状态、校验版本和写入共用一个事务。"""
    mid = _integer(data.get("id"), 2**53 - 1)
    version, action = data.get("version"), data.get("action")
    if action not in ("pin", "unpin", "edit", "forget"):
        raise PanelError("不支持此记忆操作。")
    if "scope" in data or "subject" in data or "src" in data:
        raise PanelError("不能改变记忆范围、归属或来源。")
    if action == "forget" and data.get("confirm") is not True:
        raise PanelError("遗忘前请先确认。")
    if action == "edit":
        text = data.get("content")
        if not isinstance(text, str) or "\0" in text:
            raise PanelError("记忆内容无效。")
        text = " ".join(text.split())
        if not 1 <= len(text) <= 60:
            raise PanelError("记忆内容须为 1 到 60 字。")
        if redact(text) != text or "〔已隐藏〕" in text:
            raise PanelError("请移除密钥和隐藏标记后再保存。")

    def write():
        _ready(brain)
        db = brain.db
        with db.transaction():
            row = _checked(db, mid, version)
            if action == "forget":
                return {"item": None, "message": brain._forget(row)}
            if action == "edit":
                if redact(row["content"]) != row["content"]:
                    raise PanelError("含敏感信息的记忆不能在此编辑。")
                db.update_memory(mid, content=text, kind="fact", tier="long", expires=0.0)
                db.pin(mid)
                from ..core.recollection import card_event
                card_event(db, mid, time.time(), "edit")
                message = "已保存并钉住"
            else:
                _set_pin(db, mid, action == "pin")
                message = "已钉住" if action == "pin" else "已取消钉住"
            return {"item": _item(db._one(_ONE, (mid,)), brain), "message": message}

    _ready(brain)
    return await brain.db.run(write)


def _add(brain, data):
    subject, scope = data.get("subject"), data.get("scope")
    if not isinstance(subject, str) or not re.fullmatch(r"[ug]:(?:[1-9][0-9]{0,23}|[A-Za-z0-9]{32})", subject):
        raise PanelError("请填写有效的 QQ 号、群号或 OpenID。")
    group = subject.startswith("g:")
    if scope not in ("public", "private") or (group and scope != "public"):
        raise PanelError("请核对可见范围，群记忆只支持公开。")
    cats = GROUP_CATS if group else USER_CATS
    category = data.get("category", cats[0])
    if category not in cats:
        raise PanelError("记忆类别与对象不匹配。")
    text = data.get("content")
    if not isinstance(text, str) or "\0" in text:
        raise PanelError("记忆内容无效。")
    text = " ".join(text.split())
    if not 2 <= len(text) <= 60:
        raise PanelError("请填写 2 到 60 字的记忆。")
    if redact(text) != text or "〔已隐藏〕" in text:
        raise PanelError("请移除密钥和隐藏标记后再保存。")

    db = brain.db
    # 添加不应改写未经用户查看的已有条目。也不在用户重复提交时再插一份。
    existing = db._all("SELECT id,content FROM memories WHERE subject=? AND scope=? AND archived=0",
                       (subject, scope))
    for row in existing:
        if same_fact(text, row["content"]):
            raise PanelError(f"已有相近记忆 #{row['id']}，请查看后直接编辑。", "conflict")
    # 与 /记住 一致，只有用户明确要求记下时才撤销对应的遗忘标记。
    back = [old for old in db.forgotten_texts(subject) if similarity(text, old) >= 0.6]
    if back:
        db.unforget(subject, back)
    day = day_str(time.time(), brain.tz_hours) if category == CAT_EVENT else ""
    mid = db.add_memory(subject, scope, category, "fact", "long", text, day=day, src="panel")
    db.pin(mid)
    return {"item": _item(db._one(_ONE, (mid,)), brain), "message": f"已添加并钉住记忆 #{mid}"}


def _origin(brain, data):
    """以存档的来源关系和消息区间为准。缺失处不从其他会话或相邻消息猜测。"""
    db = brain.db
    row = _checked(db, data.get("id"), data.get("version"))
    if brain._report_content(row) == "（已忘记）":
        return {"message": "已忘记", "lines": ["这条内容已在遗忘名单中，不再展示原文。"]}
    summary = _item(row, brain)["source"]
    origin = db.origins_for([row["id"]]).get(row["id"])
    if not origin:
        explanation = ("这条记忆由管理员手动添加，没有对应的聊天记录。"
                       if row["src"] == "panel" else "未保存来源编号，无法定位原话。")
        return {"message": summary, "lines": [summary, explanation]}

    subject, scope = row["subject"], row["scope"]
    lines = [summary]
    if origin["from_ids"]:
        parents = [r for r in db.memories_by_ids(origin["from_ids"])
                   if r["id"] != row["id"] and r["subject"] == subject and r["scope"] == scope]
        lines.append("归纳自以下记忆" if origin["derived"] else "整理自以下记忆")
        for parent in parents[:20]:
            label = "（已归档）" if parent["archived"] else ""
            lines.append(f"#{parent['id']}{label}　{clip(redact(brain._report_content(parent)), 100)}")
        if len(origin["from_ids"]) > len(parents[:20]):
            lines.append("另有来源已移除、超出范围或未展示。")

    sid, first, last = origin["sid"], origin["msg_from"], origin["msg_to"]
    if not sid or not 0 < first <= last:
        lines.append("未记录对应的聊天消息范围。")
        return {"message": summary, "lines": lines}

    # 旧数据的来源字段可能残缺或串号。私聊须属于同一人，群记忆须属于同一群。
    viewer = subject[2:] if subject.startswith("u:") else ""
    valid = (scope == "private" and viewer and sid == "p:" + viewer) or (
        scope == "public" and re.fullmatch(r"g:(?:[0-9]+|[A-Za-z0-9]{32})", sid) and (viewer or subject == sid))
    if not valid:
        lines.append("来源与记忆范围不符，未展示聊天内容。")
        return {"message": "来源范围不符", "lines": lines[1:]}
    lines.append(f"原始记录范围 #{first} 至 #{last}")
    raw = db.messages_between(sid, first, last, 201)
    if len(raw) > 200:
        lines.append("聊天记录较多，仅在前 200 条中查找。")
        raw = raw[:200]
    query = bigrams(row["content"])
    matches = []
    for msg in brain._visible_history(raw, viewer):
        if msg["is_bot"] or (viewer and msg["uid"] != viewer):
            continue
        score = relevance(query, msg["text"])
        if score > 0:
            matches.append((score, msg))
    if matches:
        lines.append("同一段聊天中按关键词找到的相关原话，不能确定每句都被采用。")
        best = sorted(matches, key=lambda pair: -pair[0])[:5]
        for _, msg in sorted(best, key=lambda pair: pair[1]["id"]):
            lines.append(f"#{msg['id']}　{clip(redact(msg['name']), 24)}　{clip(redact(msg['text']), 100)}")
    elif raw:
        lines.append("这段记录里未找到可展示的相关原话。")
    else:
        lines.append("这段聊天的原话已不可用。")
    return {"message": summary, "lines": lines}


_FORGET_SECONDS = 120
_FORGET_CONFLICT = "遗忘确认已失效或范围有变化，请重新选择并核对。"


def _forget_ticket(brain, token):
    """仅在数据库锁内领用一次。后续校验或整批事务失败也须重做预览。"""
    tickets = getattr(brain, "_forget_tickets", {})
    ticket = tickets.pop(token, None) if isinstance(token, str) else None
    if not ticket or time.monotonic() >= ticket[0]:
        raise PanelError(_FORGET_CONFLICT, "conflict")
    return ticket


def _forget_review(brain, rows, actor, session, ticket):
    # 来源的内容、归属、归档及钉住状态可能在预览后变化。重新按真实遗忘路径选取。
    roots = {old["id"]: old for row in rows for old in brain._forget_roots(row)}
    affected = [*rows, *roots.values()]
    selected = [(r["id"], _version(r)) for r in rows]
    archived = sorted((mid, _version(r)) for mid, r in roots.items())
    binding = hmac.digest(_REVISION_KEY, json.dumps([actor, session, selected, archived]).encode(), "sha256")
    now = time.monotonic()
    if ticket is not None:
        if now >= ticket[0] or not hmac.compare_digest(ticket[1], binding):
            raise PanelError(_FORGET_CONFLICT, "conflict")
        return affected
    # 按实例隔离，内存中只保留时限和摘要，重载即失效。
    tickets = {k: v for k, v in getattr(brain, "_forget_tickets", {}).items() if v[0] > now}
    if len(tickets) >= 64:
        tickets.pop(next(iter(tickets)))
    token = secrets.token_urlsafe(32)
    tickets[token] = (now + _FORGET_SECONDS, binding)
    brain._forget_tickets = tickets
    return dict(token=token, seconds=_FORGET_SECONDS, count=len(rows), archived=len(roots),
                subjects=len({row["subject"] for row in rows}))


def _batch(brain, data, *, actor):
    op, items = data.get("operation"), data.get("items")
    if op not in ("pin", "unpin", "forget"):
        raise PanelError("不支持此批量操作。")
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        raise PanelError("每次请选择 1 到 50 条记忆。")
    preview = data["action"] == "forget_preview"
    session = data.get("session")
    ticket = None
    if op == "forget":
        if not isinstance(actor, str) or not actor.strip() or not isinstance(session, str) or not session:
            raise PanelError("请从当前管理员的控制台核对遗忘范围。", "conflict")
        if not preview:
            ticket = _forget_ticket(brain, data.get("token"))
    elif preview or "token" in data:
        raise PanelError("只有批量遗忘需要预览。")
    db = brain.db
    rows = []
    seen = set()
    for ref in items:
        if not isinstance(ref, dict) or set(ref) != {"id", "version"}:
            raise PanelError("请核对所选记忆的编号和版本。")
        row = _checked(db, ref["id"], ref["version"])
        if row["id"] in seen:
            raise PanelError("选择了重复的记忆。")
        seen.add(row["id"])
        rows.append(row)
    if op == "forget":
        affected = _forget_review(brain, rows, actor, session, ticket)
        if preview:
            return affected
        # 逐条执行聊天插件本身的连根遗忘，整个批次共用外层事务。
        for row in rows:
            brain._forget(row)
        if any(db.get_memory(r["id"]) is not None for r in affected):
            raise PanelError("有记忆未能遗忘，已撤回本批，请刷新后重新核对。", "conflict")
        forgotten = {s: set(db.forgotten_texts(s)) for s in {r["subject"] for r in rows}}
        if any(r["content"] not in forgotten[r["subject"]] for r in affected):
            raise PanelError("同一对象的遗忘记录过多，已撤回本批，请减少选择。")
        return {"count": len(rows),
                "message": f"已遗忘所选 {len(rows)} 条记忆。其他仍在使用的归纳记忆如有相关内容，需单独检查。"}
    pinned = op == "pin"
    count = 0
    for row in rows:
        if (row["pin_ts"] is not None) != pinned:
            _set_pin(db, row["id"], pinned)
            count += 1
    verb = "钉住" if pinned else "取消钉住"
    return {"count": count, "message": f"已{verb} {count} 条记忆。" if count else "所选记忆已是该状态。"}


def _activity(db):
    """管理员查看全局最近一次进度。只读白名单时间与计数，旧版摘要不回传原文。"""
    from ..core import dream

    def valid_ts(ts):
        return type(ts) in (int, float) and 0 < ts < 253402000000

    def read(key):
        try:
            data = json.loads(db.kv_get(key) or "{}")
        except (ValueError, TypeError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    raw = read("summary_last")
    keys = ("add", "update", "delete", "stale")
    summary = None
    if valid_ts(raw.get("ts")) and all(type(raw.get(k)) is int and 0 <= raw[k] < 2**31 for k in keys):
        summary = {k: raw[k] for k in ("ts", *keys)}
    # 旧版并非每轮都会生成摘要，不能把最后的摘要时间当作最近一次整理时间。
    digest = db._one("SELECT ts FROM digests ORDER BY id DESC LIMIT 1")
    digest_ts = digest["ts"] if digest and valid_ts(digest["ts"]) else 0
    night = None
    try:
        report = dream.compact_report(read("dream_last"))
    except (ValueError, TypeError, RecursionError):
        report = {}
    if valid_ts(report.get("ts")):
        items = report["items"]
        totals = {k: sum(i["counts"][k] for i in items) for k in dream.CHANGE_NAMES}
        totals.update(failed=report["failed"], skipped=sum(i["skipped"] for i in items))
        if all(0 <= n < 2**31 for n in totals.values()):
            night = dict(ts=report["ts"], budget=report["budget"], **totals)
    return dict(summary=summary, digest_ts=digest_ts, dream=night)


async def memory_plus(brain, data: dict, *, actor="") -> dict:
    """入口已校验后台管理员与当前面板会话。所有读写均在同一个数据库工作线程内完成。"""
    actions = {
        "add": (_add, {"subject", "scope", "category", "content", "confirm"}),
        "origin": (_origin, {"id", "version"}),
        "forget_preview": (_batch, {"operation", "items"}),
        "batch": (_batch, {"operation", "items", "confirm", "token"}),
    }
    action = data.get("action") if isinstance(data, dict) else None
    if isinstance(action, str) and action.startswith("atlas_"):
        from .atlas import atlas
        _ready(brain)
        return await atlas(brain, data)
    if action == "memory_activity":
        if data.keys() - {"action", "session"}:
            raise PanelError("整理概览不接受额外参数。")

        def activity():
            _ready(brain)
            with brain.db.serialized():
                return _activity(brain.db)

        return await brain.db.run(activity)
    if action in ("probe_sessions", "probe_members", "probe"):
        from .probe import inspect_memory
        _ready(brain)

        def read_only():
            _ready(brain)
            # 只持有库锁。不启动事务，不提交其它线程的写入。
            with brain.db.serialized():
                return inspect_memory(brain, data, exact=True)

        return await brain.db.run(read_only)
    if not isinstance(action, str) or action not in actions:
        raise PanelError("不支持此记忆操作。")
    handler, keys = actions[action]
    if set(data) - keys - {"action", "session"}:
        raise PanelError("请求包含不支持的字段。")
    if action not in ("origin", "forget_preview") and data.get("confirm") is not True:
        raise PanelError("请先确认这次记忆操作。")
    _ready(brain)

    def perform():
        _ready(brain)
        with brain.db.transaction():
            if handler is _batch:
                return _batch(brain, data, actor=actor)
            return handler(brain, data)

    return await brain.db.run(perform)
