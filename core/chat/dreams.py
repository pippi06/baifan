"""夜间记忆整理、进度迁移与做梦报告。"""

from __future__ import annotations

import json
import time
from datetime import datetime

from astrbot.api import logger
from .. import automation_hooks as jobs

from .. import dream, life
from ..util import clip, day_str, tz
from .round_settings import job_settings


class DreamProcessing:
    # ------------------------------------------------------------------
    # 做梦：每天夜里把记忆摊开重看一遍（合并、拆开、归纳、转长期、归档），见 dream.py
    # ------------------------------------------------------------------

    def dream_on(self) -> bool:
        return self.cb("memory", "enabled", True) and self.cb("dream", "enabled", True)

    async def dream_tick(self, dt, today: str) -> None:
        """到了设定的钟点、今天还没做过，就做一次。只在那之后的六个小时里做，错过就等明天。"""
        if not jobs.allowed(self,"dream") or not self.dream_on() or self._dreaming:
            return
        hour = min(max(self.ci("dream", "hour", 4), 0), 18)
        if not (hour <= dt.hour < hour + 6):
            return
        if await self.db.run(self.db.kv_get, "dream_day", "") == today:
            return
        await self._load_umos()
        _, sess = self._life_session(time.time())
        if await self.llm.is_paused(sess.umo if sess else None, self._dream_provider_id()):
            return
        await self.db.run(self.db.kv_set, "dream_day", today)  # 先记上：中途出错也不会一晚上反复做
        report = await self._auto_dream(today)
        if report and report.get("auth_error"):
            # 同一夜修好配置后还可重试，不消耗当天唯一一次机会。
            await self.db.run(self.db.kv_set, "dream_day", "")

    @jobs.monitored("dream")
    async def _auto_dream(self,today):
        return await self.dream_run(today,automatic=True)

    async def _dream_pick(self, limit: int, *, automatic=False) -> list[tuple[str, str]]:
        """挑这次要整理的对象：记忆够多、上次做梦之后又有新改动的。返回 [(对象, 叫法)]。

        越久没整理过的越靠前（从没整理过的最前）；一样久的，最近有改动的在前。
        这样话多的人不会天天占着名额，偶尔聊一次的也轮得上。"""
        need = max(self.ci("dream", "min_items", 8), 3)
        cands: list[tuple[float, float, str]] = []  # (上次整理的时间, 最近改动的时间, 对象)

        async def consider(subject: str, n, last) -> None:
            if int(n or 0) < need:
                return
            raw = await self.db.run(self.db.kv_get, f"dream_at:{subject}", "0")
            try:
                at = float(raw or 0)
            except (TypeError, ValueError):
                at = 0.0
            # 一条近况不必触发整份档案的隔夜重审；首次整理不受影响。
            if float(last or 0) > at and (not automatic or not at or time.time()-at >= 48*3600):
                cands.append((at, float(last or 0), subject))

        if self.life_on():
            stat = await self.db.run(self.db.self_said_stat)
            if stat:
                await consider(life.SELF, stat["n"], stat["last"])
        for r in await self.db.run(self.db.dream_subjects):
            subject = str(r["subject"])
            if subject.startswith(("u:", "g:")):
                await consider(subject, r["n"], r["last"])
        cands.sort(key=lambda c: (c[0], -c[1]))
        await self._load_people()
        picked: list[tuple[str, str]] = []
        for _, _, subject in cands[:limit]:
            if subject == life.SELF:
                picked.append((subject, "⟨她⟩自己说过的话"))
            elif subject.startswith("u:"):
                picked.append((subject, self.names.get(subject[2:], subject[2:])))
            else:
                picked.append((subject, f"{await self._group_label(subject[2:])}里的事"))
        return picked

    def _dream_provider_id(self) -> str:
        return (
            str(self.c("dream", "provider_id", "") or "").strip()
            or str(self.c("memory", "provider_id", "") or "").strip()
        )

    async def _dream_one(self, subject: str, label: str, today: str) -> dict | None:
        """整理一个对象。返回这次的统计；模型没回、输出看不懂返回 None（下次再试）。"""
        data = await self.db.run(dream.gather, self.db, subject, self.tz_hours)
        max_ops = max(self.ci("dream", "max_ops", 12), 1)
        prompt = dream.build_prompt(subject, label, data, today, self.tz_hours, max_ops)
        pid = self._dream_provider_id()
        # 没单独填模型时，和排日程一样借一个会话去找它用的对话模型，别只靠全局默认
        _, sess = self._life_session(time.time())
        text = await self.llm.chat(
            "做梦", prompt, dream.DREAM_SYSTEM,
            umo=(sess.umo if sess else None) or None, provider_id=pid,
        )  # fmt: skip
        if getattr(text, "auth_error", False):
            return {"auth_error": True}
        if not text:
            return None
        ops = dream.parse(text)
        if ops is None:
            self.llm.note_failure("做梦", "输出无法解析")
            logger.warning("[白饭] 做梦的输出看不懂，这次跳过一个对象")
            return None
        return await self.db.run(
            dream.finish, self.db, subject, ops, data, today=today, tz_hours=self.tz_hours,
            ttl_days=max(self.cf("memory", "ttl_days", 5), 0.5), max_ops=max_ops,
        )  # fmt: skip

    @job_settings
    async def dream_run(self, today: str, limit: int | None = None, *, automatic=False) -> dict:
        """做一次梦，返回这次的记录（也存进 kv，/做梦 能看）。"""
        report = {"version": 2, "day": today, "ts": time.time(), "items": [], "failed": 0, "note": ""}
        if self._dreaming:
            report["note"] = "正在整理，稍后再看"
            return report
        self._dreaming = True
        try:
            await self._load_umos()  # 刚重启、还没人说话时也借得到会话去找模型
            limit = limit or max(self.ci("dream", "max_subjects", 12), 1)
            for subject, label in await self._dream_pick(limit,automatic=automatic):
                if await self.over_budget():
                    report["budget"] = True
                    report["note"] = "今天的预算用完了，剩下的明天再整理"
                    break
                stats = await self._dream_one(subject, label, today)
                if stats and stats.get("auth_error"):
                    report["auth_error"] = True
                    report["failed"] += 1
                    break
                if stats is None:
                    report["failed"] += 1
                    continue
                n = dream.changed(stats)
                logger.info(
                    f"[白饭] 做梦整理一个对象：合并 {stats['merge']}、拆开 {stats['split']}、"
                    f"归纳 {stats['observe']}、转长期 {stats['keep']}、归档 {stats['drop']}"
                    + (f"，没执行 {stats['skipped']}" if stats["skipped"] else "")
                )
                report["items"].append({
                    "label": label, "subject": subject, "n": n, "skipped": stats["skipped"],
                    "changes": stats["changes"],
                    "counts": {k: stats[k] for k in dream.CHANGE_NAMES},
                })
            await self.db.run(self.db.origin_clean)
        finally:
            self._dreaming = False
            await self.db.run(
                self.db.kv_set, "dream_last", json.dumps(dream.compact_report(report), ensure_ascii=False)
            )
        return report

    async def migrate_dream_last(self) -> None:
        """升级时丢弃旧版的梦境原文。重复执行安全，坏记录也不留明文。"""
        def migrate():
            with self.db.transaction():
                raw = self.db.kv_get("dream_last", "")
                if not raw:
                    return
                try:
                    clean = json.dumps(dream.compact_report(json.loads(raw)), ensure_ascii=False)
                except (TypeError, ValueError, RecursionError):
                    clean = ""
                if clean != raw:
                    self.db.kv_set("dream_last", clean)
        await self.db.run(migrate)

    def _report_content(self, row) -> str:
        """与旧话过滤共用遗忘判断。只在数据库工作线程内调用。"""
        subject = str(row["subject"])
        sid = "p:" + subject[2:] if subject.startswith("u:") else subject
        if subject == life.SELF:
            sid = str(row["src"] or subject)
        text = str(row["content"])
        return text if self._visible_history([{"sid": sid, "text": text, "row": row}]) else "（已忘记）"

    async def _read_dream(self, report: dict) -> str:
        # 只从白名单结构生成展示文本。旧清单即使来不及迁移也不会被直接贴出来。
        clean = dream.compact_report(report)
        if clean["budget"]:
            clean["note"] = "今天的预算用完了，剩下的明天再整理"
        await self._load_people()
        for n, item in enumerate(clean["items"], 1):
            subject = item.get("subject", "")
            if subject.startswith("u:"):
                item["label"] = self.names.get(subject[2:], subject[2:])
            elif subject.startswith("g:"):
                item["label"] = f"群 {subject[2:]}"
            elif subject == life.SELF:
                item["label"] = "⟨她⟩自己说过的话"
            else:
                item["label"] = f"旧记录 {n}"

        def render():
            with self.db.transaction():
                for item in clean["items"]:
                    item["lines"] = []
                    for edit in item.get("changes", [])[:5]:
                        parts = []
                        for mid in edit["ids"]:
                            row = self.db.get_memory(mid)
                            text = "（已忘记）"
                            if row is not None and row["subject"] == item["subject"]:
                                text = self._report_content(row)
                            parts.append(f"#{mid} {text}")
                        item["lines"].append(dream.CHANGE_NAMES[edit["op"]] + " " + "｜".join(parts))
                return self.dream_text(clean)
        return await self.db.run(render)

    def dream_text(self, report: dict) -> str:
        when = datetime.fromtimestamp(float(report.get("ts") or 0), tz(self.tz_hours))
        items = report.get("items") or []
        total = sum(int(i.get("n") or 0) for i in items)
        head = f"{when.strftime('%m-%d %H:%M')} 做了一次梦：看了 {len(items)} 个对象，改动 {total} 处。"
        if report.get("failed"):
            head += f"有 {report['failed']} 个没整理成（模型没回或输出看不懂），下次再试。"
        if report.get("note"):
            head += report["note"] + "。"
        lines = [head]
        names = dream.CHANGE_NAMES
        for it in items:
            if not it.get("n") and not it.get("skipped"):
                continue
            counts = "、".join(f"{names[k]} {v}" for k, v in (it.get("counts") or {}).items() if v)
            if it.get("skipped"):
                counts += ("；" if counts else "") + f"没执行 {it['skipped']}"
            lines.append(f"【{it['label']}】{counts}")
            lines += [f"　{clip(x, 70)}" for x in (it.get("lines") or [])[:5]]
            lines += [f"　没执行：{clip(x, 70)}" for x in (it.get("skips") or [])[:3]]
        if not total and items:
            lines.append("都看过了，没什么要整理的。")
        if not items and not report.get("failed"):
            lines.append("没有需要整理的对象（记忆太少，或者上次做梦之后没有新改动）。")
        lines.append("被合并、归纳、归档的原记忆都还留着，/来源 编号 能看一条记忆是怎么来的。")
        text = "\n".join(lines)
        return text if len(text) <= 1500 else text[:1500] + "…"

    async def cmd_dream(self, arg: str) -> str:
        """/做梦：看上一次做梦改了什么；/做梦 现在：马上做一次（最多整理 4 个对象）。"""
        arg = str(arg or "").strip()
        if arg in ("现在", "now", "马上"):
            if not self.cb("memory", "enabled", True):
                return "记忆功能关着，做不了梦。"
            if self._dreaming:
                return "正在做梦，等这次做完。"
            today = day_str(time.time(), self.tz_hours)
            return await self._read_dream(await self.dream_run(today, 4))
        raw = await self.db.run(self.db.kv_get, "dream_last", "")
        state = "开着" if self.dream_on() else "关着"
        hour = min(max(self.ci("dream", "hour", 4), 0), 18)
        tail = f"做梦现在{state}，每天 {hour} 点以后做一次。/做梦 现在 可以马上做一次。"
        if not raw:
            return "还没做过梦。" + tail
        try:
            return (await self._read_dream(json.loads(raw))) + "\n" + tail
        except (TypeError, ValueError, RecursionError):
            return "上次做梦的记录读不出来。" + tail
