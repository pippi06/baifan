"""工作流与旧规则共用同一份原子日志。没有保存流程的旧账号不新增任何字段。"""
from __future__ import annotations

import math
import re
from datetime import datetime

MAX_FLOWS = 24
MAX_RUNS = 180
STATES = ("running", "ok", "queued", "failed", "unknown", "skip")
INTERRUPTED = "上次执行中断，请核对已提交的请求，不会自动重发。"


def empty():
    return dict(items=[], runs=[])


def _need(ok):
    if not ok:
        raise ValueError("工作流记录不完整。")


def _ids(rows, limit):
    _need(type(rows) is list and len(rows)<=limit)
    _need(all(type(r) is str and 0 < len(r)<=80 for r in rows))
    _need(len(set(rows))==len(rows))


def check_flows(state):
    """旧版没有工作流。已发布的配置必须为完整图，未发布草稿可以断线。"""
    from .flow_graph280 import validate
    _need(type(state) is dict and state.keys()==empty().keys())
    for rows,limit in ((state["items"], MAX_FLOWS),(state["runs"], MAX_RUNS)):
        _need(type(rows) is list and len(rows)<=limit)
        _ids([r["id"] for r in rows],limit)
        _need(all(re.fullmatch("[0-9a-f]{16}",r["id"]) for r in rows))
    for r in state["items"]:
        _need(set(r)=={"id","account","version","enabled","draft","live","after","seen","scanned"})
        _need(type(r["version"]) is int and r["version"]>=0 and type(r["enabled"]) is bool)
        _need(type(r["account"]) is str and len(r["account"])<=160)
        _need(type(r["after"]) in (int,float) and math.isfinite(r["after"]) and 0<=r["after"]<253402214400)
        _ids(r["seen"],80)
        _ids(r["scanned"],1200)
        _need(not validate(r["draft"],draft=True))
        if r["live"] is not None:
            _need(r["version"] and not validate(r["live"]))
        else:
            _need(not r["version"] and not r["enabled"])
    for r in state["runs"]:
        _need(type(r.get("persona","")) is str and len(r.get("persona",""))<=256)
        _need(set(r)-{"persona"}=={"id","name","flow","at","version","status","checked","source","note","steps","flag"})
        _need(type(r["version"]) is int and r["version"]>0 and type(r["checked"]) is bool and type(r["flag"]) is bool)
        _need(all(type(r[k]) is str and len(r[k])<=512 for k in ("name","flow","at","source","note")))
        _need(r["status"] in STATES and re.fullmatch("[0-9a-f]{16}",r["flow"]))
        datetime.strptime(r["at"],"%Y-%m-%d %H:%M:%S")
        _need(type(r["steps"]) is list and len(r["steps"])<=32)
        for step in r["steps"]:
            _need(set(step)-{"checks"}=={"id","kind","status","note","cost","ref","ms"} and step["status"] in STATES)
            _need(all(type(step[k]) is str and len(step[k])<=512 for k in ("id","kind","note","ref","cost")))
            _need(type(step["ms"]) is int and step["ms"]>=0)
            if "checks" in step:
                _need(step["kind"]=="inspect" and type(step["checks"]) is list and len(step["checks"])<=32)
                for saved in step["checks"]:
                    _need(set(saved)=={"id","at","task","status","note"} and saved["status"] in ("failed","unknown"))
                    _need(all(type(v) is str and len(v)<=192 for v in saved.values()))
            if step["status"]=="running":
                step.update(status="unknown",note=INTERRUPTED)
        if r["status"]=="running":
            r.update(status="unknown",note=INTERRUPTED,checked=False)


def pause_restored(raw):
    for item in raw.get("flows",{}).get("items",[]):
        item["enabled"]=False


def attention(row):
    return not row["checked"] and (row["flag"] or row["status"] in ("failed","unknown","queued"))


def step_record(s):
    return dict(id=s["id"],kind=s["kind"],status=s["status"],note=str(s["note"])[:512],
                ms=max(0,int(s.get("ms",0))),cost=str(s.get("cost") or "")[:256],ref=str(s.get("ref") or "")[:256])
