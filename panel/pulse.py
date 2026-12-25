"""短时运行日志和七日收发计数。只读后台数据，不索取消息正文。"""
import re
from datetime import datetime, timezone, timedelta
from .common import PanelError, nicknames
from ..core.automation_store import TASKS


def week(db, offset, sid, uid):
    today = datetime.now(timezone(timedelta(hours=offset))).replace(hour=0,minute=0,second=0,microsecond=0)
    start = today - timedelta(days=6)
    days = [{"day": (start + timedelta(days=i)).strftime("%m/%d"), "got": 0,
             "sent": None if uid and sid.startswith("g:") else 0, "asked":0} for i in range(7)]
    query = ("SELECT CAST((ts-?)/86400 AS INTEGER) AS n, COUNT(*) AS total, SUM(is_bot) AS bot, "
             "SUM(CASE WHEN is_bot=0 AND to_bot=1 THEN 1 ELSE 0 END) AS asked "
             "FROM messages WHERE ts>=? AND ts<?")
    args = [start.timestamp(),start.timestamp(),today.timestamp()+86400]
    if sid:
        query += " AND sid=?"
        args.append(sid)
    if uid and sid.startswith("g:"):
        query += " AND uid=? AND is_bot=0"
        args.append(uid)
    for row in db._all(query+" GROUP BY n",tuple(args)):
        d=days[row["n"]]
        d.update(got=row["total"]-row["bot"],asked=row["asked"])
        if d["sent"] is not None:
            d["sent"]=row["bot"]
    return days


async def snapshot(panel,data):
    if set(data)!={"session","action","sid","uid","week"} or type(data["week"]) is not bool:
        raise PanelError("请核对日志查询。")
    sid,uid=data["sid"],data["uid"]
    if (not isinstance(sid,str) or not isinstance(uid,str)
        or (sid and not re.fullmatch(r"[gp]:[0-9A-Za-z_-]{1,96}",sid))
        or (uid and (not sid or not re.fullmatch(r"[0-9A-Za-z_-]{1,96}",uid)))
        or (sid.startswith("p:") and uid and sid[2:]!=uid)):
        raise PanelError("请选择一个有效会话。")
    brain=panel.brain
    def match(row):
        return (not sid or sid==row["sid"]) and (not uid or uid==row["uid"])
    rows = [r for r in (await panel.traces.recent(brain,{}))["items"] if match(r)]
    events = [r for r in panel.traces.arrivals if match(r)]
    tasks=getattr(brain,"automation",None)
    if not sid and tasks and hasattr(tasks,"recent"):
        states={"ok":"成功","queued":"已排队","draft":"待审核","done":"完成","skip":"跳过","fail":"失败","error":"失败",
                "running":"进行中","unknown":"结果待查","pending":"待确认","start":"开始","failed":"失败"}
        for r in tasks.recent(30):
            if r["key"] in TASKS:
                events.append(dict(ts=r["ts"],kind="task",reason=TASKS[r["key"]][0],
                                   outcome=states.get(r["status"],"查看任务记录")))
    result={"items":rows,"events":events}
    seen=rows+events
    result.update(await nicknames(panel,[r["uid"] for r in seen if r.get("uid")],
                                  [r["sid"][2:] for r in seen if str(r.get("sid","")).startswith("g:")]))
    if data["week"]:
        result["days"]=await brain.db.run(week,brain.db,brain.tz_hours,sid,uid)
    return result
