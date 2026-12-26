"""
runtime.py —— LangGraph 运行环境：离线回退、SQLite checkpoint、把运行结果整理成 API 返回
"""
from __future__ import annotations
import os
import sqlite3
from typing import Any

try:
    from langgraph.graph import StateGraph, START, END
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.types import Command, interrupt
    _HAS_LANGGRAPH = True
except Exception:  # 离线回退：提供最小 StateGraph 接口，便于验证节点逻辑
    _HAS_LANGGRAPH = False
    Command = None  # type: ignore
    interrupt = None  # type: ignore
    SqliteSaver = None  # type: ignore
    class MemorySaver:  # type: ignore
        pass
    START, END = "__start__", "__end__"
    class StateGraph:  # type: ignore
        def __init__(self, schema):
            self.nodes, self.edges = {}, {}
        def add_node(self, name, fn):
            self.nodes[name] = fn
        def add_edge(self, a, b):
            self.edges[a] = b
        def add_conditional_edges(self, a, fn, mapping):
            self.edges[a] = ("cond", fn, mapping)
        def compile(self, checkpointer=None):
            return _Compiled(self)


class _Compiled:  # 仅离线回退使用
    def __init__(self, g):
        self.g = g
    def invoke(self, state, cfg=None):
        cur = START
        for _ in range(50):
            nxt = self.g.edges.get(cur)
            if nxt is None:
                break
            if isinstance(nxt, tuple):
                cur = nxt[1](state)
                nxt = nxt[2][cur]
            cur = nxt
            if cur == END:
                break
            state.update(self.g.nodes[cur](state) or {})
        return state
    def get_state(self, cfg=None):
        return type("Snap", (), {"values": {}, "next": (), "tasks": ()})()
try:
    from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
except Exception:  # 离线回退
    from meagent.agent.memory import HumanMessage, AIMessage, SystemMessage  # type: ignore

from meagent.agent.records import _step_label
from meagent.config import settings

# 进程内复用同一个 SQLite 连接。FastAPI 多请求会共用这张图，所以关闭 same-thread 检查。
_SQLITE_CONN: sqlite3.Connection | None = None
_CHECKPOINTER = None

def thread_config(thread_id: str) -> dict:
    """LangGraph 用 thread_id 定位同一条 checkpoint 线程。恢复中断时必须复用它。"""
    return {"configurable": {"thread_id": thread_id}}


def get_sqlite_checkpointer():
    """打开（或复用）SQLite checkpointer。库文件路径来自 CHECKPOINT_DB。"""
    global _SQLITE_CONN, _CHECKPOINTER
    if _CHECKPOINTER is not None:
        return _CHECKPOINTER
    if not _HAS_LANGGRAPH or SqliteSaver is None:
        raise RuntimeError("未安装 langgraph-checkpoint-sqlite，无法启用持久化 checkpoint")
    db_path = os.path.abspath(settings.checkpoint_db)
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    _SQLITE_CONN = sqlite3.connect(db_path, check_same_thread=False)
    saver = SqliteSaver(_SQLITE_CONN)
    saver.setup()  # 首次运行时创建 checkpoint 表
    _CHECKPOINTER = saver
    return saver


def _interrupt_value(item: Any) -> Any:
    return getattr(item, "value", item)


def collect_interrupts(result: Any = None, snapshot: Any = None) -> list:
    """从 invoke 结果或 get_state 快照里取出 interrupt 载荷，给 API / 前端展示。"""
    payloads: list = []
    raw = None
    if isinstance(result, dict):
        raw = result.get("__interrupt__")
    elif result is not None:
        raw = getattr(result, "interrupts", None)
    for item in raw or []:
        payloads.append(_interrupt_value(item))
    if snapshot is not None:
        for task in getattr(snapshot, "tasks", None) or []:
            for item in getattr(task, "interrupts", None) or []:
                value = _interrupt_value(item)
                if value not in payloads:
                    payloads.append(value)
    return payloads


def jsonable(obj: Any) -> Any:
    """把 state 里的消息对象转成可 JSON 返回的结构。"""
    if hasattr(obj, "content") and obj.__class__.__name__.endswith("Message"):
        return {"type": getattr(obj, "type", obj.__class__.__name__), "content": obj.content}
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items() if k != "__interrupt__"}
    if isinstance(obj, (list, tuple)):
        return [jsonable(x) for x in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def pack_run_result(app, cfg: dict, result: Any) -> dict:
    """统一包装 /run 与 /resume 的返回：完成则给答案，中断则给待审批内容。"""
    snapshot = app.get_state(cfg) if hasattr(app, "get_state") else None
    interrupts = collect_interrupts(result, snapshot)
    values = {}
    if snapshot is not None and getattr(snapshot, "values", None):
        values = snapshot.values
    elif isinstance(result, dict):
        values = result
    payload = {
        "interrupted": bool(interrupts),
        "thread_id": cfg.get("configurable", {}).get("thread_id"),
        "next": list(getattr(snapshot, "next", ()) or []),
        "plan": [_step_label(s) for s in (values.get("plan") or [])],
        "plan_steps": jsonable(values.get("plan") or []),
        "steps": values.get("step_index", 0),
        "interrupts": jsonable(interrupts),
        "approval": jsonable(interrupts[0]) if interrupts else None,
        "call_log": jsonable(values.get("call_log") or []),
        "llm_calls": jsonable(values.get("llm_calls") or []),
        "local_only": bool(values.get("local_only")),
        "answer": None,
    }
    if not interrupts:
        messages = values.get("messages") or []
        if messages:
            last = messages[-1]
            payload["answer"] = getattr(last, "content", str(last))
        elif isinstance(result, dict) and result.get("messages"):
            last = result["messages"][-1]
            payload["answer"] = getattr(last, "content", str(last))
        else:
            payload["answer"] = ""
    return payload
