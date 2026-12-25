"""管理入口与实时确认。"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import secrets
import time

from . import flow_graph280 as graph
from .automation_store import TASKS, digest
from .automation_tasks import next_at
from .flow_store280 import attention, empty, MAX_FLOWS
from .flow_runtime280 import FlowRunner, _claim, _slot, personal

_STALE = "流程、授权或运行范围已有变化，请刷新并重新核对。"
_LABELS={"start":"触发","if":"判断","end":"结束","flag":"标记待核对",
         "review":"本地生活回顾","inspect":"任务巡检",**{k:v[0] for k,v in TASKS.items()}}


def _require(ok,msg=_STALE):
    if not ok:
        raise ValueError(msg)


def _next(g,now,used=False):
    t=g["trigger"]
    if t["type"]=="clock":
        hh,mm=map(int,t["at"].split(":"))
        return next_at(now,t["at"],t["days"],used or (now.hour,now.minute)>=(hh,mm))
    return "手动运行" if t["type"]=="manual" else "下一次新完成的经历"


def _info(g,old,costs):
    t=g["trigger"]
    details=[f"适用人格 · {g['persona'] or '默认人格'}" if personal(g) else "范围 · 当前账号"]
    if t["type"]=="clock":
        days="每天" if len(t["days"])==7 else "周"+"、".join("一二三四五六日"[d] for d in t["days"])
        details.append(f"{days} {t['at']}，"+("仅在原定分钟执行" if t["late"]=="skip" else "当天迟到不足两小时可补一次"))
    if old:
        by_id={n["id"]:n for n in old["nodes"]}
        diff=sum(by_id.get(n["id"])!=n for n in g["nodes"])
        removed=len(set(by_id)-{n["id"] for n in g["nodes"]})
        details.append(f"比运行版新增或更改 {diff} 步，移除 {removed} 步。"+
                       ("已更改触发设置。" if g["trigger"]!=old["trigger"] else "")+
                       ("已变更人格。" if g["persona"]!=old["persona"] else ""))
    for n in g["nodes"]:
        kind=n["kind"]
        if kind=="draft":
            details.append("空间须单独允许公开日程和定时撰文。仅存待审核文字草稿，不会发布。")
        if kind in costs:
            details.append(_LABELS[kind]+(" · "+n["sid"] if n.get("sid") else "")+" · "+costs[kind])
        if kind=="brake":
            details.append("紧急暂停会停用所有工作流和主动私聊、生活分享、自动画图、定时群播报、空间发布，须管理员恢复。")
    return details


class Workflow(FlowRunner):
    def flow_badge(self):
        issue=next((r["id"] for r in self.data.get("flows",{}).get("runs",[]) if attention(r)),None)
        return {"flow_issue":issue} if issue else {}

    def flow_has_rule(self,rule):
        return any(self._matches_rule(item,rule) for item in self.data.get("flows",{}).get("items",[]))

    def flow_share_claim(self,rule):
        claims=self.data["claims"]
        last=claims.get(_slot(rule["at"],rule["action"]),"")
        key="rule-"+rule["id"]
        if last>claims.get(key,""):
            claims[key]=last

    def _flow_prior_rules(self,g):
        return graph.conflicts(g,[dict(r,enabled=True) for r in self.data["rules"]])

    @staticmethod
    def _matches_rule(item,rule):
        from .flow_graph280 import conflicts
        return item["enabled"] and bool(conflicts(item["live"],[rule]))

    def _flow_view(self,panel,message="",saved=""):
        now=self.now()
        day=now.date().isoformat()
        f=self.data.get("flows",empty())
        j=getattr(self.owner,"journey260",None)
        names=(j.personas() if j else []) or [""]
        default=names[0]
        legacy=[]
        for r in self.data["rules"]:
            try:
                converted=graph.convert(r,default)
                reason=""
            except ValueError as exc:
                converted,reason=None,str(exc)
            label=r["at"]+" · "+TASKS[r["action"]][0]+("（启用）" if r["enabled"] else "（停用）")
            legacy.append(dict(id=r["id"],graph=converted,label=label,reason=reason))
        items=[]
        for r in f["items"]:
            used=self.data["claims"].get(_claim(r["id"]),"")>=day
            nxt=_next(r["live"],now,used) if r["enabled"] else "已停用"
            if r["enabled"] and not self._flow_allowed(r):
                nxt="已暂停，核对人格和账号" if not self.paused else "紧急暂停"
            items.append(dict(id=r["id"],account=r["account"],version=r["version"],draft=deepcopy(r["draft"]),
                              live=deepcopy(r["live"]),enabled=r["enabled"],next=nxt))
        return dict(revision=self.data["revision"],account=self._account() or "当前本地档案",
                    persona=default,personas=names,writable=bool(panel._writable() and not self.error
                    and not getattr(self.owner,"vault_queued",False)),paused=self.paused,
                    today=day,clock=now.strftime("%H:%M"),templates=graph.templates(default),
                    legacy=legacy,items=items,runs=deepcopy(f["runs"]),message=self.error or message,saved=saved)

    def _flow_commit(self,f,*,rules=None,claims=None):
        # 配置与旧规则原子切换，失败退回旧引用。在途步骤仍指向原运行记录。
        previous=self.data
        self.data=dict(previous,flows=f,revision=previous["revision"]+1)
        if rules is not None:
            self.data["rules"]=rules
        if claims is not None:
            self.data["claims"]=claims
        try:
            self.persist()
        except (ValueError,OSError):
            self.data=previous
            raise

    def _flow_change(self,panel,data,op):
        f=self.data.get("flows",empty())
        ident=data.get("id")
        _require(type(ident) is str)
        if op=="clear":
            selected=next((r for r in f["runs"] if r["id"]==ident),None)
            _require(selected and selected["status"]!="running")
            rows=[dict(r,checked=True) if r is selected else r for r in f["runs"]]
            self._flow_commit(dict(f,runs=rows))
            return self._flow_view(panel,"仅标记为已核对，没有重新执行。")
        item=self._flow_item(ident)
        _require(item or (op=="save" and not ident))
        if op=="save":
            g=deepcopy(data.get("graph"))
            problems=graph.validate(g,draft=True)
            if problems:
                raise ValueError(problems[0]["note"])
            if not item:
                _require(len(f["items"])<MAX_FLOWS,"最多保留 24 条流程。")
                ident=secrets.token_hex(8)
                entry=dict(id=ident,account=self._account(),version=0,draft=g,live=None,enabled=False,
                           after=0,seen=[],scanned=[])
                self._flow_commit(dict(f,items=f["items"]+[entry]))
            else:
                # 保持执行中的 live 及其引用不变。
                previous=item["draft"]
                item["draft"]=g
                try:
                    self._flow_commit(f)
                except (ValueError,OSError):
                    item["draft"]=previous
                    raise
            return self._flow_view(panel,"已保存草稿，运行版本不变。",ident)
        rows=[r for r in f["items"] if r is not item]
        if op=="disable":
            rows=[dict(r,enabled=False) if r is item else r for r in f["items"]]
        self._flow_commit(dict(f,items=rows))
        return self._flow_view(panel,"已暂停此流程。" if op=="disable" else "已删除流程，运行记录仍保留。")

    async def _flow_trial(self,g,snap):
        async def condition(node,previous):
            return self._checked(node,snap,previous)
        async def action(node):
            k=node["kind"]
            issue=next((i["note"] for i in snap["issues"] if i["id"]==node["id"]),"")
            issue=issue or snap.get("blocked",{}).get(k,"")
            if k=="draft" and not issue and not snap["facts"].get("materials"):
                issue="未找到可用生活素材。"
            if k=="life" and snap["facts"].get("planned"):
                issue="今天已有日程，不覆盖。"
            if k=="review" and not snap["facts"].get("completed"):
                issue="今天还没有完成记录。"
            return dict(status="skip" if issue else "ok",note=issue or "只读试演，假设「"+_LABELS[k]+"」完成。",
                        cost=snap["costs"].get(k,""),ref="")
        trial=await graph.walk(g,condition,action)
        return dict(trial,issues=snap["issues"],note="只读快照，未运行任何动作。"+trial["note"])

    async def _flow_plan(self,item,op):
        g=item["draft" if op=="enable" else "live"]
        _require(g and (op=="enable" or item["enabled"]),"需先核对并启用流程。")
        issues=graph.validate(g)
        response=dict(can=False,issues=issues,info=[],conflicts=[],next="",steps=[])
        if issues:
            return response,{},[],""
        snap=await self._flow_snapshot(g,item)
        issues.extend(snap["issues"])
        conflicts=graph.conflicts(g,self.data["rules"])
        if self.paused:
            issues.append(dict(id="",note="当前已紧急暂停，请先核对自动化状态。"))
        scope=self.owner.connection_scope
        if getattr(scope,"pending",None) or getattr(scope,"error",""):
            issues.append(dict(id="",note="账号正在切换或绑定异常，请先在运行状态核对。"))
        if item["account"]!=self._account():
            issues.append(dict(id="",note="账号绑定已变化，请核对当前账号并复制为新草稿。"))
        if item["id"] in self._flow_busy:
            issues.append(dict(id="",note="此流程仍在运行，请先核对回执。"))
        if op=="run" and any(n["kind"]=="photo" for n in g["nodes"]) and self.now().strftime("%H:%M")!=g["trigger"]["at"]:
            issues.append(dict(id="",note="生活照仅在原定分钟检查。"))
        if op=="run" and conflicts:
            issues.append(dict(id="",note="请先解决与旧规则的冲突。"))
        response["conflicts"]=[r["at"]+" · "+TASKS[r["action"]][0] for r in conflicts]
        response["info"]=_info(g,item["live"] if op=="enable" else None,snap["costs"])
        today=self.now().date().isoformat()
        claimed=any(self.data["claims"].get(k,"")>=today for k in
                    [_claim(item["id"])]+["rule-"+r["id"] for r in self._flow_prior_rules(g)])
        response["next"]=_next(g,self.now(),claimed)
        response["steps"]=(await self._flow_trial(g,snap))["steps"]
        response["can"]=not issues
        # 签名不带计时或临时文案，保留会话版本、实际判断路径、素材与授权。
        sig=digest([g,snap["signature"],snap.get("done"),conflicts,claimed,
                    [(s["id"],s["status"]) for s in response["steps"]],
                    [r["id"] for r in snap.get("faults",[])]])
        return response,snap,conflicts,sig

    def _publish(self,item,conflicts,replace):
        _require(not conflicts or replace is True,"已保留旧规则。若要替换，请重新预览并确认。")
        now=self.now()
        new=deepcopy(item["draft"])
        deployed=dict(item,live=new,version=item["version"]+1,enabled=True,after=now.timestamp(),
                      seen=self.flow_baseline(new),account=self._account())
        f=self.data["flows"]
        rules=[dict(r,enabled=False) if r in conflicts else r for r in self.data["rules"]]
        claims=dict(self.data["claims"])
        for r in self._flow_prior_rules(new):
            last=claims.get("rule-"+r["id"],"")
            key=_claim(item["id"])
            if last>claims.get(key,""):
                claims[key]=last
        self._flow_commit(dict(f,items=[deployed if r is item else r for r in f["items"]]),rules=rules,claims=claims)

    async def flow_handle(self,panel,data):
        op=data["action"].removeprefix("flow_")
        if op=="get":
            return self._flow_view(panel)
        if op=="simulate":
            g=data.get("graph")
            issues=graph.validate(g)
            if issues:
                return dict(status="failed",issues=issues,note=issues[0]["note"],steps=[])
            if data.get("sample") is not None:
                return await graph.simulate(g,data["sample"])
            return await self._flow_trial(g,await self._flow_snapshot(g))
        _require(panel._writable() and not self.error and not self.closing and
                 not getattr(self.owner,"vault_queued",False),"工作流暂时只读，未保存。")
        _require(type(data.get("revision")) is int and data["revision"]==self.data["revision"]
                 and data.get("confirm") is True)
        if op in ("save","remove","disable","clear"):
            return self._flow_change(panel,data,op)
        mode=data.get("op")
        item=self._flow_item(data.get("id"))
        _require(item and mode in ("enable","run") and op in ("preview","confirm"))
        pool=panel.__dict__.setdefault("_flow_previews",{})
        ticket=self._binding(panel)
        scope=self.owner.connection_scope
        key=(ticket,item["id"],mode,repr(getattr(scope,"pending",None)),self.now().utcoffset())
        if op=="confirm":
            token=data.get("token")
            entry=pool.pop(token,None) if type(token) is str else None
            _require(entry and entry[0]==key and entry[1]>time.monotonic())
        info,snap,conflicts,sig=await self._flow_plan(item,mode)
        _require(key[3:]==(repr(getattr(scope,"pending",None)),self.now().utcoffset()))
        _require(panel._writable() and self._binding(panel)==ticket and item is self._flow_item(item["id"]))
        if op=="preview":
            token=""
            if info["can"]:
                while len(pool)>=24:
                    pool.pop(next(iter(pool)))
                token=secrets.token_urlsafe(24)
                pool[token]=(key,time.monotonic()+120,sig)
            return dict(info,token=token)
        _require(info["can"] and sig==entry[2] and time.monotonic()<entry[1])
        if mode=="enable":
            self._publish(item,conflicts,data.get("replace"))
            return self._flow_view(panel,"已启用核对过的版本。",item["id"])
        snap["approved"]={s["id"]:s for s in info["steps"]}
        snap["binding"]=ticket
        snap["panel"]=panel
        worker=asyncio.create_task(self._flow_start(item,"手动",manual=snap))
        self._workers.add(worker)
        worker.add_done_callback(self._workers.discard)
        _require(await asyncio.shield(worker),"未启动，请检查流程和运行记录。")
        return self._flow_view(panel,"本次处理已记录，请核对各步结果。")

