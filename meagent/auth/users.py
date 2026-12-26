"""
users.py —— 用户、登录会话、知识库目录权限、每个用户自己的对话记录与长期记忆
角色：
  root   ：第一次启动时由你自己创建，只有一个；可以新增管理员和普通用户
  admin  ：管理员；可以新增、修改普通用户，管理知识库和本地文件夹任务
  user   ：普通用户；只能用知识库和对话，可以修改自己的密码
知识库权限：
  按 meKnowledge 下的文件夹授权，保存为相对 meKnowledge 的路径；"" 表示整个 meKnowledge（全部知识库）。
数据：
  全部存在 data/users.sqlite（权限 600），不进打包文件。
"""
from __future__ import annotations
import io
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from meagent import paths
from meagent.auth import auth_core

ROLES = ("root", "admin", "user")
ROLE_LABEL = {"root": "超级管理员", "admin": "管理员", "user": "普通用户"}
SESSION_TTL = 7 * 24 * 3600
MAX_FAILED = 5
LOCK_SECONDS = 300
USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-\.\u4e00-\u9fff]{2,32}$")
_LOCK = threading.RLock()


class UserError(Exception):
    """用户相关的操作没有通过检查。消息会原样展示给页面。"""


def kb_root() -> str:
    path = os.getenv("KB_DIR") or paths.KB_DIR
    os.makedirs(path, exist_ok=True)
    return os.path.realpath(path)


def _db_path() -> str:
    return os.getenv("USERS_DB") or paths.data("users.sqlite")


@contextmanager
def _db():
    path = _db_path()
    fresh = not os.path.exists(path)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        if fresh:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        _migrate(con)
        yield con
        con.commit()
    finally:
        con.close()


def _migrate(con: sqlite3.Connection) -> None:
    con.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL,
        kb_folders TEXT NOT NULL DEFAULT '[]',
        must_change INTEGER NOT NULL DEFAULT 0,
        disabled INTEGER NOT NULL DEFAULT 0,
        failed INTEGER NOT NULL DEFAULT 0,
        locked_until REAL NOT NULL DEFAULT 0,
        created_by INTEGER,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        expires REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS rounds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        task_key TEXT NOT NULL,
        thread_id TEXT NOT NULL UNIQUE,
        task TEXT NOT NULL,
        status TEXT NOT NULL,
        data TEXT NOT NULL DEFAULT '{}',
        created REAL NOT NULL,
        updated REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS rounds_user_task ON rounds(user_id, task_key, id);
    CREATE TABLE IF NOT EXISTS memories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        text TEXT NOT NULL,
        created REAL NOT NULL
    );
    """)
    if "vec" not in {r[1] for r in con.execute("PRAGMA table_info(memories)")}:
        con.execute("ALTER TABLE memories ADD COLUMN vec TEXT")  # BGE-M3 向量（JSON），第一次检索时补算


# ---------------------------------------------------------------- 当前用户（图节点里读取）
_CURRENT: ContextVar[dict | None] = ContextVar("current_user", default=None)


@contextmanager
def acting_as(user: dict | None):
    token = _CURRENT.set(user)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current() -> dict | None:
    return _CURRENT.get()


def is_admin(user: dict | None) -> bool:
    return bool(user) and user.get("role") in ("root", "admin")


# ---------------------------------------------------------------- 知识库目录权限
def normalize_folder(text: str) -> str:
    """把输入的目录规范成相对 meKnowledge 的路径；"" 表示全部。目录必须存在且在 meKnowledge 里。"""
    raw = str(text or "").strip().strip("/").replace("\\", "/")
    if raw in ("", "全部", "全部知识库", "meKnowledge", "*"):
        return ""
    if raw.startswith("meKnowledge/"):
        raw = raw[len("meKnowledge/"):]
    root = kb_root()
    real = os.path.realpath(os.path.join(root, raw))
    if not (real == root or real.startswith(root + os.sep)):
        raise UserError(f"知识库目录不在 meKnowledge 里：{text}")
    if not os.path.isdir(real):
        raise UserError(f"知识库里没有这个文件夹：meKnowledge/{raw}")
    return os.path.relpath(real, root).replace(os.sep, "/") if real != root else ""


def normalize_folders(items: Any) -> list[str]:
    """文本里留空表示没有任何知识库权限；列表里的 "" 表示明确勾选了全部知识库。"""
    if isinstance(items, str):
        items = [part for part in re.split(r"[;；,，\n]+", items) if part.strip()]
    folders = []
    for item in items or []:
        folder = normalize_folder(item)
        if folder == "":
            return [""]
        if folder not in folders:
            folders.append(folder)
    # 已经包含上级目录的下级目录不用重复保存
    return [f for f in folders if not any(f != o and f.startswith(o + "/") for o in folders)]


def folder_label(folder: str) -> str:
    return "全部知识库" if folder == "" else folder


def kb_tree(max_depth: int = 3) -> list[dict]:
    """meKnowledge 下的文件夹（给管理员勾选权限用）。"""
    root = kb_root()
    out = [{"path": "", "label": "meKnowledge（全部知识库）", "depth": 0}]

    def walk(path: str, depth: int):
        if depth > max_depth:
            return
        try:
            names = sorted(os.listdir(path))
        except OSError:
            return
        for name in names:
            full = os.path.join(path, name)
            if name.startswith(".") or not os.path.isdir(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            out.append({"path": rel, "label": name, "depth": depth})
            walk(full, depth + 1)

    walk(root, 1)
    return out


def can_read_kb(user: dict | None, rel_path: str) -> bool:
    """rel_path 是相对 meKnowledge 的文件或目录路径。"""
    if not user:
        return False
    if user.get("role") == "root":
        return True
    rel = str(rel_path or "").strip("/")
    for folder in user.get("kb_folders") or []:
        if folder == "" or rel == folder or rel.startswith(folder + "/"):
            return True
    return False


# ---------------------------------------------------------------- 用户
def _public(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    folders = [""] if row["role"] == "root" else json.loads(row["kb_folders"] or "[]")
    name = row["username"]
    return {
        "id": row["id"], "username": name, "role": row["role"], "role_label": ROLE_LABEL[row["role"]],
        "kb_folders": folders, "kb_labels": [folder_label(f) for f in folders],
        "must_change": bool(row["must_change"]), "disabled": bool(row["disabled"]),
        "avatar": name[:1].upper(), "created_at": row["created_at"],
    }


def setup_needed() -> bool:
    with _db() as con:
        return con.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def _check_username(username: str) -> str:
    name = (username or "").strip()
    if not USERNAME_RE.match(name):
        raise UserError("用户名 2–32 位，只能用中英文、数字、下划线、点和短横线")
    return name


def _check_password(password: str) -> None:
    reason = auth_core.check_strength(password)
    if reason:
        raise UserError(reason)


def create_root(username: str, password: str) -> dict:
    name = _check_username(username)
    _check_password(password)
    with _LOCK, _db() as con:
        if con.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            raise UserError("已经创建过超级管理员")
        con.execute(
            "INSERT INTO users(username, password_hash, role, kb_folders, created_at) VALUES (?,?,?,?,?)",
            (name, auth_core.hash_password(password), "root", json.dumps([""]), time.time()),
        )
        return _public(con.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())


def get_user(user_id: int) -> dict | None:
    with _db() as con:
        return _public(con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())


def list_users() -> list[dict]:
    with _db() as con:
        return [_public(r) for r in con.execute("SELECT * FROM users ORDER BY id")]


def _can_manage(actor: dict, target_role: str) -> bool:
    if actor["role"] == "root":
        return target_role in ("admin", "user")
    if actor["role"] == "admin":
        return target_role == "user"
    return False


def create_user(actor: dict, username: str, password: str | None, role: str, kb_folders: Any) -> tuple[dict, str]:
    """返回 (用户, 初始密码)。password 为空时自动生成，用户首次登录必须改密码。"""
    if role not in ("admin", "user"):
        raise UserError("角色只能是管理员（admin）或普通用户（user）")
    if not _can_manage(actor, role):
        raise UserError("只有超级管理员可以新增管理员；管理员只能新增普通用户")
    name = _check_username(username)
    initial = (password or "").strip() or auth_core.generate_password()
    _check_password(initial)
    folders = normalize_folders(kb_folders)
    with _LOCK, _db() as con:
        if con.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
            raise UserError(f"用户名已存在：{name}")
        con.execute(
            "INSERT INTO users(username, password_hash, role, kb_folders, must_change, created_by, created_at)"
            " VALUES (?,?,?,?,1,?,?)",
            (name, auth_core.hash_password(initial), role, json.dumps(folders, ensure_ascii=False), actor["id"], time.time()),
        )
        user = _public(con.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())
    return user, initial


def _target(con, actor: dict, user_id: int) -> sqlite3.Row:
    row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if row is None:
        raise UserError("没有这个用户")
    if not _can_manage(actor, row["role"]):
        raise UserError("没有权限修改这个账号")
    return row


def update_user(actor: dict, user_id: int, role: str | None = None, kb_folders: Any = None,
                disabled: bool | None = None) -> dict:
    with _LOCK, _db() as con:
        row = _target(con, actor, user_id)
        if role is not None:
            if role not in ("admin", "user") or not _can_manage(actor, role):
                raise UserError("没有权限设置这个角色")
            con.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
        if kb_folders is not None:
            con.execute("UPDATE users SET kb_folders=? WHERE id=?",
                        (json.dumps(normalize_folders(kb_folders), ensure_ascii=False), user_id))
        if disabled is not None:
            con.execute("UPDATE users SET disabled=? WHERE id=?", (1 if disabled else 0, user_id))
            if disabled:
                con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        return _public(con.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone())


def reset_password(actor: dict, user_id: int) -> str:
    initial = auth_core.generate_password()
    with _LOCK, _db() as con:
        _target(con, actor, user_id)
        con.execute("UPDATE users SET password_hash=?, must_change=1, failed=0, locked_until=0 WHERE id=?",
                    (auth_core.hash_password(initial), user_id))
        con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    return initial


def reset_root_password(new_password: str) -> str:
    """忘记 root 密码时的应急办法：只能在本机命令行调用（reset_root.command），网页和接口里没有入口。
    直接设置新密码、解除锁定、让所有已登录会话失效；返回 root 的用户名。"""
    _check_password(new_password)
    with _LOCK, _db() as con:
        row = con.execute("SELECT * FROM users WHERE role='root' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            raise UserError("还没有创建超级管理员，请先打开网页完成第一次设置")
        con.execute("UPDATE users SET password_hash=?, must_change=0, failed=0, locked_until=0, disabled=0 WHERE id=?",
                    (auth_core.hash_password(new_password), row["id"]))
        con.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
        return row["username"]


def delete_user(actor: dict, user_id: int) -> None:
    with _LOCK, _db() as con:
        _target(con, actor, user_id)
        for table in ("sessions", "rounds", "memories"):
            con.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
        con.execute("DELETE FROM users WHERE id=?", (user_id,))


def change_password(user_id: int, old: str, new: str) -> None:
    _check_password(new)
    if old == new:
        raise UserError("新密码不能和旧密码相同")
    with _LOCK, _db() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None or not auth_core.verify_password(row["password_hash"], old)[0]:
            raise UserError("旧密码不正确")
        con.execute("UPDATE users SET password_hash=?, must_change=0 WHERE id=?",
                    (auth_core.hash_password(new), user_id))


def confirm_password(user_id: int, password: str) -> None:
    """危险操作前再次确认当前用户的密码。输错计入失败次数，和登录共用锁定规则。"""
    with _LOCK, _db() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        now = time.time()
        if row is None or row["disabled"]:
            raise UserError("账号不可用")
        if row["locked_until"] > now:
            raise UserError(f"密码错误次数过多，请 {int(row['locked_until'] - now) // 60 + 1} 分钟后再试")
        if not auth_core.verify_password(row["password_hash"], password or "")[0]:
            failed = row["failed"] + 1
            locked = now + LOCK_SECONDS if failed >= MAX_FAILED else 0
            con.execute("UPDATE users SET failed=?, locked_until=? WHERE id=?",
                        (0 if locked else failed, locked, row["id"]))
            con.commit()
            raise UserError("密码不正确" + ("，已锁定 5 分钟" if locked else ""))
        con.execute("UPDATE users SET failed=0 WHERE id=?", (row["id"],))


# ---------------------------------------------------------------- 登录会话
def login(username: str, password: str) -> tuple[dict, str]:
    """成功返回 (用户, 会话令牌)。连续输错 5 次锁定 5 分钟。"""
    with _LOCK, _db() as con:
        row = con.execute("SELECT * FROM users WHERE username=?", ((username or "").strip(),)).fetchone()
        now = time.time()
        if row is None:
            auth_core.verify_password("", password)  # 用户不存在时也做一次校验，避免靠耗时猜用户名
            raise UserError("用户名或密码不正确")
        if row["disabled"]:
            raise UserError("这个账号已被停用，请联系管理员")
        if row["locked_until"] > now:
            raise UserError(f"密码错误次数过多，请 {int(row['locked_until'] - now) // 60 + 1} 分钟后再试")
        ok, rehash = auth_core.verify_password(row["password_hash"], password)
        if not ok:
            failed = row["failed"] + 1
            locked = now + LOCK_SECONDS if failed >= MAX_FAILED else 0
            con.execute("UPDATE users SET failed=?, locked_until=? WHERE id=?",
                        (0 if locked else failed, locked, row["id"]))
            con.commit()  # 抛错会跳过 _db() 末尾的提交，失败次数必须先落盘
            raise UserError("用户名或密码不正确")
        if rehash:
            con.execute("UPDATE users SET password_hash=? WHERE id=?", (auth_core.hash_password(password), row["id"]))
        con.execute("UPDATE users SET failed=0, locked_until=0 WHERE id=?", (row["id"],))
        con.execute("DELETE FROM sessions WHERE expires<?", (now,))
        token, digest = auth_core.new_token()
        con.execute("INSERT INTO sessions(token_hash, user_id, expires) VALUES (?,?,?)",
                    (digest, row["id"], now + SESSION_TTL))
        return _public(row), token


def user_for_token(token: str | None) -> dict | None:
    if not token:
        return None
    with _db() as con:
        row = con.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>?",
            (auth_core.token_digest(token), time.time()),
        ).fetchone()
        if row is None or row["disabled"]:
            return None
        return _public(row)


def logout(token: str | None) -> None:
    with _db() as con:
        con.execute("DELETE FROM sessions WHERE token_hash=?", (auth_core.token_digest(token or ""),))


# ---------------------------------------------------------------- 每个用户自己的对话记录
def add_round(user_id: int, task_key: str, thread_id: str, task: str) -> int:
    now = time.time()
    with _db() as con:
        cur = con.execute(
            "INSERT INTO rounds(user_id, task_key, thread_id, task, status, data, created, updated)"
            " VALUES (?,?,?,?, 'running', '{}', ?, ?)",
            (user_id, task_key, thread_id, task, now, now),
        )
        return cur.lastrowid


def update_round(thread_id: str, status: str, data: dict) -> None:
    with _db() as con:
        con.execute("UPDATE rounds SET status=?, data=?, updated=? WHERE thread_id=?",
                    (status, json.dumps(data, ensure_ascii=False, default=str), time.time(), thread_id))


def get_round(user_id: int, thread_id: str) -> dict | None:
    with _db() as con:
        row = con.execute("SELECT * FROM rounds WHERE thread_id=? AND user_id=?", (thread_id, user_id)).fetchone()
        return _round(row) if row else None


def claim_resume(user_id: int, thread_id: str, approval_id: str) -> bool:
    """串行认领同一次审批，避免并发提交或迟到的重试执行两次。"""
    with _db() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT data FROM rounds WHERE user_id=? AND thread_id=? AND status='interrupted'",
                          (user_id, thread_id)).fetchone()
        if row is None:
            return False
        approval = json.loads(row["data"] or "{}").get("approval") or {}
        if (approval.get("approval_id") or "") != approval_id:
            return False
        con.execute("UPDATE rounds SET status='running', updated=? WHERE user_id=? AND thread_id=?",
                    (time.time(), user_id, thread_id))
        return True


def set_feedback(user_id: int, thread_id: str, value: str) -> dict | None:
    """给自己的一轮回答点赞 / 点差（value 为 up、down 或空字符串表示取消），返回更新后的这一轮。"""
    with _db() as con:
        row = con.execute("SELECT * FROM rounds WHERE thread_id=? AND user_id=?", (thread_id, user_id)).fetchone()
        if row is None:
            return None
        data = json.loads(row["data"] or "{}")
        if value:
            data["feedback"] = value
        else:
            data.pop("feedback", None)
        con.execute("UPDATE rounds SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False, default=str), row["id"]))
        return _round(con.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone())


def round_owner(thread_id: str) -> int | None:
    with _db() as con:
        row = con.execute("SELECT user_id FROM rounds WHERE thread_id=?", (thread_id,)).fetchone()
        return row["user_id"] if row else None


def _round(row: sqlite3.Row) -> dict:
    data = json.loads(row["data"] or "{}")
    data.update(id=row["id"], thread_id=row["thread_id"], task=row["task"], status=row["status"],
                task_key=row["task_key"], created=row["created"])
    return data


def list_rounds(user_id: int, task_key: str, limit: int = 50) -> list[dict]:
    with _db() as con:
        rows = con.execute(
            "SELECT * FROM (SELECT * FROM rounds WHERE user_id=? AND task_key=? ORDER BY id DESC LIMIT ?) ORDER BY id",
            (user_id, task_key, limit),
        ).fetchall()
        return [_round(r) for r in rows]


def task_summary(user_id: int) -> dict:
    """{task_key: {rounds, waiting}}，给任务列表显示轮数和待审批。"""
    with _db() as con:
        rows = con.execute(
            "SELECT task_key, COUNT(*) AS n, SUM(status='interrupted') AS waiting FROM rounds WHERE user_id=? GROUP BY task_key",
            (user_id,),
        ).fetchall()
        return {r["task_key"]: {"rounds": r["n"], "waiting": bool(r["waiting"])} for r in rows}


def recent_context(user_id: int, task_key: str, turns: int = 3, *, require_origin: bool = False) -> str:
    """模型上下文只使用允许传给云端的历史，原回答仍可在页面查看。"""
    done = [r for r in list_rounds(user_id, task_key, limit=10)
            if r["status"] == "done" and not r.get("local_only")
            and ("local_only" in r or (not require_origin and not any(
                c.get("stage") == "local_answer" for c in r.get("llm_calls") or []
            )))][-turns:]
    parts = []
    for i, r in enumerate(done, 1):
        answer = str(r.get("answer") or "").strip()
        if len(answer) > 600:
            answer = answer[:600] + "…"
        parts.append(f"第 {i} 轮 用户：{r['task'].strip()}\n回答：{answer or '（无）'}")
    return "\n".join(parts)


def clear_rounds(user_id: int, task_key: str) -> None:
    with _db() as con:
        con.execute("DELETE FROM rounds WHERE user_id=? AND task_key=?", (user_id, task_key))


# ---------------------------------------------------------------- 长期记忆（偏好，跨任务共享，按用户隔离）
def add_memory(user_id: int, text: str, kind: str = "preference") -> None:
    text = (text or "").strip()
    if not text:
        return
    with _db() as con:
        if con.execute("SELECT 1 FROM memories WHERE user_id=? AND text=?", (user_id, text)).fetchone():
            return
        con.execute("INSERT INTO memories(user_id, kind, text, created) VALUES (?,?,?,?)",
                    (user_id, kind, text[:500], time.time()))


def list_memories(user_id: int, with_vectors: bool = False) -> list[dict]:
    cols = "id, kind, text, created" + (", vec" if with_vectors else "")
    with _db() as con:
        return [dict(r) for r in con.execute(
            f"SELECT {cols} FROM memories WHERE user_id=? ORDER BY id", (user_id,))]


def set_memory_vectors(vectors: dict[int, list[float]]) -> None:
    with _db() as con:
        con.executemany("UPDATE memories SET vec=? WHERE id=?",
                        [(json.dumps([round(x, 5) for x in v]), mid) for mid, v in vectors.items()])


def delete_memory(user_id: int, memory_id: int) -> None:
    with _db() as con:
        con.execute("DELETE FROM memories WHERE user_id=? AND id=?", (user_id, memory_id))


# ---------------------------------------------------------------- Excel 导入
TEMPLATE_HEADERS = ["用户名", "初始密码（留空自动生成）", "角色（管理员/普通用户）", "知识库权限（多个用 ; 分隔，全部填 meKnowledge）"]
_ROLE_WORDS = {"管理员": "admin", "admin": "admin", "普通用户": "user", "用户": "user", "user": "user", "": "user"}


def excel_template() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "账号"
    ws.append(TEMPLATE_HEADERS)
    ws.append(["zhangsan", "", "普通用户", "meKnowledge"])
    for col, width in zip("ABCD", (16, 26, 24, 50)):
        ws.column_dimensions[col].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def import_excel(actor: dict, content: bytes) -> dict:
    """逐行导入。返回 {created: [{username, password, role}], errors: [{row, message}]}；
    生成的初始密码只在这次结果里出现一次。"""
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as e:
        raise UserError(f"无法读取 Excel：{e}")
    ws = wb.worksheets[0]
    created, errors = [], []
    for index, row in enumerate(ws.iter_rows(values_only=True), 1):
        cells = ["" if c is None else str(c).strip() for c in (list(row) + [None] * 4)[:4]]
        if index == 1 and cells[0].startswith("用户名"):
            continue
        if not any(cells):
            continue
        name, password, role_word, folders = cells
        role = _ROLE_WORDS.get(role_word.lower() if role_word.isascii() else role_word)
        try:
            if role is None:
                raise UserError(f"角色只能填 管理员 或 普通用户，这里是“{role_word}”")
            user, initial = create_user(actor, name, password or None, role, folders or "")
            created.append({"username": user["username"], "role": user["role_label"],
                            "password": initial, "kb": "、".join(user["kb_labels"]) or "无"})
        except UserError as e:
            errors.append({"row": index, "username": name, "message": str(e)})
    return {"created": created, "errors": errors}
