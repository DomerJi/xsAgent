"""
test_customtool.py —— 自定义流程工具包
不依赖真实模型与网络：大模型用本地模拟模型；工具包、授权清单、账号都放在临时目录。
运行：python -m pytest tests/test_customtool.py
"""
import _setup  # noqa: F401
import os
import tempfile
import uuid

TMP = tempfile.mkdtemp(prefix="tk-test-")
os.environ["CUSTOMTOOL_DIR"] = os.path.join(TMP, "customtools")
os.environ["CUSTOMTOOL_CACHE_DIR"] = os.path.join(TMP, "cache")
os.environ["TOOLKIT_EXPORT_DIR"] = os.path.join(TMP, "exports")
os.environ["OCR_ENGINE"] = "none"
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from langgraph.types import Command  # noqa: E402
from meagent.agent.graph import build_graph, pack_run_result, thread_config  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.customtool import runner, store  # noqa: E402
from meagent.customtool.__main__ import write_demo  # noqa: E402
from meagent.customtool.model import ToolkitError, validate  # noqa: E402
from meagent.tools import workspace  # noqa: E402

for sub in ("财务", "研发"):
    os.makedirs(os.path.join(os.environ["KB_DIR"], sub), exist_ok=True)
users.create_root("root", "root-pass-1")
ROOT = users.list_users()[0]
ADMIN, ADMIN_PW = users.create_user(ROOT, "adm", "adm-pass-11", "admin", [])
FIN, _ = users.create_user(ROOT, "fin", "fin-pass-11", "user", ["财务"])
DEV, _ = users.create_user(ROOT, "dev", "dev-pass-11", "user", ["研发"])

FOLDER = os.path.realpath(os.path.join(TMP, "对账"))
os.makedirs(FOLDER)
write_demo(FOLDER)
with workspace.owner(ADMIN["id"]):
    workspace.add_grant(FOLDER, "read")

APP = build_graph(checkpoint=True)


def _state_user(u):
    return {k: u[k] for k in ("id", "username", "role", "kb_folders")}


def run(user, task, folder="", toolkit="bank_reconcile"):
    cfg = thread_config(f"t-{uuid.uuid4().hex}")
    result = APP.invoke({"task": task, "messages": [], "folder": folder, "user": _state_user(user),
                         "toolkit": toolkit}, cfg)
    data = pack_run_result(APP, cfg, result)
    data["cfg"] = cfg
    return data


def choose(data, label):
    result = APP.invoke(Command(resume={"approved": True, "choice": label}), data["cfg"])
    out = pack_run_result(APP, data["cfg"], result)
    out["cfg"] = data["cfg"]
    return out


LOAD = {"id": "d", "op": "load", "input": {"path": "数据"}, "fields": {"金额": ["金额"]}}


def test_validate_rejects_bad_config():
    for raw, word in (({"id": "bad id", "name": "x", "steps": []}, "id"),
                      ({"id": "a", "name": "x", "steps": []}, "至少"),
                      ({"id": "a", "name": "x", "steps": [{"id": "m", "op": "match", "left": "x", "right": "y"}]}, "left"),
                      ({"id": "a", "name": "x", "steps": [{"id": "r", "op": "report"}, {"id": "c", "op": "check", "source": "r",
                        "checks": []}]}, "source"),
                      ({"id": "a", "name": "x", "steps": [LOAD, {"id": "c", "op": "check", "source": "d",
                        "checks": [{"rule": "required", "fields": ["a"], "on_fail": {"action": "ask", "options": []}}]}]}, "2 个选项"),
                      ({"id": "a", "name": "x", "steps": [LOAD, {"id": "c", "op": "compute", "source": "d", "field": "x",
                        "expr": "__import__('os').system('id')"}]}, "公式"),
                      ({"id": "a", "name": "x", "steps": [LOAD, {"id": "t", "op": "trend", "source": "d", "date_field": "日期",
                        "period": "year"}]}, "period"),
                      ({"id": "a", "name": "x", "steps": [{"id": "e", "op": "extract", "input": {"path": "x"}, "preset": "id_card"}]},
                       "preset")):
        try:
            validate(raw)
            raise AssertionError(f"应该报错：{raw}")
        except ToolkitError as e:
            assert word in str(e), (word, str(e))


EXAMPLES = ["bank_reconcile", "contract_review", "expense_review", "fx_expense", "invoice_check"]


def test_permissions_follow_kb_folders():
    assert [t["id"] for t in store.list_for(FIN)] == EXAMPLES
    assert [t["id"] for t in store.list_for(DEV)] == ["contract_review"]  # 合同检查的 scope 为空：所有人可用
    assert [t["id"] for t in store.list_for(ADMIN)] == EXAMPLES
    data = run(DEV, "对账")
    assert "没有使用工具包" in data["answer"] and "权限" in data["answer"]


def test_runner_finds_planted_problems():
    tk = store.get("bank_reconcile", ADMIN)
    with workspace.owner(ADMIN["id"]), workspace.scope(FOLDER):
        res = runner.run(tk, FOLDER, ADMIN, lambda p: p["options"][0], "对账")
    md = res["markdown"]
    assert "第 5 行" in md and "对方 为空" in md                    # 对方户名为空
    assert "流水号 重复" in md                                      # 流水号重复，选择了去掉
    assert "只在「银行流水」里 2 条" in md and "只在「账簿」里 2 条" in md  # 去重后：录错的服务费 + 手续费；录错 + 未兑付支票
    assert "相差 2 天" in md and "⚠️ 不一致" in md
    assert "你选择了「去掉重复的记录再继续」" in md
    assert res["analysis_prompt"] and "不要重新计算" in res["analysis_prompt"]


def test_graph_asks_then_answers():
    data = run(ADMIN, "核对 11 月银行账", folder=FOLDER)
    assert data["interrupted"] and data["approval"]["type"] == "toolkit_choice", data
    assert "重复" in data["approval"]["question"] and len(data["approval"]["options"]) == 3
    data = choose(data, "保留并标记，继续核对")
    assert data["interrupted"] and "没有配对上" in data["approval"]["question"], data
    data = choose(data, "列为未达账项，继续核对")
    assert not data["interrupted"]
    answer = data["answer"]
    assert "工具包「月度银行对账」运行结果" in answer and "## 分析与建议" in answer
    assert "你选择了「保留并标记，继续核对」" in answer and "你选择了「列为未达账项，继续核对」" in answer
    assert [c["stage"] for c in data["llm_calls"]] == ["toolkit"]
    assert any(c["category"] == "toolkit" and c["name"] == "工具包·核对" for c in data["call_log"])
    assert "/toolkits/exports/bank_reconcile-" in answer
    assert [s["goal"] for s in data["plan_steps"]][0] == "读取银行流水"


def test_graph_stop_branch():
    data = run(ADMIN, "对账", folder=FOLDER)
    data = choose(data, "停止，先人工检查流水")
    assert not data["interrupted"]
    assert "后续步骤已停止" in data["answer"] and "逐笔核对" not in data["answer"]


def test_missing_files_are_listed():
    data = run(ADMIN, "对账")  # 普通对话：没有任务文件夹
    assert not data["interrupted"] and "缺少" in data["answer"] and "普通对话" in data["answer"]
    empty = os.path.realpath(os.path.join(TMP, "空文件夹"))
    os.makedirs(os.path.join(empty, "银行流水"))
    with workspace.owner(ADMIN["id"]):
        workspace.add_grant(empty, "read")
    data = run(ADMIN, "对账", folder=empty)
    assert "银行流水" in data["answer"] and "没有找到 Excel" in data["answer"]
    assert "账簿" in data["answer"] and "缺少" in data["answer"]
    assert data["llm_calls"] == []


def test_bind_toolkit_to_folder():
    with workspace.owner(ADMIN["id"]):
        grants = workspace.update_grant(FOLDER, toolkit="bank_reconcile")
        assert next(g for g in grants if g["path"] == FOLDER)["toolkit"] == "bank_reconcile"
        grants = workspace.update_grant(FOLDER, toolkit="")
        assert "toolkit" not in next(g for g in grants if g["path"] == FOLDER)


def test_api_list_run_and_delete_with_password():
    from fastapi.testclient import TestClient
    from meagent import api

    def login(name, pw, new):
        c = TestClient(api.app, base_url="http://127.0.0.1:8000")
        assert c.post("/auth/login", json={"username": name, "password": pw}).status_code == 200
        c.post("/auth/password", json={"old_password": pw, "new_password": new})
        return c

    dev = login("dev", "dev-pass-11", "dev-pass-22")
    assert [t["id"] for t in dev.get("/toolkits").json()["toolkits"]] == ["contract_review"]
    assert dev.post("/run", json={"task": "对账", "toolkit": "bank_reconcile"}).status_code == 403
    fin = login("fin", "fin-pass-11", "fin-pass-22")
    assert [t["id"] for t in fin.get("/toolkits").json()["toolkits"]] == EXAMPLES
    r = fin.post("/toolkits/delete", json={"id": "bank_reconcile", "password": "fin-pass-22"})
    assert r.status_code == 400 and "创建人和管理员" in r.json()["detail"]

    adm = login("adm", "adm-pass-11", "adm-pass-22")
    r = adm.post("/toolkits/delete", json={"id": "bank_reconcile", "password": "wrong-pass"})
    assert r.status_code == 400 and "密码不正确" in r.json()["detail"]
    assert os.path.exists(os.path.join(os.environ["CUSTOMTOOL_DIR"], "bank_reconcile.json"))
    r = adm.post("/toolkits/delete", json={"id": "bank_reconcile", "password": "adm-pass-22"})
    assert r.status_code == 200 and "bank_reconcile" not in [t["id"] for t in r.json()["toolkits"]]
    assert "bank_reconcile" not in [t["id"] for t in store.list_for(ADMIN)]  # 删掉的示例不会被重新装回来
    data = run(ADMIN, "对账", folder=FOLDER)
    assert "没有这个工具包" in data["answer"]
    assert store.install_examples() == ["bank_reconcile"] and store.install_examples() == []
