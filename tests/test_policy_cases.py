"""
test_policy_cases.py —— 固定测试题（不依赖真实模型和网络）
作用：防止规划、工具选择、审批、重复调用这些行为以后又变乱。
运行：python tests/test_policy_cases.py
"""

import _setup  # noqa: F401
import tempfile
import uuid

from meagent.config import settings

settings.openai_api_key = "sk-your-key-here"  # 强制使用本地模拟模型
settings.checkpoint_db = tempfile.mkdtemp(prefix="policy-") + "/checkpoints.sqlite"

from meagent.tools import registry as tools  # noqa: E402
from meagent.agent.graph import build_graph, pack_run_result, thread_config  # noqa: E402
from meagent.agent.memory import memory  # noqa: E402

SEARCH_CALLS: list[str] = []


def _search_fails(query):
    SEARCH_CALLS.append(query)
    raise RuntimeError("TLS handshake failed")


def _wiki_ok(topic):
    return f"{topic}：这是模拟的百科摘要。"


tools.web_search = _search_fails
tools.wiki_lookup = _wiki_ok
memory._docs.clear()

APP = build_graph(checkpoint=True)


def run(task: str) -> dict:
    cfg = thread_config(f"t-{uuid.uuid4().hex}")
    result = APP.invoke({"task": task, "messages": []}, cfg)
    data = pack_run_result(APP, cfg, result)
    data["cfg"] = cfg
    return data


def tool_names(data: dict) -> list[str]:
    return [step.get("tool") for step in data["plan_steps"]]


def called(data: dict) -> list[str]:
    return [c["name"] for c in data["call_log"]]


def test_no_local_tools_without_folder():
    data = run("请把结论写入文件")
    assert not data["interrupted"], data
    for name in ("write_file", "run_shell"):
        assert name not in tool_names(data) and name not in called(data)
    check = next(c for c in data["call_log"] if c["name"] == "规划前工具检查")
    assert "write_file" in check["output"]


def test_empty_knowledge_base_skips_knowledge_search():
    data = run("曲周县概况")
    assert "knowledge_search" not in tool_names(data)
    assert "knowledge_search" not in called(data)
    check = next(c for c in data["call_log"] if c["name"] == "规划前工具检查")
    assert "knowledge_search" in check["output"]


def test_no_calculator_for_checking_population():
    data = run("曲周县人口")
    assert "calculator" not in tool_names(data)


def test_math_uses_calculator():
    data = run("计算 3*(2+1)")
    assert tool_names(data) == ["calculator"]
    calc = [c for c in data["call_log"] if c["name"] == "calculator"]
    assert calc and "9" in calc[0]["output"]
    # 规划 1 次 + 执行 1 次 + 汇总 1 次；calculator 不是检索工具，反思不调用模型。
    assert [c["stage"] for c in data["llm_calls"]] == ["plan", "execute", "finalize"]


def test_search_failure_not_repeated():
    SEARCH_CALLS.clear()
    data = run("邯郸最新新闻")
    assert len(SEARCH_CALLS) <= 1, SEARCH_CALLS
    searches = [c for c in data["call_log"] if c["name"] == "web_search_tool"]
    assert searches and not searches[0]["ok"]


def test_every_record_explains_itself():
    for task in ("曲周县概况", "计算 3*(2+1)", "请把结论写入文件"):
        for c in run(task)["call_log"]:
            assert "input" in c
            assert c["output"] or c["empty_reason"], c


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ 固定测试题全部通过")
