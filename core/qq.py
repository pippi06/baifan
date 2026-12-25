"""QQ 扩展动作。传输、回执和能力记录由 PlatformAdapter 管理。"""

from __future__ import annotations

from .platform_adapter import ActionError, PlatformAdapter

DEFAULT_REACTIONS = "赞,76\n笑哭,182\n吃瓜,271\n斜眼笑,178\n捂脸,264\n爱心,66\n疑问,32\n汪汪,277\n鼓掌,99\n大哭,9"

DEFAULT_STATUSES = (
    "在线,10,0\n睡觉中,10,1016\n熬夜中,10,1032\n摸鱼中,10,1300\nemo中,10,1401\n"
    "听歌中,10,1028\n学习中,10,1018\ntimi中,10,1027\n无聊中,10,1060\n请勿打扰,70,0\n忙碌,50,0"
)


def parse_table(text: str, columns: int) -> dict[str, tuple[int, ...]]:
    """解析"名称,数字[,数字]"这样的多行配置。写错的行跳过。"""
    table: dict[str, tuple[int, ...]] = {}
    for line in str(text or "").replace("，", ",").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < columns + 1 or not parts[0]:
            continue
        try:
            table[parts[0]] = tuple(int(p) for p in parts[1 : columns + 1])
        except ValueError:
            continue
    return table


class QQ(PlatformAdapter):
    async def react(self, message_id, emoji_id: int) -> bool:
        """给一条消息贴个小表情。"""
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            return False
        return await self.call(
            "set_msg_emoji_like", message_id=mid, emoji_id=str(emoji_id), set=True
        )

    async def poke(self, gid: str, uid: str) -> bool:
        """只在主动作明确不受支持时切换接口。超时或断线可能已执行，不能补戳。"""
        try:
            user_id = int(uid)
            group_id = int(gid) if gid else 0
        except (TypeError, ValueError):
            return False
        if user_id <= 0 or gid and group_id <= 0:
            return False
        params = {"user_id": user_id}
        if group_id:
            params["group_id"] = group_id
        try:
            await self.request("group_poke" if group_id else "friend_poke", **params)
            return True
        except ActionError as exc:
            if exc.code != "unsupported":
                return False
        return await self.call("send_poke", **params)

    async def set_status(self, status: int, ext_status: int) -> bool:
        return await self.call(
            "set_online_status", status=status, ext_status=ext_status, battery_status=100
        )

    async def set_signature(self, text: str) -> bool:
        return await self.call("set_self_longnick", longNick=text)
