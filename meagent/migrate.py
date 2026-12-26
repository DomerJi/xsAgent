"""
migrate.py —— 把旧版本放在项目根目录的运行时数据搬进 data/。
start.sh 和知识库脚本启动前会自动运行：python -m meagent.migrate
  - 服务或 Elasticsearch 还在运行时不搬（运行中的进程还开着这些文件），提示先运行 stop.command；
  - data/ 里已经有同名文件时不覆盖，保留两份并提示；
  - 已经搬过或没有旧文件时什么都不做。
"""
from __future__ import annotations

import os
import shutil
import subprocess

from meagent import paths

_SQLITE = ("", "-wal", "-shm", "-journal")
GROUPS = [
    [(".users.sqlite" + s, "users.sqlite" + s) for s in _SQLITE],
    [(".kb.sqlite" + s, "kb.sqlite" + s) for s in _SQLITE + (".lock",)],
    [(".checkpoints.sqlite" + s, "checkpoints.sqlite" + s) for s in _SQLITE],
    [(".auth_secret", "auth_secret")],
    [(".es_secret", "es_secret")],
    [(".workspace_grants.json", "workspace_grants.json")],
]
ES_GROUP = [(".es-data", "es-data"), (".es.pid", "es.pid"), ("logs", "logs")]


def _run(argv: list[str]) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _server_running() -> bool:
    for line in _run(["ps", "-axo", "pid=,command="]).splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if "uvicorn" not in cmd or "api:app" not in cmd or not pid.isdigit():
            continue
        cwd = [l[1:] for l in _run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"]).splitlines() if l.startswith("n")]
        if cwd and os.path.realpath(cwd[0]) == paths.PROJECT_ROOT:
            return True
    return False


def _es_running() -> bool:
    if os.name == "nt":  # Windows 上 os.kill(pid, 0) 会直接结束进程；旧版本的 .es.pid 只会出现在 macOS
        return False
    try:
        with open(os.path.join(paths.PROJECT_ROOT, ".es.pid")) as f:
            os.kill(int(f.read().strip()), 0)
        return True
    except (OSError, ValueError):
        return False


def _move(group: list[tuple[str, str]], data_dir: str) -> str | None:
    pairs = [(os.path.join(paths.PROJECT_ROOT, old), os.path.join(data_dir, new)) for old, new in group]
    pairs = [(src, dst) for src, dst in pairs if os.path.lexists(src)]
    if not pairs:
        return None
    clash = [dst for _, dst in pairs if os.path.lexists(dst)]
    if clash:
        return f"跳过：data/ 里已有 {os.path.basename(clash[0])}，旧文件 {os.path.basename(pairs[0][0])} 保留在原处"
    for src, dst in pairs:
        shutil.move(src, dst)
    return "已搬入 data/：" + "、".join(os.path.basename(src) for src, _ in pairs)


def migrate() -> list[str]:
    root = paths.PROJECT_ROOT
    if not any(os.path.lexists(os.path.join(root, old)) for g in GROUPS + [ES_GROUP] for old, _ in g):
        return []
    if _server_running():
        return ["服务还在运行，旧数据暂不搬到 data/。请先运行 stop.command，再重新启动。"]
    data_dir = paths.data_dir()
    notes = [n for g in GROUPS if (n := _move(g, data_dir))]
    if _es_running():
        notes.append("Elasticsearch 还在运行，它的数据暂不搬。请先运行 stop.command，再重新启动。")
    else:
        notes += [n for pair in ES_GROUP if (n := _move([pair], data_dir))]
    return notes


if __name__ == "__main__":
    for note in migrate():
        print(note)
