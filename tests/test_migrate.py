"""
test_migrate.py —— 旧版本根目录数据搬进 data/ 的固定测试题
在临时文件夹里模拟旧布局，不碰真实数据。
运行：python tests/test_migrate.py
"""
import _setup  # noqa: F401

import os
import tempfile

from meagent import migrate, paths


_ORIGINAL_ROOT = paths.PROJECT_ROOT


def teardown_module():
    paths.PROJECT_ROOT = _ORIGINAL_ROOT


def _layout(files: dict[str, str]) -> tuple[str, str]:
    root = os.path.realpath(tempfile.mkdtemp(prefix="migrate-root-"))
    for name, text in files.items():
        path = os.path.join(root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
    paths.PROJECT_ROOT = root
    os.environ["AGENT_DATA_DIR"] = os.path.join(root, "data")
    return root, os.path.join(root, "data")


def _read(path: str) -> str:
    with open(path) as f:
        return f.read()


def test_moves_everything():
    root, data = _layout({
        ".users.sqlite": "u", ".users.sqlite-wal": "w", ".kb.sqlite": "k", ".kb.sqlite.lock": "",
        ".checkpoints.sqlite": "c", ".auth_secret": "a", ".es_secret": "e", ".workspace_grants.json": "[]",
        ".es-data/nodes/x": "n", "logs/es/agent-kb.log": "l",
    })
    notes = migrate.migrate()
    assert notes and all("已搬入" in n for n in notes), notes
    for name, text in {"users.sqlite": "u", "users.sqlite-wal": "w", "kb.sqlite": "k", "checkpoints.sqlite": "c",
                       "auth_secret": "a", "es_secret": "e", "workspace_grants.json": "[]",
                       "es-data/nodes/x": "n", "logs/es/agent-kb.log": "l"}.items():
        assert _read(os.path.join(data, name)) == text, name
    assert not any(n.startswith(".") or n == "logs" for n in os.listdir(root)), os.listdir(root)
    assert oct(os.stat(data).st_mode & 0o777) == "0o700"
    assert migrate.migrate() == []


def test_never_overwrites():
    root, data = _layout({".users.sqlite": "old", "data/users.sqlite": "new", ".auth_secret": "a"})
    notes = migrate.migrate()
    assert any("跳过" in n for n in notes), notes
    assert _read(os.path.join(data, "users.sqlite")) == "new"
    assert _read(os.path.join(root, ".users.sqlite")) == "old"
    assert _read(os.path.join(data, "auth_secret")) == "a"


def test_keeps_es_data_while_es_running():
    root, data = _layout({".es-data/x": "n", ".es.pid": str(os.getpid()), ".es_secret": "e"})
    notes = migrate.migrate()
    assert any("Elasticsearch 还在运行" in n for n in notes), notes
    assert os.path.exists(os.path.join(root, ".es-data", "x"))
    assert _read(os.path.join(data, "es_secret")) == "e"


if __name__ == "__main__":
    try:
        for name, fn in list(globals().items()):
            if name.startswith("test_"):
                fn()
                print(f"✅ {name}")
    finally:
        teardown_module()
    print("✅ migrate 测试全部通过")
