"""验证 SQLite checkpoint 跨进程可读，以及 write_file 审批的 interrupt / resume（跨进程）。"""
from __future__ import annotations

import _setup  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import textwrap


ROOT = _setup.PROJECT_ROOT
PYTHON = sys.executable


def _run_script(script: str, env: dict) -> str:
    proc = subprocess.run(
        [PYTHON, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError(f"subprocess failed\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
    return proc.stdout.strip()


def test_checkpoint_interrupt_resume():
    tmp = tempfile.mkdtemp(prefix="ckpt-")
    db_path = os.path.join(tmp, "checkpoints.sqlite")
    folder = os.path.realpath(os.path.join(tmp, "granted"))
    os.makedirs(folder)
    note_path = os.path.join(folder, "demo-note.txt")

    env = os.environ.copy()
    env["CHECKPOINT_DB"] = db_path
    env["OPENAI_API_KEY"] = env.get("OPENAI_API_KEY") or "sk-your-key-here"
    env["PYTHONPATH"] = ROOT
    env["WORKSPACE_GRANTS_FILE"] = os.path.join(tmp, "grants.json")
    env["USERS_DB"] = os.path.join(tmp, "users.sqlite")
    env["AUTH_SECRET_FILE"] = os.path.join(tmp, "auth_secret")
    env["GRANTED"] = folder

    start = textwrap.dedent(
        """
        import json, os
        from meagent.tools import workspace
        from meagent.agent.graph import build_graph, pack_run_result, thread_config
        workspace.add_grant(os.environ["GRANTED"], "readwrite")  # 审批方式默认是每次询问
        app = build_graph(checkpoint=True)
        cfg = thread_config("persist-1")
        result = app.invoke({"task": "创建文件 demo-note.txt", "messages": [], "folder": os.environ["GRANTED"]}, cfg)
        packed = pack_run_result(app, cfg, result)
        snap = app.get_state(cfg)
        print(json.dumps({
            "interrupted": packed["interrupted"],
            "next": list(snap.next),
            "approval_tool": (packed.get("approval") or {}).get("tool"),
            "pending": (snap.values or {}).get("pending_write", {}).get("tool"),
        }, ensure_ascii=False))
        """
    )
    started = json.loads(_run_script(start, env))
    assert started["interrupted"] is True, started
    assert started["next"] == ["approve_write"], started
    assert started["approval_tool"] == "write_file", started
    assert not os.path.exists(note_path), "审批前不应写出文件"

    reload_state = textwrap.dedent(
        """
        import json
        from meagent.agent.graph import build_graph, thread_config, collect_interrupts
        app = build_graph(checkpoint=True)
        cfg = thread_config("persist-1")
        snap = app.get_state(cfg)
        interrupts = collect_interrupts(snapshot=snap)
        print(json.dumps({
            "next": list(snap.next),
            "task": (snap.values or {}).get("task"),
            "interrupt_tool": (interrupts[0] or {}).get("tool") if interrupts else None,
        }, ensure_ascii=False))
        """
    )
    restored = json.loads(_run_script(reload_state, env))
    assert restored["next"] == ["approve_write"], restored
    assert restored["task"] == "创建文件 demo-note.txt", restored
    assert restored["interrupt_tool"] == "write_file", restored

    resume = textwrap.dedent(
        """
        import json
        from meagent.agent.graph import build_graph, pack_run_result, thread_config
        from langgraph.types import Command
        app = build_graph(checkpoint=True)
        cfg = thread_config("persist-1")
        result = app.invoke(Command(resume={"approved": True}), cfg)
        packed = pack_run_result(app, cfg, result)
        print(json.dumps({
            "interrupted": packed["interrupted"],
            "answer": packed.get("answer") or "",
            "next": packed.get("next") or [],
        }, ensure_ascii=False))
        """
    )
    finished = json.loads(_run_script(resume, env))
    # 若后续步骤再次请求审批，继续批准，直到整次任务结束。
    guard = 0
    while finished["interrupted"] and guard < 4:
        finished = json.loads(_run_script(resume, env))
        guard += 1
    assert finished["interrupted"] is False, finished
    assert os.path.exists(note_path), "批准后应写出 demo-note.txt"
    with open(note_path, encoding="utf-8") as f:
        content = f.read()
    assert "测试内容" in content, content
    print("checkpoint + interrupt + resume 跨进程验证通过")
    print("db:", db_path)


if __name__ == "__main__":
    test_checkpoint_interrupt_resume()
