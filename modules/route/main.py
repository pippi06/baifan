"""白饭·分流：群聊、私聊、管理员私聊各用各的模型；还能按人、按群单独开关。

做法很简单：每条消息进来时，看它属于哪一类，把后台给这一类选的提供商标在这条消息上，
AstrBot 回话时就会用它。没选的那一类什么都不标，照 AstrBot 自己的设置走。

只管"她回话"用的模型。别的插件自己在后台调用模型（整理记忆、排日程之类）不归这里管。

名单：私聊过她的人、她所在的群会自动记下来，管理员用指令对每个人、每个群单独开关。
关掉的那些消息在最前面就拦下，不交给模型，也不让别的插件处理。

注意：这个文件不要加 `from __future__ import annotations`。
"""

import asyncio
import json
import os
import re
import tempfile
import time
from copy import deepcopy
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

from ...access import is_admin, module_data_dir
from ...connections import OFFICIAL
from ...core.identity import OPEN_ID, QQ_NUMBER
from ...core.platform_adapter import event_adapter, is_onebot

try:
    from astrbot.core.star.filter.command import GreedyStr
except Exception:  # pragma: no cover
    GreedyStr = str

PLUGIN_NAME = "astrbot_plugin_baifan_route"

EXTRA_KEY = "selected_provider"  # AstrBot 认这个名字：这条消息指定用哪个提供商
KINDS = (("group", "群聊"), ("private", "私聊"), ("admin_private", "管理员私聊"))
# 两张名单：存在文件里的名字、给人看的叫法、后台"默认"那一项的名字
BOOKS = {"people": ("人", "private_default"), "groups": ("群", "group_default")}
SHOW_MAX = 60


class BaifanRoute:
    def __init__(self, context: Context, config: dict | None = None):
        self.context = context
        self.config = config if config is not None else {}
        self._record_lock = asyncio.Lock()
        self._recording = {}
        self._closed = False
        self._warned: set[str] = set()
        self.list_path = self._data_dir() / "lists.json"
        self._backup = self.list_path.with_suffix(".json.bak")
        self._pending = self.list_path.with_suffix(".json.pending")
        self._readonly = ""
        self._save_error = ""
        self._fresh = not any(p.exists() for p in (self.list_path, self._backup, self._pending))
        self.lists = self._load_lists()
        self._committed = deepcopy(self.lists)
        if not self._readonly and not self._current():
            self._save_lists()
        self._deny_told: dict[str, float] = {}
        self._muted_told: dict[str, float] = {}

    # ------------------------------------------------------------------
    # 名单
    # ------------------------------------------------------------------

    @staticmethod
    def _data_dir() -> Path:
        return module_data_dir(PLUGIN_NAME)

    @staticmethod
    def _read(path: Path, legacy: bool = False) -> dict:
        def unique(pairs):
            data = {}
            for k, value in pairs:
                if k in data:
                    raise ValueError("名单字段重复")
                data[k] = value
            return data

        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise ValueError("名单格式错误")
        for book in BOOKS:
            if not isinstance(data.get(book), dict):
                raise ValueError("缺少名单")
            for key, entry in data[book].items():
                if (not key or key.strip() != key or not isinstance(entry, dict) or "on" not in entry
                        or (entry["on"] is not None and type(entry["on"]) is not bool)
                        or not isinstance(entry.get("name", ""), str)):
                    raise ValueError("名单条目格式错误")
        if not legacy or "defaults" in data:
            defaults = data.get("defaults")
            if not isinstance(defaults, dict) or any(type(defaults.get(b)) is not bool for b in BOOKS):
                raise ValueError("默认开关格式错误")
        return data

    def _load_lists(self) -> dict:
        empty = {"people": {}, "groups": {}}
        if self._fresh:
            return empty
        try:
            return self._read(self.list_path, legacy=True)
        except Exception:
            # 主文件留在原位，避免查看名单时顺手写回，误让定时投递恢复。
            try:
                if self._pending.exists():
                    raise ValueError("快照未确认")
                saved = self._read(self._backup)
                self._readonly = "名单文件损坏或缺失，使用上次有效快照。"
            except Exception:
                saved = {**empty, "defaults": dict.fromkeys(BOOKS, False)}
                self._readonly = "名单文件损坏或缺失，没有可信快照，普通会话已暂停。"
            self._readonly += "请修复名单并重载白饭。"
            logger.warning(f"[白饭·分流] {self._readonly}")
            return saved

    def _defaults(self) -> dict:
        return {b: str(self.config.get(k, "允许") or "允许").strip() != "不允许"
                for b, (_, k) in BOOKS.items()}

    def _current(self) -> bool:
        try:
            return (self.lists.get("defaults") == self._defaults() and not self._pending.exists()
                    and self._read(self._backup) == self.lists)
        except Exception:
            return False

    def _writable(self) -> bool:
        """外部损坏或替换了文件时，旧实例不能拿自己的名单覆盖它。"""
        if self._readonly:
            return False
        if self._fresh and not self.list_path.exists():
            return True
        try:
            disk = self._read(self.list_path, legacy=True)
            if disk == self._committed:
                return True
        except Exception:
            pass
        self._readonly = "名单文件损坏、缺失或已变动，使用上次有效快照。请核对文件并重载白饭。"
        logger.warning(f"[白饭·分流] {self._readonly}")
        return False

    def _stage(self, folder: Path, name: str, data: dict) -> Path:
        path = folder / name
        # Windows 对只读句柄执行 fsync 可能报错。先在写入句柄刷盘，关闭后再校验。
        with path.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        if self._read(path) != data:
            raise ValueError("写入校验失败")
        return path

    def _commit(self, tmp, primary, mirror):
        """最后核对、替换两个文件与发布内存开关之间不得让出事件循环。"""
        # 换备份与换主文件间若进程中断，新备份不能单独作为放行依据。
        pending_before = self._pending.exists()
        self._pending.touch()
        try:
            os.replace(mirror, self._backup)
            os.replace(primary, self.list_path)
        except Exception:
            if not mirror.exists():
                if "defaults" in self._committed:
                    os.replace(self._stage(tmp, "old", self._committed), self._backup)
                else:
                    self._backup.unlink(missing_ok=True)
            if not pending_before:
                self._pending.unlink(missing_ok=True)
            raise
        self._committed = deepcopy(self.lists)
        self._fresh = False
        self._save_error = ""
        try:
            self._pending.unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"[白饭·分流] 名单已保存，备份确认标记待清理。类型 {type(e).__name__}")
        return True

    def _save_failed(self, exc):
        self.lists = deepcopy(self._committed)
        self._save_error = "名单保存失败，修改未生效。"
        logger.warning("[白饭·分流] 名单没存上。类型 %s", type(exc).__name__)
        return False

    def _save_lists(self) -> bool:
        """管理员命令及控制台沿用同步提交，主文件是提交点。"""
        if not self._writable():
            self.lists = deepcopy(self._committed)
            return False
        self.lists["defaults"] = self._defaults()
        try:
            with tempfile.TemporaryDirectory(prefix=".bf-roster-", dir=self.list_path.parent, ignore_cleanup_errors=True) as folder:
                tmp = Path(folder)
                return self._commit(tmp, *self._prepare(tmp, self.lists))
        except Exception as exc:
            return self._save_failed(exc)

    def _prepare(self, tmp, data):
        return self._stage(tmp, "main", data), self._stage(tmp, "backup", data)

    def _record_blocked(self):
        suite = getattr(self, "suite", None)
        return self._closed or getattr(suite, "_stopping", False) or getattr(suite, "vault_queued", False)

    async def terminate(self):
        self._closed = True
        async with self._record_lock:
            pass  # 确认旧实例的写线程已退出，临时文件已清理。

    async def _record(self, book, key, name):
        """新会话/改名时后台写临时文件。并发管理员操作优先，不以旧名单覆盖新授权。"""
        from ...lifecycle import _settle
        key, name = key.strip(), name.strip()
        if name == key:
            name = ""
        async with self._record_lock:
            while not self._readonly and not self._record_blocked():
                entry = self.lists[book].get(key)
                change = key and (entry is None or (name and entry.get("name") != name))
                defaults = self._defaults()
                if not change and self.lists.get("defaults") == defaults:
                    return
                committed = self._committed
                draft = deepcopy(self.lists)
                draft["defaults"] = defaults
                if change:
                    draft[book][key] = dict(entry or {"on": None}, name=name)
                try:
                    with tempfile.TemporaryDirectory(prefix=".bf-roster-", dir=self.list_path.parent, ignore_cleanup_errors=True) as folder:
                        tmp = Path(folder)
                        # 等写线程退出才销毁临时目录。取消不发布草稿。
                        files = await _settle(asyncio.create_task(asyncio.to_thread(self._prepare, tmp, draft)))
                        if self._record_blocked():
                            return
                        if committed is not self._committed or defaults != self._defaults():
                            continue
                        if not self._writable():
                            return
                        self.lists = draft
                        self._commit(tmp, *files)
                        return
                except Exception as exc:
                    if committed is self._committed:
                        self._save_failed(exc)
                    return

    def note(self, book: str, key: str, name: str = "") -> bool:
        """把一个人或一个群记进名单（新的排在最后，序号不会变）。有变化返回 True。"""
        key, name = str(key or "").strip(), str(name or "").strip()
        if self._readonly or not key:
            return False
        if name == key:
            name = ""  # 有时拿不到昵称，给的就是号码本身，别拿它盖掉已有的名字
        entry = self.lists[book].get(key)
        if entry is None:
            self.lists[book][key] = {"name": name, "on": None}
            return True
        if name and entry.get("name") != name:
            entry["name"] = name
            return True
        return False

    def default_on(self, book: str) -> bool:
        if self._readonly or self._save_error:
            return self.lists.get("defaults", {}).get(book, False) and self._defaults()[book]
        return self._defaults()[book]

    def allowed(self, book: str, key: str) -> bool:
        """这个人（这个群）现在让不让她回。单独设过的按设的来，没设过的按后台的默认。"""
        on = (self.lists[book].get(str(key)) or {}).get("on")
        return self.default_on(book) if on is None else bool(on)

    async def _pull(self, event, book: str) -> None:
        """顺便把她的 QQ 好友（或她在的群）补进名单。拿不到就算了。"""
        adapter = event_adapter(self, event)
        if not self._writable() or adapter.client is None:
            return
        try:
            if book == "people":
                rows = await adapter.request("get_friend_list")
                pairs = [(r.get("user_id"), r.get("remark") or r.get("nickname")) for r in rows or []]
            else:
                rows = await adapter.request("get_group_list")
                pairs = [(r.get("group_id"), r.get("group_name")) for r in rows or []]
        except Exception as e:
            logger.debug(f"[白饭·分流] 没拿到 QQ 那边的列表。类型 {type(e).__name__}")
            return
        if self._record_blocked() or not adapter.matches(event):
            return
        self_id = str(event.get_self_id() or "")
        changed = [self.note(book, str(k), str(n or "")) for k, n in pairs if k and str(k) != self_id]
        if any(changed) or self.lists.get("defaults") != self._defaults():
            self._save_lists()

    def show(self, book: str) -> str:
        label = BOOKS[book][0]
        entries = list(self.lists[book].items())
        cmd = "私聊" if book == "people" else "群"
        if not entries:
            return f"名单还是空的。有{label}{'私聊过⟨她⟩' if book == 'people' else '里的人说过话'}之后会自动出现在这里。"
        default = "开" if self.default_on(book) else "关"
        lines = [f"📋 {'私聊' if book == 'people' else '群'}名单（没单独设过的默认{default}）："]
        for i, (key, entry) in enumerate(entries[:SHOW_MAX], 1):
            on = entry.get("on")
            state = f"默认（{default}）" if on is None else ("开" if on else "关")
            lines.append(f"{i}. {entry.get('name') or '（没拿到名字）'} {key}　{state}")
        if len(entries) > SHOW_MAX:
            lines.append(f"……还有 {len(entries) - SHOW_MAX} 个没列出来，可以直接用完整 ID 开关。")
        lines.append(f"改：/{cmd}开 序号　/{cmd}关 序号（可以写多个，也可以直接写完整 ID）")
        return "\n".join(lines)

    def switch(self, book: str, targets: str, on: bool, *, add_numbers=True, add_openids=False) -> str:
        """按序号或号码开关。返回给管理员看的结果。"""
        if self._readonly:
            return "修改失败。" + self._readonly
        label = BOOKS[book][0]
        cmd = ("私聊" if book == "people" else "群") + ("开" if on else "关")
        # 官方平台的 OpenID 可能包含数字，不得把其中的数字当成名单序号或 QQ 号。
        tokens = [tok for tok in re.split(r"[\s,，、;；]+", str(targets or "")) if tok]
        if not tokens:
            return f"要改哪个{label}？写名单里的序号或者号码，比如：/{cmd} 1 3"
        keys = list(self.lists[book].keys())
        done, missed = [], []
        for tok in tokens:
            if tok in self.lists[book]:
                key = tok
            elif len(tok) <= 3 and tok.isdecimal() and 1 <= int(tok) <= len(keys):
                key = keys[int(tok) - 1]
            elif ((add_numbers and len(tok) >= 5 and QQ_NUMBER.fullmatch(tok))
                    or (add_openids and OPEN_ID.fullmatch(tok))):
                key = tok  # 名单里还没有的号码：直接记进去
                self.note(book, key)
            else:
                missed.append(tok)
                continue
            self.lists[book][key]["on"] = on
            done.append(f"{self.lists[book][key].get('name') or key}（{key}）")
        if done and not self._save_lists():
            return self._readonly or self._save_error
        text = (f"已{'打开' if on else '关掉'}：" + "、".join(done)) if done else ""
        if missed:
            text += ("\n" if text else "") + f"名单里没有序号 {'、'.join(missed)}，先发名单指令看一下。"
        return text

    @staticmethod
    def _is_admin(event) -> bool:
        return is_admin(event)

    async def gate(self, event) -> bool:
        """这条消息要不要拦下。顺手把人和群记进名单。返回 True 表示已经拦了。"""
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        if uid != uid.strip() or gid != gid.strip() or self._record_blocked():
            event.should_call_llm(True)
            event.stop_event()
            return True
        if not uid or uid == str(event.get_self_id() or ""):
            return False
        if gid:
            book, key, name = "groups", gid, ""
        else:
            book, key, name = "people", uid, str(event.get_sender_name() or "")
        entry = self.lists[book].get(key)
        token = (book, key)
        if (token in self._recording or entry is None or (name and name != key and name != entry.get("name"))
                or self.lists.get("defaults") != self._defaults()):
            self._recording[token] = self._recording.get(token, 0) + 1
            try:
                await self._record(book, key, name)
            finally:
                self._recording[token] -= 1
                if not self._recording[token]:
                    self._recording.pop(token)
            if self._record_blocked():
                event.should_call_llm(True)
                event.stop_event()
                return True
        if self._is_admin(event) or self.allowed(book, key):
            return False
        reply = str(self.config.get("private_deny_reply", "") or "").strip()
        now = time.time()
        if book == "people" and reply and now - self._deny_told.get(uid, 0) > 3600:
            if len(self._deny_told) >= 4096:
                self._deny_told = {k:t for k,t in self._deny_told.items() if now-t <= 3600}
                if len(self._deny_told) >= 4096:
                    self._deny_told.pop(next(iter(self._deny_told)))
            self._deny_told[uid] = now
            try:
                await event.send(event.plain_result(reply))
            except Exception as e:
                logger.debug(f"[白饭·分流] 提示没发出去。类型 {type(e).__name__}")
        brain = getattr(getattr(self, "suite", None), "brain", None)
        if brain is not None and (book == "people" or event.is_at_or_wake_command):
            # 没叫她的群聊本来也未必回，不记，免得把别的记录挤掉
            own = (self.lists[book].get(key) or {}).get("on")
            brain._note_diag(event, "名单没放行", gid=gid, uid=uid, code="roster_broken" if self._readonly else "roster",
                             entry="default" if own is None else "off")
        event.should_call_llm(True)  # 不让 AstrBot 自己去回
        event.stop_event()  # 也不让后面的插件处理
        return True

    # ------------------------------------------------------------------
    # 分流
    # ------------------------------------------------------------------

    def picked(self, kind: str) -> str:
        return str(self.config.get(kind, "") or "").strip()

    @staticmethod
    def kind_of(event) -> str:
        """这条消息算哪一类。"""
        try:
            private = bool(event.is_private_chat())
        except Exception:
            private = not str(event.get_group_id() or "")
        if not private:
            return "group"
        admin = is_admin(event)
        return "admin_private" if admin else "private"

    def wanted(self, kind: str) -> str:
        """这一类该用哪个提供商的 ID；空的表示不指定。管理员私聊没单独选时，跟普通私聊走。"""
        if not self.config.get("enabled", True):
            return ""
        chosen = self.picked(kind)
        if not chosen and kind == "admin_private":
            chosen = self.picked("private")
        return chosen

    def exists(self, provider_id: str) -> bool:
        try:
            return self.context.get_provider_by_id(provider_id) is not None
        except Exception:
            return False

    def describe(self, provider_id: str) -> str:
        """提供商的 ID 加上它现在用的模型名。"""
        try:
            prov = self.context.get_provider_by_id(provider_id)
            model = str(prov.get_model() or "") if prov is not None else ""
        except Exception:
            model = ""
        return f"{provider_id}（{model}）" if model and model != provider_id else provider_id

    def default_text(self, event) -> str:
        try:
            prov = self.context.get_using_provider(event.unified_msg_origin)
            pid = str((getattr(prov, "provider_config", None) or {}).get("id", "") or "") if prov is not None else ""
        except Exception:
            pid = ""
        return f"跟 AstrBot 默认走（现在是 {self.describe(pid)}）" if pid else "跟 AstrBot 默认走"

    # 优先级调高，赶在别的插件替 AstrBot 发起回复之前标好
    async def on_message(self, event: AstrMessageEvent):
        """先看这个人、这个群让不让聊；让的话，给消息标上该用的提供商"""
        if await self.gate(event):
            return
        suite = getattr(self, "suite", None)
        if getattr(getattr(suite, "brain", None), "router", None) is not None:
            from ...core.chat_meter import select
            if select(suite, self, event):
                await self._say_muted(event)
            return
        kind = self.kind_of(event)
        want = self.wanted(kind)
        if not want or event.get_extra(EXTRA_KEY):
            return
        if not self.exists(want):
            # 选的提供商被删了或被停用了：不标，让 AstrBot 用默认的，免得她直接不回话
            if want not in self._warned:
                self._warned.add(want)
                logger.warning(f"[白饭·分流] 找不到提供商 {want}，这类消息先跟 AstrBot 默认走。请在白饭控制台的模型分流中重新选择。")
            return
        event.set_extra(EXTRA_KEY, want)

    async def _say_muted(self, event):
        """叫了她却没有一条许可的线路能用：说一声，别让人以为她坏了。同一个会话六小时一次，合计也有上限。"""
        if not (event.is_private_chat() or event.is_at_or_wake_command):
            return
        from ...core import life_state
        brain, now = self.suite.brain, time.time()
        if not brain.enabled() or life_state.sleep_mode(brain) == "silent" and life_state.asleep(brain):
            return
        self._muted_told = {k: t for k, t in self._muted_told.items() if now - t < 6 * 3600}
        if event.unified_msg_origin in self._muted_told or len(self._muted_told) >= 20:
            return
        self._muted_told[event.unified_msg_origin] = now
        try:
            await event.send(event.plain_result("这里能用的模型线路没配好，我暂时回不了话。请主人到白饭控制台的「模型分流 → 群与个人」看一下。"))
        except Exception as e:
            logger.debug(f"[白饭·分流] 提示没发出去。类型 {type(e).__name__}")

    async def cmd_show(self, event: AstrMessageEvent):
        """看群聊、私聊、管理员私聊现在各用哪个模型（管理员）"""
        admin = is_admin(event)
        if not admin:
            yield event.plain_result("这个指令只有管理员能用。")
            return
        if not self.config.get("enabled", True):
            yield event.plain_result("分流现在是关着的，三类消息都" + self.default_text(event) + "。")
            return
        here = self.kind_of(event)
        lines = ["🔀 现在的分流："]
        for kind, label in KINDS:
            want = self.wanted(kind)
            if not want:
                text = self.default_text(event)
            elif not self.exists(want):
                text = f"选的 {want} 找不到了，暂时跟 AstrBot 默认走"
            else:
                text = self.describe(want)
                if kind == "admin_private" and not self.picked(kind):
                    text += "，和私聊一样"
            lines.append(f"{label}：{text}" + ("　← 这里" if kind == here else ""))
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # 名单指令（都只有管理员能用）
    # ------------------------------------------------------------------

    async def _list_cmd(self, event, book: str):
        if not self._is_admin(event):
            return "这个指令只有管理员能用。"
        if book == "people" and (event.get_group_id() or not event.is_private_chat()):
            return "这个指令请在私聊里用"
        await self._pull(event, book)
        warning = self._readonly or self._save_error
        return ("⚠ " + warning + "\n" if warning else "") + self.show(book)

    def _switch_cmd(self, event, book: str, targets, on: bool) -> str:
        if not self._is_admin(event):
            return "这个指令只有管理员能用。"
        return self.switch(book, str(targets or ""), on, add_numbers=is_onebot(event),
                           add_openids=event.get_platform_name() in OFFICIAL)

    async def cmd_people(self, event: AstrMessageEvent):
        """看谁私聊过她、每个人现在是开还是关（管理员私聊）"""
        yield event.plain_result(await self._list_cmd(event, "people"))

    async def cmd_people_on(self, event: AstrMessageEvent, targets: GreedyStr):
        """允许某些人私聊她。/私聊开 1 3 或 /私聊开 QQ号（管理员）"""
        yield event.plain_result(self._switch_cmd(event, "people", targets, True))

    async def cmd_people_off(self, event: AstrMessageEvent, targets: GreedyStr):
        """不让某些人私聊她。/私聊关 2 或 /私聊关 QQ号（管理员）"""
        yield event.plain_result(self._switch_cmd(event, "people", targets, False))

    async def cmd_groups(self, event: AstrMessageEvent):
        """看她在哪些群、每个群现在是开还是关（管理员）"""
        yield event.plain_result(await self._list_cmd(event, "groups"))

    async def cmd_groups_on(self, event: AstrMessageEvent, targets: GreedyStr):
        """让她在某些群里说话。/群开 1 或 /群开 群号（管理员）"""
        yield event.plain_result(self._switch_cmd(event, "groups", targets, True))

    async def cmd_groups_off(self, event: AstrMessageEvent, targets: GreedyStr):
        """让她在某些群里闭嘴。/群关 2 或 /群关 群号（管理员）"""
        yield event.plain_result(self._switch_cmd(event, "groups", targets, False))
