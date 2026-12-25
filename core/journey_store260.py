"""成长档案。复用账号的聊天库，按宿主人格分开。只有落盘成功才发布下一版快照。"""
from __future__ import annotations

import copy
import json
import secrets
from types import SimpleNamespace

from astrbot.api import logger

from . import bonds260, goals260, interests260, reading260, living270
from .util import now_local

MODULES = {"interests": interests260, "bonds": bonds260, "goals": goals260, "reading": reading260}
LABELS = {"interests": "兴趣成长", "bonds": "亲疏关系", "goals": "目标与生活", "reading": "外部见闻"}
KEY = "journey260:v1"
MAX_SIZE = 8*1024*1024
NO_UNDO = {"reset", "remove", "clear", "remove_moment", "block", "unblock", "remove_source"}


def token():
    return secrets.token_hex(12)


def fresh():
    return dict(features=dict.fromkeys(MODULES, False), log=[], undo={}, rev="", epoch="", living=living270.defaults(),
                **{name: module.defaults() for name, module in MODULES.items()})


def verify_flags(flags):
    if (type(flags) is not dict or flags.keys() != MODULES.keys()
            or not all(type(flag) is bool for flag in flags.values())):
        raise ValueError("请核对四个成长开关。")


def decode(raw):
    if raw is None:
        return {}
    if len(raw) > MAX_SIZE:
        raise ValueError
    obj = json.loads(raw)
    if type(obj) is not dict or len(obj) > 32:
        raise ValueError
    for key, p in obj.items():
        # 2.6 原有数据仍按原结构识别。内存补齐新字段，只有实际修改时才写回。
        if type(p) is dict and "living" not in p:
            p["living"]=living270.defaults()
        if len(key) > 256 or type(p) is not dict or set(p) != set(fresh()):
            raise ValueError
        verify_flags(p["features"])
        living270.validate(p["living"])
        if (not all(type(p[k]) is dict for k in MODULES) or type(p["log"]) is not list
                or type(p["undo"]) is not dict or type(p["rev"]) is not str or type(p["epoch"]) is not str):
            raise ValueError
        reading260.validate(p["reading"])
        if p["reading"].get("share_enabled") and not p["features"]["reading"]:
            raise ValueError
        for row in p["log"]:
            if not all(type(row[k]) is str for k in ("id","at","section","note")):
                raise ValueError
        for section, before in p["undo"].items():
            if section not in MODULES or section == "reading" or not isinstance(before.get("data"), dict):
                raise ValueError
    return obj


def log_change(p, section, note, ctx, before=None):
    if not note:
        return
    history = p["log"]
    ref = token()
    p["undo"].pop(section, None)
    if before is not None and section in ("interests","bonds","goals"):
        p["undo"][section] = {"id":ref, "data":before}
    history.insert(0, dict(id=ref, section=section, at=ctx.dt.strftime("%Y-%m-%d %H:%M"), note=str(note)[:120]))
    del history[60:]
    ids = {row["id"] for row in history}
    p["undo"] = {k:v for k,v in p["undo"].items() if v["id"] in ids}


def update(p, section, op, args, ctx):
    if type(args) is not dict or type(op) is not str or type(section) is not str:
        raise ValueError("请检查操作和输入内容。")
    if section == "settings" and op == "save":
        flags=args.get("features")
        verify_flags(flags)
        diffs=[("开启" if flags[k] else "关闭")+LABELS[k] for k in flags if flags[k]!=p["features"][k]]
        if not diffs:
            return "开关保持不变。"
        p["features"] = dict(flags)
        if not flags["reading"]:
            reading260.cancel(p["reading"])
            p["reading"].update(share_enabled=False,share_groups="")
        note="、".join(diffs)
    elif section == "settings" and op == "undo":
        key=next((k for k,v in p["undo"].items() if v["id"]==args.get("id")), None)
        if not key:
            raise ValueError("记录已变化，当前操作无法撤销。")
        p[key]=p["undo"].pop(key)["data"]
        note="已撤销"+LABELS[key]+"的最近一次变化。"
    elif section in MODULES:
        if section=="reading" and op=="sharing" and args.get("share_enabled") and not p["features"]["reading"]:
            raise ValueError("请先单独开启外部见闻，再授权分享。")
        data=p[section]
        previous=copy.deepcopy(data)
        note=MODULES[section].apply(data,op,args,ctx)
        if data!=previous:
            if op in NO_UNDO:
                # 删除时连同旧说明和可回退的副本清除，避免通过记录恢复。
                p["log"]=[row for row in p["log"] if row["section"]!=section]
                p["undo"].pop(section,None)
                note=LABELS[section]+"记录已更新。"
            log_change(p,section,note,ctx,None if op in NO_UNDO else previous)
        return note
    else:
        raise ValueError("无法识别成长操作。")
    log_change(p,"settings",note,ctx)
    return note


class Store:
    def __init__(self, owner):
        self.owner,self.brain=owner,owner.brain
        self.db=self.brain.db
        self.profiles={}
        self.bad=False
        self._empty={}

    def _load(self):
        try:
            with self.db.serialized():
                profiles=decode(self.db.kv_get(KEY,None))
                for p in profiles.values():
                    self.render(p,self.context(p))
                self.profiles=profiles
                self.db.journey260=self
        except Exception as exc:
            self.bad=True
            logger.warning("[白饭] 成长档案暂不可用，已停用本版新增功能，原数据保留。%s",type(exc).__name__)

    async def load(self):
        await self.db.run(self._load)

    def profile(self,key):
        return self.profiles.get(key) if not self.bad else None

    def context(self,p,**fields):
        dt=now_local(self.brain.tz_hours)
        ctx=SimpleNamespace(now=dt.timestamp(),dt=dt,day=dt.date().isoformat(),
                            text="",reply="",uid="",sid="",mid="",likes=[],agenda="",living=bool(p["living"]["pace"]))
        vars(ctx).update(fields)
        social=self.owner.social250
        if social.cfg["interests"]:
            ctx.likes=[item["name"] for item in social._ordered()][:8]
        if p["features"]["interests"]:
            ctx.likes=list(dict.fromkeys(interests260.active(p["interests"],ctx)+ctx.likes))[:8]
        return ctx

    def version(self,key,p):
        if p["rev"]:
            return p["rev"]
        # 同一份空档案在修改前保持相同的版本，切换人格后不共用版本号。
        return self._empty.setdefault(key,token())

    @staticmethod
    def render(p,ctx):
        return {section:module.view(p[section],ctx) for section,module in MODULES.items()}

    def view(self,key,personas,writable):
        p=self.profile(key) or fresh()
        ctx=self.context(p)
        ids={v["id"] for v in p["undo"].values()}
        return copy.deepcopy(dict(features=p["features"],revision=self.version(key,p),bad=self.bad,
            persona=key,personas=personas,writable=bool(writable and not self.bad),
            log=[dict(row,undo=row["id"] in ids) for row in p["log"]],**self.render(p,ctx)))

    def _change(self,key,fn,revision=None,guard=None,admin=False):
        """持有库锁期间只运行本地计算，不等待网络与模型。"""
        with self.db.serialized():
            if self.bad:
                raise ValueError("成长档案异常，已暂停写入，请核对备份。")
            if guard is not None and not guard():
                return None
            current=self.profiles.get(key) or fresh()
            if revision is not None and revision!=self.version(key,current):
                raise ValueError("档案已更新，请刷新后再试。")
            nxt=copy.deepcopy(current)
            result=fn(nxt,self.context(nxt))
            if nxt["goals"]["items"]!=current["goals"]["items"]:
                # 页面仍停在前一步时，拒绝把旧点击结算到下一步。
                if not admin:
                    nxt["rev"]=token()
                if nxt["living"]["items"]:
                    living270.unlink(nxt["living"],nxt["goals"],self.context(nxt))
            if nxt["living"]["items"] and (nxt["features"]["goals"]!=current["features"]["goals"]
                    or nxt["goals"]["items"]!=current["goals"]["items"]):
                running=next((r for r in nxt["living"]["items"] if r["state"]==living270.ACTIVE),None)
                if running and running["goal"]:
                    ctx=self.context(nxt)
                    if not nxt["features"]["goals"] or running["goal"] not in goals260.candidates(nxt["goals"],ctx):
                        living270.park(nxt["living"],ctx,"关联目标已暂停或改期。")
            if nxt==current:
                return result
            if len(key)>256 or (key not in self.profiles and len(self.profiles)>=32):
                raise ValueError("成长档案最多保存 32 个宿主人格。")
            # 后台阅读、聊天和自然衰减不使开关页过期。管理写入仍使用乐观锁；
            # 自动操作使用记录 ID、最新状态校验和自己的请求令牌。
            if admin:
                nxt["epoch"]=token()
                nxt["rev"]=token()
            profiles={**self.profiles,key:nxt}
            self._persist(profiles)
            return result

    def _persist(self,profiles):
        raw=json.dumps(profiles,ensure_ascii=False,allow_nan=False,separators=(",",":"))
        if len(raw.encode())>MAX_SIZE:
            raise ValueError("成长档案空间不足，请先清理不需要的记录。")
        with self.db.transaction():
            self.db.kv_set(KEY,raw)
            self.db.after_commit(lambda: setattr(self, "profiles", profiles))

    async def change(self,*args,**kwargs):
        return await self.db.run(self._change,*args,**kwargs)


def forgotten(db,mids,texts,*,subject=""):
    store=getattr(db,"journey260",None)
    if not store or store.bad or not store.profiles:
        return
    uid=subject[2:] if subject.startswith(("u:","p:")) else ""
    sid=subject if subject.startswith("g:") else ""
    # 同一外层事务内可能连续遗忘多项，始终从未提交的最新行继续清理。
    profiles=decode(db.kv_get(KEY,None))
    changed=False
    for p in profiles.values():
        affected=set()
        for section,module in MODULES.items():
            states=[p[section]]
            if section in p["undo"]:
                states.append(p["undo"][section]["data"])
            for data in states:
                before=copy.deepcopy(data)
                module.forget(data,uid,sid,texts)
                if before!=data:
                    affected.add(section)
        old_rev=p["living"]["rev"]
        living270.forget(p["living"],uid,sid,texts)
        if "goals" in affected:
            living270.unlink(p["living"],p["goals"],store.context(p))
        if old_rev!=p["living"]["rev"]:
            affected.add("living")
        if affected:
            for section in affected:
                p["undo"].pop(section,None)
            p["log"]=[entry for entry in p["log"] if entry["section"] not in affected]
            p.update(rev=token(),epoch=token())
            changed=True
    if changed:
        store._persist(profiles)
