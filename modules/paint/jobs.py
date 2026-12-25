"""QQ 接单、占额、任务跟踪。只有生成、投递的子任务归画图模块管理。"""
import asyncio
import time
from contextlib import contextmanager
from functools import wraps

from .core import ark


def _tracked(fn):
    """只管理本模块正在付费请求或投递的子任务，不取消宿主的事件循环。"""
    @wraps(fn)
    async def run(self, *args, **kwargs):
        if self._closed:
            raise ark.ArkError("paused", "画图模块正在关闭")
        task = asyncio.create_task(fn(self, *args, **kwargs))
        self._inflight.add(task)
        work = self._work.get(self._identity(args[0])[0]) if fn.__name__ == "paint" and args else None
        if work is not None:
            work["task"] = task
        try:
            return await task
        except asyncio.CancelledError:
            host = asyncio.current_task()
            if host and host.cancelling():
                raise  # 宿主取消，照旧往外传
            if work is not None and work["halt"] and task.done():
                raise ark.ArkError("cancelled", work["halt"]) from None
            if not self._closed or not task.cancelled():
                raise
            # 是插件重载把它停了，等着的这条消息还在：给个交代，别没下文
            if fn.__name__ != "paint":
                return None
            raise ark.ArkError("paused", "我这边刚断了一下，这张没画完，要的话再说一声") from None
        finally:
            self._inflight.discard(task)
            if work is not None:
                work["task"], work["drawn"] = None, task.done() and not task.cancelled() and task.exception() is None
    return run


class PaintOrders:
    def _target_snapshot(self):
        """指定线路的短期指纹。从排队到最后一次兼容重试，不跨账号提交素材。"""
        from .provider import credentials, digest
        engine = self.studio.engine
        return digest([self.studio._defaults(), credentials(self, engine)])

    def _roll_day(self) -> None:
        today = self.now().strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state.update({"day": today, "users": {}, "total": 0, "generated": 0})

    def quota_left(self, uid: str, gid: str = "") -> tuple[int, int]:
        """个人（含当前群）、今日全局剩余张数。预约与面板共用一把锁。"""
        with self._quota_lock:
            self._roll_day()
            return self.studio.book.qq_left(uid, gid)

    def check(self, event) -> str:
        """能不能画。能画返回空字符串，不能画返回原因。"""
        uid, gid = self._identity(event)
        if not self._allowed(event):
            return "当前会话暂时不能使用画图，请检查连接和名单。"
        if not self.studio._configured():
            return ("还没配好画图，还差" + "、".join(self.studio.missing() or ["服务地址、模型和密钥"])
                    + "。管理员到控制台「模型 → 更多 → 画图模型与接口」填好，保存后重载白饭。")
        if uid in self.busy:
            return "上一张还没画完，等它出来再说。"
        if self.studio.book.paused_count(uid):
            return "你的画图请求连续失败，今天已暂停。请联系管理员核对画廊，或明天再试。"
        if self.is_admin(event):
            # 管理员只豁免旧的每人/全体张数。工作室和会话硬上限仍适用。
            return self.studio.book.scope_reason(uid, gid)
        mine, total = self.quota_left(uid, gid)
        if total <= 0:
            return "今天大家的额度画完了，明天再来。"
        if mine <= 0:
            if gid and self.quota_left(uid)[0] > 0:
                return "今天这个群的画图额度已经画完了，明天再来。"
            return "你今天的画图额度已经画完了，明天再来。"
        return ""

    def _message_key(self, event):
        # 只认可靠的协议消息号。用户自己重发相同文字仍可发起新任务。
        number = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "").strip()
        if number.lower() in ("", "-1", "0", "none", "null") or len(number) > 128:
            return None
        return (event.unified_msg_origin, str(event.get_self_id()), *self._identity(event), number)

    def _mark_submitted(self, event):
        """一旦提交付费请求就去重，即使中途被宿主取消也保留。"""
        work = self._work.get(self._identity(event)[0])
        if work is not None:
            work["sent"] = True
        key = self._message_key(event)
        if key:
            self._recent_orders[key] = time.monotonic()
            self._recent_orders.move_to_end(key)
            while len(self._recent_orders) > 1024:
                self._recent_orders.popitem(last=False)

    @contextmanager
    def _reserve(self, event):
        """检查和占位同步完成。提示、取图、生成和投递都在锁外，取消或关闭生成器也释放。"""
        uid = str(event.get_sender_id() or "")
        with self._quota_lock:
            self._roll_day()
            reason = self.check(event)
            key = self._message_key(event)
            while self._recent_orders and next(iter(self._recent_orders.values())) < time.monotonic()-900:
                self._recent_orders.popitem(last=False)
            if not reason and key and key in self._recent_orders:
                reason = "这条消息的画图请求已处理，请先查看聊天记录，不会重复生成。"
            if not reason:
                target = self._target_snapshot()
                self.busy.add(uid)
                self._reserved[uid] = self.state["day"]
                self._ordered[uid] = (event, self._identity(event), target)
                self._work[uid] = dict(task=None, sent=False, drawn=False, halt="")
                self._group_holds[uid] = self._identity(event)[1]
                if self.is_admin(event):
                    self._admin_holds.add(uid)
        try:
            yield reason
        finally:
            if not reason:
                with self._quota_lock:
                    for rid, author in tuple(self._pending_delivery.items()):
                        if author == uid:
                            self._pending_delivery.pop(rid, None)
                    self._group_holds.pop(uid, None)
                    self._admin_holds.discard(uid)
                    self._ordered.pop(uid, None)
                    self._work.pop(uid, None)
                    self._reserved.pop(uid, None)
                    self.busy.discard(uid)

    async def cancel_order(self, uid: str, why: str) -> str:
        """停下这个人正在画的那张，返回给下令的人看的话。还没请求接口的由账本退掉预留。"""
        work = self._work.get(uid)
        if work is None:
            return "现在没有正在画的图。"
        if work["halt"]:
            return "已经在取消了。"
        task = work["task"]
        if work["drawn"] or task is not None and task.done():
            return "图已经画好，正在发，取消不了了。"
        work["halt"], sent = why, work["sent"]
        if task is not None:
            task.cancel()
            # 等账本结清、名额放出来再回话，他接着就能画下一张。
            for _ in range(60):
                if self._work.get(uid) is not work:
                    break
                await asyncio.sleep(0.05)
        if sent:
            return "不画了。不过已经交给画图接口，可能照样扣费，也算当天的一张。"
        return "取消了，还没交给画图接口，不花钱。"

    def _generated(self) -> None:
        """接口已经返回图片。即使后面下载、投递失败，仍记一笔。"""
        with self._quota_lock:
            self._roll_day()
            self.state["generated"] += 1
        self._save_state()

    def _count(self, uid: str) -> None:
        with self._quota_lock:
            self._roll_day()
            day = self._reserved.pop(uid, self.state["day"])
            if day != self.state["day"]:
                return  # 昨天预留的已随昨天额度过期，不扣今天的
            self.state["users"][uid] = int(self.state["users"].get(uid, 0)) + 1
            self.state["total"] = int(self.state["total"]) + 1
        self._save_state()

    def _require_order(self, event) -> None:
        uid, gid = self._identity(event)
        work = self._work.get(uid)
        if work is not None and work["halt"]:
            raise ark.ArkError("cancelled", work["halt"])
        order = self._ordered.get(uid)
        if self._withdrawn(event):
            raise ark.ArkError("paused", "对方撤回了消息")
        if (not self._allowed(event) or not order or order[0] is not event
                or order[1] != (uid, gid) or uid not in self._reserved):
            raise ark.ArkError("paused", "本次画图授权已失效，请核对会话和名单")
        if order[2] != self._target_snapshot():
            raise ark.ArkError("paused", "画图模型、账号或参数已变动，已停止请求，请重新确认")
        with self._quota_lock:
            self._roll_day()
            if self._reserved[uid] != self.state["day"]:
                raise ark.ArkError("paused", "画图预约已跨日，请重新确认")
