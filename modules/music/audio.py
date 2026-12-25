"""点歌转码。音频只从标准输入读取，不把用户文本、路径或网址交给 FFmpeg。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
import threading
import time


_MIB = 1024 * 1024
_LIMIT = 1800
# cache:pipe:0 让尾部才有索引的 M4A 也可以定位。禁用文件、网络和播放列表。
_INPUT = (
    "-v",
    "error",
    "-threads",
    "1",
    "-max_alloc",
    str(32 * _MIB),
    "-max_streams",
    "8",
    "-probesize",
    str(4 * _MIB),
    "-protocol_whitelist",
    "cache,pipe",
    "-format_whitelist",
    "wav,mp3,flac,aac,mov,ogg,matroska,webm",
    "-read_ahead_limit",
    "-1",
    "-i",
    "cache:pipe:0",
)
_ENTRY = re.compile(r"bf1-[0-9a-f]{64}\.bin")
_TEMP = re.compile(r"bf1-tmp-[a-z0-9_]{8}\.part")
_SWEEP_SECONDS = 120
_HEADER = struct.Struct(">d32s")  # 时长、校验和。无聊天或歌名信息。


def _number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("点歌时长或缓存参数超出范围。")
    return float(value)


async def _run(cmd, data, timeout):
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except (OSError, NotImplementedError):
        raise ValueError("无法启动 FFmpeg 或 ffprobe，请检查插件运行环境。") from None
    # 取消和超时都要回收子进程并排空管道，否则输出较大时 wait 可能阻塞。
    io = asyncio.create_task(proc.communicate(data))
    try:
        out, _ = await asyncio.wait_for(asyncio.shield(io), timeout)
    except asyncio.TimeoutError:
        raise ValueError("音频处理超时，请换一首或缩短片段。") from None
    except OSError:
        raise ValueError("读取音频失败。") from None
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await asyncio.gather(io, return_exceptions=True)
            await proc.wait()
    if proc.returncode or not out:
        if cmd[0] == "ffprobe":
            raise ValueError("未识别出可播放的音频。")
        raise ValueError("转码失败，请检查音源和 FFmpeg 的 MP3 编码支持。")
    return out


async def _probe(data):
    raw = await _run(
        (
            "ffprobe",
            "-select_streams",
            "a:0",
            "-show_entries",
            "format=duration:stream=channels,duration,sample_rate",
            "-of",
            "json",
            *_INPUT,
        ),
        data,
        10,
    )
    try:
        info = json.loads(raw)
        stream = info["streams"][0]
        duration = float(stream.get("duration") or info["format"]["duration"])
        if (
            1 <= int(stream["channels"]) <= 8
            and 8000 <= int(stream["sample_rate"]) <= 192000
            and 0.2 <= duration <= 7200
        ):
            return duration
    except (KeyError, ValueError, TypeError, IndexError):
        pass
    raise ValueError("音频时长、声道或采样率无效。")


async def _encode(data, voice, start, length, cap, normalize):
    total = await _probe(data)
    if total - start < 0.2:
        raise ValueError("片段起点已超出歌曲时长。")
    expected = min(total - start, length or total)
    # MP3 元数据可能包含编码延迟。整曲不能因超过上限而被静默缩短。
    if not length and expected > cap + 0.1:
        raise ValueError("这首歌超过发送时长上限，请指定片段或选择音乐卡片。")
    seconds = length or cap + 1
    rate, channels, kbps = (24000, "mono", 64) if voice else (48000, "stereo", 128)
    # 30 分钟文件用 128kbps 会超过 24 MiB 投递上限，按片长调整码率。
    if not voice and (expected + 1) * kbps * 125 > 24 * _MIB:
        kbps = 96
    bps = kbps * 125
    filters = f"asetpts=N/SR/TB,aformat=sample_rates={rate}:channel_layouts={channels}"
    if normalize:
        filters += ",loudnorm=I=-16:TP=-1.5:LRA=11"
    # 仅导出首条音轨，去掉来源文件的封面、标签与章节。再按固定码率复核实际输出。
    mp3 = await _run(
        (
            "ffmpeg",
            "-nostdin",
            "-xerror",
            "-filter_threads",
            "1",
            "-ss",
            f"{start:.3f}",
            *_INPUT,
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-t",
            f"{seconds:.3f}",
            "-af",
            filters,
            "-threads",
            "1",
            "-ar",
            str(rate),
            "-ac",
            "1" if voice else "2",
            "-c:a",
            "libmp3lame",
            "-b:a",
            f"{kbps}k",
            "-f",
            "mp3",
            "-id3v2_version",
            "0",
            "-write_xing",
            "0",
            "-fs",
            str(int((seconds + 1) * bps)),
            "pipe:1",
        ),
        data,
        60,
    )
    actual = len(mp3) / bps
    if actual > min(cap, seconds) + 0.12:
        raise ValueError("实际音频超过发送时长上限，请指定片段。")
    if actual < 0.2 or actual < expected - max(1, expected * 0.05):
        raise ValueError("音频不完整，请换一个音源。")
    return mp3, round(min(actual, expected), 3)


class AudioCache:
    """同一机器人复用一个实例。TTL 从转码时间起算，清理只触及本类的缓存文件。"""

    def __init__(self, root):
        self.root = Path(root)
        self._lock = threading.RLock()
        self._generation = 0
        self._last_sweep = None
        self._sizes = (None, None)
        self._hits = self._misses = 0
        self._slots = asyncio.Semaphore(2)
        self._keys = [asyncio.Lock() for _ in range(32)]

    @staticmethod
    def ready():
        return bool(shutil.which("ffprobe") and shutil.which("ffmpeg"))

    def _entries(self, clean_before=None):
        if self.root.is_symlink() or not self.root.is_dir():
            return
        for p in self.root.iterdir():
            temp = clean_before is not None and _TEMP.fullmatch(p.name)
            if not temp and not _ENTRY.fullmatch(p.name):
                continue
            try:
                s = p.lstat()
                if not stat.S_ISREG(s.st_mode):
                    continue
                if temp:
                    if s.st_mtime <= clean_before:
                        p.unlink(missing_ok=True)
                else:
                    yield s.st_mtime, p, s.st_size
            except FileNotFoundError:
                continue

    def diagnostics(self):
        """上次清扫时的占用。读面板时既不取文件锁也不遍历磁盘。"""
        count, size = self._sizes
        return {"hits": self._hits, "misses": self._misses, "count": count, "bytes": size}

    def stats(self):
        with self._lock:
            rows = list(self._entries())
            return {"count": len(rows), "bytes": sum(r[2] for r in rows)}

    def maintain(self, cache_mb, cache_days):
        """面板查看或管理员调整容量时也可回收过期文件。"""
        limit = int(_number(cache_mb, 0, 4096) * _MIB)
        days = _number(cache_days, 0, 365)
        with self._lock:
            self._prune(limit, days)
            count, size = self._sizes
            return {"count": count, "bytes": size}

    def clear(self):
        with self._lock:
            self._generation += 1
            return self._prune(0, 0)

    def _prune(self, limit, days):
        now = time.time()
        cutoff = now - days * 86400
        used = kept = removed = 0
        for stamp, path, size in sorted(self._entries(now - 3600), reverse=True):
            if not days or stamp <= cutoff or used + size > limit or kept >= 1024:
                path.unlink(missing_ok=True)
                removed += 1
            else:
                used += size
                kept += 1
        self._last_sweep = (limit, days, time.monotonic())
        self._sizes = (kept, used)
        return removed

    def _lookup(self, path, limit, days, cap):
        with self._lock:
            try:
                # 写入和容量变化立即清扫；热读只核对目标文件，过期判定不会推迟。
                last = self._last_sweep
                if not last or last[:2] != (limit, days) or time.monotonic() - last[2] >= _SWEEP_SECONDS:
                    self._prune(limit, days)
                if self.root.is_symlink() or not limit or not days:
                    return
                st = path.lstat()
                size = st.st_size - _HEADER.size
                if (not stat.S_ISREG(st.st_mode) or st.st_size > limit or not 0 < size <= 24 * _MIB
                        or st.st_mtime <= time.time() - days * 86400):
                    return
                with path.open("rb") as f:
                    if not os.path.samestat(st, os.fstat(f.fileno())):
                        return
                    sec, digest = _HEADER.unpack(f.read(_HEADER.size))
                    if not 0.2 <= sec <= cap + 0.1:
                        return
                    # 下游必须拿到完整 bytes。按实际长度一次分配，避免 read(30 MiB)
                    # 的瞬时超配，也避免分段拼接和校验时再拷贝一份。
                    audio = f.read(size)
                    if len(audio) != size or f.read(1):
                        return
                checksum = hashlib.sha256()
                view = memoryview(audio)
                for i in range(0, size, _MIB):
                    checksum.update(view[i:i + _MIB])
                if checksum.digest() == digest:
                    self._hits += 1
                    return audio, sec, True
            except (OSError, struct.error):
                return  # 缓存不可写或损坏时仍可点歌。

    def _save(self, path, limit, days, audio, sec, generation):
        if not days or len(audio) + _HEADER.size > limit:
            return
        header = _HEADER.pack(sec, hashlib.sha256(audio).digest())
        with self._lock:
            if generation != self._generation or self.root.is_symlink():
                return
            try:
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                f = tempfile.NamedTemporaryFile(dir=self.root, delete=False, prefix="bf1-tmp-", suffix=".part")
                try:
                    with f:
                        f.write(header)
                        f.write(audio)
                    os.replace(f.name, path)
                finally:
                    Path(f.name).unlink(missing_ok=True)
                self._prune(limit, days)
            except OSError:
                return

    async def render(
        self,
        raw: bytes,
        *,
        mode="voice",
        start=0,
        length=0,
        max_seconds=600,
        normalize=True,
        cache_mb=256,
        cache_days=7,
    ):
        """返回 MP3 字节、播放秒数、是否复用缓存。length=0 表示从 start 播放到结束。"""
        if not isinstance(raw, bytes) or not 0 < len(raw) <= 64 * _MIB:
            raise ValueError("音频为空或超过 64 MiB。")
        if mode not in ("voice", "file") or type(normalize) is not bool:
            raise ValueError("无效的音频输出设置。")
        cap = _number(max_seconds, 1, _LIMIT)
        start = _number(start, 0, 7200)
        length = _number(length, 0, _LIMIT)
        if length and not 0.2 <= length <= cap:
            raise ValueError("片段长度超出发送时长范围。")
        limit = int(_number(cache_mb, 0, 4096) * _MIB)
        days = _number(cache_days, 0, 365)
        generation = self._generation
        digest = await asyncio.to_thread(hashlib.sha256, raw)
        digest.update(repr((mode, start, length, cap, normalize)).encode("ascii"))
        path = self.root / f"bf1-{digest.hexdigest()}.bin"
        async with self._keys[digest.digest()[0] % len(self._keys)]:
            cached = await asyncio.to_thread(self._lookup, path, limit, days, cap)
            if cached:
                return cached
            if days and limit:
                self._misses += 1
            if not self.ready():
                raise ValueError("缺少 FFmpeg 或 ffprobe，请安装后重试或选择音乐卡片。")
            async with self._slots:
                audio, sec = await _encode(raw, mode == "voice", start, length, cap, normalize)
            await asyncio.to_thread(self._save, path, limit, days, audio, sec, generation)
            return audio, sec, False
