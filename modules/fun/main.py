"""白饭·娱乐：水群榜、语录、抽卡。

娱乐模块，自己记发言计数（只记条数，不存聊天内容），
榜单点评可调用模型。签到、抽签和游戏见 leisure.py，点歌由 music 目录管理。

注意：这个文件不要加 `from __future__ import annotations`，
AstrBot 靠读取函数签名里的真实类型来解析指令参数。
"""

import asyncio
from ...core import automation_hooks as jobs, myself, outbound, zone
from ...core.cache_scope import cache_call
import inspect
import secrets
import time
from datetime import timedelta, date
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

from .core import fun, rules
from ...core.command_words import ids, talking
from ...core.route_policy import route_allowed
from ...core.platform_adapter import send_text, target_matches
from .core.store import Store
from .leisure import GROUP_ONLY
from ...core.memory import display_name
from ...core.util import clip, model_body, now_local, parse_hhmm

from ...access import is_admin, module_data_dir

PLUGIN_NAME = "astrbot_plugin_baifan_fun"

COMMANDS = {
    "娱乐", "水群榜", "发言榜", "存语录", "上墙", "语录", "黑历史", "删语录",
    "抽卡", "十连", "抽卡榜", "欧皇榜", "图鉴", "点歌",
    "签到", "积分", "称号", "抽签", "解签", "猜数字", "猜词", "接龙", "猜", "结束游戏",
}  # fmt: skip

HELP_TEXT = """🎲 白饭·娱乐
/水群榜 [今日|昨日|本周|本月]  发言排行
/存语录  引用一条消息再发这个，存进黑历史
/语录 [关键词或@某人]  随机翻一条
/删语录 编号
/抽卡 [单抽]  默认十连　/抽卡榜  欧皇和非酋
/图鉴  看个人收藏、重复卡和未收集卡
/签到  /积分  /称号  /抽签  /解签（可加 AI）
/猜数字  /猜词  /接龙  /猜 答案  /结束游戏
/点歌 歌名"""


class BaifanFun:
    def __init__(self, context: Context, config: dict | None = None):
        self.context = context
        self.config = config if config is not None else {}
        data_dir = self._data_dir()
        self.db = Store(data_dir / "baifan_fun.db")
        self._route_path = data_dir.parent / "astrbot_plugin_baifan_route" / "lists.json"
        self.umos: dict[str, str] = {}
        self._umos_loaded = False
        self._bg_task: asyncio.Task | None = None
        self._roast_ts: dict[str, float] = {}
        self._closed = False
        self.group_rules = rules.load(self.db)
        self.fun_revision = secrets.token_hex(12)
        self.fun_lock = asyncio.Lock()
        self._play_until = {}
        self._report_day = ""

    # ------------------------------------------------------------------
    # 生命周期和配置
    # ------------------------------------------------------------------

    @staticmethod
    def _data_dir() -> Path:
        return module_data_dir(PLUGIN_NAME)

    async def initialize(self):
        self._ensure_background()

    def _ensure_background(self) -> None:
        if self._closed:
            return
        if self._bg_task is None or self._bg_task.done():
            try:
                self._bg_task = asyncio.get_running_loop().create_task(self._bg_loop())
            except RuntimeError:
                self._bg_task = None

    async def terminate(self):
        self._closed = True
        if self._bg_task:
            self._bg_task.cancel()
            await asyncio.gather(self._bg_task, return_exceptions=True)
        self.db.close()

    def c(self, section: str, key: str, default):
        try:
            val = (self.config.get(section) or {}).get(key, default)
        except Exception:
            return default
        return default if val is None else val

    def ci(self, section: str, key: str, default: int) -> int:
        try:
            return int(self.c(section, key, default))
        except (TypeError, ValueError):
            return default

    @property
    def tz_hours(self) -> int:
        return zone.hours()

    def _enabled(self) -> bool:
        return not self._closed and bool(self.c("basic", "enabled", True))

    def _allowed(self, gid: str) -> bool:
        if not gid or not self._enabled() or not self.group_rules.get(gid, {}).get("enabled", True):
            return False
        groups = [str(g).strip() for g in (self.c("basic", "groups", []) or [])]
        groups = [g for g in groups if g]
        return not groups or str(gid) in groups

    def rules_for(self, gid):
        saved = self.group_rules.get(gid)
        if saved is not None and "cards" in saved:
            return saved
        return {**rules.defaults(self), **(saved or {})}

    def _open(self, gid, feature):
        if not (self._enabled() if gid == "private" else self._allowed(gid)):
            return False
        setting = self.group_rules.get(gid)
        if setting is None:
            return True
        return (setting["enabled"] and setting[feature]
                and not rules.quiet(setting, now_local(self.tz_hours)))

    def _play(self, event, feature):
        """同一用户在不同群、不同玩法间分别冷却。关掉总开关同时禁用私聊。"""
        gid = str(event.get_group_id() or "private")
        if not self._open(gid, feature):
            return False
        seconds = self.group_rules.get(gid, {}).get("cooldown", 0)
        if seconds:
            now = time.monotonic()
            key = (gid, str(event.get_sender_id()), feature)
            if self._play_until.get(key, 0) > now:
                return False
            if len(self._play_until) >= 4096:
                self._play_until = {k: t for k, t in self._play_until.items() if t > now}
                if len(self._play_until) >= 4096:
                    self._play_until.pop(next(iter(self._play_until)))
            self._play_until[key] = now + seconds
        return True

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        owner = str(self.c("basic", "owner_qq", "") or "").strip()
        return is_admin(event, owner)

    # ------------------------------------------------------------------
    # 发言计数
    # ------------------------------------------------------------------

    async def _load_umos(self) -> None:
        if self._umos_loaded:
            return
        self._umos_loaded = True
        for key, value in (await self.db.run(self.db.kv_prefix, "umo:")).items():
            self.umos.setdefault(key[len("umo:") :], value)

    async def on_group_message(self, event: AstrMessageEvent):
        """每条群消息记一笔：谁、哪天、几点。不存内容。"""
        gid = str(event.get_group_id() or "")
        if not self._allowed(gid) or not self.group_rules.get(gid, {}).get("rank", True):
            return
        uid = str(event.get_sender_id() or "")
        if not uid or uid == str(event.get_self_id() or ""):
            return
        self._ensure_background()
        text = str(event.message_str or "").strip()
        chatting = talking(event, text)
        try:
            if event.get_extra("handlers_parsed_params") and not chatting:
                return
        except Exception:
            pass
        first = text.split(None, 1)[0].lstrip("/") if text else ""
        if event.is_at_or_wake_command and first in COMMANDS and not chatting:
            return
        await self._load_umos()
        umo = event.unified_msg_origin
        if umo and self.umos.get(gid) != umo:
            self.umos[gid] = umo
            await self.db.run(self.db.kv_set, f"umo:{gid}", umo)
        now = now_local(self.tz_hours)
        await self.db.run(
            self.db.bump, gid, now.strftime("%Y-%m-%d"), now.hour, uid,
            event.get_sender_name() or uid,
        )  # fmt: skip

    # ------------------------------------------------------------------
    # 水群榜
    # ------------------------------------------------------------------

    def _days(self, scope: str) -> tuple[list[str], str]:
        today = now_local(self.tz_hours).date()
        scope = (scope or "").strip()
        if scope in ("昨日", "昨天"):
            return [(today - timedelta(days=1)).isoformat()], "昨日"
        if scope in ("本月", "月榜", "这个月"):
            return [(today - timedelta(days=i)).isoformat() for i in range(today.day)], "本月"
        if scope in ("本周", "周榜"):
            return [(today - timedelta(days=i)).isoformat() for i in range(today.weekday()+1)], "本周"
        if scope in ("一周", "7天", "七天"):
            return [(today - timedelta(days=i)).isoformat() for i in range(7)], "近 7 天"
        return [today.isoformat()], "今日"

    async def _persona(self, umo: str | None) -> str:
        getter = getattr(getattr(self.context, "persona_manager", None), "get_default_persona_v3", None)
        if not getter:
            return ""
        try:
            persona = getter(umo)
            if inspect.isawaitable(persona):
                persona = await persona
            if isinstance(persona, dict):
                return str(persona.get("prompt", "") or "")
            return str(getattr(persona, "prompt", "") or "")
        except Exception:
            return ""

    async def _roast(self, board: str, label: str, umo: str | None, *, scheduled_gid: str = "") -> str:
        """让机器人用自己的口吻点评榜单。失败就不点评，不影响榜单本身。"""
        prompt = (
            f"这是群里{label}的水群数据：\n{board}\n\n"
            "用你平时在群里说话的语气点评一下榜上的人，可以损，但别人身攻击。"
            "不超过 120 字，不要用 markdown，不要重复榜单数字，直接说点评。"
        )
        try:
            system = await self._persona(umo)
            brain = getattr(getattr(self, "suite", None), "brain", None)
            if getattr(brain, "router", None) is not None:
                result = await brain.llm.chat("吐槽", prompt, system, umo=umo, optional=bool(scheduled_gid),
                                              authorize=(lambda: self._report_allowed(scheduled_gid, umo))
                                              if scheduled_gid else None)
                return clip(result, 300)
            generate = getattr(self.context, "llm_generate", None)
            getter = getattr(self.context, "get_current_chat_provider_id", None)
            if generate and getter and umo:
                pid = await getter(umo=umo)
                if scheduled_gid and not await self._report_allowed(scheduled_gid, umo):
                    return ""
                resp = await cache_call(brain, generate(
                    chat_provider_id=pid, prompt=prompt, system_prompt=system or None
                ))
            else:
                provider = self.context.get_using_provider(umo=umo)
                if provider is None:
                    return ""
                if scheduled_gid and not await self._report_allowed(scheduled_gid, umo):
                    return ""
                resp = await cache_call(brain, provider.text_chat(prompt=prompt, system_prompt=system or None))
            return clip(model_body(str(getattr(resp, "completion_text", "") or "")), 300)
        except Exception as e:
            logger.warning("[白饭娱乐] 点评失败，类型 %s", type(e).__name__)
            return ""

    async def _rank_text(
        self, gid: str, scope: str, umo: str | None, allow_roast: bool, *, scheduled: bool = False
    ) -> str:
        days, label = self._days(scope)
        rows = await self.db.run(self.db.rank, gid, days, 10)
        total, users = await self.db.run(self.db.totals, gid, days)
        hour = await self.db.run(self.db.busiest_hour, gid, days)
        cfg = self.group_rules.get(gid, {})
        rows = [r for r in rows if r["c"] >= cfg.get("min_count", 1)]
        if total and not rows:
            return f"📊 水群榜（{label}）\n共 {total} 条消息，暂时无人达到上榜门槛。"
        allow_roast = allow_roast and cfg.get("roast", True)
        text = fun.format_rank(label, rows, total, users, hour)
        if not allow_roast or not rows or total < 10 or not bool(self.c("rank", "roast", True)):
            return text
        roast = await self._roast(text, label, umo, scheduled_gid=gid if scheduled else "")
        return f"{text}\n\n{roast}" if roast else text

    async def cmd_rank(self, event: AstrMessageEvent, scope: str = "今日"):
        """发言排行。可选今日、昨日、本周、近七天（7天）、本月"""
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result(GROUP_ONLY)
            return
        if not gid or not self._play(event, "rank"):
            return
        # 点评要调模型，同一个群 10 分钟内只点评一次，防止被刷
        now = time.time()
        allow_roast = now - self._roast_ts.get(gid, 0) >= 600
        if allow_roast:
            self._roast_ts[gid] = now
        yield event.plain_result(
            await self._rank_text(gid, scope, event.unified_msg_origin, allow_roast)
        )
        if self._brain():
            await self._brain().note_sent(gid, await self._note_rank(gid, scope))

    async def _note_rank(self, gid: str, scope: str) -> str:
        """榜单发出去了，让她自己知道有这回事。整张榜不进她的记录，只记第一名。"""
        days, label = self._days(scope)
        rows = await self.db.run(self.db.rank, gid, days, 1)
        return f"发了{label}的水群榜" + (f"，第一名{display_name(rows[0]['name'])} {rows[0]['c']} 条" if rows else "")

    async def _bg_loop(self) -> None:
        while not self._closed:
            try:
                if not getattr(getattr(self, "suite", None), "vault_queued", False):
                    self._vault_ticking = True
                    try:
                        await self._bg_tick()
                    finally:
                        self._vault_ticking = False
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[白饭娱乐] 后台任务出错：{e}")
            await asyncio.sleep(30)

    def _brain(self):
        """聊天模块在用时才有；单独跑娱乐时没有那些规矩可守。"""
        suite = getattr(self, "suite", None)
        return getattr(suite, "brain", None) if getattr(suite, "chat_active", False) else None

    def _rule(self, gid: str, stage: str = "send"):
        """定时榜在规则表里那一行此刻的结论。手动 /水群榜 照常，不看这个。"""
        brain = self._brain()
        return outbound.look(brain, "rank", gid=gid, stage=stage) if brain else outbound.OK

    def _hushed(self, gid: str) -> bool:
        """她这会儿在这个群不该自己开口：闭嘴、只被叫时才回、安静时段、睡觉时不回。"""
        return self._rule(gid).code in ("mute", "called", "quiet", "sleep")

    def _quiet_why(self, gid: str) -> str:
        setting = self.group_rules.get(gid)
        if setting and rules.quiet(setting, now_local(self.tz_hours)):
            return "本群设了静默时段"
        return self._rule(gid).why if self._hushed(gid) else ""

    def reports_on(self, gid: str = "") -> bool:
        """定时榜开没开；给了群号就看这个群。"""
        setting = self.group_rules.get(gid, {})
        return bool(self._enabled() and self.c("rank", "daily_report", True) and setting.get("rank", True)
                    and setting.get("report", True) and (not gid or self._allowed(gid)))

    def report_at(self, gid: str) -> str:
        """今天的榜还没发、到点会在这个群发的话，返回时间，别的主动功能好让一让。"""
        if (self._report_day == now_local(self.tz_hours).strftime("%Y-%m-%d") or gid not in self.umos
                or not self.reports_on(gid) or not jobs.allowed(self, "rank")):
            return ""
        return str(self.c("rank", "report_time", "23:30"))

    async def _report_allowed(self, gid: str, umo: str | None) -> bool:
        """定时榜没有入站事件。按分流的最新名单核实实际投递群，出错则暂停。"""
        scope = getattr(self, "connection_scope", None)
        if scope is not None and not scope.can_send(umo):
            return False
        if not target_matches(umo, gid=gid) or not self._rule(gid).ok:
            return False
        allowed = await asyncio.to_thread(route_allowed, self._route_path, "groups", gid)
        if allowed is None:
            logger.warning("[白饭娱乐] 无法确认分流名单，已跳过本次定时水群榜。请检查分流版本和名单。")
        return (jobs.allowed(self,"rank") and allowed is True and self._open(gid, "rank") and self.reports_on(gid)
                and (scope is None or scope.can_send(umo)))

    @jobs.guard("rank")
    async def _bg_tick(self, *, report_only=False) -> None:
        scope = getattr(self, "connection_scope", None)
        if scope is not None and not scope.can_use_api():
            return
        if not self._enabled():
            return
        now = now_local(self.tz_hours)
        today = now.strftime("%Y-%m-%d")
        if not report_only and await self.db.run(self.db.kv_get, "last_purge_day") != today:
            await self.db.run(self.db.kv_set, "last_purge_day", today)
            keep = max(self.ci("basic", "keep_days", 90), 8)
            await self.db.run(
                self.db.purge_counts, (now.date() - timedelta(days=keep)).isoformat()
            )
        if not jobs.allowed(self,"rank") or not bool(self.c("rank", "daily_report", True)):
            return
        hh, mm = parse_hhmm(str(self.c("rank", "report_time", "23:30")))
        if (now.hour, now.minute) < (hh, mm):
            return
        if await self.db.run(self.db.kv_get, "last_report_day") == today:
            if not getattr(self, "_ranking", False):
                self._report_day = today
            return
        if getattr(self,"_ranking",False):
            return
        self._ranking=True
        try:
            with jobs.watch(self,"rank") as outcome:
                if outcome is not None:
                    await self._deliver_reports(now, today, scope, outcome)
        finally:
            self._ranking=False

    async def _deliver_reports(self,now,today,scope,outcome):
        sent=uncertain=held=0
        # 先记下"今天发过了"，哪怕下面发送失败也不会重复刷屏
        await self.db.run(self.db.kv_set, "last_report_day", today)
        await self._load_umos()
        brain = self._brain()
        least = max(self.ci("rank", "min_messages", 20), 1)
        for gid, umo in list(self.umos.items()):
            if scope is not None:
                umo = scope.session_address(umo)
            if not self._allowed(gid):
                continue
            total, _ = await self.db.run(self.db.totals, gid, [today])
            if total < least:
                continue
            if not await self._report_allowed(gid, umo):
                if brain and not (rule := self._rule(gid)).ok:
                    outbound.held(brain, "rank", rule, gid=gid, stage="send", later=False)
                if why := self._quiet_why(gid):   # 到点不许说话就不发，也不换时间补，但要说清楚
                    held += 1
                    logger.info(f"[白饭娱乐] 群 {gid} 今天的水群榜没发：{myself.say(why)}。想发就改静默时段，或改播报时间。")
                continue
            every = self.group_rules.get(gid, {}).get("report_every", 1)
            if every > 1:
                previous = await self.db.run(self.db.kv_get, "report:" + gid)
                try:
                    if previous and (now.date() - date.fromisoformat(previous)).days < every:
                        continue
                except (ValueError,TypeError):
                    logger.warning("[白饭] 跳过日期异常的群榜单")
                    continue
            if brain:
                outbound.claim(brain, "rank", gid)
            try:
                text = await self._rank_text(gid, "今日", umo, allow_roast=True, scheduled=True)
                if await self._report_allowed(gid, umo):
                    await self.db.run(self.db.kv_set, "report:" + gid, today)
                if not await self._report_allowed(gid, umo):
                    if brain and not (rule := self._rule(gid)).ok:
                        outbound.held(brain, "rank", rule, gid=gid, stage="send", later=False)
                    continue
                if not jobs.allowed(self,"rank"):
                    break
                note = await self._note_rank(gid, "今日")
                try:
                    result = "sent" if await send_text(self, umo, text, gid=gid, strict=True) else "failed"
                except Exception as exc:
                    result = outbound.status_of(exc)
                if result == "sent":
                    sent+=1
                else:
                    uncertain+=1
                    logger.warning("[白饭娱乐] 未能确认定时群消息送达，本次不补发。")
                if brain:
                    await outbound.sent(brain, "rank", result, gid=gid, note=note)
            except Exception:
                uncertain+=1
                logger.warning("[白饭娱乐] 定时群消息发送失败，本次不补发。")
            finally:
                if brain:
                    outbound.release(brain, "rank", gid)
        note = (f"已发送 {sent} 个群，未确认 {uncertain} 个群。" if sent or uncertain else
                "" if held else "未达到发言门槛或群播报条件。")
        if held:
            note += f"{held} 个群到点正在静默或安静时段，今天的榜不发。"
        outcome[:]=["unknown" if uncertain else "ok" if sent else "skip", note]

    # ------------------------------------------------------------------
    # 语录
    # ------------------------------------------------------------------

    @staticmethod
    def _first_at(event: AstrMessageEvent) -> str:
        self_id = str(event.get_self_id() or "")
        for comp in event.get_messages() or []:
            if isinstance(comp, Comp.At):
                qq = str(comp.qq)
                if qq and qq not in (self_id, "all"):
                    return qq
        return ""

    async def cmd_quote_save(self, event: AstrMessageEvent):
        """引用一条消息再发这个指令，把它存进语录"""
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result(GROUP_ONLY)
            return
        if not gid or not self._open(gid,"quote"):
            return
        reply = next(
            (c for c in (event.get_messages() or []) if isinstance(c, Comp.Reply)), None
        )
        if reply is None:
            yield event.plain_result("要先引用某条消息，再发 /存语录。")
            return
        text = str(getattr(reply, "message_str", "") or "").strip()
        if not text:
            chain = getattr(reply, "chain", None) or []
            text = " ".join(
                str(c.text) for c in chain if isinstance(c, Comp.Plain) and c.text
            ).strip()
        if not text:
            yield event.plain_result("这条没有文字，存不了。")
            return
        if not self._play(event,"quote"):
            return
        uid = str(getattr(reply, "sender_id", "") or "")
        if uid == str(event.get_self_id() or ""):
            name = "机器人"
        else:
            name = str(getattr(reply, "sender_nickname", "") or uid or "某群友")
        text = clip(text, 200)
        saver = str(event.get_sender_id() or "")
        pending = self.group_rules.get(gid, {}).get("review", False)
        qid = await self.db.run(self.db.add_quote, gid, uid, name, text, saver, pending)
        if not qid:
            yield event.plain_result("这条已经在语录里了。")
            return
        if pending:
            yield event.plain_result(f"已提交 #{qid}，等待审核。")
            return
        yield event.plain_result(f"已存档 #{qid}：「{clip(text, 40)}」—— {name}")

    async def cmd_quote(self, event: AstrMessageEvent, keyword: str = ""):
        """随机翻一条语录。可以带关键词，或者 @某人"""
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result(GROUP_ONLY)
            return
        if not gid or not self._play(event, "quote"):
            return
        keyword = str(keyword or "").strip()
        if keyword.startswith("@") or keyword.startswith("[At"):
            keyword = ""
        row = await self.db.run(self.db.random_quote, gid, self._first_at(event), keyword)
        if row is None:
            if await self.db.run(self.db.quote_count, gid) == 0:
                yield event.plain_result("语录还是空的。引用一条消息再发 /存语录 就能存。")
            else:
                yield event.plain_result("没翻到符合的语录。")
            return
        yield event.plain_result(f"「{row['text']}」\n—— {row['name']}（#{row['id']}）")

    async def cmd_quote_delete(self, event: AstrMessageEvent, quote_id: str = ""):
        """删除一条语录（管理员、存这条的人、或被存的人）"""
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result(GROUP_ONLY)
            return
        if not gid or not self._play(event, "quote"):
            return
        found = ids(quote_id) or []
        if len(found) > 1:
            yield event.plain_result("一次只能删一条。用法：/删语录 编号")
            return
        ident = found[0] if found else 0
        row = await self.db.run(self.db.get_quote, ident) if 0 < ident < 2**63 else None
        if row is None or row["gid"] != gid:
            yield event.plain_result("没有这个编号的语录。用法：/删语录 编号")
            return
        uid = str(event.get_sender_id() or "")
        if not (self._is_admin(event) or uid in (row["saver"], row["uid"])):
            yield event.plain_result("只有管理员、存这条的人或者被存的人能删。")
            return
        await self.db.run(self.db.delete_quote, row["id"])
        yield event.plain_result(f"语录 #{row['id']} 已删除。")

    # ------------------------------------------------------------------
    # 抽卡
    # ------------------------------------------------------------------

    def _gacha_scope(self, event: AstrMessageEvent) -> str:
        gid = str(event.get_group_id() or "")
        if not gid:
            return "private" if self._enabled() else ""
        return gid if self._allowed(gid) else ""

    async def cmd_gacha(self, event: AstrMessageEvent, mode: str = ""):
        """模拟抽卡，默认十连；/抽卡 单抽 抽一发"""
        gid = self._gacha_scope(event)
        if not gid or not self._open(gid,"gacha"):
            return
        uid = str(event.get_sender_id() or "")
        name = event.get_sender_name() or uid
        config = self.rules_for(gid)
        now = now_local(self.tz_hours).strftime("%Y-%m-%dT%H:%M")
        if config["opens"] > now or (config["closes"] and now >= config["closes"]):
            yield event.plain_result("卡池尚未开放或本期已结束。保底进度和收藏会保留。")
            return
        if not self._play(event,"gacha"):
            return
        pool = [(card["name"], card["chance"]) for card in config["cards"]]
        if gid not in self.group_rules:
            pool = fun.parse_pool(str(self.c("gacha", "pool", fun.DEFAULT_POOL)))
        pity_limit = config["pity"]
        count = 1 if str(mode).strip() in ("单抽", "1", "一发") else 10
        results, pulls, tops, pity = await self.db.run(
            self.db.gacha_pull, gid, uid, name, pool, count, pity_limit
        )
        yield event.plain_result(
            fun.format_pull(name, results, pool, pulls, tops, pity, pity_limit)
        )

    async def cmd_gacha_board(self, event: AstrMessageEvent):
        """欧皇榜和非酋榜（至少抽够 30 抽才上榜）"""
        gid = self._gacha_scope(event)
        if not gid or not self._play(event, "gacha"):
            return
        first = self.rules_for(gid)["cards"][0]["name"]
        rows = await self.db.run(self.db.gacha_all, gid, 30)
        yield event.plain_result(fun.format_gacha_board(rows, first if gid not in self.group_rules else "历期首卡"))

    async def cmd_collection(self, event: AstrMessageEvent):
        gid = self._gacha_scope(event)
        if not gid or not self._play(event, "gacha"):
            return
        uid = str(event.get_sender_id() or "")
        cards = self.rules_for(gid)["cards"]
        counts = await self.db.run(self.db.collection, gid, uid)
        owned = sum(bool(counts.get(c["name"])) for c in cards)
        lines = [f"我的图鉴 · {owned}/{len(cards)}"]
        for i, card in enumerate(cards, 1):
            count = counts.get(card["name"], 0)
            detail = f"×{count}" if count else "未收集"
            lines.append(f"{i}. {card['rarity']} · {card['name']} {detail}")
        lines.append("仅记录升级后的具体卡片，旧版累计抽数与保底仍保留。")
        text = "\n".join(lines)
        try:
            image = await asyncio.to_thread(rules.sheet, cards, counts)
        except (OSError, ValueError):
            image = ""
            text += "\n暂时只能显示文字图鉴，请管理员检查 Pillow 和卡面文件。"
        if self._open(gid, "gacha"):
            if image:
                yield event.chain_result([Comp.Plain(text), Comp.Image.fromBase64(image)])
            else:
                yield event.plain_result(text)

    async def cmd_help(self, event: AstrMessageEvent):
        """显示娱乐插件的指令列表"""
        if self._play(event, "enabled"):
            yield event.plain_result(HELP_TEXT)
