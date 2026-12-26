"""
state.py —— LangGraph 全局状态定义
作用：
  定义在图节点之间流转的 State。LangGraph 的每个节点都「读 State → 返回增量 → 合并回 State」。
字段说明（对应四大机制）：
  messages        : 短期记忆（对话窗口），list[BaseMessage]
  task            : 原始任务描述
  plan            : Planning 产物，[{id, goal, tool, done_when}]
  step_index      : 当前执行到第几步
  scratchpad      : 执行过程的中间结果（工具输出、观察）
  long_mem        : 从长期记忆检索到的相关知识
  reflection      : Reflection 反思结果（是否通过、修改建议）
  retry_count     : 当前步骤已失败的反思次数；reflect 失败时加一，advance 时清零
  loop_count      : 本次任务已执行 execute 的次数，用来落实 max_steps
  pending_write   : 等待人工审批的写文件 / 执行命令请求；审批节点读取后清空
  call_log        : 本地工具 / 知识库 / skill 的调用记录，供前端展示
  llm_calls       : 本次任务的大模型调用记录（阶段、模型、耗时、是否成功）
  folder          : 本次对话所属的任务文件夹；文件与命令工具只能访问它（None 表示不限定，"" 表示不用文件夹）
  context         : 同一任务里之前几轮对话的摘要，让追问能接上前文
  user            : 发起本次任务的登录用户 {id, username, role, kb_folders}；记忆和工具权限按它隔离
  allowed_tools   : 规划前判定本次可用的工具
  tool_health     : 本次任务中已确认不可用的工具及原因，后续步骤不再调用
  tool_cache      : 已经调用过的「工具 + 入参」及返回，避免重复调用
  step_tools      : 每个步骤已经用过的工具，限制同一步的调用次数
  last_outcome    : 最近一次执行结果（ok/empty/error/skipped/rejected/no_tool），供反思按规则判断
  stream_id       : 回答边生成边推给页面用的缓冲区编号（网页发起时等于 thread_id；命令行和测试为空）
  toolkit         : 本次选择的工具包 id；有值时不走自由规划，按工具包的固定步骤执行
  toolkit_report  : 工具包按规则算出的报告（Markdown）
  toolkit_prompt  : 交给大模型做分析的提示词；为空表示不需要分析
  toolkit_export  : 这次运行导出的异常清单文件名（没有异常为空）
  done            : 是否结束
可能面对的情况与微调：
  - 上下文过长：对 messages 做摘要压缩（见 memory.py）。
  - 需要更多阶段：新增字段即可，图结构不变。
"""

"""
text = "写文件前需要人工审批"

encoded = bge_m3.encode(text)
# encoded["dense_vecs"]  : 1024 维语义向量
# encoded["lexical_weights"] : {"写文件": 0.91, "审批": 0.77, ...}

es.index(index="agent_long_memory", document={
    "user_id": "u1",
    "content": text,                      # 原文，给关键词检索和大模型看
    "embedding": encoded["dense_vecs"],   # dense，给语义检索
    "sparse": encoded["lexical_weights"], # sparse，给词权重检索
})
"""

from typing import List, Any, TypedDict, Annotated
try:
    from langchain_core.messages import BaseMessage
except Exception:  # 离线回退：用轻量占位类型，保证图结构可编译
    class BaseMessage:  # type: ignore
        content = ""
import operator


class AgentState(TypedDict, total=False):
    # 用 operator.add 做累加合并：节点返回的 messages 会追加而非覆盖
    messages: Annotated[List[BaseMessage], operator.add]
    task: str
    plan: List[dict]
    step_index: int
    scratchpad: List[str]
    long_mem: List[str]
    kb_hits: str
    kb_hit_list: List[dict]
    local_reason: str
    local_only: bool
    kb_strong: bool
    reflection: dict
    retry_count: int
    loop_count: int
    pending_write: dict
    call_log: List[dict]
    llm_calls: List[dict]
    folder: Any
    context: str
    user: dict
    allowed_tools: List[str]
    tool_health: dict
    tool_cache: dict
    step_tools: dict
    last_outcome: dict
    stream_id: str
    toolkit: str
    toolkit_report: str
    toolkit_prompt: str
    toolkit_export: str
    done: bool