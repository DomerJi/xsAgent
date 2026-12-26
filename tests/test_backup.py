"""
test_backup.py —— 自动备份、恢复、运行日志与费用估算的固定测试题
数据目录在临时文件夹里，不碰真实数据。
运行：python tests/test_backup.py
"""
import _setup  # noqa: F401

import json
import os
import sqlite3
import tarfile
import time

from meagent import backup, logs, migrate, paths
from meagent.agent.llm import estimate_cost
from meagent.tools import workspace

DATA = paths.data_dir()


def _db(name: str, value: str) -> str:
    path = os.path.join(DATA, name)
    with sqlite3.connect(path) as con:
        con.execute("create table if not exists t (v text)")
        con.execute("delete from t")
        con.execute("insert into t values (?)", (value,))
    return path


def _value(path: str) -> str:
    with sqlite3.connect(path) as con:
        return con.execute("select v from t").fetchone()[0]


def test_backup_and_keep_limit():
    _db("users.sqlite", "v1")
    with open(paths.data("auth_secret"), "w") as f:
        f.write("pepper")
    first = backup.create()
    assert oct(os.stat(first).st_mode & 0o777) == "0o600"
    with tarfile.open(first) as tar:
        assert {"users.sqlite", "auth_secret"} <= set(tar.getnames())
    assert not backup.due()
    for i in range(backup.KEEP + 2):
        os.utime(backup.list_backups()[0]["path"], (time.time() - 10 - i, time.time() - 10 - i))
        time.sleep(1.01)
        backup.create()
    assert len(backup.list_backups()) == backup.KEEP


def test_restore_keeps_previous_copy():
    users_db = _db("users.sqlite", "before")
    name = os.path.basename(backup.create())
    _db("users.sqlite", "after")
    migrate._server_running = lambda: False
    assert "users.sqlite" in backup.restore(name)
    assert _value(users_db) == "before"
    kept = [d for d in os.listdir(DATA) if d.startswith("pre-restore-")]
    assert kept and _value(os.path.join(DATA, kept[-1], "users.sqlite")) == "after"


def test_data_and_backup_dirs_protected():
    for d in (paths.data_dir(), paths.backup_dir()):
        assert any(workspace._inside(os.path.realpath(d), p) for p in paths.protected_dirs())
        try:
            workspace.add_grant(d, "read")
            raise AssertionError("数据目录不应能被授权")
        except workspace.WorkspaceError as e:
            assert "不允许" in str(e)
    profile = workspace._profile([])
    assert os.path.realpath(paths.data_dir()) in profile


def test_cost_and_log_line():
    assert estimate_cost("x", 1_000_000, 1_000_000) == 10.0
    os.environ["LLM_PRICES"] = "deepseek-v4-pro=4/16"
    assert estimate_cost("deepseek-v4-pro", 500_000, 0) == 2.0
    logs.setup()
    packed = {"call_log": [{"ok": True}, {"ok": False}],
              "llm_calls": [{"stage": "plan", "tokens_in": 100, "tokens_out": 20, "cost": 0.0004, "ok": True},
                            {"stage": "local_answer", "ok": True}]}
    logs.task_done({"username": "root"}, "t1", "测试任务" * 30, "done", 3.21, packed)
    for h in logs.logger.handlers:
        h.flush()
    with open(os.path.join(DATA, "logs", "agent.log"), encoding="utf-8") as f:
        line = f.read().strip().splitlines()[-1]
    entry = json.loads(line.split(" task ", 1)[1])
    assert entry["tools"] == 2 and entry["tools_failed"] == 1 and entry["llm"] == 2
    assert entry["tokens_in"] == 100 and entry["local"] is True and len(entry["task"]) == 80


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ 备份与日志测试全部通过")
