"""
workspace.py —— 本地文件与命令的授权范围
作用：
  用户在页面上选择「允许 Agent 访问的文件夹」，这里负责把范围落实成代码规则：
  - 授权清单：每个文件夹是「只读」或「可读写」，保存在 data/workspace_grants.json；
  - 路径检查：先 realpath 再判断是否在授权范围内，挡住 ../ 和软链接逃逸，
    并拒绝 .env、.ssh 等敏感文件；
  - 读文件 / 列目录 / 写文件；
  - 执行命令：工作目录固定在可读写文件夹内，环境变量被清理，有超时和输出上限，
    命令先做静态检查，macOS 上再用 sandbox-exec 限制「只能写授权文件夹」。
边界说明：
  - 静态检查只能挡住常见的危险写法，不是完整的安全边界；
  - 真正的写入限制来自系统沙箱（macOS sandbox-exec）。没有系统沙箱时，
    命令仍然会逐条等你批准，但写入范围只靠静态检查，界面上会标明这一点；
  - 需要更强的隔离（含网络、资源限制）时，请把命令放进 Docker 里执行。
"""
from __future__ import annotations
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from meagent import paths

MODES = ("read", "readwrite", "none")
MODE_LABEL = {"read": "可读", "readwrite": "可写", "none": "禁止读写"}
# 写文件 / 执行命令前是否询问：全部允许、智能询问（只问有风险的操作）、每次询问。
APPROVALS = ("auto", "smart", "always")
APPROVAL_LABEL = {"auto": "全部允许", "smart": "智能询问", "always": "每次询问"}
# 智能询问时可以直接执行的只读命令。
SAFE_COMMANDS = {
    "ls", "pwd", "cat", "head", "tail", "wc", "grep", "rg", "find", "tree", "echo", "which",
    "file", "stat", "du", "diff", "sort", "uniq", "date", "whoami",
}
SAFE_SUBCOMMANDS = {
    "git": {"status", "log", "diff", "show", "branch"},
    "python": {"--version", "-V"}, "python3": {"--version", "-V"},
    "node": {"--version", "-v"}, "npm": {"--version", "-v", "ls", "list"},
    "pip": {"--version", "list", "show", "freeze"}, "pip3": {"--version", "list", "show", "freeze"},
}

MAX_READ_CHARS = 20000
MAX_WRITE_BYTES = 1_000_000
MAX_WRITE_FILES = 40
MAX_WRITE_TOTAL = 2_000_000
MAX_LIST_ENTRIES = 200
MAX_OUTPUT_CHARS = 8000
SHELL_TIMEOUT = 60
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic")
MAX_IMAGE_BYTES = 20_000_000
MAX_IMAGE_TEXT = 4000

# 任何路径里出现这些名字都拒绝读写，避免把密钥交给模型。
SENSITIVE_NAMES = {
    ".env", "config.local.env", ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc",
    ".pypirc", ".git-credentials", ".checkpoints.sqlite", ".workspace_grants.json",
    ".users.sqlite", ".auth_secret", ".kb.sqlite", ".es_secret",
    "checkpoints.sqlite", "workspace_grants.json", "users.sqlite", "auth_secret", "kb.sqlite", "es_secret",
}
SENSITIVE_PREFIXES = ("id_rsa", "id_ed25519", ".env.")

# 不允许被授权的系统目录。
FORBIDDEN_GRANT_PREFIXES = (
    "/System", "/usr", "/bin", "/sbin", "/etc", "/Library", "/Applications",
    "/private/etc", "/private/var/db", "/var/db",
)
# 命令里允许出现的系统路径（用来找可执行文件、读系统库），写入仍由沙箱限制。
SAFE_SYSTEM_PREFIXES = (
    "/usr", "/bin", "/sbin", "/opt/homebrew", "/System", "/Library", "/dev/null", "/dev/stdout",
    "/dev/stderr", "/private/etc/ssl",
)

DANGEROUS_COMMANDS = [
    (r"\bsudo\b|\bsu\s", "不允许提权命令（sudo / su）"),
    (r"\bmkfs\b|\bdd\s+if=|\bdiskutil\b|\bfdisk\b", "不允许磁盘级操作"),
    (r"\|\s*(sh|bash|zsh|python3?|sudo)\b", "不允许把下载或输出内容直接管道交给解释器执行"),
    (r"\b(shutdown|reboot|halt)\b|\bkillall\b|\blaunchctl\b|\bosascript\b", "不允许系统控制命令"),
    (r":\(\)\s*\{", "不允许 fork 炸弹"),
    (r"\brm\s+(-[a-zA-Z]+\s+)*(/|~|\$HOME|\*)\s*($|[;&|])", "不允许删除根目录、主目录或通配全部"),
    (r"\bchmod\s+-R\b|\bchown\s+-R\b", "不允许递归修改权限或属主"),
]


class WorkspaceError(Exception):
    """范围或安全检查没有通过。消息会原样展示给用户和模型。"""


# agent 项目目录（代码、密钥、用户库、知识库、对话记录）：任何人都不能把它或其中的文件夹当作任务文件夹。
AGENT_DIR = paths.PROJECT_ROOT
AGENT_DIR_MSG = "agent 项目目录（含代码、密钥、用户数据和知识库）及其数据、备份目录不允许作为任务文件夹访问"

# 任务文件夹属于哪个用户：None 表示不区分（命令行和测试），否则只看这个用户的。
_OWNER: ContextVar[int | None] = ContextVar("workspace_owner", default=None)


@contextmanager
def owner(user_id: int | None):
    token = _OWNER.set(user_id)
    try:
        yield
    finally:
        _OWNER.reset(token)


# ---------------------------------------------------------------- 授权清单
def _grants_file() -> str:
    return os.getenv("WORKSPACE_GRANTS_FILE") or paths.data("workspace_grants.json")


def _all_grants() -> list[dict]:
    try:
        with open(_grants_file(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    grants = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get("mode") in MODES and isinstance(item.get("path"), str):
            approval = item.get("approval") if item.get("approval") in APPROVALS else "always"
            grants.append({"path": item["path"], "mode": item["mode"], "approval": approval,
                           "owner": item.get("owner"), "toolkit": str(item.get("toolkit") or "")})
    return grants


def _mine(grant: dict) -> bool:
    who = _OWNER.get()
    return who is None or grant.get("owner") == who


def list_grants() -> list[dict]:
    """当前用户的任务文件夹（页面左侧的任务列表）。agent 目录里的旧授权会被忽略。"""
    return [
        {k: g[k] for k in ("path", "mode", "approval")} | ({"toolkit": g["toolkit"]} if g.get("toolkit") else {})
        for g in _all_grants()
        if _mine(g) and os.path.isdir(g["path"]) and not _protected(os.path.realpath(g["path"]))
    ]


_SCOPE: ContextVar[str | None] = ContextVar("workspace_scope", default=None)


@contextmanager
def scope(folder: str | None):
    """限定本次运行只能用哪个文件夹。None 表示不限定（全部授权都可用），空字符串表示不用任何文件夹。"""
    token = _SCOPE.set(folder)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def active_grants() -> list[dict]:
    """当前运行可用的授权：每个任务只能看到自己的文件夹。"""
    folder = _SCOPE.get()
    grants = [g for g in list_grants() if g["mode"] != "none"]
    if folder is None:
        return grants
    if not folder:
        return []
    real = os.path.realpath(os.path.expanduser(folder))
    return [g for g in grants if g["path"] == real]


def _save(grants: list[dict]) -> None:
    path = _grants_file()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(grants, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def add_grant(path: str, mode: str, approval: str = "always") -> list[dict]:
    if mode not in MODES:
        raise WorkspaceError("权限只能是 read（可读）、readwrite（可写）或 none（禁止读写）")
    if approval not in APPROVALS:
        raise WorkspaceError("审批方式只能是 auto（全部允许）、smart（智能询问）或 always（每次询问）")
    text = (path or "").strip()
    if not text:
        raise WorkspaceError("请先填写或选择一个文件夹")
    real = os.path.realpath(os.path.expanduser(text))
    if not os.path.isdir(real):
        raise WorkspaceError(f"不是已存在的文件夹：{real}")
    if '"' in real or "\\" in real:
        raise WorkspaceError("文件夹路径里不能包含引号或反斜杠")
    home = os.path.realpath(os.path.expanduser("~"))
    if real == home or home.startswith(real.rstrip(os.sep) + os.sep) or real == os.sep:
        raise WorkspaceError("范围太大：不能授权根目录或整个主目录，请选择具体的项目文件夹")
    typed = os.path.abspath(os.path.expanduser(text))
    if real.startswith(FORBIDDEN_GRANT_PREFIXES) or typed.startswith(FORBIDDEN_GRANT_PREFIXES):
        raise WorkspaceError(f"不能授权系统目录：{real}")
    if _protected(real):
        raise WorkspaceError(AGENT_DIR_MSG)
    grants = _all_grants()
    for g in grants:
        if g["path"] == real and _mine(g):  # 已存在：原地更新，任务顺序不变
            g.update(mode=mode, approval=approval)
            break
    else:
        grants.append({"path": real, "mode": mode, "approval": approval, "owner": _OWNER.get()})
    _save(grants)
    return list_grants()


def update_grant(path: str, mode: str | None = None, approval: str | None = None,
                 toolkit: str | None = None) -> list[dict]:
    """toolkit：绑定到这个任务文件夹的默认工具包 id，空字符串表示解除绑定。"""
    if mode is not None and mode not in MODES:
        raise WorkspaceError("权限只能是 read（可读）、readwrite（可写）或 none（禁止读写）")
    if approval is not None and approval not in APPROVALS:
        raise WorkspaceError("审批方式只能是 auto（全部允许）、smart（智能询问）或 always（每次询问）")
    real = os.path.realpath(os.path.expanduser((path or "").strip()))
    grants = _all_grants()
    target = next((g for g in grants if g["path"] in (real, path) and _mine(g)), None)
    if target is None:
        raise WorkspaceError(f"没有这个任务文件夹：{real}")
    if mode is not None:
        target["mode"] = mode
    if approval is not None:
        target["approval"] = approval
    if toolkit is not None:
        target["toolkit"] = toolkit.strip()
    _save(grants)
    return list_grants()


def remove_grant(path: str) -> list[dict]:
    real = os.path.realpath(os.path.expanduser((path or "").strip()))
    grants = [g for g in _all_grants() if not (g["path"] in (real, path) and _mine(g))]
    _save(grants)
    return list_grants()


def claim_unowned(user_id: int) -> None:
    """登录功能上线前添加的任务文件夹没有主人，交给第一个超级管理员。"""
    grants = _all_grants()
    if any(g.get("owner") is None for g in grants):
        for g in grants:
            if g.get("owner") is None:
                g["owner"] = user_id
        _save(grants)


def describe() -> str:
    grants = active_grants()
    if not grants:
        return "（用户没有授权任何文件夹）"
    return "；".join(f"{g['path']}（{MODE_LABEL[g['mode']]}）" for g in grants) + "。相对路径以第一个文件夹为起点。"


def default_root(write: bool = False) -> str:
    for g in active_grants():
        if not write or g["mode"] == "readwrite":
            return g["path"]
    raise WorkspaceError("没有授权可读写的文件夹，请先在页面的“授权文件夹”里添加" if write else "没有授权任何文件夹")


# ---------------------------------------------------------------- 路径检查
def _is_sensitive(real: str) -> bool:
    for part in real.split(os.sep):
        if part in SENSITIVE_NAMES or part.startswith(SENSITIVE_PREFIXES):
            return True
    return False


def _inside(real: str, root: str) -> bool:
    return real == root or real.startswith(root.rstrip(os.sep) + os.sep)


def _protected(real: str) -> bool:
    return any(_inside(real, d) for d in paths.protected_dirs())


def confined_path(path: str, root: str) -> str:
    """校验某个任务内的真实路径（由调用方先检查任务授权）。"""
    real = os.path.realpath(path)
    if _protected(real):
        raise WorkspaceError(AGENT_DIR_MSG)
    if not _inside(real, root):
        raise WorkspaceError("路径不在任务文件夹内")
    if _is_sensitive(path) or _is_sensitive(real):
        raise WorkspaceError("这是敏感文件，不允许访问")
    return real


def resolve(path: str, write: bool = False) -> str:
    """把路径解析成授权范围内的真实路径，不在范围内就抛 WorkspaceError。"""
    grants = [g for g in active_grants() if not write or g["mode"] == "readwrite"]
    if not grants:
        default_root(write)  # 抛出对应的提示
    text = os.path.expanduser(str(path or "").strip() or ".")
    if not os.path.isabs(text):
        text = os.path.join(grants[0]["path"], text)
    real = os.path.realpath(text)
    if _protected(real):
        raise WorkspaceError(AGENT_DIR_MSG)
    if not any(_inside(real, g["path"]) for g in grants):
        scope = "可读写" if write else "已授权"
        roots = "、".join(g["path"] for g in grants)
        raise WorkspaceError(f"路径不在{scope}范围内：{real}。{scope}文件夹：{roots}")
    if _is_sensitive(text) or _is_sensitive(real):
        raise WorkspaceError(f"这是敏感文件，不允许访问：{os.path.basename(real)}")
    return real


def list_directory(path: str) -> str:
    real = resolve(path or ".")
    if not os.path.isdir(real):
        raise WorkspaceError(f"不是文件夹：{real}")
    lines, total = [], 0
    for name in sorted(os.listdir(real)):
        if name in SENSITIVE_NAMES or name.startswith(SENSITIVE_PREFIXES):
            continue
        if os.path.realpath(os.path.join(real, name)) in paths.protected_dirs():
            continue
        total += 1
        if total > MAX_LIST_ENTRIES:
            continue
        full = os.path.join(real, name)
        lines.append(name + "/" if os.path.isdir(full) else f"{name} ({os.path.getsize(full)} B)")
    if total > MAX_LIST_ENTRIES:
        lines.append(f"…（共 {total} 项，只显示前 {MAX_LIST_ENTRIES} 项）")
    return f"{real}\n" + ("\n".join(lines) if lines else "（空文件夹）")


def read_text(path: str) -> str:
    real = resolve(path)
    if not os.path.isfile(real):
        raise WorkspaceError(f"文件不存在或不是文件：{real}")
    size = os.path.getsize(real)
    with open(real, "rb") as f:
        raw = f.read(MAX_READ_CHARS * 4 + 1)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = raw[: MAX_READ_CHARS * 4].decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise WorkspaceError(f"看起来不是文本文件，无法读取：{real}")
    if len(text) > MAX_READ_CHARS or size > len(raw):
        text = text[:MAX_READ_CHARS] + f"\n…（内容已截断，文件共 {size} 字节）"
    return text


def read_document(path: str) -> str:
    """读取授权目录里的 Word、PDF 或 Excel 的有限预览，不修改原件。"""
    from meagent.customtool.docs import document_text
    from meagent.customtool.readers import ReadError

    real = resolve(path)
    if not os.path.isfile(real):
        raise WorkspaceError(f"文件不存在或不是文件：{real}")
    ext = os.path.splitext(real)[1].lower()
    if ext not in (".pdf", ".docx", ".xlsx", ".xlsm"):
        raise WorkspaceError("文档预览支持 PDF、DOCX、XLSX、XLSM；纯文本请用 read_file")
    if os.path.getsize(real) > MAX_IMAGE_BYTES:
        raise WorkspaceError("文档预览支持最大 20 MB 的文件")
    try:
        if ext == ".pdf":
            text, how = document_text(real)
        else:
            from zipfile import ZipFile
            with ZipFile(real) as archive:
                if sum(member.file_size for member in archive.infolist()) > 100_000_000:
                    raise WorkspaceError("文档解压后过大，无法预览")
            if ext == ".docx":
                text, how = document_text(real)
            else:
                from openpyxl import load_workbook
                book = load_workbook(real, read_only=True, data_only=True)
                try:
                    parts = []
                    for sheet in book.worksheets[:5]:
                        parts.append(f"工作表：{sheet.title}")
                        for row in sheet.iter_rows(max_row=100, max_col=30, values_only=True):
                            if any(value is not None for value in row):
                                parts.append("\t".join(str(v)[:500] if v is not None else "" for v in row).rstrip("\t"))
                    text, how = "\n".join(parts), "表格预览（最多 5 个表，每表前 100 行、30 列）"
                finally:
                    book.close()
    except ReadError as e:
        raise WorkspaceError(str(e)) from e
    except WorkspaceError:
        raise
    except Exception as e:
        raise WorkspaceError(f"无法读取文档：{type(e).__name__}") from e
    if not text.strip():
        return "文档没有可提取的内容"
    clipped = "\n…（仅显示预览）" if len(text) >= MAX_READ_CHARS or ext == ".pdf" else ""
    return f"文档 {os.path.basename(real)}（{how}）\n{text[:MAX_READ_CHARS]}{clipped}"


def _exif(im) -> list[str]:
    """只取拍摄时间和设备；GPS 只说有没有，不输出坐标。"""
    try:
        exif = im.getexif()
    except Exception:
        return []
    if not exif:
        return []
    out = []
    when = exif.get_ifd(0x8769).get(36867) or exif.get(306)
    if when:
        out.append(f"拍摄时间 {str(when).strip()}")
    device = " ".join(str(exif.get(t) or "").strip() for t in (271, 272)).strip()
    if device:
        out.append(f"设备 {device}")
    if exif.get_ifd(0x8825):
        out.append("含 GPS 位置信息（未读取）")
    return out


def read_image(path: str) -> str:
    """看一张图片：格式、尺寸、拍摄信息，识别图里的文字；配置了视觉模型时再描述画面。"""
    from meagent.customtool import docs
    from meagent.customtool.readers import ReadError
    real = resolve(path)
    if not os.path.isfile(real):
        raise WorkspaceError(f"文件不存在或不是文件：{real}")
    ext = os.path.splitext(real)[1].lower()
    if ext not in IMAGE_EXT:
        raise WorkspaceError(f"不是支持的图片格式：{os.path.basename(real)}（支持 {'、'.join(IMAGE_EXT)}）")
    size = os.path.getsize(real)
    if size > MAX_IMAGE_BYTES:
        raise WorkspaceError(f"图片太大（{size // 1_000_000} MB），最多 {MAX_IMAGE_BYTES // 1_000_000} MB")
    try:
        from PIL import Image
        with Image.open(real) as im:
            fmt, frames = im.format or ext[1:].upper(), getattr(im, "n_frames", 1)
            dims = "{}×{}".format(*im.size)
            meta = _exif(im)
    except Exception as e:
        if ext != ".heic":  # Pillow 默认打不开 HEIC，但 macOS 文字识别可以
            raise WorkspaceError(f"无法打开图片：{os.path.basename(real)}（{type(e).__name__}）")
        fmt, frames, dims, meta = "HEIC", 1, "尺寸未知", []
    if frames > 1:
        meta.append(f"动图 {frames} 帧（只识别第一帧）")
    notes, text, desc = [], "", ""
    try:
        text = docs.ocr_image(real).strip()
    except ReadError as e:
        notes.append(f"文字识别：{e}")
    if os.getenv("VISION_MODEL"):
        try:
            desc = docs.describe_image(real).strip()
        except ReadError as e:
            notes.append(f"画面描述：{e}")
    head = f"图片 {os.path.basename(real)}（{fmt}，{dims}，{size // 1024} KB，识别 {len(text)} 字）"
    lines = [head, f"路径：{real}"] + meta
    if desc:
        lines.append(f"画面描述：{desc}")
    if text:
        if len(text) > MAX_IMAGE_TEXT:
            text = text[:MAX_IMAGE_TEXT] + f"\n…（文字已截断，共 {len(text)} 字）"
        lines += ["图中文字：", text]
    elif not notes:
        lines.append("图中没有识别到文字。")
    if not os.getenv("VISION_MODEL"):
        lines.append("（没有配置视觉模型 VISION_MODEL，只能识别文字，看不到画面内容。）")
    return "\n".join(lines + notes)


def write_text(path: str, content: str) -> str:
    real = resolve(path, write=True)
    data = str(content or "").encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise WorkspaceError(f"内容过大（{len(data)} 字节），上限 {MAX_WRITE_BYTES} 字节")
    if os.path.isdir(real):
        raise WorkspaceError(f"目标是文件夹，不能写入：{real}")
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real, "wb") as f:
        f.write(data)
    return f"已写入 {real}（{len(data)} 字节）"


def check_files(files: list[dict]) -> list[dict]:
    """写入前检查每个文件，全部合法才返回 [{path, exists, bytes}]，有一个不合法就抛 WorkspaceError。"""
    if not files:
        raise WorkspaceError("没有要写入的文件")
    if len(files) > MAX_WRITE_FILES:
        raise WorkspaceError(f"一次最多写入 {MAX_WRITE_FILES} 个文件，这次有 {len(files)} 个")
    checked, seen, total = [], set(), 0
    for item in files:
        real = resolve(item.get("path", ""), write=True)
        if os.path.isdir(real):
            raise WorkspaceError(f"目标是文件夹，不能写入：{real}")
        if real in seen:
            raise WorkspaceError(f"同一个文件出现了两次：{real}")
        size = len(str(item.get("content", "")).encode("utf-8"))
        if size > MAX_WRITE_BYTES:
            raise WorkspaceError(f"{real} 内容过大（{size} 字节），上限 {MAX_WRITE_BYTES} 字节")
        total += size
        seen.add(real)
        checked.append({"path": real, "exists": os.path.exists(real), "bytes": size})
    if total > MAX_WRITE_TOTAL:
        raise WorkspaceError(f"内容总量过大（{total} 字节），上限 {MAX_WRITE_TOTAL} 字节")
    return checked


def write_files(files: list[dict]) -> str:
    check_files(files)
    return "\n".join(write_text(item.get("path", ""), item.get("content", "")) for item in files)


# ---------------------------------------------------------------- 命令执行
_SANDBOX_OK: bool | None = None


def _sandbox_available() -> bool:
    global _SANDBOX_OK
    if _SANDBOX_OK is None:
        _SANDBOX_OK = False
        if sys.platform == "darwin" and shutil.which("sandbox-exec"):
            try:
                probe = subprocess.run(
                    ["sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
                    capture_output=True, timeout=10,
                )
                _SANDBOX_OK = probe.returncode == 0
            except Exception:
                _SANDBOX_OK = False
    return _SANDBOX_OK


def confinement_mode() -> str:
    if _sandbox_available():
        return "系统级限制：命令只能读取任务与系统运行文件，只能在可写任务和私有临时目录写入"
    return "本机没有可用的系统沙箱，已禁用命令执行"


def shell_available() -> bool:
    return _sandbox_available()


def _agent_home() -> str:
    """命令专用的私有目录：HOME 和 TMPDIR 都放在这里，系统其余临时目录不开放写入。"""
    path = os.path.join(os.path.realpath(tempfile.gettempdir()), "agent-home")
    os.makedirs(os.path.join(path, "tmp"), exist_ok=True)
    return path


def _profile(write_roots: list[str], read_only: list[str] | None = None) -> str:
    home = os.path.realpath(os.path.expanduser("~"))
    allow = [_agent_home()] + write_roots
    deny_read = [os.path.join(home, d) for d in (".ssh", ".aws", ".gnupg")] + paths.protected_dirs()
    q = lambda p: '"' + p.replace("\\", "\\\\").replace('"', '\\"') + '"'
    # 规则按顺序生效、后面的优先：即使授权文件夹包含 agent 目录，agent 目录也不能读写。
    parts = ["(version 1)", "(allow default)", "(deny file-read-data)"]
    read_roots = [*allow, "/usr", "/bin", "/sbin", "/System", "/Library/Apple", "/opt/homebrew",
                  "/Library/Developer/CommandLineTools", "/private/etc/ssl", "/dev/fd", *(read_only or [])]
    parts.extend([
        "(allow file-read-data " + " ".join(f"(subpath {q(p)})" for p in read_roots) + ")",
        '(allow file-read-data (literal "/dev/null") (literal "/dev/zero") (literal "/dev/random")'
        ' (literal "/dev/urandom") (literal "/dev/tty") (literal "/private/etc/localtime")'
        ' (literal "/private/etc/apache2/mime.types") (literal "/private/etc/mime.types"))',
        "(deny file-write*)",
        "(allow file-write* " + " ".join(f"(subpath {q(p)})" for p in allow) + ")",
        '(allow file-write* (literal "/dev/null") (literal "/dev/tty") (literal "/dev/zero") (subpath "/dev/fd"))',
        "(deny file-read* file-read-data " + " ".join(f"(subpath {q(p)})" for p in deny_read) + ")",
        "(deny file-write* " + " ".join(f"(subpath {q(p)})" for p in paths.protected_dirs()) + ")",
    ])
    # skill 脚本需要读 agent 目录里的脚本本身和 Python 环境，只开放这几处的读取
    if read_only:
        parts.append("(allow file-read* file-read-data " + " ".join(f"(subpath {q(p)})" for p in read_only) + ")")
    return "".join(parts)


def validate_command(command: str) -> None:
    text = (command or "").strip()
    if not text:
        raise WorkspaceError("命令为空")
    if len(text) > 2000:
        raise WorkspaceError("命令过长（上限 2000 字符）")
    if "\n" in text:
        raise WorkspaceError("一次只能执行一条命令，请不要包含换行；多条命令请用 && 连接")
    for pattern, reason in DANGEROUS_COMMANDS:
        if re.search(pattern, text):
            raise WorkspaceError(reason)
    roots = [g["path"] for g in active_grants() if g["mode"] == "readwrite"]
    if not roots:
        default_root(write=True)
    cwd = roots[0]
    for match in re.finditer(r"""(?:^|[\s=<>"'(])((?:/|~|\$HOME)[^\s"';|&<>)]*)""", text):
        _check_command_path(match.group(1))
    try:
        tokens = shlex.split(text)
    except ValueError:
        raise WorkspaceError("命令里的引号没有配对")
    for token in tokens:
        for part in token.split("="):
            if part.startswith(("/", "~", "$HOME")):
                _check_command_path(part)
    for match in re.finditer(r"""(?:^|[\s=<>"'(])((?:\.\./|\.\.$)[^\s"';|&<>)]*)""", text):
        real = os.path.realpath(os.path.join(cwd, match.group(1)))
        if _protected(real) or not any(_inside(real, g["path"]) for g in active_grants()):
            raise WorkspaceError(f"命令里的相对路径会跳出授权文件夹：{match.group(1)}")
    if re.search(r"\bcd\s*($|[;&|])", text):
        raise WorkspaceError("不允许 cd 回到主目录")


def _check_command_path(raw: str) -> None:
    """命令里出现的绝对路径必须在授权范围内（或是只读的系统路径），且不能是 agent 目录。"""
    real = os.path.realpath(os.path.expanduser(raw.replace("$HOME", "~")))
    if _protected(real):
        raise WorkspaceError(AGENT_DIR_MSG)
    if any(_inside(real, g["path"]) for g in active_grants()):
        return
    if raw.startswith("/") and raw.startswith(SAFE_SYSTEM_PREFIXES):
        return
    raise WorkspaceError(f"命令里的路径不在授权范围内：{raw}")


def _clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    half = MAX_OUTPUT_CHARS // 2
    return text[:half] + f"\n…（输出过长，已省略 {len(text) - MAX_OUTPUT_CHARS} 字符）…\n" + text[-half:]


def _run_confined(tool: str, argv: list[str], stdin: bytes | None = None,
                  read_only: list[str] | None = None) -> str:
    """在第一个可写授权文件夹里运行程序：只能写授权文件夹，有超时，输出过长会截断。"""
    write_roots = [g["path"] for g in active_grants() if g["mode"] == "readwrite"]
    if not write_roots:
        default_root(write=True)
    cwd = write_roots[0]
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TERM") if k in os.environ}
    env["HOME"] = _agent_home()
    env["TMPDIR"] = os.path.join(env["HOME"], "tmp")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if _sandbox_available():
        argv = ["sandbox-exec", "-p", _profile(write_roots, read_only)] + argv
    elif tool == "run_shell":
        raise WorkspaceError(confinement_mode())
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    )
    try:
        out, _ = proc.communicate(input=stdin, timeout=SHELL_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            proc.kill()
        out, _ = proc.communicate()
        return f"[{tool} 错误] 超过 {SHELL_TIMEOUT} 秒，已终止。已有输出：\n" + _clip(out.decode("utf-8", "replace"))
    text = _clip(out.decode("utf-8", "replace")).rstrip()
    if proc.returncode != 0:
        return f"[{tool} 错误] 退出码 {proc.returncode}\n{text}"
    return f"退出码 0（工作目录 {cwd}）\n{text}" if text else f"退出码 0（工作目录 {cwd}），没有输出"


def run_command(command: str) -> str:
    validate_command(command)
    return _run_confined("run_shell", ["/bin/sh", "-c", command])


def _skill_script(args: dict) -> str:
    from meagent.tools import skills
    try:
        path = skills.script_path(args.get("skill", ""), args.get("script", ""))
    except skills.SkillError as e:
        raise WorkspaceError(str(e))
    if not _sandbox_available():
        office = os.path.join(paths.SKILLS_DIR, "office-docs", "scripts")
        allowed = {os.path.join(office, name) for name in ("make_docx.py", "make_pptx.py", "make_xlsx.py")}
        if os.path.realpath(path) not in allowed:
            raise WorkspaceError("本机没有可用的系统沙箱，只能运行内置 Office 生成脚本")
        root = default_root(write=True)
        if any(_inside(directory, root) for directory in paths.protected_dirs()):
            raise WorkspaceError("任务文件夹包含受保护目录，请为 Office 脚本选择更小的任务文件夹")
    return path


def run_skill_script(args: dict) -> str:
    """运行 skill 自带的 Python 脚本：参数以 JSON 从标准输入传入，工作目录是可写的授权文件夹。"""
    path = _skill_script(args)
    payload = json.dumps(args.get("input") or {}, ensure_ascii=False).encode("utf-8")
    read_only = list(dict.fromkeys([os.path.dirname(os.path.dirname(path)), os.path.realpath(sys.prefix),
                                   os.path.realpath(sys.base_prefix)]))
    return _run_confined("run_skill_script", [sys.executable, path], stdin=payload, read_only=read_only)


# ---------------------------------------------------------------- 是否需要询问
def approval_policy() -> str:
    """当前任务的审批方式。没有绑定唯一的任务文件夹时一律每次询问。"""
    folder = _SCOPE.get()
    if not folder:
        return "always"
    real = os.path.realpath(os.path.expanduser(folder))
    grant = next((g for g in list_grants() if g["path"] == real), None)
    return grant["approval"] if grant else "always"


def _command_is_read_only(command: str) -> bool:
    if re.search(r"[<>`]|\$\(", command):  # 重定向、命令替换都可能写文件或执行别的命令
        return False
    for part in re.split(r"&&|\|\||;|\|", command):
        words = part.strip().split()
        if not words:
            continue
        name = os.path.basename(words[0])
        if name == "find" and any(w in ("-delete", "-exec", "-execdir", "-ok") for w in words):
            return False
        if name in SAFE_COMMANDS:
            continue
        if name in SAFE_SUBCOMMANDS and len(words) > 1 and words[1] in SAFE_SUBCOMMANDS[name]:
            continue
        return False
    return True


def needs_approval(tool: str, args: dict, extra: dict) -> tuple[bool, str]:
    """按任务的审批方式判断这次操作要不要先问用户，返回 (是否询问, 原因)。"""
    policy = approval_policy()
    if policy == "always":
        return True, "这个任务设置为每次询问"
    if policy == "auto":
        return False, "这个任务设置为全部允许"
    if tool == "run_shell":
        if _command_is_read_only(args.get("command", "")):
            return False, "智能询问：只读命令，直接执行"
        return True, "智能询问：命令可能修改文件、安装软件或运行程序"
    if tool == "write_file":
        if extra.get("exists"):
            return True, "智能询问：会覆盖已有文件"
        return False, "智能询问：只新建文件，不覆盖已有内容"
    if tool == "run_skill_script":
        return True, "智能询问：skill 脚本会运行程序并写入文件"
    return True, "智能询问：这类操作默认需要确认"


# ---------------------------------------------------------------- 审批前的预检
def prepare(tool: str, args: dict) -> dict:
    """审批前检查请求是否合法，返回审批卡片要展示的补充信息。不合法则抛 WorkspaceError。"""
    if tool == "write_file":
        checked = check_files(args.get("files") or [])
        overwrite = [c["path"] for c in checked if c["exists"]]
        return {
            "path": checked[0]["path"] if len(checked) == 1 else f"{len(checked)} 个文件",
            "exists": bool(overwrite),
            "bytes": sum(c["bytes"] for c in checked),
            "files": checked,
        }
    if tool == "run_shell":
        if not shell_available():
            raise WorkspaceError(confinement_mode())
        validate_command(args.get("command", ""))
        return {"cwd": default_root(write=True), "confinement": confinement_mode()}
    if tool == "run_skill_script":
        path = _skill_script(args)
        mode = confinement_mode() if shell_available() else "内置 Office 脚本使用相对路径限制"
        return {"cwd": default_root(write=True), "confinement": mode,
                "script": os.path.relpath(path, os.path.dirname(os.path.dirname(os.path.dirname(path))))}
    return {}


def open_folder(path: str) -> str:
    """在本机文件管理器里打开一个已授权的任务文件夹（只接受授权清单里的路径）。"""
    real = os.path.realpath(os.path.expanduser(str(path or "")))
    if real not in {g["path"] for g in list_grants()}:
        raise WorkspaceError("只能打开已授权的任务文件夹")
    if not os.path.isdir(real):
        raise WorkspaceError(f"文件夹不存在：{real}")
    opener = {"darwin": ["open"], "win32": ["explorer"]}.get(sys.platform, ["xdg-open"])
    try:
        subprocess.Popen(opener + [real], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        raise WorkspaceError(f"无法打开文件夹：{e}")
    return real


_PICK_WINDOWS = (
    "[Console]::OutputEncoding = [Text.Encoding]::UTF8; Add-Type -AssemblyName System.Windows.Forms; "
    "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost = $true}; "
    "$d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description = '选择允许 Agent 访问的文件夹'; "
    "if ($d.ShowDialog($owner) -eq 'OK') { $d.SelectedPath } else { exit 1 }"
)


def pick_folder() -> str:
    """在本机弹出系统的选择文件夹对话框（macOS、Windows）。"""
    if sys.platform == "darwin":
        argv = ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择允许 Agent 访问的文件夹")']
    elif sys.platform == "win32":
        argv = ["powershell", "-NoProfile", "-STA", "-Command", _PICK_WINDOWS]
    else:
        raise WorkspaceError("当前系统不支持弹出选择对话框，请直接填写文件夹路径")
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    except Exception as e:
        raise WorkspaceError(f"无法打开选择对话框：{e}")
    if done.returncode != 0:
        raise WorkspaceError("没有选择文件夹（已取消，或当前环境无法弹出对话框）。可以直接填写路径")
    picked = done.stdout.strip()
    if sys.platform == "win32":
        return picked.rstrip("\\") if len(picked) > 3 else picked
    return picked.rstrip("/") or "/"


def args_of(tool: str, tool_input: Any) -> dict:
    """把模型给出的 tool_input 规范成工具参数。"""
    data = tool_input
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    if tool == "run_shell":
        if isinstance(data, dict):
            return {"command": str(data.get("command", "")).strip()}
        return {"command": str(tool_input or "").strip()}
    if tool == "write_file":
        return {"files": _files_of(data, tool_input)}
    if tool == "run_skill_script":
        data = data if isinstance(data, dict) else {}
        payload = data.get("input")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {"text": payload}
        return {"skill": str(data.get("skill") or "").strip(), "script": str(data.get("script") or "").strip(),
                "input": payload if isinstance(payload, dict) else {}}
    return {}


def _files_of(data: Any, raw: Any) -> list[dict]:
    """write_file 接受单个 {path, content}、{files: [...]} 或直接一个列表，统一成文件列表。"""
    if isinstance(data, dict) and isinstance(data.get("files"), list):
        data = data["files"]
    if isinstance(data, list):
        return [{"path": str(f.get("path") or f.get("filename") or ""), "content": str(f.get("content", ""))}
                for f in data if isinstance(f, dict)]
    if isinstance(data, dict) and (data.get("path") or data.get("filename")):
        return [{"path": str(data.get("path") or data.get("filename")), "content": str(data.get("content", ""))}]
    text = str(raw or "")
    if "\n" in text:
        first, rest = text.split("\n", 1)
        return [{"path": first.strip(), "content": rest}]
    return [{"path": text.strip(), "content": ""}]
