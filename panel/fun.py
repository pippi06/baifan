"""群娱乐。由控制台统一鉴权，读现有娱乐实例，写入按版本校验。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta

from .common import PanelError, redact
from ..core.util import day_str, now_local, tz
from ..modules.fun.core import rules
from ..modules.fun.leisure import stats


_ID = re.compile("[a-zA-Z0-9_-]{1,64}")


def _parse(data, offset_hours):
    req = {}
    for key, limit in (("uid", 64), ("gid", 64), ("keyword", 60), ("speaker", 64), ("day", 10)):
        value = data.get(key, "")
        if type(value) is not str or len(value) > limit:
            raise PanelError("请输入有效的群号、成员、日期和关键词。")
        req[key] = value.strip()
    if any(req[k] and not _ID.fullmatch(req[k]) for k in ("gid", "uid")):
        raise PanelError("群号或账号格式不正确。")
    req["offset"] = data.get("offset", 0)
    if type(req["offset"]) is not int or not 0 <= req["offset"] <= 1000000:
        raise PanelError("语录页数超出范围。")
    req["scope"] = data.get("scope", "今日")
    if req["scope"] not in ("今日", "本周", "本月"):
        raise PanelError("请选择日榜、周榜或月榜。")
    if req["day"]:
        try:
            req["start"] = (
                datetime.strptime(req["day"], "%Y-%m-%d").replace(tzinfo=tz(offset_hours)).timestamp()
            )
        except (ValueError, OverflowError, OSError):
            raise PanelError("请输入有效日期。") from None
    return req


def _wall(app, gid, query):
    clauses, values = ["q.gid=?"], [gid]
    if query["speaker"]:
        # 搜索时折叠大小写（官方 OpenID 为大小写混合），只用于检索，不改存储值。
        clauses.append("(lower(q.uid)=lower(?) OR instr(q.name,?)>0)")
        values.extend([query["speaker"]] * 2)
    if query["keyword"]:
        clauses.append("instr(q.text,?)>0")
        values.append(query["keyword"])
    if query["day"]:
        clauses.append("q.ts>=? AND q.ts<?")
        values.extend((query["start"], query["start"] + 86400))
    rows = app.db._all(
        "SELECT q.id,q.uid,q.name,q.text,q.ts,p.id IS NOT NULL AS pending FROM quotes q "
        "LEFT JOIN pending_quotes p ON q.id=p.id WHERE "
        + " AND ".join(clauses)
        + " ORDER BY q.id DESC LIMIT 21 OFFSET ?",
        (*values, query["offset"]),
    )
    return [
        dict(
            id=r["id"],
            uid=r["uid"],
            name=redact(r["name"]),
            text=redact(r["text"]),
            day=day_str(r["ts"], app.tz_hours),
            pending=bool(r["pending"]),
        )
        for r in rows[:20]
    ], len(rows) > 20


def _groups(app):
    known = set(app.group_rules) | set(app.umos)
    known.update(str(g).strip() for g in (app.c("basic", "groups", []) or []))
    known.update(
        row["gid"]
        for row in app.db._all(
            "SELECT gid FROM gacha UNION SELECT gid FROM quotes UNION SELECT gid FROM counts LIMIT 1000"
        )
    )
    return sorted(g for g in known if g != "private" and _ID.fullmatch(g)) + ["private"]


def _revision(app, gid, settings):
    raw = json.dumps([app.fun_revision, gid, settings], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _view(app, groups, gid, req):
    db = app.db
    s = app.rules_for(gid)
    today = now_local(app.tz_hours).date()
    if req["scope"] == "本月":
        days = [(today - timedelta(days=i)).isoformat() for i in range(today.day)]
    elif req["scope"] == "本周":
        days = [(today - timedelta(days=i)).isoformat() for i in range(7)]
    else:
        days = [today.isoformat()]
    rank = [dict(x, name=redact(x["name"])) for x in db.rank(gid, days, 30) if x["c"] >= s["min_count"]]
    total, users = db.totals(gid, days)
    trend_days = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    counts = {
        x["day"]: x["n"]
        for x in db._all(
            "SELECT day,SUM(c) AS n FROM counts WHERE gid=? AND day>=? AND day<=? GROUP BY day",
            (gid, trend_days[0], trend_days[-1]),
        )
    }
    quotes, more = _wall(app, gid, req)
    people = [
        dict(r, name=redact(r["name"]))
        for r in db._all("SELECT name,uid FROM gacha WHERE gid=? ORDER BY pulls DESC,uid LIMIT 200", (gid,))
    ]
    uid = req["uid"] or (people[0]["uid"] if people else "")
    collect = [dict(name=k, count=v) for k, v in db.collection(gid, uid).items()]
    pulls, tops, pity = db.gacha_get(gid, uid)
    return dict(
        gid=gid,
        groups=groups,
        uid=uid,
        settings=s,
        revision=_revision(app, gid, s),
        rank=rank,
        total=total,
        users=users,
        trend=[dict(day=d, c=counts.get(d, 0)) for d in trend_days],
        quotes=quotes,
        more=more,
        people=people,
        collect=collect,
        pulls=pulls,
        tops=tops,
        pity=pity,
        tz=app.tz_hours,
        global_report=bool(app.c("rank", "daily_report", True)),
        global_roast=bool(app.c("rank", "roast", True)),
        report_time=str(app.c("rank", "report_time", "23:30")),
    )


async def handle(panel, data):
    action = data.get("action")
    if action not in ("fun_get", "fun_save", "fun_delete", "fun_hide", "fun_approve"):
        raise PanelError("未知的娱乐操作。")
    app = panel.owner.modules.get("fun")
    if app is None or app._closed:
        if action == "fun_get":
            return {"notice": "请启用娱乐模块并重载白饭。"}
        raise PanelError("娱乐模块已停用。", "unavailable")
    req = _parse(data, app.tz_hours)
    async with app.fun_lock:
        await app._load_umos()
        groups = await app.db.run(_groups, app)
        gid = req["gid"] or groups[0]
        if action != "fun_get":
            if not req["gid"] or data.get("confirm") is not True:
                raise PanelError("请确认本次操作和目标群。")
            previous = app.rules_for(gid)
            if data.get("revision") != _revision(app, gid, previous):
                raise PanelError("娱乐设置已变动，请刷新后再操作。", "conflict")
            try:
                if action == "fun_save":
                    settings = await asyncio.to_thread(rules.validate, data.get("settings"), previous)
                    if app._closed:
                        raise PanelError("请重载完成后再试。", "offline")
                    await app.db.run(
                        app.db.kv_set, rules.PREFIX + gid, json.dumps(settings, ensure_ascii=False)
                    )
                    app.group_rules[gid] = settings
                    app._play_until = {k: t for k, t in app._play_until.items() if k[0] != gid}
                else:
                    qid = data.get("id")
                    if type(qid) is not int or not 1 <= qid < 2**63 or gid == "private":
                        raise PanelError("请指定群内语录。")
                    await app.db.run(app.db.moderate, gid, qid, action[4:])
            except ValueError as exc:
                raise PanelError(str(exc)) from None
            app.fun_revision = secrets.token_hex(12)
        if gid not in groups:
            groups.insert(0, gid)
        result = await app.db.run(_view, app, groups, gid, req)
        result["leisure"] = await stats(app, gid)
        return result
