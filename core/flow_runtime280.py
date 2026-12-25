"""沿用原账号日志和白饭时钟，每次只走一条路径。"""
from __future__ import annotations

import asyncio
from datetime import datetime
import secrets

from . import flow_graph280 as graph, flow_tasks280 as tasks
from .automation_store import digest, TASKS
from .flow_store280 import MAX_RUNS, INTERRUPTED, step_record


def personal(g):
    return g["trigger"]["type"]=="living" or any(
        n["kind"]=="review" or any(t["key"]=="completed" for t in n.get("tests",[])) for n in g["nodes"])


def clock(now):
    return now.strftime("%Y-%m-%d %H:%M:%S")


def _claim(i):
    return "flow-"+i


def _slot(at,kind):
    return "flow-slot-"+at.replace(":","")+"-"+kind


def _due(now, item):
    """以启动时的绝对时间为界，日历和领取则采用当前账号的本地日期。"""
    t=item["live"]["trigger"]
    if now.weekday() not in t["days"]:
        return None
    hour,minute=map(int,t["at"].split(":"))
    when=now.replace(hour=hour,minute=minute,second=0,microsecond=0)
    if when.timestamp()<=item["after"] or now<when:
        return None
    delta=int((now-when).total_seconds()//60)
    return delta==0 or (t["late"]=="later" and delta<120)


def _label(r, tz):
    when=datetime.fromtimestamp(r["ts"],tz).strftime("%m-%d %H:%M")
    status="失败" if r["status"]=="failed" else "待核对"
    return f"{when} {TASKS[r['key']][0]} · {status}"


class FlowRunner:
    def _account(self):
        ep=getattr(self.owner.connection_scope,"active",None)
        if not ep:
            return ""
        return str(getattr(ep,"platform",""))+"/"+str(getattr(ep,"account",""))

    def _flow_item(self, ident):
        return next((r for r in self.data.get("flows",{}).get("items",[]) if r["id"]==ident),None)

    def _living_rows(self,g):
        j=getattr(self.owner,"journey260",None)
        key=g["persona"]
        if not j or j.bad or key not in j.live_personas():
            return None
        p=j.profile(key)
        return [r for r in (p["living"]["items"] if p else []) if "completed_at" in r]

    def flow_baseline(self,g):
        j=getattr(self.owner,"journey260",None)
        if not j or g["trigger"]["type"]!="living":
            return []
        p=j.profile(g["persona"])
        return [r["id"] for r in p["living"]["items"] if "completed_at" in r] if p else []

    def _flow_events(self,g):
        return [r for r in self._living_rows(g) or [] if r["completed_at"]<=self.now().timestamp()]

    def _flow_allowed(self,item):
        if not item or not item["enabled"] or self.closing or self.paused or getattr(self.owner,"_stopping",False):
            return False
        scope=self.owner.connection_scope
        if (item["account"]!=self._account()) or getattr(scope,"pending",None) or getattr(scope,"error",""):
            return False
        return not personal(item["live"]) or self._living_rows(item["live"]) is not None

    async def _flow_snapshot(self,g,item=None):
        snap=await tasks.snapshot(self,g)
        now=self.now()
        facts=snap["facts"]
        if personal(g):
            rows=self._living_rows(g)
            if rows is None:
                snap["issues"].append(dict(id="",note="当前人格不可用或已切换，请核对连续生活。"))
                facts["completed"]=None
            else:
                done=[r for r in rows if datetime.fromtimestamp(r["completed_at"],now.tzinfo).date()==now.date()
                      and r["completed_at"]<=now.timestamp()]
                facts["completed"]=len(done)
                snap["done"]=[r["id"] for r in done]
        if any(n["kind"]=="inspect" or any(t["key"]=="issues" for t in n.get("tests",[])) for n in g["nodes"]):
            scanned=set(item["scanned"]) if item else set()
            snap["faults"]=[r for r in self.data["events"] if r["status"] in ("failed","unknown") and r["id"] not in scanned]
            facts["issues"]=len(snap["faults"])
        return snap

    @staticmethod
    def _checked(node,snap,previous):
        yes,note=graph.evaluate(node,snap["facts"],previous)
        if yes is None:
            reasons=[snap["reasons"].get(graph.test_key(t)) for t in node["tests"]]
            note=next((x for x in reasons if x),note)
        return yes,note

    def _mark_source(self, key):
        """同一公开素材只允许一次提交，包括两条不同的流程。"""
        k="flow-src-"+digest(key)
        if k in self.data["claims"]:
            return False
        self.data["claims"][k]=self.now().date().isoformat()
        try:
            self.persist()
        except ValueError:
            self.data["claims"].pop(k,None)
            raise
        return True

    def _flow_claim(self,item,source,day,event):
        f=self.data["flows"]
        claim=_claim(item["id"])
        previous=self.data["claims"].get(claim)
        saved_claims=self.data["claims"]
        before=item["seen"]
        if day:
            if previous and previous>=day:
                return None
            # 旧规则可以在流程停用甚至删除后才创建，须独立保留同一时段的领取记录。
            self.data["claims"]=dict(saved_claims)
            self.data["claims"][claim]=day
            for node in item["live"]["nodes"]:
                if node["kind"] in TASKS:
                    key=_slot(item["live"]["trigger"]["at"],node["kind"])
                    self.data["claims"][key]=max(day,saved_claims.get(key,""))
        if event:
            if event["id"] in before:
                return None
            live=set(self.flow_baseline(item["live"]))
            if event["id"] not in live:
                return None
            item["seen"]=[k for k in before if k in live]+[event["id"]]
        old=f["runs"]
        row=dict(id=secrets.token_hex(8),flow=item["id"],name=item["live"]["name"],
                 version=item["version"],at=clock(self.now()),source=source,status="running",
                 flag=False,checked=False,note="已领取，正在检查。",steps=[])
        if personal(item["live"]):
            row["persona"]=item["live"]["persona"]
        f["runs"]=[row]+old
        if len(old)>=MAX_RUNS:
            # 绝不轮换仍在运行中的记录。
            for n in range(len(old),0,-1):
                if f["runs"][n]["status"]!="running":
                    del f["runs"][n]
                    break
        try:
            self.persist()
        except ValueError:
            f["runs"]=old
            item["seen"]=before
            if day:
                self.data["claims"]=saved_claims
            return None
        return row

    async def _flow_start(self,item,source,*,day="",event=None,late=False,manual=None,generation=None):
        ident=item["id"]
        if generation is not None and generation!=self.pause_generation:
            return False
        if (ident in self._flow_busy or self._flow_item(ident) is not item or not self._flow_allowed(item)
                or (day and day!=self.now().date().isoformat())):
            return False
        g=item["live"]
        now=self.now()
        if day:
            due=_due(now,item)
            if due is None:
                return False
            late=not due
        meta=(self.pause_generation, self._account(), now.date(), now.utcoffset(), item["version"])
        def guard():
            ts=self.now()
            return (self._flow_item(ident) is item and self._flow_allowed(item) and
                    meta==(self.pause_generation,self._account(),ts.date(),ts.utcoffset(),item["version"]))
        if manual is not None and (not manual["panel"]._writable() or self._binding(manual["panel"])!=manual["binding"]):
            return False
        row=self._flow_claim(item,source,day,event)
        if not row:
            return False
        self._flow_busy.add(ident)
        try:
            if late:
                row.update(status="skip",note="错过允许时段，未补跑。")
            else:
                await self._flow_walk(g,item,row,guard,manual,day)
        except (Exception,asyncio.CancelledError) as exc:
            row.update(status="unknown",note=INTERRUPTED)
            for step in row["steps"]:
                if step["status"]=="running":
                    step.update(status="unknown",note=INTERRUPTED)
            if isinstance(exc,asyncio.CancelledError):
                raise
        finally:
            self._flow_busy.discard(ident)
            try:
                self.persist()
            except ValueError:
                # 日志定时器稍后仅重试写盘。磁盘上的 running 整体不再执行。
                pass
        return True

    async def _flow_walk(self,g,item,row,guard,manual,day):
        inspections={}
        # 条件经过以后仍需满足原群、会话及公开素材的授权。不把已取消的权限留在缓存中。
        original_guard=guard
        dependencies=[]
        def guard():
            if not original_guard():
                return False
            for t in dependencies:
                if t.get("group") and not tasks._allowed_sid(self,"g:"+t["group"]):
                    return False
                if t.get("sid") and tasks._permission(self,"summary",t["sid"]):
                    return False
                if t["key"]=="materials" and tasks._permission(self,"materials"):
                    return False
            return True
        snap=manual if manual is not None else await self._flow_snapshot(g,item)
        async def condition(node,previous):
            if not guard():
                return None,"流程已暂停或执行范围已改变。"
            # 只刷新当前条件的取数，实际动作仍锁定领取时的会话和素材。
            current=await self._flow_snapshot(dict(g,nodes=[node]),item)
            if current["issues"] or not guard():
                return None,current["issues"][0]["note"] if current["issues"] else "授权或流程已变化。"
            answer,note=self._checked(node,current,previous)
            dependencies.extend(node["tests"])
            if manual is not None and answer is not None:
                target=node["yes"] if answer else node["no"]
                if target not in manual["approved"]:
                    return None,"实际回执与预览不同，本次停止，不改走未确认的分支。"
            return answer,note
        first_action=True
        async def action(node):
            nonlocal first_action
            k=node["kind"]
            def result(note,status="ok",ref=""):
                return dict(note=note,status=status,ref=ref,cost="")
            if not guard():
                return result("流程已暂停或执行范围已改变。","skip")
            if first_action and day and _due(self.now(),item) is not True:
                return result("检查期间已错过允许的执行时段，不补跑。","skip")
            first_action=False
            if manual is not None:
                expected=manual["approved"].get(node["id"])
                if not expected:
                    return result("实际回执改变了预览路径，未执行未核对的步骤。","failed")
                if expected["status"]=="skip":
                    return result(expected["note"],"skip")
            if k=="flag":
                row["flag"]=True
                return result("已在本地标记待核对。")
            if k=="review":
                fresh=await self._flow_snapshot(g,item)
                if not guard() or fresh.get("done")!=snap.get("done"):
                    return result("经历发生变化，跳过本次回顾。","skip")
                count=fresh["facts"].get("completed")
                if not count:
                    return result("今天还没有已完成的经历。","skip")
                return result(f"今日完成 {count} 件。详情仅在本人格的生活日记中显示。",ref=fresh["day"])
            if k=="inspect":
                # 只收已经终结的异常，不将这张清单重新纳入巡检。
                seen=set(item["scanned"])
                faults=[r for r in snap.get("faults",[]) if r["id"] not in seen]
                if not faults:
                    return result("没有新的异常任务。","skip")
                batch=faults[-32:]
                # 绝不把原文或外部错误复制到工作流，按原凭据定位到任务记录。
                inspections[node["id"]]=[
                    dict(id=r["id"],at=clock(datetime.fromtimestamp(r["ts"],self.now().tzinfo)),
                         task=TASKS[r["key"]][0],status=r["status"],
                         note="上次结果不明，请核对原任务回执。" if r["status"]=="unknown" else "执行失败，详见原任务记录。")
                    for r in batch]
                seen.update(r["id"] for r in batch)
                item["scanned"]=[r["id"] for r in self.data["events"] if r["id"] in seen]
                row["flag"]=True
                labels="、".join(_label(r,self.now().tzinfo) for r in batch[:3])
                return result(f"巡检 {len(batch)} 条，剩余 {len(faults)-len(batch)} 条留待下次。{labels}",ref=batch[0]["id"])
            if k=="photo" and self.now().strftime("%H:%M")!=g["trigger"]["at"]:
                return result("生活照仅在原定分钟检查。","skip")
            row["steps"].append(dict(id=node["id"],kind=k,status="running",note="准备执行",ms=0,ref="",cost=""))
            self.persist()
            outcome=await tasks.perform(self,node,snap,guard,self._mark_source)
            row["steps"][-1]=step_record(dict(outcome,id=node["id"],kind=k))
            self.persist()
            return outcome

        result=await graph.walk(g,condition,action)
        steps=[step_record(s) for s in result["steps"]]
        for step in steps:
            if step["id"] in inspections:
                step["checks"]=inspections[step["id"]]
        note=result["note"]
        if steps[-1]["kind"]=="end" and len(steps)>1:
            note=steps[-2]["note"]
        row.update(steps=steps,status=result["status"],note=note[:512])

    async def flow_tick(self,*,wait=False):
        if self.closing or self.paused:
            return
        for item in tuple(self.data.get("flows",{}).get("items",[])):
            now=self.now()
            day=now.date().isoformat()
            ident=item["id"]
            if ident in self._flow_busy or not self._flow_allowed(item):
                continue
            t=item["live"]["trigger"]
            if t["type"]=="clock":
                if self.data["claims"].get(_claim(ident),"")>=day:
                    continue
                due=_due(now,item)
                if due is None:
                    continue
                job=self._flow_start(item,"定时",day=day,late=not due,generation=self.pause_generation)
            elif t["type"]=="living":
                candidates=[r for r in self._flow_events(item["live"]) if r["id"] not in item["seen"]
                            and r["completed_at"]>=item["after"]]
                if not candidates:
                    continue
                event=min(candidates,key=lambda r:r["completed_at"])
                source="经历完成 · "+("手动确认" if event["completed_by"]=="manual" else "自动完成")
                job=self._flow_start(item,source,event=event,generation=self.pause_generation)
            else:
                continue
            if wait or any(n["kind"]=="brake" for n in item["live"]["nodes"]):
                await job
            else:
                worker=asyncio.create_task(job)
                self._workers.add(worker)
                worker.add_done_callback(self._workers.discard)
                await asyncio.sleep(0)
