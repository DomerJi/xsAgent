"""
kb/core.py —— 本地知识库（meKnowledge 文件夹）
作用：
  - 解析 meKnowledge 里的文档（Word、PDF、Excel、PPT、Markdown、代码等），切成片段；
  - 片段用 BGE-M3 算向量（vendor/models 里的 GGUF 模型由内置 llama.cpp 计算；没有时改用 Ollama），
    连同原文写进 Elasticsearch；
  - 检索时关键词（BM25）和向量两路结果用 RRF 合并，并按用户的文件夹权限过滤。
三种操作（只有管理员能做，网页按钮或 kb_update.command / kb_rebuild.command）：
  - 首次建立：还没有索引时，增量更新会自动按首次建立处理；
  - 增量更新：只处理新增、修改、删除的文件；
  - 重新建立：建新索引，全部完成后再切换过去，失败时旧索引照常可用。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager

import httpx

try:
    import fcntl
except ImportError:
    fcntl = None
    import msvcrt

from meagent import paths
from meagent.auth import users

ES_URL = os.getenv("ES_URL", "http://127.0.0.1:9200").rstrip("/")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")
EMBED_GGUF = os.getenv("EMBED_GGUF") or os.path.join(paths.MODELS_DIR, "bge-m3-Q8_0.gguf")
ALIAS = os.getenv("KB_INDEX", "me_knowledge")
_EXT = ".bat" if os.name == "nt" else ".command"  # 提示里的双击脚本名
# Elasticsearch / Ollama 都在本机；系统代理（VPN）会把 127.0.0.1 的请求也转走并返回 502
LOCAL_TRUST_ENV = os.getenv("KB_USE_PROXY") == "1"

CHUNK_CHARS = 700
CHUNK_OVERLAP = 80
EMBED_BATCH = 16
EMBED_MAX_CHARS = 2000
MAX_FILE_BYTES = 80 * 1024 * 1024
MAX_SHEET_ROWS = 5000

TEXT_EXT = {".md", ".markdown", ".txt", ".rst", ".csv", ".tsv", ".log", ".text"}
CODE_EXT = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".c", ".h", ".cc",
    ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".kt", ".kts", ".scala", ".sh", ".bash", ".zsh",
    ".sql", ".html", ".htm", ".css", ".scss", ".less", ".vue", ".svelte", ".json", ".yaml", ".yml",
    ".toml", ".xml", ".ini", ".cfg", ".conf", ".lua", ".r", ".m", ".dart", ".pl", ".ps1", ".bat",
    ".gradle", ".properties", ".proto", ".graphql", ".ipynb",
}
DOC_EXT = {".docx", ".pdf", ".xlsx", ".xlsm", ".pptx"}
OLD_OFFICE = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic"}
MEDIA_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".mp3", ".m4a", ".wav"}


class KBError(Exception):
    """知识库操作失败，消息会原样展示给页面。"""


# ---------------------------------------------------------------- 文件清单（SQLite）
def _db_path() -> str:
    return os.getenv("KB_DB") or paths.data("kb.sqlite")


@contextmanager
def _db():
    con = sqlite3.connect(_db_path(), timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            mtime REAL NOT NULL,
            sha256 TEXT NOT NULL DEFAULT '',
            chunks INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            message TEXT NOT NULL DEFAULT '',
            updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        yield con
        con.commit()
    finally:
        con.close()


def _meta(key: str, value: str | None = None) -> str | None:
    with _db() as con:
        if value is not None:
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))
            return value
        row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def _manifest() -> dict[str, sqlite3.Row]:
    with _db() as con:
        return {r["path"]: r for r in con.execute("SELECT * FROM files")}


def _save_file(con, path: str, size: int, mtime: float, sha: str, chunks: int, status: str, message: str = ""):
    con.execute(
        "INSERT OR REPLACE INTO files(path, size, mtime, sha256, chunks, status, message, updated) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (path, size, mtime, sha, chunks, status, message[:300], time.time()),
    )


# ---------------------------------------------------------------- 扫描与解析
def _skip_name(name: str) -> bool:
    return name.startswith(".") or name.startswith("~$") or name == "__pycache__"


def scan() -> dict[str, tuple[int, float]]:
    """meKnowledge 里所有文件：{相对路径: (大小, 修改时间)}。根目录的 README.md 是使用说明，不入库。"""
    root = users.kb_root()
    out = {}
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not _skip_name(d) and not os.path.islink(os.path.join(base, d)))
        for name in sorted(files):
            full = os.path.join(base, name)
            if _skip_name(name) or os.path.islink(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if rel.lower() == "readme.md":
                continue
            st = os.stat(full)
            out[rel] = (st.st_size, round(st.st_mtime, 3))
    return out


def _folders_of(rel: str) -> list[str]:
    """a/b/c.md -> ["a", "a/b"]，用于按文件夹权限过滤；根目录的文件只有全部权限的人能看到。"""
    parts = rel.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _read_text(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _parse_ipynb(path: str) -> list[tuple[str, str]]:
    nb = json.loads(_read_text(path))
    out = []
    for i, cell in enumerate(nb.get("cells") or [], 1):
        src = "".join(cell.get("source") or [])
        if src.strip():
            out.append((f"单元格 {i}", src))
    return out


def _parse_docx(path: str) -> list[tuple[str, str]]:
    import docx
    doc = docx.Document(path)
    lines = [p.text for p in doc.paragraphs if p.text.strip()]
    for t, table in enumerate(doc.tables, 1):
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                lines.append(" | ".join(cells))
    return [("", "\n".join(lines))]


def _parse_pdf(path: str) -> list[tuple[str, str]]:
    import pymupdf
    out = []
    with pymupdf.open(path) as doc:
        for i, page in enumerate(doc, 1):
            text = page.get_text()
            if text.strip():
                out.append((f"第 {i} 页", text))
    return out


def _parse_xlsx(path: str) -> list[tuple[str, str]]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = []
    try:
        for ws in wb.worksheets:
            header: list[str] = []
            lines = []
            for n, row in enumerate(ws.iter_rows(values_only=True)):
                if n >= MAX_SHEET_ROWS:
                    lines.append(f"（超过 {MAX_SHEET_ROWS} 行，后面的行没有入库）")
                    break
                cells = ["" if v is None else str(v).strip() for v in row]
                if not any(cells):
                    continue
                if not header:
                    header = cells
                    lines.append(" | ".join(cells))
                    continue
                pairs = [f"{header[i] if i < len(header) and header[i] else f'列{i + 1}'}：{v}"
                         for i, v in enumerate(cells) if v]
                lines.append("；".join(pairs))
            if lines:
                out.append((f"工作表 {ws.title}", "\n".join(lines)))
    finally:
        wb.close()
    return out


def _parse_pptx(path: str) -> list[tuple[str, str]]:
    from pptx import Presentation
    out = []
    for i, slide in enumerate(Presentation(path).slides, 1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                texts.append(shape.text_frame.text)
            if getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    texts.append(" | ".join(c.text for c in row.cells))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text
            if notes.strip():
                texts.append("备注：" + notes)
        text = "\n".join(t for t in texts if t.strip())
        if text:
            out.append((f"第 {i} 页幻灯片", text))
    return out


def parse(path: str) -> list[tuple[str, str]]:
    """返回 [(位置, 文本)]。不支持的格式抛 KBError，消息说明原因。"""
    ext = os.path.splitext(path)[1].lower()
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise KBError(f"文件超过 {MAX_FILE_BYTES // 1024 // 1024} MB，没有入库")
    if ext in OLD_OFFICE:
        raise KBError(f"旧版 Office 格式，请另存为 {OLD_OFFICE[ext]} 后再更新")
    if ext in IMAGE_EXT:
        raise KBError("图片文字识别（OCR）还没有接入，暂不入库")
    if ext in MEDIA_EXT:
        raise KBError("音视频转文字还没有接入，暂不入库")
    if ext == ".ipynb":
        return _parse_ipynb(path)
    if ext in TEXT_EXT or ext in CODE_EXT:
        return [("", _read_text(path))]
    if ext == ".docx":
        return _parse_docx(path)
    if ext == ".pdf":
        return _parse_pdf(path)
    if ext in (".xlsx", ".xlsm"):
        return _parse_xlsx(path)
    if ext == ".pptx":
        return _parse_pptx(path)
    raise KBError(f"不支持的文件类型 {ext or '（无扩展名）'}")


def chunk(text: str) -> list[str]:
    """按段落合并到约 CHUNK_CHARS 字；单段过长时硬切，相邻片段重叠 CHUNK_OVERLAP 字。"""
    text = text.replace("\r\n", "\n").replace("\x00", "")
    paras = [p.strip() for p in text.split("\n") if p.strip()]
    out, buf = [], ""
    for p in paras:
        while len(p) > CHUNK_CHARS:
            if buf:
                out.append(buf)
                buf = ""
            out.append(p[:CHUNK_CHARS])
            p = p[CHUNK_CHARS - CHUNK_OVERLAP:]
        if len(buf) + len(p) + 1 > CHUNK_CHARS and buf:
            out.append(buf)
            buf = buf[-CHUNK_OVERLAP:] + "\n" + p
        else:
            buf = (buf + "\n" + p) if buf else p
    if buf.strip():
        out.append(buf)
    return out


# ---------------------------------------------------------------- BGE-M3 向量（内置 llama.cpp 或 Ollama）
_LOCAL = None
_LOCAL_LOCK = threading.Lock()


def embed_backend() -> str:
    """local：用 vendor/models 里的 GGUF 模型在本进程计算；ollama：调用 Ollama 服务。"""
    choice = os.getenv("EMBED_BACKEND", "auto")
    if choice in ("local", "ollama"):
        return choice
    return "local" if os.path.exists(EMBED_GGUF) else "ollama"


def _local_model():
    global _LOCAL
    if _LOCAL is None:
        if not os.path.exists(EMBED_GGUF):
            raise KBError(f"没有找到向量模型文件 {os.path.relpath(EMBED_GGUF, paths.PROJECT_ROOT)}，请运行 kb_setup{_EXT}")
        try:
            from llama_cpp import Llama
        except ImportError as e:
            raise KBError(f"没有安装 llama-cpp-python，请运行 kb_setup{_EXT}") from e
        _LOCAL = Llama(model_path=EMBED_GGUF, embedding=True, n_ctx=4096, n_batch=4096, n_ubatch=4096,
                       n_threads=max(1, (os.cpu_count() or 2) - 1), verbose=False)
    return _LOCAL


def embed(texts: list[str]) -> list[list[float]]:
    if embed_backend() == "local":
        out = []
        with _LOCAL_LOCK:
            try:
                model = _local_model()
                for text in texts:
                    out.append(model.embed(text[:EMBED_MAX_CHARS]))
            except OSError as e:
                from meagent.agent.local_llm import cpu_hint
                raise KBError(cpu_hint(e) or f"向量模型运行失败：{e}") from e
        return out
    vectors = []
    for i in range(0, len(texts), EMBED_BATCH):
        batch = [t[:EMBED_MAX_CHARS] for t in texts[i:i + EMBED_BATCH]]
        try:
            r = httpx.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": batch},
                           timeout=600, trust_env=LOCAL_TRUST_ENV)
        except httpx.HTTPError as e:
            raise KBError(f"连不上 Ollama（{OLLAMA_URL}），请先运行 start{_EXT} 或打开 Ollama：{e}") from e
        if r.status_code == 404:
            raise KBError(f"Ollama 里没有 {EMBED_MODEL} 模型，请运行：ollama pull {EMBED_MODEL}")
        if r.status_code != 200:
            raise KBError(f"Ollama 计算向量失败：{r.status_code} {r.text[:200]}")
        vectors.extend(r.json()["embeddings"])
    return vectors


# ---------------------------------------------------------------- Elasticsearch
def _es_password() -> str:
    if os.getenv("ES_PASSWORD"):
        return os.environ["ES_PASSWORD"]
    path = os.getenv("ES_SECRET_FILE") or paths.data("es_secret")
    try:
        return open(path, encoding="utf-8").read().strip()
    except OSError:
        return ""


def _es(method: str, path: str, body=None, *, ndjson: str | None = None, ok=(200, 201), timeout=120):
    password = _es_password()
    auth = ("elastic", password) if password else None
    headers = {"Content-Type": "application/x-ndjson"} if ndjson is not None else None
    try:
        r = httpx.request(method, ES_URL + path, json=body if ndjson is None else None,
                          content=ndjson, headers=headers, auth=auth, timeout=timeout, trust_env=LOCAL_TRUST_ENV)
    except httpx.HTTPError as e:
        raise KBError(f"连不上 Elasticsearch（{ES_URL}），请先运行 start{_EXT}：{e}") from e
    if r.status_code == 401:
        raise KBError("Elasticsearch 密码不对：data/es_secret 和 Elasticsearch 里保存的不一致。"
                      f"请运行 start{_EXT}，启动时会自动按 data/es_secret 重设密码")
    if r.status_code not in ok:
        raise KBError(f"Elasticsearch 返回 {r.status_code}：{r.text[:300]}")
    return r.json() if r.content else {}


def _index_body(dims: int) -> dict:
    return {
        "settings": {"number_of_shards": 1, "number_of_replicas": 0},
        "mappings": {
            "properties": {
                "path": {"type": "keyword"},
                "folders": {"type": "keyword"},
                "ext": {"type": "keyword"},
                "location": {"type": "keyword"},
                "chunk": {"type": "integer"},
                "title": {"type": "text", "analyzer": "cjk"},
                "content": {"type": "text", "analyzer": "cjk"},
                "vector": {"type": "dense_vector", "dims": dims, "index": True, "similarity": "cosine"},
            }
        },
    }


def _alias_indices() -> list[str]:
    data = _es("GET", f"/_alias/{ALIAS}", ok=(200, 404))
    return [k for k in data if k not in ("error", "status")]


def _bulk(index: str, rel: str, pieces: list[tuple[str, str]], vectors: list[list[float]]) -> None:
    lines = []
    doc_key = hashlib.sha1(rel.encode()).hexdigest()[:16]
    title = os.path.basename(rel)
    for i, ((location, text), vec) in enumerate(zip(pieces, vectors)):
        lines.append(json.dumps({"index": {"_index": index, "_id": f"{doc_key}-{i}"}}))
        lines.append(json.dumps({
            "path": rel, "folders": _folders_of(rel), "ext": os.path.splitext(rel)[1].lower(),
            "location": location, "chunk": i, "title": title, "content": text, "vector": vec,
        }, ensure_ascii=False))
    for start in range(0, len(lines), 400):
        res = _es("POST", "/_bulk", ndjson="\n".join(lines[start:start + 400]) + "\n")
        if res.get("errors"):
            first = next((it for it in res.get("items", []) if it.get("index", {}).get("error")), {})
            raise KBError(f"写入 Elasticsearch 失败：{json.dumps(first, ensure_ascii=False)[:300]}")


def _delete_path(index: str, rel: str) -> None:
    _es("POST", f"/{index}/_delete_by_query?refresh=false&conflicts=proceed",
        {"query": {"term": {"path": rel}}})


def services() -> dict:
    """Elasticsearch 和向量模型是否可用，给页面展示。"""
    out = {"es": {"ok": False, "message": ""}, "embed": {"ok": False, "message": ""}}
    try:
        health = _es("GET", "/_cluster/health", timeout=5)
        out["es"] = {"ok": True, "message": f"运行中（{health.get('status')}）"}
    except KBError as e:
        out["es"]["message"] = str(e)
    if embed_backend() == "local":
        import importlib.util
        if not os.path.exists(EMBED_GGUF):
            out["embed"]["message"] = f"没有向量模型文件，请运行 kb_setup{_EXT}"
        elif importlib.util.find_spec("llama_cpp") is None:
            out["embed"]["message"] = f"没有安装 llama-cpp-python，请运行 kb_setup{_EXT}"
        else:
            out["embed"] = {"ok": True, "message": f"内置 BGE-M3（{os.path.basename(EMBED_GGUF)}）"}
        return out
    try:
        r = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=5, trust_env=LOCAL_TRUST_ENV)
        names = [m.get("name", "") for m in r.json().get("models", [])]
        if any(EMBED_MODEL in (n, n.split(":")[0], n.removesuffix(":latest")) for n in names):
            out["embed"] = {"ok": True, "message": f"Ollama 运行中，已有 {EMBED_MODEL}"}
        else:
            out["embed"]["message"] = f"Ollama 已运行，但还没有 {EMBED_MODEL}：请运行 ollama pull {EMBED_MODEL}"
    except Exception as e:
        out["embed"]["message"] = f"连不上 Ollama（{OLLAMA_URL}）：{e}"
    return out


# ---------------------------------------------------------------- 建库、更新
_JOB_LOCK = threading.Lock()
_JOB: dict = {"state": "idle"}


def job() -> dict:
    return dict(_JOB)


@contextmanager
def _file_lock():
    """网页和 kb_update.command 可能同时触发，用文件锁保证同一时间只有一个任务。"""
    path = _db_path() + ".lock"
    f = open(path, "w")
    try:
        try:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except (BlockingIOError, PermissionError, OSError):
            raise KBError("已有知识库任务在运行（可能是网页或脚本触发的），请等它完成")
        yield
    finally:
        f.close()


def pending() -> dict:
    """和上次入库时相比：新增、修改、删除的文件。只比较大小和修改时间，不读文件内容。"""
    files = scan()
    known = _manifest()
    added = [p for p in files if p not in known]
    changed = [p for p, (size, mtime) in files.items()
               if p in known and (known[p]["size"] != size or abs(known[p]["mtime"] - mtime) > 0.001)]
    removed = [p for p in known if p not in files]
    return {"added": added, "changed": changed, "removed": removed,
            "total": len(added) + len(changed) + len(removed), "built": bool(_meta("built_at"))}


def _index_file(index: str, rel: str, progress) -> tuple[int, str, str]:
    """解析、切片、算向量、写入。返回 (片段数, 状态, 说明)。"""
    full = os.path.join(users.kb_root(), rel)
    try:
        sections = parse(full)
    except KBError as e:
        return 0, "skipped", str(e)
    except Exception as e:
        return 0, "error", f"解析失败：{e}"
    pieces = [(loc, piece) for loc, text in sections for piece in chunk(text)]
    if not pieces:
        return 0, "skipped", "没有可提取的文字"
    progress(current=f"{rel}（{len(pieces)} 段，计算向量）")
    vectors = embed([f"{os.path.basename(rel)} {loc}\n{text}" for loc, text in pieces])
    _bulk(index, rel, pieces, vectors)
    return len(pieces), "ok", ""


def run(kind: str, progress=None) -> dict:
    """kind = update（增量，没有索引时自动首次建立）或 rebuild（全部重建）。同步执行，返回结果统计。"""
    if kind not in ("update", "rebuild"):
        raise KBError("未知的知识库操作")
    progress = progress or (lambda **kw: None)
    with _file_lock():
        progress(current="检查 Elasticsearch 和向量模型")
        _es("GET", "/_cluster/health", timeout=10)
        dims = len(embed(["知识库"])[0])
        existing = _alias_indices()
        if kind == "update" and existing:
            stats = _incremental(existing[0], progress)
        else:
            stats = _rebuild(dims, existing, progress, first=not existing)
        progress(current="校准相关度阈值")
        stats["calibration"] = _calibrate_quietly()
        progress(current="")
        return stats


def _calibrate_quietly() -> dict:
    from meagent.kb import calibrate
    try:
        return calibrate.calibrate()
    except Exception as e:
        return {"ok": False, "reason": f"{type(e).__name__}: {e}"}


def _rebuild(dims: int, old: list[str], progress, first: bool) -> dict:
    files = scan()
    index = f"{ALIAS}_{int(time.time() * 1000)}"
    _es("PUT", f"/{index}", _index_body(dims))
    stats = {"kind": "首次建立" if first else "重新建立", "indexed": 0, "skipped": 0, "errors": 0,
             "removed": 0, "chunks": 0, "files": len(files)}
    rows = []
    try:
        for n, (rel, (size, mtime)) in enumerate(files.items(), 1):
            progress(done=n - 1, total=len(files), current=rel)
            sha = _sha256(os.path.join(users.kb_root(), rel))
            chunks, status, message = _index_file(index, rel, progress)
            rows.append((rel, size, mtime, sha, chunks, status, message))
            stats["chunks"] += chunks
            stats[{"ok": "indexed", "skipped": "skipped", "error": "errors"}[status]] += 1
        _es("POST", f"/{index}/_refresh")
        actions = [{"remove": {"index": i, "alias": ALIAS}} for i in old] + [{"add": {"index": index, "alias": ALIAS}}]
        _es("POST", "/_aliases", {"actions": actions})
    except Exception:
        _es("DELETE", f"/{index}", ok=(200, 404))
        raise
    for i in old:
        _es("DELETE", f"/{i}", ok=(200, 404))
    with _db() as con:
        con.execute("DELETE FROM files")
        for row in rows:
            _save_file(con, *row)
    _meta("built_at", str(time.time()))
    progress(done=len(files), total=len(files), current="")
    return stats


def _incremental(index: str, progress) -> dict:
    diff = pending()
    known = _manifest()
    files = scan()
    todo = diff["added"] + diff["changed"]
    stats = {"kind": "增量更新", "indexed": 0, "skipped": 0, "errors": 0, "removed": 0, "chunks": 0,
             "unchanged": 0, "files": len(files)}
    total = len(todo) + len(diff["removed"])
    step = 0
    for rel in diff["removed"]:
        progress(done=step, total=total, current=f"删除 {rel}")
        _delete_path(index, rel)
        with _db() as con:
            con.execute("DELETE FROM files WHERE path = ?", (rel,))
        stats["removed"] += 1
        step += 1
    for rel in todo:
        progress(done=step, total=total, current=rel)
        size, mtime = files[rel]
        sha = _sha256(os.path.join(users.kb_root(), rel))
        old = known.get(rel)
        if old is not None and old["sha256"] == sha:
            # 只是修改时间变了，内容没变
            with _db() as con:
                _save_file(con, rel, size, mtime, sha, old["chunks"], old["status"], old["message"])
            stats["unchanged"] += 1
        else:
            _delete_path(index, rel)
            chunks, status, message = _index_file(index, rel, progress)
            with _db() as con:
                _save_file(con, rel, size, mtime, sha, chunks, status, message)
            stats["chunks"] += chunks
            stats[{"ok": "indexed", "skipped": "skipped", "error": "errors"}[status]] += 1
        step += 1
    _es("POST", f"/{index}/_refresh")
    _meta("updated_at", str(time.time()))
    progress(done=total, total=total, current="")
    return stats


def start(kind: str, actor: dict) -> dict:
    """网页按钮：在后台线程里执行，进度通过 job() 查看。"""
    if not users.is_admin(actor):
        raise KBError("只有管理员可以更新知识库")
    with _JOB_LOCK:
        if _JOB.get("state") == "running":
            raise KBError("知识库正在更新，请等它完成")
        _JOB.clear()
        _JOB.update(state="running", kind=kind, by=actor["username"], started=time.time(),
                    done=0, total=0, current="准备中", result=None, error="")

    def progress(**kw):
        _JOB.update({k: v for k, v in kw.items() if v is not None})

    def work():
        try:
            _JOB["result"] = run(kind, progress)
            _JOB["state"] = "done"
        except KBError as e:
            _JOB.update(state="failed", error=str(e))
        except Exception as e:
            _JOB.update(state="failed", error=f"{type(e).__name__}: {e}")
        _JOB["finished"] = time.time()

    threading.Thread(target=work, daemon=True, name="kb-job").start()
    return job()


# ---------------------------------------------------------------- 仅本地处理的文件夹
def local_only_folders() -> list[str]:
    """管理员标记的文件夹：命中这些文件夹的片段不发给云端模型，由本地模型回答。"" 表示全部。"""
    try:
        return json.loads(_meta("local_only") or "[]")
    except ValueError:
        return []


def set_local_only(actor: dict, folders) -> list[str]:
    if not users.is_admin(actor):
        raise KBError("只有管理员可以设置仅本地处理的文件夹")
    try:
        cleaned = users.normalize_folders(list(folders or []))
    except users.UserError as e:
        raise KBError(str(e)) from e
    _meta("local_only", json.dumps(cleaned, ensure_ascii=False))
    return cleaned


def is_local_only(rel_path: str, folders: list[str] | None = None) -> bool:
    folders = local_only_folders() if folders is None else folders
    rel = str(rel_path or "").strip("/")
    return any(f == "" or rel == f or rel.startswith(f + "/") for f in folders)


# ---------------------------------------------------------------- 统计与检索
def readable_count(user: dict | None) -> int:
    """当前用户能检索到的已入库文件数，用来决定是否提供 knowledge_search。"""
    if not user:
        return 0
    with _db() as con:
        paths = [r["path"] for r in con.execute("SELECT path FROM files WHERE status = 'ok'")]
    return sum(1 for p in paths if users.can_read_kb(user, p))


def status(user: dict) -> dict:
    with _db() as con:
        rows = list(con.execute("SELECT path, chunks, status, message FROM files ORDER BY path"))
    visible = [r for r in rows if users.can_read_kb(user, r["path"])]
    out = {
        "files": sum(1 for r in visible if r["status"] == "ok"),
        "chunks": sum(r["chunks"] for r in visible if r["status"] == "ok"),
        "folders": user.get("kb_labels") or [],
        "built_at": float(_meta("built_at") or 0) or None,
        "updated_at": float(_meta("updated_at") or 0) or None,
        "can_manage": users.is_admin(user),
    }
    if users.is_admin(user):
        out["pending"] = pending()
        out["skipped"] = [{"path": r["path"], "status": r["status"], "message": r["message"]}
                          for r in rows if r["status"] != "ok"]
        out["services"] = services()
        out["job"] = job()
        from meagent.agent import local_llm
        out["local_only"] = local_only_folders()
        out["folder_tree"] = users.kb_tree()
        out["local_llm"] = {"ok": local_llm.available(), "model": local_llm.model_name()}
        from meagent.kb import calibrate
        low, strong = thresholds()
        out["relevance"] = {"min": low, "strong": strong, "calibration": calibrate.saved(),
                            "manual": bool(os.getenv("KB_MIN_RELEVANCE") or os.getenv("KB_STRONG_RELEVANCE"))}
    return out


def _permission_filter(user: dict) -> list[dict] | None:
    """None 表示全部可读；空列表表示没有任何权限。"""
    folders = [""] if user.get("role") == "root" else list(user.get("kb_folders") or [])
    if "" in folders:
        return None
    return [{"terms": {"folders": folders}}] if folders else []


def search(user: dict | None, query: str, k: int = 5) -> list[dict]:
    """关键词 + 向量两路检索，RRF 合并。只返回该用户有权限的文件夹里的片段。"""
    if not user:
        raise KBError("请先登录")
    flt = _permission_filter(user)
    if flt == []:
        raise KBError("你还没有任何知识库文件夹的权限，请联系管理员")
    flt = flt or []
    size = k * 3
    source = ["path", "location", "content", "chunk"]
    keyword = _es("POST", f"/{ALIAS}/_search", {
        "size": size, "_source": source,
        "query": {"bool": {"must": {"multi_match": {"query": query, "fields": ["title^2", "content"]}},
                           "filter": flt}},
    }, ok=(200, 404))
    vector_hits, note = [], ""
    try:
        vec = embed([query])[0]
        knn = {"field": "vector", "query_vector": vec, "k": size, "num_candidates": max(100, size * 5)}
        if flt:
            knn["filter"] = flt
        vector_hits = _es("POST", f"/{ALIAS}/_search", {"size": size, "_source": source, "knn": knn},
                          ok=(200, 404)).get("hits", {}).get("hits", [])
    except KBError as e:
        note = str(e)
    scores: dict[str, float] = {}
    docs: dict[str, dict] = {}
    similarity = {hit["_id"]: hit["_score"] for hit in vector_hits}
    for hits in (keyword.get("hits", {}).get("hits", []), vector_hits):
        for rank, hit in enumerate(hits):
            scores[hit["_id"]] = scores.get(hit["_id"], 0.0) + 1.0 / (60 + rank + 1)
            docs[hit["_id"]] = hit["_source"]
    ranked = sorted(scores, key=scores.get, reverse=True)
    out = []
    for doc_id in ranked:
        src = docs[doc_id]
        if not users.can_read_kb(user, src["path"]):
            continue
        out.append({"path": src["path"], "location": src.get("location", ""), "text": src["content"],
                    "score": round(scores[doc_id], 4), "note": note,
                    # 向量模型不可用时无法判断相关度，按刚好够格处理（会交给模型，但不触发本地兜底）
                    "relevance": _relevance(query, src["content"],
                                            thresholds()[0] if note else similarity.get(doc_id, 0.0))})
        if len(out) >= k:
            break
    return out


# 相关度：向量检索的余弦得分（ES 换算成 (1+cos)/2）。BGE-M3 实测相关的问题在 0.78 以上，
# 无关的问题也有 0.69～0.77（关键词得分对中文单字匹配太宽松，不能用来判断相关）。
# 阈值优先级：环境变量 > 按当前知识库自动校准的结果（kb/calibrate.py）> 下面的默认值。
DEFAULT_MIN_RELEVANCE, DEFAULT_STRONG_RELEVANCE = 0.75, 0.775


def thresholds() -> tuple[float, float]:
    """返回（够格的最低相关度，强相关的最低相关度）。"""
    env_low, env_strong = os.getenv("KB_MIN_RELEVANCE"), os.getenv("KB_STRONG_RELEVANCE")
    if env_low or env_strong:
        low = float(env_low or DEFAULT_MIN_RELEVANCE)
        return low, max(low, float(env_strong or round(low + 0.025, 4)))
    try:
        cal = json.loads(_meta("calibration") or "{}") or {}
    except (ValueError, sqlite3.Error):
        cal = {}
    if cal.get("min") and cal.get("strong"):
        return float(cal["min"]), float(cal["strong"])
    return DEFAULT_MIN_RELEVANCE, DEFAULT_STRONG_RELEVANCE


def strong_relevance() -> float:
    return thresholds()[1]
_FILLER = re.compile(r"[\s，。！？、；：,.!?;:“”\"'（）()]+|介绍一?下|是什么|怎么样|有哪些|请问|帮我|一下")


def _relevance(query: str, text: str, similarity: float) -> float:
    core = _FILLER.sub("", query or "")
    # 原文里一字不差地出现了问题中连续 4 个以上的字，视为强相关
    if len(core) >= 4 and any(core[i:i + 4] in text for i in range(len(core) - 3)):
        similarity = max(similarity, strong_relevance())
    return round(similarity, 4)


def relevant(hits: list[dict]) -> tuple[list[dict], bool]:
    """去掉与问题无关的片段，返回（相关片段，是否有强相关片段）。"""
    low, strong = thresholds()
    kept = [h for h in hits if h.get("relevance", 1.0) >= low]
    return kept, any(h.get("relevance", 1.0) >= strong for h in kept)


def cloud_safe(hits: list[dict]) -> tuple[list[dict], int]:
    """去掉来自仅本地处理文件夹的片段（这些不能发给云端模型），返回（剩下的片段，去掉的条数）。"""
    folders = local_only_folders()
    kept = [h for h in hits if not is_local_only(h["path"], folders)]
    return kept, len(hits) - len(kept)


def format_hits(hits: list[dict]) -> str:
    if not hits:
        return "知识库里没有找到相关内容。"
    parts = []
    for i, h in enumerate(hits, 1):
        where = f"meKnowledge/{h['path']}" + (f"，{h['location']}" if h["location"] else "")
        parts.append(f"[{i}] 来源：{where}\n{h['text'][:600]}")
    if hits[0].get("note"):
        parts.append(f"（向量检索不可用，只用了关键词检索：{hits[0]['note']}）")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- 命令行（kb_update.command / kb_rebuild.command）
def _cli() -> int:
    import getpass
    import sys
    kind = (sys.argv[1] if len(sys.argv) > 1 else "update").strip()
    if kind not in ("update", "rebuild", "status", "calibrate"):
        print("用法：python -m meagent.kb update|rebuild|status|calibrate")
        return 2
    print("知识库操作需要管理员账号。")
    name = input("用户名：").strip()
    password = getpass.getpass("密码：")
    try:
        user, token = users.login(name, password)
    except users.UserError as e:
        print(f"登录失败：{e}")
        return 1
    users.logout(token)
    if not users.is_admin(user):
        print("只有管理员可以更新知识库。")
        return 1
    if kind == "status":
        print(json.dumps(status(user), ensure_ascii=False, indent=2, default=str))
        return 0
    if kind == "calibrate":
        print(json.dumps(_calibrate_quietly(), ensure_ascii=False, indent=2))
        return 0
    if kind == "rebuild" and input("重新建立会重新解析全部文件，确定吗？(y/N) ").strip().lower() != "y":
        return 0

    def progress(done=None, total=None, current=None):
        if total:
            print(f"\r[{done}/{total}] {current or ''}"[:120].ljust(120), end="", flush=True)
        elif current:
            print(current)

    try:
        result = run(kind, progress)
    except KBError as e:
        print(f"\n失败：{e}")
        return 1
    print(f"\n完成：{json.dumps(result, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
