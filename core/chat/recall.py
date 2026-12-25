"""本轮检索和可见范围判断，包含向量、历史、群成员和心情。"""

from __future__ import annotations

import asyncio
import json
import time

import astrbot.api.message_components as Comp
from astrbot.api import logger

from .. import life, memory, mend
from ..embed import Probe, dot
from ..route_policy import permitted
from ..util import bigrams, clip, cued, echoes, flipped, of_other, replaced

from .language import EMBED_THR, is_short


class ContextRecall:
    async def _probe(self, text: str, timeout: float | None = None):
        """对方这句话的向量和门槛。没配嵌入模型、这句太短、接口不通时返回 None。"""
        text = str(text or "").strip()
        if is_short(text) or not self.embed.usable():
            return None
        try:
            vec = await self.embed.query(text, timeout)
        except Exception as e:
            logger.warning(f"[白饭] 算向量出错，这句按字面匹配：{type(e).__name__}")
            return None
        if not vec:
            return None
        return Probe(vec, self.embed.model_key(), self.embed_threshold())

    def embed_threshold(self) -> float:
        fitted = self.embed.thresholds()
        return fitted[0] if fitted else self.cf("embed", "threshold", EMBED_THR)

    def embed_self_threshold(self) -> float:
        """填 0 是只认固定问法，自动校准也不改它。"""
        value = self.cf("embed", "self_threshold", 0.6)
        fitted = self.embed.thresholds()
        return fitted[1] if fitted and value > 0 else value

    def _slot_items(self, today: str, slots: list) -> list[tuple]:
        return [((today, i), life.slot_text(s, False)) for i, s in enumerate(slots)]

    async def _asks_self(self, probe, today: str, text: str, viewer_sid: str = "") -> bool:
        """问法没列在 ASK_SELF 里时，再按意思看一眼：这句话跟她的日子（小世界、手头的事、
        今天的日程）够不够像。门槛比取记忆的高，免得别人随口提到猫、提到书店也算问她。"""
        thr = self.embed_self_threshold()
        if thr <= 0:
            return False
        rows = await self.db.run(life.visible_self, self.db, viewer_sid)
        sims = await self.db.run(probe.sims, self.db, rows)
        best = 0.0
        for r in rows:
            sim = sims.get(int(r["id"]), 0.0)
            if sim > best:
                best = sim
        row = await self.db.run(self.db.life_get, today)
        items = self._slot_items(today, life.load_slots(row))
        cached = self.embed.cached_lines(items)
        for ident, slot in items:
            sim = dot(probe.vec, cached.get(ident, []))
            if sim > best:
                best = sim
        if best >= thr:
            logger.info(
                f"[白饭] 日程语义匹配，最高相似度 {best:.2f}"
            )
            return True
        return False

    def _visible_history(self, rows, viewer: str = "", *, redact=False, cards=False):
        """只筛插件重新提供的历史，不删原始数据。摘要没有作者，按来源会话找人。
        整理记忆时保留页边界和编号，让进度仍能前进。

        cards=True 时 rows 是提炼过的记忆卡片：按"是不是同一件事"判断（util.echoes），
        只是字面沾边的另一条记忆不受牵连。聊天原文和摘要是口语长句，仍按半数字对重合。"""
        if rows and not cards and getattr(self.db,"_living_turns",False):
            hidden=self.db.living_ids(rows)
            if hidden:
                rows=[dict(r,text="[已略去]") if r["id"] in hidden else r for r in rows
                      if redact or r["id"] not in hidden]
        if not rows or not self.db.has_forgotten():
            return rows
        cache, group_cache, kept = {}, {}, []
        for r in rows:
            sid = str(r["sid"])
            subjects = set()
            if sid.startswith("p:"):
                subjects.add("u:" + sid[2:])
            else:
                subjects.add(sid)
                if "uid" not in r.keys():  # 群摘要可能含多个人的事
                    if sid not in group_cache:
                        group_cache[sid] = self.db.forgotten_members(sid)
                    subjects.update(group_cache[sid])
                elif r["is_bot"]:
                    if r["reply_to"]:
                        subjects.add("u:" + str(r["reply_to"]))
                else:
                    subjects.add("u:" + str(r["uid"]))
            if viewer:
                subjects.add("u:" + viewer)
            for subject in subjects:
                if subject not in cache:
                    texts = self.db.forgotten_rows(subject)
                    cache[subject] = texts if cards else [(bigrams(t), t, ts) for t, ts in texts]
            words = bigrams(r["text"])
            if cards:
                hit = any(echoes(r["text"], t) for sub in subjects for t, _ in cache[sub])
                if hit and "row" in r.keys():  # 忘掉之后重新说的、重新让记的照用
                    hit = not self.db.survives(r["row"], [x for sub in subjects for x in cache[sub]])
            else:
                # 忘掉之后他才说的话，内容也换了的（上海改杭州）不算，不然整理时看不见，永远记不上
                late = float(r["ts"] or 0) if "uid" in r.keys() and "ts" in r.keys() else 0.0
                hits = [(t, ts) for sub in subjects for k, t, ts in cache[sub]
                        if k and len(k & words) * 2 >= len(k) and not (
                            late > ts and (replaced(r["text"], t) or flipped(r["text"], t)))
                        and not of_other(r["text"], t)]
                hit = bool(hits) and not ("row" in r.keys() and self.db.renewed(r["row"], hits))
            if hit:
                if redact:
                    kept.append(dict(r, text="[已略去]"))
                continue
            kept.append(r)
        return kept

    def _digests(self, *args):
        return self._visible_history(self.db.recent_digests(*args))

    async def _private_open(self, event, uid: str) -> bool:
        """他本人的私聊眼下放不放行：全局私聊关着、分流名单关了他（或名单读不到）时，
        群里就不带他私下说的事，和面板试查（panel/probe.py）同一口径。
        管理员例外：分流名单本来就不拦管理员的私聊（modules/route gate）。"""
        if not uid or not self.private_allowed():
            return False
        return self.is_admin(event) or await self._route_allowed("people", uid) is True

    async def _talks_elsewhere(
        self, uid: str, name: str, here: str, with_private: bool, cue: str | None = None,
        probe=None, own: str | None = None, told: list | None = None,
    ) -> str:  # fmt: skip
        """她和这个人最近在别处（别的群、私聊）聊过的几句。聊到一半换个地方，她接得上。

        cue 不是 None 时（群里）：只留他这句话勾得起来的那几句和她紧接着的回话，其余的不给她看。
        own 是他本人这句（群里带私聊时给）：cue=None（他泛泛地问"还记得吗"）时，别的群的照给，
        私聊里的仍要被这句话字面勾到才给。"""
        hours = self.cf("memory", "elsewhere_hours", 12.0)
        if hours <= 0 or not here:
            return ""
        rows = await self.db.run(
            self.db.talks_elsewhere, uid, here, time.time() - hours * 3600,
            4 if cue is None else 16, with_private,
        )  # fmt: skip
        if any(str(r["sid"]).startswith("g:") for r in rows):
            # 明确关掉的群（群名单、分流名单）里聊的不带到别处。名单一时读不到时照旧带：
            # 这是群里公开说过的话，不因读不到名单就改掉用户原有的跨群选择。
            policy = await asyncio.to_thread(self._read_policy, self._route_path)
            open_groups = {
                sid for sid in {str(r["sid"]) for r in rows if str(r["sid"]).startswith("g:")}
                if self.group_allowed(sid[2:]) and permitted(policy, "groups", sid[2:]) is not False
            }
            rows = [r for r in rows if not str(r["sid"]).startswith("g:") or str(r["sid"]) in open_groups]
        rows = await self.db.run(self._visible_history, rows, uid)
        if skip := mend.barred_anywhere():
            rows = [r for r in rows if r["id"] not in skip]
        if cue is not None:
            vecs = {}
            if probe is not None:
                # 这几句聊天记录没存向量，现算一次（算过的记着）。这是回话路上的第二次请求，
                # 所以只看最近 8 句、最多等 1 秒，等不到就只按字面；也不算进"接口连着不通"
                humans = [(("m", int(r["id"])), str(r["text"] or "")) for r in rows if not r["is_bot"]]
                vecs = await self.embed.lines(humans[-8:], 1.0, soft=True)
            q, turns, on = bigrams(cue), [], False
            for r in rows:  # 按时间正序：她的回话跟着前面他那句走
                if not r["is_bot"]:
                    # 私聊里说的和别的群里说的一视同仁：带不带私聊的由 with_private 决定
                    on = cued(q, str(r["text"] or "")) or (
                        probe is not None
                        and probe.hit(dot(probe.vec, vecs.get(("m", int(r["id"])), [])))
                    )
                    if on:
                        turns.append([r])
                elif on and turns:
                    turns[-1].append(r)
                elif cued(q, str(r["text"] or "")):
                    turns.append([r])  # 他这句勾起的是她自己在那边说过的话
            rows = [r for turn in turns[-4:] for r in turn]
        elif own is not None:
            # 只按字面，不为此多算一次向量
            q, on, kept = bigrams(own), False, []
            for r in rows:
                if not str(r["sid"]).startswith("p:"):
                    kept.append(r)
                    continue
                hit = cued(q, str(r["text"] or ""))
                if not r["is_bot"]:
                    on = hit
                if hit or (r["is_bot"] and on):
                    kept.append(r)
            rows = kept
        if not rows:
            return ""
        if told is not None:
            told.extend(r["id"] for r in rows if not r["is_bot"])
        lines, has_private = [], False
        for r in rows:
            sid = str(r["sid"])
            if sid.startswith("p:"):
                where, has_private = "私聊", True
            else:
                where = "另一个群"
            at = time.strftime("%H:%M", time.gmtime(float(r["ts"]) + self.tz_hours * 3600))
            show = self.stickers.display if r["is_bot"] else self.stickers.tag
            text = clip(memory.resolve_images(str(r["text"] or ""), show), 60)
            lines.append(f"- {where} {at} {'你' if r['is_bot'] else name}：{text}")
        note = ""
        if has_private and here.startswith("g:"):
            note = "（标着私聊的是他私下跟你说的，不是在群里说的）"
        return f"你和{name}最近在别处聊过{note}：\n" + "\n".join(lines)

    async def _members_of(self, gid: str) -> set:
        """在这个群里说过话的人。她的记忆是按人记的、不分群，靠这个分清谁是这个群的。"""
        now = time.time()
        hit = self._members.get(gid)
        if hit is None or now - hit[0] > 600:
            hit = (now, await self.db.run(self.db.members_of, f"g:{gid}"))
            self._members[gid] = hit
        return hit[1]

    async def _group_name(self, gid: str) -> str:
        """成功才长期缓存。单群无资料时稍后可重试，重连后可立即重试。"""
        if self._gnames.get(gid):
            return self._gnames[gid]
        if not gid.isdecimal() or self.qq.client is None:
            return ""
        sess = self.get_sess("g:" + gid)
        generation = getattr(self.qq, "generation", 0)
        previous, until = sess.group_retry
        if gid in self._gnames and generation == previous and time.monotonic() < until:
            return ""
        self._gnames[gid] = ""
        sess.group_retry = (generation, time.monotonic() + 60)
        info = await self.qq.fetch("get_group_info", group_id=int(gid))
        name = str(info.get("group_name") or "") if isinstance(info, dict) else ""
        if name and generation == getattr(self.qq, "generation", 0):
            self._gnames[gid] = name
        return self._gnames.get(gid, "")

    def _mentioned(self, event, text: str, speaker: str, members: set | None = None) -> list[tuple[str, str]]:
        """这条消息里提到了哪些别的群友（@ 的，或者直接叫了昵称的）。

        members 是这个群里说过话的人：只认他们。别的群的人名字出现了也不算，
        不然她会把对那个人的印象带到这个群里来。
        """
        self_id = str(event.get_self_id() or "")
        found: dict[str, str] = {}
        try:
            for comp in event.get_messages() or []:
                if isinstance(comp, Comp.At):
                    qq = str(comp.qq)
                    if qq not in (self_id, speaker, "all") and (members is None or qq in members):
                        found[qq] = self.names.get(qq) or str(getattr(comp, "name", "") or qq)
        except Exception:
            pass
        first_line = text.split("\n", 1)[0] if text else ""
        if first_line:
            for uid in (members if members is not None else self.names):
                name = self.names.get(uid, "")
                if uid in (self_id, speaker) or uid in found:
                    continue
                if members is not None and uid not in members:
                    continue
                if len(name) >= 2 and name in first_line:
                    found[uid] = name
        return [(uid, memory.display_name(name)) for uid, name in found.items()]

    async def _mood(self, now: float, viewer_sid: str = "") -> str:
        raw = await self.db.run(self.db.kv_get, "mood", "")
        if not raw:
            return ""
        try:
            data = json.loads(raw)
            # 摘要里的心情可能复述具体事件，仅原会话可见，不向签名公开。
            source = str(data.get("sid") or "")
            if not source or source != viewer_sid:
                return ""
            if now - float(data.get("ts", 0)) < 6 * 3600:
                return str(data.get("text", ""))
        except Exception:
            pass
        return ""
