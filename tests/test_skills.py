"""
test_skills.py —— skill 机制的固定测试题
- 读取 SKILL.md 开头的描述、按角色过滤、按需读取参考文件、拒绝越界路径；
- 两个 office-docs 脚本真实运行，生成 Word / Excel 并检查内容；
- 完整流程：规划读 skill → 申请运行脚本 → 审批暂停 → 批准后生成文件；普通用户看不到管理员 skill。
云端模型用假的代替；授权清单、用户库都在临时目录，不会动你真实的设置。
运行：python tests/test_skills.py
"""

import _setup  # noqa: F401
import json
import os
import tempfile
import uuid

TMP = tempfile.mkdtemp(prefix="skill-test-")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["KB_DB"] = os.path.join(TMP, "kb.sqlite")

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from meagent.agent import graph  # noqa: E402
from meagent.kb import core as kb  # noqa: E402
from meagent.agent import policy  # noqa: E402
from meagent.tools import skills  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.tools import workspace  # noqa: E402
from langgraph.types import Command  # noqa: E402

users.create_root("root", "root-pass-1")
ROOT_USER = users.list_users()[0]
USER, _ = users.create_user(ROOT_USER, "dev", "dev-pass-11", "user", [])
FOLDER = os.path.realpath(tempfile.mkdtemp(prefix="granted-", dir=TMP))
with workspace.owner(ROOT_USER["id"]):
    workspace.add_grant(FOLDER, "readwrite")
kb.readable_count = lambda user: 0

ADMIN_ONLY = {"office-docs", "code-review"}
ALL = {"meeting-weekly-report", "research-report", "people-profile"} | ADMIN_ONLY


def _state_user(u):
    return {k: u[k] for k in ("id", "username", "role", "kb_folders")}


def test_catalog_and_roles():
    admin = {s["name"] for s in skills.list_skills(ROOT_USER)}
    user = {s["name"] for s in skills.list_skills(USER)}
    assert ALL <= admin, admin
    assert not (ADMIN_ONLY & user) and (ALL - ADMIN_ONLY) <= user, user
    for s in skills.list_skills(ROOT_USER):
        assert s["description"] and s["body"], s["name"]
    docs = skills.get("office-docs", ROOT_USER)
    assert [x["file"] for x in docs["scripts"]] == ["make_docx.py", "make_pptx.py", "make_xlsx.py"]
    assert docs["scripts"][0]["summary"].startswith("把 Markdown")
    assert "office-docs" not in skills.catalog(USER) and "会议纪要" in skills.catalog(USER)


def test_load_on_demand():
    text = skills.load_skill("meeting-weekly-report", user=USER)
    assert "会议纪要格式" in text and "examples.md" in text
    assert "不要这样写" not in text, "参考文件的内容不应随正文一起加载"
    ref = skills.load_skill("meeting-weekly-report", "examples.md", user=USER)
    assert "不要这样写" in ref
    assert "没有参考文件" in skills.load_skill("meeting-weekly-report", "../SKILL.md", user=USER)
    assert "没有参考文件" in skills.load_skill("meeting-weekly-report", "../../config.local.env", user=USER)
    assert "不合法" in skills.load_skill("../skills/code-review", user=ROOT_USER)
    assert "只有管理员" in skills.load_skill("code-review", user=USER)


def test_script_permissions():
    try:
        skills.script_path("office-docs", "make_docx.py", USER)
        raise AssertionError("普通用户不能运行管理员 skill 的脚本")
    except skills.SkillError as e:
        assert "管理员" in str(e)
    for bad in ("../../graph.py", "_common.py", "make_docx"):
        try:
            skills.script_path("office-docs", bad, ROOT_USER)
            raise AssertionError(f"应当拒绝：{bad}")
        except skills.SkillError:
            pass
    rw = [{"path": FOLDER, "mode": "readwrite"}]
    avail, why = policy.tool_availability("导出 Word", 0, 3, list(policy.FILE_TOOLS), rw, script_count=2)
    assert "run_skill_script" in avail
    avail, why = policy.tool_availability("导出 Word", 0, 3, list(policy.FILE_TOOLS), rw, script_count=0)
    assert "run_skill_script" not in avail
    avail, why = policy.tool_availability("导出 Word", 0, 3, list(policy.FILE_TOOLS), rw, local_tools=False, script_count=2)
    assert "run_skill_script" not in avail and "普通用户" in why["run_skill_script"]


def _run_script(script, payload):
    with users.acting_as(ROOT_USER), workspace.owner(ROOT_USER["id"]), workspace.scope(FOLDER):
        return workspace.run_skill_script({"skill": "office-docs", "script": script, "input": payload})


def test_make_docx_and_xlsx():
    import docx
    import openpyxl
    md = "# 一、本周完成\n- 完成 **登录** 接口\n- 修复 3 个缺陷\n\n## 数据\n| 指标 | 数值 |\n|---|---|\n| 接口数 | 12 |\n\n> 备注：下周提测\n1. 第一项\n2. 第二项"
    out = _run_script("make_docx.py", {"path": "周报/第52周.docx", "title": "研发周报", "markdown": md})
    assert out.startswith("退出码 0") and "已生成 Word" in out, out
    d = docx.Document(os.path.join(FOLDER, "周报", "第52周.docx"))
    text = "\n".join(p.text for p in d.paragraphs)
    assert "研发周报" in text and "完成 登录 接口" in text and "第一项" in text
    assert d.tables[0].cell(1, 0).text == "接口数"
    again = _run_script("make_docx.py", {"path": "周报/第52周.docx", "markdown": "x"})
    assert "已存在" in again and "错误" in again
    escape = _run_script("make_docx.py", {"path": "../逃逸.docx", "markdown": "x"})
    assert "相对路径" in escape and not os.path.exists(os.path.join(os.path.dirname(FOLDER), "逃逸.docx"))

    out = _run_script("make_xlsx.py", {"path": "人员.xlsx", "sheets": [
        {"name": "对比", "headers": ["姓名", "年限", "手机号", "编号"],
         "rows": [["张三", "11", "16630007656", "007"], ["李四", 5, "13800001111", "008"]]},
        {"name": "汇总", "headers": ["合计"], "rows": [["=SUM(对比!B2:B3)"]]}]})
    assert "已生成 Excel" in out and "2 个工作表" in out, out
    wb = openpyxl.load_workbook(os.path.join(FOLDER, "人员.xlsx"))
    ws = wb["对比"]
    assert ws["B2"].value == 11 and ws["C2"].value == "16630007656" and ws["D2"].value == "007"
    assert ws.freeze_panes == "A2" and wb["汇总"]["A2"].value == "=SUM(对比!B2:B3)"


class FakeCloud:
    def invoke(self, messages):
        p = messages[-1].content
        if "任务规划器" in p:
            text = json.dumps([{"goal": "读取 office-docs skill", "tool": "skill_tool"},
                               {"goal": "生成 Word 文件", "tool": "run_skill_script"}], ensure_ascii=False)
        elif "你是执行器" in p and "指定工具：skill_tool" in p:
            text = json.dumps({"thought": "读说明", "tool": "skill_tool", "tool_input": "office-docs"})
        elif "你是执行器" in p and "指定工具：run_skill_script" in p:
            text = json.dumps({"thought": "生成", "tool": "run_skill_script", "tool_input": {
                "skill": "office-docs", "script": "make_docx.py",
                "input": {"path": "流程测试.docx", "markdown": "# 标题\n正文"}}}, ensure_ascii=False)
        elif "质量审查员" in p:
            text = '{"action": "continue"}'
        else:
            text = "已生成 流程测试.docx"
        return type("R", (), {"content": text})()


def test_full_flow_with_approval():
    graph.build_llm = lambda model=None: FakeCloud()
    app = graph.build_graph(checkpoint=True)
    cfg = graph.thread_config(f"s-{uuid.uuid4().hex}")
    result = app.invoke({"task": "把周报导出成 Word", "messages": [], "folder": FOLDER,
                         "user": _state_user(ROOT_USER)}, cfg)
    data = graph.pack_run_result(app, cfg, result)
    assert data["interrupted"], data
    approval = data["approval"]
    assert approval["tool"] == "run_skill_script" and approval["script"] == "office-docs/scripts/make_docx.py"
    calls = [c["name"] for c in data["call_log"]]
    assert "skill_tool" in calls
    assert not os.path.exists(os.path.join(FOLDER, "流程测试.docx")), "批准前不能运行"
    result = app.invoke(Command(resume={"approved": True}), cfg)
    data = graph.pack_run_result(app, cfg, result)
    assert os.path.exists(os.path.join(FOLDER, "流程测试.docx")), data["call_log"][-3:]
    rec = [c for c in data["call_log"] if c["name"] == "run_skill_script"][-1]
    assert rec["ok"] and rec["category"] == "file", rec


def test_user_cannot_see_admin_skills_in_plan():
    seen = {}

    class Spy(FakeCloud):
        def invoke(self, messages):
            if "任务规划器" in messages[-1].content:
                seen["prompt"] = messages[-1].content
                return type("R", (), {"content": "[]"})()
            return super().invoke(messages)

    graph.build_llm = lambda model=None: Spy()
    app = graph.build_graph(checkpoint=False)
    app.invoke({"task": "整理周报", "messages": [], "user": _state_user(USER)})
    prompt = seen["prompt"]
    assert "meeting-weekly-report" in prompt and "office-docs" not in prompt and "code-review" not in prompt
    assert "run_skill_script:" not in prompt


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ skill 测试全部通过")
