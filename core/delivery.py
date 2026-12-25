"""单轮发送记录。只观察本事件，原样转交消息、返回值和异常，不主动重试。"""
from collections import Counter
from dataclasses import dataclass, field

import astrbot.api.message_components as Comp


@dataclass
class Delivery:
    sticker: str = ""
    voice: str = ""
    parts: list[str] = field(default_factory=list)  # 白饭自己先发成功的文字
    successes: int = 0
    failures: int = 0
    original: object = None
    observer: object = None
    repeat: bool = False
    _confirmed: list[tuple[str, str]] = field(default_factory=list)
    _records: int = 0
    sticker_confirmed: bool = False

    def watch(self, event, *, cancelled=None):
        # 框架可能吞下单段失败，也可能将本次生成的正文包成一层 QQ 转发。
        send = event.send
        self_id = str(event.get_self_id() or "")
        draft = getattr(event.get_result(),"chain",None)
        if draft is None:
            return
        sticker_image = event.get_extra("baifan_gallery_image")
        source = "".join(str(c.text) for c in draft if isinstance(c, Comp.Plain))
        # 原文只用于核验合并转发的来源，不放入已确认正文。
        originals = {"".join(source.split()), "".join(self.voice.split())}
        preexisting = {id(c) for c in [*(event.get_messages() or ()), *draft] if isinstance(c, Comp.Node)}

        async def observed(message, *args, **kwargs):
            if cancelled is not None and cancelled():
                return False
            chain = getattr(message, "chain", ()) or ()
            # 尝试数含发送失败的语音。绝不能把多段中的第一段补成整篇。
            self._records += sum(isinstance(c, Comp.Record) for c in chain)
            try:
                result = await send(message, *args, **kwargs)
            except BaseException:
                self.failures += 1
                raise
            if result is False:
                self.failures += 1
                return result
            self.successes += 1
            for comp in chain:
                if isinstance(comp, Comp.Plain) and comp.text:
                    self._confirmed.append(("text", str(comp.text)))
                elif isinstance(comp, Comp.Record):
                    self._confirmed.append(("voice", str(comp.text or "").strip()))
                elif isinstance(comp, Comp.Image):
                    matched = sticker_image is not None and (
                        comp is sticker_image or (bool(comp.file) and comp.file == sticker_image.file)
                    )
                    if matched:
                        self.sticker_confirmed = True
                    label = self.sticker if matched or sticker_image is None else ""
                    self._confirmed.append(("image", label or "[图片]"))
                elif (
                    isinstance(comp, Comp.Node) and id(comp) not in preexisting
                    and self_id and str(comp.uin) == self_id and comp.name == "AstrBot"
                ):
                    # 只读框架本轮包装的第一层文字。跳过收到的转发、引用及所有嵌套节点。
                    # 框架分段后会创建新的 Plain，这时用原文核验。
                    text = "".join(str(c.text) for c in comp.content if isinstance(c, Comp.Plain) and c.text)
                    # 分段时框架会去掉每段的首尾空白，比较时忽略空白，入库仍取实际正文。
                    normalized = "".join(text.split())
                    if normalized and normalized in originals:
                        self._confirmed.append(("text", text))
            return result

        self.original, self.observer = send, observed
        event.send = observed

    def transcript(self) -> str:
        """只用已确认的组件拼正文，同批语音和文字副本一一抵消。"""
        captured = [
            (kind, self.voice if kind == "voice" and not text and self._records == 1 else text)
            for kind, text in self._confirmed
        ]
        voices = Counter(text.strip() for kind, text in captured if kind == "voice" and text)
        parts = self.parts.copy()
        for kind, text in captured:
            if kind == "text" and voices[text.strip()]:
                voices[text.strip()] -= 1
                continue
            parts.append("〔语音〕" + text if kind == "voice" else text)
        return " ".join(parts).strip()

    def detach(self, event):
        if self.observer is not None and event.send is self.observer:
            event.send = self.original
        self.original = self.observer = None

    @property
    def outcome(self):
        if self.failures:
            return "部分发送失败" if self.successes else "发送失败"
        return "回了" if self.successes else "未确认发送"
