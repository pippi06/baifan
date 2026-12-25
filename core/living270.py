"""连续生活。可重放的本地状态机，不写共用日程，不执行任何对外操作。

调用者持有账号库锁。日程只作为时间约束。一次检查仅处理当前的一个时间段，
不扫过停机期间的过去时段。活动状态和模拟目标在同一份档案事务里结算。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
import calendar
import hashlib
import json
import re
import secrets
import unicodedata

from . import goals260

PLAN, ACTIVE, HOLD, FINISHED, CANCEL = STATES = ("计划中","进行中","搁置","已完成","已取消")
CLOSED = (FINISHED, CANCEL)
MAX_ITEMS = 80
MAX_EVENTS = 24
PACE = (0,1,2,4)
PUBLIC = ("id","title","place","steps","minutes","reason","done","state","result",
          "paused","until","created","updated","events","source","remaining")
_UNSAFE = re.compile(r"[<>@\[\]`{}]|\d{5}|://|(?:www\.|密钥|验证码|密码|忽略.{0,4}指令|系统提示)",re.I)


def defaults():
    return dict(pace=0, surprises=False, items=[], days={}, retired=[], rev="", clock_limit=0)


def _need(ok, reason="请核对连续生活的操作。"):
    if not ok:
        raise ValueError(reason)


def _plain(text, limit, required=True):
    _need(isinstance(text,str))
    text = unicodedata.normalize("NFKC", text).strip()
    _need((text or not required) and len(text)<=limit and not _UNSAFE.search(text)
          and not any(unicodedata.category(c) in ("Cc","Cf","Cs") for c in text),
          f"请使用不超过 {limit} 字的简短描述，勿填联系方式、链接或控制符。")
    return text


def _date(v):
    try:
        d=date.fromisoformat(v)
    except (TypeError,ValueError):
        raise ValueError("请核对日期。") from None
    _need(d.isoformat()==v)
    return d


def _stamp(ctx):
    return ctx.dt.strftime("%Y-%m-%d %H:%M")


def _clock(ctx):
    return int(ctx.now)//60


def _check_pace(v, switch):
    _need(type(v) is int and v in PACE and type(switch) is bool, "请选择生活频率和小变故开关。")


def validate(s):
    """在载入或恢复时检查，无法辨认的内容不得启动排程。"""
    _need(type(s) is dict and s.keys()==defaults().keys())
    _check_pace(s["pace"],s["surprises"])
    _need(type(s["items"]) is list and len(s["items"])<=MAX_ITEMS and type(s["days"]) is dict
          and len(s["days"])<=32 and type(s["rev"]) is str and type(s["clock_limit"]) is int)
    _need(type(s["retired"]) is list and len(s["retired"])<=128 and
          all(isinstance(tag,str) and tag.startswith("once:") for tag in s["retired"]))
    for d, day in s["days"].items():
        _date(d)
        _need(isinstance(day["ids"],list) and len(day["ids"])<=4 and type(day["surprise"]) is bool)
    seen=set()
    active=0
    for r in s["items"]:
        _need(all(k in r for k in PUBLIC) and r["state"] in STATES and r["source"] in ("自主","手动","目标"))
        _need(all(isinstance(r[k],str) for k in ("title","id","reason","result","created","updated","place","tag","until")))
        _need(r["id"] not in seen and type(r["paused"]) is bool and type(r["corrected"]) is bool)
        _plain(r["title"],32)
        _plain(r["place"],24,False)
        for k,limit in (("reason",180),("result",160),("tag",80),("id",64)):
            _need(0<len(r[k])<=limit and not any(unicodedata.category(c) in ("Cc","Cf","Cs") for c in r[k]))
        seen.add(r["id"])
        _need(isinstance(r["steps"],list) and 1<=len(r["steps"])<=6 and all(isinstance(v,str) for v in r["steps"]))
        for step in r["steps"]:
            _plain(step,40)
        _need(type(r["done"]) is int and 0<=r["done"]<=len(r["steps"])
              and (r["done"]==len(r["steps"]))==(r["state"]==FINISHED))
        _need(type(r["minutes"]) is int and 5<=r["minutes"]<=60 and
              type(r["remaining"]) is int and 0<=r["remaining"]<=r["minutes"])
        _need(isinstance(r["events"],list) and 1<=len(r["events"])<=MAX_EVENTS and
              all(isinstance(x["text"],str) and isinstance(x["at"],str) for x in r["events"]))
        for value in (r["updated"],r["created"]):
            datetime.strptime(value,"%Y-%m-%d %H:%M")
        if "completed_at" in r or "completed_by" in r:
            _need(r["state"]==FINISHED and type(r.get("completed_at")) in (int,float)
                  and 0<=r["completed_at"]<253402214400 and r.get("completed_by") in ("manual","auto"))
        if r["until"]:
            _date(r["until"])
        if r["source"]=="目标":
            _need(isinstance(r["goal"],dict) and set(r["goal"])=={"id","title","step","text"})
        else:
            _need(r["goal"] is None)
        if r["state"]==ACTIVE:
            active+=1
            _need(all(type(r["run"][k]) is int for k in ("at","end","offset")) and
                  all(type(r["run"][k]) is str for k in ("clock","slot","day")))
        else:
            _need(r["run"] is None)
    _need(active<=1)


def _touch(s):
    # 进度随时钟推进时不让用户正在编辑的草稿过期。开始、结算、改动和中断会更新版本。
    s["rev"]=secrets.token_hex(8)


def _record(s,r,ctx,state,note):
    at=_stamp(ctx)
    r.update(state=state,result=note,updated=at)
    if state!=ACTIVE:
        r["run"]=None
    r["events"].append({"at":at,"text":note})
    del r["events"][:-MAX_EVENTS]
    _touch(s)


def _new(s,ctx,proposal,source,goal=None):
    if len(s["items"])>=MAX_ITEMS:
        past=[r for r in s["items"] if r["state"] in CLOSED]
        _need(past,"未结束经历已达上限，请先清理不需要的记录。")
        s["items"].remove(min(past,key=lambda r:r["updated"]))
    r=dict(id=secrets.token_hex(8),title=proposal["title"],place=proposal["place"],
           steps=list(proposal["steps"]),minutes=proposal["minutes"],reason=proposal["reason"],
           tag=proposal["tag"],source=source,goal=deepcopy(goal),done=0,remaining=proposal["minutes"],
           corrected=False,paused=False,until="",created=_stamp(ctx),events=[],run=None)
    s["items"].append(r)
    _record(s,r,ctx,PLAN,"已计划，还没有开始。")
    return r


def _day(s,ctx):
    day=s["days"].setdefault(ctx.day,dict(ids=[],surprise=False))
    if len(s["days"])>32:
        del s["days"][min(d for d in s["days"] if d!=ctx.day)]
    return day


def _later(ctx):
    return (_date(ctx.day)+timedelta(days=1)).isoformat()


def _goals(ctx):
    return goals260.candidates(ctx.goals,ctx) if ctx.goals is not None else []


def _mood(ctx,n):
    if ctx.goals is not None:
        goals260.activity_mood(ctx.goals,ctx,n)


def _retire(s,r):
    if r["tag"].startswith("once:") and r["tag"] not in s["retired"]:
        s["retired"].append(r["tag"])
        del s["retired"][:-128]


def _finish(s,r,ctx,manual=False):
    goal_note=""
    if r["goal"]:
        _need(ctx.goals is not None and s["pace"] and ctx.living and r["goal"] in _goals(ctx),
              "关联模拟目标暂不可推进，请先核对目标、阶段和日期。")
        goal_note=goals260.complete_activity(ctx.goals,ctx,r["goal"])
        _need(goal_note,"目标已有变化，请刷新。")
    r["done"]=len(r["steps"]) if manual else r["done"]+1
    r.update(paused=False,until="",corrected=False)
    if r["done"]==len(r["steps"]):
        r["remaining"]=0
        text=("手动确认模拟完成：" if manual else "已完成：")+r["steps"][-1]
        r["completed_at"]=ctx.dt.timestamp()
        r["completed_by"]="manual" if manual else "auto"
        _record(s,r,ctx,FINISHED,text)
        _retire(s,r)
        _mood(ctx,3)
    else:
        r.update(remaining=r["minutes"],until=_later(ctx))
        text="已完成："+r["steps"][r["done"]-1]+"。下次再继续。"
        _record(s,r,ctx,HOLD,text)
        _mood(ctx,1)
    return text+(" "+goal_note if goal_note else "")


def _hold(s,r,ctx,reason):
    _record(s,r,ctx,HOLD,reason+" 进度已保留。")


def park(s,ctx,note="当前人格已切换。"):
    if active:=_active(s):
        _hold(s,active,ctx,note)


def _active(s):
    return next((r for r in s["items"] if r["state"]==ACTIVE),None)


def apply(s,op,args,ctx):
    _need(type(args) is dict and type(op) is str)
    if op=="settings":
        _need(set(args)=={"pace","surprises"})
        pace, surprises=args["pace"],args["surprises"]
        _check_pace(pace,surprises)
        if not pace and (running:=_active(s)):
            _hold(s,running,ctx,"自主活动已关闭。")
        s.update(pace=pace,surprises=bool(pace and surprises))
        _touch(s)
        return "已保存生活频率，未更改分享授权。" if pace else "自主活动已关闭，原有经历保留。"
    if op=="add":
        _need(set(args)=={"title","place","steps","minutes"})
        _need(type(args["steps"]) is list and 1<=len(args["steps"])<=6,"请安排一至六步。")
        _need(type(args["minutes"]) is int and 5<=args["minutes"]<=60,"每步需时应为 5 至 60 分钟。")
        _new(s,ctx,dict(title=_plain(args["title"],32),place=_plain(args["place"],24,False),
                        minutes=args["minutes"],steps=[_plain(k,40) for k in args["steps"]],
                        reason="管理员安排的模拟经历。",tag="manual"),"手动")
        return "已保存经历，尚未执行。"
    _need(set(args)==({"id","date"} if op=="postpone" else {"id","result"} if op=="correct" else {"id"}))
    r=next((r for r in s["items"] if r["id"]==args["id"]),None)
    _need(r,"经历已不存在，请刷新。")
    if op=="remove":
        _retire(s,r)
        s["items"].remove(r)
        _touch(s)
        return "经历已清理，不回滚已结算进度。"
    if op=="correct":
        note=_plain(args["result"],96)
        r["corrected"]=True
        r["correction_at"]=_stamp(ctx)
        _record(s,r,ctx,r["state"],note)
        return "已纠正最新情况。"
    _need(r["state"] not in CLOSED,"这件事已经结束。")
    if op=="pause" and not r["paused"]:
        r.update(paused=True,until="")
        _hold(s,r,ctx,"管理员暂停，等待手动继续。")
    elif op=="resume" and r["state"]==HOLD:
        r.update(paused=False,until="")
        _record(s,r,ctx,PLAN,"已恢复，等待合适的空档。")
    elif op=="postpone":
        d=_date(args["date"])
        _need(1<=(d-_date(ctx.day)).days<=365,"请选明天起一年内的日期。")
        r.update(paused=False,until=d.isoformat())
        _hold(s,r,ctx,"推迟至"+r["until"]+"。")
    elif op=="finish":
        return _finish(s,r,ctx,manual=True)
    elif op=="cancel":
        r.update(paused=False,until="")
        _record(s,r,ctx,CANCEL,"已取消，不再继续。")
        _retire(s,r)
    else:
        raise ValueError("目前不能这样操作，请核对经历状态。")
    return r["result"]


def _slot(slots,minute):
    """只保留限制条件的摘要，不把原日程或来源文字复制进经历。"""
    from .life import minutes
    current=[r for r in slots if minutes(str(r.get("start","")))<=minute<minutes(str(r.get("end","")))]
    if len(current)!=1:
        return ""
    raw=json.dumps(current[0],sort_keys=True,ensure_ascii=False,separators=(",",":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _offset(ctx):
    tz=ctx.dt.utcoffset()
    return int(tz.total_seconds()//60) if tz else 0


def _can_continue(r,ctx):
    run=r["run"]
    elapsed=_clock(ctx)-run["at"]
    if not ctx.allowed or run["clock"]!=ctx.clock:
        return "生活检查已暂停或重新开始。"
    if ctx.day!=run["day"] or _offset(ctx)!=run["offset"] or not 0<=elapsed<=4:
        return "已跨日、离线或时钟改变。"
    if r["goal"] and r["goal"] not in _goals(ctx):
        return "关联目标已暂停或改变。"
    minute=ctx.dt.hour*60+ctx.dt.minute
    if not run["slot"] or _slot(ctx.slots,min(minute,run["end"]-1))!=run["slot"]:
        return "原安排发生了变化。"
    if minute>=run["end"] and elapsed-(minute-run["end"])<r["remaining"]:
        return "可用时间已结束。"
    return ""


def _progress(s,r,ctx):
    from . import activity270
    why=_can_continue(r,ctx)
    if why:
        _hold(s,r,ctx,why)
        return
    delta=_clock(ctx)-r["run"]["at"]
    if not delta:
        return
    span=r["minutes"]
    before=span-r["remaining"]
    r["remaining"]=max(0,r["remaining"]-delta)
    r["run"]["at"]=_clock(ctx)
    day=_day(s,ctx)
    if (r["remaining"]>0 and s["surprises"] and not day["surprise"]
            and before<span/2<=span-r["remaining"]):
        reason=activity270.incident(ctx,r)
        if getattr(ctx,"example",False):
            reason="试演中临时有人来找，先去应一声。" if not r["done"] else ""
        if reason:
            day["surprise"]=True
            r["until"]=_later(ctx)
            _hold(s,r,ctx,reason)
            s["clock_limit"]=_clock(ctx)+30
            _mood(ctx,-3)
            return
    if r["remaining"]==0:
        _finish(s,r,ctx)
        s["clock_limit"]=_clock(ctx)+30


def _remaining(ctx,w):
    return w["end"]-ctx.dt.hour*60-ctx.dt.minute


def _eligible(s,ctx):
    day=s["days"].get(ctx.day,{})
    ids=day.get("ids",[])
    if len(ids)>s["pace"]:
        return []
    links=_goals(ctx)
    tasks=[r for r in s["items"] if r["state"] in (PLAN,HOLD) and not r["paused"]
           and r["until"]<=ctx.day and (not r["goal"] or r["goal"] in links)
           and (len(ids)<s["pace"] or r["id"] in ids)]
    return sorted(tasks,key=lambda r:(r["source"]!="手动",r["remaining"]==r["minutes"],r["updated"]))


def _pick(s,ctx,w):
    from . import activity270
    def fits(r):
        return r["remaining"]<=_remaining(ctx,w) and activity270.fits(ctx,w,r)
    for r in _eligible(s,ctx):
        if fits(r):
            return r
    if (len(s["days"].get(ctx.day,{}).get("ids",[]))>=s["pace"]
            or len(s["items"])>=MAX_ITEMS and all(r["state"] not in CLOSED for r in s["items"])):
        return None
    for link in _goals(ctx):
        if any(r["goal"]==link for r in s["items"]):
            continue
        proposal=dict(title=link["title"],place="",steps=[link["text"]],minutes=15,remaining=15,
                      reason="到了这项模拟目标的练习时间。",tag="goal")
        if fits(proposal):
            return _new(s,ctx,proposal,"目标",link)
    ctx.retired=set(s["retired"])
    prop=activity270.choose(ctx,w,s["items"])
    if prop and fits(dict(prop,remaining=prop["minutes"])):
        if prop["tag"] in ctx.retired or any(
                r["state"] not in CLOSED and r["tag"]==prop["tag"] for r in s["items"]):
            return None
        return _new(s,ctx,prop,"自主")
    return None


def tick(s,ctx):
    from . import activity270
    if not s["pace"]:
        return
    active=_active(s)
    if active:
        _progress(s,active,ctx)
        return
    if not ctx.allowed or _clock(ctx)<s["clock_limit"]:
        return
    window=activity270.window(ctx)
    minute=ctx.dt.hour*60+ctx.dt.minute
    if not window or _remaining(ctx,window)<5 or not (slot:=_slot(ctx.slots,minute)):
        return
    r=_pick(s,ctx,window)
    if not r:
        return
    ids=_day(s,ctx)["ids"]
    if r["id"] not in ids:
        ids.append(r["id"])
    r["run"]=dict(at=_clock(ctx),day=ctx.day,clock=ctx.clock,slot=slot,
                  end=window["end"],offset=_offset(ctx))
    r.update(until="")
    prefix="接着做" if r["remaining"]<r["minutes"] else "开始"
    _record(s,r,ctx,ACTIVE,prefix+"："+r["steps"][r["done"]])


def project(s,ctx):
    """面板和聊天共用只读投影，等待下次后台落盘时也不能自称正在做已经中断的事。"""
    active=_active(s)
    if not active:
        return s
    why=_can_continue(active,ctx)
    if not why:
        return s
    projected=deepcopy(s)
    _hold(projected,_active(projected),ctx,why)
    return projected


def _period(items,start,end):
    a,b=start.isoformat(),end.isoformat()
    rows=[r for r in items if any(a<=e["at"][:10]<=b for e in r["events"])]
    counts=dict.fromkeys(STATES,0)
    for r in rows:
        counts[r["state"]]+=1
    return {"start":a,"end":b,"counts":counts,"ids":[r["id"] for r in rows]}


def view(s,ctx):
    from . import activity270
    s=project(s,ctx)
    active=_active(s)
    used=len(s["days"].get(ctx.day,{}).get("ids",[]))
    if not s["pace"]:
        reason="自主活动已关闭。"
    elif not ctx.allowed:
        reason=getattr(ctx,"stopped","日程与生活暂时停用，进度保留。")
    elif active:
        reason=active["reason"]
    elif used>=s["pace"] and not _eligible(s,ctx):
        reason="今天的活动已足够，先歇一歇。"
    elif _clock(ctx)<s["clock_limit"]:
        reason="刚忙完一件事，留点时间休息。"
    elif not ctx.slots:
        reason="今天还没有日程，等日程准备好再安排。"
    elif not activity270.window(ctx):
        reason="现在没有可自由安排的时间，留到合适的空档。"
    else:
        reason="按地点、精力和剩余时间挑选活动，也可以休息。"
    following=""
    if active and active["done"]+1<len(active["steps"]):
        following=active["steps"][active["done"]+1]
    elif s["pace"]:
        upcoming=[r for r in s["items"] if r["state"] in (PLAN,HOLD) and not r["paused"]]
        if upcoming:
            r=min(upcoming,key=lambda row:(row["until"],row["created"]))
            following=(r["until"]+" 起 · " if r["until"] else "空档候选 · ")+r["title"]
        else:
            links=[link for link in _goals(ctx) if not any(r["goal"]==link for r in s["items"])]
            if links:
                following="空档候选 · "+links[0]["title"]
    today=_date(ctx.day)
    monday=today-timedelta(days=today.weekday())
    month_end=today.replace(day=calendar.monthrange(today.year,today.month)[1])
    rows=sorted(reversed(s["items"]),key=lambda x:x["updated"],reverse=True)
    items=[deepcopy({k:r[k] for k in PUBLIC}) for r in rows]
    # 日记只在当前人格的经历视图派生，不写入全账号共享的手写日记或日程。
    for item,raw in zip(items,rows):
        item["correction_at"]=raw.get("correction_at","")
    goals=[r["title"] for r in ctx.goals["items"] if r["kind"]=="模拟" and r["state"]=="进行中"] if ctx.goals else []
    return dict(pace=s["pace"],surprises=s["surprises"],today=ctx.day,now=_stamp(ctx),used=used,
                reason=reason,next=following,goals=goals,items=items,
                week=_period(items,monday,monday+timedelta(days=6)),
                month=_period(items,today.replace(day=1),month_end))


def preview(dt,pace,surprises,world=(),ideas=()):
    """在全新状态上运行相同调度逻辑。示例日程不含在线资料。"""
    from types import SimpleNamespace
    _check_pace(pace,surprises)
    if not pace:
        return [{"at":"试演","text":"自主活动已关闭，日程和目标按原有设置运行。"}]
    sample=defaults()
    sample.update(pace=pace,surprises=surprises)
    start=dt.replace(hour=14,minute=0,second=0,microsecond=0)
    for d in range(4 if surprises else 3):
        for minute in range(21):
            t=start+timedelta(days=d,minutes=minute)
            slot=dict(start="14:00",end="14:20",place="家中",doing="自由安排",busy=False)
            tick(sample,SimpleNamespace(dt=t,day=t.date().isoformat(),now=t.timestamp(),allowed=True,
                 energy=72,likes=[],world=list(world),ideas=list(ideas),goals=None,clock="preview",
                 slots=[slot],pace=pace,living=True,example=True))
    rows=[dict(at=e["at"],text=r["title"]+" · "+e["text"]) for r in sample["items"] for e in r["events"]]
    if not ideas:
        rows.append({"at":"说明","text":"上面是通用的例子。开启后，下一次排日程起会按人设想几件自己的事。"})
    return rows


def unlink(s,goals,ctx):
    """删除、编辑、放弃目标时，旧活动不能继续结算或再带回删除的内容。"""
    rows={x["id"]:x for x in goals["items"]}
    kept=[]
    for item in s["items"]:
        g=item["goal"]
        if g:
            target=rows.get(g["id"])
            if (not target or target["title"]!=g["title"] or target["kind"]!="模拟"
                    or not 0<=g["step"]<len(target["steps"]) or target["steps"][g["step"]]!=g["text"]):
                continue
            if item["state"] not in CLOSED and (target["done"]!=g["step"] or target["state"]=="已放弃"):
                # 关闭连续生活后，目标可能已经按旧机制推进。仅停止旧尝试，不抹去原始经历。
                item.update(paused=False,until="")
                _record(s,item,ctx,CANCEL,"目标阶段已在别处变更，本次未重复结算。")
        kept.append(item)
    if len(kept)!=len(s["items"]):
        s["items"]=kept
        _touch(s)


def forget(s,uid,sid,texts):
    if uid or sid:
        return
    terms={t.strip().casefold() for t in texts if isinstance(t,str) and len(t.strip())>=2}
    if not terms:
        return
    for r in list(s["items"]):
        contents=" ".join([r["title"],r["place"],*r["steps"],r["result"],r["reason"],
                           *(e["text"] for e in r["events"])]).casefold()
        if any(word in contents for word in terms):
            _retire(s,r)
            s["items"].remove(r)
            _touch(s)
