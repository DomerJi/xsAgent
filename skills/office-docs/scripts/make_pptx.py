"""生成可编辑的 PPT（.pptx，16:9）：多种版式、自动排版、配色主题、图片、原生图表、演讲备注。

参数（标准输入 JSON）：
  path       输出文件，授权文件夹里的相对路径，如 "汇报/2026年度总结.pptx"
  title      可选，有就自动生成封面；subtitle / author / date 写在封面上
  theme      可选：business（商务蓝，默认）/ tech（科技深色）/ minimal（简约灰）/ red（中国红）
  slides     每页一个对象，layout 见 LAYOUTS；每页都可以带 notes（演讲备注）
  overwrite  可选，文件已存在时是否覆盖，默认 false
自动排版：按文字量自动选字号；要点放不下自动拆成「（续）」页；表格超过 10 行、流程超过 5 步也自动拆页；
图片按比例放进版面（不会拉伸），路径只能是授权文件夹里的相对路径。
"""
import math
import re

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt

from _common import ScriptError, load_image, output_path, run, save

CJK_FONT = "微软雅黑"
LATIN_FONT = "Arial"
SLIDE_W, SLIDE_H = 13.333, 7.5
MAX_SLIDES = 80
MAX_BULLETS = 6
MAX_TABLE_ROWS = 10
MAX_STEPS = 5

THEMES = {
    "business": dict(bg="FFFFFF", title="111827", text="1F2937", muted="6B7280", accent="2563EB", accent2="60A5FA",
                     light="EFF6FF", on_accent="FFFFFF",
                     chart=["2563EB", "60A5FA", "F59E0B", "10B981", "8B5CF6", "EF4444"]),
    "tech": dict(bg="0F172A", title="F8FAFC", text="E2E8F0", muted="94A3B8", accent="38BDF8", accent2="818CF8",
                 light="1E293B", on_accent="0F172A",
                 chart=["38BDF8", "818CF8", "34D399", "FBBF24", "F472B6", "F87171"]),
    "minimal": dict(bg="FFFFFF", title="171717", text="262626", muted="737373", accent="404040", accent2="A3A3A3",
                    light="F5F5F5", on_accent="FFFFFF",
                    chart=["404040", "737373", "A3A3A3", "0EA5E9", "F97316", "D4D4D4"]),
    "red": dict(bg="FFFFFF", title="1C1917", text="292524", muted="78716C", accent="B91C1C", accent2="F59E0B",
                light="FEF2F2", on_accent="FFFFFF",
                chart=["B91C1C", "F59E0B", "DC2626", "FCD34D", "78716C", "EA580C"]),
}
LAYOUTS = {
    "cover": "封面", "section": "章节页", "bullets": "要点", "two_column": "左右两栏", "image": "图文",
    "full_image": "整页大图", "table": "表格", "chart": "图表", "big_number": "大数字", "quote": "金句",
    "steps": "流程", "ending": "结束页",
}
CHARTS = {"column": XL_CHART_TYPE.COLUMN_CLUSTERED, "bar": XL_CHART_TYPE.BAR_CLUSTERED,
          "line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE, "doughnut": XL_CHART_TYPE.DOUGHNUT}
INLINE = re.compile(r"(\*\*[^*]+\*\*)")


# ---------------------------------------------------------------- 文字量估算
def _units(text: str) -> float:
    """按「一个汉字宽」计的长度：中文、全角算 1，英文数字算 0.55。"""
    return sum(1.0 if ord(c) > 0x2E80 else 0.55 for c in text)


def _lines(text: str, width_pt: float, size: float) -> int:
    per_line = max(width_pt / size, 1)
    return sum(max(1, math.ceil(_units(part) / per_line)) for part in str(text).split("\n"))


def _fit(items: list, width_pt: float, height_pt: float, sizes=(24, 22, 20, 18, 16, 14)):
    """items 为 [(文字, 级别)]，返回放得下的最大字号；都放不下返回 None。"""
    for size in sizes:
        total = 0.0
        for text, level in items:
            s = size - 2 * level
            total += _lines(text, width_pt - 24 - 22 * level, s) * s * 1.3 + s * 0.55
        if total <= height_pt:
            return size
    return None


# ---------------------------------------------------------------- 形状和文字
class Deck:
    def __init__(self, theme: str, title: str):
        if theme not in THEMES:
            raise ScriptError(f"theme 只能是 {'/'.join(THEMES)}")
        self.t = THEMES[theme]
        self.title = title
        self.prs = Presentation()
        self.prs.slide_width, self.prs.slide_height = Inches(SLIDE_W), Inches(SLIDE_H)
        self.images = self.charts = self.tables = 0
        self.outline: list[str] = []

    def color(self, name: str) -> RGBColor:
        return RGBColor.from_string(self.t.get(name, name))

    def new(self, bg: str = "bg"):
        slide = self.prs.slides.add_slide(self.prs.slide_layouts[6])
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = self.color(bg)
        return slide

    def rect(self, slide, x, y, w, h, color: str, alpha: int | None = None, shape=MSO_SHAPE.RECTANGLE):
        box = slide.shapes.add_shape(shape, Inches(x), Inches(y), Inches(w), Inches(h))
        box.line.fill.background()
        box.fill.solid()
        box.fill.fore_color.rgb = self.color(color)
        if alpha is not None:
            clr = box.fill._xPr.find(qn("a:solidFill"))[0]
            clr.append(clr.makeelement(qn("a:alpha"), {"val": str(alpha * 1000)}))
        return box

    def font(self, run, size, color="text", bold=False):
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.name = LATIN_FONT
        run.font.color.rgb = self.color(color)
        rpr = run._r.get_or_add_rPr()
        for tag in ("a:ea", "a:cs"):
            el = rpr.find(qn(tag))
            if el is None:
                el = rpr.makeelement(qn(tag), {})
                rpr.append(el)
            el.set("typeface", CJK_FONT)

    def runs(self, paragraph, text, size, color="text", bold=False):
        for part in INLINE.split(str(text)):
            if not part:
                continue
            strong = part.startswith("**") and part.endswith("**") and len(part) > 4
            run = _add_run(paragraph, part[2:-2] if strong else part)
            self.font(run, size, "accent" if strong and color == "text" else color, bold or strong)

    def text(self, slide, x, y, w, h, text, size, color="text", bold=False, align=PP_ALIGN.LEFT,
             anchor=MSO_ANCHOR.TOP):
        box = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = box.text_frame
        tf.word_wrap = True
        tf.vertical_anchor = anchor
        for side in ("margin_left", "margin_right", "margin_top", "margin_bottom"):
            setattr(tf, side, Inches(0.04))
        for i, line in enumerate(str(text).split("\n")):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.alignment = align
            self.runs(p, line, size, color, bold)
        return box

    def bullets(self, slide, x, y, w, h, items: list, size=None, color="text"):
        """items 为 [(文字, 级别)]；不传 size 时按文字量自动选字号。"""
        size = size or _fit(items, w * 72, h * 72) or 14
        box = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = box.text_frame
        tf.word_wrap = True
        for i, (line, level) in enumerate(items):
            s = size - 2 * level
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.space_after = Pt(s * 0.55)
            p.line_spacing = 1.15
            ppr = p._p.get_or_add_pPr()
            indent = Pt(18 + 22 * level)
            ppr.set("marL", str(int(indent)))
            ppr.set("indent", str(-int(Pt(16))))
            bu_clr = ppr.makeelement(qn("a:buClr"), {})
            bu_clr.append(bu_clr.makeelement(qn("a:srgbClr"), {"val": self.t["accent"]}))
            ppr.append(bu_clr)
            ppr.append(ppr.makeelement(qn("a:buChar"), {"char": "•" if level == 0 else "–"}))
            self.runs(p, line, s, color)
        return size

    def heading(self, slide, title: str):
        self.rect(slide, 0.5, 0.55, 0.09, 0.62, "accent")
        size = 30 if _units(title) <= 26 else 26 if _units(title) <= 34 else 22
        self.text(slide, 0.75, 0.45, 11.8, 0.85, title, size, "title", bold=True, anchor=MSO_ANCHOR.MIDDLE)

    def footer(self, slide, n: int, dark=False):
        color = "on_accent" if dark else "muted"
        if self.title:
            self.text(slide, 0.75, 6.95, 8, 0.35, self.title, 10, color)
        self.text(slide, 11.6, 6.95, 1.2, 0.35, str(n), 10, color, align=PP_ALIGN.RIGHT)

    def picture(self, slide, raw, x, y, w, h, mode="contain"):
        stream, iw, ih = load_image(raw)
        bx, by, bw, bh = Inches(x), Inches(y), Inches(w), Inches(h)
        r, box_r = iw / ih, bw / bh
        if mode == "cover":
            pic = slide.shapes.add_picture(stream, bx, by, bw, bh)
            if r > box_r:
                cut = (1 - box_r / r) / 2
                pic.crop_left = pic.crop_right = cut
            else:
                cut = (1 - r / box_r) / 2
                pic.crop_top = pic.crop_bottom = cut
        else:
            pw, ph = (bw, int(bw / r)) if r > box_r else (int(bh * r), bh)
            pic = slide.shapes.add_picture(stream, Emu(bx + (bw - pw) // 2), Emu(by + (bh - ph) // 2), pw, ph)
        self.images += 1
        return pic


def _add_run(paragraph, text):
    run = paragraph.add_run()
    run.text = text
    return run


def _items(raw) -> list:
    """bullets 支持字符串，或 {"text": "...", "sub": ["..."]} 带一层子要点。"""
    out = []
    for item in raw or []:
        if isinstance(item, dict):
            out.append((str(item.get("text") or ""), 0))
            out += [(str(s), 1) for s in item.get("sub") or []]
        else:
            out.append((str(item), 0))
    return [(t, lv) for t, lv in out if t.strip()]


def _chunks(items: list, width_pt: float, height_pt: float) -> list[list]:
    """要点太多时拆页：每页最多 6 条一级要点，且在最小字号下放得下。"""
    pages, cur = [], []
    for item in items:
        trial = cur + [item]
        tops = sum(1 for _, lv in trial if lv == 0)
        if cur and item[1] == 0 and (tops > MAX_BULLETS or _fit(trial, width_pt, height_pt) is None):
            pages.append(cur)
            cur = [item]
        else:
            cur = trial
    if cur:
        pages.append(cur)
    return pages or [[]]


# ---------------------------------------------------------------- 各版式
def cover(d: Deck, s: dict, n: int):
    slide = d.new()
    d.rect(slide, 0, 0, 0.35, SLIDE_H, "accent")
    d.rect(slide, 0.35, 0, 0.08, SLIDE_H, "accent2")
    title = str(s.get("title") or "")
    size = 44 if _units(title) <= 18 else 36 if _units(title) <= 28 else 30
    d.text(slide, 1.2, 2.0, 11.3, 1.9, title, size, "title", bold=True, anchor=MSO_ANCHOR.BOTTOM)
    if s.get("subtitle"):
        d.text(slide, 1.2, 4.05, 11.3, 0.9, s["subtitle"], 22, "muted")
    meta = "　".join(str(s[k]) for k in ("author", "date") if s.get(k))
    if meta:
        d.text(slide, 1.2, 5.6, 11.3, 0.5, meta, 16, "muted")
    return slide, title


def section(d: Deck, s: dict, n: int):
    slide = d.new("accent")
    if s.get("index"):
        d.text(slide, 1.2, 1.6, 4, 1.2, str(s["index"]), 54, "on_accent", bold=True)
    d.text(slide, 1.2, 2.8, 11, 1.3, s.get("title", ""), 40, "on_accent", bold=True, anchor=MSO_ANCHOR.MIDDLE)
    if s.get("subtitle"):
        d.text(slide, 1.2, 4.2, 11, 0.9, s["subtitle"], 20, "on_accent")
    d.footer(slide, n, dark=True)
    return slide, s.get("title", "")


def bullets(d: Deck, s: dict, n: int):
    slide = d.new()
    d.heading(slide, s.get("title", ""))
    items = s["_items"]
    if s.get("text"):
        d.text(slide, 0.8, 1.55, 11.7, 0.7, s["text"], 18, "muted")
        d.bullets(slide, 0.8, 2.35, 11.7, 4.4, items)
    else:
        d.bullets(slide, 0.8, 1.6, 11.7, 5.15, items)
    d.footer(slide, n)
    return slide, s.get("title", "")


def two_column(d: Deck, s: dict, n: int):
    slide = d.new()
    d.heading(slide, s.get("title", ""))
    cols = [s.get("left") or {}, s.get("right") or {}]
    pairs = [_items(c.get("bullets")) for c in cols]
    size = min(_fit(p, 5.5 * 72, 4.4 * 72) or 14 for p in pairs if p) if any(pairs) else 18
    for i, (col, items) in enumerate(zip(cols, pairs)):
        x = 0.8 + i * 6.05
        d.rect(slide, x, 1.6, 5.75, 5.15, "light")
        if col.get("heading"):
            d.text(slide, x + 0.25, 1.75, 5.3, 0.6, col["heading"], 22, "accent", bold=True)
        d.bullets(slide, x + 0.2, 2.45, 5.4, 4.2, items, size=size)
    d.footer(slide, n)
    return slide, s.get("title", "")


def image(d: Deck, s: dict, n: int):
    slide = d.new()
    d.heading(slide, s.get("title", ""))
    items = s["_items"]
    if items or s.get("text"):
        left = s.get("image_side") == "left"
        ix, tx = (0.8, 7.35) if left else (7.0, 0.8)
        pic = d.picture(slide, s["image"], ix, 1.6, 5.5, 4.75, s.get("fit", "contain"))
        if s.get("caption"):
            d.text(slide, ix, (pic.top + pic.height) / 914400 + 0.1, 5.5, 0.4, s["caption"], 12, "muted",
                   align=PP_ALIGN.CENTER)
        if s.get("text"):
            d.text(slide, tx, 1.6, 5.2, 1.0, s["text"], 18, "muted")
        d.bullets(slide, tx, 2.6 if s.get("text") else 1.6, 5.2, 4.15 if s.get("text") else 5.15, items)
    else:
        pic = d.picture(slide, s["image"], 0.8, 1.55, 11.7, 4.85, s.get("fit", "contain"))
        if s.get("caption"):
            d.text(slide, 0.8, (pic.top + pic.height) / 914400 + 0.1, 11.7, 0.4, s["caption"], 13, "muted",
                   align=PP_ALIGN.CENTER)
    d.footer(slide, n)
    return slide, s.get("title", "")


def full_image(d: Deck, s: dict, n: int):
    slide = d.new()
    d.picture(slide, s["image"], 0, 0, SLIDE_W, SLIDE_H, s.get("fit", "cover"))
    if s.get("title") or s.get("caption"):
        d.rect(slide, 0, 5.35, SLIDE_W, 2.15, "000000", alpha=55)
        if s.get("title"):
            d.text(slide, 0.8, 5.55, 11.7, 0.9, s["title"], 32, "FFFFFF", bold=True)
        if s.get("caption"):
            d.text(slide, 0.8, 6.4, 11.7, 0.6, s["caption"], 16, "E5E7EB")
    return slide, s.get("title") or "（整页图片）"


def table(d: Deck, s: dict, n: int):
    slide = d.new()
    d.heading(slide, s.get("title", ""))
    headers = [str(h) for h in s.get("headers") or []]
    rows = [[("" if c is None else str(c)) for c in r] for r in s["_rows"]]
    cols = max([len(headers)] + [len(r) for r in rows]) or 1
    data = ([headers] if headers else []) + rows
    size = 14 if cols <= 4 and len(data) <= 8 else 12 if cols <= 6 else 11
    widths = [max([_units(r[j]) if j < len(r) else 1 for r in data] + [2]) for j in range(cols)]
    widths = [min(max(w, 3), 18) for w in widths]
    total_w = 11.7
    row_h = 0.42 if size >= 14 else 0.36
    shape = slide.shapes.add_table(len(data), cols, Inches(0.8), Inches(1.6), Inches(total_w),
                                   Inches(min(row_h * len(data), 5.1)))
    tbl = shape.table
    for j, w in enumerate(widths):
        tbl.columns[j].width = Inches(total_w * w / sum(widths))
    for i, row in enumerate(data):
        head = bool(headers) and i == 0
        for j in range(cols):
            cell = tbl.cell(i, j)
            cell.fill.solid()
            cell.fill.fore_color.rgb = d.color("accent" if head else ("light" if i % 2 == 0 else "bg"))
            cell.margin_left = cell.margin_right = Inches(0.08)
            tf = cell.text_frame
            tf.word_wrap = True
            p = tf.paragraphs[0]
            text = row[j] if j < len(row) else ""
            if re.fullmatch(r"[-+]?[\d,]+(\.\d+)?%?", text.replace(" ", "")):
                p.alignment = PP_ALIGN.RIGHT
            d.runs(p, text, size, "on_accent" if head else "text", bold=head)
    d.tables += 1
    if s.get("caption"):
        d.text(slide, 0.8, 6.55, 11.7, 0.35, s["caption"], 11, "muted")
    d.footer(slide, n)
    return slide, s.get("title", "")


def chart(d: Deck, s: dict, n: int):
    slide = d.new()
    d.heading(slide, s.get("title", ""))
    kind = str(s.get("chart") or "column")
    if kind not in CHARTS:
        raise ScriptError(f"第 {n} 页：chart 只能是 {'/'.join(CHARTS)}")
    cats = [str(c) for c in s.get("categories") or []]
    series = s.get("series") or []
    if not cats or not series:
        raise ScriptError(f"第 {n} 页：图表需要 categories 和 series")
    data = CategoryChartData()
    data.categories = cats
    for ser in series:
        values = ser.get("values") or []
        if len(values) != len(cats):
            raise ScriptError(f"第 {n} 页：系列「{ser.get('name', '')}」的数值个数要和 categories 一致")
        try:
            data.add_series(str(ser.get("name") or "数值"), [float(v) for v in values])
        except (TypeError, ValueError):
            raise ScriptError(f"第 {n} 页：图表数值必须是数字（不要带单位和千分位逗号）")
    note = s["_items"]
    w = 7.6 if note else 11.7
    frame = slide.shapes.add_chart(CHARTS[kind], Inches(0.8), Inches(1.6), Inches(w), Inches(5.15), data)
    ch = frame.chart
    ch.font.size = Pt(12)
    ch.font.color.rgb = d.color("text")
    ch.font.name = LATIN_FONT
    pie = kind in ("pie", "doughnut")
    ch.has_legend = pie or len(series) > 1
    if ch.has_legend:
        ch.legend.position = XL_LEGEND_POSITION.BOTTOM
        ch.legend.include_in_layout = False
        ch.legend.font.color.rgb = d.color("text")
    plot = ch.plots[0]
    colors = d.t["chart"]
    if pie:
        plot.vary_by_categories = True
        plot.has_data_labels = True
        plot.data_labels.show_percentage = True
        plot.data_labels.show_value = False
        plot.data_labels.number_format = "0%"
        plot.data_labels.number_format_is_linked = False
        for i, point in enumerate(plot.series[0].points):
            point.format.fill.solid()
            point.format.fill.fore_color.rgb = RGBColor.from_string(colors[i % len(colors)])
    else:
        for i, ser in enumerate(plot.series):
            c = RGBColor.from_string(colors[i % len(colors)])
            if kind == "line":
                ser.format.line.color.rgb = c
                ser.format.line.width = Pt(2.5)
                ser.smooth = False
                ser.marker.format.fill.solid()
                ser.marker.format.fill.fore_color.rgb = c
                ser.marker.format.line.color.rgb = c
            else:
                ser.format.fill.solid()
                ser.format.fill.fore_color.rgb = c
        if len(series) == 1 and len(cats) <= 12:
            plot.has_data_labels = True
            plot.data_labels.font.size = Pt(11)
            plot.data_labels.font.color.rgb = d.color("text")
        for axis in (ch.category_axis, ch.value_axis):
            axis.tick_labels.font.color.rgb = d.color("muted")
            axis.format.line.color.rgb = d.color("light")
        ch.value_axis.major_gridlines.format.line.color.rgb = d.color("light")
    if note:
        d.bullets(slide, 8.7, 1.8, 3.9, 4.9, note)
    d.charts += 1
    d.footer(slide, n)
    return slide, s.get("title", "")


def big_number(d: Deck, s: dict, n: int):
    slide = d.new()
    if s.get("title"):
        d.heading(slide, s["title"])
    numbers = s.get("numbers") or [{"value": s.get("number", ""), "label": s.get("label", "")}]
    numbers = [x for x in numbers if str(x.get("value", "")).strip()][:4]
    if not numbers:
        raise ScriptError(f"第 {n} 页：大数字页需要 number 或 numbers")
    w = 11.7 / len(numbers)
    size = 96 if len(numbers) == 1 else 66 if len(numbers) == 2 else 50
    for i, item in enumerate(numbers):
        x = 0.8 + i * w
        d.text(slide, x, 2.0, w - 0.2, 1.8, item["value"], size, "accent", bold=True, align=PP_ALIGN.CENTER,
               anchor=MSO_ANCHOR.BOTTOM)
        if item.get("label"):
            d.text(slide, x, 3.95, w - 0.2, 0.7, item["label"], 22 if len(numbers) == 1 else 18, "text",
                   align=PP_ALIGN.CENTER)
    if s.get("text"):
        d.text(slide, 1.5, 5.0, 10.3, 1.4, s["text"], 18, "muted", align=PP_ALIGN.CENTER)
    d.footer(slide, n)
    return slide, s.get("title") or numbers[0]["value"]


def quote(d: Deck, s: dict, n: int):
    slide = d.new("light")
    d.text(slide, 1.0, 0.9, 2, 1.6, "“", 120, "accent", bold=True)
    text = str(s.get("text") or "")
    size = 32 if _units(text) <= 40 else 26 if _units(text) <= 80 else 22
    d.text(slide, 1.6, 2.2, 10.2, 3.0, text, size, "title", bold=True, anchor=MSO_ANCHOR.MIDDLE)
    if s.get("author"):
        d.text(slide, 1.6, 5.4, 10.2, 0.6, "—— " + str(s["author"]), 18, "muted", align=PP_ALIGN.RIGHT)
    d.footer(slide, n)
    return slide, text[:20]


def steps(d: Deck, s: dict, n: int):
    slide = d.new()
    d.heading(slide, s.get("title", ""))
    items = s["_steps"]
    count = len(items)
    w = 11.7 / count
    y = 2.9
    d.rect(slide, 0.8 + w / 2, y + 0.33, w * (count - 1), 0.05, "accent2")
    for i, item in enumerate(items):
        cx = 0.8 + w * i + w / 2
        dot = d.rect(slide, cx - 0.35, y, 0.7, 0.7, "accent", shape=MSO_SHAPE.OVAL)
        tf = dot.text_frame
        tf.margin_left = tf.margin_right = 0
        p = tf.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        d.runs(p, str(item.get("_no", i + 1)), 16, "on_accent", bold=True)
        if isinstance(item, dict):
            d.text(slide, cx - w / 2 + 0.1, y + 0.95, w - 0.2, 0.6, item.get("title", ""), 18, "title", bold=True,
                   align=PP_ALIGN.CENTER)
            if item.get("text"):
                size = 14 if _units(item["text"]) * 14 / 72 < (w - 0.2) * 3 else 12
                d.text(slide, cx - w / 2 + 0.1, y + 1.6, w - 0.2, 2.4, item["text"], size, "muted",
                       align=PP_ALIGN.CENTER)
    d.footer(slide, n)
    return slide, s.get("title", "")


def ending(d: Deck, s: dict, n: int):
    slide = d.new("accent")
    d.text(slide, 0.8, 2.6, 11.7, 1.4, s.get("title") or "谢谢", 54, "on_accent", bold=True, align=PP_ALIGN.CENTER,
           anchor=MSO_ANCHOR.MIDDLE)
    if s.get("subtitle"):
        d.text(slide, 0.8, 4.1, 11.7, 0.8, s["subtitle"], 20, "on_accent", align=PP_ALIGN.CENTER)
    return slide, s.get("title") or "谢谢"


BUILD = {"cover": cover, "section": section, "bullets": bullets, "two_column": two_column, "image": image,
         "full_image": full_image, "table": table, "chart": chart, "big_number": big_number, "quote": quote,
         "steps": steps, "ending": ending}


# ---------------------------------------------------------------- 拆页与生成
def expand(slides: list) -> list:
    """把一页放不下的内容拆成多页（标题加「（续）」）。"""
    out = []
    for i, raw in enumerate(slides, 1):
        if not isinstance(raw, dict):
            raise ScriptError(f"第 {i} 页必须是对象，例如 {{\"layout\": \"bullets\", \"title\": \"...\", \"bullets\": [...]}}")
        s = dict(raw)
        layout = str(s.get("layout") or ("image" if s.get("image") else "bullets"))
        if layout not in BUILD:
            raise ScriptError(f"第 {i} 页：没有「{layout}」版式，可用：{'、'.join(f'{k}（{v}）' for k, v in LAYOUTS.items())}")
        s["layout"] = layout
        if layout in ("image", "full_image") and not s.get("image"):
            raise ScriptError(f"第 {i} 页：{LAYOUTS[layout]}页需要 image（授权文件夹里的图片路径）")
        s["_items"] = _items(s.get("bullets"))
        title = str(s.get("title") or "")
        if layout == "bullets":
            height = (4.4 if s.get("text") else 5.15) * 72
            for k, chunk in enumerate(_chunks(s["_items"], 11.7 * 72, height)):
                out.append(dict(s, _items=chunk, title=title if k == 0 else f"{title}（续）",
                                text=s.get("text") if k == 0 else ""))
        elif layout == "table":
            rows = s.get("rows") or []
            if not rows and not s.get("headers"):
                raise ScriptError(f"第 {i} 页：表格需要 headers 和 rows")
            for k in range(0, max(len(rows), 1), MAX_TABLE_ROWS):
                out.append(dict(s, _rows=rows[k:k + MAX_TABLE_ROWS], title=title if k == 0 else f"{title}（续）"))
        elif layout == "steps":
            items = [x if isinstance(x, dict) else {"title": str(x)} for x in s.get("steps") or []]
            if not items:
                raise ScriptError(f"第 {i} 页：流程页需要 steps")
            per = math.ceil(len(items) / math.ceil(len(items) / MAX_STEPS))
            for k in range(0, len(items), per):
                part = [dict(x, _no=k + j + 1) for j, x in enumerate(items[k:k + per])]
                out.append(dict(s, _steps=part, title=title if k == 0 else f"{title}（续）"))
        else:
            out.append(s)
    return out


def main(data: dict) -> str:
    slides = data.get("slides") or []
    if not isinstance(slides, list) or (not slides and not data.get("title")):
        raise ScriptError("缺少 slides（每页一个对象），格式见 office-docs 的说明")
    full, shown = output_path(data, ".pptx")
    deck = Deck(str(data.get("theme") or "business"), str(data.get("title") or ""))
    pages = expand(slides)
    if data.get("title"):
        pages.insert(0, {"layout": "cover", **{k: data.get(k) for k in ("title", "subtitle", "author", "date")}})
    if len(pages) > MAX_SLIDES:
        raise ScriptError(f"一共 {len(pages)} 页，超过 {MAX_SLIDES} 页上限，请精简内容")
    for n, s in enumerate(pages, 1):
        slide, label = BUILD[s["layout"]](deck, s, n)
        if s.get("notes"):
            slide.notes_slide.notes_text_frame.text = str(s["notes"])
        extra = f"（图：{s['image']}）" if s.get("image") else ""
        deck.outline.append(f"{n}. 【{LAYOUTS[s['layout']]}】{str(label).replace('**', '')}{extra}")
    deck.prs.core_properties.title = deck.title or shown
    save(deck.prs, full)
    parts = [f"{len(pages)} 页"] + [f"{v} {k}" for k, v in (("张图", deck.images), ("个图表", deck.charts),
                                                             ("个表格", deck.tables)) if v]
    return f"已生成 PPT：{shown}（{'，'.join(parts)}）\n每页大纲：\n" + "\n".join(deck.outline)


if __name__ == "__main__":
    run(main)
