"""
test_pptx.py —— PPT 生成、图片读取和插图的固定测试题
- make_pptx.py 真实运行：全部版式、自动拆页、主题、图表、备注、每页大纲；
- 图片只能用授权文件夹里的相对路径，webp 自动转换，Word 也能插图；
- read_image 工具：格式尺寸、越界和非图片拒绝；工具可用性和调用记录的显示。
授权清单、用户库都在临时目录，不会动你真实的设置。
运行：scripts/test.sh pptx
"""

import _setup  # noqa: F401
import os
import tempfile

TMP = tempfile.mkdtemp(prefix="pptx-test-")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["KB_DB"] = os.path.join(TMP, "kb.sqlite")
os.environ["OCR_ENGINE"] = "none"
os.environ.pop("VISION_MODEL", None)

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"

from PIL import Image  # noqa: E402
from pptx import Presentation  # noqa: E402

from meagent.agent import policy, records  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.tools import workspace  # noqa: E402
from meagent.tools.registry import TOOLS_BY_NAME  # noqa: E402

users.create_root("root", "root-pass-1")
ROOT_USER = users.list_users()[0]
FOLDER = os.path.realpath(tempfile.mkdtemp(prefix="granted-", dir=TMP))
OUTSIDE = os.path.realpath(tempfile.mkdtemp(prefix="outside-", dir=TMP))
with workspace.owner(ROOT_USER["id"]):
    workspace.add_grant(FOLDER, "readwrite")

os.makedirs(os.path.join(FOLDER, "素材"))
Image.new("RGB", (1600, 900), (37, 99, 235)).save(os.path.join(FOLDER, "素材", "横图.png"))
Image.new("RGB", (600, 900), (250, 200, 60)).save(os.path.join(FOLDER, "素材", "竖图.jpg"))
Image.new("RGB", (500, 500), (20, 160, 90)).save(os.path.join(FOLDER, "素材", "方图.webp"))
Image.new("RGB", (100, 100)).save(os.path.join(OUTSIDE, "外部.png"))
with open(os.path.join(FOLDER, "说明.txt"), "w") as f:
    f.write("不是图片")

SLIDES = [
    {"layout": "section", "index": "01", "title": "年度回顾", "subtitle": "收入与项目"},
    {"layout": "bullets", "title": "收入增长 **35%**", "text": "导语",
     "bullets": ["一", {"text": "二", "sub": ["甲", "乙"]}, "三", "四", "五", "六", "七", "八"], "notes": "先讲结论"},
    {"layout": "two_column", "title": "对比", "left": {"heading": "好", "bullets": ["a"]},
     "right": {"heading": "改进", "bullets": ["b"]}},
    {"layout": "image", "title": "新工厂", "image": "素材/横图.png", "bullets": ["产能 +40%"], "caption": "外景"},
    {"layout": "image", "title": "竖图", "image": "素材/竖图.jpg", "image_side": "left"},
    {"layout": "full_image", "image": "素材/方图.webp", "title": "整页图"},
    {"layout": "table", "title": "明细", "headers": ["区域", "收入"], "rows": [[f"区{i}", i * 10] for i in range(12)]},
    {"layout": "chart", "title": "趋势", "chart": "line", "categories": ["Q1", "Q2"],
     "series": [{"name": "2025", "values": [1, 2]}, {"name": "2026", "values": [2, 3]}]},
    {"layout": "chart", "title": "构成", "chart": "pie", "categories": ["A", "B", "C"],
     "series": [{"name": "占比", "values": [5, 3, 2]}], "bullets": ["A 最大"]},
    {"layout": "big_number", "title": "关键数字", "numbers": [{"value": "35%", "label": "增长"}]},
    {"layout": "quote", "text": "把客户的问题当成自己的问题。", "author": "价值观"},
    {"layout": "steps", "title": "路径", "steps": [{"title": f"第{i}步"} for i in range(1, 7)]},
    {"layout": "ending"},
]


def _run(script, payload):
    with users.acting_as(ROOT_USER), workspace.owner(ROOT_USER["id"]), workspace.scope(FOLDER):
        return workspace.run_skill_script({"skill": "office-docs", "script": script, "input": payload})


def _texts(slide):
    return " ".join(s.text_frame.text for s in slide.shapes if s.has_text_frame)


def test_all_layouts_and_auto_split():
    out = _run("make_pptx.py", {"path": "汇报/年度.pptx", "title": "年度总结", "subtitle": "财务部",
                                "theme": "tech", "slides": SLIDES})
    assert out.startswith("退出码 0") and "已生成 PPT" in out, out
    prs = Presentation(os.path.join(FOLDER, "汇报", "年度.pptx"))
    slides = list(prs.slides)
    # 封面 + 13 页，要点 8 条拆 1 页、表格 12 行拆 1 页、流程 6 步拆 1 页
    assert len(slides) == 17, len(slides)
    assert "17 页" in out and "3 张图" in out and "2 个图表" in out and "2 个表格" in out, out
    assert "每页大纲" in out and "【封面】年度总结" in out and "收入增长 35%" in out and "**" not in out.split("每页大纲")[1]
    assert "（续）" in out
    assert "年度总结" in _texts(slides[0])
    assert slides[2].has_notes_slide and "先讲结论" in slides[2].notes_slide.notes_text_frame.text
    pictures = [sh for s in slides for sh in s.shapes if sh.shape_type == 13]
    assert len(pictures) == 3
    charts = [sh.chart for s in slides for sh in s.shapes if sh.has_chart]
    assert len(charts) == 2 and charts[1].plots[0].vary_by_categories
    steps = [s for s in slides if "路径" in _texts(s)]
    assert len(steps) == 2 and "第3步" in _texts(steps[0]) and "第4步" in _texts(steps[1])
    assert prs.slide_width / prs.slide_height > 1.7


def test_image_paths_are_confined():
    for bad in ("../outside.png", os.path.join(OUTSIDE, "外部.png"), "素材/不存在.png", "说明.txt"):
        out = _run("make_pptx.py", {"path": f"坏/{abs(hash(bad))}.pptx",
                                    "slides": [{"layout": "image", "title": "x", "image": bad}]})
        assert "错误" in out and "已生成" not in out, (bad, out)
    assert not os.path.exists(os.path.join(FOLDER, "坏"))


def test_bad_input_messages():
    out = _run("make_pptx.py", {"path": "x.pptx", "slides": [{"layout": "nope"}]})
    assert "nope" in out and "错误" in out, out
    out = _run("make_pptx.py", {"path": "y.pptx", "slides": [
        {"layout": "chart", "chart": "column", "categories": ["a", "b"], "series": [{"name": "s", "values": ["1万", 2]}]}]})
    assert "数字" in out and "错误" in out, out
    _run("make_pptx.py", {"path": "z.pptx", "slides": [{"layout": "ending"}]})
    again = _run("make_pptx.py", {"path": "z.pptx", "slides": [{"layout": "ending"}]})
    assert "已存在" in again


def test_docx_images():
    import docx
    md = "# 报告\n正文\n\n![新工厂外景](素材/横图.png)\n\n![](素材/方图.webp)\n\n结尾"
    out = _run("make_docx.py", {"path": "图文.docx", "markdown": md})
    assert "已生成 Word" in out and "2 张图" in out, out
    d = docx.Document(os.path.join(FOLDER, "图文.docx"))
    assert len(d.inline_shapes) == 2
    assert "新工厂外景" in "\n".join(p.text for p in d.paragraphs)
    bad = _run("make_docx.py", {"path": "坏图.docx", "markdown": "![x](../a.png)"})
    assert "错误" in bad and not os.path.exists(os.path.join(FOLDER, "坏图.docx"))


def _read_image(path):
    with users.acting_as(ROOT_USER), workspace.owner(ROOT_USER["id"]), workspace.scope(FOLDER):
        return TOOLS_BY_NAME["read_image"].invoke(path)


def test_read_image_tool():
    out = _read_image("素材/横图.png")
    assert out.startswith("图片 横图.png（PNG，1600×900，") and "识别 0 字" in out, out
    assert "VISION_MODEL" in out
    assert "WEBP，500×500" in _read_image("素材/方图.webp")
    assert "不是支持的图片格式" in _read_image("说明.txt")
    assert "不在" in _read_image(os.path.join(OUTSIDE, "外部.png"))
    assert "不存在" in _read_image("素材/没有.png")


def test_policy_and_records():
    rw = [{"path": FOLDER, "mode": "readwrite"}]
    names = list(TOOLS_BY_NAME)
    avail, _ = policy.tool_availability("把素材里的图片做成 PPT", 0, 3, names, rw, script_count=3)
    assert "read_image" in avail and policy.wants_file("做个幻灯片")
    avail, why = policy.tool_availability("看图片", 0, 3, names, rw, local_tools=False, script_count=3)
    assert "read_image" not in avail and "普通用户" in why["read_image"]
    avail, why = policy.tool_availability("看图片", 0, 3, names, [], script_count=3)
    assert "read_image" not in avail
    assert records._tool_category("read_image") == "file"
    shown = records._display_input("run_skill_script", {"skill": "office-docs", "script": "make_pptx.py", "input": {
        "path": "汇报/a.pptx", "title": "t", "slides": [{"layout": "image", "image": "x.png"}, {"layout": "ending"}]}})
    assert shown == "office-docs/make_pptx.py → 汇报/a.pptx（3 页，1 张图）", shown
