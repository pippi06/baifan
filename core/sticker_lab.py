"""自创表情工坊。只用本机素材，独立于群聊表情库；没有定时器或发送入口。"""
from __future__ import annotations

import asyncio
import base64
from contextlib import closing, contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import secrets
import sqlite3
import unicodedata

from ..modules.paint import wardrobe_media as media


# 只有下列内置台词能用于自动制作。识别语气后不保存原话、QQ 号或群号。
# 每项依次为推荐配文、无中文字体时的替代配文、强调色和语气关键词。
_STYLES = {
    "开心": ("好耶！", "YAY!", "#ff9871", r"哈哈|笑死|好耶|太好了|开心|恭喜|嘿嘿|🥳|🤣"),
    "疑惑": ("啊？", "Huh?", "#84beeb", r"啥意思|什么意思|怎么回事|没看懂|为什么|疑惑|🤔"),
    "委屈": ("呜呜", "Sniff...", "#a597f5", r"委屈|呜呜|被欺负|🥹|😭"),
    "赞同": ("有道理", "Agreed!", "#68c6a8", r"有道理|好呀|没错|说得对|同意|收到|赞同|👍"),
    "震惊": ("真的假的", "WHAT?!", "#ffbb50", r"真的假的|震惊|居然|天哪|我去|😱"),
    "摆烂": ("先躺会儿", "Zzz...", "#a0b3f4", r"摆烂|躺平|不想动|好困|困死|😴"),
    "生气": ("气鼓鼓", "Grr!", "#ff807b", r"气死|过分了|生气|气鼓鼓|😠"),
    "得意": ("那当然", "Ta-da!", "#efbe51", r"那当然|哼哼|厉害吧|得意|😎"),
    "无语": ("我服了", "...", "#93b5cb", r"无语|我服了|行吧|🙄"),
    "拒绝": ("才不要", "Nope!", "#ef8faa", r"才不|别想|免谈|拒绝|不要了"),
}
_LIMIT = 80
_INK = "#382f3a"


def _url(blob, fmt="png"):
    return "data:image/" + fmt + ";base64," + base64.b64encode(blob).decode("ascii")


def _category(value):
    if type(value) is not str or value not in _STYLES:
        raise ValueError("请选择表情分类。")
    return value


def _caption(value):
    if type(value) is not str or len(value) > 20 or any(
        unicodedata.category(c).startswith("C") for c in value
    ):
        raise ValueError("配字限一行 20 个字以内。")
    return value.strip()


def _font_for(label, alternate):
    """不支持中文的极简容器用内置英文台词，自定义配字不默默替换为方块。"""
    from PIL import ImageFont

    candidates = (
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
        ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
        ("/System/Library/Fonts/PingFang.ttc", 0),
        ("msyhbd.ttc", 0), ("simhei.ttf", 0), ("DejaVuSans-Bold.ttf", 0),
    )
    for name, index in candidates:
        try:
            font = ImageFont.truetype(name, 42, index=index)
        except (OSError, ValueError):
            continue
        missing = bytes(font.getmask("\U0010ffff"))
        if all(ch.isspace() or bytes(font.getmask(ch)) != missing for ch in set(label)):
            return label, font
    if not label.isascii():
        if not alternate:
            raise ValueError("系统没有支持这段配字的字体。请安装思源黑体或 Noto Sans CJK。")
        label = alternate
    return label, ImageFont.load_default(size=42)


def _lettering(canvas, label, alternate, color):
    from PIL import ImageDraw, ImageFont

    label, font = _font_for(label, alternate)
    draw = ImageDraw.Draw(canvas)
    # 长配字上下两行，短句尽量放大。按实际墨迹边界居中，兼容不同字体的基线。
    rows = [label]
    if len(label) > 8 and font.getlength(label) > 380:
        k = (len(label) + 1) // 2
        rows = [label[:k], label[k:]]
    for size in range((76 if len(rows) == 2 else 130), 29, -4):
        if getattr(font, "path", None) and isinstance(font.path, str):
            candidate = font.font_variant(size=size)
        else:
            candidate = ImageFont.load_default(size=size)
        bounds = [draw.textbbox((0, 0), row, font=candidate) for row in rows]
        height = sum(b - t for l, t, r, b in bounds) + 14 * (len(rows) - 1)
        if height < 165 and max(r - l for l, t, r, b in bounds) <= 846:
            break
    y = 833 - height // 2
    for row, (l, t, r, b) in zip(rows, bounds):
        x = (960 - (r - l)) // 2 - l
        draw.text((x, y - t + 10), row, font=candidate, fill=color, stroke_width=13, stroke_fill=color)
        draw.text((x, y - t), row, font=candidate, fill=_INK, stroke_width=12, stroke_fill="white")
        y += b - t + 14
    return label


def _mascot(canvas, mood, color):
    """一团白饭和饭碗。用不同表情、手势、气泡和配色绘制内置套图。"""
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)

    def oval(x, y, w, h, fill, edge=None, width=14):
        draw.ellipse((x - w, y - h, x + w, y + h), fill=fill, outline=edge, width=width)

    def line(points, fill=_INK, width=20):
        draw.line(points, fill=fill, width=width, joint="curve")
        for x, y in (points[0], points[-1]):
            oval(x, y, width // 2, width // 2, fill)

    # 碗足和轮廓
    oval(480, 684, 207, 36, "#e9e5ea")
    draw.rounded_rectangle((350, 600, 610, 700), radius=42, fill=color, outline=_INK, width=15)
    oval(480, 386, 320, 280, color, _INK, 17)
    oval(480, 345, 332, 149, "#fffae9", _INK)
    # 米饭上沿
    clouds = [(303, 286, 142, 136), (410, 210, 130, 134), (563, 201, 132, 122),
              (663, 293, 139, 142), (480, 336, 298, 158)]
    for x, y, w, h in clouds:
        oval(x, y, w, h, _INK)
    for x, y, w, h in clouds:
        oval(x, y, w - 15, h - 15, "#fffdf5")
    line([(346, 205), (360, 189)], "#eedec0", 15)
    line([(514, 155), (542, 161)], "#eedec0", 15)
    line([(603, 205), (618, 222)], "#eedec0", 15)
    # 面颊、眼睛
    for x in (271, 689):
        oval(x, 377, 48, 25, "#ffb2a6")
    for sign in (-1, 1):
        x = 480 + sign * 128
        if mood in {"开心", "赞同", "摆烂"}:
            d = 1 if mood == "摆烂" else -1
            line([(x - 37, 320), (x, 320 + d * 25), (x + 37, 320)])
        elif mood in {"无语", "得意", "拒绝"}:
            line([(x - 36, 305), (x + 36, 305)])
            if mood != "无语":
                oval(x, 323, 17, 26, _INK)
        else:
            wide = mood in {"震惊", "委屈"}
            oval(x, 312, 46 if wide else 23, 51 if wide else 31, _INK)
            oval(x - 10, 298, 11, 11, "white")
            if mood == "委屈":
                oval(x + sign * 18, 380, 16, 42, "#73c8ee")
            if mood == "生气":
                line([(x - sign * 32, 274), (x + sign * 32, 246)])
    if mood in {"开心", "震惊"}:
        w = 61 if mood == "开心" else 34
        oval(480, 386, w, 52, "#8c4154", _INK, 11)
        oval(480, 403, w // 2, 16, "#ff9d9b")
    elif mood in {"生气", "疑惑", "拒绝", "委屈"}:
        line([(439, 392), (480, 368), (521, 392)], width=16)
    elif mood in {"赞同", "得意"}:
        draw.arc((419, 314, 541, 403), start=15, end=165, fill=_INK, width=17)
    else:
        line([(452, 378), (508, 378)], width=15)
    # 环形碗纹、双手
    draw.arc((194, 352, 766, 585), start=25, end=155, fill="#fff7e6", width=14)
    for sign in (-1, 1):
        y = 405 if mood in {"开心", "震惊", "赞同"} else 493
        x = 480 + sign * (314 if y == 405 else 257)
        oval(x, y, 70, 78, "#fffdf5", _INK, 14)
        line([(x, y - 21), (x + sign * 14, y - 32)], "#eedec0", 11)


def _render(mood, caption, raw=None):
    """处理时去除图片元信息，只将缩略图和最终合成图写入工坊。"""
    from PIL import Image, ImageDraw, ImageOps

    default, alternate, color, _ = _STYLES[mood]
    canvas = Image.new("RGBA", (960, 960))
    draw = ImageDraw.Draw(canvas)
    if raw:
        with Image.open(BytesIO(raw)) as source:
            portrait = ImageOps.contain(source.convert("RGBA"), (728, 654), Image.Resampling.LANCZOS)
        x, y = (960 - portrait.width) // 2, (742 - portrait.height) // 2
        frame = (x - 25, y - 25, x + portrait.width + 25, y + portrait.height + 25)
        draw.rounded_rectangle(frame, radius=68, fill=color, outline="white", width=10)
        mask = Image.new("L", portrait.size)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, portrait.width, portrait.height), radius=46, fill=255)
        canvas.paste(portrait, (x, y), mask=mask)
    else:
        _mascot(canvas, mood, color)
    # 强调线不会盖住参考图或配字。
    for x, y, r in ((92, 161, 57), (867, 553, 50), (842, 105, 32)):
        path = [(x, y-r), (x+r//3, y-r//3), (x+r, y), (x+r//3, y+r//3),
                (x, y+r), (x-r//3, y+r//3), (x-r, y), (x-r//3, y-r//3)]
        draw.polygon(path, fill=color, outline="white", width=6)
    text = _lettering(canvas, caption or default, "" if caption else alternate, color)
    tile = canvas.resize((480, 480), Image.Resampling.LANCZOS)
    image = BytesIO()
    tile.save(image, "PNG")
    thumb = Image.new("RGB", tile.size, "#faf8f6")
    thumb.paste(tile, mask=tile.getchannel("A"))
    small = BytesIO()
    thumb.resize((108, 108), Image.Resampling.LANCZOS).save(small, "JPEG", quality=81)
    return text, image.getvalue(), small.getvalue()


@contextmanager
def _open(path):
    """每次只打开当前档案的一次短事务，备份使用宿主已有的 SQLite 快照流程。"""
    for suffix in ("", "-wal", "-shm", "-journal"):
        file = path.with_name(path.name + suffix)
        if file.is_symlink() or file.exists() and (not file.is_file() or file.stat().st_nlink != 1):
            raise ValueError("表情档案位置异常。")
    if path.parent.is_symlink():
        raise ValueError("表情档案目录异常。")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("""CREATE TABLE IF NOT EXISTS stickers(
            id TEXT PRIMARY KEY, digest TEXT UNIQUE, caption TEXT, category TEXT, source TEXT,
            portrait TEXT, favorite INTEGER DEFAULT 0, approved INTEGER DEFAULT 0,
            pic BLOB NOT NULL, thumb BLOB NOT NULL)""")
        yield db


def _insert(db, mood, source, stamp, rendered, *, approved=False):
    caption, image, thumb = rendered
    digest = sha256(image).hexdigest()
    if db.execute("SELECT 1 FROM stickers WHERE digest=?", (digest,)).fetchone():
        return False
    if db.execute("SELECT count(*) FROM stickers").fetchone()[0] >= _LIMIT:
        raise ValueError(f"工坊最多保留 {_LIMIT} 张图，请先清理后再制作。")
    db.execute("""INSERT INTO stickers(id,digest,caption,category,source,portrait,approved,pic,thumb)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
               (secrets.token_hex(12), digest, caption, mood, source, stamp, int(approved), image, thumb))
    return True


def _view(db, stamp, message="", image=None):
    items = []
    if db is not None:
        for r in db.execute("""SELECT id,caption,category,favorite,approved,source,portrait,thumb
                               FROM stickers ORDER BY rowid DESC LIMIT ?""", (_LIMIT,)):
            usable = not r["portrait"] or stamp == r["portrait"]
            items.append(dict(id=r["id"], caption=r["caption"], category=r["category"],
                              favorite=bool(r["favorite"]), permission=bool(r["approved"]),
                              approved=bool(r["approved"]) and usable,
                              source=r["source"], thumb=_url(r["thumb"], "jpeg"), available=usable))
    result = dict(items=items, categories=list(_STYLES), portrait=bool(stamp), message=message)
    if image is not None:
        result["image"] = _url(image)
    return result


def _manage(path, stamp, data, tiles):
    action = data.get("action", "get")
    if action == "get" and not path.exists():
        return _view(None, stamp)
    if action not in ("get", "create", "favorite", "approve", "category", "delete", "image"):
        raise ValueError("未知的表情工坊操作。")
    if action not in ("get", "create") and not path.exists():
        raise ValueError("找不到这张表情，请刷新。")
    with _open(path) as db:
        message = ""
        preview = None
        if action == "create":
            db.execute("BEGIN IMMEDIATE")
            count = sum(_insert(db, mood, data.get("source", "builtin"), origin, result)
                        for mood, origin, result in tiles)
            message = f"已制作 {count} 张，审核通过后可供主动分享。" if count else "图库已有相同表情。"
        elif action != "get":
            key = data.get("id")
            if type(key) is not str or not re.fullmatch("[0-9a-f]{24}", key):
                raise ValueError("请选择一张有效表情。")
            db.execute("BEGIN" if action == "image" else "BEGIN IMMEDIATE")
            row = db.execute("SELECT portrait,pic FROM stickers WHERE id=?", (key,)).fetchone()
            if not row:
                raise ValueError("找不到这张表情，请刷新。")
            if action == "image":
                preview = row["pic"]
            elif action == "delete":
                db.execute("DELETE FROM stickers WHERE id=?", (key,))
                message = "已从工坊删除。"
            elif action == "category":
                mood = _category(data.get("category"))
                db.execute("UPDATE stickers SET category=? WHERE id=?", (mood, key))
                message = "分类已更新。"
            else:
                value = data.get("value")
                if type(value) is not bool:
                    raise ValueError("请明确选择开启或关闭。")
                if action == "approve" and value and row["portrait"] and row["portrait"] != stamp:
                    raise ValueError("原来的公开形象已停用，这张图不能用于自动分享。")
                sql = ("UPDATE stickers SET favorite=? WHERE id=?" if action == "favorite"
                       else "UPDATE stickers SET approved=? WHERE id=?")
                db.execute(sql, (int(value), key))
                message = "收藏状态已更新。" if action == "favorite" else "分享许可已更新。"
        return _view(db, stamp, message, preview)


def _select(path, mood, stamp):
    if not path.exists():
        return None
    with _open(path) as db:
        row = db.execute("""SELECT pic,portrait FROM stickers WHERE category=? AND approved=1
                            AND (portrait='' OR portrait=?) ORDER BY favorite DESC,random() LIMIT 1""",
                         (mood, stamp)).fetchone()
        if row:
            return row["pic"], row["portrait"]
        # 此类别有未批准的作品时，不能通过重新绘制绕过审核。
        if db.execute("SELECT 1 FROM stickers WHERE category=?", (mood,)).fetchone():
            return False
        return None


def _auto_create(path, mood, rendered):
    with _open(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM stickers WHERE category=?", (mood,)).fetchone():
            return None
        return rendered[1] if _insert(db, mood, "builtin", "", rendered, approved=True) else None


def _make(data, portrait_path, stamp):
    mood = _category(data.get("category", "开心"))
    caption = _caption(data.get("caption", ""))
    batch = data.get("batch", False)
    if type(batch) is not bool:
        raise ValueError("请选择单张或套图。")
    source = data.get("source", "builtin")
    if source == "portrait":
        if not portrait_path:
            raise ValueError("请先在形象库启用允许 QQ 使用的公开形象。")
        raw = media.normalize(media.read_image(portrait_path))
    elif source == "upload":
        raw = media.upload(data.get("image"))
    elif source == "builtin":
        raw = None
    else:
        raise ValueError("请选择内置形象、公开形象或本地图片。")
    moods = [mood]
    if batch:
        moods = list(dict.fromkeys([mood, *_STYLES]))[:6]
    return [(key, stamp if source == "portrait" else "", _render(key, caption if key == mood else "", raw))
            for key in moods]


class StickerLab:
    """主动分享的总开关、会话范围、频率限制及发送均由调用方管理。"""

    def __init__(self, owner):
        self.owner = owner
        self._lock = asyncio.Lock()

    def _profile(self):
        brain = self.owner.brain
        if brain is None or getattr(self.owner, "_stopping", False):
            raise ValueError("当前账号正在切换，请稍后重试。")
        return brain, Path(brain.data_dir) / "sticker_lab.sqlite3"

    def _portrait(self):
        paint = getattr(self.owner, "modules", {}).get("paint")
        if paint is not None:
            try:
                paths, stamp, _, _ = paint.studio.wardrobe.qq_portrait()
                if paths and stamp:
                    return paths[0], stamp
            except (AttributeError, OSError, ValueError):
                pass
        return None, ""

    async def handle(self, data):
        if not isinstance(data, dict):
            raise ValueError("请核对表情工坊参数。")
        brain, path = self._profile()
        async with self._lock:
            portrait, stamp = await asyncio.to_thread(self._portrait)
            tiles = None
            if data.get("action") == "create":
                tiles = await asyncio.to_thread(_make, data, portrait, stamp)
                if data.get("source") == "portrait" and (await asyncio.to_thread(self._portrait))[1] != stamp:
                    raise ValueError("公开形象已经更换，请重新制作。")
            if self._profile()[0] is not brain:
                raise ValueError("账号已切换，请刷新。")
            try:
                result = await asyncio.to_thread(_manage, path, stamp, data, tiles)
            except (sqlite3.Error, OSError):
                raise ValueError("无法读写工坊档案，请检查存储空间与权限。") from None
            if self._profile()[0] is not brain:
                raise ValueError("账号已切换，请刷新。")
            return result

    async def pick(self, event, *, text, generate=False, allowed=None):
        """无明确许可时不打开库、不取形象、不绘图。已获许可也只返回图像字节。"""
        if not callable(allowed) or allowed() is not True or not isinstance(text, str):
            return None
        mood = next((key for key, (_, _, _, pattern) in _STYLES.items() if re.search(pattern, text[:1200])), None)
        if not mood:
            return None
        try:
            brain, path = self._profile()
            async with self._lock:
                if not allowed() or self._profile()[0] is not brain:
                    return None
                _, stamp = await asyncio.to_thread(self._portrait)
                choice = await asyncio.to_thread(_select, path, mood, stamp)
                if choice:
                    image, origin = choice
                    if origin and (await asyncio.to_thread(self._portrait))[1] != origin:
                        return None
                elif choice is None and generate is True and allowed() is True:
                    rendered = await asyncio.to_thread(_render, mood, "")
                    if allowed() is not True or self._profile()[0] is not brain:
                        return None
                    image = await asyncio.to_thread(_auto_create, path, mood, rendered)
                else:
                    return None
                return image if self._profile()[0] is brain and allowed() is True else None
        except (ValueError, OSError, sqlite3.Error, ImportError):
            # 工坊离线不阻断聊天。
            return None
