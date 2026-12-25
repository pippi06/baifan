"""语音实验室。沿用现有的 QQ 发送与权限判定，不另发消息。"""
import asyncio
import base64
import json
import math
import re
import secrets
import time

from . import live_audio as live
from .util import now_local
from .voice250 import _TEXT_ONLY
from ..panel.common import PanelError

DEFAULT = dict(enabled=False, source="", voice="bailin", pace="normal", base_mood="自动", limit=300, probability=100)
STORE = "voice_lab:config"
LIBRARY = "voice_lab:voices"
METER = "voice_lab:usage"
INSTRUCTION = (
    "这轮若用[发语音]或对方明确要求语音，在回复末尾附一个[语气:情绪:强度]，例如[语气:温柔:2]。"
    "结合人格、对方感受和本次回复自己判断，情绪只选" + "、".join(live.MOODS) +
    "。强度只选1轻微、2适中、3明显。正事克制。标记不写进正文，纯文字不用标。"
)
_EXACT = re.compile(r"\d|[￥¥$€£%]|(?:http|ftp)s?://|密码|验证码|密钥|口令|转账|订单号|sk-[A-Za-z0-9]", re.I)


def eligible(text):
    return (2 <= len(text) <= 100 and bool(live.words(text)) and not _EXACT.search(text)
            and not _TEXT_ONLY.search(text))


def checked(cfg, library=None):
    if not (type(cfg) is dict and set(cfg) == set(DEFAULT)
            and type(cfg["enabled"]) is bool and type(cfg["source"]) is str and len(cfg["source"]) <= 150
            and (cfg["voice"] in live.VOICES or (live.custom_id(cfg["voice"])
                 and (cfg["source"], cfg["voice"]) in (library or {})))
            and type(cfg["pace"]) is str and cfg["pace"] in live.PACE
            and type(cfg["base_mood"]) is str and cfg["base_mood"] in ("自动", *live.MOODS)
            and type(cfg["limit"]) is int and 0 <= cfg["limit"] <= 86400
            and type(cfg["probability"]) is int and 0 <= cfg["probability"] <= 100):
        raise PanelError("请检查音色、语速、基础情绪、概率和每日秒数。")
    return dict(cfg)


def sources(owner):
    """页面只收到连接编号，不接收或回显密钥。仅从官方地址取用凭据。"""
    found = {}
    def add(name, urls, key, proxy=None):
        if not urls or not all(isinstance(url, str) and url.strip().rstrip("/") in
                               ("https://api.openai.com", "https://api.openai.com/v1") for url in urls):
            return
        if isinstance(key, (list, tuple)):
            key = next((k for k in key if isinstance(k, str) and k.strip()), "")
        if not isinstance(key, str) or not re.fullmatch(r"[\w.+=/-]{8,512}", key.strip()):
            return
        if (len(name) > 150 or key.strip() in name or re.search(r"sk-|[\r\n]", name, re.I)):
            return
        found[name] = (key.strip(), proxy or None)

    for label, method in (("语音", "get_all_tts_providers"), ("聊天", "get_all_providers")):
        try:
            providers = getattr(owner.context, method)()
        except Exception:
            continue
        for provider in providers or ():
            try:
                config = provider.provider_config
                urls = [config[k] for k in ("api_base", "base_url") if config.get(k)]
                actual = getattr(getattr(provider, "client", None), "base_url", None)
                if actual:
                    urls.append(str(actual))
                if config.get("id") and config.get("enable", True):
                    add(label + " · " + str(config["id"]), urls, config.get("api_key") or config.get("key"),
                        config.get("proxy"))
            except Exception:
                continue
    paint = getattr(owner, "modules", {}).get("paint")
    if paint:
        try:
            from ..modules.paint.provider import credentials
            url, key = credentials(paint, "openai")
            add("画图 · OpenAI", [url], key)
        except (AttributeError, TypeError, ValueError):
            pass
    return found


class VoiceLab:
    def __init__(self, owner):
        self.owner = owner
        self.brain = owner.brain
        self.db = self.brain.db
        self.library = {}
        self.cfg = dict(DEFAULT)
        self.rev = secrets.token_hex(10)
        self.busy = {}  # task -> 是否试听
        self.last = ""
        self.closing = False
        self.last_tone = ""
        self.channels = {}

    def note_channel(self, channel, label):
        # 只记类型和合成参数，不记录台词、号码、连接名称或密钥。
        if channel in ("group", "private"):
            self.channels[channel] = now_local(self.brain.tz_hours).strftime("%H:%M:%S") + " · " + label

    async def load(self):
        try:
            rows = json.loads(await self.db.run(self.db.kv_get, LIBRARY, "[]"))
            self.library = {(x["source"], x["id"]): x for x in rows
                            if live.custom_id(x["id"]) and all(isinstance(x[k], str)
                            for k in ("source", "name", "prompt"))}
        except (KeyError, TypeError, ValueError):
            self.last = "音色库无法读取，请检查备份。"
        raw = await self.db.run(self.db.kv_get, STORE, "")
        if raw:
            try:
                saved = json.loads(raw)
                if isinstance(saved, dict):
                    saved.setdefault("base_mood", "自动")  # 2.8.4 至 2.8.7
                self.cfg = checked(saved, self.library)
            except (ValueError, PanelError):
                self.last = "语音设置无法识别，已沿用宿主。请重新保存。"

    @property
    def active(self):
        return self.cfg["enabled"]

    def day(self):
        return now_local(self.brain.tz_hours).date().isoformat()

    def _stats(self, day):
        item = json.loads(self.db.kv_get(METER, "{}"))
        if item.get("day") != day:
            item = dict(day=day, seconds=0, calls=0, previews=0, failed=0, estimates=0)
        return item

    def _book(self, day, preview, settle=None):
        # 先占用整段上限，回执到达后按实际秒数返还。跨日回执不覆盖新一天的统计。
        with self.db.transaction():
            item = self._stats(day)
            if settle is None:
                if day != self.day():
                    raise live.LiveError("日期已切换，请重试。")
                size = min(self.cfg["limit"] - item["seconds"], live.MAX_SECONDS)
                if size < 5:
                    raise live.LiveError("今日 Live 预算不足 5 秒。请检查每日上限。")
                item["seconds"] += size
                item["calls"] += 1
                item["previews"] += int(preview)
            else:
                if day != self.day():
                    return
                size, spent, ok, estimate = settle
                item["seconds"] += spent - size
                item["failed"] += int(not ok)
                item["estimates"] += int(estimate)
            self.db.kv_set(METER, json.dumps(item))
            return size

    def _guard(self, rev):
        if (self.closing or self.owner._stopping or getattr(self.owner, "vault_queued", False)
                or self.rev != rev):
            raise live.LiveError("语音设置或运行状态已变化，本次已停止。")

    async def _make(self, text, cfg, mood, power, preview, rev, channel):
        self._guard(rev)
        if not eligible(text):
            raise live.LiveError("请用 2 至 100 字的短句。含数字、金额、链接或敏感信息的内容保留文字。")
        if len(self.busy) >= 2 or (preview and any(self.busy.values())):
            raise live.LiveError("语音正在生成，请稍后再试。")
        pair = sources(self.owner).get(cfg["source"])
        if not pair:
            raise live.LiveError("连接不可用。请启用 API Base 为 https://api.openai.com/v1 的 OpenAI 提供商。")
        task = asyncio.current_task()
        self.busy[task] = preview
        try:
            day = self.day()
            size = await self.db.run(self._book, day, preview)
            meter = {}
            ok = False
            begin = None
            try:
                self._guard(rev)
                if self.owner.social250.cfg["voice_daily"] and not await self.owner.social250.claim_voice():
                    raise live.LiveError("今日语音次数已用完。")
                self._guard(rev)
                spec = dict(voice=cfg["voice"], mood=mood, power=power, pace=cfg["pace"],
                            base_mood=cfg["base_mood"])
                if live.custom_id(cfg["voice"]):
                    entry = self.library.get((cfg["source"], cfg["voice"]))
                    if not entry:
                        raise live.LiveError("当前连接没有此音色，请重新导入。")
                    spec["voice_prompt"] = entry["prompt"]
                begin = time.monotonic()
                buf = await live.speak(pair[0], text, spec, meter, size, pair[1])
                self._guard(rev)
                ok = True
                encoded = base64.b64encode(buf).decode("ascii")
            finally:
                estimated = begin is not None and not meter.get("final")
                used = 0 if begin is None else meter.get("seconds", 0)
                if estimated:
                    used = max(used, math.ceil(time.monotonic() - begin))
                await self.db.run(self._book, day, preview, (size, used, ok, bool(estimated)))
            self._guard(rev)
            if not preview:
                self.last_tone = f"{mood} · 强度 {power} · {cfg['voice']}"
                source = "已核对" if meter.get("voice_verified") else "请求"
                detail = f"{mood} {power}"
                if cfg["base_mood"] != "自动":
                    current = "沿用基础" if mood == "自然" else f"本句 {detail}"
                    detail = f"基础 {cfg['base_mood']} · {current}"
                self.note_channel(channel, f"Live {source} {cfg['voice']} · {live.PACE[cfg['pace']]} · {detail}")
            return encoded
        finally:
            self.busy.pop(task, None)

    async def generate(self, text, cfg, mood="自然", power=2, preview=False, rev=None, *, channel=None):
        # 独立任务便于卸载时释放连接。外部取消向上传递。
        if not preview:
            cfg = self.cfg
        try:
            stamp = rev or self.rev
            # QQ 请求统一读取已保存设置，试听才允许传入未保存的草稿。
            if not preview and not self.active:
                raise live.LiveError("Live 已关闭。")
            cfg = dict(cfg)
            result = await asyncio.create_task(self._make(text, cfg, mood, power, preview, stamp, channel))
            self._guard(stamp)
            return result
        except live.LiveError as err:
            if stamp == self.rev:
                origin = "试听" if preview else {"private": "私聊", "group": "群聊"}.get(channel, "QQ")
                when = now_local(self.brain.tz_hours).strftime("%H:%M:%S")
                self.last = f"{when} · {origin} · {cfg['voice']} · {err}"
                if not preview:
                    self.note_channel(channel, f"Live 合成失败 · {cfg['voice']} · {err}")
            raise

    async def shutdown(self):
        self.closing = True
        tasks = tuple(self.busy)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def custom_list(self):
        return [{k: row[k] for k in ("source", "id", "name")} for row in self.library.values()]

    async def add_voice(self, data):
        source, name = data["source"], data["name"]
        if not isinstance(source, str) or not (pair := sources(self.owner).get(source)):
            raise PanelError("请先选择可用的 OpenAI 官方连接。")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 256:
            raise PanelError("请给音色起名，最多 256 字。")
        name = name.strip()
        create = data["action"] == "voice_create"
        prompt, script = data.get("prompt", ""), data.get("script", "")
        if create:
            if (not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 2000
                    or not isinstance(script, str) or len(script) > 2000):
                raise PanelError("请填写声音描述，描述和示例各限 2000 字。")
        elif not live.custom_id(data["id"]):
            raise PanelError("请填写以 voice_ 开头的音色 ID。")
        if any(self.busy.values()) or len(self.busy) >= 2:
            raise PanelError("正在处理其他语音操作，请稍后再试。")
        if self.owner._stopping or self.closing or getattr(self.owner, "vault_queued", False):
            raise PanelError("插件状态已变化，请刷新后再操作。")
        task = asyncio.current_task()
        self.busy[task] = True
        try:
            if create:
                try:
                    vid = await live.create_voice(*pair, name, prompt.strip(), script.strip())
                except live.LiveError as err:
                    raise PanelError(str(err)) from None
            else:
                vid = data["id"]
            key = (source, vid)
            if key not in self.library:
                entry = dict(source=source, id=vid, name=name, prompt=prompt.strip())
                rows = [*self.library.values(), entry]
                try:
                    await self.db.run(self.db.kv_set, LIBRARY, json.dumps(rows, ensure_ascii=False))
                except Exception:
                    raise PanelError(f"本地保存失败，请保留 ID 并用导入恢复。{vid}") from None
                self.library[key] = entry
            return dict(custom=self.custom_list(), selected=vid)
        finally:
            self.busy.pop(task, None)

    async def view(self, panel):
        return dict(config=dict(self.cfg), revision=self.rev, sources=list(sources(self.owner)),
                    stats=await self.db.run(self._stats, self.day()), notice=self.last, recent=self.last_tone, channels=dict(self.channels),
                    writable=panel._writable(), self_decide=self.brain.cb("voice", "self_decide", False),
                    daily=self.owner.social250.cfg["voice_daily"], voices=list(live.VOICES),
                    catalog=live.VOICE_CATALOG, custom=self.custom_list(),
                    moods=list(live.MOODS), model=live.MODEL)

    async def handle(self, panel, data):
        op = data["action"]
        base = {"action", "session"}
        if op == "voice_get" and set(data) == base:
            return await self.view(panel)
        if not panel._writable() or self.closing or data.get("confirm") is not True:
            raise PanelError("请在可写的管理页确认操作。")
        if data.get("revision") != self.rev:
            raise PanelError("设置已变化，请刷新后重试。", "conflict")
        base |= {"revision", "confirm"}
        if op in ("voice_create", "voice_import"):
            fields = {"prompt", "script"} if op == "voice_create" else {"id"}
            if set(data) != base | {"source", "name"} | fields:
                raise PanelError("音色参数不完整，请刷新后重试。")
            return await asyncio.create_task(self.add_voice(data))
        base.add("config")
        cfg = checked(data.get("config"), self.library)
        if cfg["source"] not in sources(self.owner) and (op == "voice_preview" or cfg["enabled"] or cfg["source"]):
            raise PanelError("请先选择可用的 OpenAI 官方连接。")
        if op == "voice_save" and set(data) == base:
            await self.db.run(self.db.kv_set, STORE, json.dumps(cfg, ensure_ascii=False))
            self.cfg = cfg
            self.channels.clear()
            self.last_tone = ""
            self.rev = secrets.token_hex(10)
            self.last = ""
            return await self.view(panel)
        if op == "voice_preview" and set(data) == base | {"text", "mood", "power"}:
            mood, power, text = data["mood"], data["power"], data["text"]
            if (not isinstance(mood, str) or mood not in (*live.MOODS, "自动") or type(power) is not int
                    or not 1 <= power <= 3 or not isinstance(text, str)):
                raise PanelError("请检查试听文本、情绪和强度。")
            if cfg["limit"] != self.cfg["limit"]:
                raise PanelError("请先保存每日预算再试听。")
            try:
                audio = await self.generate(text.strip(), cfg, mood, power, True, self.rev)
            except live.LiveError as err:
                raise PanelError(str(err)) from None
            return dict(audio=audio, stats=await self.db.run(self._stats, self.day()))
        raise PanelError("未知语音请求。")
