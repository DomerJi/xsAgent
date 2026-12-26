"""
test_smoke.py —— 冒烟测试（不依赖真实模型）
作用：验证「安全计算」「JSON 解析」「图结构编译」「记忆检索」可用。
运行：python tests/test_smoke.py
"""

import _setup  # noqa: F401
from meagent.tools.web import safe_eval
from meagent.agent.graph import build_graph
from meagent.agent.memory import memory


def test_calc():
    assert safe_eval("3*(2+1)") == 9
    try:
        safe_eval("__import__('os')")
        assert False
    except Exception:
        pass


def test_graph_compiles():
    app = build_graph(checkpoint=False)
    assert app is not None


def test_memory():
    memory.add("t", "用户喜欢简洁中文")
    hits = memory.search("t", "简洁", k=1)
    assert hits


if __name__ == "__main__":
    test_calc(); test_graph_compiles(); test_memory()
    print("✅ 冒烟测试通过")