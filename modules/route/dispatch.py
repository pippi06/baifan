"""分流选择器。模拟和实际请求走相同的纯本地判断，绝不自行调用模型。"""
from __future__ import annotations

import json
import time
from collections import deque
from copy import deepcopy
from pathlib import Path
from weakref import WeakValueDictionary

from astrbot.api import logger

from ...core.finance_budget import OPTIONAL_TASKS
from ...core.usage import safe_id
from ...panel.common import PanelError
from ...panel.configuration import _KEY, _encoded, _get, _provider_ids, _replace_bytes, _sensitive
from ...settings import _unique
from .dispatch_health import Health
from .dispatch_panel import DispatchPanel
from .dispatch_rules import (
    CHAT, LIMIT, MUTED, SCOPES, check_state, effective, empty_config, empty_state, label, require, retryable,
)


def _meta(provider, pid):
    try:
        model = safe_id(provider.get_model())
    except Exception:
        model = ""
    conf = getattr(provider, "provider_config", None) or {}
    modalities = conf.get("modalities")
    # AstrBot 4.30.4 的空列表是兼容旧设置的不限能力，未声明与空列表含义不同。
    return dict(id=pid, model=model,
                image=isinstance(modalities, list) and (not modalities or "image" in modalities),
                tools=isinstance(modalities, list) and (not modalities or "tool_use" in modalities))


class Dispatch(DispatchPanel):
    retryable = staticmethod(retryable)

    def __init__(self, owner):
        self.owner = owner
        self.context = owner.context
        self.path = Path(owner.brain.data_dir) / "dispatch.json"
        self.state = empty_state()
        self.raw = None
        self.error = ""
        self.temp_error = ""
        self.paused_temp_id = None
        self.health = Health(owner.brain)
        self._previews = {}
        self._used = deque(maxlen=1024)
        # 候选消息可能因前缀、合并或宿主许可而消失，不让未送出的事件被这里持有。
        self._reserved = WeakValueDictionary()
        try:
            self.raw = self._read()
            if self.raw is not None:
                self.state = check_state(json.loads(self.raw.decode("utf-8-sig"), object_pairs_hook=_unique))
        except (ValueError, TypeError, OSError, RecursionError, PanelError):
            self.error = ("分流设置文件 dispatch.json 坏了，白饭先不说话，免得用错模型。原文件没有动。"
                          "请在「备份与恢复」用备份恢复，或把这个文件改名后重新设一遍，再重载白饭。")
            logger.warning("[白饭·分流] %s", self.error)

    @property
    def enabled(self):
        route = self.owner.modules.get("route")
        return bool(route and route.config.get("enabled", True) and getattr(self.owner, "_running", {}).get("route", True))

    def _read(self):
        if self.path.is_symlink():
            raise ValueError
        if not self.path.exists():
            return None
        if not self.path.is_file() or self.path.stat().st_size > LIMIT:
            raise ValueError
        return self.path.read_bytes()

    def _write(self, state, commit=None):
        if self.error:
            raise PanelError(self.error, "unavailable")
        raw = _encoded(check_state(state))
        require(len(raw) <= LIMIT, "分流数据过大，请删除不需要的方案后再试。")
        try:
            if self._read() != self.raw:
                raise PanelError("磁盘分流设置有变化，请重载后操作。", "conflict")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _replace_bytes(self.path, raw)
            if commit:
                try:
                    commit()
                except Exception:
                    if self.raw is None:
                        self.path.unlink(missing_ok=True)
                    else:
                        _replace_bytes(self.path, self.raw)
                    raise
            self.state, self.raw = state, raw
            if not state["temporary"] or state["temporary"]["id"] != self.paused_temp_id:
                self.paused_temp_id = None
                self.temp_error = ""
        except (ValueError, OSError):
            raise PanelError("无法写入分流设置，请核对数据目录并重载。", "unavailable") from None

    def _providers(self):
        key = _get(self.owner.brain.config, _KEY)
        ids = _provider_ids(self.context, "get_all_providers", key)
        loaded = {}
        for pid in ids:
            if not label(pid):
                continue
            try:
                provider = self.context.get_provider_by_id(pid)
                if provider is not None:
                    meta = _meta(provider, pid)
                    if _sensitive(meta["model"], key):
                        meta["model"] = ""
                    loaded[pid] = meta
            except Exception:
                continue
        return loaded

    def _meta(self, pid):
        if not pid:
            return None
        try:
            provider = self.context.get_provider_by_id(pid)
            if provider is not None:
                return _meta(provider, pid)
        except Exception:
            pass
        return None

    def _defaults(self, active=True):
        route = self.owner.modules.get("route")
        cfg = (route.config if route else {}) if active else self.owner.config.get("route", {})
        return {k: str(cfg.get(k) or "").strip() for k in SCOPES}

    def _temporary(self, now):
        temp = self.state["temporary"]
        return temp if temp and temp["expires"] > now else None

    def _host_fallbacks(self, umo, *, strict=False):
        try:
            cfg = self.context.get_config(umo=umo)
        except Exception:
            if strict:
                raise
            return []
        try:
            fallbacks = cfg["agent"]["config"]["model"]["fallback_provider_ids"]
            if isinstance(fallbacks, list):
                return list(dict.fromkeys(pid for pid in fallbacks if isinstance(pid, str) and pid.strip()))
        except Exception:
            return []
        return []

    def _host_default(self, umo):
        try:
            provider = self.context.get_using_provider(umo)
            return (getattr(provider, "provider_config", None) or {}).get("id", "")
        except Exception:
            return ""

    def _task_default(self, task, config=None):
        keys = {"做梦": ("dream.provider_id", "memory.provider_id"), "记忆整理": ("memory.provider_id",),
                "日程": ("life.provider_id",), "空间": ("qzone.provider_id",), "识图": ("sticker.vision_provider_id",),
                "决策": ("decision.provider_id",), "反思": ("reflect.provider_id",)}
        for key in keys.get(task, ()):
            val = _get(self.owner.brain.config if config is None else config, key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    def plan(self, task, *, scope="", group="", user="", text="", image=False, tools=False, default="",
             allowed=None, budget="", consume=False, round_id="", simulate=False, umo=None, skip_temporary=False):
        """在本轮开始时拍快照。只有确认将要请求后才消耗限时轮次。"""
        now = time.time()
        group, user = str(group or ""), str(user or "")
        cfg = self.state["config"] if self.enabled else empty_config()
        chat = task == CHAT
        key = scope if chat else task
        fallback = cfg["fallbacks"].get(key, "")
        identity = "group:" + group if group or scope == "group" else "private:" + user
        permits = cfg["allowed"].get(identity)
        if permits is not None:
            permits = list(permits)
        if allowed is not None:
            permits = [pid for pid in allowed if permits is None or pid in permits]
        image = bool(image or task == "识图")
        existing = self._defaults() if self.enabled else {}
        host = self._host_fallbacks(umo) if chat else []
        steps = []
        if chat:
            from ...panel.presets import route_override
            override = route_override(self.owner.brain, now) if self.enabled else None
            if override:
                existing = override
                steps.append("限时或定时预设指定聊天默认线路")
            configured = effective(existing, scope)
            inherited = scope == "admin_private" and not existing.get("admin_private") and configured
            base_reason = "管理员私聊跟随普通私聊" if inherited else SCOPES.get(scope, "聊天") + "默认"
        else:
            configured = cfg["tasks"].get(task, "")
            base_reason = "任务独立模型" if configured else "任务原设置"
        if not default and simulate:
            default = self._task_default(task) or self._host_default(umo)
        base = configured or default
        primary = base
        reason = base_reason if configured else ("跟随 AstrBot" if chat else "任务原设置")
        steps.append(reason)
        meta = {}

        def loaded(pid):
            if pid not in meta:
                meta[pid] = self._meta(pid)
            return meta[pid]

        def valid(pid, role, *, required=True):
            if not pid:
                return False
            if permits is not None and pid not in permits:
                steps.append(role + "不在会话许可内")
                return False
            details = loaded(pid)
            if not details:
                steps.append(role + "未加载")
                return False
            if required and ((image and not details["image"]) or (tools and not details["tools"])):
                steps.append(role + "缺少图片或工具能力")
                return False
            return True

        if chat:
            policy = {}
            if self.enabled and (group if scope == "group" else user):
                from ...core.scoped import policies
                policy = policies(self.owner.brain, group if scope == "group" else "", user)
            if "chat.fallback" in policy:
                fallback = policy["chat.fallback"]
                steps.append("使用会话专属备用" if fallback else "会话不追加白饭备用")
            exception = cfg["groups"].get(group) if scope == "group" else cfg["people"].get(user)
            temp = self._temporary(now) if self.enabled and not skip_temporary else None
            if temp and temp["id"] == self.paused_temp_id:
                temp = None
                steps.append("临时分流暂挂，使用常规规则")
            smart = cfg["smart"]
            use_temp = temp and temp["scope"] == scope and valid(temp["provider"], "临时线路")
            if use_temp:
                primary, reason = temp["provider"], "临时分流"
            elif policy.get("chat.model") and valid(policy["chat.model"], "会话专属线路"):
                primary, reason = policy["chat.model"], "会话专属线路"
            elif exception and valid(exception, "指定线路"):
                primary, reason = exception, ("指定群聊" if scope == "group" else "指定个人")
            elif smart["enabled"]:
                content = str(text or "")
                trigger = ("带图" if smart["image"] and image else
                           "长消息" if len(content) >= smart["min_chars"] else
                           "关键词" if any(k.casefold() in content.casefold() for k in smart["keywords"]) else "")
                if trigger and valid(smart["provider"], "升档线路"):
                    primary, reason = smart["provider"], "智能升档 · " + trigger
            if reason != steps[-1]:
                steps.append(reason)
        configured = primary
        if not primary and (permits is not None or fallback):
            primary = self._host_default(umo)
        if fallback and (fallback == primary or not valid(fallback, "备用线路")
                         or self.health.cooled(fallback, now)):
            if self.health.cooled(fallback, now):
                steps.append("备用线路仍在冷却")
            fallback = ""
        # 未启用新规则时保留 1.7 的默认能力处理，宿主仍可用自己的识图等适配。
        strict = bool(permits is not None or fallback or not chat and cfg["tasks"].get(task))
        blocked = False
        if not primary and fallback:
            primary, fallback, reason = fallback, "", "主线路未加载，备用接管"
            steps.append(reason)
        elif primary and not valid(primary, "主线路", required=strict):
            if fallback:
                primary, fallback, reason = fallback, "", "主线路不可用，备用接管"
            elif strict:
                primary, reason, blocked = "", "没有符合条件的线路", True
            elif chat:
                primary, reason = (default if default and default != primary else ""), "主线路未加载，跟随 AstrBot"
            steps.append(reason)
        elif permits is not None and not primary:
            blocked, reason = True, "会话未授权默认线路"
            steps.append(reason)
        elif fallback and self.health.cooled(primary, now):
            primary, fallback, reason = fallback, "", "主线路冷却，备用接管"
            steps.append(reason)
        elif fallback and self.health.probe(primary, now, True):
            # 选路只判断可否验证，不占名额。名额由真实聊天在等待阶段认领（claim_chat）；
            # 后台任务可能随后因预算、授权或暂停而不发出，不能把聊天挤到备用线路。
            reason = "主线路恢复验证"
            steps.append(reason)
        by_balance = False
        billed = primary
        if not blocked:
            finance = getattr(self.owner.brain, "finance", None)
            if finance and not budget:
                # 宿主默认线路仅在预算需要核对时解析，不把它写成手选值。
                if not billed and getattr(finance, "switching", True):
                    billed = self._host_default(umo)
                if simulate and task in OPTIONAL_TASKS:
                    decision = finance.decide(task, billed, optional=True, simulate=True, group=group, user=user)
                else:
                    decision = finance.decide(task, billed, simulate=simulate, group=group, user=user)
                if decision.get("blocked"):
                    reason, blocked = "预算已暂停此任务", True
                    steps.append(reason)
                elif decision.get("provider") != billed:
                    budget = decision.get("provider", "")
                    by_balance = bool(decision.get("balance"))
                    if by_balance:
                        steps.append("余额低于已授权的切换门槛")
                    if not configured:
                        configured = billed
            if budget and budget != primary and budget not in self._providers():
                steps.append("预算线路不是已加载的聊天提供商")
                budget = ""
            if budget and budget != primary and valid(budget, "预算线路"):
                # 选路早于宿主组装工具集。来源声明支持工具时，切换不能悄悄丢掉它。
                if chat and billed and (loaded(billed) or {}).get("tools") and not loaded(budget)["tools"]:
                    steps.append("预算线路缺少当前聊天线路的工具能力，保留原线路")
                elif not self.health.cooled(budget, now):
                    primary, fallback, reason = budget, "", "低余额切换" if by_balance else "预算降档"
                    steps.append(reason)
                else:
                    steps.append("预算线路冷却中")
        host = [pid for pid in host if pid != primary and loaded(pid)]
        if permits is not None and any(pid not in permits for pid in host):
            # 宿主仍会自行重试，不能通过允许了主线路来绕过会话的明确限制。
            blocked, reason = True, "宿主备用超出会话许可，请先调整 AstrBot"
            steps.append(reason)
        if host:
            steps.append("本轮由宿主控制备用顺序：" + " → ".join(safe_id(pid) for pid in host))
        if fallback:
            steps.append(("白饭追加备用" if chat else "可重试的临时故障才使用备用") + "：" + safe_id(fallback))
        if self.error and self.enabled:
            blocked, reason = True, "分流配置异常，暂缓调用"
            steps.append(reason)
        if blocked:
            primary = fallback = ""
        selected = loaded(primary) if primary else None
        temp_id = temp["id"] if chat and use_temp and primary == temp["provider"] else ""
        result = dict(task=task, scope=scope, configured=configured, provider=primary, fallback=fallback,
                      model=selected["model"] if selected else "", temporary=temp_id,
                      reason=reason, steps=steps, blocked=blocked, allowed=permits)
        if consume and not simulate and not self.consume(result, round_id):
            result.update(provider="", fallback="", blocked=True, reason="临时分流已结束")
        return result

    def muted(self):
        """「限制可用线路」里，哪些群或人现在一条能用的线路都没有。只核对，不替他换到没许可的线路。"""
        if not self.enabled or self.error:
            return []
        out = []
        for key in self.state["config"]["allowed"]:
            kind, _, uid = key.partition(":")
            who = dict(group=uid) if kind == "group" else dict(user=uid)
            plan = self.plan(CHAT, scope=kind, simulate=True, **who)
            if plan["blocked"] and plan["reason"] in MUTED:
                out.append(("群 " if kind == "group" else "私聊 ") + uid)
        return out

    def muted_note(self):
        rows = self.muted()
        if not rows:
            return ""
        more = f"等 {len(rows)} 处" if len(rows) > 3 else ""
        return ("、".join(rows[:3]) + more + "现在回不了话：「限制可用线路」没勾上那里在用的线路（含 AstrBot 里设的备用），"
                "或者勾上的线路已经删了。请到「模型分流 → 群与个人」改一下。")

    def _space(self, temp):
        left = temp["remaining"]
        if left is None:
            return True
        return sum(1 for (tid, _), event in self._reserved.items()
                   if tid == temp["id"] and not event.is_stopped()) < left

    def reserve(self, plan, round_id, event):
        """仅锁定本次入队的临时名额。在选模型之前调用，不扣盘上的轮数。"""
        tid = plan.get("temporary")
        ref = (tid, round_id)
        if self._reserved.get(ref) is event:
            return True
        temp = self._temporary(time.time()) if self.enabled else None
        if (not temp or temp["id"] != tid or tid == self.paused_temp_id or temp["scope"] != plan["scope"]
                or temp["provider"] != plan["provider"] or not self._space(temp) or not self._meta(temp["provider"])):
            return False
        try:
            self._reserved[ref] = event
        except TypeError:
            # 宿主事件不支持弱引用时，不能预占临时名额，仍可走已授权的普通线路。
            return False
        return True

    def release(self, plan, round_id):
        self._reserved.pop((plan.get("temporary"), round_id), None)
        self.health.release_chat(plan.get("provider"), round_id)

    def _claim_probe(self, plan, round_id):
        if plan.get("task") != CHAT or not plan.get("provider") or not plan.get("fallback"):
            return True
        return self.health.claim_chat(plan["provider"], round_id, time.time())

    def prepare_probe(self, plan, round_id, *, image=False):
        """等待阶段才认领，普通路过消息和控制台模拟不占名额。仅用本轮已核准的备用。"""
        if self._claim_probe(plan, round_id):
            return True
        self.release(plan, round_id)
        backup = plan["fallback"]
        meta = self._meta(backup)
        if not meta or (image and not meta["image"]) or self.health.cooled(backup, time.time()):
            return False
        reason = "主线路等待恢复，备用接管"
        plan.update(provider=backup, fallback="", temporary="", model=meta["model"], reason=reason)
        plan["steps"].append(reason)
        return True

    def consume(self, plan, round_id=""):
        """宿主已为本轮选择模型。只结算已入队的一轮，不得挪用后来开始的新活动。"""
        if plan.get("blocked") or (self.error and self.enabled):
            self.release(plan, round_id)
            return False
        tid = plan.get("temporary")
        if plan.get("_used"):
            return True
        if tid and tid == self.paused_temp_id:
            self.release(plan, round_id)
            return False
        if not tid:
            # 此时宿主已经选好了模型，不能临时替换。即便跳过 waiting
            # 或在等待期间换了验证轮次，也不放行第二个请求。
            return self._claim_probe(plan, round_id)
        ref = (tid, str(round_id))
        if round_id and ref in self._used:
            return True
        held = self._reserved.pop(ref, None)
        temp = self._temporary(time.time())
        if not temp or temp["id"] != tid:
            if held is None:
                self.release(plan, round_id)
                return False
            # 预留后管理员结束、另开活动或到时：这轮已选定，旧活动无残余可扣。
            temp = None
        elif held is None and not self._space(temp):
            self.release(plan, round_id)
            return False
        if not self._claim_probe(plan, round_id):
            return False
        if temp and temp["remaining"] is not None:
            candidate = deepcopy(self.state)
            if temp["remaining"] == 1:
                candidate["temporary"] = None
            else:
                candidate["temporary"]["remaining"] -= 1
            try:
                self._write(candidate)
            except (PanelError, OSError, ValueError) as exc:
                self.release(plan, round_id)
                if isinstance(exc, PanelError) and exc.code == "conflict":
                    # 磁盘上的许可可能已被修改，不继续使用内存中的旧权限。
                    self.error = "磁盘分流设置有变化，请核对并重载。"
                else:
                    self.paused_temp_id = tid
                    self.temp_error = "临时分流轮次保存失败，本轮未发出。已暂停这次临时分流，请检查磁盘后结束临时活动或重载。"
                logger.warning("[白饭·分流] %s", self.error or self.temp_error)
                return False
        if round_id:
            self._used.append(ref)
        plan["_used"] = True
        return True

    def report(self, plan, *, provider="", model="", elapsed_ms=None, error="", switched=""):
        self.health.record(plan, provider, model, elapsed_ms, error, switched)
