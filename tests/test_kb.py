"""
test_kb.py —— 知识库固定测试题
- 解析、切片、扫描、权限过滤：不依赖任何服务；
- 建库 / 增量更新 / 重新建立 / 按权限检索：Elasticsearch 在运行时才测（用临时索引名，测完删除），
  向量用简单的字符哈希代替，速度快、结果稳定；
- 真实 BGE-M3：模型文件和 llama-cpp-python 都在时，额外测一次语义相似度。
用户库、知识库目录、文件清单都放在临时目录里，不会动你真实的数据。
运行：python tests/test_kb.py
"""

import _setup  # noqa: F401
import math
import os
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="kb-test-")
KB = os.path.join(TMP, "meKnowledge")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = KB
os.environ["KB_DB"] = os.path.join(TMP, "kb.sqlite")
os.environ["KB_INDEX"] = f"kbtest_{os.getpid()}"
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from meagent.kb import core as kb  # noqa: E402
from meagent.auth import users  # noqa: E402

REAL_EMBED = kb.embed


def _write(rel: str, text: str) -> str:
    path = os.path.join(KB, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def make_samples():
    import docx
    import openpyxl
    import pymupdf
    from pptx import Presentation
    from pptx.util import Inches

    os.makedirs(os.path.join(KB, "财务", "2025"), exist_ok=True)
    os.makedirs(os.path.join(KB, "研发"), exist_ok=True)
    d = docx.Document()
    d.add_paragraph("差旅报销制度：出差回来 15 天内提交报销单，附上发票原件。")
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "级别", "住宿标准"
    table.cell(1, 0).text, table.cell(1, 1).text = "经理", "每晚 600 元"
    d.save(os.path.join(KB, "财务", "2025", "报销制度.docx"))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "预算"
    ws.append(["部门", "季度", "预算"])
    ws.append(["研发部", "Q1", 120000])
    wb.save(os.path.join(KB, "财务", "预算.xlsx"))

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "系统架构"
    box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(6), Inches(1))
    box.text_frame.text = "网关把请求转发给订单服务和库存服务"
    prs.save(os.path.join(KB, "研发", "架构.pptx"))

    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "接口说明：查询订单用 GET /orders/{id}", fontname="china-s", fontsize=12)
    pdf.save(os.path.join(KB, "研发", "接口说明.pdf"))
    pdf.close()

    _write("研发/app.py", "def create_order(user_id, items):\n    \"\"\"创建订单并扣减库存\"\"\"\n    return {'ok': True}\n")
    _write("研发/notes.md", "# 发布流程\n每周四晚上发布，发布前跑完回归测试。\n")
    _write("公告.md", "公司年会定在一月十八日。\n")
    _write("README.md", "使用说明，不入库")
    _write(".hidden.md", "隐藏文件，不入库")
    with open(os.path.join(KB, "研发", "截图.png"), "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
    with open(os.path.join(KB, "财务", "旧表.doc"), "wb") as f:
        f.write(b"\xd0\xcf\x11\xe0")


def fake_embed(texts):
    """字符哈希向量：相同的字越多越相似。只用于测试流程，不代表真实效果。"""
    out = []
    for text in texts:
        v = [0.0] * 64
        for ch in text:
            v[ord(ch) % 64] += 1.0
        v[0] += 0.01
        out.append(v)
    return out


make_samples()
users.create_root("root", "root-pass-1")
ROOT = users.list_users()[0]
FIN, _ = users.create_user(ROOT, "fin", "fin-pass-11", "user", ["财务"])
DEV, _ = users.create_user(ROOT, "dev", "dev-pass-11", "user", ["研发"])
NOBODY, _ = users.create_user(ROOT, "nobody", "nob-pass-11", "user", [])
ADMIN, _ = users.create_user(ROOT, "adm", "adm-pass-11", "admin", ["研发"])


def test_parsers():
    root = KB
    assert "15 天内" in kb.parse(os.path.join(root, "财务/2025/报销制度.docx"))[0][1]
    assert "每晚 600 元" in kb.parse(os.path.join(root, "财务/2025/报销制度.docx"))[0][1]
    sheet = kb.parse(os.path.join(root, "财务/预算.xlsx"))
    assert sheet[0][0] == "工作表 预算" and "部门：研发部" in sheet[0][1] and "预算：120000" in sheet[0][1]
    slides = kb.parse(os.path.join(root, "研发/架构.pptx"))
    assert slides[0][0] == "第 1 页幻灯片" and "订单服务" in slides[0][1]
    pages = kb.parse(os.path.join(root, "研发/接口说明.pdf"))
    assert pages[0][0] == "第 1 页" and "GET /orders" in pages[0][1] and "接口说明" in pages[0][1]
    assert "创建订单" in kb.parse(os.path.join(root, "研发/app.py"))[0][1]
    for rel, word in (("研发/截图.png", "OCR"), ("财务/旧表.doc", ".docx")):
        try:
            kb.parse(os.path.join(root, rel))
            raise AssertionError(f"{rel} 应该被跳过")
        except kb.KBError as e:
            assert word in str(e)


def test_chunk():
    text = "\n".join(f"第{i}段：" + "内容" * 60 for i in range(30))
    pieces = kb.chunk(text)
    assert len(pieces) > 3
    assert all(len(p) <= kb.CHUNK_CHARS + kb.CHUNK_OVERLAP + 200 for p in pieces)
    long_para = "字" * 2000
    hard = kb.chunk(long_para)
    assert all(len(p) <= kb.CHUNK_CHARS for p in hard) and sum(len(p) for p in hard) >= 2000
    assert kb.chunk("  \n \n") == []


def test_scan_skips_readme_hidden():
    files = kb.scan()
    assert "README.md" not in files and ".hidden.md" not in files
    assert "公告.md" in files and "财务/2025/报销制度.docx" in files
    p = kb.pending()
    assert not p["built"] and len(p["added"]) == len(files) and not p["changed"] and not p["removed"]


def test_permission_filter():
    assert kb._folders_of("财务/2025/报销制度.docx") == ["财务", "财务/2025"]
    assert kb._folders_of("公告.md") == []
    assert kb._permission_filter(ROOT) is None
    assert kb._permission_filter(FIN) == [{"terms": {"folders": ["财务"]}}]
    assert kb._permission_filter(NOBODY) == []
    try:
        kb.search(NOBODY, "报销")
        raise AssertionError("没有权限的用户不能检索")
    except kb.KBError as e:
        assert "权限" in str(e)


def test_only_admin_can_start_jobs():
    try:
        kb.start("update", FIN)
        raise AssertionError("普通用户不能更新知识库")
    except kb.KBError as e:
        assert "管理员" in str(e)
    st = kb.status(FIN)
    assert "pending" not in st and "services" not in st and st["can_manage"] is False
    assert "pending" in kb.status(ADMIN)


def test_api_permissions():
    from fastapi.testclient import TestClient
    from meagent import api
    c = TestClient(api.app, base_url="http://127.0.0.1:8000")
    assert c.get("/kb/status").status_code == 401
    r = c.post("/auth/login", json={"username": "dev", "password": "dev-pass-11"})
    assert r.status_code == 200
    c.post("/auth/password", json={"old_password": "dev-pass-11", "new_password": "dev-pass-22"})
    assert c.post("/kb/job", json={"kind": "update"}).status_code == 403
    assert "pending" not in c.get("/kb/status").json()


def _es_running() -> bool:
    try:
        kb._es("GET", "/_cluster/health", timeout=3)
        return True
    except kb.KBError:
        return False


def _hits(user, query):
    return [h["path"] for h in kb.search(user, query, k=10)]


def test_build_update_rebuild_and_search():
    if not _es_running():
        print("   （Elasticsearch 没有运行，跳过建库和检索测试）")
        return
    kb.embed = fake_embed
    try:
        stats = kb.run("update")
        assert stats["kind"] == "首次建立", stats
        assert stats["indexed"] == 7 and stats["skipped"] == 2, stats
        assert kb.pending()["total"] == 0
        assert kb.readable_count(FIN) == 2 and kb.readable_count(DEV) == 4 and kb.readable_count(ROOT) == 7

        assert "财务/2025/报销制度.docx" in _hits(ROOT, "差旅报销 发票")
        assert "财务/2025/报销制度.docx" in _hits(FIN, "差旅报销 发票")
        assert all(p.startswith("研发/") for p in _hits(DEV, "差旅报销 发票 订单 年会"))
        assert all(p.startswith("财务/") for p in _hits(FIN, "订单服务 接口 年会 发布"))
        assert "公告.md" in _hits(ROOT, "年会") and "公告.md" not in _hits(DEV, "年会")
        hit = kb.search(ROOT, "订单 GET 接口说明")[0]
        assert hit["path"] == "研发/接口说明.pdf" and hit["location"] == "第 1 页", hit
        assert "来源：meKnowledge/研发/接口说明.pdf，第 1 页" in kb.format_hits([hit])

        # 每个任务开头自动检索一次：命中的片段进入 kb_hits，且只含该用户有权限的文件夹
        from meagent.agent import graph
        with users.acting_as(DEV):
            out = graph.retrieve_memory({"task": "订单接口说明"})
        assert "meKnowledge/研发/" in out["kb_hits"] and "meKnowledge/财务/" not in out["kb_hits"], out["kb_hits"]
        assert any(c["name"] == "kb.auto_search" and c["ok"] for c in out["call_log"])
        with users.acting_as(NOBODY):
            out = graph.retrieve_memory({"task": "订单接口说明"})
        assert out["kb_hits"] == "" and not any(c["name"] == "kb.auto_search" for c in out["call_log"])

        time.sleep(0.05)
        _write("研发/notes.md", "# 发布流程\n改成每周二上午发布，灰度一小时。\n")
        os.utime(os.path.join(KB, "公告.md"))
        _write("研发/新功能.md", "退款功能：七天无理由退款。\n")
        os.remove(os.path.join(KB, "财务", "预算.xlsx"))
        p = kb.pending()
        assert sorted(p["changed"]) == ["公告.md", "研发/notes.md"] and p["added"] == ["研发/新功能.md"], p
        assert p["removed"] == ["财务/预算.xlsx"]
        stats = kb.run("update")
        assert stats["kind"] == "增量更新" and stats["indexed"] == 2 and stats["unchanged"] == 1, stats
        assert stats["removed"] == 1, stats
        assert "研发/新功能.md" in _hits(DEV, "七天无理由退款")
        assert "财务/预算.xlsx" not in _hits(ROOT, "研发部 预算 Q1")
        notes = [h for h in kb.search(DEV, "发布流程 每周二") if h["path"] == "研发/notes.md"]
        assert notes and "每周二" in notes[0]["text"] and "每周四" not in notes[0]["text"]

        old = kb._alias_indices()
        stats = kb.run("rebuild")
        assert stats["kind"] == "重新建立" and stats["indexed"] == 7, stats
        new = kb._alias_indices()
        assert len(new) == 1 and new != old
        assert kb._es("GET", f"/{old[0]}", ok=(200, 404)).get("status") == 404
        assert "研发/新功能.md" in _hits(DEV, "七天无理由退款")
    finally:
        kb.embed = REAL_EMBED
        for index in kb._alias_indices():
            kb._es("DELETE", f"/{index}", ok=(200, 404))


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def test_real_bge_m3():
    import importlib.util
    if not (os.path.exists(kb.EMBED_GGUF) and importlib.util.find_spec("llama_cpp")):
        print("   （没有 BGE-M3 模型或 llama-cpp-python，跳过真实向量测试）")
        return
    q, near, far = REAL_EMBED(["怎么报销差旅费", "出差回来以后提交报销单和发票", "Python 列表推导式的写法"])
    assert len(q) == 1024
    assert _cos(q, near) > _cos(q, far) + 0.05, (_cos(q, near), _cos(q, far))


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ 知识库测试全部通过")
