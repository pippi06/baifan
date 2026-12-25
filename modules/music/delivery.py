"""仅向当前 OneBot 会话递交。音频走内嵌数据，卡片不公开临时下载地址。"""

import base64
import re
from urllib.parse import parse_qsl, urlsplit

from ...core import myself
from ...core.platform_adapter import ActionError, event_adapter, is_onebot, target_matches


class CancelledShare(ValueError):
    """主动发送在最后一步取消，未递交或卡片被明确拒绝。"""


class UnknownDelivery(ValueError):
    """已经提交，但未取得可确认的回执。不可自动转发、重试或更换音源。"""


_UNKNOWN = "QQ 送达情况不明，请先核对原会话，我不会自动补发。"


def _target(event, owner):
    if not is_onebot(event):
        raise ValueError("音乐投递需要当前会话接入 OneBot v11。")
    try:
        gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
        umo = event.unified_msg_origin
        scope = getattr(owner, "connection_scope", None)
        ok = (
            target_matches(umo, gid=gid, uid="" if gid else uid)
            and umo.split(":", 1)[0] == event.get_platform_id()
            and re.fullmatch(r"[1-9][0-9]{0,23}", str(event.get_self_id() or ""))
            and (scope is None or scope.can_send(umo))
        )
    except (AttributeError, TypeError, RuntimeError):
        ok = False
    if not ok:
        raise ValueError("无法核对原 QQ 会话，已停止投递。")
    adapter = event_adapter(owner, event)
    if adapter.client is None:
        raise ValueError("QQ 连接已经变化，已停止投递。")
    return adapter, ({"group_id": int(gid)} if gid else {"user_id": int(uid)})


def _caption(track):
    text = " - ".join(str(track[k]) for k in ("title", "artist") if track.get(k))
    text = re.sub(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069/\\:*?"<>|\[\]]', " ", text)
    return " ".join(text.split())[:56].strip(" .") or "音乐"


def _share(track):
    # 只允许音源专门提供的公开页面，不以音频下载地址或用户给出的文本代替。
    url = track.get("url")
    if not isinstance(url, str) or len(url) > 1500 or re.search(r"[\s\\\[\]\x00-\x1f\x7f]", url):
        return None
    try:
        dest = urlsplit(url)
        host = dest.hostname or ""
        if (
            dest.scheme not in ("https", "http")
            or dest.username is not None
            or dest.port not in (None, 80, 443)
            or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host)
            or host.endswith((".localhost", ".local", ".internal", ".lan"))
            or any(
                re.search(r"token|key|sign|credential|auth|cookie|passw", k, re.I)
                for k, _ in parse_qsl(dest.query, keep_blank_values=True)
            )
        ):
            return None
    except ValueError:
        return None
    return {"type": "text", "data": {"text": "🎵 音乐链接 · " + _caption(track) + "\n" + url}}


def _file_confirmed(reply):
    if not isinstance(reply, dict):
        return False
    fid = reply.get("file_id")
    return (
        isinstance(fid, str)
        and fid.strip() not in ("", "0")
        or type(fid) is int
        and fid != 0
        or bool(re.fullmatch(r"-?[1-9][0-9]{0,23}", str(reply.get("message_id", ""))))
    )


async def deliver(event, track: dict, mode: str, data: bytes = b"", *, owner=None, before_send=None, note="") -> str:
    """QQ 语音、文件、原生卡片或明确标示的分享链接。套件调用请传入绑定连接的 owner。"""
    adapter, target = _target(event, owner)
    group = "group_id" in target
    action = "send_group_msg" if group else "send_private_msg"
    link = None
    if mode in ("voice", "file"):
        if not isinstance(data, bytes) or not data or len(data) > 24 * 1024 * 1024:
            raise ValueError("音频为空或过大，请改用短片段。")
        content = "base64://" + base64.b64encode(data).decode("ascii")
        if mode == "voice":
            params = {"message": [{"type": "record", "data": {"file": content}}]}
        else:
            action = "upload_group_file" if group else "upload_private_file"
            who = myself.main() and _caption(dict(title=myself.main())) + " - "
            params = {"file": content, "name": who + _caption(track) + ".mp3"}
    elif mode in ("card", "link"):
        platform = {"netease": "163", "qq": "qq"}.get(track.get("platform"))
        song_id = str(track.get("id") or "")
        link = _share(track)
        if link and note:
            link["data"]["text"] = note + "\n" + link["data"]["text"]
        if mode == "card" and platform and re.fullmatch(r"[1-9][0-9]{0,19}", song_id):
            params = {"message": [{"type": "music", "data": {"type": platform, "id": song_id}}]}
        elif link:
            mode, params = "link", {"message": [link]}
        else:
            raise ValueError("这首歌没有可用的音乐卡片或公开分享链接。")
    else:
        raise ValueError("不支持这种音乐发送方式。")

    generation = adapter.generation
    while True:
        if before_send is not None:
            if await before_send() is not True:
                raise CancelledShare("主动分享已取消。")
            current, current_target = _target(event, owner)
            if (adapter.generation != generation or current.client is not adapter.client
                    or target != current_target or not adapter.matches(event)):
                raise CancelledShare("QQ 连接已变化，已取消分享。")
        try:
            reply = await adapter.request(action, **target, **params, timeout=60)
        except ActionError as exc:
            # 唯一的降级路径：原生卡片被明确拒绝，且能重新核对账号和原会话。
            if mode == "card" and link and exc.code == "failed":
                current, current_target = _target(event, owner)
                if (
                    adapter.generation != generation
                    or current.client is not adapter.client
                    or target != current_target
                    or not adapter.matches(event)
                ):
                    raise ValueError("QQ 连接已变化，已取消链接分享。") from None
                mode, params = "link", {"message": [link]}
                continue
            if exc.code in ("unavailable", "unsupported", "paused", "failed"):
                raise ValueError("QQ 未接受这次音乐投递，请检查连接和发送权限。") from None
            raise UnknownDelivery(_UNKNOWN) from None
        if mode == "file" and not _file_confirmed(reply):
            raise UnknownDelivery(_UNKNOWN)
        return mode
