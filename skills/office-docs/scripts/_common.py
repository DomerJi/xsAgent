"""office-docs 脚本共用：读取标准输入里的 JSON 参数，校验输出路径，读取要嵌入的图片。"""
import io
import json
import os
import sys

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp")
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_SIDE = 2560


class ScriptError(Exception):
    pass


def _inside(raw: str) -> str:
    if os.path.isabs(raw) or raw.startswith("~") or ".." in raw.replace("\\", "/").split("/"):
        raise ScriptError(f"图片只能用授权文件夹里的相对路径：{raw}")
    root = os.path.realpath(os.getcwd())
    full = os.path.realpath(os.path.join(root, raw))
    if not full.startswith(root + os.sep):
        raise ScriptError(f"图片超出了授权文件夹：{raw}")
    return full


def load_image(raw) -> tuple:
    """读取授权文件夹里的图片，返回 (可交给 python-pptx/python-docx 的文件流, 宽, 高)。
    按 EXIF 方向转正（手机照片），超过 2560 像素的缩小，webp 等格式转成 PNG。"""
    raw = str(raw or "").strip()
    if not raw:
        raise ScriptError("图片路径为空")
    full = _inside(raw)
    if not os.path.isfile(full):
        raise ScriptError(f"图片不存在：{raw}（先用 list_dir 确认文件名）")
    if not full.lower().endswith(IMAGE_EXT):
        raise ScriptError(f"不支持的图片格式：{raw}（支持 {'、'.join(IMAGE_EXT)}）")
    if os.path.getsize(full) > MAX_IMAGE_BYTES:
        raise ScriptError(f"图片超过 20 MB：{raw}")
    from PIL import Image, ImageOps
    try:
        with Image.open(full) as im:
            fmt = im.format
            fixed = ImageOps.exif_transpose(im)
            changed = fixed is not im
            if max(fixed.size) > MAX_IMAGE_SIDE:
                fixed.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
                changed = True
            if not changed and fmt in ("PNG", "JPEG", "GIF", "BMP", "TIFF"):
                with open(full, "rb") as f:
                    return io.BytesIO(f.read()), fixed.size[0], fixed.size[1]
            buf = io.BytesIO()
            if fmt == "JPEG" or (fixed.mode == "RGB" and fmt not in ("PNG", "GIF")):
                fixed.convert("RGB").save(buf, format="JPEG", quality=88)
            else:
                fixed.save(buf, format="PNG")
            buf.seek(0)
            return buf, fixed.size[0], fixed.size[1]
    except ScriptError:
        raise
    except Exception as e:
        raise ScriptError(f"无法打开图片 {raw}（{type(e).__name__}）")


def read_input() -> dict:
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError as e:
        raise ScriptError(f"参数不是合法的 JSON：{e}")
    if not isinstance(data, dict):
        raise ScriptError("参数必须是 JSON 对象")
    return data


def output_path(data: dict, suffix: str) -> tuple[str, str]:
    """返回（绝对路径，展示用的相对路径）。只能写在当前工作目录（授权文件夹）里。"""
    raw = str(data.get("path") or "").strip()
    if not raw:
        raise ScriptError("缺少 path（输出文件的相对路径）")
    if not raw.lower().endswith(suffix):
        raw += suffix
    if os.path.isabs(raw) or raw.startswith("~") or ".." in raw.replace("\\", "/").split("/"):
        raise ScriptError(f"path 只能是授权文件夹里的相对路径：{raw}")
    root = os.path.realpath(os.getcwd())
    full = os.path.realpath(os.path.join(root, raw))
    if not full.startswith(root + os.sep):
        raise ScriptError(f"path 超出了授权文件夹：{raw}")
    if os.path.exists(full) and not data.get("overwrite"):
        raise ScriptError(f"{raw} 已存在。换一个文件名，或在用户明确要求时传 \"overwrite\": true")
    return full, os.path.relpath(full, root)


def save(doc, full: str) -> None:
    """内容全部生成成功后才建文件夹、写文件，出错时不留下空文件夹。"""
    os.makedirs(os.path.dirname(full), exist_ok=True)
    doc.save(full)


def run(main) -> None:
    try:
        print(main(read_input()))
    except ScriptError as e:
        print(f"错误：{e}")
        sys.exit(2)
