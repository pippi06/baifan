"""按明确请求点歌，主动分享只能由授权调度器单独发起。搜索和转码允许切换音源，提交给 QQ 后不做猜测式重试。"""

import asyncio
from collections import OrderedDict
import re
import secrets
import time

import astrbot.api.message_components as Comp
from astrbot.api import logger
from ...core import recall
from ...core.util import now_local
from ...core.platform_adapter import is_onebot
from . import delivery, intent, playlists, settings, sources
from .audio import AudioCache

HELP = (
    "🎵 /点歌 周杰伦 晴天\n/点歌 心情 失恋\n/点歌 上一首 01:10-01:40\n"
    "/点歌 晴天 文件　/点歌 晴天 卡片\n也可以 @我 或叫我名字，说「来首周杰伦的晴天」。\n" + playlists.HELP
)


class Music:
    def __init__(self, suite, fun):
        self.suite, self.fun = suite, fun
        root = suite.brain.data_dir / "music"
        self.path = root / "state.json"
        self.library = root / "library"
        self.cache = AudioCache(root / "cache")
        self.config, self.stats = settings.read(self.path)
        self.revision = secrets.token_hex(12)
        self.active = set()
        self.sharing = set()
        self.seen = OrderedDict()
        self.last = OrderedDict()
        self.tasks = set()
        self.lock = asyncio.Lock()
        self.testing = False

    async def stop(self):
        pending = [t for t in self.tasks if t is not asyncio.current_task()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _store(self, cfg, stats):
        # 已持有 lock。停用时等落盘后再释放，避免覆盖下一次启动写入的数据。
        task = asyncio.create_task(asyncio.to_thread(settings.write, self.path, cfg, stats))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            self.config, self.stats = cfg, stats
            raise
        self.config, self.stats = cfg, stats

    async def panel(self, data):
        action = data["action"]
        message = ""
        if action not in ("music_get", "music_save", "music_test", "music_clear", "music_pool"):
            raise ValueError("未知点歌操作。")
        if action != "music_get":
            if data.get("confirm") is not True or data.get("revision") != self.revision:
                raise ValueError("设置已变更，请先刷新再确认。")
            if self.suite._stopping:
                raise ValueError("正在重载，请稍后重试。")
        if action == "music_save":
            async with self.lock:
                if data["revision"] != self.revision:
                    raise ValueError("其他页面已保存，请刷新后再试。")
                cfg = settings.validate(data.get("config"), self.config["sources"], previous=self.config)
                if cfg["enabled"]:
                    self.library.mkdir(mode=0o700, parents=True, exist_ok=True)
                await self._store(cfg, self.stats)
                self.revision = secrets.token_hex(12)
                self.last.clear()
            if not cfg["cache_mb"]:
                await asyncio.to_thread(self.cache.clear)
            message = "点歌设置已保存。"
        elif action == "music_pool":
            async with self.lock:
                if data["revision"] != self.revision:
                    raise ValueError("其他页面已保存，请刷新后再试。")
                pool = playlists.parse_pool(data.get("pool"))
                await self._store(self.config, dict(self.stats, pool=pool))
                self.revision = secrets.token_hex(12)
            message = f"已保存 {len(pool)} 首备选曲目。主动分享开关保持不变。"
        elif action == "music_clear":
            message = f"已清理 {await asyncio.to_thread(self.cache.clear)} 个转码缓存。"
        elif action == "music_test":
            idx, q = data.get("index"), data.get("query")
            if (
                type(idx) is not int
                or not 0 <= idx < len(self.config["sources"])
                or not isinstance(q, str)
                or not 0 < len(q.strip()) <= 96
            ):
                raise ValueError("请先保存音源并填写搜索词。")
            if self.testing:
                raise ValueError("正在测试另一个音源。")
            self.testing = True
            try:
                hits = await asyncio.wait_for(
                    sources.search(self.config["sources"][idx], q, self.library), 15
                )
                message = f"搜索完成，返回 {len(hits)} 首。没有下载或发送。"
                if hits:
                    message += " 首条为 " + hits[0]["title"]
            except Exception:
                raise ValueError("搜索失败，请检查地址、凭据与接口响应。") from None
            finally:
                self.testing = False
        cache = await asyncio.to_thread(
            self.cache.maintain, self.config["cache_mb"], self.config["cache_days"]
        )
        return dict(
            available=True,
            config=settings.public(self.config),
            library=str(self.library),
            cache=cache,
            history=[{k: v for k, v in row.items() if k not in ("query", "at")} for row in self.stats["history"]],
            pool=[f"{tag} | {song}" for tag, song in self.stats.get("pool", ())],
            playlists=sum(len(book) for book in self.stats.get("playlists", {}).values()),
            favorites=sum(len(rows) for book in self.stats.get("playlists", {}).values() for rows in book.values()),
            ready=self.cache.ready(),
            revision=self.revision,
            message=message,
        )

    def allowed(self, event, *, require_enabled=True):
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        route = self.suite.modules.get("route")
        if (
            (require_enabled and not self.config["enabled"])
            or self.suite._stopping
            or not self.fun._open(gid or "private", "music")
            or not uid
            or uid == str(event.get_self_id())
            or not route
            or self.suite._blocked
        ):
            return False
        if not (route._is_admin(event) or route.allowed("groups" if gid else "people", gid or uid)):
            return False
        groups = self.config["groups"]
        return (
            (self.fun._allowed(gid) and (not groups or gid in groups.split(",")))
            if gid
            else (event.is_private_chat() and self.config["private"])
        )

    async def natural(self, event, commands):
        b = self.suite.brain
        gid = str(event.get_group_id() or "")
        if not self.config["enabled"] or not self.allowed(event):
            return None
        if not (b.group_allowed(gid) if gid else b.private_allowed()):
            return None
        p = b.parse_event(event)
        if (
            p.at_targets
            or p.forward_ids
            or p.images
            or p.poke_target
            or (p.reply_uid and not p.reply_is_bot)
            or b.is_command(event, p.text, commands)
        ):
            return None
        try:
            req = intent.parse(p.text, list(b.bot_names()), bool(not gid or p.at_bot or p.reply_is_bot))
        except ValueError as exc:
            event.should_call_llm(True)
            return str(exc) if self.fun._play(event, "music") else ""
        if not req:
            return None
        event.should_call_llm(True)
        rest = req.pop("rest", "")
        answer = await self.run(event, req)
        if re.search("[来点放播听荐]一?首", rest):
            return "\n".join(x for x in (answer, "一次只放一首，另一首等会儿再点。") if x)
        if rest:
            # 歌归歌，后半句留在这条消息里，照常交给她回。歌名那截已经办完，不再给她看。
            if gid and not (p.at_bot or p.reply_is_bot):
                rest = (b.bot_names() or ("",))[0] + "，" + rest  # 只叫了名字的，名字要留着，不然她不知道是在叫她
            event.set_extra("bf_song_rest", rest)
            event.message_str = event.message_obj.message_str = rest
            event.message_obj.message = [c for c in event.get_messages() if not isinstance(c, Comp.Plain)] + [Comp.Plain(rest)]
        return answer

    async def command(self, event, text):
        if not self.allowed(event, require_enabled=False):
            return ""
        if not self.config["enabled"]:
            return "点歌尚未开启。管理员可在「娱乐」里的音乐点歌设置音源。"
        if not text.strip() or text.strip() == "帮助":
            return HELP if self.fun._play(event, "music") else ""
        try:
            if text.split(maxsplit=1)[0] in playlists.COMMANDS:
                gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id())
                async with self.lock:
                    if not self.allowed(event):
                        return ""
                    msg, changed, song = playlists.manage(self.stats, gid, uid, text)
                    if not song:
                        if not self.fun._play(event, "music"):
                            return ""
                        if changed is not None:
                            if self._repeated(event, gid, uid):
                                return ""
                            await self._store(self.config, dict(self.stats, playlists=changed))
                        return msg
                req = self._playback(song)
            else:
                req = intent.parse(text, [], command=True)
        except ValueError as exc:
            return str(exc) if self.fun._play(event, "music") else ""
        except OSError:
            return "未能写入歌单，请稍后重试。"
        return await self.run(event, req)

    @staticmethod
    def _playback(song, mode="", length=0):
        return dict(query=song, mood="", mode=mode, start=0, length=length, chorus=False, previous=False)

    async def proactive(self, event, *, mood, allowed):
        """没有主动开关、有效候选或当前会话授权时，连音源都不查询。"""
        if not callable(allowed):
            return "skipped"
        try:
            if allowed() is not True or not self.allowed(event) or not is_onebot(event):
                return "skipped"
            delivery._target(event, self.fun)
            gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id())
            target = "g:" + gid if gid else "p:" + uid
            if target in self.sharing:
                return "skipped"
            now = now_local(self.fun.tz_hours)
            song = playlists.choose(self.stats, gid, uid, mood, now)
            if not song:
                return "skipped"
            mode = self.config["mode"]
            req = self._playback(song, mode, 0 if mode == "card" else -1)
            self.sharing.add(target)
            try:
                return await self._run(event, req, allowed=allowed, choice=(mood, now))
            finally:
                self.sharing.discard(target)
        except Exception as exc:
            logger.warning("[白饭·主动分享] 已跳过本次音乐，类型 %s", type(exc).__name__)
            return "failed"

    @staticmethod
    def _remember(store, key, value, limit):
        store[key] = value
        store.move_to_end(key)
        while len(store) > limit:
            store.popitem(last=False)

    def _repeated(self, event, gid, uid):
        mid = str(getattr(event.message_obj, "message_id", "") or "")
        if not mid or mid == "0":
            return False
        stamp, key = time.monotonic(), (gid, uid, mid)
        if stamp - self.seen.get(key, -1000) < 300:
            return True
        self._remember(self.seen, key, stamp, 2048)
        return False

    async def _reserve(self, uid, cfg, ready=None):
        async with self.lock:
            if self.config is not cfg or ready and not ready():
                raise ValueError("点歌设置已改变。")
            today = now_local(self.fun.tz_hours).date().isoformat()
            users = self.stats["users"].copy() if self.stats["day"] == today else {}
            count, stamp = users.get(uid, [0, 0])
            if cfg["daily"] and count >= cfg["daily"]:
                raise ValueError("今天的点歌次数已用完。")
            wait = stamp + cfg["cooldown"] - time.time()
            if wait > 0:
                raise ValueError(f"稍等 {int(wait) + 1} 秒再点歌。")
            users[uid] = [count + 1, time.time()]
            await self._store(self.config, dict(self.stats, day=today, users=users))

    async def _history(self, uid, gid, title, mode, result, *, query="", auto=False):
        row = dict(
            time=now_local(self.fun.tz_hours).strftime("%m-%d %H:%M"),
            user=uid,
            scope="群 " + gid if gid else "私聊",
            track=title,
            mode=mode,
            result=result,
            query=query,
            auto=auto,
            at=int(time.time()),
        )
        async with self.lock:
            await self._store(self.config, dict(self.stats, history=[row] + self.stats["history"][:99]))

    async def _preflight(self, req, key, mode, cfg):
        if req["length"] > cfg["max_seconds"]:
            raise ValueError("片段超过时长上限，请缩短时间范围。")
        if mode != "card" and not self.cache.ready():
            raise ValueError("语音和文件需要 FFmpeg、ffprobe。可以试试音乐卡片。")
        if mode != "card" and not any(s["enabled"] and s["kind"] != "itunes" for s in cfg["sources"]):
            raise ValueError("当前音源只能提供歌曲链接，请改用卡片。")
        if req["previous"]:
            stamp, query = self.last.get(key, (0, ""))
            if not query or time.monotonic() - stamp > 600:
                raise ValueError("这次会话里没有你最近十分钟成功点过的歌，请指定歌名。")
            return query
        if not req["mood"]:
            return req["query"]
        b = self.suite.brain
        if not self.suite.chat_active or not b.enabled() or await b.over_budget(*key):
            raise ValueError("暂时不能用模型选歌，请直接指定歌名。")
        return ""

    async def _suggest(self, event, req):
        raw = await self.suite.brain.llm.chat(
            "点歌",
            intent.prompt(req["mood"]),
            umo=event.unified_msg_origin,
            provider_id=event.get_extra("selected_provider") or "",
            user=str(event.get_sender_id() or ""),
        )
        return intent.parse_suggestion(raw)

    async def _prepare(self, query, req, cfg, mode, ready=None):
        length = min(cfg["clip_seconds"], cfg["max_seconds"]) if req["length"] < 0 else req["length"]
        reason = ""
        for source in cfg["sources"]:
            if cfg is not self.config or self.suite._stopping or ready and not ready():
                raise ValueError("设置有变，此次点歌已取消。")
            if not source["enabled"] or (mode != "card" and source["kind"] == "itunes"):
                continue
            try:
                hits = intent.rank(query, await sources.search(source, query, self.library))
            except (ValueError, OSError, TimeoutError):
                reason = reason or "音源搜索失败，请检查音源配置。"
                continue
            for track in hits[:3]:
                if ready and not ready():
                    raise ValueError("主动分享已取消。")
                if mode == "card":
                    if delivery._share(track) or (
                        track["platform"] in ("netease", "qq")
                        and re.fullmatch("[1-9][0-9]{0,19}", track["id"])
                    ):
                        return track, b""
                    reason = "这首歌没有公开的音乐卡片，请改用语音或文件。"
                    continue
                if req["chorus"] and "chorus" not in track:
                    reason = "音源没有标注副歌起点，请指定时间，例如 01:10-01:40。"
                    continue
                try:
                    raw = await sources.download(source, track, self.library)
                except (ValueError, OSError, TimeoutError):
                    reason = "未取得可播放的完整音频，可尝试点歌卡片。"
                    continue
                try:
                    audio, _, _ = await self.cache.render(
                        raw,
                        mode=mode,
                        start=track["chorus"] if req["chorus"] else req["start"],
                        length=length,
                        **{k: cfg[k] for k in ("max_seconds", "normalize", "cache_mb", "cache_days")},
                    )
                    return track, audio
                except ValueError as exc:
                    reason = str(exc)
                finally:
                    del raw
        raise ValueError(reason or "已启用的音源里没找到可用版本，试试指定歌手和歌名。")

    async def run(self, event, req):
        # 在自己的子任务里跑：停用时只取消点歌自己的任务，不取消宿主正在处理消息的任务。
        child = asyncio.create_task(self._run(event, req))
        host = asyncio.current_task()
        try:
            answer = await child
            return "" if recall.gone(self.suite.brain, event) else answer
        except asyncio.CancelledError:
            if child.cancelled() and not (host and host.cancelling()):
                return "点歌已中止。"
            raise

    async def _run(self, event, req, *, allowed=None, choice=None):
        uid, gid = str(event.get_sender_id()), str(event.get_group_id() or "")
        key = (gid, uid)
        auto = allowed is not None
        skipped = "skipped" if auto else ""
        cfg, revision = self.config, self.revision

        def ready():
            if self.config is not cfg or not self.allowed(event) or recall.gone(self.suite.brain, event):
                return False
            if auto:
                return (self.revision == revision and allowed() is True and self.suite._accept_connection(event)
                        and str(event.get_group_id() or "") == gid and str(event.get_sender_id()) == uid)
            return True

        async def before_send():
            db = self.suite.brain.db
            social = getattr(self.suite, "social250", None)
            if social:
                return ready() and not await social.refused(uid, gid) and ready()
            return ready() and not await db.run(db.reach_stop, uid) and ready()

        if auto:
            if not ready():
                return skipped
        elif self._repeated(event, gid, uid):
            return ""
        if not self.fun._play(event, "music"):
            return skipped
        if not is_onebot(event):
            return skipped if auto else "点歌发送需要 OneBot v11 连接。"
        if uid in self.active or len(self.active) >= 3:
            return skipped if auto else "还有歌曲在处理中，稍后再试。"
        task = asyncio.current_task()
        self.active.add(uid)
        self.tasks.add(task)
        title, result, record, song = "未匹配", "处理失败", False, ""
        mode = req["mode"] or ("voice" if req["length"] and cfg["mode"] == "card" else cfg["mode"])
        try:
            query = await self._preflight(req, key, mode, cfg)
            if not ready() or auto and not query:
                return skipped
            await self._reserve(uid, cfg, ready)
            record = True
            async with asyncio.timeout(90):
                if not ready():
                    return skipped
                if not query:
                    query = await self._suggest(event, req)
                if not ready():
                    return skipped
                track, audio = await self._prepare(query, req, cfg, mode, ready if auto else None)
            title = delivery._caption(track)
            song = playlists.query(track)
            if auto:
                async with self.lock:
                    stamp = time.time()
                    if (not ready() or not song or playlists.shared(self.stats, gid, uid, song, stamp)
                            or intent._norm(song) in playlists.recent(self.stats, gid, uid, stamp)
                            or playlists.choose(self.stats, gid, uid, *choice) != query):
                        result = "取消投递"
                        return skipped
                    # 先记下已选歌曲。断线、重启或缺回执都不自动重复提交。
                    await self._store(cfg, playlists.mark(self.stats, gid, uid, (query, song), stamp))
            if not ready() or not self.suite._accept_connection(event):
                result = "取消投递"
                return skipped
            result = "送达待核对"
            try:
                args = {"owner": self.fun}
                if auto:
                    args["before_send"] = before_send
                    if mode == "card":
                        tone = self.suite.brain.c("context", "personality", "沿用原人设", gid=gid, uid=uid)
                        args["note"] = playlists.introduction(choice[0], tone)
                mode = await delivery.deliver(event, track, mode, audio, **args)
            except delivery.UnknownDelivery:
                raise
            except delivery.CancelledShare:
                result = "取消投递"
                return skipped
            except ValueError:
                result = "未发送"
                raise
            result = "已送达"
            if self.suite.chat_active:
                await self.suite.brain.note_sent(gid, "发了一首歌：" + title)
            self._remember(
                self.last, key, (time.monotonic(), (track["artist"] + " " + track["title"]).strip()), 512
            )
            return "sent" if auto else ""
        except delivery.UnknownDelivery as exc:
            return "unknown" if auto else str(exc)
        except ValueError as exc:
            return ("failed" if record else "skipped") if auto else str(exc)
        except TimeoutError:
            return "failed" if auto else "查找或处理歌曲超时，请稍后再试。"
        except Exception as exc:
            logger.warning("[白饭·点歌] 请求中断 %s", type(exc).__name__)
            if auto:
                return "unknown" if result == "送达待核对" else "failed"
            return "点歌中断，请先核对本会话的投递记录。"
        finally:
            try:
                if record:
                    await self._history(uid, gid, title, mode, result, query=song, auto=auto)
            except Exception as exc:
                logger.warning("[白饭·点歌] 未写入历史 %s", type(exc).__name__)
            finally:
                self.tasks.discard(task)
                self.active.discard(uid)
