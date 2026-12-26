"""把 Markdown 内容生成 Word 文档（.docx）：标题、段落、列表、表格、引用、代码块、加粗、图片。
图片单独一行写 ![说明](授权文件夹里的相对路径)，按页面宽度等比缩放，说明写在图下方。

参数（标准输入 JSON）：
  path       输出文件，授权文件夹里的相对路径，如 "周报/2026-第52周.docx"
  title      可选，文档大标题
  markdown   正文，Markdown 格式
  overwrite  可选，文件已存在时是否覆盖，默认 false
"""
import re

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from _common import ScriptError, load_image, output_path, run, save

IMAGE_LINE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)$")
MAX_IMAGE_W, MAX_IMAGE_H = 6.0, 8.0

CJK_FONT = "微软雅黑"
LATIN_FONT = "Calibri"
INLINE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)")


def _set_font(style_or_run, size=None):
    font = style_or_run.font
    font.name = LATIN_FONT
    if size:
        font.size = Pt(size)
    element = style_or_run.element
    rpr = element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = rpr.makeelement(qn("w:rFonts"), {})
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), CJK_FONT)


def _inline(paragraph, text: str, bold: bool = False):
    for part in INLINE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            r = paragraph.add_run(part[2:-2])
            r.bold = True
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            r = paragraph.add_run(part[1:-1])
            r.font.name = "Consolas"
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            r = paragraph.add_run(part[1:-1])
            r.italic = True
        else:
            r = paragraph.add_run(part)
        if bold:
            r.bold = True


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _table(doc, rows: list[str]):
    data = [_cells(r) for r in rows if not re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", r.strip())]
    if not data:
        return
    width = max(len(r) for r in data)
    table = doc.add_table(rows=len(data), cols=width)
    table.style = "Table Grid"
    for i, row in enumerate(data):
        for j in range(width):
            cell = table.cell(i, j)
            cell.text = ""
            _inline(cell.paragraphs[0], row[j] if j < len(row) else "", bold=(i == 0))
    doc.add_paragraph()


def _image(doc, caption: str, raw: str):
    stream, w, h = load_image(raw.strip().strip("<>"))
    scale = min(MAX_IMAGE_W / (w / 96), MAX_IMAGE_H / (h / 96), 1.0)
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.add_run().add_picture(stream, width=Inches(w / 96 * scale))
    if caption.strip():
        cap = doc.add_paragraph()
        cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = cap.add_run(caption.strip())
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(0x6B, 0x72, 0x80)


def build(doc, markdown: str) -> tuple[int, int]:
    lines = markdown.replace("\r\n", "\n").split("\n")
    paragraphs = tables = 0
    images = 0
    buffer: list[str] = []
    i = 0

    def flush():
        nonlocal paragraphs
        if buffer:
            _inline(doc.add_paragraph(), "".join(s.strip() for s in buffer))
            paragraphs += 1
            buffer.clear()

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush()
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                p = doc.add_paragraph()
                r = p.add_run(lines[i])
                r.font.name = "Consolas"
                r.font.size = Pt(9)
                i += 1
            paragraphs += 1
        elif stripped.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i])
                i += 1
            _table(doc, rows)
            tables += 1
            continue
        elif m := IMAGE_LINE.match(stripped):
            flush()
            _image(doc, m.group(1), m.group(2))
            images += 1
        elif not stripped or re.fullmatch(r"[-*_]{3,}", stripped):
            flush()
        elif m := re.match(r"^(#{1,6})\s+(.*)", stripped):
            flush()
            _inline(doc.add_heading(level=min(len(m.group(1)), 4)), m.group(2))
            paragraphs += 1
        elif m := re.match(r"^(\s*)[-*+]\s+(.*)", line):
            flush()
            style = "List Bullet 2" if len(m.group(1)) >= 2 else "List Bullet"
            _inline(doc.add_paragraph(style=style), m.group(2))
            paragraphs += 1
        elif m := re.match(r"^\s*\d+[.)、]\s+(.*)", line):
            flush()
            _inline(doc.add_paragraph(style="List Number"), m.group(1))
            paragraphs += 1
        elif stripped.startswith(">"):
            flush()
            p = doc.add_paragraph(style="Quote")
            _inline(p, stripped.lstrip("> ").strip())
            paragraphs += 1
        else:
            buffer.append(line)
        i += 1
    flush()
    return paragraphs, tables, images


def main(data: dict) -> str:
    markdown = str(data.get("markdown") or "").strip()
    if not markdown:
        raise ScriptError("缺少 markdown（文档正文）")
    full, shown = output_path(data, ".docx")
    doc = Document()
    for name in ("Normal", "Title", "Heading 1", "Heading 2", "Heading 3", "Heading 4", "Quote",
                 "List Bullet", "List Bullet 2", "List Number"):
        _set_font(doc.styles[name])
    _set_font(doc.styles["Normal"], size=11)
    if data.get("title"):
        title = doc.add_heading(level=0)
        _inline(title, str(data["title"]))
        title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for r in title.runs:
            r.font.color.rgb = RGBColor(0x1F, 0x29, 0x37)
    paragraphs, tables, images = build(doc, markdown)
    save(doc, full)
    pics = f"，{images} 张图" if images else ""
    return f"已生成 Word 文档：{shown}（{paragraphs} 个段落，{tables} 个表格{pics}）"


if __name__ == "__main__":
    run(main)
