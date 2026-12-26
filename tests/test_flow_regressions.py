"""Regression tests for the audited workflow; no real service or model calls."""

import _setup  # noqa: F401
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

TMP = tempfile.mkdtemp(prefix="flow-regressions-")
os.environ.update(
    AGENT_CONFIG_FILE=TMP + "/test.env",
    AGENT_DATA_DIR=TMP + "/data",
    KB_DIR=TMP + "/kb",
    KB_DB=TMP + "/kb.sqlite",
    USERS_DB=TMP + "/users.sqlite",
    WORKSPACE_GRANTS_FILE=TMP + "/grants.json",
    OPENAI_API_KEY="sk-your-key-here",
    AGENT_BACKUP="0",
)

from meagent.agent import graph, policy  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.customtool import docs, model, runner, wizard  # noqa: E402
from meagent.kb import core as kb  # noqa: E402
from meagent.tools import workspace  # noqa: E402
from meagent.tools.registry import TOOLS_BY_NAME  # noqa: E402

ADMIN = users.create_root("root", "test-root-pass-1")


def test_shell_unavailable_is_gated_and_never_starts_subprocess(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_sandbox_available", lambda: False)
    monkeypatch.setattr(workspace.subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected process"))
    task = str(tmp_path.resolve())
    with workspace.owner(ADMIN["id"]), workspace.scope(task):
        grants = workspace.add_grant(task, "readwrite")
        allowed, why = policy.tool_availability("运行命令", 0, 0, list(TOOLS_BY_NAME), grants,
                                               shell_available=workspace.shell_available())
        assert "run_shell" not in allowed and "系统沙箱" in why["run_shell"]
        with pytest.raises(workspace.WorkspaceError, match="禁用命令"):
            workspace.run_command("pwd")


def test_toolkit_local_kb_excludes_cloud_ocr_extraction_analysis_and_draft(monkeypatch):
    parent = Path(users.kb_root()) / "仅本地"
    parent.mkdir(exist_ok=True)
    (parent / "报告.txt").write_text("编号: SYNTHETIC-01", encoding="utf-8")
    (parent / "扫描.png").write_bytes(b"fixture")
    (parent / "表.csv").write_text("编号\nSYNTHETIC-01", encoding="utf-8")
    kb.set_local_only(ADMIN, ["仅本地"])
    monkeypatch.setenv("OCR_ENGINE", "vision")
    unexpected = lambda *a, **k: pytest.fail("unexpected external call")
    monkeypatch.setattr(docs, "_vision", unexpected)
    tk = model.validate({"id": "test_local", "name": "本地报告", "steps": [
        {"id": "read", "op": "extract", "input": {"source": "kb", "path": "仅本地", "pattern": "*"},
         "fields": {"编号": ""}},
        {"id": "report", "op": "report"},
    ]})
    result = runner.run(tk, "", ADMIN, unexpected, llm=unexpected)
    assert result["local_only"] and not result["analysis_prompt"]
    assert "未调用云端识别" in result["markdown"]
    draft = wizard.draft("报告流程", ADMIN, str(parent.parent), "知识库", "kb", llm=unexpected,
                         authorize=lambda p: runner.authorized_kb_file(p, ADMIN),
                         is_local=lambda p, real: kb.is_local_only(os.path.relpath(real, parent.parent)))
    assert draft["by"] == "骨架" and "仅本地" in draft["error"]


def test_private_history_stays_visible_but_out_of_context():
    for tid, data in (
        ("public", {"answer": "可发给模型的回答", "local_only": False}),
        ("legacy", {"answer": "旧版本来源未知"}),
        ("private", {"answer": "仅在本地", "local_only": True}),
    ):
        users.add_round(ADMIN["id"], "history", tid, tid)
        users.update_round(tid, "done", data)
    context = users.recent_context(ADMIN["id"], "history", require_origin=True)
    assert "可发给模型的回答" in context and "仅在本地" not in context and "旧版本来源未知" not in context
    assert users.get_round(ADMIN["id"], "private")["answer"] == "仅在本地"


def test_claim_resume_is_one_shot_across_threads_and_rejects_stale_approval():
    uid, tid = ADMIN["id"], "approval-test"
    users.add_round(uid, "", tid, "并发测试")
    users.update_round(tid, "interrupted", {"approval": {"approval_id": "first"}})
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: users.claim_resume(uid, tid, "first"), range(4)))
    assert results.count(True) == 1
    users.update_round(tid, "interrupted", {"approval": {"approval_id": "second"}})
    assert not users.claim_resume(uid, tid, "first")
    assert users.claim_resume(uid, tid, "second")


def test_api_keeps_approval_id_and_never_replays_write(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from meagent import api

    folder = str(tmp_path.resolve())
    with workspace.owner(ADMIN["id"]):
        workspace.add_grant(folder, "readwrite", "always")
    calls = []

    def invoke(tool, args):
        calls.append(tool)
        return "已模拟写入"

    monkeypatch.setattr(graph, "_invoke_tool", invoke)
    with TestClient(api.app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/auth/login", json={"username": "root", "password": "test-root-pass-1"}).status_code == 200
        response = client.post("/run", json={"task": "创建文件 示例.txt", "folder": folder})
        assert response.status_code == 200
        pending = response.json()
        approval_id = pending["approval"]["approval_id"]
        approval = {"thread_id": pending["thread_id"], "approval_id": approval_id, "approved": True}
        assert calls == []
        assert client.get("/state/" + pending["thread_id"]).json()["approval"]["approval_id"] == approval_id
        assert client.post("/resume", json={**approval, "approval_id": "expired"}).status_code == 409
        result = client.post("/resume", json=approval)
        assert result.status_code == 200 and not result.json()["interrupted"]
        assert client.get("/progress", params={"thread_id": pending["thread_id"]}).json() == {"running": False}
        assert client.post("/resume", json=approval).status_code == 409
    assert calls == ["write_file"]


def test_ppt_plan_preserves_final_script():
    tools = ["skill_tool", "list_dir", "read_image", "read_image", "read_image", "run_skill_script"]
    steps = [{"goal": f"步骤 {i}", "tool": name} for i, name in enumerate(tools)]
    plan, dropped = policy.sanitize_plan(steps, "生成 PPT", tools, tools)
    assert len(plan) == 5 and plan[0]["tool"] == "skill_tool" and plan[-1]["tool"] == "run_skill_script"
    assert dropped == ["步骤 4（超过 5 步上限）"]


def test_bad_execute_json_retries_without_invoking_a_tool(monkeypatch):
    asked = []

    def ask(state, stage, prompt, **kw):
        asked.append(stage)
        return "[]", [*(state.get("llm_calls") or []), {"ok": True}]

    monkeypatch.setattr(graph, "_ask_llm", ask)
    monkeypatch.setattr(graph, "_invoke_tool", lambda *a: pytest.fail("unexpected invocation"))
    result = graph.execute({"task": "计算", "plan": [{"id": "s1", "goal": "计算", "tool": "calculator"}]})
    assert asked == ["execute", "execute"] and result["last_outcome"]["status"] == "skipped"
    reflected, _ = graph._llm_reflect({}, {"goal": "读取说明"}, {"tool": "skill_tool"}, None)
    assert reflected["action"] == "continue" and asked[-2:] == ["reflect", "reflect"]


def test_read_failure_retries_without_poisoning_skill_or_spending_delivery_budget():
    plan = [{"id": "s1", "goal": "读取图", "tool": "read_image"},
            {"id": "s2", "goal": "生成幻灯片", "tool": "run_skill_script"}]
    state = {"plan": plan, "last_outcome": {"tool": "read_image", "status": "error"}}
    assert graph.reflect(state)["reflection"]["action"] == "retry"
    assert graph.reflect({**state, "loop_count": 7})["reflection"]["action"] == "continue"
    assert not policy.unavailable_reason("skill_tool", "error", "[skill 错误] 找不到参考文件")
    assert not policy.unavailable_reason("knowledge_search", "empty", "知识库无相关内容")


def test_read_document_is_a_bounded_read_tool(tmp_path):
    from docx import Document
    from openpyxl import Workbook

    doc = Document()
    doc.add_paragraph("内部示例文档")
    doc.save(tmp_path / "资料.docx")
    book = Workbook()
    book.active.append(["编号", 123])
    book.save(tmp_path / "资料.xlsx")
    task = str(tmp_path.resolve())
    with workspace.owner(ADMIN["id"]), workspace.scope(task):
        workspace.add_grant(task, "read")
        grants = workspace.active_grants()
        read = TOOLS_BY_NAME["read_document"]
        assert "内部示例文档" in read.invoke("资料.docx")
        assert "编号\t123" in read.invoke("资料.xlsx")
        for local_tools in (False, True):
            available, _ = policy.tool_availability("读 Word", 0, 0, list(TOOLS_BY_NAME), grants, local_tools)
            assert ("read_document" in available) == local_tools
            assert "write_file" not in available
