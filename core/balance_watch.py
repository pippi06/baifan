"""仅为用户授权的低余额规则按需读取本账号的官方余额，不阻塞选路。"""

from dataclasses import dataclass
from hashlib import sha256
from time import monotonic

from ..panel import arena_balance
from .util import now_local


_TTL = 1800
_GRACE = 60


@dataclass
class _Entry:
    stamp: tuple
    expires: float
    rows: tuple | None = None  # None 表示正在查。空结果同样冷却，避免故障时逐消息重试。
    valid_until: float = 0  # 后台刷新时沿用原结果的截止时间。


class BalanceWatch:
    def __init__(self, brain):
        self.brain = brain
        self._entries = {}

    def clear(self):
        self._entries.clear()

    def _source(self, pid, slot):
        try:
            provider = self.brain.context.get_provider_by_id(pid)
            if provider is None:
                return None
            choice = arena_balance.choices(provider)
            # 轮换密钥可能属于不同账号。单个槽位的额度不能代表整条线路。
            if choice["slots"] != [slot]:
                return None
            key = dict(arena_balance._keys(provider))[slot]
            current = getattr(provider, "get_current_key", None)
            if current and current() != key:
                return None
        except Exception:
            # 提供商卸载或暂时读不到密钥时不能影响主对话。
            return None
        month = now_local(getattr(self.brain, "tz_hours", 8)).strftime("%Y-%m")
        stamp = month, choice["service"], slot, sha256(key.encode()).digest()
        return provider, stamp, choice["kind"]

    def manual_result(self, pid, slot, provider, rows):
        """手动查询成功后替换整条记录，迟到的后台结果不会覆盖它。"""
        source = self._source(pid, slot)
        if source and source[0] is provider:
            self._entries[pid] = _Entry(source[1], monotonic() + _TTL, tuple(rows))

    def check(self, rule, *, simulate=False):
        """模拟不发请求。过期后首次真实选路发起刷新，最多沿用同一凭据旧结果一分钟。"""
        pid, slot = rule["provider"], rule["slot"]
        out = dict(status="unknown", amount=None, low=False, kind="")
        if getattr(self.brain, "closed", False):
            return out
        source = self._source(pid, slot)
        if not source:
            return dict(out, status="unsupported")
        _, stamp, out["kind"] = source
        entry = self._entries.get(pid)
        now = monotonic()
        if not entry or entry.stamp != stamp or now >= entry.expires:
            if simulate:
                return out
            previous = entry
            entry = self._entries[pid] = _Entry(stamp, now + _TTL)
            if (previous and previous.stamp == stamp and previous.rows and not previous.valid_until
                    and now < previous.expires + _GRACE):
                entry.rows = previous.rows
                entry.valid_until = previous.expires + _GRACE
            self.brain.spawn(self._refresh(pid, slot, entry))
        if entry.rows is None or (entry.valid_until and now >= entry.valid_until):
            return dict(out, status="pending")
        amounts = [r["amount"] for r in entry.rows if r["currency"] == rule["currency"]]
        if len(amounts) != 1 or amounts[0] is None:
            return out
        status = "refreshing" if entry.valid_until else "ok"
        return dict(out, status=status, amount=amounts[0], low=amounts[0] < rule["below"])

    async def _refresh(self, pid, slot, entry):
        if self._entries.get(pid) is not entry:
            return
        source = self._source(pid, slot)
        rows = ()
        if source and source[1] == entry.stamp:
            try:
                rows = tuple(await arena_balance.query(source[0], slot))
            except arena_balance.PanelError:
                # 失败只标为未知。异常可能含凭据，不进入账本。
                pass
        # 清空或换线路后旧 entry 已脱离字典，迟到的结果不会写回。
        entry.rows = rows
        entry.valid_until = 0
