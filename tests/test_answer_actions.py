"""
test_answer_actions.py —— 回答下方的点赞 / 点差和导出 Word
- 只能评价、导出自己的回答；未完成的回答不能评价；评价写进对话记录，刷新后还在；
- 导出的 Word 包含标题、列表、表格，图片链接换成文字，中文文件名。
账号库在临时目录，不连真实模型。
运行：scripts/test.sh answer_actions
"""

import _setup  # noqa: F401
import io
import os
import tempfile

TMP = tempfile.mkdtemp(prefix="answer-actions-test-")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.environ["AGENT_CONFIG_FILE"] = os.path.join(TMP, "config.local.env")
os.makedirs(os.environ["KB_DIR"], exist_ok=True)

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from fastapi.testclient import TestClient  # noqa: E402
from meagent import api  # noqa: E402
from meagent.auth import users  # noqa: E402

BASE = "http://127.0.0.1:8000"
ANSWER = ("# 结论\n收入增长 **35%**。\n\n- 新客户\n- 海外\n\n| 区域 | 收入 |\n|---|---|\n| 华北 | 1500 |\n\n"
          "![趋势图](https://example.com/a.png)\n\n## 来源\n- 模拟销售表\n\n## 信息缺口\n- 暂无第四季度数据\n")
STATE = {}


def client():
    return TestClient(api.app, base_url=BASE)


def setup_module():
    root = client()
    assert root.post("/auth/setup", json={"username": "root", "password": "root-pass-1"}).status_code == 200
    assert root.post("/users", json={"username": "alice", "password": "alice-init-1", "role": "user"}).status_code == 200
    alice = client()
    alice.post("/auth/login", json={"username": "alice", "password": "alice-init-1"})
    alice.post("/auth/password", json={"old_password": "alice-init-1", "new_password": "alice-pass-1"})
    ids = {u["username"]: u["id"] for u in users.list_users()}
    users.add_round(ids["root"], "", "t-done", "总结一下今年的收入/情况?")
    users.update_round("t-done", "done", {"answer": ANSWER, "plan": [], "calls": []})
    users.add_round(ids["root"], "", "t-run", "还在跑")
    STATE.update(root=root, alice=alice)


def test_feedback_saved_and_toggled():
    root = STATE["root"]
    assert root.post("/feedback", json={"thread_id": "t-done", "value": "up"}).json() == {"ok": True, "feedback": "up"}
    rounds = root.get("/history?task_key=").json()["rounds"]
    assert [r.get("feedback") for r in rounds if r["thread_id"] == "t-done"] == ["up"]
    assert rounds[0]["answer"] == ANSWER
    root.post("/feedback", json={"thread_id": "t-done", "value": "down"})
    root.post("/feedback", json={"thread_id": "t-done", "value": ""})
    rounds = root.get("/history?task_key=").json()["rounds"]
    assert "feedback" not in [r for r in rounds if r["thread_id"] == "t-done"][0]


def test_feedback_rules():
    root, alice = STATE["root"], STATE["alice"]
    assert root.post("/feedback", json={"thread_id": "t-done", "value": "great"}).status_code == 400
    assert root.post("/feedback", json={"thread_id": "t-run", "value": "up"}).status_code == 409
    assert alice.post("/feedback", json={"thread_id": "t-done", "value": "up"}).status_code == 404
    assert client().post("/feedback", json={"thread_id": "t-done", "value": "up"}).status_code == 401


def test_export_word():
    import docx
    root, alice = STATE["root"], STATE["alice"]
    r = root.post("/export/answer.docx", json={"thread_id": "t-done"})
    assert r.status_code == 200, r.text
    assert "filename*=UTF-8''" in r.headers["content-disposition"]
    d = docx.Document(io.BytesIO(r.content))
    text = "\n".join(p.text for p in d.paragraphs)
    assert "总结一下今年的收入 情况" in text and "收入增长 35%" in text and "新客户" in text
    assert "[图片：趋势图]" in text and "example.com" not in text
    assert "来源" in text and "模拟销售表" in text
    assert "信息缺口" in text and "暂无第四季度数据" in text
    assert d.tables[0].cell(1, 1).text == "1500"
    assert alice.post("/export/answer.docx", json={"thread_id": "t-done"}).status_code == 404
    assert root.post("/export/answer.docx", json={"thread_id": "t-run"}).status_code == 400
