"""
llm.py —— 模型工厂与「模型路由」
作用：
  1. 统一构建 ChatOpenAI 客户端（兼容 Qwen / DeepSeek 的 OpenAI 协议）。
  2. 提供路由函数：按任务难度选择模型，实现成本控制。
可能面对的情况与微调：
  - 推理模型（deepseek-reasoner）不支持 temperature：调用时去掉该参数。
  - 超时/限流：设置 timeout 与 max_retries，失败自动重试。
  - 切换供应商：只改 base_url 与模型名。
"""
import json
import os
import re

from meagent.config import settings

try:  # 优先用真实 LangChain 模型；缺失时回退到本地模拟模型（离线可跑通）
    from langchain_openai import ChatOpenAI
except Exception:  # pragma: no cover
    ChatOpenAI = None


class _MockLLM:
    """离线回退：不联网也能验证图结构。返回符合各 Prompt 约定的 JSON。"""
    def __init__(self, *a, **k):
        pass

    def invoke(self, messages):
        text = messages[-1].content if messages else ""
        if "任务规划器" in text:
            content = json.dumps(self._plan(_between(text, "用户任务：", "长期记忆参考：").strip()), ensure_ascii=False)
        elif "质量审查员" in text:
            content = '{"action": "continue", "reason": "ok", "fix_hint": "", "next_tool": null}'
        elif "请用 Markdown 写出最终回答" in text:
            content = (
                "## 结论\n\n"
                "- （模拟）任务已完成\n"
                "- 请结合计划与执行记录查看要点\n"
            )
        elif "指定工具：" in text:
            content = json.dumps(self._act(text), ensure_ascii=False)
        else:
            content = '{"thought": "（模拟）已完成当前子任务", "tool": null, "tool_input": null}'
        return type("R", (), {"content": content})()

    @staticmethod
    def _plan(task: str) -> list[dict]:
        if "列出目录" in task:
            return [{"goal": "列出授权文件夹的内容", "tool": "list_dir", "done_when": "拿到文件列表"}]
        if "读取文件" in task:
            return [{"goal": "读取指定文件", "tool": "read_file", "done_when": "拿到文件内容"}]
        if "创建文件" in task:
            return [{"goal": "创建指定文件", "tool": "write_file", "done_when": "文件写入成功"}]
        if "运行命令" in task:
            return [{"goal": "运行指定命令", "tool": "run_shell", "done_when": "命令正常结束"}]
        expr = re.search(r"[\d(][\d\s.+\-*/%()]*[\d)]", task)
        if expr and re.search(r"[-+*/%]", expr.group(0)):
            return [{"goal": f"计算 {expr.group(0).strip()}", "tool": "calculator", "done_when": "得到数值结果"}]
        # 故意给出冗长计划，用来验证代码校验会去掉不该出现的步骤。
        return [
            {"goal": f"查询{task}的百科资料", "tool": "wiki_tool", "done_when": "拿到概况"},
            {"goal": f"搜索{task}的最新信息", "tool": "web_search_tool", "done_when": "拿到最新信息"},
            {"goal": f"搜索{task}的最新信息", "tool": "web_search_tool", "done_when": "拿到最新信息"},
            {"goal": "查询本地知识库", "tool": "knowledge_search", "done_when": "拿到本地资料"},
            {"goal": "核对人口数据", "tool": "calculator", "done_when": "数据一致"},
            {"goal": "把结果写入文件", "tool": "write_file", "done_when": "写入成功"},
        ]

    @staticmethod
    def _act(text: str) -> dict:
        step = _between(text, "当前步骤：", "\n").strip()
        tool = _between(text, "指定工具：", "\n").strip()
        task = _between(text, "用户任务：", "\n").strip()
        if tool == "list_dir":
            return {"thought": "列目录", "tool": "list_dir", "tool_input": "."}
        if tool == "read_file":
            name = task.split("读取文件", 1)[-1].strip()
            return {"thought": "读文件", "tool": "read_file", "tool_input": name}
        if tool == "write_file":
            name = task.split("创建文件", 1)[-1].strip()
            return {"thought": "写文件", "tool": "write_file",
                    "tool_input": {"path": name, "content": "来自 Agent 的测试内容"}}
        if tool == "run_shell":
            return {"thought": "执行命令", "tool": "run_shell", "tool_input": task.split("运行命令", 1)[-1].strip()}
        if tool == "calculator":
            return {"thought": "计算表达式", "tool": "calculator", "tool_input": step.replace("计算", "").strip()}
        if tool and tool != "无":
            return {"thought": f"使用 {tool}", "tool": tool, "tool_input": step}
        return {"thought": "（模拟）已完成当前子任务", "tool": None, "tool_input": None}


def _between(text: str, start: str, end: str) -> str:
    part = text.split(start, 1)[-1]
    return part.split(end, 1)[0]


def _is_reasoner(model: str) -> bool:
    # 推理模型通常不接受 temperature 等采样参数
    return "reasoner" in model.lower() or model.lower().startswith("o1")


def _use_mock_llm() -> bool:
    # 没装真实客户端，或还在用模板占位密钥时，走本地模拟模型，便于离线把审批流跑通。
    key = (settings.openai_api_key or "").strip()
    return ChatOpenAI is None or key in {"", "sk-your-key-here", "your-key"}


class _LocalLLM:
    """关闭云端模型后 build_llm 返回它：漏网的调用也只会交给本地模型，不会把内容发到云端。"""
    def __init__(self):
        from meagent.agent import local_llm
        self._local = local_llm
        self.model_name = f"本地 {local_llm.model_name()}"

    def invoke(self, messages):
        text = messages if isinstance(messages, str) else (messages[-1].content if messages else "")
        return type("R", (), {"content": self._local.complete(text)})()


def build_llm(model=None, temperature=None):
    from meagent import modelconfig
    if not modelconfig.cloud_enabled():
        return _LocalLLM()
    if _use_mock_llm():
        return _MockLLM()
    model = model or settings.agent_model
    kwargs = dict(
        model=model,
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url,
        timeout=180,            # 一次写整个工程时回复很长
        max_retries=2,          # 网络抖动自动重试
        stream_usage=True,      # 流式回答也返回 token 用量，用来估算费用
    )
    if not _is_reasoner(model):
        kwargs["temperature"] = settings.temperature if temperature is None else temperature
    return ChatOpenAI(**kwargs)


def _prices() -> dict[str, tuple[float, float]]:
    """每百万 token 的价格（元）：LLM_PRICES="模型=输入/输出;模型=输入/输出"，没写的模型用 LLM_PRICE_DEFAULT。"""
    out = {}
    for part in (os.getenv("LLM_PRICES") or "").split(";"):
        name, _, price = part.partition("=")
        p_in, _, p_out = price.partition("/")
        try:
            out[name.strip()] = (float(p_in), float(p_out))
        except ValueError:
            continue
    return out


def estimate_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    """按配置的单价估算一次调用花了多少钱（元）。默认按 DeepSeek 价目：输入 2 元、输出 8 元 / 百万 token。"""
    default = (os.getenv("LLM_PRICE_DEFAULT") or "2/8").partition("/")
    try:
        fallback = (float(default[0]), float(default[2]))
    except ValueError:
        fallback = (2.0, 8.0)
    p_in, p_out = _prices().get(model, fallback)
    return round((tokens_in * p_in + tokens_out * p_out) / 1_000_000, 6)


def usage_of(resp) -> tuple[int, int]:
    usage = getattr(resp, "usage_metadata", None) or {}
    return int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


def route_model(task: str) -> str:
    """
    模型路由（成本控制核心）：
      - 含「分析/推理/证明/规划」等难任务 → 强模型 planner_model
      - 其余 → 性价比模型 agent_model
    微调：可接入打分器或历史命中率动态调整阈值。
    """
    hard_kw = ["分析", "推理", "证明", "规划", "对比", "评估", "为什么", "设计"]
    if any(k in task for k in hard_kw):
        return settings.planner_model
    return settings.agent_model