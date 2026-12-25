"""低频巡检。只移除可重建的闲置缓存，不干预投递、在途轮次及未整理的记忆。"""
import asyncio
from itertools import islice

from .decision import LOOP_WINDOW

_WEEK = 7 * 86400


def _expire(d, cutoff):
    for key, stamp in tuple(d.items()):
        if stamp < cutoff:
            d.pop(key, None)


def _expire_runs(d, cutoff):
    # 戳一戳和机器人循环判断只用本时间窗口内的记录。
    for key, stamps in tuple(d.items()):
        if not stamps or max(stamps) < cutoff:
            d.pop(key, None)


async def _sweep_music(music):
    async with music.lock:
        cfg = music.config
        if not cfg["enabled"]:
            return
        task = asyncio.create_task(asyncio.to_thread(
            music.cache.maintain, cfg["cache_mb"], cfg["cache_days"]))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise


def trim(b, now, today):
    web = getattr(b, "web_cache", None)
    if web is not None:
        web.maintain()
    owner = getattr(getattr(b, "automation", None), "owner", None)
    music = getattr(getattr(owner, "modules", {}).get("fun"), "music", None)
    if music and music.config["enabled"] and not music.lock.locked():
        b.spawn(_sweep_music(music))
    _expire(b._style_used, now - _WEEK)
    for field, cap in (("names", 8192), ("with_bot", 8192), ("_style_used", 4096),
                       ("_last_spice", 2048), ("_gnames", 2048)):
        d = getattr(b, field, {})
        if len(d) > cap:
            for key in tuple(islice(d, len(d) - cap)):
                d.pop(key, None)
    for day in tuple(b._life_fails):
        if day < today:
            b._life_fails.pop(day, None)
    for gid, (stamp, _) in tuple(b._members.items()):
        if now - stamp > 600:
            b._members.pop(gid, None)
    for locks, owners in ((b._turns, b._turn_owner), (b._gates, b._gate_owner)):
        for key, lock in tuple(locks.items()):
            if key not in owners and not lock.locked() and not getattr(lock, "baifan_waiting", 0):
                locks.pop(key, None)

    _expire_runs(b._private_pokes, now - 60)
    # 群等待窗口的键是 (gid, uid)，轮次排队的键则是 (sid, uid)。
    held = {sid for sid, _ in b._twait} | set(b._turns) | set(b._summing) | set(b._auto_summaries)
    held.update("g:" + gid for gid, _ in b._gwait)
    held.update("g:" + gid for gid in b._gates)
    held.update("p:" + uid for uid in b._pwait)
    minds = getattr(b, "_decision_minds", {})
    for gid, mind in tuple(minds.items()):
        _expire(mind.bot_until, now)
        _expire_runs(mind.loop_hits, now - LOOP_WINDOW)
        air = b.airs.get(gid)
        for uid in tuple(mind.fast):
            if not mind.fast[uid] or not air or air.last_by_user.get(uid, 0) < now - 86400:
                mind.fast.pop(uid, None)
        if mind.inflight or mind.batch_since > now - 600:
            held.add("g:" + gid)
    for gid, air in tuple(b.airs.items()):
        _expire(air.last_by_user, now - 86400)
        _expire(air.recent_targets, now - 86400)
        _expire_runs(air.pokes, now - 60)
        if (max(air.last_bot_ts, air.last_human_ts, air.will_ts) < now - _WEEK
                and max(air.pending_until, air.muted_until) < now
                and not (air.waiting_question or air.pokes or air.last_by_user or air.recent_targets)
                and "g:" + gid not in held):
            b.airs.pop(gid, None)
    for gid, mind in tuple(minds.items()):
        if (gid not in b.airs and "g:" + gid not in held and not (mind.bot_until or mind.loop_hits)
                and max(mind.last_direct, mind.seen_bot_ts, mind.last_verdict[0]) < now - _WEEK):
            minds.pop(gid, None)
    for sid, s in tuple(b.sess.items()):
        if (s.last_msg_ts and s.last_msg_ts < now - _WEEK and s.pending == 0
                and not s.summarizing and s.outreach_pending is None
                and not s.private_prepare.locked() and sid not in held):
            # _load_umos 仅启动时执行一次。保留能够定位账号的会话，不能靠其他账号推测地址。
            s.forwards.clear()
            if not s.umo:
                b.sess.pop(sid, None)
