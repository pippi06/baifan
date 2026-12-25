"""记忆查询、来源、人工修改、遗忘和模型检索工具。"""

from __future__ import annotations

import asyncio

import astrbot.api.message_components as Comp
from astrbot.api import logger

from .. import behavior, command_words, dream, memory
from ..embed import Probe
from ..route_policy import permitted
from ..util import bigrams, clip, day_str, relevance, same_fact


class MemoryCommands:
    # ------------------------------------------------------------------
    # 指令背后的逻辑（返回要发出去的文字）
    # ------------------------------------------------------------------

    @staticmethod
    def first_at(event) -> tuple[str, str]:
        self_id = str(event.get_self_id() or "")
        try:
            for comp in event.get_messages() or []:
                if isinstance(comp, Comp.At):
                    qq = str(comp.qq)
                    if qq and qq not in (self_id, "all"):
                        return qq, str(getattr(comp, "name", "") or "")
        except Exception:
            pass
        return "", ""

    MEMORY_PAGE = 20
    REMEMBER_MAX = 60

    async def cmd_memory(self, event, page="") -> str:
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        target, target_name = self.first_at(event)
        if target and target != uid and not self.is_admin(event):
            return "只能看自己的。看别人的要管理员才行。"
        target = target or uid
        # 群里只展示公开的记忆；私聊里得来的只在私聊里给本人看
        scopes = ("public",) if gid else ("public", "private")
        # 星图里限了范围的也列出来（群里只多列限这个群的），不然本人看不到编号，改不了也删不掉
        rows = await self.db.run(self.db.own_memories, f"u:{target}", scopes, 2000, f"g:{gid}" if gid else "")
        if not rows:
            return "关于这个人，我还什么都没记住。"
        total, pages = len(rows), -(-len(rows) // self.MEMORY_PAGE)
        number = (command_words.ids(page) or [1])[0]
        number = max(1, min(number, pages))
        rows = rows[(number - 1) * self.MEMORY_PAGE:number * self.MEMORY_PAGE]
        who = "你" if target == uid else (target_name or self.names.get(target, target))
        lines = [
            f"我记得关于{who}的事（/忘记 编号 可以删，/改记忆 编号 新内容 可以改，/来源 编号 看出处）："
        ]
        origins = await self.db.run(self.db.origins_for, [int(r["id"]) for r in rows])
        pins = await self.db.run(self.db.pinned, [int(r["id"]) for r in rows])
        for r in rows:
            label = memory.CAT_LABEL.get(r["cat"], r["cat"])
            tags = []
            if int(r["id"]) in pins:
                tags.append("你让记的")
            if origins.get(int(r["id"]), {}).get("derived"):
                tags.append("归纳")
            if r["kind"] == "joke":
                tags.append("玩笑")
            if r["tier"] == "short":
                tags.append("短期")
            if r["scope"] == "private":
                tags.append("私聊")
            if r["rule_paused"]:
                tags.append("暂停使用")
            elif r["rule_sid"]:
                tags.append("只在这个群用" if r["rule_sid"] == f"g:{gid}" else
                            "只在私聊用" if r["rule_sid"].startswith("p:") else "只在某个群用")
            tag = f"（{'，'.join(tags)}）" if tags else ""
            lines.append(f"#{r['id']} [{label}] {r['content']}{tag}")
        if pages > 1:
            follow = f"/记忆 {number + 1} 看下一页" if number < pages else "/记忆 1 回第一页"
            lines.append(f"一共 {total} 条，这是第 {number} 页，共 {pages} 页。{follow}")
        return "\n".join(lines)

    GONE = "没有这个编号的记忆。"
    FORGOT = "以后聊到同样的事也不会再记；想让我重新记，用 /记住。"

    async def _editable(self, event, mem_id: int):
        """这条记忆当前这个人能不能动。返回 (记录, 错误提示)。"""
        row = await self.db.run(self.db.get_memory, int(mem_id or 0))
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        if row is None or (row["scope"] == "private" and gid):
            return None, "没有这个编号的记忆。"
        if row["scope"] == "private" and row["subject"] != f"u:{uid}":
            return None, "没有这个编号的记忆。"
        if not (self.is_admin(event) or row["subject"] == f"u:{uid}"):
            return None, "这条不是关于你的，要管理员才能动。"
        return row, ""

    async def cmd_forget(self, event, mem_id) -> str:
        """编号可以写几个。混了别的字就一条都不删，删错了找不回来。"""
        found = command_words.ids(str(mem_id or ""))
        if not found:
            return "用法：/忘记 编号，几条一起忘就空格隔开，比如 /忘记 3 5。编号发 /记忆 看。"
        if len(found) > 20:
            return "一次最多忘 20 条，分几次来。"
        checked = [(i, *await self._editable(event, i)) for i in found]
        if len(found) == 1:
            _, row, err = checked[0]
            return await self.db.run(self._forget, row) if row is not None else err + " 用法：/忘记 编号"
        lines, done = [], False
        for i, row, err in checked:
            said = await self.db.run(self._forget, row) if row is not None else err
            if row is not None and said == self.GONE:
                said = f"好，#{i} 我忘了。"  # 它是前面那条的来历，已经跟着一起删了
            done = done or self.FORGOT in said
            lines.append((f"#{i}：" if f"#{i} " not in said else "") + said.replace(self.FORGOT, ""))
        return "\n".join(lines + [self.FORGOT] * done)

    def _memory_conflict(self, row) -> str:
        """鉴权后可能已经有人动过这条记忆，写入事务里再核对一次。面板行另带来源等列。"""
        current = self.db.get_memory(row["id"])
        if current is None:
            return self.GONE
        if any(current[key] != row[key] for key in current.keys()):
            return "这条记忆刚被改过，请重新查看后再操作。"
        return ""

    def _forget_roots(self, row):
        """预览与写入共同使用这套范围判断。调用方持有数据库锁。"""
        mem_id = int(row["id"])
        roots, seen, frontier = [], {mem_id}, [mem_id]
        for _ in range(6):
            nxt: list[int] = []
            for o in self.db.origins_for(frontier).values():
                for i in o["from_ids"]:
                    if i in seen:
                        continue
                    seen.add(i)
                    r = self.db.get_memory(i)
                    if (
                        r is None or r["subject"] != row["subject"]
                        or not r["archived"] or self.db.pinned([i])
                    ):  # fmt: skip
                        continue
                    roots.append(r)
                    nxt.append(i)
            frontier = nxt
            if not frontier:
                break
        return roots

    def _forget(self, row) -> str:
        """忘掉一条记忆，连根：它是由哪几条整理来的，那几条归档着的旧记忆也一起删；
        记下这些话，之后聊天里再出现也不重新记。（同步，放线程里跑）

        往回找的时候只删"还归档着、不是他让记的、同一个对象"的旧记忆。碰到已经重新启用的、
        或者他后来 /改记忆 手改过的，就停在那儿，那一支不再往上删——那已经是另一件事了。"""
        mem_id = int(row["id"])
        with self.db.transaction():
            if error := self._memory_conflict(row):
                return error
            roots = self._forget_roots(row)
            built = [r for r in self.db.derived_from(mem_id) if r["subject"] == row["subject"]]
            if row["subject"].startswith("g:"):
                from .. import learning
                audit = learning.load(self.db, row["subject"])
                if any(str(r["id"]) in audit["audit"] for r in [row, *roots]):
                    for old in [row, *roots]:
                        audit["audit"].pop(str(old["id"]), None)
                    learning.save(self.db, row["subject"], audit)
            self.db.add_forgotten(row["subject"], [row["content"]] + [r["content"] for r in roots])
            for r in roots:
                self.db.delete_memory(int(r["id"]))
            self.db.delete_memory(mem_id)
            self.db.origin_clean()
            self.db.vec_clean()
            behavior.forgotten(self.db, [mem_id, *(int(r["id"]) for r in roots)],
                               [row["content"], *(r["content"] for r in roots)], subject=row["subject"])
        msg = f"好，#{mem_id} 我忘了"
        if roots:
            msg += f"，它是由 {len(roots)} 条旧记忆整理来的，那几条也一起忘了"
        msg += "。" + self.FORGOT
        if built:
            msg += "\n不过这条已经被整理进了 " + "、".join(f"#{r['id']}" for r in built) + "，那里面可能还带着它的内容，要忘得彻底就把那条也 /忘记。"
        return msg

    async def cmd_edit(self, event, mem_id: int, text: str) -> str:
        text = clip(str(text or "").strip(), 60)
        if not text:
            return "用法：/改记忆 编号 新内容"
        row, err = await self._editable(event, mem_id)
        if row is None:
            return err
        # 他亲手改的：转成长期、清掉到期时间（不然改的是条快过期的近况，到点照样被归档），
        # 并钉住，之后整理和做梦都不动它
        def write() -> str:
            with self.db.transaction():
                if error := self._memory_conflict(row):
                    return error
                if not self.db.update_memory(
                    row["id"], content=text, archived=0, kind="fact", tier="long", expires=0.0
                ):
                    return "没有这个编号的记忆。"
                self.db.pin(row["id"])
                return f"#{row['id']} 改成了：{text}"

        return await self.db.run(write)

    async def cmd_remember(self, event, text: str) -> str:
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        target, _ = self.first_at(event)
        if target and target != uid and not self.is_admin(event):
            return "只能让我记关于你自己的事。"
        target = target or uid
        text = " ".join(w for w in str(text or "").split() if not w.startswith("@"))
        cut = len(text) > self.REMEMBER_MAX
        text = clip(text, self.REMEMBER_MAX)
        if len(text) < 2:
            return "用法：/记住 要记的内容"
        scope = "public" if gid else "private"
        subject = f"u:{target}"
        src = f"g:{gid}" if gid else f"p:{uid}"

        def write() -> str:
            """撤掉对应的"别再记"、写入、钉住，是一件事：要么都成，要么都不成。（同步，放线程里跑）"""
            with self.db.transaction():
                # 以前让忘过同样的事：这次是他自己又让记的，只把对得上的那几条"别再记"撤掉
                back = [t for t in self.db.forgotten_texts(subject) if same_fact(text, t)]
                if back:
                    self.db.unforget(subject, back)
                # 他亲口让记的以他这次说的为准：是同一件事才改成这次的说法。
                # 字面像但日期、时间、数量或否定对不上的（周三/周五练腿）是两件事，各记一条
                existing = self.db.list_memories(subject, (scope,), 100)
                dup = next((r for r in existing if same_fact(text, r["content"])), None)
                if dup is not None:
                    self.db.update_memory(
                        dup["id"], content=text, tier="long", kind="fact", expires=0.0, archived=0
                    )
                    self.db.pin(dup["id"])
                    return f"记下了（更新了 #{dup['id']}）。"
                mem_id = self.db.add_memory(
                    subject, scope, memory.CAT_PROFILE, "fact", "long", text, "", 0.0, src
                )
                self.db.pin(mem_id)  # 他明确让记的：整理和做梦都不动，记忆满了也不挤它
                return f"记下了（#{mem_id}）。"

        said = await self.db.run(write)
        if cut:
            said += f"不过一条最多 {self.REMEMBER_MAX} 字，只记到「…{text[-9:-1]}」，后面的没记上，分几条发吧。"
        return said

    async def cmd_summarize(self, event, arg: str = "") -> str:
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        sid = f"g:{gid}" if gid else f"p:{uid}"
        if self.get_sess(sid).summarizing or sid in self._summing:
            return "正在整理了，等一下。"
        arg = arg.strip()
        if arg not in ("", "积压", "补"):
            return "用法：/整理记忆，/整理记忆 积压（只查看），/整理记忆 补（补一页，可能计费）。"
        changed = self.NO_BACKLOG
        if arg != "积压":
            await self._remember_umo(sid, event.unified_msg_origin)
            changed = await self.summarize(sid, backfill=arg == "补")
            if changed == self.BUSY:
                return "正在整理了，等一下。"
        count = await self.db.run(self.db.summary_backlog_count, sid)
        note = f"本会话还有 {count} 条积压原文。用 /整理记忆 补 可补一页（最多 150 条，可能计费）。" if count else ""
        if changed == self.NO_BACKLOG:
            return note or "本会话没有可补整理的积压原文。"
        if changed < 0:
            return "整理失败了，去后台日志里看看原因。" + note
        if arg == "补":
            return f"已补整理一页，改动了 {changed} 条记忆。" + note
        if changed == 0:
            return "没整理出新东西（可能是新消息太少，或者都记过了）。" + note
        return f"整理完了，改动了 {changed} 条记忆。" + note

    async def _private_search_groups(self, event, uid: str) -> set[str]:
        """历史发言只提供候选群。仅在当前账号能核实本人成员身份时开放群记忆。"""
        if not uid.isdecimal() or self.qq.client is None:
            return set()
        policy = await asyncio.to_thread(self._read_policy, self._route_path)
        groups = await self.db.run(self.db.groups_of, uid)
        if not self.qq.matches(event):
            return set()  # 等待名单和数据库期间切换了账号
        groups = [g for g in groups if g.isdecimal() and self.group_allowed(g)
                  and permitted(policy, "groups", g) is True]

        async def member(g):
            info = await self.qq.fetch("get_group_member_info", group_id=int(g), user_id=int(uid),
                                       no_cache=True, timeout=2)
            return (isinstance(info, dict) and str(info.get("group_id")) == g
                    and str(info.get("user_id")) == uid)

        confirmed = await asyncio.gather(*(member(g) for g in groups))
        return {f"g:{g}" for g, ok in zip(groups, confirmed) if ok}

    async def search(self, event, keyword: str) -> str:
        """给模型用的"翻旧账"工具。

        能翻到的范围是隔开的：
        - 群里：这个群的事、这个群里的人的公开记忆、发问者本人的公开记忆。别的群的事翻不到。
        - 私聊：这个人自己的记忆（公开的、私下的都算），加上他在的那些群的事。别人的翻不到。
        三路一起找：字面带这个词的（归档的也翻）、意思相近的（配了嵌入模型时）、
        这个会话还留着的原始聊天记录里带这个词的原话。他让忘掉的事，原话也不往外翻。"""
        keyword = str(keyword or "").strip()
        if len(keyword) < 2:
            return "关键词太短。"
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        scopes = ("public",) if gid else ("public", "private")
        mine = f"u:{uid}" if "private" in scopes else ""
        if gid:
            allowed = {f"g:{gid}", f"u:{uid}"} | {f"u:{m}" for m in await self._members_of(gid)}
        else:
            allowed = {f"u:{uid}"} | await self._private_search_groups(event, uid)
        # 范围放进查询里：先按"能翻谁的"筛，再排序取前几条。先取再筛的话，别的群的记忆一多就把这个群的挤掉了
        raw_rows = list(
            await self.db.run(self.db.search_memories, keyword, scopes, f"u:{uid}", 120, allowed)
        )
        if raw_rows:
            raw_rows = await self.db.run(self._unforgotten_cards, raw_rows, uid)
        rows = raw_rows[:8]
        # 群说法仅由本群审核后、按本轮触发条件注入。工具不能把旧条目绕送到私聊。
        seen = {int(r["id"]) for r in rows}
        probe = None
        try:
            vec = await self.embed.query(keyword) if self.embed.usable() else None
            if vec:
                probe = Probe(vec, self.embed.model_key(), self.embed_threshold())
        except Exception as e:
            logger.warning(f"[白饭] 翻旧账时算向量出错，只按字面找：{type(e).__name__}")
        if probe is not None:
            pool = await self.db.run(self.db.visible_memories, mine, 1500, allowed)
            sims = await self.db.run(probe.sims, self.db, pool)
            near_candidates = sorted(
                (r for r in pool if int(r["id"]) not in seen and probe.hit(sims.get(int(r["id"]), 0.0))),
                key=lambda r: -sims[int(r["id"])],
            )[:60]  # fmt: skip
            if near_candidates:
                near_candidates = await self.db.run(self._unforgotten_cards, near_candidates, uid)
            rows += near_candidates[:5]
        sid = f"g:{gid}" if gid else f"p:{uid}"
        said = await self.db.run(self.db.search_messages, sid, keyword, 40)
        said = (await self.db.run(self._visible_history, said, uid))[:6]
        if not rows and not said:
            return "没翻到相关的记忆，聊天记录里也没找到。"
        await self._load_people()
        lines = []
        if rows:
            origins = await self.db.run(self.db.origins_for, [int(r["id"]) for r in rows])
            lines.append("记得的：")
            for r in rows:
                owner = r["subject"]
                who = "群里" if owner.startswith("g:") else self.names.get(owner[2:], owner[2:])
                day = f"（{r['day']}）" if r["day"] else ""
                joke = "〔玩笑话〕" if r["kind"] == "joke" else ""
                induced = "〔归纳的，不是原话〕" if origins.get(int(r["id"]), {}).get("derived") else ""
                lines.append(f"- {who}：{r['content']}{day}{joke}{induced}")
        if said:
            lines.append("聊天记录里的原话：")
            for m in reversed(said):
                who = "你" if m["is_bot"] else m["name"]
                lines.append(f"- （{day_str(m['ts'], self.tz_hours)[5:]}）{who}：{clip(m['text'], 80)}")
        return "\n".join(lines)

    def _unforgotten_cards(self, rows, viewer: str):
        """翻旧账的结果（归档的、按意思找到的都算）再过一遍遗忘名单：同样内容的旧归档、
        另一条一模一样的记录，都不能把已经忘掉的事翻出来。与记忆星图用同一个判断：
        按"是不是同一件事"，只是字面沾边的别的事照常能查到。"""
        if not self.db.has_forgotten():
            return rows
        checks = [{"sid": "p:" + r["subject"][2:] if r["subject"].startswith("u:") else r["subject"],
                   "text": r["content"], "row": r} for r in rows]
        return [x["row"] for x in self._visible_history(checks, viewer, cards=True)]

    async def cmd_origin(self, event, mem_id: int) -> str:
        """管理员可在私聊里只读查看来源。普通人只能在私聊查自己的记忆。"""
        if event.get_group_id() or not event.is_private_chat():
            return "这个指令请在私聊里用"
        uid = str(event.get_sender_id() or "")
        admin = self.is_admin(event)
        mid = int(mem_id or 0)
        hidden = "没有这个编号的记忆。 用法：/来源 编号"

        def read():
            # 一次读取当前正文、来源与遗忘名单，不更改编辑和删除的权限。
            with self.db.transaction():
                row = self.db.get_memory(mid)
                if row is None:
                    return hidden
                subject = row["subject"]
                if not admin and (not uid or subject != f"u:{uid}"):
                    return hidden if row["scope"] == "private" else "这条不是关于你的，要管理员才能看。"
                label = memory.CAT_LABEL.get(row["cat"]) or dream.SELF_LABEL.get(row["cat"], row["cat"])
                text = self._report_content(row)
                lines = [f"#{mid} [{label}] {text}" + ("（已归档）" if row["archived"] else "")]
                if text == "（已忘记）":
                    return lines[0]
                origin = self.db.origins_for([mid]).get(mid)
                if origin is None:
                    return lines, str(row["src"] or ""), False, []
                if origin["from_ids"]:
                    verb = "归纳" if origin["derived"] else "整理"
                    lines.append(f"做梦时由这几条{verb}而来：")
                    for src in self.db.memories_by_ids(origin["from_ids"]):
                        if src["subject"] == subject:
                            date = day_str(src["created"], self.tz_hours)[5:]
                            lines.append(f"　#{src['id']}（{date} 记）{self._report_content(src)}")
                sid = origin["sid"]
                quotes = []
                if sid and origin["msg_to"] and (admin or not sid.startswith("p:") or sid == f"p:{uid}"):
                    raw = self.db.messages_between(sid, origin["msg_from"], origin["msg_to"], 200)
                    viewer = subject[2:] if subject.startswith("u:") else ""
                    msgs = self._visible_history(raw, viewer)
                    q = bigrams(row["content"])
                    near = sorted(
                        (m for m in msgs if not m["is_bot"] and (admin or m["uid"] == uid)
                         and relevance(q, m["text"]) > 0),
                        key=lambda m: -relevance(q, m["text"]),
                    )[:5]
                    if near:
                        quotes.append("那段里沾边的原话：")
                        for m in sorted(near, key=lambda m: m["id"]):
                            quotes.append(f"　{m['name']}：{clip(m['text'], 50)}")
                    elif not raw:
                        quotes.append("那段聊天的原话已经过了保留期，清掉了。")
                return lines, sid, True, quotes

        result = await self.db.run(read)
        if isinstance(result, str):
            return result
        lines, sid, has_origin, quotes = result
        where = await self._where(sid, "")
        if not has_origin:
            lines.append(f"这条是记出处之前记下的，只知道{where or '是早先记的'}。")
        elif where:
            lines.append(f"{where}。")
        return "\n".join(lines + quotes)

    async def _group_label(self, gid: str) -> str:
        name = await self._group_name(gid)
        return f"群「{name}」" if name else f"群 {gid} "

    async def _where(self, sid: str, here_gid: str) -> str:
        """把会话编号说成人话：出自哪儿。"""
        if sid.startswith("g:"):
            if sid[2:] == here_gid:
                return "出自这个群的聊天"
            return f"出自{await self._group_label(sid[2:])}的聊天"
        if sid.startswith("p:"):
            return "出自私聊"
        return ""
