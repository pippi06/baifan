"""有限等待的可选检索，以及仅包含编号和时刻的记忆轨迹。"""
import asyncio
import time

from astrbot.api import logger


class RecallWindow:
    """只扣除可选召回花费的时间。权限、名单、引文校验不在本窗口。"""

    def __init__(self, db, seconds=2.8):
        self.db = db
        self.left = seconds

    async def get(self, fn, *args, default=None, cap=None, **kwargs):
        if self.left <= 0:
            return default
        start = time.monotonic()
        try:
            async with asyncio.timeout(min(cap or self.left, self.left)):
                return await fn(*args, **kwargs)
        except TimeoutError:
            logger.info("[白饭] 本轮可选检索超时，已跳过 %s", fn.__name__)
            return default
        finally:
            self.left -= time.monotonic() - start

    async def rows(self, fn, *args, **kwargs):
        return await self.get(self.db.run, fn, *args, default=[], **kwargs)


def card_event(db, mid, ts, kind):
    db._exec("INSERT INTO bf_card_events(mid,ts,kind) VALUES(?,?,?)", (mid, ts, kind))
    # 只留最近 20 个动作，不保留内容副本。总次数独立存放。
    db._exec_count("DELETE FROM bf_card_events WHERE mid=? AND id<="
                   "(SELECT id FROM bf_card_events WHERE mid=? ORDER BY id DESC LIMIT 1 OFFSET 20)",
                   (mid, mid))


def observe(db, refs, ts):
    with db.transaction():
        for mid, kind in refs.items():
            if not db._one("SELECT 1 FROM memories WHERE id=? AND archived=0", (mid,)):
                continue
            db._exec("INSERT INTO bf_card_stats(mid,uses,last_ts) VALUES(?,1,?) "
                     "ON CONFLICT(mid) DO UPDATE SET uses=uses+1,last_ts=max(last_ts,excluded.last_ts)",
                     (mid, ts))
            card_event(db, mid, ts, kind)


async def record(db, event, attached):
    """同一消息同一编号多次组装只计一次。与 QQ 送达、模型实际采纳分开。"""
    try:
        tracked = event.get_extra("bf_card_observed") or set()
        refs = {r["id"]: kind for kind, rows in attached if kind in ("speaker", "group", "mentioned")
                for r in rows if r["id"] not in tracked}
        if refs:
            event.set_extra("bf_card_observed", tracked | refs.keys())
            async with asyncio.timeout(0.12):
                await db.run(observe, db, refs, time.time())
    except Exception as exc:
        error = type(exc).__name__
    else:
        return
    # 在异常上下文外记录，避免宿主日志适配器暂时持有请求堆栈。
    logger.info("[白饭] 本轮未等到记忆轨迹确认（%s），不影响回复。", error)
