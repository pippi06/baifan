"""白饭画图工作室。形象、当天搭配与参考资料随当前机器人档案保存。"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import unicodedata

from ...panel.common import redact
from . import wardrobe_media as media
from .core import scene
from .portrait import WHO

_LOCK = threading.RLock()
_KINDS = ("outfits", "scenes", "styles", "prompts")
_USES = ("look", "style", "scene", "edit")
_ACTIONS = {
    "closet_save": {"look", "style", "today", "life"},
    "closet_restore": {"id"},
    "item_save": {"kind", "id", "name", "text"},
    "item_remove": {"kind", "id"},
    "ref_save": {"id", "name", "use", "scope", "image"},
    "ref_remove": {"id"},
    "portrait_save": {"id", "name", "ids", "qq", "lock", "qq_style", "activate"},
    "portrait_switch": {"id"},
    "portrait_remove": {"id"},
}
_HHMM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_ID = re.compile("[A-Za-z0-9_-]{1,128}")
_FILE = re.compile(r"[0-9a-f]{32}\.(?:png|jpg|webp)")
_SEED = {
    "outfits": [
        ("daily", "日常", "米白色针织衫，浅蓝牛仔裤，白色帆布鞋"),
        ("home", "居家", "宽松的浅灰色棉质家居服，柔软拖鞋"),
        ("sport", "运动", "薄荷绿色运动外套，黑色运动长裤，跑鞋"),
        ("winter", "冬装", "驼色大衣，格纹围巾，深色短靴"),
    ],
    "scenes": [
        ("room", "卧室", "窗边的小书桌，床头亮着一盏暖黄小灯"),
        ("street", "街道", "树荫下的街道，两旁是低矮的小店"),
        ("coffee", "咖啡馆", "咖啡馆的临窗木桌，桌上放着陶瓷杯"),
    ],
    "styles": [
        ("natural", "写实", "写实摄影，细腻的自然光影，真实的材质"),
        ("anime", "二次元", "日系动画风格，清晰线条，明快的色块"),
        ("art", "插画", "手绘插画，柔和的色彩与纸张纹理"),
        ("phone", "手机随拍", "手机抓拍，自然构图，保留现场光线"),
    ],
    "prompts": [],
}
_STYLE_TEXT = {key: text for key, _, text in _SEED["styles"]}
_PHOTO_FACE = "人物面部采用真实颅骨结构和自然五官比例，眼裂、虹膜与眼睑比例协调，鼻梁、颧骨和下颌有自然起伏。保留细微肤质、面部明暗与自然表情，发根、发际线与碎发自然衔接，避免放大眼睛、塑料磨皮和整片假发感"
_REAL_IDENTITY = "参考图只用于确认人物身份。插画角色按真人 Cosplay 摄影还原，保留发色、发型、瞳色和原有物种特征（耳、角、鳍、尾等），不增加原图没有的特征。将插画五官转换为真人比例，不照搬夸张的眼睛大小或扁平脸型。若主图已是真人，保留其自然面貌。服装、姿态、表情和场景按本次描述"
_STYLE_RENDER = {
    "natural": ("按真实相机拍摄的真人与实景呈现，采用自然人体比例、真实皮肤纹理与独立发丝，"
                "光影遵循物理规律，衣料与环境有真实质感。不要动画、漫画、插画、描边或卡通渲染"),
    "anime": "采用二次元角色造型和动画上色，不转为真人摄影",
    "art": "以绘画笔触和插画材质表现，不转为真人摄影",
    "phone": "采用真实手机摄影的光影、质感与自然透视，不使用动画或插画渲染",
}


def _require(ok, message="请核对形象库参数。"):
    if not ok:
        raise ValueError(message)


def _text(value, limit, label, *, blank=False, multiline=False):
    _require(type(value) is str and len(value) <= limit, f"{label}最多 {limit} 字。")
    value = value.strip()
    _require(blank or value, f"请填写{label}。")
    _require(not any(unicodedata.category(c) in ("Cc", "Cs") and not (multiline and c in "\r\n\t")
                     for c in value) and redact(value) == value, f"{label}中请勿填写控制字符或密钥。")
    return value


def _id(value, blank=False):
    _require(type(value) is str and ((blank and not value) or _ID.fullmatch(value)), "请选择有效的资料。")
    return value


def _find(rows, key):
    _id(key)
    match = next((r for r in rows if r["id"] == key), None)
    _require(match, "资料已变动或移除，请刷新后重新选择。")
    return match


def _key():
    return secrets.token_hex(16)


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _date(now):
    return now.date().isoformat()


def _json(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _conversation(uid, gid):
    owner = str(gid or uid or "")
    return ("g:" if gid else "p:") + _id(owner)


def _life_values(values):
    _require(type(values) is dict and set(values) <= {"mode", "city", "weather", "weather_ts", "at"})
    _require(values.get("mode") in ("manual", "draft", "auto"), "请选择生活照模式。")
    _require(isinstance(values.get("at"), str) and _HHMM.fullmatch(values["at"]), "生活照时间请用 24 小时制，例如 14:30。")
    return dict(mode=values["mode"], at=values["at"],
                weather=_text(values.get("weather"), 100, "模拟天气", blank=True),
                city=_text(values.get("city"), 40, "设定城市", blank=True))


def _portrait_refs(data, ids, qq):
    """组合只引用当前档案的形象素材。第一张为主图，顺序始终由管理员指定。"""
    _require(type(qq) is bool, "请确认是否允许 QQ 自拍使用这套形象。")
    _require(type(ids) is list and 1 <= len(ids) <= 3, "请选择一张主参考和最多两张辅助图。")
    _require(len({_id(key) for key in ids}) == len(ids), "主参考和辅助图不能重复。")
    rows = []
    for key in ids:
        _require(key != "legacy", "原会话的 QQ 形象图不能加入专属形象。")
        row = _find(data["refs"], key)
        _require(row["use"] == "look", "请将参考图用途设为形象后再加入组合。")
        _require(not qq or row["scope"] == "public", "QQ 自拍只能使用全部允许公开的形象图。")
        rows.append(row)
    return rows


def _style_row(data, key):
    """QQ 保留空值供旧组合沿用，@default 显式应用文字画风；其余必须是同档案的画风。"""
    _require(type(key) is str, "请选择有效的 QQ 自拍画风。")
    if key in ("", "@default"):
        return None
    return _find(data["styles"], key)


def _portrait(data):
    key = data["active_portrait"]
    if not key:
        return {"id": "", "ids": [], "qq": False}
    row = _find(data["portraits"], key)
    return {"id": key, "ids": list(row["ids"]), "qq": row["qq"], "lock": row["lock"],
            "qq_style": row["qq_style"]}


def _portrait_stamp(data, current):
    if not current["id"]:
        return ""
    rows = _portrait_refs(data, current["ids"], current["qq"])
    # 自主付费授权保留 1.6.2 的签名格式。QQ 专用画风不改变私人生活照的输入。
    binding = {k: current[k] for k in ("id", "ids", "qq", "lock")}
    return _hash(_json([binding, [(r["sha"], r["scope"]) for r in rows]]))


def _bound(data, key):
    # 停用时仍保留引用，防止将来切换回去时出现未经确认的新图片。
    return any(key in row["ids"] for row in data["portraits"])


def _check(data):
    """持久化数据不接受调用方传入的路径、权限枚举或未知版本。"""
    _require(type(data) is dict and type(data["version"]) is int and data["version"] == 4)
    _require(set(data) == {"version", "look", "style", "history", "refs", "legacy",
                            "today", "date", "life", "stamp", "portraits", "active_portrait", *_KINDS})
    for name in ("look", "style"):
        if data[name] is not None:
            _text(data[name], 1600, "形象或画风", blank=True, multiline=True)
    _life_values(data["life"])
    _require(type(data["life"]["weather_ts"]) is int)
    _require(isinstance(data["date"], str))
    for kind in _KINDS + ("history", "refs"):
        rows = data[kind]
        _require(type(rows) is list and len(rows) <= {"history": 12, "refs": 40}.get(kind, 60))
        _require(len({_id(item["id"]) for item in rows}) == len(rows))
        for row in rows:
            if kind == "history":
                _require(set(row) == {"id", "ts", "look", "style"} and type(row["ts"]) is int)
                for name in ("look", "style"):
                    _text(row[name], 1600, "历史文案", blank=True, multiline=True)
            elif kind in _KINDS:
                _require(set(row) == {"id", "name", "text"})
                _text(row["name"], 32, "名称")
                _text(row["text"], 2000, "描述", multiline=True)
            else:
                _require(set(row) == {"id", "name", "use", "scope", "origin", "file", "sha"})
                _require(row["id"] != "legacy" and _FILE.fullmatch(row["file"]) and
                         row["scope"] in ("public", "private") and row["use"] in _USES and
                         re.fullmatch("[0-9a-f]{64}", row["sha"]))
                _text(row["name"], 32, "参考图名称")
                _id(row["origin"], blank=True)
    portraits = data["portraits"]
    _require(type(portraits) is list and len(portraits) <= 12)
    _require(len({_id(row["id"]) for row in portraits}) == len(portraits))
    _require(len({_text(row["name"], 32, "组合名称") for row in portraits}) == len(portraits))
    for row in portraits:
        _require(set(row) == {"id", "name", "ids", "qq", "lock", "qq_style"} and type(row["lock"]) is bool)
        _style_row(data, row["qq_style"])
        _portrait_refs(data, row["ids"], row["qq"])
    if _id(data["active_portrait"], blank=True):
        _find(portraits, data["active_portrait"])
    if data["today"]:
        _find(data["outfits"], data["today"])
    else:
        _require(data["today"] == "")
    old = data["legacy"]
    if old is not None:
        _id(old.get("origin", ""), blank=True)
        _require(set(old) <= {"name", "owner", "sha", "origin"} and
                 re.fullmatch(r"(?:panel|old|[pg]:[A-Za-z0-9_-]{1,128})", old["owner"]) and
                 re.fullmatch("[0-9a-f]{64}", old["sha"]))
        _text(old["name"], 32, "参考图名称")


class Wardrobe:
    def __init__(self, paint):
        self.paint = paint
        self.root = Path(paint.data_dir)
        self.path = self.root / "wardrobe.json"
        self.files = self.root / "references"

    def _fallback(self):
        from .main import DEFAULT_STYLE
        return {key: redact(self.paint.c("self", key, default))[:1600]
                for key, default in (("look", ""), ("style", DEFAULT_STYLE))}

    def _old_file(self):
        """只认旧版可能保存的几种文件，目录外的链接不能当图片用。"""
        for name in ("look.gif", "look.jpeg", "look.jpg", "look.png", "look.webp"):
            path = self.root / name
            if path.is_file() and not path.is_symlink():
                return path
        return None

    def _load(self):
        try:
            _require(not self.path.is_symlink() and not self.files.is_symlink())
            if self.path.exists():
                _require(self.path.stat().st_size <= 3 * 1024 * 1024)
                data = json.loads(self.path.read_bytes())
                # 查看旧档不写盘，绝不把已有私图或原 QQ 会话形象自动标成可共享。
                _require(type(data) is dict and type(data.get("version")) is int)
                if data["version"] == 1:
                    _require("portraits" not in data and "active_portrait" not in data)
                    data.update(version=3, portraits=[], active_portrait="")
                elif data["version"] == 2:
                    # 1.6.1 组合内没有锁定字段。仅补形象锁，原有授权照旧。
                    _require(type(data["portraits"]) is list and len(data["portraits"]) <= 12)
                    for row in data["portraits"]:
                        _require(type(row) is dict and "lock" not in row)
                        row["lock"] = True
                    data["version"] = 3
                if data["version"] == 3:
                    _require(type(data["portraits"]) is list and len(data["portraits"]) <= 12)
                    for row in data["portraits"]:
                        _require(type(row) is dict and "qq_style" not in row)
                        row["qq_style"] = ""
                    data["version"] = 4
                _check(data)
            else:
                data = {kind: [dict(id=key, name=name, text=text) for key, name, text in items]
                        for kind, items in _SEED.items()}
                data.update(version=4, stamp="", look=None, style=None, refs=[], history=[],
                            portraits=[], active_portrait="",
                            life=dict(mode="manual", city="", weather="", weather_ts=0, at="14:30"),
                            today="", date="", legacy=None)
            old = self._old_file()
            fingerprint = None
            if old:
                stat = old.stat()
                fingerprint = (old.name, stat.st_size, stat.st_mtime_ns, stat.st_ino)
            config = self._fallback()
            today = _date(self.paint.now())
            rev = _hash(_json([data, config, today, fingerprint]))
            return data, rev
        except (ValueError, AttributeError, TypeError, KeyError, OSError, OverflowError, RecursionError):
            raise ValueError("形象资料无法核对，请检查原文件或恢复备份。") from None

    def _current(self, rev):
        data, current = self._load()
        _require(rev == current, "形象资料已更新，请刷新后再操作。")
        return data

    def _write(self, data):
        _check(data)
        data["stamp"] = _key()
        if not data["portraits"]:
            # 无新组合时继续兼容 1.6.0 的文件格式，旧版也能识别原有资料。
            data = dict(data, version=1)
            del data["portraits"], data["active_portrait"]
        elif not any(row["qq_style"] for row in data["portraits"]):
            # 仅在设置独立 QQ 画风时使用版本 4，其他档案继续使用旧版可读的文件。
            version = 2 if all(row["lock"] for row in data["portraits"]) else 3
            skip = {"qq_style", "lock"} if version == 2 else {"qq_style"}
            rows = [{k: v for k, v in row.items() if k not in skip} for row in data["portraits"]]
            data = dict(data, version=version, portraits=rows)
        media.put(self.path, _json(data))

    def _face(self, data):
        defaults = self._fallback()
        return {k: defaults[k] if data[k] is None else data[k] for k in ("look", "style")}

    def _change_face(self, data, changes):
        previous = self._face(data)
        new = {k: _text(changes[k], 1600, "形象或画风", blank=True, multiline=True)
               for k in previous if k in changes and changes[k] != previous[k]}
        if new:
            data["history"].insert(0, dict(id=_key(), ts=int(self.paint.now().timestamp()), **previous))
            del data["history"][12:]
            data.update(new)

    def _save(self, data, changes):
        now = self.paint.now()
        self._change_face(data, changes)
        if "today" in changes:
            selected = _id(changes["today"], blank=True)
            if selected:
                _find(data["outfits"], selected)
            data.update(today=selected, date=_date(now) if selected else "")
        if "life" in changes:
            old, incoming = data["life"], changes["life"]
            _require(type(incoming) is dict)
            life = _life_values({**old, **incoming})
            updated = old["weather_ts"]
            if "weather" not in incoming and (not self._weather_current(data) or old["city"] != life["city"]):
                life["weather"] = ""
                updated = 0
            elif "weather" in incoming:
                updated = int(now.timestamp()) if life["weather"] else 0
            data["life"] = dict(**life, weather_ts=updated)

    def _item(self, data, args, remove):
        kind = args.get("kind")
        _require(kind in _KINDS, "请选择衣柜、场景、画风或常用描述。")
        rows = data[kind]
        key = _id(args.get("id", ""), blank=not remove)
        row = _find(rows, key) if key else None
        if remove:
            if kind == "styles":
                _require(not any(p["qq_style"] == key for p in data["portraits"]),
                         "画风仍用于 QQ 自拍，请先在所有形象组合中更换。")
            rows.remove(row)
            if kind == "outfits" and data["today"] == key:
                data.update(today="", date="")
            return
        name = _text(args.get("name"), 32, "名称")
        text = _text(args.get("text"), 2000, "描述", multiline=True)
        _require(not any(r is not row and r["name"] == name for r in rows), "这组里已经有这个名称了。")
        if row:
            row.update(name=name, text=text)
        else:
            _require(len(rows) < 60, "每类最多保留 60 条，请先移除不再使用的资料。")
            rows.append(dict(id=_key(), name=name, text=text))

    def _today(self, data):
        return data["today"] if data["date"] == _date(self.paint.now()) else ""

    def _change_portrait(self, data, action, args):
        rows = data["portraits"]
        key = _id(args.get("id", ""), blank=action != "portrait_remove")
        row = _find(rows, key) if key else None
        if action == "portrait_remove":
            _require(data["active_portrait"] != key, "请先停用这套形象，再删除组合。")
            rows.remove(row)
            return
        if action == "portrait_switch":
            _require("id" in args, "请选择要切换的组合。")
            if row:
                for ref in row["ids"]:
                    self._ref_path(data, ref, row["qq"])
            data["active_portrait"] = key
            return
        name = _text(args.get("name"), 32, "组合名称")
        ids, qq, activate = args.get("ids"), args.get("qq"), args.get("activate")
        locked = args.get("lock", row["lock"] if row else True)
        qq_style = args.get("qq_style", row["qq_style"] if row else "")
        _style_row(data, qq_style)
        _require(type(locked) is bool, "请确认是否锁定形象。")
        _require(type(activate) is bool, "请确认是否启用这套形象。")
        _require(row or len(rows) < 12, "最多保留 12 套形象，请先移除不再使用的组合。")
        _require(not any(p is not row and p["name"] == name for p in rows), "已有同名形象组合。")
        for ref in _portrait_refs(data, ids, qq):
            self._ref_path(data, ref["id"], qq)
        if row is None:
            row = {"id": _key()}
            rows.append(row)
        row.update(name=name, ids=list(ids), qq=qq, lock=locked, qq_style=qq_style)
        if activate:
            data["active_portrait"] = row["id"]
        elif data["active_portrait"] == row["id"]:
            data["active_portrait"] = ""

    def portrait_stamp(self) -> str:
        """授权随启用组合、锁定、图片内容、主辅次序或范围变化，不随穿搭、日期变动。"""
        with _LOCK:
            data, _ = self._load()
            return _portrait_stamp(data, _portrait(data))

    def _qq_selection(self, data, current):
        key = current["qq_style"]
        row = _style_row(data, key)
        if row:
            name, text = row["name"], row["text"]
        elif key == "@default" or not current["lock"]:
            text = self._face(data)["style"]
            name = "默认画风" if text or key else "未指定"
        else:
            name, text = "跟随主图", ""
        stamp = _hash(_json([_portrait_stamp(data, current), key, name, text]))
        return dict(stamp=stamp, style_id=key, style_name=name, style_text=text)

    def qq_snapshot(self):
        """只返回当前档案中已授权的组合。主图、顺序、画风原文与重验签名来自同一次读取。"""
        with _LOCK:
            data, _ = self._load()
            current = _portrait(data)
            if not current["qq"]:
                return dict(paths=[], stamp="", ids=[], locked=False, style_id="", style_name="", style_text="")
            paths = [self._ref_path(data, key, True) for key in current["ids"]]
            return dict(paths=paths, ids=current["ids"], locked=current["lock"], **self._qq_selection(data, current))

    def qq_stamp(self):
        with _LOCK:
            data, _ = self._load()
            current = _portrait(data)
            return self._qq_selection(data, current)["stamp"] if current["qq"] else ""

    def qq_portrait(self) -> tuple[list[Path], str, list[str], bool]:
        """同一次读取中取得已授权的图片、指纹、顺序和锁定状态，避免切换组合时串图。"""
        with _LOCK:
            data, _ = self._load()
            current = _portrait(data)
            if not current["qq"]:
                return [], "", [], False
            paths = [self._ref_path(data, key, True) for key in current["ids"]]
            return paths, _portrait_stamp(data, current), current["ids"], current["lock"]

    def portrait_paths(self) -> list[Path]:
        return self.qq_portrait()[0]

    @staticmethod
    def realistic_style(style_id, text):
        """只有原版写实预设及一次性写实请求采用真人映射。"""
        return style_id == "natural" and (not text.strip() or text.strip().rstrip("。.") == _STYLE_TEXT["natural"])

    @staticmethod
    def style_hint(style_id, text, *, person=False, legacy=False):
        """QQ 与画布共用渲染约束。内置条目可以编辑，改过的描述优先于最初的 ID。"""
        _require(type(style_id) is str and type(text) is str)
        preset = _STYLE_TEXT.get(style_id)
        text = (text.strip() or preset or "").rstrip("。.")
        if not text:
            return ""
        hint = "本次画风以文字指定为准，" + text
        if preset and text == preset:
            hint += "。" + _STYLE_RENDER[style_id]
            if style_id == "natural" and person:
                if legacy:
                    hint += "。" + _REAL_IDENTITY
                hint += "。" + _PHOTO_FACE
        return hint

    @staticmethod
    def portrait_hint(count: int, locked=True, custom_style=False, *, realistic=False) -> str:
        _require(type(count) is int and 1 <= count <= 3, "形象图片数量不正确。")
        _require(type(locked) is bool and type(custom_style) is bool)
        helper = ("", "第2张图辅助确认同一形象，", "第2至3张图辅助确认同一形象，")[count - 1]
        lead = f"第1张图是{WHO}的主参考，" + helper
        anatomy = "。主图里有耳、角、尾、翅膀这类特征的，按原图的样子和数量画，没有就不加，近景裁切时可留在画外"
        if realistic:
            return lead + ("形象锁定：" if locked else "") + _REAL_IDENTITY + anatomy
        if not locked:
            return lead + "只参考外貌特征，穿搭和场景以文字要求为准" + anatomy
        style = ("参考图只用于确认人物身份，不沿用原图画风。仅按本次指定画风调整表现形式，保留角色身份与物种特征" if custom_style else
                 "保留原图的画风、线条、上色与角色比例，不把插画转成真人照片，也不把照片转成插画")
        return (lead + "形象锁定：画出主参考中的同一角色，保留脸型、五官、瞳色、发色、发型和物种特征"
                "（如耳、角、鳍、尾与身体纹样），不要添加原图没有的特征。" + style +
                "。衣服、姿态、表情、场景和构图可按描述变化，外貌冲突时以主参考为准" + anatomy)

    def _slot(self, now):
        db = self.root.parent / "astrbot_plugin_baifan" / "baifan_chat.db"
        if not db.is_file() or db.is_symlink() or db.parent.is_symlink():
            return {}
        try:
            conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
            try:
                row = conn.execute("SELECT slots FROM life_days WHERE day=?", (_date(now),)).fetchone()
            finally:
                conn.close()
            slots = json.loads(row[0]) if row else []
            if isinstance(slots, list):
                slot = scene.current_slot(slots, now.hour * 60 + now.minute)
                return {k: redact(slot[k])[:80].strip() for k in ("doing", "place", "outfit", "mood")
                        if slot and isinstance(slot.get(k), str) and slot[k].strip()}
        except (sqlite3.Error, TypeError, ValueError, OSError, RecursionError):
            pass
        return {}

    def _life(self, data, public=False, dressed=False, staged=False):
        now = self.paint.now()
        parts = [now.strftime("%Y 年 %m 月 %d 日 %H:%M")]
        # 公开图不读取私密日程、设定城市或天气，地点与搭配由管理员在画板明确选择。
        if not public:
            slot = self._slot(now)
            for key, label in (("place", "地点"), ("doing", "正在做的事"), ("outfit", "穿着"), ("mood", "心情")):
                if (key == "outfit" and dressed) or (key == "place" and staged):
                    continue
                if slot.get(key):
                    parts.append(label + "是" + slot[key])
            life = data["life"]
            if life["city"] and not staged:
                parts.append("设定城市为" + life["city"])
            if life["weather"] and self._weather_current(data):
                parts.append("模拟天气为" + life["weather"])
        return "，".join(parts)

    def _weather_current(self, data):
        now = self.paint.now()
        ts = data["life"]["weather_ts"]
        return bool(ts and now.timestamp() - 86400 < ts <= now.timestamp()
                    and _date(now.fromtimestamp(ts, now.tzinfo)) == _date(now))

    def can_reuse_preset(self, key):
        """当次口头指定内置风格时，不能把已改写的同名素材当作它沿用。"""
        with _LOCK:
            data, _ = self._load()
            return key in _STYLE_TEXT and any(row["id"] == key and row["text"] == _STYLE_TEXT[key]
                                               for row in data["styles"])

    def selfie_defaults(self):
        """QQ 自拍只用静态配置，不拼入日程、城市、当天穿搭或其他生活信息。"""
        with _LOCK:
            data, _ = self._load()
            return dict(self._face(data), locked=bool(_portrait(data).get("lock")))

    def qq_look(self, locked=False):
        _require(type(locked) is bool)
        with _LOCK:
            data, _ = self._load()
            face = {"look": "", "style": ""} if locked else self._face(data)
            outfit = self._today(data)
            if outfit:
                clothes = _find(data["outfits"], outfit)["text"]
                face["look"] = "，".join(filter(None, [face["look"].rstrip("。."), "今天穿" + clothes]))
            return face["look"], face["style"]

    def compose(self, options):
        _require(type(options) is dict)
        mode = options.get("mode", "draw")
        scope = options.get("scope", "private")
        _require(mode in ("draw", "edit", "life") and scope in ("private", "public"), "请核对画图方式和使用范围。")
        prompt = _text(options.get("prompt", ""), 4000, "画面描述", blank=mode == "life", multiline=True)
        refs = options.get("refs", [])
        _require(isinstance(refs, list) and len(refs) <= 8, "一次最多选择 8 张参考图。")
        _require(len({_id(r) for r in refs}) == len(refs), "参考图请勿重复选择。")
        _require(mode != "edit" or refs, "改图前请先选择原图。")
        use_look = options.get("look", False)
        _require(type(use_look) is bool)
        with _LOCK:
            data, _ = self._load()
            current = _portrait(data)
            portrait_ids = current["ids"] if use_look else []
            locked = bool(portrait_ids) and current["lock"]
            # 编辑原图必须由管理员主动选择。合并不修改画布原始参数，历史重用时重新核对组合。
            manual = refs
            refs = list(dict.fromkeys([*portrait_ids, *manual]))
            _require(len(refs) <= 8, "形象图与手动参考图合计超过 8 张，请调整组合或选择。")
            for key in refs:
                self._ref_path(data, key, scope == "public")
            face = {"look": "", "style": ""} if locked else self._face(data)
            items = {}
            style_row = None
            for slot in ("outfit", "scene", "style"):
                key = _id(options.get(slot, ""), blank=True)
                if slot == "outfit" and not key and mode == "life" and scope == "private":
                    key = self._today(data)
                item = _find(data[slot + "s"], key) if key else None
                if slot == "style":
                    style_row = item
                items[slot] = item["text"] if item else ""
            info = ""
            parts = [prompt or (WHO + "此刻的日常" if locked else "一张自然的日常生活照")]
            if mode == "life":
                info = self._life(data, scope == "public", bool(items["outfit"]), bool(items["scene"]))
                parts.append(info)
            if use_look and face["look"]:
                parts.append("固定形象为" + face["look"])
            if portrait_ids:
                realistic = bool(style_row and self.realistic_style(style_row["id"], style_row["text"]))
                parts.append(self.portrait_hint(len(portrait_ids), locked, bool(items["style"]), realistic=realistic))
                if mode == "edit":
                    parts.append(f"请以第{refs.index(manual[0]) + 1}张图为修改原图")
            if items["outfit"]:
                parts.append("穿着" + items["outfit"])
            if items["scene"]:
                parts.append("场景为" + items["scene"])
            if style_row:
                parts.append(self.style_hint(style_row["id"], style_row["text"], person=use_look or mode=="life"))
            elif (use_look or mode == "life") and face["style"]:
                parts.append(face["style"])
            final = "。".join(part.strip().rstrip("。.") for part in parts if part.strip().rstrip("。."))
            _require(final, "请填写画面描述。")
            result = dict(final=final, refs=list(refs), scope=scope, info=info)
            if portrait_ids:
                result["portrait_lock"] = locked
            if style_row:
                result["style_label"] = style_row["name"]
            return result

    def view(self):
        with _LOCK:
            data, rev = self._load()
            result = {k: data[k] for k in (*_KINDS, "life", "history", "portraits")}
            result.update(self._face(data))
            result.update(rev=rev, today=self._today(data), refs=[], portrait=_portrait(data))
            if not self._weather_current(data):
                result["life"].update(weather="", weather_ts=0)
            if self._old_file():
                old = data["legacy"] or {}
                result["refs"].append(dict(id="legacy", name=old.get("name", "QQ 形象参考"),
                                           use="look", scope="private", origin=old.get("origin", "")))
            for ref in data["refs"]:
                result["refs"].append({k: ref[k] for k in ("id", "name", "use", "scope", "origin")})
            outfit = result["today"]
            info = self._life(data, dressed=bool(outfit))
            if outfit:
                info += "，穿着" + _find(data["outfits"], outfit)["text"]
            result["life_info"] = info
            return result

    def protected(self):
        with _LOCK:
            data, _ = self._load()
            ids = {row["origin"] for row in data["refs"] if row["origin"]}
            legacy = data["legacy"]
            if legacy and legacy.get("origin") and self._old_file():
                ids.add(legacy["origin"])
            return ids

    def _ref_path(self, data, key, public):
        if key == "legacy":
            _require(not public, "QQ 形象参考不允许用于公开生成。")
            path = self._old_file()
            _require(path, "找不到原来的 QQ 形象图。")
            row = data["legacy"]
        else:
            row = _find(data["refs"], key)
            _require(not public or row["scope"] == "public", "私人参考图不能用于公开生成，请取消勾选或改为私用。")
            path = self.files / row["file"]
        raw = media.read_image(path)
        _require(not row or row["sha"] == _hash(raw), "参考图文件已变更，请重新选择或替换。")
        return path

    def ref_path(self, id, public=False):
        with _LOCK:
            _require(type(public) is bool)
            return self._ref_path(self._load()[0], id, public)

    def legacy_path(self, uid, gid, *, scoped_only=False):
        with _LOCK:
            data, _ = self._load()
            old = data["legacy"]
            if not self._old_file():
                return None
            # 新增的自拍识别及锁定回退只能读取带有原会话许可的 /设形象。
            if scoped_only and (not old or old["owner"] != _conversation(uid, gid)):
                return None
            # 1.5 的旧图没有来源记录，保留 QQ 原有行为。新增图片只在原会话使用。
            if old and old["owner"] not in ("old", _conversation(uid, gid)):
                return None
            return self._ref_path(data, "legacy", False)

    def legacy_snapshot(self, uid, gid, *, scoped_only):
        """同名 /设形象 文件可能在取图时被覆盖，核对来源、内容和当前组合。"""
        with _LOCK:
            path = self.legacy_path(uid, gid, scoped_only=scoped_only)
            if path is None:
                return None, ""
            data, _ = self._load()
            # legacy_path 已核对保存的内容摘要。仅最早无记录的图片需要现场计算。
            signature = data["legacy"] or _hash(media.read_image(path))
            stamp = _hash(_json([signature, _portrait(data), self._face(data)]))
            return path, stamp

    def _legacy_write(self, data, raw, owner, name, origin=""):
        old = self._old_file()
        if raw is None:
            _require(old, "尚未设置 QQ 参考图。")
            target = None
            entry = None
        else:
            target = self.root / media.file_name("look", raw)
            entry = dict(owner=owner, name=name, sha=_hash(raw), origin=_id(origin, blank=True))
        # 先把原图暂存到同目录。范围写成功后才安装新图，防止中断后新图被当作旧版全局图。
        staged = self.root / (".wardrobe-" + _key())
        try:
            before = self.path.read_bytes() if self.path.exists() else None
            if old:
                old.replace(staged)
            data["legacy"] = entry
            committed = False
            try:
                self._write(data)
                committed = True
                if target:
                    media.put(target, raw)
            except Exception:
                if old:
                    staged.replace(old)
                if committed:
                    if before is not None:
                        media.put(self.path, before)
                    else:
                        self.path.unlink(missing_ok=True)
                raise
            if old:
                staged.unlink(missing_ok=True)
        except OSError:
            raise ValueError("更新 QQ 参考图失败，请检查目录权限后刷新。") from None

    def set_legacy(self, data, uid, gid, origin=""):
        """QQ 旧命令已核对管理员与来源会话，保持原文件字节，不转码旧图。"""
        with _LOCK:
            state, _ = self._load()
            owner = _conversation(uid, gid)
            if self._old_file() and state["legacy"]:
                _require(state["legacy"]["owner"] in ("old", owner),
                         "这张参考图来自其他会话，请在原会话或控制台管理。")
            if data is None and not self._old_file():
                return
            self._legacy_write(state, data, owner, "QQ 形象参考", origin)

    def _reference(self, data, args, raw=None, origin=""):
        key = _id(args.get("id", ""), blank=True)
        name = _text(args.get("name"), 32, "参考图名称")
        use, scope = args.get("use"), args.get("scope")
        _require(use in _USES and scope in ("private", "public"), "请设置参考图用途和使用范围。")
        if key == "legacy":
            _require(self._old_file() and scope == "private" and use == "look",
                     "QQ 参考图仅用作私人形象参考，不能更改用途和范围。")
            if raw is not None:
                self._legacy_write(data, raw, "panel", name)
            else:
                old = data["legacy"] or dict(owner="old", sha=_hash(media.read_image(self._old_file())))
                data["legacy"] = dict(old, name=name)
                self._write(data)
            return
        old = _find(data["refs"], key) if key else None
        if old and _bound(data, key):
            _require(raw is None and old["scope"] == scope and old["use"] == use,
                     "这张图片正在形象组合中使用，只可改名。请先从所有组合中移除。")
        _require(not old or old["scope"] == "public" or scope == "private", "已保存的私人参考图不能转为公开。")
        _require(old or len(data["refs"]) < 40, "最多保留 40 张参考图，请先移除不需要的图片。")
        _require(old or raw is not None, "请先选择参考图。")
        if raw is None:
            old.update(name=name, use=use, scope=scope)
            self._write(data)
            return
        digest = _hash(raw)
        if scope == "public":
            _require(not any(x["scope"] == "private" and x["sha"] == digest for x in data["refs"]),
                     "这张图已标为私用，请勿重复上传为公开图。")
        path = self.files / media.file_name(_key(), raw)
        entry = dict(id=key or _key(), name=name, use=use, scope=scope, file=path.name,
                     sha=digest, origin=old["origin"] if old and old["sha"] == digest else origin)
        if old:
            data["refs"][data["refs"].index(old)] = entry
        else:
            data["refs"].append(entry)
        media.put(path, raw)
        try:
            self._write(data)
        except Exception:
            self._drop_file(path)
            raise
        if old:
            self._drop_file(self.files / old["file"])

    @staticmethod
    def _drop_file(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            raise ValueError("资料索引已更新，但图片文件未能移除，请检查目录权限。") from None

    def add_art(self, record, path, rev):
        """只从本账号画廊管理器给出的已验证文件复制，不接受接口直传路径。"""
        _require(type(record) is dict and record.get("status") == "done" and path,
                 "只有已完成并保存原图的记录才能设为参考图。")
        rid = _id(record.get("id"))
        path = Path(path)
        try:
            _require(path.resolve().is_relative_to(self.root.resolve()) and not path.is_symlink(),
                     "原图不属于当前档案。")
        except (OSError, RuntimeError):
            raise ValueError("无法读取原图。") from None
        with _LOCK:
            data = self._current(rev)
            _require(not any(r["origin"] == rid for r in data["refs"]), "这张图已经在参考图库中。")
            scope = "public" if record.get("scope") == "public" and record.get("source") in ("panel", "auto") else "private"
            raw = media.normalize(media.read_image(path))
            self._reference(data, dict(name="画廊参考 " + rid[-8:], scope=scope, use="edit"), raw, rid)
            return self.view()

    async def handle(self, action, data):
        _require(type(data) is dict and type(action) is str)
        if action == "closet_get":
            _require(not data)
            return self.view()
        if action == "ref_preview":
            _require(set(data) == {"id"})
            path = self.ref_path(data["id"])
            return await asyncio.to_thread(media.preview, path)
        _require(action in _ACTIONS and set(data) <= _ACTIONS[action] | {"rev", "confirm"})
        _require(data.get("confirm", True) is True, "请先确认修改。")
        raw = None
        if action == "ref_save" and data.get("image") not in (None, ""):
            with _LOCK:
                self._current(data.get("rev"))
            raw = await asyncio.to_thread(media.upload, data["image"])
        with _LOCK:
            # 在转码完成后再核对一次，避免慢上传覆盖并发编辑或 QQ 的新形象。
            current = self._current(data.get("rev"))
            if action == "ref_save":
                self._reference(current, data, raw)
            elif action == "ref_remove":
                if data.get("id") == "legacy":
                    self._legacy_write(current, None, "panel", "")
                else:
                    row = _find(current["refs"], data.get("id"))
                    _require(not _bound(current, row["id"]), "图片仍在形象组合中，请先从所有组合中移除。")
                    current["refs"].remove(row)
                    self._write(current)
                    self._drop_file(self.files / row["file"])
            else:
                if action == "closet_save":
                    self._save(current, data)
                elif action == "closet_restore":
                    self._change_face(current, _find(current["history"], data.get("id")))
                elif action.startswith("portrait_"):
                    self._change_portrait(current, action, data)
                else:
                    self._item(current, data, action == "item_remove")
                self._write(current)
            return self.view()
