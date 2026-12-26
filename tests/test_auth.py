"""
test_auth.py —— 登录、用户管理、Excel 导入、按用户隔离的固定测试题
不依赖真实模型与网络；用户库、密钥、知识库目录都放在临时目录里，不会动你真实的数据。
运行：python tests/test_auth.py
"""

import _setup  # noqa: F401
import io
import os
import sqlite3
import tempfile

TMP = tempfile.mkdtemp(prefix="auth-test-")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
for sub in ("财务/2025", "研发"):
    os.makedirs(os.path.join(TMP, "meKnowledge", sub), exist_ok=True)

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"  # 强制使用本地模拟模型
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from fastapi.testclient import TestClient  # noqa: E402
from meagent import api  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.tools import workspace  # noqa: E402

BASE = "http://127.0.0.1:8000"
ROOT_PW = "root-pass-1"


def client():
    return TestClient(api.app, base_url=BASE)


def login(name, password):
    c = client()
    r = c.post("/auth/login", json={"username": name, "password": password})
    assert r.status_code == 200, r.text
    return c


def first_login(name, initial, new):
    c = login(name, initial)
    assert c.get("/tasks").status_code == 403  # 首次登录必须先改密码
    r = c.post("/auth/password", json={"old_password": initial, "new_password": new})
    assert r.status_code == 200 and not r.json()["user"]["must_change"], r.text
    return c


STATE = {}


def test_page_assets_public_other_files_not():
    c = client()
    for path, kind in (("/", "text/html"), ("/app.css", "text/css"), ("/app.js", "text/javascript")):
        r = c.get(path)
        assert r.status_code == 200 and kind in r.headers["content-type"], path
    assert 'src="/app.js"' in c.get("/").text
    for path in ("/index.html", "/static/app.js", "/app.css/../config.local.env"):
        assert c.get(path).status_code in (401, 404), path


def test_setup_root_once():
    c = client()
    assert c.get("/auth/status").json()["setup_needed"] is True
    assert c.get("/tasks").status_code == 401
    assert c.post("/auth/setup", json={"username": "root", "password": "123"}).status_code == 400
    r = c.post("/auth/setup", json={"username": "root", "password": ROOT_PW})
    assert r.status_code == 200 and r.json()["user"]["role"] == "root"
    assert c.get("/auth/status").json()["user"]["username"] == "root"
    assert client().post("/auth/setup", json={"username": "root2", "password": ROOT_PW}).status_code == 400
    STATE["root"] = c


def test_password_stored_as_hash_only():
    con = sqlite3.connect(os.environ["USERS_DB"])
    stored = con.execute("SELECT password_hash FROM users WHERE username='root'").fetchone()[0]
    assert stored.startswith("$argon2id$") and ROOT_PW not in stored
    assert oct(os.stat(os.environ["USERS_DB"]).st_mode)[-3:] == "600"
    assert oct(os.stat(os.environ["AUTH_SECRET_FILE"]).st_mode)[-3:] == "600"


def test_roles_and_creation_rules():
    root = STATE["root"]
    r = root.post("/users", json={"username": "boss", "role": "admin", "kb_folders": [""]})
    assert r.status_code == 200
    STATE["admin_pw"] = r.json()["initial_password"]
    admin = first_login("boss", STATE["admin_pw"], "boss-pass-1")
    STATE["admin"] = admin
    assert admin.post("/users", json={"username": "boss2", "role": "admin"}).status_code == 400  # 管理员不能建管理员
    r = admin.post("/users", json={"username": "alice", "password": "alice-init-1", "role": "user",
                                   "kb_folders": ["meKnowledge/财务"]})
    assert r.status_code == 200 and r.json()["created"]["kb_labels"] == ["财务"]
    assert admin.post("/users", json={"username": "alice", "role": "user"}).status_code == 400  # 重名
    assert admin.post("/users", json={"username": "eve", "role": "user", "kb_folders": ["../.."]}).status_code == 400
    r = admin.post("/users", json={"username": "bob", "role": "user", "kb_folders": ["研发"]})
    STATE["alice"] = first_login("alice", "alice-init-1", "alice-pass-1")
    STATE["bob"] = first_login("bob", r.json()["initial_password"], "bob-pass-1")
    root_id = next(u["id"] for u in admin.get("/users").json()["users"] if u["username"] == "root")
    assert admin.post("/users/delete", json={"id": root_id}).status_code == 400  # 动不了 root


def test_ordinary_user_limits():
    alice = STATE["alice"]
    assert alice.get("/users").status_code == 403
    assert alice.post("/workspace", json={"path": TMP, "mode": "readwrite"}).status_code == 403
    assert alice.post("/workspace/pick").status_code == 403
    ws = alice.get("/workspace").json()
    assert ws["grants"] == [] and ws["can_manage"] is False
    assert alice.post("/run", json={"task": "计算 1+2", "folder": TMP}).status_code == 403
    data = alice.post("/run", json={"task": "写笔记 计算 1+2 的结果"}).json()
    check = next(c for c in data["call_log"] if c["name"] == "规划前工具检查")
    assert "write_file（普通用户不能使用本地文件和命令工具）" in check["output"]
    me = alice.get("/auth/status").json()["user"]
    assert me["avatar"] == "A" and me["role_label"] == "普通用户" and me["kb_labels"] == ["财务"]


def test_history_and_threads_isolated():
    alice, bob = STATE["alice"], STATE["bob"]
    data = alice.post("/run", json={"task": "计算 6*7"}).json()
    thread = data["thread_id"]
    assert data["answer"] and any(c["name"] == "calculator" and "42" in c["output"] for c in data["call_log"])
    rounds = alice.get("/history", params={"task_key": ""}).json()["rounds"]
    assert any(r["thread_id"] == thread and r["status"] == "done" for r in rounds)
    assert all(r["thread_id"] != thread for r in bob.get("/history", params={"task_key": ""}).json()["rounds"])
    assert bob.get(f"/state/{thread}").status_code == 404
    assert bob.post("/resume", json={"thread_id": thread, "approved": True}).status_code == 404
    assert alice.get("/tasks").json()["summary"][""]["rounds"] >= 2


def test_short_term_context_per_task():
    alice = STATE["alice"]
    context = users.recent_context(users.user_for_token(alice.cookies.get(api.COOKIE))["id"], "")
    assert "计算 6*7" in context
    bob_id = users.user_for_token(STATE["bob"].cookies.get(api.COOKIE))["id"]
    assert "计算 6*7" not in users.recent_context(bob_id, "")


def test_long_term_memory_per_user():
    alice, bob = STATE["alice"], STATE["bob"]
    alice.post("/run", json={"task": "记住我喜欢简短回答，再算一下 2+3"})
    assert any("我喜欢简短回答" in m["text"] for m in alice.get("/memories").json()["memories"])
    assert bob.get("/memories").json()["memories"] == []
    data = alice.post("/run", json={"task": "简短回答 3+4"}).json()
    record = next(c for c in data["call_log"] if c["name"] == "memory.search")
    assert "我喜欢简短回答" in record["output"]
    data = bob.post("/run", json={"task": "简短回答 3+4"}).json()
    record = next(c for c in data["call_log"] if c["name"] == "memory.search")
    assert "我喜欢简短回答" not in (record["output"] or "")


def test_lockout_after_wrong_passwords():
    c = client()
    for _ in range(users.MAX_FAILED):
        assert c.post("/auth/login", json={"username": "bob", "password": "wrong-pass-1"}).status_code == 401
    r = c.post("/auth/login", json={"username": "bob", "password": "bob-pass-1"})
    assert r.status_code == 401 and "错误次数过多" in r.json()["detail"]
    con = sqlite3.connect(os.environ["USERS_DB"])
    con.execute("UPDATE users SET locked_until=0 WHERE username='bob'")
    con.commit()


def test_disable_and_reset():
    admin = STATE["admin"]
    bob_id = next(u["id"] for u in admin.get("/users").json()["users"] if u["username"] == "bob")
    admin.post("/users/update", json={"id": bob_id, "disabled": True})
    assert STATE["bob"].get("/tasks").status_code == 401  # 停用后旧会话失效
    admin.post("/users/update", json={"id": bob_id, "disabled": False})
    initial = admin.post("/users/reset", json={"id": bob_id}).json()["initial_password"]
    STATE["bob"] = first_login("bob", initial, "bob-pass-2")


def test_excel_import():
    from openpyxl import Workbook, load_workbook
    admin = STATE["admin"]
    template = admin.get("/users/template")
    assert template.status_code == 200
    assert load_workbook(io.BytesIO(template.content)).active["A1"].value == "用户名"
    wb = Workbook()
    ws = wb.active
    ws.append(users.TEMPLATE_HEADERS)
    ws.append(["carol", "", "普通用户", "meKnowledge/财务/2025;研发"])
    ws.append(["dave", "dave-init-1", "普通用户", ""])
    ws.append(["erin", "", "超级用户", "研发"])
    ws.append(["frank", "", "普通用户", "不存在的目录"])
    ws.append(["grace", "", "管理员", "研发"])  # 管理员不能导入管理员
    buf = io.BytesIO()
    wb.save(buf)
    r = admin.post("/users/import", files={"file": ("users.xlsx", buf.getvalue())})
    assert r.status_code == 200, r.text
    result = r.json()
    assert [c["username"] for c in result["created"]] == ["carol", "dave"]
    assert [e["username"] for e in result["errors"]] == ["erin", "frank", "grace"]
    carol = next(c for c in result["created"] if c["username"] == "carol")
    first_login("carol", carol["password"], "carol-pass-1")
    listed = {u["username"]: u for u in admin.get("/users").json()["users"]}
    assert listed["carol"]["kb_folders"] == ["财务/2025", "研发"]
    assert listed["dave"]["kb_folders"] == []  # 留空 = 没有知识库权限


def test_kb_folder_permissions():
    alice = {"role": "user", "kb_folders": ["财务"]}
    assert users.can_read_kb(alice, "财务/2025/报表.xlsx")
    assert not users.can_read_kb(alice, "财务部/x.md") and not users.can_read_kb(alice, "研发/a.py")
    assert users.can_read_kb({"role": "admin", "kb_folders": [""]}, "研发/a.py")
    assert users.can_read_kb({"role": "root", "kb_folders": []}, "任何/文件")
    tree = [f["path"] for f in STATE["admin"].get("/kb/folders").json()["folders"]]
    assert tree[:1] == [""] and "财务/2025" in tree


def test_agent_dir_never_grantable():
    admin = STATE["admin"]
    # 代码在 meagent/ 子包里，禁区必须是整个项目根，而不是 workspace.py 所在的文件夹
    package_dir = os.path.dirname(os.path.dirname(os.path.realpath(workspace.__file__)))
    assert workspace.AGENT_DIR == os.path.dirname(package_dir)
    assert os.path.isfile(os.path.join(workspace.AGENT_DIR, "meagent", "api.py"))
    for sub in ("", "static", "meagent", "meagent/tools", "skills"):
        path = os.path.join(workspace.AGENT_DIR, sub)
        r = admin.post("/workspace", json={"path": path, "mode": "read"})
        assert r.status_code == 400 and "agent 项目目录" in r.json()["detail"]
    parent = os.path.dirname(workspace.AGENT_DIR)
    with workspace.owner(None), workspace.scope(None):
        workspace.add_grant(parent, "readwrite")
        try:
            for fn, arg in ((workspace.read_text, os.path.join(workspace.AGENT_DIR, "meagent", "api.py")),
                            (workspace.validate_command, f"cat '{workspace.AGENT_DIR}/meagent/api.py'")):
                try:
                    fn(arg)
                    raise AssertionError("agent 目录应当被拒绝")
                except workspace.WorkspaceError as e:
                    assert "agent 项目目录" in str(e)
            listing = workspace.list_directory(parent)
            assert os.path.basename(workspace.AGENT_DIR) + "/" not in listing.splitlines()
            if workspace._sandbox_available():  # 相对路径绕过了静态检查，系统沙箱仍然挡住读写
                name = os.path.basename(workspace.AGENT_DIR)
                out = workspace.run_command(f"cat '{name}/meagent/api.py'")
                assert "FastAPI" not in out and "not permitted" in out, out
                workspace.run_command(f"touch '{name}/sandbox-probe.txt'")
                assert not os.path.exists(os.path.join(workspace.AGENT_DIR, "sandbox-probe.txt"))
        finally:
            workspace.remove_grant(parent)


def test_admin_grants_are_per_owner():
    admin, root = STATE["admin"], STATE["root"]
    folder = tempfile.mkdtemp(prefix="owned-", dir=TMP)
    assert admin.post("/workspace", json={"path": folder, "mode": "read"}).status_code == 200
    assert [g["path"] for g in admin.get("/workspace").json()["grants"]] == [os.path.realpath(folder)]
    assert root.get("/workspace").json()["grants"] == []
    assert root.post("/run", json={"task": "列出目录", "folder": folder}).status_code == 400


def test_logout():
    c = login("carol", "carol-pass-1")
    assert c.get("/tasks").status_code == 200
    c.post("/auth/logout")
    assert c.get("/tasks").status_code == 401


def test_reset_root_password():
    c = login("root", ROOT_PW)
    assert c.get("/users").status_code == 200
    try:
        users.reset_root_password("12345678")
        raise AssertionError("弱密码应被拒绝")
    except users.UserError:
        pass
    assert users.reset_root_password("new-root-9") == "root"
    # 旧会话失效、旧密码不能用、新密码可用
    assert c.get("/users").status_code == 401
    assert client().post("/auth/login", json={"username": "root", "password": ROOT_PW}).status_code == 401
    r = client().post("/auth/login", json={"username": "root", "password": "new-root-9"})
    assert r.status_code == 200 and not r.json()["user"]["must_change"]
    users.reset_root_password(ROOT_PW)  # 还原，不影响其他测试
    # 网页和接口里没有重设 root 的入口
    assert client().post("/auth/reset_root", json={"password": "x"}).status_code in (401, 404, 405)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ 登录与用户隔离测试全部通过")
