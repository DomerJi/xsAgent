"""
cli.py —— 命令行入口（本地调试用）
作用：加载长期记忆 → 构建图 → 运行一次任务 → 打印全过程。
若中途要写文件或执行命令且需要询问，会停下来询问是否批准，再用同一 thread_id 恢复。
运行：.venv/bin/python -m meagent.cli "你的任务"
微调：改 config 的 max_steps / max_reflections 观察循环行为。
"""
import sys
try:
    from rich import print
except Exception:  # 离线回退
    print = print
from meagent.agent.graph import build_graph, pack_run_result, thread_config
from meagent.agent.memory import memory
from meagent.config import settings

try:
    from langgraph.types import Command
except Exception:  # 离线回退
    Command = None  # type: ignore


def run(task: str, thread_id: str = "cli-1"):
    # 预置一点长期记忆（真实场景从 DB/向量库导入用户画像）
    memory.add("default", "用户偏好简洁、结论先行的中文回答。")
    app = build_graph(checkpoint=True)
    cfg = thread_config(thread_id)
    final = app.invoke({"task": task, "messages": []}, cfg)
    packed = pack_run_result(app, cfg, final)
    while packed["interrupted"]:
        print("\n[需要审批]", packed.get("approval"))
        ans = input(f"批准执行 {(packed.get('approval') or {}).get('tool', '')} 吗？[y/N] ").strip().lower()
        if Command is None:
            raise RuntimeError("当前环境不支持 Command(resume=...)")
        final = app.invoke(Command(resume={"approved": ans in {"y", "yes"}}), cfg)
        packed = pack_run_result(app, cfg, final)
    print("\n[最终答案]\n", packed.get("answer"))
    print(f"\n[步数] {packed.get('steps')} / {len(packed.get('plan') or [])}  [模型] {settings.agent_model}")
    print(f"[thread_id] {thread_id}")


if __name__ == "__main__":
    task = " ".join(sys.argv[1:]) or "分析 LangGraph 与 LangChain 的区别，并给出选型建议。"
    run(task)
