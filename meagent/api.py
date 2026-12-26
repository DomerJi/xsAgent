"""
api.py —— FastAPI 全栈接口（后端）
登录：
  GET  /auth/status        是否需要初始化、当前登录用户
  POST /auth/setup         第一次启动：创建超级管理员（root）并登录
  POST /auth/login         登录，写入 HttpOnly 会话 Cookie
  POST /auth/logout        退出
  POST /auth/password      修改自己的密码
用户管理（管理员）：
  GET  /users              用户列表
  POST /users              新增用户 {username, password?, role, kb_folders}
  POST /users/update       修改角色 / 知识库权限 / 停用 {id, ...}
  POST /users/reset        重置密码（返回新的初始密码）
  POST /users/delete       删除用户及其对话和记忆
  GET  /users/template     下载 Excel 模板
  POST /users/import       上传 Excel 批量新增
  GET  /kb/folders         meKnowledge 下的文件夹（勾选权限用）
知识库：
  GET  /kb/status          已入库文件数；管理员还能看到待更新文件、跳过的文件、服务状态和任务进度
  POST /kb/job             管理员：{kind: update|rebuild} 增量更新（没有索引时首次建立）或重新建立
  POST /kb/search          在自己有权限的文件夹里检索 {query, k}
对话（每个用户只能看到自己的）：
  GET  /tasks              任务列表：本地文件夹任务 + 每个任务的轮数
  GET  /history            某个任务的对话记录 ?task_key=
  POST /history/clear      清空某个任务的对话记录
  POST /run                运行 Agent {task, folder}；遇到需要审批的操作返回 interrupted
  POST /resume             批准/拒绝 {thread_id, approved}
  GET  /state/{thread_id}  读取该轮最新状态
  GET/POST /memories       自己的长期偏好
大模型设置（管理员）：
  GET/POST /settings/model, POST /settings/model/test   接口地址、模型名、API Key（Key 只写不读）
本地文件夹任务（仅管理员）：
  GET/POST /workspace, /workspace/update, /workspace/remove, /workspace/pick, /workspace/open
安全：
  - Host 必须是本机或这台电脑当前的局域网地址，跨站来源（Origin）的写请求会被拒绝；
  - GET /connect、/connect.svg 给出手机扫码用的地址和二维码（不用登录）；
  - 会话 Cookie：HttpOnly + SameSite=Strict，数据库里只存令牌哈希；
  - 线程归属：每一轮对话的 thread_id 由服务端生成并记录主人，别人的 thread_id 无法读取或审批。
"""
from __future__ import annotations
import json
import os
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from meagent import answer_export, backup, logs, modelconfig, netinfo, paths
from meagent.agent import streams
from meagent.agent.graph import build_graph, pack_run_result, thread_config, collect_interrupts, jsonable
from meagent.kb import core as kb
from meagent.customtool import connectors, folders as toolkit_folders, runner as toolkit_runner, store as toolkits, wizard
from meagent.customtool.docs import ocr_engine
from meagent.customtool.model import ToolkitError, validate as validate_toolkit
from meagent.auth import users
from meagent.tools import workspace

try:
    from langgraph.types import Command
except Exception:  # 离线环境没有 Command 时，resume 接口会明确报错
    Command = None  # type: ignore

@asynccontextmanager
async def lifespan(_app: FastAPI):
    log = logs.setup()
    log.info("服务启动：项目 %s，数据 %s", paths.PROJECT_ROOT, paths.data_dir())
    if os.getenv("AGENT_BACKUP", "1") != "0":
        backup.start_scheduler(log=log.info)
    yield
    log.info("服务停止")


app = FastAPI(title="Agent 实战 API", lifespan=lifespan)
_PORT = os.getenv("PORT", "8000")
ALLOWED_ORIGINS = [f"http://{h}:{_PORT}" for h in ("127.0.0.1", "localhost")]
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS, allow_methods=["*"], allow_headers=["*"],
                   allow_credentials=True)
COOKIE = "agent_session"
PUBLIC_PATHS = {"/", "/app.css", "/app.js", "/health", "/connect", "/connect.svg",
                "/auth/status", "/auth/setup", "/auth/login", "/auth/logout"}


@app.middleware("http")
async def guard(request: Request, call_next):
    raw = request.headers.get("host") or ""
    host = raw.split("]")[0] + "]" if raw.startswith("[") else raw.split(":")[0]
    if not netinfo.host_allowed(host):
        return JSONResponse({"detail": "只能通过本机或同一局域网里这台电脑的地址访问"}, status_code=403)
    origin = request.headers.get("origin")
    if origin and request.method != "GET" and not netinfo.origin_allowed(origin):
        return JSONResponse({"detail": f"不允许的来源：{origin}"}, status_code=403)
    user = users.user_for_token(request.cookies.get(COOKIE))
    request.state.user = user
    path = request.url.path
    if path not in PUBLIC_PATHS:
        if user is None:
            return JSONResponse({"detail": "请先登录"}, status_code=401)
        if user["must_change"] and path != "/auth/password":
            return JSONResponse({"detail": "首次登录请先修改密码"}, status_code=403)
    return await call_next(request)


_graph = build_graph(checkpoint=True)
_STATIC_INDEX = os.path.join(paths.STATIC_DIR, "index.html")


def _me(request: Request) -> dict:
    return request.state.user


def _admin(request: Request) -> dict:
    user = request.state.user
    if not users.is_admin(user):
        raise HTTPException(status_code=403, detail="只有管理员可以进行这个操作")
    return user


def _bad(e: Exception):
    raise HTTPException(status_code=400, detail=str(e))


# ---------------------------------------------------------------- 页面与健康检查
@app.get("/")
def index():
    return FileResponse(_STATIC_INDEX, headers={"Cache-Control": "no-cache"})


@app.get("/app.css")
def app_css():
    return FileResponse(os.path.join(paths.STATIC_DIR, "app.css"), media_type="text/css",
                        headers={"Cache-Control": "no-cache"})


@app.get("/app.js")
def app_js():
    return FileResponse(os.path.join(paths.STATIC_DIR, "app.js"), media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/connect")
def connect_info():
    urls = netinfo.service_urls()
    return {"url": urls[0] if urls else "", "urls": urls, "local": f"http://127.0.0.1:{netinfo.port()}/"}


@app.get("/connect.svg")
def connect_qr():
    urls = netinfo.service_urls()
    if not urls:
        raise HTTPException(status_code=404, detail="没有检测到局域网地址，请确认电脑已连上 WiFi")
    import io
    import segno
    buf = io.BytesIO()
    segno.make(urls[0], error="m").save(buf, kind="svg", scale=8, border=2, dark="#111111", light="#ffffff")
    return Response(buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- 登录
class Credentials(BaseModel):
    username: str
    password: str


class PasswordReq(BaseModel):
    old_password: str
    new_password: str


def _with_session(user: dict, token: str) -> JSONResponse:
    resp = JSONResponse({"user": user})
    resp.set_cookie(COOKIE, token, max_age=users.SESSION_TTL, httponly=True, samesite="strict", path="/")
    return resp


@app.get("/auth/status")
def auth_status(request: Request):
    return {"setup_needed": users.setup_needed(), "user": request.state.user}


@app.post("/auth/setup")
def auth_setup(req: Credentials):
    try:
        root = users.create_root(req.username, req.password)
        user, token = users.login(req.username, req.password)
    except users.UserError as e:
        _bad(e)
    workspace.claim_unowned(root["id"])
    return _with_session(user, token)


@app.post("/auth/login")
def auth_login(req: Credentials):
    try:
        user, token = users.login(req.username, req.password)
    except users.UserError as e:
        raise HTTPException(status_code=401, detail=str(e))
    return _with_session(user, token)


@app.post("/auth/logout")
def auth_logout(request: Request):
    users.logout(request.cookies.get(COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.post("/auth/password")
def auth_password(req: PasswordReq, request: Request):
    try:
        users.change_password(_me(request)["id"], req.old_password, req.new_password)
    except users.UserError as e:
        _bad(e)
    return {"user": users.get_user(_me(request)["id"])}


# ---------------------------------------------------------------- 用户管理（管理员）
class NewUserReq(BaseModel):
    username: str
    password: str = ""
    role: str = "user"
    kb_folders: list[str] = []


class UserUpdateReq(BaseModel):
    id: int
    role: str | None = None
    kb_folders: list[str] | None = None
    disabled: bool | None = None


class UserIdReq(BaseModel):
    id: int


def _users_payload(actor: dict) -> dict:
    rows = users.list_users()
    for row in rows:
        row["manageable"] = users._can_manage(actor, row["role"])
    return {"users": rows, "can_create_admin": actor["role"] == "root"}


@app.get("/users")
def list_users(request: Request):
    return _users_payload(_admin(request))


@app.post("/users")
def create_user(req: NewUserReq, request: Request):
    actor = _admin(request)
    try:
        user, initial = users.create_user(actor, req.username, req.password, req.role, req.kb_folders)
    except users.UserError as e:
        _bad(e)
    return {**_users_payload(actor), "created": user, "initial_password": initial}


@app.post("/users/update")
def update_user(req: UserUpdateReq, request: Request):
    actor = _admin(request)
    try:
        users.update_user(actor, req.id, req.role, req.kb_folders, req.disabled)
    except users.UserError as e:
        _bad(e)
    return _users_payload(actor)


@app.post("/users/reset")
def reset_user(req: UserIdReq, request: Request):
    actor = _admin(request)
    try:
        initial = users.reset_password(actor, req.id)
    except users.UserError as e:
        _bad(e)
    return {**_users_payload(actor), "initial_password": initial}


@app.post("/users/delete")
def delete_user(req: UserIdReq, request: Request):
    actor = _admin(request)
    try:
        users.delete_user(actor, req.id)
    except users.UserError as e:
        _bad(e)
    return _users_payload(actor)


@app.get("/users/template")
def users_template(request: Request):
    _admin(request)
    return Response(
        users.excel_template(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''users-template.xlsx"},
    )


@app.post("/users/import")
async def users_import(request: Request, file: UploadFile = File(...)):
    actor = _admin(request)
    content = await file.read()
    if len(content) > 5_000_000:
        raise HTTPException(status_code=400, detail="Excel 文件过大（上限 5 MB）")
    try:
        result = users.import_excel(actor, content)
    except users.UserError as e:
        _bad(e)
    return {**_users_payload(actor), **result}


@app.get("/kb/folders")
def kb_folders(request: Request):
    _admin(request)
    return {"folders": users.kb_tree()}


# ---------------------------------------------------------------- 知识库
class KBJobReq(BaseModel):
    kind: str = "update"


class KBSearchReq(BaseModel):
    query: str
    k: int = 5


@app.get("/kb/status")
def kb_status(request: Request):
    return kb.status(_me(request))


@app.post("/kb/job")
def kb_job(req: KBJobReq, request: Request):
    actor = _admin(request)
    try:
        kb.start(req.kind, actor)
    except kb.KBError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return kb.status(actor)


class KBLocalOnlyReq(BaseModel):
    folders: list[str] = []


@app.post("/kb/local_only")
def kb_local_only(req: KBLocalOnlyReq, request: Request):
    actor = _admin(request)
    try:
        kb.set_local_only(actor, req.folders)
    except kb.KBError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return kb.status(actor)


@app.post("/kb/search")
def kb_search(req: KBSearchReq, request: Request):
    try:
        return {"hits": kb.search(_me(request), req.query, max(1, min(req.k, 20)))}
    except kb.KBError as e:
        _bad(e)


# ---------------------------------------------------------------- 长期偏好（自己的）
class MemoryReq(BaseModel):
    text: str = ""
    id: int | None = None


@app.get("/memories")
def list_memories(request: Request):
    return {"memories": users.list_memories(_me(request)["id"])}


@app.post("/memories")
def add_memory(req: MemoryReq, request: Request):
    users.add_memory(_me(request)["id"], req.text)
    return list_memories(request)


@app.post("/memories/delete")
def delete_memory(req: MemoryReq, request: Request):
    users.delete_memory(_me(request)["id"], req.id or 0)
    return list_memories(request)


# ---------------------------------------------------------------- 本地文件夹任务（仅管理员）
class GrantReq(BaseModel):
    path: str
    mode: str = "read"
    approval: str = "always"


class GrantUpdateReq(BaseModel):
    path: str
    mode: str | None = None
    approval: str | None = None
    toolkit: str | None = None


class OpenReq(BaseModel):
    path: str


def _workspace_payload(user: dict) -> dict:
    if not users.is_admin(user):
        return {"grants": [], "shell": "", "can_manage": False}
    with workspace.owner(user["id"]):
        return {"grants": workspace.list_grants(), "shell": workspace.confinement_mode(), "can_manage": True}


@app.get("/workspace")
def get_workspace(request: Request):
    return _workspace_payload(_me(request))


@app.post("/workspace")
def add_workspace(req: GrantReq, request: Request):
    user = _admin(request)
    with workspace.owner(user["id"]):
        try:
            workspace.add_grant(req.path, req.mode, req.approval)
        except workspace.WorkspaceError as e:
            _bad(e)
    return _workspace_payload(user)


@app.post("/workspace/update")
def update_workspace(req: GrantUpdateReq, request: Request):
    user = _admin(request)
    created = []
    with workspace.owner(user["id"]):
        try:
            tk = toolkits.get(req.toolkit, user) if req.toolkit else None
            grants = workspace.update_grant(req.path, req.mode, req.approval, req.toolkit)
            grant = next((g for g in grants if g["path"] == os.path.realpath(os.path.expanduser(req.path))), None)
            if tk and grant and grant["mode"] == "readwrite":
                created = toolkit_folders.prepare(tk, grant["path"])
        except (workspace.WorkspaceError, ToolkitError, OSError) as e:
            _bad(e)
    return {**_workspace_payload(user), "created": created}


@app.post("/workspace/remove")
def remove_workspace(req: GrantReq, request: Request):
    user = _admin(request)
    with workspace.owner(user["id"]):
        workspace.remove_grant(req.path)
    return _workspace_payload(user)


@app.post("/workspace/open")
def open_workspace(req: OpenReq, request: Request):
    user = _admin(request)
    with workspace.owner(user["id"]):
        try:
            return {"path": workspace.open_folder(req.path)}
        except workspace.WorkspaceError as e:
            _bad(e)


@app.post("/workspace/pick")
def pick_workspace(request: Request):
    _admin(request)
    try:
        return {"path": workspace.pick_folder()}
    except workspace.WorkspaceError as e:
        _bad(e)


# ---------------------------------------------------------------- 对话
class RunReq(BaseModel):
    task: str
    # 任务文件夹：空字符串表示普通对话；只有管理员可以选择本地文件夹任务。
    folder: str = ""
    # 工具包 id：有值时按工具包的固定步骤执行。
    toolkit: str = ""


class ResumeReq(BaseModel):
    thread_id: str
    approved: bool = False
    approval_id: str = ""
    # 工具包分支询问时用户选的选项
    choice: str = ""


class TaskKeyReq(BaseModel):
    task_key: str = ""


def _state_user(user: dict) -> dict:
    return {k: user[k] for k in ("id", "username", "role", "kb_folders")}


def _task_key(user: dict, folder: str) -> str:
    folder = (folder or "").strip()
    if not folder:
        return ""
    if not users.is_admin(user):
        raise HTTPException(status_code=403, detail="普通用户不能使用本地文件夹任务")
    real = os.path.realpath(os.path.expanduser(folder))
    with workspace.owner(user["id"]):
        if not any(g["path"] == real for g in workspace.list_grants()):
            raise HTTPException(status_code=400, detail=f"这个文件夹还没有授权：{real}")
    return real


def _own_thread(user: dict, thread_id: str) -> None:
    if users.round_owner(thread_id) != user["id"]:
        raise HTTPException(status_code=404, detail="没有找到这一轮对话")


def _invoke_or_explain(payload, cfg: dict):
    """运行图；模型或网络出错时返回可读的原因，而不是笼统的 500。"""
    try:
        return _graph.invoke(payload, cfg)
    except HTTPException:
        raise
    except Exception as e:
        text = str(e)
        if "404" in text and ("Not Found" in text or "not found" in text):
            hint = "模型接口返回 404：请检查 OPENAI_BASE_URL 是否正确（例如 https://api.deepseek.com/v1），以及模型名是否存在。"
        elif "401" in text or "Unauthorized" in text or "invalid api key" in text.lower():
            hint = "模型接口返回 401：API Key 无效或已过期。"
        else:
            hint = "运行出错。"
        raise HTTPException(status_code=502, detail=f"{hint} 原始错误：{type(e).__name__}: {text[:300]}")


def _run_and_record(payload, thread_id: str, user: dict, task: str) -> dict:
    cfg = thread_config(thread_id)
    started = time.monotonic()
    streams.open(thread_id)
    try:
        final = _invoke_or_explain(payload, cfg)
        packed = pack_run_result(_graph, cfg, final)
        status = "interrupted" if packed["interrupted"] else "done"
        if status == "interrupted" and isinstance(packed["approval"], dict):
            # 同一 LangGraph 节点可能连续暂停多次，每张审批卡都要有独立标识。
            packed["approval"]["approval_id"] = uuid.uuid4().hex
        users.update_round(thread_id, status, {
            "plan": packed.get("plan") or [],
            "calls": packed.get("call_log") or [],
            "llm_calls": packed.get("llm_calls") or [],
            "approval": packed.get("approval") if packed["interrupted"] else None,
            "answer": packed.get("answer") or "",
            "local_only": packed["local_only"],
        })
        logs.task_done(user, thread_id, task, status, time.monotonic() - started, packed)
        return packed
    except HTTPException as e:
        users.update_round(thread_id, "error", {"error": e.detail})
        try:
            values = _graph.get_state(cfg).values or {}
        except Exception:
            values = {}
        logs.task_done(user, thread_id, task, "error", time.monotonic() - started, values, str(e.detail))
        raise
    except Exception as e:
        message = "无法保存执行结果，请刷新历史记录后确认状态。"
        users.update_round(thread_id, "error", {"error": message})
        logs.task_done(user, thread_id, task, "error", time.monotonic() - started, error=type(e).__name__)
        raise HTTPException(status_code=500, detail=message) from e
    finally:
        streams.close(thread_id)


@app.get("/tasks")
def tasks(request: Request):
    user = _me(request)
    return {**_workspace_payload(user), "summary": users.task_summary(user["id"])}


@app.get("/history")
def history(request: Request, task_key: str = ""):
    return {"rounds": users.list_rounds(_me(request)["id"], task_key)}


@app.post("/history/clear")
def clear_history(req: TaskKeyReq, request: Request):
    users.clear_rounds(_me(request)["id"], req.task_key)
    return {"ok": True}


class FeedbackReq(BaseModel):
    thread_id: str
    value: str = ""


class ThreadReq(BaseModel):
    thread_id: str


@app.post("/feedback")
def feedback(req: FeedbackReq, request: Request):
    user = _me(request)
    if req.value not in ("up", "down", ""):
        raise HTTPException(status_code=400, detail="value 只能是 up、down 或空")
    rnd = users.get_round(user["id"], req.thread_id)
    if rnd is None:
        raise HTTPException(status_code=404, detail="找不到这轮对话")
    if rnd["status"] != "done":
        raise HTTPException(status_code=409, detail="回答完成后才能评价")
    users.set_feedback(user["id"], req.thread_id, req.value)
    logs.feedback(user, req.thread_id, rnd["task"], req.value)
    return {"ok": True, "feedback": req.value}


@app.post("/export/answer.docx")
def export_answer_docx(req: ThreadReq, request: Request):
    user = _me(request)
    rnd = users.get_round(user["id"], req.thread_id)
    if rnd is None:
        raise HTTPException(status_code=404, detail="找不到这轮对话")
    try:
        data = answer_export.to_docx(rnd["task"], str(rnd.get("answer") or ""))
    except answer_export.ExportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    from urllib.parse import quote
    name = quote(answer_export.file_stem(rnd["task"]) + ".docx")
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f"attachment; filename=answer.docx; filename*=UTF-8''{name}",
                             "Cache-Control": "no-store"})


@app.post("/run")
def run(req: RunReq, request: Request):
    user = _me(request)
    task = (req.task or "").strip()
    if not task:
        raise HTTPException(status_code=400, detail="请输入任务")
    key = _task_key(user, req.folder)
    if req.toolkit:
        try:
            toolkits.get(req.toolkit, user)
        except ToolkitError as e:
            raise HTTPException(status_code=403, detail=str(e))
    thread_id = f"u{user['id']}-{uuid.uuid4().hex}"
    context = users.recent_context(user["id"], key, require_origin=bool(kb.local_only_folders()))
    users.add_round(user["id"], key, thread_id, task)
    payload = {"task": task, "messages": [], "folder": key, "context": context, "user": _state_user(user),
               "stream_id": thread_id, "toolkit": req.toolkit}
    return _run_and_record(payload, thread_id, user, task)


@app.post("/resume")
def resume(req: ResumeReq, request: Request):
    if Command is None:
        raise HTTPException(status_code=500, detail="当前环境不支持 Command(resume=...)")
    user = _me(request)
    _own_thread(user, req.thread_id)
    snapshot = _graph.get_state(thread_config(req.thread_id))
    interrupts = collect_interrupts(snapshot=snapshot)
    if not interrupts:
        raise HTTPException(status_code=409, detail="该线程当前没有等待中的审批")
    values = snapshot.values or {}
    previous_user = values.get("user") or {}
    if previous_user and _state_user(user) != previous_user:
        raise HTTPException(status_code=409, detail="本轮用户权限已变更，请重新发起任务")
    pending = interrupts[0]
    if isinstance(pending, dict) and pending.get("type") == "toolkit_choice" and req.choice not in pending.get("options", []):
        raise HTTPException(status_code=400, detail="请选择本次工具包提供的一个选项")
    if not users.claim_resume(user["id"], req.thread_id, req.approval_id):
        raise HTTPException(status_code=409, detail="这次审批已提交或已更新，请刷新后查看")
    return _run_and_record(Command(resume={"approved": req.approved, "choice": req.choice}), req.thread_id, user,
                           values.get("task", ""))


# ---------------------------------------------------------------- 工具包
class ToolkitDeleteReq(BaseModel):
    id: str
    password: str


class ToolkitSaveReq(BaseModel):
    config: dict
    new: bool = False


class ToolkitDraftReq(BaseModel):
    description: str
    # 参考哪里的样例文件：管理员的任务文件夹，或者自己有权限的知识库文件夹（相对路径）
    folder: str = ""
    kb_path: str = ""


class ConnectorSaveReq(BaseModel):
    config: dict


class ConnectorTestReq(BaseModel):
    id: str
    endpoint: str
    params: dict = {}


def _toolkits_payload(user: dict) -> dict:
    return {"toolkits": toolkits.list_for(user), "can_manage": users.is_admin(user), "can_create": True,
            "connectors": connectors.list_for(user), "ocr": ocr_engine()}


@app.get("/toolkits")
def list_toolkits(request: Request):
    return _toolkits_payload(_me(request))


@app.get("/toolkits/config")
def toolkit_config(id: str, request: Request):
    user = _me(request)
    try:
        return {"config": toolkits.config_for(id, user)}
    except ToolkitError as e:
        _bad(e)


@app.post("/toolkits/validate")
def toolkit_validate(req: ToolkitSaveReq, request: Request):
    user = _me(request)
    try:
        tk = validate_toolkit(req.config)
        tk["created_by"] = tk["created_by"] or user["username"]
        toolkits.check_permissions(user, tk)
    except ToolkitError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "error": "", "summary": toolkits.summary(tk, user)}


@app.post("/toolkits/save")
def toolkit_save(req: ToolkitSaveReq, request: Request):
    user = _me(request)
    try:
        tk = toolkits.save(user, req.config, new=req.new)
    except ToolkitError as e:
        _bad(e)
    return {**_toolkits_payload(user), "saved": tk["id"]}


@app.post("/toolkits/draft")
def toolkit_draft(req: ToolkitDraftReq, request: Request):
    """创建向导：大模型参考样例文件写配置草稿。不保存，返回给页面编辑。"""
    user = _me(request)
    description = (req.description or "").strip()
    if not description:
        raise HTTPException(status_code=400, detail="请先描述想做的流程")
    base, show, source, prefix = "", "", "workspace", ""
    if req.folder:
        base = _task_key(user, req.folder)
        show = os.path.basename(base)
    elif req.kb_path:
        rel = users.normalize_folder(req.kb_path)
        root = users.kb_root()
        real = os.path.realpath(os.path.join(root, rel))
        if not real.startswith(root + os.sep) or not all(
            users.can_read_kb(user, name + "/_") for name in (rel, os.path.relpath(real, root))
        ):
            raise HTTPException(status_code=403, detail="你没有这个知识库文件夹的查阅权限")
        base, show, source, prefix = os.path.join(root, rel), "meKnowledge/" + rel, "kb", rel
    from meagent.agent.llm import _use_mock_llm, build_llm
    from meagent.config import settings
    llm = None
    if not _use_mock_llm() and modelconfig.cloud_enabled():  # 关闭云端模型时用规则生成骨架
        model = build_llm(settings.planner_model, temperature=0.2)
        llm = lambda prompt: (model.invoke(prompt).content or "")  # noqa: E731
    def authorize(path: str) -> str | None:
        try:
            return toolkit_runner.authorized_kb_file(path, user) if source == "kb" else workspace.resolve(path)
        except workspace.WorkspaceError:
            return None

    local_folders = kb.local_only_folders() if source == "kb" else []

    def is_local(path: str, real: str) -> bool:
        return bool(local_folders) and any(kb.is_local_only(os.path.relpath(p, root), local_folders) for p in (path, real))

    with workspace.owner(user["id"]), workspace.scope(base if source == "workspace" else ""):
        try:
            result = wizard.draft(description, user, base, show, source, llm, prefix=prefix,
                                  authorize=authorize, is_local=is_local)
        except Exception as e:  # noqa: BLE001  大模型或网络出错时退回骨架
            logs.logger.warning("toolkit draft failed: %s", type(e).__name__)
            result = wizard.draft(description, user, base, show, source, None, prefix=prefix,
                                  authorize=authorize, is_local=is_local)
    if not users.is_admin(user) and not result["config"].get("scope"):
        result["config"]["scope"] = list(user.get("kb_folders") or [])
    return result


@app.post("/toolkits/delete")
def delete_toolkit(req: ToolkitDeleteReq, request: Request):
    user = _me(request)
    try:
        toolkits.delete(user, req.id, req.password)
    except ToolkitError as e:
        _bad(e)
    return _toolkits_payload(user)


@app.get("/toolkits/exports/{name}")
def toolkit_export(name: str, request: Request):
    user = _me(request)
    try:
        path = toolkit_runner.export_path(user, name)
    except ToolkitError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return FileResponse(path, filename=name,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/connectors")
def list_connectors(request: Request):
    return {"connectors": connectors.list_for(_me(request))}


@app.post("/connectors/save")
def save_connector(req: ConnectorSaveReq, request: Request):
    user = _admin(request)
    try:
        connectors.save(user, req.config)
    except ToolkitError as e:
        _bad(e)
    return _toolkits_payload(user)


@app.post("/connectors/delete")
def delete_connector(req: ToolkitDeleteReq, request: Request):
    user = _admin(request)
    try:
        connectors.delete(user, req.id, req.password)
    except ToolkitError as e:
        _bad(e)
    return _toolkits_payload(user)


@app.post("/connectors/test")
def test_connector(req: ConnectorTestReq, request: Request):
    user = _admin(request)
    try:
        return connectors.test(user, req.id, req.endpoint, req.params)
    except ToolkitError as e:
        _bad(e)


# ---------------------------------------------------------------- 大模型设置（管理员）
class ModelSettingsReq(BaseModel):
    base_url: str
    agent_model: str
    planner_model: str = ""
    api_key: str = ""


@app.get("/settings/model")
def get_model_settings(request: Request):
    _admin(request)
    return modelconfig.current()


@app.post("/settings/model")
def save_model_settings(req: ModelSettingsReq, request: Request):
    user = _admin(request)
    try:
        result = modelconfig.save(req.base_url, req.agent_model, req.planner_model, req.api_key)
    except (modelconfig.ModelConfigError, OSError) as e:
        _bad(e)
    logs.logger.info("模型设置已更新：%s 由 %s", result["base_url"], user["username"])
    return result


@app.post("/settings/model/test")
def test_model_settings(req: ModelSettingsReq, request: Request):
    _admin(request)
    try:
        model = modelconfig.test(req.base_url, req.agent_model, req.planner_model, req.api_key)
    except modelconfig.ModelConfigError as e:
        _bad(e)
    return {"ok": True, "model": model}


class CloudSettingsReq(BaseModel):
    enabled: bool


@app.get("/settings/cloud")
def get_cloud_settings(request: Request):
    """所有登录用户都能看页面顶部开关的状态，只有管理员能改。"""
    _me(request)
    return modelconfig.cloud_status()


@app.post("/settings/cloud")
def save_cloud_settings(req: CloudSettingsReq, request: Request):
    user = _admin(request)
    try:
        result = modelconfig.set_cloud_enabled(req.enabled)
    except (modelconfig.ModelConfigError, OSError) as e:
        _bad(e)
    logs.logger.info("云端模型已%s：由 %s", "开启" if req.enabled else "关闭", user["username"])
    return result


@app.get("/progress")
def progress(request: Request, task_key: str = "", thread_id: str = "", since: float = 0):
    """运行中的一轮对话进行到哪了：每个节点跑完都会存 checkpoint，这里读最新的一份给页面显示进度。"""
    user = _me(request)
    if thread_id:
        current = users.get_round(user["id"], thread_id)
        if current is None:
            raise HTTPException(status_code=404, detail="没有找到这一轮对话")
        if current["status"] != "running":
            return {"running": False}
    else:
        running = [r for r in users.list_rounds(user["id"], task_key, limit=5)
                   if r["status"] == "running" and r["created"] >= since]
        if not running:
            return {"running": False}
        thread_id = running[-1]["thread_id"]
    snapshot = _graph.get_state(thread_config(thread_id))
    values = snapshot.values or {}
    calls = [{k: c.get(k) for k in ("category", "name", "ok", "step", "at")} | {"input": str(c.get("input") or "")[:80]}
             for c in values.get("call_log") or []]
    llm_calls = [{k: c.get(k) for k in ("stage", "model", "ok", "step", "ms", "at")}
                 for c in values.get("llm_calls") or []]
    return {
        "running": True,
        "thread_id": thread_id,
        "node": (list(snapshot.next or []) or ["retrieve_memory"])[0],
        "plan": jsonable(values.get("plan") or []),
        "step_index": values.get("step_index", 0),
        "local": bool(values.get("local_reason")),
        "calls": jsonable(calls),
        "llm_calls": jsonable(llm_calls),
    }


@app.get("/answer_stream")
def answer_stream(request: Request, thread_id: str):
    """SSE：把正在生成的回答实时推给页面。data 为 {"text": 新增文字, "reset": 是否先清空}，结束时发 done 事件。"""
    _own_thread(_me(request), thread_id)

    def events():
        gen, sent, missing = 0, 0, 0
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            snap = streams.wait(thread_id, gen, sent, timeout=15)
            if snap is None:  # 还没开始，或早已结束被清理
                missing += 1
                if missing > 4:
                    break
                yield ": waiting\n\n"
                continue
            missing = 0
            if snap["gen"] != gen:
                gen, sent = snap["gen"], 0
                yield "data: " + json.dumps({"text": snap["text"], "reset": True}, ensure_ascii=False) + "\n\n"
                sent = len(snap["text"])
            elif len(snap["text"]) > sent:
                yield "data: " + json.dumps({"text": snap["text"][sent:], "reset": False}, ensure_ascii=False) + "\n\n"
                sent = len(snap["text"])
            elif not snap["done"]:
                yield ": ping\n\n"
            if snap["done"]:
                yield "event: done\ndata: {}\n\n"
                break

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/state/{thread_id}")
def read_state(thread_id: str, request: Request):
    current = users.get_round(_me(request)["id"], thread_id)
    if current is None:
        raise HTTPException(status_code=404, detail="没有找到这一轮对话")
    snapshot = _graph.get_state(thread_config(thread_id))
    values = snapshot.values or {}
    interrupts = collect_interrupts(snapshot=snapshot)
    return {
        "thread_id": thread_id,
        "next": list(snapshot.next or []),
        "interrupted": bool(interrupts),
        "approval": (current.get("approval") or jsonable(interrupts[0])) if interrupts else None,
        "call_log": jsonable(values.get("call_log") or []),
        "llm_calls": jsonable(values.get("llm_calls") or []),
    }
