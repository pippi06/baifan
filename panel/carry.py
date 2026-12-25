"""缓存中心里的「群聊记录往后追加」：开关、哪些群用、每个群现在怎么写和原因、最近实测。规矩见 core/chat/carry.py。"""

import secrets
import time

from ..core import scoped as sc
from ..core.chat import carry
from .common import PanelError, redact

_ACTIONS = {"carry_get": set(), "carry_set": {"on", "groups", "was", "confirm"}}
_GROUPS, _DAYS = 40, 7


def _require(ok, message="请核对要改的内容。", code="invalid"):
    if not ok:
        raise PanelError(message, code)


def _provider(brain, gid, umo):
    pid = ""
    try:
        pid = brain.router.plan("chat", scope="group", group=gid, user="", text="", image=False, umo=umo)["provider"]
    except Exception:
        pass
    try:
        return (brain.context.get_provider_by_id(pid) if pid else None) or brain.context.get_using_provider(umo)
    except Exception:
        return None


def _measured(brain) -> dict:
    """{群号: {写法: 平均}}。只用回复记录里服务商报了用量的那些轮，重载清零。"""
    out = {}
    records = getattr(getattr(brain, "_traces", None), "_rows", None) or {}
    for record in tuple(records.values()):
        row = record["row"]
        usage, moved = row.get("usage") or {}, row.get("carry") or {}
        if row["scope"] != "group" or not usage.get("input") or usage.get("cached") is None:
            continue
        side = "app" if moved.get("new") or moved.get("shown") else "now"
        part = out.setdefault(row["sid"][2:], {}).setdefault(side, dict(n=0, input=0, cached=0, cost=0.0, priced=0))
        bill = record.get("billing") or {}
        part["n"] += 1
        part["input"] += usage["input"]
        part["cached"] += usage["cached"]
        if bill.get("cost") is not None and not bill.get("unknown") and not bill.get("unreported"):
            part["cost"] += bill["cost"]
            part["priced"] += 1
    for sides in out.values():
        for side, p in sides.items():
            sides[side] = dict(n=p["n"], miss=round((p["input"] - p["cached"]) / p["n"]), hit=round(100 * p["cached"] / p["input"], 1),
                               cost=p["cost"] / p["n"] if p["priced"] == p["n"] else None)
    return out


def _view(brain) -> dict:
    state, measured = carry.conf(brain), _measured(brain)
    found = [r["sid"][2:] for r in brain.db._all(
        "SELECT sid, SUM(is_bot) AS said FROM messages WHERE sid GLOB 'g:*' AND ts >= ? GROUP BY sid "
        "ORDER BY said DESC, COUNT(*) DESC LIMIT ?", (time.time() - _DAYS * 86400, _GROUPS))]
    rows = []
    for gid in dict.fromkeys([*found, *state["groups"]]):
        if not (allowed := brain.group_allowed(gid)) and gid not in state["groups"]:
            continue
        umo = brain.get_sess("g:" + gid).umo or None
        rows.append(dict(gid=gid, name=redact(str(getattr(brain, "_gnames", {}).get(gid) or ""))[:48],
                         picked=not state["groups"] or gid in state["groups"], measured=measured.get(gid, {}),
                         **(carry.forecast(brain, gid, umo, _provider(brain, gid, umo)) if allowed else dict(code="gone"))))
    return dict(on=state["on"], picked=list(state["groups"]), groups=rows)


def handle(panel, data):
    session, action, brain = data.get("session"), data.get("action"), panel.brain
    if not (isinstance(session, str) and session.isascii() and secrets.compare_digest(session, panel._session)):
        raise PanelError("插件已重载，请刷新页面再操作。", "conflict")
    _require(action in _ACTIONS and data.keys() <= _ACTIONS[action] | {"action", "session"})
    if action == "carry_set":
        _require(data.get("confirm") is True, "请先确认。")
        _require(panel._writable(), "当前只读，不能修改。", "unavailable")
        groups, state = data.get("groups"), carry.conf(brain)
        _require(type(data.get("on")) is bool and type(groups) is list and len(groups) <= 200
                 and all(isinstance(g, str) and sc.valid_target("g:" + g) for g in groups))
        _require(data.get("was") == [state["on"], state["groups"]], "别的页面刚改过这一项，请重新打开再选。", "conflict")
        carry.configure(brain, data["on"], groups)
    return dict(_view(brain), writable=bool(panel._writable()))
