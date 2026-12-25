"""用量、向量、诊断和状态指令。"""

from __future__ import annotations

import time

from .. import behavior, life
from ..util import clip, day_bounds, fmt_tokens, tz
from ..usage import unpriced

from .language import is_short


_BILL_NOTE = "有完整线路计价时按入账金额统计，其余用量按统一单价估算。分模型和工具费用见财务中心，两处统计有重叠，请勿相加。"


class ChatReports:
    def usage_line(self, calls: int, io: int, ic: int, out: int, priced=None) -> str:
        total_in = io + ic
        hit = (ic / total_in * 100) if total_in else 0.0
        line = (
            f"调用 {calls} 次｜输入 {fmt_tokens(total_in)}（缓存命中 {hit:.0f}%）"
            f"｜输出 {fmt_tokens(out)}"
        )
        ui, uc, uo, known = unpriced(io, ic, out, priced or (0, 0, 0, 0))
        if self.has_price() or known or (priced and any(priced)):
            line += f"｜约 ¥{known + self.cost(ui, uc, uo):.2f}"
            if not self.has_price() and (ui or uc or uo):
                line += "（部分未计价）"
        return line

    async def cmd_bill(self, days: int) -> str:
        try:
            days = max(1, min(int(days), 30))
        except (TypeError, ValueError):
            days = 1
        if days == 1:
            _, _, today = day_bounds(self.tz_hours, 0)
            rows, priced = await self.db.run(self.db.usage_report, [today])
            if not rows:
                return "今天还没有模型调用记录。"
            io = sum(int(r["io"] or 0) for r in rows)
            ic = sum(int(r["ic"] or 0) for r in rows)
            out = sum(int(r["o"] or 0) for r in rows)
            calls = sum(int(r["calls"]) for r in rows)
            lines = [f"💰 今日账单（{today}）", self.usage_line(calls, io, ic, out, priced[today])]
            for r in rows:
                total = int(r["io"] or 0) + int(r["ic"] or 0) + int(r["o"] or 0)
                lines.append(f"· {r['source']}：{r['calls']} 次，{fmt_tokens(total)}")
            if not self.has_price() and not any(priced[today]):
                lines.append("（到控制台「管理工具 → 财务中心 → 单价预算」填上单价，就能算出钱数）")
            if await self.over_budget():
                lines.append("⚠️ 今天的预算已经用完，主动插话、识图和记忆整理已暂停。")
            lines.append(_BILL_NOTE)
            return "\n".join(lines)

        day_list = [day_bounds(self.tz_hours, i)[2] for i in range(days)]
        rows, priced = await self.db.run(self.db.usage_report, day_list)
        if not rows:
            return f"最近 {days} 天没有模型调用记录。"
        lines = [f"💰 最近 {days} 天账单"]
        t_io = t_ic = t_out = t_calls = 0
        for r in rows:
            io, ic, out = int(r["io"] or 0), int(r["ic"] or 0), int(r["o"] or 0)
            t_io, t_ic, t_out = t_io + io, t_ic + ic, t_out + out
            t_calls += int(r["calls"])
            lines.append(f"{r['day'][5:]}  " + self.usage_line(int(r["calls"]), io, ic, out, priced[r["day"]]))
        totals = tuple(map(sum, zip(*(priced[r["day"]] for r in rows))))
        lines.append("合计  " + self.usage_line(t_calls, t_io, t_ic, t_out, totals))
        lines.append(_BILL_NOTE)
        return "\n".join(lines)

    async def cmd_vec(self, event, text: str) -> str:
        """/向量 [一句话]：看按意思找记忆的状态；带一句话时，列出它和哪些记忆最像、各多少分（调门槛用）。"""
        text = str(text or "").strip()
        thr = self.embed_threshold()
        self_thr = self.embed_self_threshold()
        head = await self.embed.status()
        tail = (
            f"门槛：取记忆 {thr:g}，判断「在问⟨她⟩的事」 {self_thr:g}"
            + ("（填了 0，这道不用向量）" if self_thr <= 0 else "")
            + ("。这是按当前模型自动校准的，关掉自动校准可以自己填。" if self.embed.thresholds()
               else "。还没按当前模型校准过，先用设置里的数。" if self.cb("embed", "auto", True) else "。在设置「按意思找记忆」里改。")
        )
        if not text:
            return f"{head}\n{tail}\n/向量 一句话：看这句话和哪些记忆最像、各多少分"
        if not self.embed.on():
            return head
        for n in self.bot_names():
            text = text.replace(n, "")
        text = text.strip()
        if is_short(text):
            return "这句太短了，这么短的话不会去算向量，直接按字面匹配。"
        probe = await self._probe(text, 10.0)
        if probe is None:
            return f"这句没算出向量（{self.embed.last_error or '接口没回应'}）。\n{await self.embed.status()}"
        uid, gid = str(event.get_sender_id() or ""), str(event.get_group_id() or "")
        pools = [("⟨她⟩自己的事", life.SELF, ("public",), 300)]
        if uid:
            pools.append(("对你的印象", f"u:{uid}", ("public",) if gid else ("public", "private"), 60))
        if gid:
            pools.append(("这个群的事", f"g:{gid}", ("public",), 150))
        scored, self_best = [], 0.0
        for label, subject, scopes, limit in pools:
            if subject == life.SELF:
                rows = await self.db.run(life.visible_self, self.db, f"p:{uid}" if uid and not gid else "", limit)
            else:
                rows = await self.db.run(self.db.list_memories, subject, scopes, limit)
            sims = await self.db.run(probe.sims, self.db, rows)
            for r in rows:
                if int(r["id"]) in sims:
                    scored.append((sims[int(r["id"])], label, str(r["content"])))
                    if subject == life.SELF:
                        self_best = max(self_best, sims[int(r["id"])])
        if not scored:
            return f"{head}\n这几类记忆都还没算出向量，过一会儿再试。"
        scored.sort(key=lambda x: -x[0])
        lines = [f"「{clip(text, 30)}」和这些最像："]
        lines += [
            f"{sim:.2f} {'✓' if sim >= thr else '·'} [{label}] {clip(content, 28)}"
            for sim, label, content in scored[:8]
        ]
        lines.append("✓ 是过了取记忆门槛的。")
        if self_thr > 0:
            lines.append(
                f"和⟨她⟩自己的事最像 {self_best:.2f}，"
                + ("够" if self_best >= self_thr else "不够")
                + f"「在问⟨她⟩的事」的门槛 {self_thr:g}。"
            )
        lines.append(tail)
        return "\n".join(lines)

    async def model_diagnostics(self) -> str:
        """只看当前配置、最后实际请求和失败，不发探测请求。"""
        await self._load_umos()
        _, recent = self._life_session(time.time())
        umo = (recent.umo if recent else None) or None
        memory_pid = str(self.c("memory", "provider_id", "") or "").strip()
        dream_pid = str(self.c("dream", "provider_id", "") or "").strip()
        life_pid = str(self.c("life", "provider_id", "") or "").strip()
        vision_pid = self.stickers.vision_id()
        tasks = [
            ("记忆整理", "整理记忆", memory_pid, umo, "指定" if memory_pid else "按会话，参考默认"),
            ("做梦", "做梦", dream_pid or memory_pid, umo,
             "指定" if dream_pid else ("沿用记忆" if memory_pid else "默认")),
            ("日程", "排日程", life_pid, umo, "指定" if life_pid else "默认"),
            ("识图", "识图", vision_pid, umo,
             "指定" if vision_pid else ("按图片来源，参考默认" if self.stickers.can_see(umo) else "当前停用，参考默认")),
        ]
        tasks += behavior.diagnostic_tasks(self, umo)
        return "\n".join(await self.llm.describe_tasks(tasks, tz(self.tz_hours)))

    def diagnostics(self) -> str:
        lines = self.metrics.render()
        lines.append(f"向量：请求批次 {self.embed.calls}，复用 {self.embed.hits} 次")
        lines.append(f"等待识图 {self.stickers.queue.qsize()} 张，整理中 {len(self._summing)} 个会话")
        registry = getattr(getattr(self.context, "provider_manager", None), "inst_map", None)
        lookup = registry.get if isinstance(registry, dict) else getattr(self.context, "get_provider_by_id", None)
        if lookup:
            missing = []
            for section, label in (("memory", "记忆"), ("dream", "做梦"), ("life", "日程"), ("sticker", "识图"),
                                   ("decision", "决策"), ("reflect", "反思")):
                pid = self.stickers.vision_id() if section == "sticker" else str(self.c(section, "provider_id", "") or "").strip()
                if pid:
                    try:
                        if lookup(pid) is None:
                            missing.append(label)
                    except Exception:
                        missing.append(label + "（检查失败）")
            if missing:
                lines.append("请核对提供商：" + "、".join(missing))
        if self.embed.conf("enabled", True) and self.embed.conf("provider", "") and not self.embed.on():
            lines.append("找不到指定的嵌入提供商")
        return "\n".join(lines)

    async def cmd_status(self, gid: str) -> str:
        now = time.time()
        st = self.get_air(gid)
        sess = self.get_sess(f"g:{gid}")
        start, end, _ = day_bounds(self.tz_hours, 0)
        total, users = await self.db.run(self.db.message_stats, f"g:{gid}", start, end)
        active, archived = await self.db.run(self.db.memory_counts)
        approved = await self.db.run(self.db.count_images, "approved")
        pending = await self.db.run(self.db.count_images, "pending")
        st.decay(now, 150.0)
        if now < st.muted_until:
            talk = f"闭嘴中（还剩 {int((st.muted_until - now) / 60) + 1} 分钟）"
        elif not self.cb("air", "enabled", True):
            talk = "已在配置里关闭"
        else:
            talk = f"开着，没人叫时想开口的劲头攒了 {st.will:.2f}（攒到 1 就自己说一句）"
        await self.refresh_today()
        vision = "已配置" if self.stickers.vision_id() else "没单独配（先借聊天模型认）"
        lines = [
            "🍚 白饭状态",
            "认得的名字：" + ("、".join(self.bot_names()) or "还没有。到控制台「全部设置」搜「名字」填上，或在人设里写明「你叫某某」"),
            f"今天群消息 {total} 条，{users} 人发言",
            f"主动插话：{talk}；最近一小时 {st.hourly_chimes(now)} 次"
            f"（上限 {self.ci('air', 'max_per_hour', 15)}）",
            f"记忆：有效 {active} 条，归档 {archived} 条；本群还有 {max(sess.pending, 0)} 条消息没整理",
            f"表情包：可用 {approved} 张，待审 {pending} 张；识图模型{vision}",
            f"QQ 状态：{self._status.get('name') or '还没设置过'}",
            await self.embed.status(),
            f"今日用量 {fmt_tokens(self._today['tokens'])} token"
            + (f"，约 ¥{self._today['cost']:.2f}" if self.has_price() or self._today["cost"] else ""),
        ]
        return "\n".join(lines)
