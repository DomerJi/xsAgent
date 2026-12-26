"""
docs.py —— 读出文档里的文字：Word、PDF、txt，以及图片和扫描件（文字识别）
  文字识别（OCR_ENGINE，默认 auto）：
    macos   macOS 自带的 Vision 文字识别，离线、免费，支持中英文；
    windows Windows 10/11 自带的文字识别（Windows.Media.Ocr），离线、免费，语言跟随系统已安装的语言包；
    vision  OpenAI 兼容协议的视觉模型（如通义千问 qwen-vl），在 config.local.env 配置
            VISION_MODEL，可选 VISION_BASE_URL / VISION_API_KEY（不填就用 OPENAI_BASE_URL / OPENAI_API_KEY）；
    auto    macOS 用 macos，Windows 用 windows，其他系统配置了 VISION_MODEL 就用 vision；
    none    不识别图片。
  PDF 先取文字层（电子发票、导出的 PDF 都有）；几乎没有文字的扫描件再逐页转成图片识别。
"""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from meagent.customtool.readers import ReadError

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".heic")
DOC_EXT = (".pdf", ".docx", ".txt", ".md") + IMAGE_EXT
MAX_TEXT = 20000
PDF_TEXT_PAGES = 20
PDF_OCR_PAGES = 5
_SCRIPT = os.path.join(os.path.dirname(__file__), "ocr_macos.js")
_SCRIPT_WIN = os.path.join(os.path.dirname(__file__), "ocr_windows.ps1")


def ocr_engine() -> str:
    engine = (os.getenv("OCR_ENGINE") or "auto").strip().lower()
    if engine != "auto":
        return engine
    if sys.platform == "darwin" and shutil.which("osascript"):
        return "macos"
    if sys.platform == "win32" and shutil.which("powershell"):
        return "windows"
    return "vision" if os.getenv("VISION_MODEL") else "none"


def _lines(items: list[dict]) -> str:
    """把识别出的文字块按位置排成行：上下位置接近的算同一行，行内从左到右。"""
    items = sorted(items, key=lambda b: (b["y"], b["x"]))
    rows: list[list[dict]] = []
    for box in items:
        if rows and abs(box["y"] - rows[-1][0]["y"]) < max(box.get("h", 0.01), 0.005) * 0.6:
            rows[-1].append(box)
        else:
            rows.append([box])
    return "\n".join("  ".join(b["t"] for b in sorted(row, key=lambda b: b["x"])) for row in rows)


def _ocr_macos(path: str) -> str:
    return _ocr_local(["osascript", "-l", "JavaScript", _SCRIPT, path], path)


def _ocr_windows(path: str) -> str:
    return _ocr_local(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                       "-File", _SCRIPT_WIN, path], path)


def _ocr_local(argv: list[str], path: str) -> str:
    """运行系统自带的文字识别脚本，脚本每行输出一个文字块的 JSON，出错时输出 ERROR 开头的一行。"""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReadError(f"{os.path.basename(path)}：文字识别失败（{type(e).__name__}）") from e
    out = proc.stdout.strip()
    if proc.returncode != 0 or out.startswith("ERROR"):
        reason = out[6:] or proc.stderr.strip()[:100] or proc.returncode
        if reason == "no-ocr-language":
            reason = "Windows 没有可用的文字识别语言，请在 设置 → 时间和语言 → 语言 里安装中文语言包"
        raise ReadError(f"{os.path.basename(path)}：文字识别失败（{reason}）")
    items = []
    for line in out.splitlines():
        try:
            items.append(json.loads(line))
        except ValueError:
            continue
    return _lines(items)


def _image_bytes(path: str) -> bytes:
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((2000, 2000))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=90)
        return buf.getvalue()


def _ocr_vision(path: str) -> str:
    return _vision(path, "把图片里的全部文字按原来的行逐行输出，不要解释，不要省略数字。")


def describe_image(path: str) -> str:
    """用视觉模型描述图片内容；没配置 VISION_MODEL 时抛 ReadError。"""
    return _vision(path, "用中文简要描述这张图片：主体内容、场景、图表或界面要点（如有数字请写出），不超过 200 字。")


def _vision(path: str, prompt: str) -> str:
    import httpx
    from meagent.config import settings
    model = os.getenv("VISION_MODEL") or ""
    if not model:
        raise ReadError("识别图片需要配置视觉模型：在 config.local.env 里设置 VISION_MODEL")
    base = (os.getenv("VISION_BASE_URL") or settings.openai_base_url).rstrip("/")
    from meagent import modelconfig
    if not modelconfig.cloud_enabled() and urlsplit(base).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ReadError(f"{os.path.basename(path)}：已关闭云端模型，不调用云端视觉模型")
    key = os.getenv("VISION_API_KEY") or settings.openai_api_key
    try:
        image = base64.b64encode(_image_bytes(path)).decode()
    except Exception as e:
        raise ReadError(f"{os.path.basename(path)}：无法打开图片（{type(e).__name__}）") from e
    body = {"model": model, "temperature": 0, "messages": [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}}]}]}
    try:
        resp = httpx.post(f"{base}/chat/completions", json=body, timeout=120,
                          headers={"Authorization": f"Bearer {key}"})
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"] or ""
    except Exception as e:
        raise ReadError(f"{os.path.basename(path)}：视觉模型识别失败（{type(e).__name__}）") from e


def ocr_image(path: str) -> str:
    engine = ocr_engine()
    if engine == "macos":
        return _ocr_macos(path)
    if engine == "windows":
        return _ocr_windows(path)
    if engine == "vision":
        return _ocr_vision(path)
    raise ReadError(f"{os.path.basename(path)}：没有可用的文字识别。macOS、Windows 自带；其他系统请在 config.local.env 配置 VISION_MODEL")


def _local_ocr(path: str) -> str:
    engine = ocr_engine()
    if engine == "macos":
        return _ocr_macos(path)
    if engine == "windows":
        return _ocr_windows(path)
    raise ReadError("仅本地处理的图片需要本地 OCR，未调用云端识别")


def _pdf_text(path: str, *, local_only: bool = False) -> tuple[str, str]:
    import pymupdf
    try:
        doc = pymupdf.open(path)
    except Exception as e:
        raise ReadError(f"{os.path.basename(path)}：无法打开（{type(e).__name__}）") from e
    with doc:
        text = "\n".join(page.get_text() for page in list(doc)[:PDF_TEXT_PAGES])
        if len(text.strip()) >= 30:
            return text, "文字"
        parts = []
        with tempfile.TemporaryDirectory(prefix="tk-ocr-") as tmp:
            for n, page in enumerate(list(doc)[:PDF_OCR_PAGES], 1):
                img = os.path.join(tmp, f"p{n}.png")
                page.get_pixmap(dpi=200).save(img)
                parts.append((_local_ocr if local_only else ocr_image)(img))
        return "\n".join(parts), "文字识别"


def document_text(path: str, *, local_only: bool = False) -> tuple[str, str]:
    """返回（文字，怎么读出来的：文字 / 文字识别）。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".txt", ".md"):
        for enc in ("utf-8-sig", "gbk"):
            try:
                with open(path, encoding=enc) as f:
                    return f.read(MAX_TEXT), "文字"
            except UnicodeDecodeError:
                continue
        raise ReadError(f"{os.path.basename(path)}：无法识别文件编码")
    if ext == ".docx":
        import docx
        try:
            doc = docx.Document(path)
        except Exception as e:
            raise ReadError(f"{os.path.basename(path)}：无法打开（{type(e).__name__}）") from e
        lines = [p.text for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            lines += ["  ".join(c.text.strip() for c in row.cells) for row in table.rows]
        return "\n".join(lines)[:MAX_TEXT], "文字"
    if ext == ".pdf":
        text, how = _pdf_text(path, local_only=local_only)
        return text[:MAX_TEXT], how
    if ext in IMAGE_EXT:
        return (_local_ocr if local_only else ocr_image)(path)[:MAX_TEXT], "文字识别"
    raise ReadError(f"{os.path.basename(path)}：暂不支持 {ext}（支持图片、PDF、Word、txt）")
