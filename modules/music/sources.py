"""点歌音源。搜索请求、音频下载分开建连，凭据只发给管理员指定的固定接口。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

import aiohttp
from yarl import URL

from ..media import _PublicConnector, _local, _url


MAX_AUDIO = 32 * 1024 * 1024
MAX_JSON = 1024 * 1024
EXTS = {".mp3", ".wav", ".ogg", ".opus", ".flac", ".m4a", ".aac"}


def _page(raw) -> str:
    try:
        u = _url(raw, page=True)
        if len(raw) > 700 or any(
            k.lower() not in {"id", "i", "songid", "songmid", "mid", "hash", "album_id", "albumid", "v", "uo"}
            for k in u.query
        ):
            return ""
        return str(u)
    except (TypeError, ValueError, UnicodeError):
        return ""


async def _get(u: URL, *, token="", media=False, local=False) -> bytes:
    cap = MAX_AUDIO if media else MAX_JSON
    headers = {"Accept-Encoding": "identity", "User-Agent": "BaifanMusic/2.5"}
    if token and not media:
        if not re.fullmatch(r"[!-~]{1,2048}", token):
            raise ValueError("请检查音源令牌格式")
        headers["Authorization"] = "Bearer " + token
    # 固定的内网接口只允许一跳，不接受其指示去访问其他内网地址。
    conn = aiohttp.TCPConnector() if local and not media else _PublicConnector()
    timeout = aiohttp.ClientTimeout(total=18 if media else 7, connect=4, sock_read=8)
    async with aiohttp.ClientSession(
        connector=conn,
        timeout=timeout,
        headers=headers,
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
    ) as client:
        for _ in range(3):
            async with client.get(u, allow_redirects=False) as r:
                if media and r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    new = _url(str(u.join(URL(r.headers["Location"]))))
                    if u.scheme == "https" and new.scheme != "https":
                        raise ValueError("媒体地址不允许降级")
                    u = new
                    continue
                if r.status != 200:
                    raise ValueError(f"音源返回 HTTP {r.status}")
                if r.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("接口未按要求返回未压缩内容")
                if media and (r.content_type.startswith("text/") or "json" in r.content_type):
                    raise ValueError("没有可用的音频文件")
                if (r.content_length or 0) > cap:
                    raise ValueError("音源响应过大")
                data = bytearray()
                async for chunk in r.content.iter_chunked(64 * 1024):
                    if len(data) + len(chunk) > cap:
                        raise ValueError("音源响应过大")
                    data.extend(chunk)
                if not data:
                    raise ValueError("音源返回空内容")
                return bytes(data)
    raise ValueError("媒体跳转次数过多")


async def _api(endpoint, params, token=""):
    u = _url(endpoint, admin=True)
    body = await _get(u.with_query(params), token=token, local=_local(u.raw_host))
    try:
        obj = json.loads(body)
    except (ValueError, RecursionError):
        raise ValueError("音源没有返回有效 JSON") from None
    if isinstance(obj, dict) and str(obj.get("code", 200)) not in ("0", "200"):
        raise ValueError("音源接口拒绝了请求")
    return obj


def _text(s, size=96):
    if not isinstance(s, (str, int)):
        return ""
    return " ".join("".join(c for c in str(s) if unicodedata.category(c)[0] != "C").split())[:size].strip()


def _hash(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:24]


def _track(title, artist="", *, platform="", tid="", page="", audio="", chorus=None, version=""):
    row = dict(
        title=_text(title),
        artist=_text(artist),
        platform=_text(platform, 24).lower(),
        id=_text(tid, 96),
        url=_page(page),
        audio=audio,
        version=_hash(version or audio or tid),
    )
    if isinstance(chorus, (int, float)) and not isinstance(chorus, bool) and 0 <= chorus < 86400:
        row["chorus"] = float(chorus)
    return row


def _key(s):
    return "".join(c for c in unicodedata.normalize("NFKC", s).lower() if c.isalnum())


def _local_track(p: Path, st):
    name = p.stem
    pos = re.search(r"\[副歌(\d{1,5})\]$", name)
    if pos:
        name = name[: pos.start()]
    artist, _, title = name.rpartition(" - ")
    return _track(
        title,
        artist,
        tid=_hash(p.name),
        platform="local",
        audio=p.name,
        chorus=int(pos[1]) if pos else None,
        version=(p.name, st.st_mtime_ns, st.st_size, st.st_ino),
    )


def _files(library: Path, query: str):
    if library.is_symlink():
        raise ValueError("请使用真实的曲库目录")
    if _key(query) in ("白饭试音", "白饭白饭试音"):
        return [_track("白饭试音", "白饭", platform="local", tid="chime", audio=":chime:", chorus=4)]
    if not library.is_dir():
        return []
    words = [_key(s) for s in query.split() if _key(s)]
    joined = _key(query)
    hits = []
    if not joined:
        return []
    with os.scandir(library) as entries:
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
                continue
            path = Path(entry.name)
            if path.suffix.lower() not in EXTS:
                continue
            key = _key(path.stem)
            if not all(w in key for w in words) and joined not in key and key != joined:
                continue
            try:
                # Windows 的 DirEntry.stat 可能返回 0 链接数，重新查询真实文件元数据。
                st = os.stat(entry.path, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= MAX_AUDIO:
                row = _local_track(path, st)
                score = _key(row["title"]) == joined or _key(row["artist"] + row["title"]) == joined
                hits.append((not score, len(key), path.name, row))
    return [x[-1] for x in sorted(hits)[:30]]


def _read_local(track, library):
    if track.get("audio") == ":chime:" and track.get("id") == "chime":
        from .chime import render

        return render()
    name = track.get("audio")
    if (
        not isinstance(name, str)
        or not name
        or Path(name).name != name
        or name.startswith(".")
        or "\\" in name
        or Path(name).suffix.lower() not in EXTS
        or library.is_symlink()
    ):
        raise ValueError("曲库条目无效")
    path = library / name
    if path.is_symlink() or not path.is_file() or path.resolve().parent != library.resolve():
        raise ValueError("曲库文件不可用")
    fd = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= MAX_AUDIO:
            raise ValueError("曲库文件无效或过大")
        if _local_track(path, st)["version"] != track.get("version"):
            raise ValueError("曲库文件已变动，请重新点歌")
        buf = f.read(MAX_AUDIO + 1)
        if not 0 < len(buf) <= MAX_AUDIO:
            raise ValueError("曲库文件无效或过大")
        return buf


def _rows(data):
    if isinstance(data, dict):
        data = data.get("results", data.get("data", data.get("songs")))
        if isinstance(data, dict):
            data = data.get("songs", data.get("results"))
    if not isinstance(data, list):
        raise ValueError("找不到音源结果列表")
    return [x for x in data[:30] if isinstance(x, dict)]


def _media(value):
    try:
        _url(value)
        return value
    except (TypeError, ValueError, UnicodeError):
        return ""


def _custom_rows(data):
    # 支持管理员搜索服务的 QQ 风格 data.song.list 与酷狗风格 data.lists 包装。
    # 不用接口响应指定新的搜索服务、回源地址或账户凭据。
    body = data.get("data", data) if isinstance(data, dict) else data
    if isinstance(body, dict):
        if isinstance(body.get("song"), dict) and isinstance(body["song"].get("list"), list):
            return _rows(body["song"]["list"]), "qq"
        if isinstance(body.get("lists"), list):
            return _rows(body["lists"]), "kugou"
        if isinstance(body.get("list"), list):
            return _rows(body["list"]), "custom"
    return _rows(data), "custom"


def _custom(item, platform="custom"):
    audio = item.get("audio") or item.get("audio_url")
    if any(item.get(k) for k in ("preview", "trial", "isTrial", "freeTrialInfo")):
        audio = ""
    artist = item.get("artist") or item.get("singer") or item.get("SingerName") or item.get("artists")
    if isinstance(artist, list):
        artist = " / ".join(_text(x.get("name") if isinstance(x, dict) else x) for x in artist[:12])
    song = _track(
        item.get("title") or item.get("name") or item.get("songname") or item.get("SongName"),
        artist,
        tid=item.get("id") or item.get("songid") or item.get("Audioid"),
        platform=item.get("platform") or platform,
        page=item.get("url") or item.get("share_url"),
        audio=_media(audio),
        chorus=item.get("chorus"),
        version=item.get("version"),
    )
    if len(song["id"]) > 24 or not re.fullmatch("[A-Za-z0-9_-]*", song["id"]):
        song["id"] = ""
    return song


async def _search(source, query, library):
    kind = source.get("kind")
    token = source.get("token", "")
    endpoint = source.get("endpoint", "")
    if kind == "local":
        return await asyncio.to_thread(_files, library, query)
    if kind == "custom":
        rows = await _api(endpoint, {"q": query, "limit": 12}, token)
        items, platform = _custom_rows(rows)
        return [_custom(x, platform) for x in items]
    if kind == "netease":
        data = await _api(
            endpoint.rstrip("/") + "/search", {"keywords": query, "type": 1, "limit": 12}, token
        )
        result = []
        for x in _rows(data.get("result", {})):
            tid = str(x.get("id"))
            if not re.fullmatch("[1-9][0-9]{0,18}", tid):
                continue
            artists = x.get("artists") or x.get("ar") or []
            names = " / ".join(_text(a.get("name")) for a in artists if isinstance(a, dict))
            result.append(
                _track(
                    x.get("name"),
                    names,
                    tid=tid,
                    platform=kind,
                    audio="netease:" + tid,
                    page="https://music.163.com/song?id=" + tid,
                )
            )
        return result
    if kind == "itunes":
        data = await _api(
            "https://itunes.apple.com/search",
            {"term": query, "entity": "song", "media": "music", "country": "US", "limit": 12},
        )
        # 仅用作品信息与公开页面。试听音频不可缓存、下载或转成语音。
        return [
            _track(
                x.get("trackName"),
                x.get("artistName"),
                tid=x.get("trackId"),
                platform=kind,
                page=x.get("trackViewUrl"),
            )
            for x in _rows(data)
            if x.get("kind") == "song"
        ]
    if kind == "openverse":
        data = await _api(
            "https://api.openverse.org/v1/audio/",
            {"q": query, "license": "cc0,pdm", "category": "music", "page_size": 12},
        )
        return [
            _track(
                x.get("title"),
                x.get("creator"),
                tid=x.get("id"),
                platform=kind,
                page=x.get("foreign_landing_url"),
                audio=_media(x.get("url")),
            )
            for x in _rows(data)
            if x.get("license") in ("cc0", "pdm") and x.get("category") == "music" and not x.get("mature")
        ]
    raise ValueError("音源类型不支持")


async def search(source: dict, query: str, library: Path) -> list[dict]:
    """只查询单一音源。调用方排序、按配置切换音源并决定是否发送。"""
    query = _text(query, 120)
    if not query:
        return []
    try:
        rows = await _search(source, query, Path(library))
        return [
            r
            for r in rows
            if r["title"]
            and (r["audio"] or r["url"] or (r["platform"] in ("netease", "qq") and r["id"].isdigit()))
        ]
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, UnicodeError, TypeError, AttributeError):
        raise ValueError("音源搜索失败，请检查连接和接口格式") from None


async def download(source: dict, track: dict, library: Path) -> bytes:
    """不接收由消息直接构成的曲目对象。仅下载上一步检索到的音频。"""
    kind = source.get("kind")
    try:
        if kind == "local":
            return await asyncio.to_thread(_read_local, track, Path(library))
        if kind == "netease":
            tid = track["id"]
            if not re.fullmatch(r"[1-9][0-9]{0,18}", tid) or track.get("audio") != "netease:" + tid:
                raise ValueError("歌曲编号无效")
            data = await _api(
                source["endpoint"].rstrip("/") + "/song/url/v1",
                {"id": tid, "level": "standard"},
                source.get("token", ""),
            )
            items = _rows(data)
            if not items or items[0].get("freeTrialInfo") or str(items[0].get("id")) != tid:
                raise ValueError("没有可用的完整音源")
            audio = items[0].get("url")
        elif kind in ("custom", "openverse"):
            audio = track.get("audio")
        else:
            audio = ""
        if not _media(audio):
            raise ValueError("没有可用的音频直链")
        return await asyncio.wait_for(_get(_url(audio), media=True), timeout=25)
    except (
        aiohttp.ClientError,
        OSError,
        asyncio.TimeoutError,
        UnicodeError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        raise ValueError("音频下载失败，请换一个音源") from None
