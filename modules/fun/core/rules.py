"""娱乐中心。未单独保存的群继续读取原抽卡和播报设置。"""

from __future__ import annotations

import base64
import io
import json
import math
from datetime import datetime
from decimal import Decimal

from .fun import DEFAULT_POOL, parse_pool

FLAGS = (
    "enabled",
    "rank",
    "quote",
    "gacha",
    "signin",
    "fortune",
    "game",
    "music",
    "roast",
    "report",
    "review",
)
LIMITS = {"cooldown": (0, 86400), "min_count": (1, 100000), "report_every": (1, 365), "pity": (0, 10000)}
DATES = ("quiet_start", "quiet_end", "opens", "closes")
KEYS = set(FLAGS) | set(LIMITS) | set(DATES) | {"cards"}
PREFIX = "fun:v1:"


def defaults(app):
    legacy = parse_pool(str(app.c("gacha", "pool", DEFAULT_POOL)))
    weights = [w for _, w in legacy]
    if not math.isfinite(sum(weights)):
        legacy = parse_pool(DEFAULT_POOL)
    total = sum(w for _, w in legacy)
    cards = [dict(name=n, rarity=n[:8], chance=round(w / total * 100, 4), image="") for n, w in legacy]
    cards[-1]["chance"] = round(100 - sum(x["chance"] for x in cards[:-1]), 4)
    return {
        **dict.fromkeys(FLAGS, True),
        "review": False,
        **dict.fromkeys(DATES, ""),
        "pity": max(app.ci("gacha", "pity", 80), 0),
        "cooldown": 0,
        "min_count": 1,
        "report_every": 1,
        "cards": cards,
    }


def _thumbnail(value):
    """只接受图片本身。卡面始终去掉原图中的 GPS、绘图提示等元数据。"""
    if not isinstance(value, str) or len(value) > 45 * 1366 + 40:
        raise ValueError("单张卡面不能超过 45 KiB。")
    if not value:
        return ""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise ValueError("缺少 Pillow，请安装后再上传卡面。") from None
    try:
        meta, encoded = value.split(",", 1)
        blob = base64.b64decode(encoded, validate=True)
        if len(blob) > 45 * 1024:
            raise ValueError
        with Image.open(io.BytesIO(blob), formats=("JPEG", "PNG", "WEBP")) as im:
            if (
                meta != f"data:image/{im.format.lower()};base64"
                or max(im.size) > 2048
                or getattr(im, "is_animated", False)
            ):
                raise ValueError
            thumb = ImageOps.exif_transpose(im).convert("RGB")
            thumb.thumbnail((260, 320))
            thumb.info.clear()
            out = io.BytesIO()
            thumb.save(out, format="JPEG", quality=80, optimize=True)
    except Exception:
        raise ValueError("请选择不超过 45 KiB、边长不超过 2048 的静态 JPEG、PNG 或 WebP 卡面。") from None
    raw = out.getvalue()
    if len(raw) > 45 * 1024:
        raise ValueError("卡面压缩后仍过大，请换用小图。")
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


def validate(data, previous=None):
    if (
        type(data) is not dict
        or set(data) != KEYS
        or any(type(data[k]) is not bool for k in FLAGS)
        or any(type(data[k]) is not int or not lo <= data[k] <= hi for k, (lo, hi) in LIMITS.items())
    ):
        raise ValueError("请检查开关、冷却、门槛、播报间隔与保底次数。")
    for k in DATES:
        value = data[k]
        if value == "":
            continue
        fmt = "%H:%M" if k.startswith("quiet") else "%Y-%m-%dT%H:%M"
        try:
            if not isinstance(value, str) or datetime.strptime(value, fmt).strftime(fmt) != value:
                raise ValueError
        except ValueError:
            raise ValueError("静默时间或卡池开放日期格式有误。") from None
    a, b = data["quiet_start"], data["quiet_end"]
    if bool(a) != bool(b) or (a and a == b):
        raise ValueError("静默时段请留空或填入两个不同的时间。")
    if data["opens"] and data["closes"] and data["opens"] >= data["closes"]:
        raise ValueError("卡池结束时间须晚于开放时间。")
    cards = data["cards"]
    if type(cards) is not list or not 2 <= len(cards) <= 20:
        raise ValueError("卡池需要 2 至 20 张卡。")
    total, used, rows = Decimal(0), set(), []
    existing = {c["image"] for c in previous["cards"]} if previous else set()
    for card in cards:
        if type(card) is not dict or set(card) != {"name", "rarity", "chance", "image"}:
            raise ValueError("卡片项目缺失，请刷新重试。")
        for k, n in (("name", 20), ("rarity", 8)):
            v = card[k]
            if type(v) is not str or not 1 <= len(v) <= n or v != v.strip() or not v.isprintable():
                raise ValueError("请填写卡名（最多 20 字）和稀有度（最多 8 字），不留首尾空格。")
        if card["name"] in used:
            raise ValueError("同一卡池的卡名不能重复。")
        used.add(card["name"])
        p = card["chance"]
        if type(p) not in (float, int) or not 0 < p <= 100 or Decimal(str(p)).as_tuple().exponent < -4:
            raise ValueError("每张卡的概率必须大于零，最多保留 4 位小数。")
        total += Decimal(str(p))
        # 保留已处理的 JPEG，防止反复保存损伤画质。
        img = card["image"]
        if not isinstance(img, str) or img not in existing:
            img = _thumbnail(img)
        rows.append(dict(card, image=img))
    if total != 100:
        raise ValueError("全部卡片概率之和必须是 100%。")
    if sum(len(c["image"].partition(",")[2]) for c in rows) > 450 * 1024 * 4 // 3:
        raise ValueError("卡面合计不可超过 450 KiB。")
    return dict(data, cards=rows)


def load(db):
    groups = {}
    for key, value in db.kv_prefix(PREFIX).items():
        try:
            data = json.loads(value)
            groups[key[len(PREFIX) :]] = validate(data, previous=data)
        except (TypeError, KeyError, ValueError, IndexError):
            # 已有记录损坏时不意外恢复主动播放、抽卡等行为。管理员可重新保存。
            groups[key[len(PREFIX) :]] = {"enabled": False}
    return groups


def quiet(settings, now):
    start, end = settings["quiet_start"], settings["quiet_end"]
    t = now.strftime("%H:%M")
    return bool(start and (start <= t < end if start < end else t >= start or t < end))


def sheet(cards, counts):
    """图鉴只展示已拥有的卡面，每格编号与文字顺序一致。"""
    if not any(c["image"] and counts.get(c["name"]) for c in cards):
        return ""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        raise ValueError("缺少 Pillow，请安装后再生成图鉴。") from None

    cols = min(4, len(cards))
    im = Image.new("RGB", (180 * cols, 215 * ((len(cards) + cols - 1) // cols)), "#f2f5fb")
    draw = ImageDraw.Draw(im)
    for i, card in enumerate(cards):
        x, y = (i % cols) * 180, (i // cols) * 215
        count, src = counts.get(card["name"], 0), card["image"]
        if count and src:
            with Image.open(io.BytesIO(base64.b64decode(src.split(",")[1]))) as art:
                art.thumbnail((170, 184))
                im.paste(art, (x + (180 - art.width) // 2, y + (190 - art.height) // 2))
        else:
            draw.rounded_rectangle((x + 5, y + 4, x + 175, y + 187), 12, fill="#dce3f2")
            draw.text((x + 86, y + 90), "-" if count else "?", fill="#526894")
        draw.text((x + 10, y + 194), f"#{i + 1}    x{count}", fill="#212838")
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=88)
    return base64.b64encode(out.getvalue()).decode("ascii")
