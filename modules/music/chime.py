"""8 秒的原创试音旋律。无需内置音频文件，按需在工作线程合成。"""

from array import array
from functools import lru_cache
import io
from math import exp, sin, tau
import sys
import wave


@lru_cache(maxsize=1)
def render():
    rate = 24000
    buffer = array("d", [0]) * (8 * rate)
    # 两个四秒乐句。毡锤琴音色，轻微失谐的泛音随时间先行衰减。
    melody = [
        (0, 74),
        (0.5, 76),
        (0.75, 78),
        (1.5, 81),
        (2, 76),
        (2.5, 74),
        (3, 71),
        (4, 78),
        (4.5, 81),
        (4.75, 83),
        (5.25, 81),
        (5.5, 76),
        (6, 74),
    ]
    bass = [(0, 43), (1, 50), (2, 45), (3, 52), (4, 47), (5, 54), (6, 38), (6.5, 45)]
    for layer, notes in enumerate((melody, bass)):
        for at, key in notes:
            start = int(at * rate)
            omega = tau * 440 * 2 ** ((key - 69) / 12)
            for i in range(min(2 * rate, len(buffer) - start)):
                t = i / rate
                phase = omega * t
                env = (1 - exp(-t * 170)) * exp(-t * 2.8) * min(1, (2 - t) * 16)
                tone = (
                    sin(phase)
                    + 0.32 * exp(-4 * t) * sin(2.004 * phase)
                    + 0.12 * exp(-9 * t) * sin(4.017 * phase)
                )
                buffer[start + i] += env * tone * (0.55 if layer else 1)
    peak = max(map(abs, buffer))
    pcm = array("h", (int(24000 * x / peak * min(1, (len(buffer) - i) / 8000)) for i, x in enumerate(buffer)))
    if sys.byteorder != "little":
        pcm.byteswap()
    stream = io.BytesIO()
    with wave.open(stream, "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        w.writeframes(pcm.tobytes())
    return stream.getvalue()
