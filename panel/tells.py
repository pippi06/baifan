"""「她的判断对照」：每种判断选哪一档、两边不一样的逐条看、主人点谁对。规矩见 core/tells.py。

这里只有编号和结论。原话点开时才去库里取，权限、撤回、遗忘、脱敏和「从回复打开调整」（tune.py）走同一条路。
"""

import json
import secrets
import time

from ..core import scoped as sc, tells
from ..core.contact_consent import heard
from ..core.store_tells import KEEP_DAYS
from .common import PanelError
from .laboratory import _permitted
from .tune import _said, _title

_ACTIONS = {
    "tells_list": {"kind", "before"}, "tells_open": {"id"}, "tells_judge": {"id", "verdict", "confirm"},
    "tells_set": {"on", "kind", "mode", "was", "confirm"},
}
_PAGE = 20


def _require(ok, message="请核对要改的内容。", code="invalid"):
    if not ok:
        raise PanelError(message, code)


def _since():
    return time.time() - KEEP_DAYS * 86400


def _row(brain, r):
    where = r["sid"] + ":" + r["uid"] if r["sid"].startswith("g:") else r["sid"]
    return dict(id=r["id"], ts=r["ts"], side="words" if r["word"] else "hers", verdict=r["verdict"],
                where=_title(brain, where) if sc.valid_target(where) else "")


def _list(panel, data):
    kind, before = data.get("kind"), data.get("before", 0)
    _require(kind in tells.KINDS and type(before) is int and before >= 0)
    rows = panel.brain.db.tell_split(kind, _since(), before, _PAGE + 1)
    out = dict(items=[_row(panel.brain, r) for r in rows[:_PAGE]], more=len(rows) > _PAGE)
    if kind == "leave" and not before:
        # 认错了得有地方放开：排队没开时「主动联系」页不列人。恢复走那边现成的 behavior_reach_clear
        out["stops"] = [dict(uid=uid, at=stop.get("at", 0), where=_title(panel.brain, "p:" + uid))
                        for uid, stop in panel.brain.db.reach_stops().items() if heard(stop)][:50]
    return out


def _open(panel, data):
    brain = panel.brain
    _require(type(data.get("id")) is int)
    r = brain.db.tell_get(data["id"], _since())
    _require(r, "这条对照已经清掉了。", "conflict")
    sid, uid = r["sid"], r["uid"]
    if not _permitted(panel, {"sid": sid, "scope": "group" if sid.startswith("g:") else "private"}):
        return dict(text="", note="这个会话现在没放行，不显示聊天内容。")
    found = [brain.db.get_message(i) for i in json.loads(r["msg_ids"]) if type(i) is int]
    text = _said(panel, [m for m in found if m and m["sid"] == sid and m["uid"] == uid and not m["is_bot"]], uid)
    return dict(text=text, note="" if text else "取不到原话，可能已撤回、已忘掉，或者过了保留的天数。")


def _judge(panel, data):
    _require(type(data.get("id")) is int and data.get("verdict") in ("hers", "word", ""))
    db = panel.brain.db
    _require(db.tell_get(data["id"], _since()) and db.tell_judge(data["id"], data["verdict"]),
             "这条对照已经清掉了。", "conflict")
    return dict(marks=tells.view(panel.brain))


def _set(panel, data):
    brain, on = panel.brain, data.get("on")
    _require(tells.ready(brain), "自主行为的数据表还没建好，暂时用不了。", "unavailable")
    if on is not None:
        _require(type(on) is bool and data.keys().isdisjoint({"kind", "mode", "was"}))
        tells.configure(brain, on=on)
    else:
        kind, mode = data.get("kind"), data.get("mode")
        _require(kind in tells.KINDS and mode in tells.MODES)
        _require(data.get("was") == tells.mode(brain, kind), "别的页面刚改过这一项，请重新打开再选。", "conflict")
        tells.configure(brain, kind=kind, mode=mode)
    return dict(marks=tells.view(brain))


def handle(panel, data):
    session, action = data.get("session"), data.get("action")
    if not (isinstance(session, str) and session.isascii() and secrets.compare_digest(session, panel._session)):
        raise PanelError("插件已重载，请刷新页面再操作。", "conflict")
    _require(action in _ACTIONS and data.keys() <= _ACTIONS[action] | {"action", "session"})
    if action in ("tells_judge", "tells_set"):
        _require(data.get("confirm") is True, "请先确认。")
        _require(panel._writable(), "当前只读，不能修改。", "unavailable")
    return {"tells_list": _list, "tells_open": _open, "tells_judge": _judge, "tells_set": _set}[action](panel, data)
