"""和 QQ 空间打交道：拿登录凭证、发说说、删说说。

QQ 空间没有正式的机器人接口，这里走的是网页版空间自己用的内部接口：
  1. 让 OneBot 交出空间的 Cookie（get_cookies）
  2. 用 Cookie 里的 p_skey 算出一个校验值 g_tk
  3. 带着 Cookie 和 g_tk 去调网页接口
腾讯随时可能改这些接口，所以每一步都把错误说清楚，方便排查。
"""

from __future__ import annotations

import json
import re
import time

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BASE = "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin"
PUBLISH_URL = f"{BASE}/emotion_cgi_publish_v6"
DELETE_URL = f"{BASE}/emotion_cgi_delete_v6"

# 谁能看：空间接口里的 ugc_right 取值
RIGHTS = {"所有人": 1, "好友": 4, "仅自己": 64}


def calc_gtk(skey: str) -> int:
    """空间接口要的校验值，由 p_skey 算出来。"""
    h = 5381
    for ch in skey:
        h += (h << 5) + ord(ch)
    return h & 0x7FFFFFFF


def parse_cookies(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in str(raw or "").split(";"):
        if "=" in part:
            k, _, v = part.strip().partition("=")
            if k:
                out[k.strip()] = v.strip()
    return out


def parse_response(text: str) -> dict:
    """接口有时返回纯 JSON，有时包在一段网页脚本里，尽量把里面的 JSON 抠出来。"""
    text = str(text or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


class QzoneError(Exception):
    pass


class Unconfirmed(QzoneError):
    """请求已经交出，但空间未给出能证明成功或明确拒绝的回执。"""


def post_id(value) -> str:
    """兼容数字和字符串编号，空白、0、容器和布尔值都不能拿来删帖。"""
    if type(value) not in (int, str):
        return ""
    tid = str(value).strip()
    return "" if tid in ("", "0", "null", "None") else tid


class Qzone:
    def __init__(self, call_action, *, can_publish=None) -> None:
        """call_action(action, **params) 是调用 OneBot 接口的异步函数。"""
        self.call_action = call_action
        self.can_publish = can_publish
        self._login: tuple[float, str, str, int] | None = None  # (时间, QQ号, cookie, g_tk)

    async def login(self, force: bool = False) -> tuple[str, str, int]:
        """拿到 (机器人QQ号, Cookie, g_tk)。凭证缓存 10 分钟。"""
        if not force and self._login and time.time() - self._login[0] < 600:
            return self._login[1], self._login[2], self._login[3]
        self._login = None
        try:
            info = await self.call_action("get_login_info")
            uin = str((info or {}).get("user_id", "") or "")
        except Exception as e:
            raise QzoneError("获取 OneBot 账号信息失败。") from e
        if not uin:
            raise QzoneError("OneBot 没有返回机器人的 QQ 号。")
        try:
            res = await self.call_action("get_cookies", domain="user.qzone.qq.com")
        except Exception as e:
            raise QzoneError("没拿到 QQ 空间的登录凭证。请确认 QQ 这头（NapCat 等）在线，并且支持获取空间 Cookie，稍后再试。") from e
        raw = str((res or {}).get("cookies", "") or "")
        cookies = parse_cookies(raw)
        for field in ("uin", "p_uin"):
            account = cookies.get(field, "").lstrip("oO0")
            if account and account != uin:
                raise QzoneError("空间登录账号与当前连接不一致，操作已取消。")
        skey = cookies.get("p_skey") or cookies.get("skey") or ""
        if not skey:
            raise QzoneError("OneBot 给的凭证里没有 p_skey，这个号可能没开通空间或登录态不完整。")
        raw = "; ".join(f"{key}={cookies[key]}" for key in ("uin", "p_uin", "skey", "p_skey") if cookies.get(key))
        if any(ord(ch) < 32 or ord(ch) > 126 for ch in raw) or len(raw) > 8192:
            raise QzoneError("空间登录凭证格式异常。")
        self._login = (time.time(), uin, raw, calc_gtk(skey))
        return uin, raw, self._login[3]

    async def _post(self, url: str, data: dict, cookie: str, uin: str) -> str:
        import aiohttp

        headers = {
            "User-Agent": UA,
            "Cookie": cookie,
            "Origin": "https://user.qzone.qq.com",
            "Referer": f"https://user.qzone.qq.com/{uin}",
        }
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False, cookie_jar=aiohttp.DummyCookieJar()) as session:
            async with session.post(url, data=data, headers=headers, allow_redirects=False) as resp:
                body = bytearray()
                async for chunk in resp.content.iter_chunked(16384):
                    if len(body) + len(chunk) > 256 * 1024:
                        raise QzoneError("空间回执过大，未处理。")
                    body.extend(chunk)
                text = body.decode("utf-8", errors="replace")
                if resp.status != 200:
                    raise QzoneError(f"空间接口返回了 HTTP {resp.status}")
                return text

    async def _call(self, url: str, data: dict) -> dict:
        """调一次空间接口；提示没登录就刷新凭证再试一次。"""
        result: dict = {}
        for attempt in range(2):
            uin, cookie, gtk = await self.login(force=attempt > 0)
            # 登录、刷新期间都可能发生紧急暂停。未提交的发布明确拒绝，不误报为回执未知。
            if url == PUBLISH_URL and self.can_publish is not None:
                try:
                    allowed = self.can_publish()
                except Exception:
                    raise QzoneError("无法核对空间发布权限，本次未提交。") from None
                if allowed is not True:
                    raise QzoneError("空间发布已暂停，本次未提交。")
            payload = {
                **data, "hostuin": uin, "qzreferrer": f"https://user.qzone.qq.com/{uin}",
            }  # fmt: skip
            try:
                text = await self._post(f"{url}?g_tk={gtk}", payload, cookie, uin)
            except Exception as e:
                if url == PUBLISH_URL:
                    raise Unconfirmed("发布结果未确认，请去空间手动核对。") from e
                if isinstance(e, QzoneError):
                    raise
                raise QzoneError("空间接口连接失败，请稍后核对。") from e
            result = parse_response(text)
            if not result:
                if url == PUBLISH_URL:
                    raise Unconfirmed("发布结果未确认，请去空间手动核对。")
                raise QzoneError("空间接口返回格式异常。")
            code = result.get("code", result.get("ret"))
            if code in (-3000, -3001, -10001) and attempt == 0:
                continue  # 登录态过期，换一份凭证重试
            break
        return result

    @staticmethod
    def _check(result: dict, what: str) -> None:
        code = result.get("code", result.get("ret"))
        if type(code) not in (int, str) or not str(code).strip():
            raise Unconfirmed(f"{what}结果未确认，请去空间手动核对。")
        if code not in (0, "0"):
            # 错误正文可能包含凭据或回显的请求。只显示可核实的数字错误码。
            safe = str(code).strip()
            if len(safe) > 10 or not safe.removeprefix("-").isascii() or not safe.removeprefix("-").isdigit():
                safe = "未知"
            reason = "发表太频繁，请稍后重试。" if safe == "-10031" else "请在空间核对。"
            raise QzoneError(f"{what}被空间拒绝了（代码 {safe}）：{reason}")

    def supports_visibility(self, right: int) -> bool:
        """内置文字接口可明确请求的范围。其他适配器须主动声明同等能力。"""
        return type(right) is int and right in RIGHTS.values()

    async def publish(self, text: str, right: int = 1) -> str:
        """发一条纯文字说说，返回这条说说的 ID。失败抛 QzoneError。"""
        result = await self._call(
            PUBLISH_URL,
            {
                "syn_tweet_verson": 1,
                "paramstr": 1,
                "pic_template": "",
                "richtype": "",
                "richval": "",
                "who": 1,
                "con": text,
                "feedversion": 1,
                "ver": 1,
                "ugc_right": right,
                "to_sign": 0,
                "code_version": 1,
                "format": "json",
            },
        )
        tid = post_id(result.get("tid")) or post_id(result.get("t1_tid"))
        # 仅带编号的成功回执也可认。显式失败码优先，不用编号抵消拒绝。
        if not tid or "code" in result or "ret" in result:
            self._check(result, "发说说")
        return tid

    async def delete(self, tid: str) -> None:
        """删掉自己的一条说说。"""
        result = await self._call(
            DELETE_URL,
            {"tid": tid, "t1_source": 1, "code_version": 1, "format": "json"},
        )
        self._check(result, "删说说")
