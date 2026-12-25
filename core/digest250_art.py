"""在本机画群聊四格。只使用本轮传入的匿名台词，无外部素材、网络或模型调用。"""

from __future__ import annotations

from functools import lru_cache
from io import BytesIO
import math
import re

from PIL import Image, ImageDraw, ImageFont

from . import myself

_INK = "#283345"
_PAPER = "#fff9eb"
_WHITE = "#fffef8"
_PALETTE = ("#f48862", "#56beb0", "#f4bc42", "#9a93de", "#e78eb9", "#70abdf")
_BACK = ("#ffdebb", "#cbe9db", "#d6e3ff", "#ffdaea")
_CJK_FONTS = (
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc", 2),
    ("/usr/share/fonts/noto/NotoSansCJK-Regular.ttc", 2),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", 0),
    ("msyhbd.ttc", 0), ("msyh.ttc", 0), ("simhei.ttf", 0),
    ("/System/Library/Fonts/PingFang.ttc", 0),
)


@lru_cache(maxsize=1)
def _find_font():
    for path, index in _CJK_FONTS:
        try:
            font = ImageFont.truetype(path, 24, index=index)
        except (OSError, ValueError):
            continue
        if bytes(font.getmask("白")) != bytes(font.getmask("饭")):
            return path, index
    return None


@lru_cache(maxsize=16)
def _font(source, size):
    if source:
        return ImageFont.truetype(source[0], size, index=source[1])
    return ImageFont.load_default(size=size)


def _bubble_lines(text, font, width, maximum=3):
    """以像素宽度换行，超长台词只节选开头，并加省略号。"""
    lines, line, length = [], "", 0
    for ch in text:
        advance = font.getlength(ch)
        if line and length + advance > width:
            lines.append(line)
            if len(lines) == maximum:
                while lines[-1] and font.getlength(lines[-1] + "…") > width:
                    lines[-1] = lines[-1][:-1]
                lines[-1] += "…"
                break
            line, length = "", 0
        line += ch
        length += advance
    else:
        if line:
            lines.append(line)
    # 短尾行重新均衡，避免一个标点单独占一行。
    for i in range(len(lines) - 1, 0, -1):
        left, right = lines[i-1], lines[i]
        while len(left) > 2 and font.getlength(left[-1] + right) <= width:
            if not right.startswith(tuple("，。！？、,.?!》」）…")) and font.getlength(left) - font.getlength(right) < 2 * font.size:
                break
            left, right = left[:-1], left[-1] + right
        lines[i-1], lines[i] = left.rstrip(), right.lstrip()
    return lines


def _mood(text):
    if re.search(r"哈哈|嘿嘿|笑|乐死|[🤣😂]|好耶|开心|芜湖|hhh|lol", text, re.I):
        return "laugh"
    if re.search(r"呜呜|[😭🥺]|心碎|救命|难过|累|哭|叹气|完了|凉了|崩溃", text):
        return "cry"
    if re.search(r"[？?]|怎么|为啥|什么意思", text):
        return "ask"
    if re.search(r"[！!]|[😱😮]|居然|天啊|竟然", text):
        return "shock"
    return "smile"


class _Pen:
    """以逻辑像素排版，高分辨率绘制后一次缩小。"""
    def __init__(self, image, source):
        self.d = ImageDraw.Draw(image)
        self.source = source

    def rect(self, xy, radius, fill, width=0):
        self.d.rounded_rectangle(tuple(round(n * 2) for n in xy), radius * 2, fill,
                                 outline=_INK if width else None, width=width * 2)

    def label(self, x, y, word, size, color=_INK, anchor="mm"):
        self.d.text((x * 2, y * 2), word, font=_font(self.source, 2 * size),
                    fill=color, anchor=anchor)

    def line(self, points, width=4, fill=_INK):
        points = [(round(x * 2), round(y * 2)) for x, y in points]
        self.d.line(points, fill=fill, width=round(width * 2), joint="curve")
        for x, y in (points[0], points[-1]):
            self.d.ellipse((x - width, y - width, x + width, y + width), fill)

    def dot(self, x, y, w, h, color, width=0):
        self.d.ellipse(tuple(round(n * 2) for n in (x - w, y - h, x + w, y + h)),
                       fill=color, outline=_INK if width else None, width=width * 2)

    def poly(self, points, color, width=0):
        self.d.polygon([(round(x * 2), round(y * 2)) for x, y in points], fill=color)
        if width:
            self.line([*points, points[0]], width)

    def spark(self, x, y, r, fill):
        self.poly([(x, y - r), (x + r * .32, y - r * .32), (x + r, y),
                   (x + r * .32, y + r * .32), (x, y + r), (x - r * .32, y + r * .32),
                   (x - r, y), (x - r * .32, y - r * .32)], fill, 2)

    def rice(self, x, y, scale, color, mood, right):
        """带围巾的饭团。眼神朝向对话者，姿势由本格的语气决定。"""
        sign = 1 if right else -1
        def at(a, b):
            return x + sign * a * scale, y + b * scale

        def points(coords):
            return [at(a, b) for a, b in coords]

        def eye(a, b, w, h, fill, border=0):
            self.dot(*at(a, b), w * scale, h * scale, fill, round(border * scale))

        def line(coords, w=5, fill=_INK):
            self.line(points(coords), max(2, int(w * scale)), fill)

        def shape(coords, fill, w=4):
            self.poly(points(coords), fill, max(2, int(w * scale)))

        raised = mood in ("laugh", "shock")
        for side in (-1, 1):
            eye(35 * side, 75, 22, 12, _INK)
            arm = [(60 * side, 35), (83 * side, 25), (93 * side, -1 if raised else 43)]
            line(arm, 14)
            line(arm, 6, _WHITE)
        body = []
        for j in range(80):
            angle = 2 * math.pi * j / 80
            r = 77 - 8 * math.sin(3 * angle)
            body.append((r * math.cos(angle), r * .9 * math.sin(angle)))
        shape(body, _WHITE, 5)
        shape([(-57, 41), (-80, 45), (-68, 55), (-77, 66), (-40, 60)], color)
        shape([(-66, 31), (-48, 38), (-16, 43), (24, 42), (53, 37), (67, 31),
               (62, 51), (45, 60), (15, 64), (-14, 65), (-42, 61), (-60, 54)], color)
        line([(-40, 45), (-29, 57)], 4, _WHITE)
        line([(-29, 47), (-19, 58)], 4, _WHITE)
        line([(-28, -47), (-22, -53), (-15, -56)], 4, "#d8d0bd")
        line([(-12, -45), (-7, -48)], 4, "#d8d0bd")
        for side in (-1, 1):
            a = side * 26 + 9
            eye(a + side * 9, 16, 11, 6, "#fbb19c")
            if mood == "laugh":
                line([(a - 7, 1), (a, -6), (a + 7, 1)])
            elif mood == "cry":
                eye(a, 8, 6, 17, "#68bbec")
                line([(a - 8, -7), (a, -3), (a + 8, -7)])
            else:
                eye(a, -4, 6, 10, _INK)
                eye(a + 1, -8, 2, 3, _WHITE)
                if mood == "ask" and side == -1:
                    line([(a - 7, -24), (a + 5, -20)], 4)
        if mood == "laugh":
            shape([(-4, 10), (22, 10), (19, 21), (14, 26), (5, 26), (0, 21)], "#ee775c")
        elif mood in ("ask", "shock"):
            eye(9, 17, 8, 9, "#f89177", 4)
        elif mood == "cry":
            line([(0, 23), (9, 17), (18, 23)], 4)
        else:
            line([(-2, 12), (0, 17), (5, 20), (12, 20), (17, 17), (20, 12)], 4)


def _panel(p, index, row, reaction, colors, variant):
    x = 24 + (index % 2) * 508
    y = 128 + (index // 2) * 462
    label, stamp, original = row
    flipped = (index + variant) % 2
    center = x + (332 if flipped else 160)
    # 每格给说话的人单独一种围巾颜色，另一人站在边上接话。
    p.rect((x + 4, y + 5, x + 496, y + 449), 22, _INK)
    p.rect((x, y, x + 492, y + 444), 22, _BACK[(index + variant) % 4], 4)
    for j in range(6):
        for k in range(8):
            p.dot(x + 22 + 13 * k, y + 228 + 15 * j, 2, 2, _WHITE)
    p.dot(x + 246, y + 408, 207, 14, "#b9907a")
    p.rect((x + 16, y + 14, x + 79, y + 51), 13, _INK)
    p.label(x + 47, y + 31, f"0{index+1}", 21, _WHITE)
    p.dot(x + 103, y + 32, 10, 10, colors[label], 2)
    p.label(x + 123, y + 31, ("群友 " if p.source else "") + label, 22, anchor="lm")
    p.label(x + 465, y + 31, stamp, 22, anchor="rm")
    p.rect((x + 17, y + 63, x + 475, y + 195), 19, _WHITE, 4)
    tail = [(center - 30, y + 193), (center - 9, y + 218), (center + 8, y + 193)]
    p.poly(tail, _WHITE)
    p.line(tail, 4)
    if p.source:
        text = re.sub(r"[^\u0020-\u007e\u00b7\u2000-\u206f\u3000-\u303f\u3400-\u9fff\uff01-\uff60]", "", original)
        text = text.strip() or "……"
    else:
        text = f"#{index + 1}   /   {label}"
    size = 34 if len(text) <= 12 else 29
    lines = _bubble_lines(text, _font(p.source, size * 2), 842)
    for j, line in enumerate(lines):
        p.label(x + 246, y + 127 + (j - (len(lines) - 1) / 2) * 38, line, size)
    mood = _mood(original)
    p.rice(center, y + 317, 1.07, colors[label], mood, not flipped)
    listener = x + (102 if flipped else 390)
    p.rice(listener, y + 355, .65, colors[reaction], "ask" if index == 0 else
           (mood if mood in ("laugh", "shock", "cry") else "smile"), bool(flipped))
    mid = x + 246
    if mood in ("ask", "shock"):
        p.label(mid + (-44 if flipped else 44), y + 251, "?" if mood == "ask" else "!", 65)
    elif mood == "cry":
        for j in range(3):
            p.line([(mid - 12 + j * 12, y + 225), (mid - 20 + j * 12, y + 247)], 4)
    else:
        p.spark(mid, y + 252, 13, "#fff57d")
    p.spark(listener, y + 253, 11, _WHITE)
    for j in range(3):
        xx = x + (422 if flipped else 70)
        sign = 1 if flipped else -1
        p.line([(xx, y + 261 + j * 14), (xx + 17 * sign, y + 249 + j * 19)], 4)


def render(day, title, frames, variant=0):
    """返回 (PNG, 是否需在消息正文中附上对白)。缺字体时使用编号字幕。"""
    if len(frames) != 4:
        raise ValueError("四格需要四句对白。")
    source = _find_font()
    image = Image.new("RGB", (2080, 2160), _PAPER)
    p = _Pen(image, source)
    p.rect((24, 29, 88, 93), 18, "#f48862", 4)
    p.spark(56, 61, 20, _WHITE)
    p.label(108, 57, (myself.main() if len(myself.main()) == 2 else "群聊") + "剧场" if source else "BAIFAN", 46, anchor="lm")
    p.label(327, 62, title[:11] if source else "FOUR FRAMES", 29, anchor="lm")
    p.label(1013, 62, day.replace("-", " / "), 25, anchor="rm")
    labels = list(dict.fromkeys(row[0] for row in frames))
    colors = {label: _PALETTE[(i + variant) % len(_PALETTE)] for i, label in enumerate(labels)}
    for i, row in enumerate(frames):
        reaction = next((label for label in labels if label != row[0]), row[0])
        _panel(p, i, row, reaction, colors, variant)
    output = BytesIO()
    image = image.resize((1040, 1080), Image.Resampling.LANCZOS).quantize(colors=192, dither=Image.Dither.NONE)
    image.save(output, format="PNG")
    return output.getvalue(), not source
