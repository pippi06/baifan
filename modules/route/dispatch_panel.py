"""分流控制台：沿用配置备份机制，只动态发布已核对过的三个路由字段。"""
from __future__ import annotations

import hashlib
import secrets
import time
from copy import deepcopy

from ...panel.common import PanelError
from ...panel.configuration import _KEY, _check_value, _commit, _encoded, _get, _sensitive
from .dependencies import inventory, language, migrate
from .dispatch_rules import (
    CHAT, SCOPES, TASKS, check_config, check_defaults, check_new_ids, effective, label, require, valid_id,
)

_MUTATIONS = dict(save={"config"}, favorite={"name", "defaults"}, delete={"name"}, apply={"token"},
                  undo=set(), temp={"scope", "provider", "minutes", "rounds"}, stop=set())


class DispatchPanel:
    def _visible(self, values):
        key = _get(self.owner.config, _KEY)
        return {k: value if label(value) and not _sensitive(value, key) else "" for k, value in values.items()}

    def _rev(self, panel, providers):
        raw = _encoded([panel._revision, self.state, self._defaults(), self._defaults(False), self.enabled, providers])
        return hashlib.sha256(raw).hexdigest()[:32]

    def _view(self, panel, providers, message=""):
        temp = self._temporary(time.time())
        undo = self.state["undo"]
        saved = self._defaults(False)
        # 批量填入跳过单独指定的模型（含待重载和“做梦”继承的记忆模型），只需把任务名传给页面。
        defaults_in_use = [task for task in TASKS if self._task_default(task)
                           or self._task_default(task, self.owner.config)]
        return dict(revision=self._rev(panel, providers), enabled=self.enabled,
                    writable=bool(panel._writable() and not self.error),
                    providers=list(providers.values()), defaults=self._visible(saved), active=self._visible(self._defaults()),
                    scopes=dict(SCOPES), tasks=list(TASKS), task_defaults=defaults_in_use, config=deepcopy(self.state["config"]),
                    temporary={k: v for k, v in temp.items() if k != "id"} if temp else None,
                    schemes=deepcopy(self.state["schemes"]), undo=bool(undo and undo["after"] == saved),
                    dependencies=inventory(self, providers), health=self.health.view(), history=deepcopy(self.health.rows),
                    message=message or self.error or self.temp_error or self.muted_note() or self.health.warning)

    def _preview(self, panel, providers, defaults):
        require(self.enabled, "分流未开启。请先开启分流模块与分流设置并重载。")
        check_defaults(defaults, lambda p: type(p) is str and p in providers)
        now = time.time()
        before = self._visible(self._defaults())
        changes = [dict(scope=s, before=effective(before, s), after=effective(defaults, s),
                        inherited=s == "admin_private" and not defaults[s]) for s in SCOPES]
        pin, warning = "", ""
        admin = changes[-1]
        if admin["inherited"] and admin["before"] != admin["after"]:
            warning = "管理员私聊留空，会跟随普通私聊一起变化。"
            if admin["before"] in providers:
                pin = admin["before"]
            elif not admin["before"]:
                host = self._host_default(None)
                if host in providers:
                    pin = host
                    warning += "原先跟随 AstrBot，可固定当前全局默认。各会话的单独选择可能不同。"
                else:
                    warning += "原先跟随 AstrBot，各会话可能不同，请按需单独选择。"
        if self._visible(self._defaults(False)) != self._defaults(False):
            warning += "未显示的异常标识会被替换，请先核对原设置。"
        self._previews = {k: v for k, v in self._previews.items() if v[0] > now}
        while len(self._previews) >= 16:
            self._previews.pop(next(iter(self._previews)))
        token = secrets.token_urlsafe(24)
        self._previews[token] = (now + 180, self._rev(panel, providers), defaults.copy())
        return dict(changes=changes, warning=warning, pin=pin, token=token)

    def _switch(self, panel, providers, token=None, *, undo=False):
        require(self.enabled, "当前分流已关闭，请先开启后重载。")
        state, before = deepcopy(self.state), self._defaults(False)
        if undo:
            previous = state["undo"]
            require(previous and before == previous["after"], "原设置已更改，没有可撤回的切换。")
            values = previous["before"]
            state["undo"] = None
        else:
            require(type(token) is str)
            preview = self._previews.pop(token, None)
            require(preview and preview[0] > time.time() and preview[1] == self._rev(panel, providers),
                    "切换核对已过期，请重新核对。")
            values = preview[2]
            state["undo"] = dict(before=before, after=values) if before == self._visible(before) else None
        check_defaults(values, lambda pid: type(pid) is str and pid in providers)
        require(values != before or values != self._defaults(), "已是当前模型，无需重复切换。")
        candidate = deepcopy(dict(self.owner.config))
        applied = []
        for scope, pid in values.items():
            path = "route." + scope
            _check_value(path, pid)
            candidate.setdefault("route", {})[scope] = pid
            applied.append(path)
        # 先写线路撤销信息。若旧版配置写入或自动备份失败，恢复原分流文件。
        self._write(state, lambda: _commit(panel, candidate, applied))
        route = self.owner.modules["route"]
        route.config = {**route.config, **values}
        panel._revision = secrets.token_urlsafe(18)
        self._previews.clear()

    def _simulate(self, data, providers):
        task, scope = data.get("task", CHAT), data.get("scope", "group")
        group, user = data.get("group", ""), data.get("user", "")
        text, image, tools = data.get("text", ""), data.get("image", False), data.get("tools", False)
        require(task in (*TASKS, CHAT) and type(scope) is str and scope in SCOPES)
        require((not group or valid_id(group)) and (not user or valid_id(user)), "请核对群号和用户号。")
        require(type(text) is str and len(text) <= 20000 and type(image) is bool and type(tools) is bool)
        if scope != "group":
            group = ""
        result = self.plan(task, scope=scope, group=group, user=user, text=text, image=image, tools=tools, simulate=True)
        result.pop("temporary", None)
        route = self.owner.modules.get("route")
        target = group if scope == "group" else user
        if target and route and not route.allowed("groups" if scope == "group" else "people", target):
            result.update(blocked=True, provider="", fallback="", model="", reason="名单已关闭该会话")
            result["steps"].insert(0, "该会话未获名单许可，实际消息不会进入模型")
        for key in ("configured", "provider", "fallback"):
            if result[key] not in providers:
                result[key] = ""
        result["model"] = providers.get(result["provider"], {}).get("model", "")
        if not result["blocked"] and (not result["provider"] or result["reason"] == "跟随 AstrBot"):
            result["steps"].append("跟随宿主时按当前默认值模拟，真实会话可能单独指定模型")
        return result

    async def handle(self, panel, data):
        """Session 与管理员身份由控制器校验。本函数内不挂起，核对和提交串行完成。"""
        if self.owner._stopping or self.owner._blocked or panel._closed:
            raise PanelError("分流服务未就绪，请刷新后再试。", "unavailable")
        op = data["action"][len("dispatch_"):]
        providers = self._providers()
        if op == "get":
            return self._view(panel, providers)
        if op == "simulate":
            return self._simulate(data, providers)
        if not panel._writable() or self.error:
            raise PanelError(self.error or "当前配置不可写。", "unavailable")
        rev = self._rev(panel, providers)
        if data.get("revision") != rev:
            raise PanelError("模型或分流设置已变动，请刷新后重新核对。", "conflict")
        if op in ("language_preview", "language_apply"):
            return language(self, panel, data, providers, rev, op == "language_apply")
        if op in ("migration", "migrate"):
            return migrate(self, panel, data, providers, rev, op == "migrate")
        if op == "preview":
            return self._preview(panel, providers, data.get("defaults"))
        require(op in _MUTATIONS and data.get("confirm") is True and
                set(data) - {"session", "action", "revision", "confirm"} == _MUTATIONS[op],
                "请先核对并确认本次分流操作。")
        if op in ("apply", "undo"):
            self._switch(panel, providers, data.get("token"), undo=op == "undo")
            return self._view(panel, providers, ("已撤回切换，下一轮生效。" if op == "undo" else "已确认切换，下一轮生效。")
                              + self.muted_note())
        state = deepcopy(self.state)
        secret = _get(self.owner.config, _KEY)

        def valid(pid):
            return type(pid) is str and pid in providers

        if op == "save":
            cfg = data["config"]
            check_config(cfg, valid)
            check_new_ids(self.state.get("config"), cfg)
            require(not _sensitive(cfg["smart"]["keywords"], secret), "关键词请勿填写凭据。")
            state["config"] = deepcopy(cfg)
            message = "已保存分流规则。" + ("下一轮生效。" if self.enabled else "请开启分流并重载后使用。")
        elif op == "favorite":
            name = data["name"]
            require(label(name, 32) and not _sensitive(name, secret), "方案名限 1 到 32 字，请勿填写凭据。")
            check_defaults(data["defaults"], valid)
            state["schemes"][name] = data["defaults"].copy()
            message = "已收藏三项聊天设置，当前模型不变。"
        elif op == "delete":
            name = data["name"]
            require(type(name) is str and name in state["schemes"], "方案已删除，请刷新。")
            del state["schemes"][name]
            message = "已删除方案，当前设置不变。"
        elif op == "temp":
            require(self.enabled, "请先开启分流并重载。")
            require(not self._temporary(time.time()), "请先结束原来的临时分流。")
            scope, pid, rounds, minutes = (data[k] for k in ("scope", "provider", "rounds", "minutes"))
            require(type(scope) is str and scope in SCOPES and valid(pid), "请核对范围和临时提供商。")
            require(type(rounds) is int and 0 <= rounds <= 1000 and type(minutes) is int and 1 <= minutes <= 10080,
                    "请填写 0 到 1000 轮和 1 到 10080 分钟。")
            state["temporary"] = dict(scope=scope, provider=pid, remaining=rounds or None,
                                      expires=int(time.time()) + minutes * 60, id=secrets.token_hex(12))
            message = "已启用临时分流。"
        else:
            state["temporary"] = None
            message = "已结束临时分流，下一轮恢复常规选择。"
        self._write(state)
        if op in ("save", "stop"):
            message += self.muted_note()
        return self._view(panel, providers, message)
