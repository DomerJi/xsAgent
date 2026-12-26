"""
test_toolkit_steps.py —— 工具包第二到第四阶段：文档提取（Word / PDF / 图片）、异常值 / 趋势 / 规律、导出异常清单、
创建向导、普通用户自建工具包的权限、接口连接（安全限制和调用）
不依赖真实模型、网络和文字识别：大模型用本地模拟模型或替身函数，图片识别和接口调用用替身。
运行：scripts/test.sh toolkit_steps
"""
import _setup  # noqa: F401
import datetime as dt
import json
import os
import tempfile
import uuid

TMP = tempfile.mkdtemp(prefix="tk-steps-")
os.environ["CUSTOMTOOL_DIR"] = os.path.join(TMP, "customtools")
os.environ["CUSTOMTOOL_CACHE_DIR"] = os.path.join(TMP, "cache")
os.environ["TOOLKIT_EXPORT_DIR"] = os.path.join(TMP, "exports")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["OCR_ENGINE"] = "none"
os.environ.pop("ERP_TOKEN", None)

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from langgraph.types import Command  # noqa: E402
from meagent.agent.graph import build_graph, pack_run_result, thread_config  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.customtool import connectors, docs, extract, ops, runner, store, wizard  # noqa: E402
from meagent.customtool.__main__ import INVOICES, TAXI, _invoice_text, write_demo  # noqa: E402
from meagent.customtool.model import ToolkitError  # noqa: E402
from meagent.tools import workspace  # noqa: E402

for sub in ("财务", "研发"):
    os.makedirs(os.path.join(os.environ["KB_DIR"], sub), exist_ok=True)
users.create_root("root", "root-pass-1")
ROOT = users.list_users()[0]
ADMIN, _ = users.create_user(ROOT, "adm", "adm-pass-11", "admin", [])
FIN, _ = users.create_user(ROOT, "fin", "fin-pass-11", "user", ["财务"])
DEV, _ = users.create_user(ROOT, "dev", "dev-pass-11", "user", ["研发"])

FOLDER = os.path.realpath(os.path.join(TMP, "演示"))
os.makedirs(FOLDER)
write_demo(FOLDER)
with workspace.owner(ADMIN["id"]):
    workspace.add_grant(FOLDER, "read")

# 图片识别的替身：出租车发票图片返回它上面画的文字
docs.ocr_image = lambda path: "\n".join(_invoice_text(*TAXI[1:]))
RATES = {"result": "success", "rates": {"CNY": 1, "USD": 0.1389, "EUR": 0.1302, "JPY": 21.05}}
connectors.request = lambda conn, endpoint, params: RATES

APP = build_graph(checkpoint=True)


def _state_user(u):
    return {k: u[k] for k in ("id", "username", "role", "kb_folders")}


def run_graph(user, toolkit, folder=FOLDER):
    cfg = thread_config(f"t-{uuid.uuid4().hex}")
    data = pack_run_result(APP, cfg, APP.invoke({"task": "检查", "messages": [], "folder": folder,
                                                 "user": _state_user(user), "toolkit": toolkit}, cfg))
    data["cfg"] = cfg
    return data


def choose(data, label):
    out = pack_run_result(APP, data["cfg"], APP.invoke(Command(resume={"approved": True, "choice": label}), data["cfg"]))
    out["cfg"] = data["cfg"]
    return out


def run_direct(tid, pick=lambda p: p["options"][0], llm=None):
    tk = store.get(tid, ADMIN)
    with workspace.owner(ADMIN["id"]), workspace.scope(FOLDER):
        return runner.run(tk, FOLDER, ADMIN, pick, "检查", llm=llm)


# ---------------------------------------------------------------- 计算
def test_new_check_rules_and_ops():
    rows = [{"_src": f"r{i}", "金额": a, "税额": b, "价税合计": c} for i, (a, b, c) in
            enumerate([(100.0, 13.0, 113.0), (100.0, 13.0, 120.0)])]
    fails = ops.check(rows, {"rule": "sum_equals", "fields": ["金额", "税额"], "equals": "价税合计"})
    assert len(fails) == 1 and "差 7.00" in fails[0]["message"]
    today = ops.today()
    due = [{"_src": "a", "到期": today + dt.timedelta(days=10)}, {"_src": "b", "到期": today - dt.timedelta(days=3)},
           {"_src": "c", "到期": today + dt.timedelta(days=100)}]
    msgs = [f["message"] for f in ops.check(due, {"rule": "due", "fields": ["到期"], "days": 30})]
    assert msgs == [f"到期 {(today + dt.timedelta(days=10)).isoformat()}，10 天后到期",
                    f"到期 {(today - dt.timedelta(days=3)).isoformat()} 已过期 3 天"]
    assert len(ops.check([{"_src": "x", "币种": "XYZ"}], {"rule": "in_list", "fields": ["币种"], "values": ["USD"]})) == 1

    data = [{"_src": str(i), "金额": float(v), "币种": c} for i, (v, c) in enumerate([(10, "USD"), (20, "EUR"), (5, "XYZ")])]
    missing = ops.lookup(data, [{"币种": "usd", "汇率": 0.5}, {"币种": "EUR", "汇率": 0.25}], "币种", "币种", ["汇率"])
    assert [r["_src"] for r in missing] == ["2"] and data[0]["汇率"] == 0.5
    failed = ops.compute(data, "人民币", "金额 / 汇率")
    assert data[0]["人民币"] == 20.0 and data[1]["人民币"] == 80.0 and [r["_src"] for r, _ in failed] == ["2"]

    values = [{"_src": str(i), "金额": float(v), "类": "a"} for i, v in enumerate([100, 110, 95, 105, 98, 102, 5000])]
    found = ops.anomaly(values, "金额", "iqr", 1.5, "类")
    assert [f["row"]["_src"] for f in found] == ["6"] and "偏高" in found[0]["message"]


def test_trend_and_pattern():
    rows = []
    for month, total in ((7, 1000), (8, 1100), (9, 1300), (10, 1600)):
        rows += [{"_src": f"{month}-{i}", "日期": dt.date(2026, month, 5 + i), "金额": total / 2, "类": "差旅"} for i in range(2)]
    res = ops.trend(rows, "日期", "金额", "month", "类", 15, None, 3)
    messages = [a["message"] for a in res["alerts"]]
    assert any("2026-10" in m and "增长 23.1%" in m for m in messages)
    assert any("连续 3 期上升" in m for m in messages)
    assert res["series"]["差旅"][-1] == ("2026-10", 1600.0, 23.1)

    rows = [{"_src": f"s{i}", "供应商": "京东", "日期": dt.date(2026, 11, 18), "金额": v} for i, v in enumerate([4800.0, 4900.0])]
    rows += [{"_src": f"e{i}", "供应商": "全聚德", "日期": dt.date(2026, m, 29), "金额": 2000.0} for i, m in enumerate(range(6, 12))]
    res = ops.pattern(rows, ["供应商"], "金额", 5, 1000, 5000, 3, "日期")
    text = "\n".join(res["findings"])
    assert "疑似拆分：供应商 京东 2026-11-18 共 2 笔" in text
    assert "整数金额" in text and "月末集中" in text


# ---------------------------------------------------------------- 文档提取
def test_extract_invoice_pdf_by_rules_and_cache():
    step = {"op": "extract", "preset": "invoice", "fields": {}, "types": {}}
    path = os.path.join(FOLDER, "发票", "培训费.pdf")
    rows, info = extract.extract_rows(path, "培训费.pdf", step, llm=None)
    assert info == {"how": "文字", "by": "规则"}
    row = rows[0]
    assert row["发票号码"] == INVOICES[3][1] and row["开票日期"] == dt.date(2026, 11, 12)
    assert (row["金额"], row["税额"], row["价税合计"]) == (5000.0, 300.0, 5800.0)
    assert row["销售方名称"] == "北京知行教育咨询有限公司" and row["购买方名称"] == "北京示例科技有限公司"

    calls = []

    def fake_llm(prompt):
        calls.append(prompt)
        return '```json\n{"发票号码": "24312000000123456783", "价税合计": "5,800.00", "销售方名称": "北京知行教育咨询有限公司"}\n```'

    rows, info = extract.extract_rows(path, "培训费.pdf", step, llm=fake_llm)
    assert info["by"] == "大模型" and rows[0]["价税合计"] == 5800.0 and rows[0]["税额"] == 300.0  # 大模型没给的用规则补上
    rows, info = extract.extract_rows(path, "培训费.pdf", step, llm=fake_llm)
    assert info["by"] == "缓存" and len(calls) == 1 and rows[0]["税额"] == 300.0


def test_extract_contract_from_word_and_pdf():
    step = {"op": "extract", "preset": "contract", "fields": {"付款方式": ""}, "types": {}}
    folder = os.path.join(FOLDER, "合同")
    by_no = {}
    for name in sorted(os.listdir(folder)):
        rows, _ = extract.extract_rows(os.path.join(folder, name), name, step)
        by_no[rows[0]["合同编号"]] = rows[0]
    assert set(by_no) == {"HT-2026-001", "HT-2026-002", "HT-2026-003", "HT-2026-004"}
    assert by_no["HT-2026-001"]["合同金额"] == 1200000.0 and by_no["HT-2026-001"]["合同名称"] == "办公楼租赁合同"
    assert by_no["HT-2026-002"]["乙方"] == "深圳云图软件有限公司"  # 这一份是 PDF
    assert by_no["HT-2026-004"]["到期日期"] is None
    assert isinstance(by_no["HT-2026-003"]["到期日期"], dt.date)


def test_ocr_lines_are_ordered_by_position():
    boxes = [{"t": "右", "x": 0.6, "y": 0.1, "h": 0.05}, {"t": "左", "x": 0.1, "y": 0.105, "h": 0.05},
             {"t": "第二行", "x": 0.1, "y": 0.3, "h": 0.05}]
    assert docs._lines(boxes) == "左  右\n第二行"


def test_word_and_pdf_tables_can_be_loaded():
    import docx
    import pymupdf
    from meagent.customtool.readers import load_rows
    d = docx.Document()
    d.add_paragraph("说明文字")
    table = d.add_table(rows=3, cols=2)
    for r, (a, b) in enumerate([("项目", "金额"), ("房租", "15,000.00"), ("水电", "820.5")]):
        table.cell(r, 0).text, table.cell(r, 1).text = a, b
    path = os.path.join(TMP, "表格.docx")
    d.save(path)
    rows = load_rows(path, {"项目": [], "金额": []}, {"金额": "number"}, label="表格.docx")
    assert [(r["项目"], r["金额"]) for r in rows] == [("房租", 15000.0), ("水电", 820.5)]

    doc = pymupdf.open()
    page = doc.new_page()
    for i, line in enumerate([("Item", "Amount"), ("Rent", "100"), ("Power", "20")]):
        for j, cell in enumerate(line):
            page.draw_rect(pymupdf.Rect(50 + j * 120, 50 + i * 24, 170 + j * 120, 74 + i * 24))
            page.insert_text((55 + j * 120, 67 + i * 24), cell)
    pdf = os.path.join(TMP, "table.pdf")
    doc.save(pdf)
    rows = load_rows(pdf, {"Item": [], "Amount": []}, {"Amount": "number"}, label="table.pdf")
    assert [(r["Item"], r["Amount"]) for r in rows] == [("Rent", 100.0), ("Power", 20.0)]


# ---------------------------------------------------------------- 示例工具包
def test_invoice_toolkit_through_graph_with_export():
    data = run_graph(ADMIN, "invoice_check")
    assert data["interrupted"] and "发票号码重复" in data["approval"]["question"], data.get("answer")
    data = choose(data, "去掉重复的发票再核对")
    assert data["interrupted"] and "对不上" in data["approval"]["question"]
    data = choose(data, "列入异常清单，继续")
    answer = data["answer"]
    assert not data["interrupted"]
    assert "1 个用文字识别" in answer and "出租车.png" in answer                    # 图片走文字识别
    assert "金额 + 税额 = 5,300.00" in answer                                       # 不勾稽
    assert "BX-1103" in answer and "BX-1107" in answer and "12,270.00" in answer   # 重复报销、没有发票、金额不一致
    assert "## 分析与建议" in answer
    name = answer.split("/toolkits/exports/")[1].split(")")[0]
    path = runner.export_path(ADMIN, name)
    import openpyxl
    ws = openpyxl.load_workbook(path).active
    assert ws.cell(1, 5).value == "说明" and ws.max_row > 5
    try:
        runner.export_path(FIN, name)  # 别人的异常清单拿不到
        raise AssertionError("应该报错")
    except ToolkitError:
        pass
    for bad in ("../x.xlsx", "a/b.xlsx", "x.txt"):
        try:
            runner.export_path(ADMIN, bad)
            raise AssertionError(bad)
        except ToolkitError:
            pass


def test_expense_toolkit_finds_planted_patterns():
    res = run_direct("expense_review")
    md = res["markdown"]
    assert "金额 48,000.00 明显偏高" in md
    assert "疑似拆分：供应商 京东 2026-11-18 共 3 笔" in md
    assert "「差旅费」2026-11" in md and "月末集中" in md
    assert "因果分析" in res["analysis_prompt"] and res["export"]


def test_contract_and_fx_toolkits():
    md = run_direct("contract_review")["markdown"]
    assert "已过期 12 天" in md and "25 天后到期" in md and "到期日期 为空" in md and "超过 100 万" in md
    md = run_direct("fx_expense")["markdown"]
    assert "调用接口 1 次，得到 4 行" in md and "币种 XYZ 没找到" in md and "折算后超过 5 万元" in md


# ---------------------------------------------------------------- 普通用户自建工具包
def _mine(tid="fin_check", scope=None, steps=None):
    return {"id": tid, "name": "我的检查", "scope": scope or [],
            "steps": steps or [{"id": "d", "op": "load", "input": {"source": "kb", "path": "财务"},
                                "fields": {"金额": ["金额"]}}, {"id": "r", "op": "report"}]}


def test_business_user_creates_and_manages_own_toolkit():
    tk = store.save(FIN, _mine(), new=True)
    assert tk["private"] and tk["created_by"] == "fin"                   # 没写 scope：只有自己能用
    assert "fin_check" in [t["id"] for t in store.list_for(FIN)]
    assert "fin_check" not in [t["id"] for t in store.list_for(DEV)]
    assert next(t for t in store.list_for(FIN) if t["id"] == "fin_check")["can_edit"]
    for bad, word in ((_mine("x1", scope=["研发"]), "不能共享"),
                      (_mine("x2", steps=[{"id": "d", "op": "load", "input": {"source": "kb", "path": "研发"},
                                           "fields": {"a": []}}]), "查阅权限")):
        try:
            store.save(FIN, bad, new=True)
            raise AssertionError(word)
        except ToolkitError as e:
            assert word in str(e), str(e)
    try:
        store.save(FIN, _mine(), new=True)
        raise AssertionError("id 重复应该报错")
    except ToolkitError as e:
        assert "已经有" in str(e)
    forged = dict(_mine(), created_by="adm", scope=["财务"])
    assert store.save(FIN, forged)["created_by"] == "fin"                # 创建人不能靠提交的内容改掉
    try:
        store.save(DEV, dict(_mine(), name="改别人的"))
        raise AssertionError("别人不能改")
    except ToolkitError as e:
        assert "创建人" in str(e)
    try:
        store.save(FIN, dict(store.get("invoice_check", ADMIN), name="改示例"))
        raise AssertionError("普通用户不能改示例")
    except ToolkitError:
        pass
    try:
        store.delete(FIN, "fin_check", "wrong-pass")
        raise AssertionError("密码错误应该报错")
    except ToolkitError as e:
        assert "密码不正确" in str(e)
    store.delete(FIN, "fin_check", "fin-pass-11")
    assert "fin_check" not in [t["id"] for t in store.list_for(FIN)]


# ---------------------------------------------------------------- 创建向导
def test_wizard_skeleton_and_llm_draft():
    res = wizard.draft("核对发票和报销单", ADMIN, FOLDER, "演示")
    assert res["by"] == "骨架" and "大模型不可用" in res["error"]
    steps = {s["input"]["path"]: s for s in res["config"]["steps"] if s.get("input")}
    assert steps["发票"]["op"] == "extract" and steps["发票"]["preset"] == "invoice"
    assert steps["报销单"]["op"] == "load" and "发票号码" in steps["报销单"]["fields"]
    assert res["config"]["steps"][-1]["op"] == "report"

    prompts = []
    good = {"id": "invoice_vs_claims", "name": "发票报销核对", "steps": [
        {"id": "inv", "op": "extract", "title": "提取发票", "input": {"source": "workspace", "path": "发票"}, "preset": "invoice"},
        {"id": "r", "op": "report", "style": "causal", "export": True}]}
    replies = iter(['{"id": "x", "name": "坏的", "steps": [{"id": "m", "op": "match", "left": "a", "right": "b"}]}',
                    json.dumps(good, ensure_ascii=False)])

    def llm(prompt):
        prompts.append(prompt)
        return next(replies)

    res = wizard.draft("核对发票和报销单", ADMIN, FOLDER, "演示", llm=llm)
    assert res["by"] == "大模型" and res["error"] == "" and res["config"]["id"] == "invoice_vs_claims"
    assert "报销单号" in prompts[0] and "发票" in prompts[0]           # 样例表头交给了大模型
    assert "上一次写的配置有错误" in prompts[1] and "left" in prompts[1]


# ---------------------------------------------------------------- 接口连接
CONN = {"id": "erp", "name": "ERP", "base_url": "https://erp.example.com/api", "auth": {"type": "bearer", "env": "ERP_TOKEN"},
        "endpoints": {"supplier": {"method": "GET", "path": "/suppliers/{code}", "rows": "data"}}, "scope": ["财务"]}


def test_connector_validation_and_permissions():
    for bad, word in ((dict(CONN, base_url="ftp://x"), "http"),
                      (dict(CONN, base_url="https://u:p@x.com"), "账号密码"),
                      (dict(CONN, auth={"type": "bearer"}), "环境变量"),
                      (dict(CONN, auth={"type": "bearer", "env": "OPENAI_API_KEY"}), "系统自己的密钥"),
                      (dict(CONN, headers={"Authorization": "Bearer x"}), "Authorization"),
                      (dict(CONN, endpoints={"a": {"path": "/../admin"}}), "相对路径")):
        try:
            connectors.validate(bad)
            raise AssertionError(word)
        except ToolkitError as e:
            assert word in str(e), (word, str(e))
    try:
        connectors.save(FIN, CONN)
        raise AssertionError("普通用户不能配置接口")
    except ToolkitError:
        pass
    connectors.save(ADMIN, CONN)
    assert "ERP_TOKEN" in connectors.secret_ready(connectors.get("erp"))
    summary = next(c for c in connectors.list_for(FIN) if c["id"] == "erp")
    assert "config" not in summary                                         # 普通用户看不到地址和密钥变量
    assert "erp" not in [c["id"] for c in connectors.list_for(DEV)]
    step = {"id": "q", "op": "api", "connector": "erp", "endpoint": "supplier", "fields": {"名称": "name"}}
    try:
        store.save(DEV, _mine("dev_api", steps=[step]), new=True)
        raise AssertionError("没有接口权限")
    except ToolkitError as e:
        assert "接口" in str(e)
    store.save(FIN, _mine("fin_api", steps=[step]), new=True)
    tk = store.get("fin_api", FIN)
    assert any("ERP_TOKEN" in p for p in runner.preflight(tk, "", FIN))   # 密钥没配好：运行前就提示


def test_connector_request_blocks_private_hosts_and_hides_secret(monkeypatch):
    import importlib
    real = importlib.reload(connectors)  # 拿回没有被替身替换的 request
    try:
        conn = real.validate(dict(CONN, base_url="http://127.0.0.1:9/api", auth={"type": "none"}))
        try:
            real.request(conn, "supplier", {"code": "A1"})
            raise AssertionError("本机地址应该被拦住")
        except ToolkitError as e:
            assert "内网或本机" in str(e)
        conn = real.validate(dict(CONN, base_url="http://169.254.169.254/latest", auth={"type": "none"}, allow_private=True))
        try:
            real.request(conn, "supplier", {"code": "A1"})
            raise AssertionError("云服务器元数据地址任何时候都不能访问")
        except ToolkitError as e:
            assert "不允许访问" in str(e)

        seen = {}

        class FakeResp:
            status_code = 200

            def iter_bytes(self):
                yield json.dumps({"data": [{"name": "华通", "code": "A/1"}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class FakeClient:
            def __init__(self, **kw):
                seen["client"] = kw

            def stream(self, method, url, **kw):
                seen.update(method=method, url=url, **kw)
                return FakeResp()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        import httpx
        monkeypatch.setattr(httpx, "Client", FakeClient)
        monkeypatch.setattr(real, "_check_host", lambda conn, host: None)
        monkeypatch.setenv("ERP_TOKEN", "secret-token-123")
        conn = real.validate(dict(CONN, endpoints={"supplier": {"path": "/suppliers/{code}", "params": {"lang": "zh"}, "rows": "data"}}))
        rows = real.records(real.request(conn, "supplier", {"code": "A/1", "detail": 1}), "data")
        assert rows == [{"name": "华通", "code": "A/1"}]
        assert seen["url"] == "https://erp.example.com/api/suppliers/A%2F1"
        assert seen["params"] == {"lang": "zh", "detail": 1}
        assert seen["headers"]["Authorization"] == "Bearer secret-token-123"
        assert seen["client"]["follow_redirects"] is False
        assert real.records({"rates": {"USD": 0.14}}, "rates") == [{"$key": "USD", "$value": 0.14}]
    finally:
        importlib.reload(connectors)
        connectors.request = lambda conn, endpoint, params: RATES


def test_api_endpoints_for_toolkits():
    from fastapi.testclient import TestClient
    from meagent import api
    c = TestClient(api.app, base_url="http://127.0.0.1:8000")
    assert c.post("/auth/login", json={"username": "fin", "password": "fin-pass-11"}).status_code == 200
    c.post("/auth/password", json={"old_password": "fin-pass-11", "new_password": "fin-pass-22"})
    data = c.get("/toolkits").json()
    assert data["can_create"] and not data["can_manage"] and data["ocr"] == "none"
    bad = c.post("/toolkits/validate", json={"config": {"id": "x", "name": "x", "steps": []}}).json()
    assert not bad["ok"] and "至少" in bad["error"]
    ok = c.post("/toolkits/validate", json={"config": _mine("api_tk")}).json()
    assert ok["ok"] and ok["summary"]["private"]
    assert c.post("/toolkits/save", json={"config": _mine("api_tk"), "new": True}).json()["saved"] == "api_tk"
    assert c.get("/toolkits/config", params={"id": "api_tk"}).json()["config"]["created_by"] == "fin"
    assert c.get("/toolkits/config", params={"id": "invoice_check"}).status_code == 400
    draft = c.post("/toolkits/draft", json={"description": "检查报销", "kb_path": "财务"}).json()
    assert draft["by"] == "骨架" and draft["config"]["scope"] == ["财务"]
    assert c.post("/toolkits/draft", json={"description": "x", "kb_path": "研发"}).status_code == 403
    assert c.post("/toolkits/draft", json={"description": "x", "folder": FOLDER}).status_code == 403  # 普通用户不能用任务文件夹
    assert c.post("/connectors/save", json={"config": CONN}).status_code == 403
    assert c.get("/toolkits/exports/..%2Fusers.xlsx").status_code == 404
    assert c.post("/toolkits/delete", json={"id": "api_tk", "password": "fin-pass-22"}).status_code == 200


def test_new_examples_reach_existing_installs():
    folder = os.path.join(TMP, "old-install")
    os.makedirs(folder)
    with open(os.path.join(folder, ".examples_installed"), "w") as f:
        f.write("1700000000.0")  # 旧版本只装了银行对账，用户后来把它删了
    old = os.environ["CUSTOMTOOL_DIR"]
    os.environ["CUSTOMTOOL_DIR"] = folder
    try:
        names = sorted(n for n in os.listdir(store.folder()) if n.endswith(".json"))
        assert "bank_reconcile.json" not in names and "invoice_check.json" in names
    finally:
        os.environ["CUSTOMTOOL_DIR"] = old


# ---------------------------------------------------------------- 「工具包同名」文件夹
def test_toolkit_folder_created_and_results_saved():
    from meagent.customtool import folders
    task = os.path.realpath(os.path.join(TMP, "合同任务"))
    os.makedirs(task)
    with workspace.owner(ADMIN["id"]):
        workspace.add_grant(task, "readwrite")
    data = run_graph(ADMIN, "contract_review", folder=task)
    assert os.path.isdir(os.path.join(task, "合同要素与到期检查", "合同"))
    assert "已在任务文件夹里创建" in data["answer"] and "合同要素与到期检查/合同" in data["answer"]
    assert folders.prepare(store.get("contract_review", ADMIN), task) == []        # 已存在就不再创建

    write_demo(os.path.join(task, "合同要素与到期检查"), "contract")                 # 文件放进「工具包同名」文件夹
    data = run_graph(ADMIN, "contract_review", folder=task)
    assert "合同要素与到期检查/合同/HT-2026-001" in data["answer"]
    assert "结果已保存到任务文件夹：合同要素与到期检查/结果_" in data["answer"]
    results = [d for d in os.listdir(os.path.join(task, "合同要素与到期检查")) if d.startswith("结果_")]
    assert len(results) == 1
    out = os.path.join(task, "合同要素与到期检查", results[0])
    assert sorted(os.listdir(out)) == ["异常清单.xlsx", "报告.md"]
    with open(os.path.join(out, "报告.md"), encoding="utf-8") as f:
        report = f.read()
    assert "已过期" in report and "## 分析与建议" in report and "](./异常清单.xlsx)" in report
    data = run_graph(ADMIN, "contract_review", folder=task)                          # 同一分钟再跑一次：不覆盖
    assert len([d for d in os.listdir(os.path.join(task, "合同要素与到期检查")) if d.startswith("结果_")]) == 2


def test_files_in_task_root_still_work():
    data = run_graph(ADMIN, "fx_expense")  # 示例数据在任务文件夹根目录
    assert "外币费用/2026-11 外币费用.xlsx" in data["answer"]
    assert not os.path.exists(os.path.join(FOLDER, "外币费用折算"))
    assert "结果已保存到任务文件夹" not in data["answer"]
