"""画图工作室的本地参考图。只处理本机文件与前端传来的静态图片，不取 URL。"""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import tempfile


_MAX = 8 * 1024 * 1024
_TYPES = {"PNG": "png", "JPEG": "jpeg", "WEBP": "webp"}
_EXT = {"png": "png", "jpeg": "jpg", "webp": "webp", "gif": "gif"}


def image_type(raw):
    if not isinstance(raw, bytes) or not raw or len(raw) > _MAX:
        raise ValueError("参考图不能为空或超过 8 MB。")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    raise ValueError("参考图格式不支持，请选择 PNG、JPEG 或 WebP。")


def normalize(raw, preview=False):
    """单帧解码后重编码，去掉 GPS、相机型号、原始提示词等元数据。"""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise ValueError("缺少 Pillow，请安装后重试。") from None
    kind = image_type(raw)
    if kind == "gif" and not preview:
        raise ValueError("请将 GIF 转成一张静态图片后再上传。")
    try:
        with Image.open(io.BytesIO(raw), formats=tuple(_TYPES) + ("GIF",)) as im:
            if im.width * im.height > 20_000_000 or max(im.size) > 16384:
                raise ValueError("图片尺寸过大，请将像素数减至 2000 万以内。")
            if not preview and getattr(im, "is_animated", False):
                raise ValueError("只支持静态参考图。")
            if preview:
                im.thumbnail((768, 768))
            fixed = ImageOps.exif_transpose(im)
            alpha = "A" in fixed.getbands() or "transparency" in fixed.info
            clean = fixed.convert("RGBA" if alpha else "RGB")
            clean.info.clear()
            stream = io.BytesIO()
            if alpha or (kind == "png" and not preview):
                clean.save(stream, format="PNG")
            else:
                clean.save(stream, format="JPEG", quality=86 if preview else 95)
            data = stream.getvalue()
    except ValueError as exc:
        if str(exc).startswith(("图片尺寸过大", "只支持静态")):
            raise
        raise ValueError("图片格式错误或已损坏。") from None
    except Exception:
        raise ValueError("图片格式错误或已损坏。") from None
    image_type(data)
    return data


def upload(value):
    if type(value) is not str or len(value) > 4 * ((_MAX + 2) // 3) + 40:
        raise ValueError("请选择不超过 8 MB 的静态图片。")
    header, separator, payload = value.partition(",")
    if not separator or header not in {f"data:image/{t};base64" for t in _TYPES.values()}:
        raise ValueError("请从本地选择 PNG、JPEG 或 WebP 图片。")
    try:
        raw = base64.b64decode(payload, validate=True)
    except ValueError:
        raise ValueError("图片编码有误，请重新选择文件。") from None
    if header != f"data:image/{image_type(raw)};base64":
        raise ValueError("文件内容与图片格式不一致。")
    return normalize(raw)


def preview(path):
    data = normalize(read_image(path), preview=True)
    return {"image": "data:image/" + image_type(data) + ";base64," + base64.b64encode(data).decode("ascii")}


def read_image(path):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("找不到可用的参考图。")
        expected = path.stat()
        if expected.st_nlink != 1 or expected.st_size > _MAX:
            raise ValueError("参考图无效或超过 8 MB。")
        with path.open("rb") as f:
            actual = os.fstat(f.fileno())
            if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                raise ValueError("原图已变动，请重新核对。")
            data = f.read(_MAX + 1)
        image_type(data)
        return data
    except OSError:
        raise ValueError("参考图无法读取，请检查原文件。") from None


def file_name(key, data):
    return key + "." + _EXT[image_type(data)]


def put(path: Path, data: bytes):
    """同目录暂存，替换前确保内容已写完。"""
    stage = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".closet-", delete=False) as f:
            stage = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(stage, path)
        stage = None
    except OSError:
        raise ValueError("形象资料无法保存，请检查存储空间与目录权限。") from None
    finally:
        if stage:
            try:
                stage.unlink(missing_ok=True)
            except OSError:
                pass
