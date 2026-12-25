"""把连续生活接入成长档案、面板和聊天。后台只读日程，从不取得发送服务。"""
from __future__ import annotations

from copy import deepcopy
import time

from . import automation_hooks as jobs, life, life_state, living270, living_chat270, recall
from .journey_store260 import fresh, log_change
from .util import now_local


class Living:
    def _living_clock(self):
        manager=jobs.manager(self.brain)
        generation=manager.generations.get("life",0) if manager else 0
        return f"{self.boot}/{self._generation()}/{generation}/{self.brain._life_stamp()}"

    def _living_stop(self,key):
        if not self.brain.life_on():
            return "日程与生活总开关已关闭。"
        if not self._running() or not jobs.allowed(self.brain,"life"):
            return "生活自动化暂时停用，活动不会推进。"
        if key not in self.live_personas():
            return "当前没有使用此人格的会话，活动暂不推进。"
        return ""

    def _living_context(self,p,ctx,key):
        s=p["living"]
        ctx.pace=s["pace"]
        ctx.living=bool(ctx.pace)
        ctx.goals=p["goals"] if p["features"]["goals"] else None
        ctx.clock=self._living_clock()
        ctx.stopped=self._living_stop(key)
        ctx.allowed=not ctx.stopped
        ctx.slots=life.load_slots(self.db.life_get(ctx.day)) if ctx.allowed else []
        ctx.energy=round(life_state.energy(ctx.slots,ctx.dt.hour*60+ctx.dt.minute)[0])
        if ctx.goals and ctx.goals["days"]:
            last=ctx.goals["days"][-1]
            if last["day"]==ctx.day:
                ctx.energy=max(0,min(100,ctx.energy+round((last["score"]-54)/6)))
        ctx.world=self.brain.life_world() or []
        if isinstance(ctx.world,str):
            ctx.world=ctx.world.splitlines()
        ctx.ideas=life.load_ideas(self.db,ctx.day) if ctx.pace else []
        return ctx

    def _living_version(self,key,p):
        return self.version(key,p)+"."+p["living"]["rev"]

    def _living_view(self,key,names,writable):
        with self.db.serialized():
            p=self.profile(key) or fresh()
            ctx=self._living_context(p,self.context(p),key)
            return dict(living270.view(p["living"],ctx),revision=self._living_version(key,p),
                        persona=key,personas=names,bad=self.bad,writable=bool(writable and not self.bad))

    async def living_handle(self,panel,data,key,names):
        action=data["action"]
        if action=="living_preview":
            return {"preview":living270.preview(now_local(self.brain.tz_hours),data.get("pace"),data.get("surprises"),
                                                  self.brain.life_world() or (),life.load_ideas(self.db,now_local(self.brain.tz_hours).strftime("%Y-%m-%d")))}
        note=""
        if action=="living_set":
            rev=data.get("revision")
            if not panel._writable() or self.bad:
                raise ValueError("连续生活只读，未保存。")
            if data.get("confirm") is not True or not isinstance(rev,str) or not rev:
                raise ValueError("请核对并确认操作。")
            def save(p,ctx):
                if not panel._writable() or self.owner.vault_queued or self.brain.closed:
                    raise ValueError("插件正在停用或恢复，连续生活暂不可写入。")
                if rev!=self._living_version(key,p):
                    raise ValueError("经历已变化，请刷新后重试。")
                self._living_context(p,ctx,key)
                before=deepcopy(ctx.goals)
                msg=living270.apply(p["living"],data.get("op"),data.get("args"),ctx)
                living270.validate(p["living"])
                if before!=ctx.goals:
                    log_change(p,"goals","手动确认模拟活动，已更新目标。",ctx)
                return msg
            note=await self.change(key,save,admin=True)
            self.next_scan=0
        elif action!="living_get":
            raise ValueError("无法识别连续生活操作。")
        result=await self.db.run(self._living_view,key,names,panel._writable())
        if note:
            result["message"]=note
        return result

    def advance_living(self,p,ctx,key):
        self._living_context(p,ctx,key)
        if not ctx.allowed:
            return
        before=deepcopy(ctx.goals)
        living270.tick(p["living"],ctx)
        if before!=ctx.goals:
            log_change(p,"goals","模拟经历有新进展，已更新手账。",ctx)

    def _living_focus(self,key,sid,uid):
        row=self.followups.get((key,sid,uid))
        if not row or row[1]<time.monotonic() or any(recall.recalled(self.brain,n) for n in row[2]):
            self.followups.pop((key,sid,uid),None)
            return ""
        return row[0]

    def _living_chat(self,key,sid,uid,text,prior):
        with self.db.serialized():
            p=self.profile(key)
            if not p or not p["living"]["pace"] or not self.brain.life_on():
                return None
            ctx=self.context(p,sid=sid,uid=uid,text=text)
            ctx.names=tuple(self.brain.bot_names())
            s=p["living"]
            hint=living_chat270.hint(s,ctx,prior)
            if not hint:
                return None
            # 在人格、日期和时段复核前不使用上轮“正在进行”的快照。
            if any(r["state"]==living270.ACTIVE for r in s["items"]):
                s=living270.project(s,self._living_context(p,ctx,key))
                hint=living_chat270.hint(s,ctx,prior)
            if not hint:
                return None
            return key,sid,uid,p["living"]["rev"],living_chat270.focus(s,ctx,prior),hint

    async def living_hint(self,event,sid,uid,text):
        key=self.live_key(event.unified_msg_origin)
        p=self.profile(key)
        if not p or not p["living"]["pace"] or not p["living"]["items"]:
            return None
        prior=self._living_focus(key,sid,uid)
        return await self.db.run(self._living_chat,key,sid,uid,text,prior)

    def still_valid(self,event,entry):
        key=entry[0]
        p=self.profile(key)
        return bool(p and self.brain.life_on() and self.live_key(event.unified_msg_origin)==key
                    and p["living"]["pace"] and p["living"]["rev"]==entry[3])

    def remember_living(self,event,key,sid,uid,mid):
        from .chat.state import EXTRA_IDS
        self.followups.pop((key,sid,uid),None)
        entry=event.get_extra("bf_living")
        if entry and entry[:3]==(key,sid,uid) and self.still_valid(event,entry) and entry[4]:
            if len(self.followups)>=256:
                del self.followups[next(iter(self.followups))]
            ids=tuple(event.get_extra(EXTRA_IDS) or ())+(mid,)
            self.followups[key,sid,uid]=(entry[4],time.monotonic()+900,ids)
