"""表情文件的本机读写边界。只接受有大小上限的原图，不访问网络或解压路径。"""

from __future__ import annotations

import base64
import binascii
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import stat


from ..core.stickers import is_complete, sniff_ext
from .common import PanelError


MAX_FILE = 6 * 1024 * 1024
FORMATS = ("PNG", "GIF", "JPEG", "WEBP")


def max_file(lib):
    return min(MAX_FILE, max(int(lib.cfg("max_kb", 2048) or 2048), 64) * 1024)


def local(lib, name):
    """只认数据目录下 stickers 文件夹内的独立普通文件。路径来自数据库也要复核。"""
    if not name:
        return None
    try:
        path = Path(name)
        if lib.dir.is_symlink() or path.parent.resolve() != lib.dir.resolve():
            return None
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        return str(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino
    except (OSError, ValueError, RuntimeError):
        return None


def read(file):
    if not file or file[1] > MAX_FILE:
        raise PanelError("原图丢失、超出大小上限或文件位置异常。")
    try:
        with os.fdopen(os.open(file[0], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as source:
            st = os.fstat(source.fileno())
            if (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino) != file[1:]:
                raise PanelError("图片刚刚变化了，请刷新后再试。", "conflict")
            return source.read(MAX_FILE + 1)
    except OSError:
        raise PanelError("读取原图失败，请刷新后再试。") from None


@lru_cache(maxsize=2048)
def digest(file):
    return sha256(read(file)).hexdigest()


def _frame(blob, *, verify_all=False):
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise PanelError("缺少 Pillow，请安装后重试。") from None
    if not sniff_ext(blob[:16]) or not is_complete(blob):
        raise PanelError("仅支持完整的 PNG、JPEG、GIF 或 WebP 图片。")
    try:
        with Image.open(BytesIO(blob), formats=FORMATS) as im:
            pixels = im.width * im.height
            if pixels > 12_000_000 or max(im.size) > 12_000:
                raise PanelError("图片尺寸过大，请先缩小。")
            if verify_all:
                for index in range(301):
                    try:
                        im.seek(index)
                    except EOFError:
                        break
                    if index == 300 or (index + 1) * im.width * im.height > 60_000_000:
                        raise PanelError("动图太长或分辨率太高，请先压缩。")
                    im.load()
                return None
            small = ImageOps.exif_transpose(im).convert("RGBA")
            small.thumbnail((180, 180))
            frame = Image.new("RGB", small.size, (246, 245, 250))
            frame.paste(small, mask=small.getchannel("A"))
            return frame
    except PanelError:
        raise
    except Exception:
        raise PanelError("图片损坏或解码失败，请换一张。") from None


def decode(lib, encoded):
    limit = max_file(lib)
    if type(encoded) is not str or not encoded or len(encoded) > 4 * ((limit + 2) // 3):
        raise PanelError("缺少图片或超过单张上传上限。")
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise PanelError("图片编码无效。") from None
    if len(blob) > limit:
        raise PanelError("图片超过单张上传上限。")
    _frame(blob, verify_all=True)
    return blob


def thumb(file):
    try:
        data = BytesIO()
        _frame(read(file)).save(data, format="JPEG", quality=78)
        return "data:image/jpeg;base64," + base64.b64encode(data.getvalue()).decode("ascii")
    except PanelError:
        return ""


@lru_cache(maxsize=2048)
def signature(file):
    """第一帧 dHash 和平均颜色，纯色不同的图不会仅因边缘相同而被判为相似。"""
    try:
        image = _frame(read(file))
    except PanelError:
        return None
    small = image.resize((9, 8)).convert("L")
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | int(small.getpixel((x, y)) > small.getpixel((x + 1, y)))
    return bits, image.resize((1, 1)).getpixel((0, 0))


def similar(a, b):
    return bool(a and b and (a[0] ^ b[0]).bit_count() <= 6 and
                sum(abs(x - y) for x, y in zip(a[1], b[1])) < 64)
