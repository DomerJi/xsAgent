"""
backup.py —— data/ 的自动备份与恢复
  - 备份账号库、对话记录、知识库文件清单、授权清单和本机密钥；SQLite 用在线备份接口，服务运行中也能得到一致的快照；
  - Elasticsearch 数据体积大，且可以从 meKnowledge 重新建立，不备份；
  - 服务运行时每小时检查一次，距上次备份超过 24 小时就备份，只保留最近 KEEP 份；
  - 默认放在 data/backups/，可用 BACKUP_DIR 放到外接硬盘或同步盘（硬盘损坏时才有用）。
用法：python -m meagent.backup now | list | restore <文件名>
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time

from meagent import paths

KEEP = int(os.getenv("BACKUP_KEEP", "7"))
INTERVAL = 24 * 3600
SQLITE_FILES = ("users.sqlite", "kb.sqlite", "checkpoints.sqlite")
PLAIN_FILES = ("auth_secret", "es_secret", "workspace_grants.json")
PREFIX = "backup-"
_LOCK = threading.Lock()


def _sources() -> dict[str, str]:
    """备份包里的文件名 → 当前实际位置（环境变量改过位置的也跟着走）。"""
    from meagent.auth import auth_core, users
    from meagent.config import settings
    from meagent.kb import core as kb
    from meagent.tools import workspace
    return {
        "users.sqlite": users._db_path(),
        "kb.sqlite": kb._db_path(),
        "checkpoints.sqlite": os.path.abspath(settings.checkpoint_db),
        "auth_secret": auth_core._secret_file(),
        "es_secret": os.getenv("ES_SECRET_FILE") or paths.data("es_secret"),
        "workspace_grants.json": workspace._grants_file(),
    }


def list_backups() -> list[dict]:
    root = paths.backup_dir()
    if not os.path.isdir(root):
        return []
    items = []
    for name in sorted(os.listdir(root), reverse=True):
        if name.startswith(PREFIX) and name.endswith(".tgz"):
            full = os.path.join(root, name)
            items.append({"name": name, "path": full, "size": os.path.getsize(full), "time": os.path.getmtime(full)})
    return items


def create() -> str:
    with _LOCK:
        root = paths.backup_dir()
        os.makedirs(root, mode=0o700, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = os.path.join(root, f"{PREFIX}{stamp}.tgz")
        with tempfile.TemporaryDirectory(prefix="agent-backup-") as tmp:
            os.chmod(tmp, 0o700)
            for name, src in _sources().items():
                if not os.path.exists(src):
                    continue
                dst = os.path.join(tmp, name)
                if name in SQLITE_FILES:
                    with sqlite3.connect(src, timeout=30) as s, sqlite3.connect(dst) as d:
                        s.backup(d)
                else:
                    shutil.copyfile(src, dst)
            partial = target + ".part"
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f, tarfile.open(fileobj=f, mode="w:gz") as tar:
                for name in sorted(os.listdir(tmp)):
                    tar.add(os.path.join(tmp, name), arcname=name)
            os.replace(partial, target)
        for old in list_backups()[KEEP:]:
            os.remove(old["path"])
        return target


def due() -> bool:
    latest = list_backups()
    return not latest or time.time() - latest[0]["time"] >= INTERVAL


def start_scheduler(log=print) -> threading.Thread:
    def loop():
        while True:
            try:
                if due():
                    log(f"已自动备份运行时数据：{create()}")
            except Exception as e:  # 备份失败不影响服务，下一小时再试
                log(f"自动备份失败：{e}")
            time.sleep(3600)
    t = threading.Thread(target=loop, name="data-backup", daemon=True)
    t.start()
    return t


def restore(name: str) -> list[str]:
    """把备份包解到当前位置；原文件先挪到 data/pre-restore-时间/，以防恢复错了。服务必须已停止。"""
    from meagent import migrate
    if migrate._server_running():
        raise RuntimeError("服务还在运行，请先运行 stop.command 再恢复")
    path = name if os.path.isabs(name) else os.path.join(paths.backup_dir(), name)
    if not os.path.isfile(path):
        raise RuntimeError(f"没有这个备份：{name}")
    sources = _sources()
    keep = paths.data("pre-restore-" + time.strftime("%Y%m%d-%H%M%S"))
    restored = []
    with tarfile.open(path, "r:gz") as tar:
        members = [m for m in tar.getmembers() if m.isfile() and m.name in sources]
        os.makedirs(keep, mode=0o700)
        for m in members:
            dst = sources[m.name]
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(dst + suffix):
                    shutil.move(dst + suffix, os.path.join(keep, os.path.basename(dst) + suffix))
            src = tar.extractfile(m)
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                shutil.copyfileobj(src, f)
            restored.append(m.name)
    return restored


def _cli() -> int:
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "now":
        print(f"已备份：{create()}")
    elif cmd == "list":
        items = list_backups()
        for b in items:
            print(f"{b['name']}  {b['size'] / 1024:.0f} KB  {time.strftime('%Y-%m-%d %H:%M', time.localtime(b['time']))}")
        print(f"共 {len(items)} 份，位置：{paths.backup_dir()}")
    elif cmd == "restore" and len(sys.argv) > 2:
        try:
            names = restore(sys.argv[2])
        except RuntimeError as e:
            print(f"恢复失败：{e}")
            return 1
        print("已恢复：" + "、".join(names) + "。原文件保存在 data/pre-restore-*/")
    else:
        print("用法：python -m meagent.backup now | list | restore <文件名>")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
