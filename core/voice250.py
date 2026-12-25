"""语音增强。只处理旧语音规则已选中的那条回复，不单独安排发送。"""
from __future__ import annotations

import asyncio
import base64
import copy
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from .util import now_local


@dataclass(frozen=True)
class Options:
    emotion: bool = False
    mix: bool = False
    cache: bool = False

    @property
    def active(self):
        return self.emotion or self.mix or self.cache


def options(brain, event):
    """无设置、未启用或读取失败时沿用旧版行为。"""
    read = getattr(brain, "voice250_config", None)
    if callable(read):
        try:
            values = read(str(event.get_group_id() or ""), str(event.get_sender_id() or ""))
            return Options(*(values.get(k) is True for k in ("voice_emotion", "voice_mix", "voice_cache")))
        except Exception:
            pass
    return Options()


_TEXT_ONLY = re.compile(r"https?://|www\.|\x60|\b[A-Z0-9]{8,}\b|验证码|密码|密钥|身份证|银行卡|^\s*(?:[-*]|\d+[.)、])\s", re.I | re.M)
_AUDIO_ONLY = re.compile(r"只(?:用|发|要|来|给我)?(?:一条|一段|个)?语音|(?:别|不(?:要|用|许)).{0,3}(?:文字|打字|字幕|配字)")
_MOODS = (
    ("calm", r"别怕|没事的|陪着你|慢慢来|深呼吸|抱一抱|好好休息"),
    ("angry", r"气死|生气了|气炸|不可理喻|真过分|好气"),
    ("sad", r"委屈|难过|好伤心|想哭|呜呜|心碎"),
    ("sweet", r"撒娇|抱抱|贴贴|好不好嘛|拜托啦|想你啦"),
    ("sigh", r"无奈|没办法|唉|真拿你没办法|我服了"),
    ("happy", r"哈哈|好耶|太好了|开心|真棒|恭喜|好棒|太棒|耶[！!]"),
    ("calm", r"晚安|好梦|睡吧|早点睡"),
)
_STYLE = {
    # MiniMax 使用 AstrBot 4.30.4/5 已列出的情绪，不支持的细分语气不强行映射。
    "calm": ("calm", "语速稍慢，温和地说"),
    "angry": ("angry", "有点生气，语气坚定但不要喊"),
    "sad": ("sad", "略带委屈地说"),
    "happy": ("happy", "轻快开心地说"),
    "sweet": (None, "轻轻撒娇，语气自然"),
    "sigh": (None, "带一点无奈地说"),
}


def prefer_text(brain, text: str) -> bool:
    """仅用于主动选择的语音。用户点名要语音时仍走原请求路径。"""
    hour = now_local(brain.tz_hours).hour
    return hour < 7 or hour >= 23 or bool(_TEXT_ONLY.search(text))


def mood_for(reply: str, heard: str) -> str:
    if re.search(r"生病|住院|去世|崩溃|分手|好难受|好难过|受伤", heard):
        return "calm"
    return next((name for name, pattern in _MOODS if re.search(pattern, reply)), "")


def styled(provider, mood: str):
    """只复制本次合成需要的设置，不改宿主正在给其他会话使用的提供商。"""
    if mood not in _STYLE:
        return provider
    source = type(provider).__module__
    label, tone = _STYLE[mood]
    if source == "astrbot.core.provider.sources.minimax_tts_api_source" and label:
        settings = getattr(provider, "voice_setting", None)
        if isinstance(settings, dict) and settings.get("emotion") in (None, "", "auto"):
            local = copy.copy(provider)
            local.voice_setting = dict(settings, emotion=label)
            return local
    elif source == "astrbot.core.provider.sources.gemini_tts_source" and hasattr(provider, "prefix"):
        local = copy.copy(provider)
        local.prefix = "。".join(filter(None, [provider.prefix, tone + "，只朗读下文"]))
        return local
    return provider


_URL = r"(?:https?://|www\.)[^\s\u3000-\u303f\u4e00-\u9fff\uff00-\uffef<>\"'`]+"
_BARE_LABEL = re.compile(r"[\s\-*•]*(?:来源|出处|参考资料|参考|链接|网址|地址|官网|原文)?[\s：:()（）<>]*")


def part_links(text: str) -> tuple[str, str]:
    """网址念出来没法用。返回 (念的话, 另发文字的那几行)，没有网址时第二项是空的。"""
    lines = text.split("\n")
    linked = [line for line in lines if re.search(_URL, line)]
    if not linked:
        return text, ""
    said = []
    for line in lines:
        if line in linked:
            line = re.sub(r"\[([^\]\n]{1,80})\]\(\s*" + _URL + r"\s*\)", r"\1", line)
            line = re.sub(r"[ \t]{2,}", " ", re.sub(r"[(（]\s*[)）]", "", re.sub(_URL, "", line)))
            line = re.sub(r"[ \t]+(?=[，。！？；、]|$)|(?<=[，。！？；、])[ \t]+", "", line).rstrip("：: ")
            if _BARE_LABEL.fullmatch(line):
                continue
        said.append(line)
    return "\n".join(said).strip(), "\n".join(linked).strip()


# ---------- 接口卡住或刚失败过 ----------

REST_FAST, REST_SLOW, REST_MAX = 60.0, 180.0, 1800.0  # 失败后多久内直接发文字；一直卡就翻倍
WAIT_FULL = 35.0  # 没人排着时最多等这么久（宿主语音另有 20 秒上限，Live 最多说 30 秒）


async def provider_of(brain, event):
    """这个会话现在用哪个语音接口，和记它好坏用的编号。没开总开关、没选服务时是 (None, None)。"""
    lab = getattr(brain, "voice_lab", None)
    if lab and lab.active:
        return lab, ("live", lab.rev)
    try:
        get_async = getattr(brain.context, "get_using_tts_provider_async", None)
        if options(brain, event).active and callable(get_async):
            provider = await get_async(umo=event.unified_msg_origin)
        else:
            provider = brain.context.get_using_tts_provider(umo=event.unified_msg_origin)
    except Exception:
        provider = None
    # 改过接口设置，宿主会换一个新的实例，之前的失败就不算了
    return provider, None if provider is None else ("host", id(provider))


def resting(brain, key) -> bool:
    row = brain.__dict__.get("_voice_rest", {}).get(key)
    return bool(row and time.monotonic() < row[0])


def failed(brain, key, spent: float) -> int:
    """记一次失败，返回接下来多少秒直接发文字，0 是先不歇。"""
    rest, now = brain.__dict__.setdefault("_voice_rest", {}), time.monotonic()
    if (row := rest.get(key)) and now < row[0]:
        return int(row[0] - now)  # 几个群同时卡在同一次故障上，只算一次
    took = brain.__dict__.get("_voice_took")
    if took and took[0] == key and now - took[2] < 600:
        # 刚才还好好的：可能是这句太长、排队的人多，或者只有这句被拒。再败一次才歇
        brain.__dict__["_voice_took"] = (*took[:2], -1e9)
        return 0
    slow = spent >= 5
    times = rest.pop(key, (0, 0))[1] + slow
    wait = min(REST_SLOW * 2 ** (times - 1), REST_MAX) if slow else REST_FAST
    while len(rest) >= 16:
        rest.pop(next(iter(rest)))
    rest[key] = (now + wait, times)
    return int(wait)


def worked(brain, key, spent: float) -> None:
    brain.__dict__.get("_voice_rest", {}).pop(key, None)
    brain.__dict__["_voice_took"] = (key, spent, time.monotonic())


async def patiently(brain, event, key, job):
    """等合成结果。后面有人排着时少等一会儿；插件停用了就不等了。"""
    gid = str(event.get_group_id() or "")
    turn = brain._turns.get(f"g:{gid}" if gid else f"p:{event.get_sender_id() or ''}")
    last, took, _ = brain.__dict__.get("_voice_took", (None, 0.0, 0.0))
    # 平时就慢的接口（自己搭的）按它平时的速度放宽，免得群里一热闹就永远没有语音
    crowded = min(20.0, max(8.0, took * 1.5)) if last == key else 15.0 if key[0] == "live" else 8.0
    task = asyncio.ensure_future(job)
    began = time.monotonic()
    try:
        while not task.done():
            spent = time.monotonic() - began
            if brain.closed or spent >= (crowded if getattr(turn, "baifan_asking", 0) else WAIT_FULL):
                raise TimeoutError
            await asyncio.wait({task}, timeout=0.25)
        if task.cancelled():
            raise TimeoutError  # 停用时语音那边自己先收了，不是这条消息被取消
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=1)


def split(text: str, heard: str, mix: bool) -> tuple[str, str]:
    """多句分开说和写。单句附同文字幕，发送回执会对两者去重。"""
    if not mix or _AUDIO_ONLY.search(heard):
        return text, ""
    match = re.search(r"[。！？!?…]+[”’」』）)]*|\n+", text)
    if match:
        head, tail = text[:match.end()].strip(), text[match.end():].strip()
        if len(head) >= 2 and re.search(r"[\w]", head) and re.search(r"[\w]", tail):
            return head, tail
    return text, text


# 仅保存确切匹配的固定用语。聊天原话、账号名和含数字的消息不进入缓存。
_COMMON = re.compile(
    r"(?:早安|早上好|早呀|早啊|下午好|中午好|晚上好|晚安|好梦|"
    r"你好|你好呀|好呀|好的|好耶|谢谢|谢谢你|不客气|收到|收到啦|知道啦|"
    r"没事的|没关系|加油|辛苦了|回头见|明天见|拜拜|再见|哈哈哈?)[。！!~～？?]{0,2}"
)


class Clips:
    """每个白饭实例一个缓存，最多 32 个短片、4 MiB、30 分钟。"""
    TTL = 1800
    COUNT = 32
    LIMIT = 4 * 1024 * 1024
    MAX_CLIP = 512 * 1024

    def __init__(self):
        self.items = OrderedDict()
        self.total = 0

    def discard(self, key):
        self.total -= len(self.items.pop(key)[1])

    def get(self, key):
        stamp = time.monotonic()
        for old in [k for k, (expires, _) in self.items.items() if expires <= stamp]:
            self.discard(old)
        if key in self.items:
            self.items.move_to_end(key)
            return self.items[key][1]
        return None

    def add(self, key, data: bytes):
        if not data or len(data) > self.MAX_CLIP:
            return
        if key in self.items:
            self.discard(key)
        self.items[key] = (time.monotonic() + self.TTL, data)
        self.total += len(data)
        while self.total > self.LIMIT or len(self.items) > self.COUNT:
            self.discard(next(iter(self.items)))


def _read_clip(filename):
    try:
        path = Path(filename)
        if path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= Clips.MAX_CLIP:
            with path.open("rb") as source:
                data = source.read(Clips.MAX_CLIP + 1)
                if 0 < len(data) <= Clips.MAX_CLIP:
                    return data
    except (OSError, TypeError, ValueError):
        pass
    return None


def clear_cache(brain):
    """关闭缓存立即释放已有音频及提供商引用，不影响正在合成的回复。"""
    brain._voice250_provider = None
    brain._voice250_clips = None


def _key(brain, event, provider, text, mood):
    if not _COMMON.fullmatch(text):
        return None
    # 提供商实例更换时整批作废，同一实例修改常见声音参数也不得沿用旧音频。
    if getattr(brain, "_voice250_provider", None) is not provider:
        brain._voice250_provider = provider
        brain._voice250_clips = Clips()
    voice = tuple(str(getattr(provider, name, "")) for name in (
        "model_name", "model", "voice", "voice_name", "voice_setting", "prefix", "emotion", "speaker",
    ))
    return (event.unified_msg_origin, str(event.get_group_id() or ""), str(event.get_sender_id() or ""),
            voice, mood, text)


async def render(brain, event, provider, text, cfg: Options):
    """返回语音文件路径、可选的缓存命中内容。合成只调用一次，失败由调用处降级为文字。"""
    mood = mood_for(text, str(event.message_str or "")) if cfg.emotion else ""
    key = _key(brain, event, provider, text, mood) if cfg.cache else None
    if key:
        cache = brain._voice250_clips
        data = cache.get(key)
        if data:
            return None, base64.b64encode(data).decode("ascii")
    social = getattr(brain, "social250", None)
    if social and social.cfg["voice_daily"]:
        event.set_extra("baifan_voice250_handled", True)
        if not await social.claim_voice():
            return None, None
    path = await asyncio.wait_for(styled(provider, mood).get_audio(text), 20.0)
    if key and path:
        data = await asyncio.to_thread(_read_clip, path)
        if data and cache is brain._voice250_clips and options(brain, event).cache:
            cache.add(key, data)
    return path, None
