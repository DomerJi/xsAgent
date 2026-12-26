"""
policy.py —— 规划与执行的硬规则
作用：
  能用代码判断的事情不交给提示词：
  - 规划前决定本次哪些工具可用（知识库为空、没有 skill、没有授权文件夹时不提供）；
  - 校验模型给出的计划：去掉不可用工具、重复步骤，限制步数；
  - 判断工具返回是成功、为空还是失败，失败时是否把工具标记为本次不可用。
"""
from __future__ import annotations
import re
from typing import Any

from meagent.config import settings

FILE_KEYWORDS = (
    "文件", "目录", "文件夹", "路径", "读取", "代码", "项目", "本地", "工程", "仓库",
    "readme", "文档", "日志", "list_dir", "read_file",
    "图片", "照片", "截图", "图像", "插图", "配图", "ppt", "幻灯片", "演示", "read_image", "read_document",
)
SHELL_KEYWORDS = (
    "运行命令", "执行命令", "运行脚本", "执行脚本", "运行代码", "运行测试", "跑测试", "安装",
    "终端", "shell", "pip", "npm", "pytest", "python", "node", "git ", "编译", "启动服务", "run_shell",
    "运行", "执行", "构建", "打包", "测试", "build", "gradle", "make",
)
WEATHER_KEYWORDS = (
    "天气", "气温", "温度", "下雨", "降雨", "下雪", "降雪", "刮风", "风力", "湿度", "预报", "带伞",
    "穿什么", "冷不冷", "热不热", "晴", "雾霾", "weather",
)
FILE_TOOLS = ("list_dir", "read_file", "read_image", "read_document", "write_file", "run_shell", "run_skill_script")
# 同一个工具在计划里最多安排几次；读文件经常需要看好几个文件。
PER_TOOL_LIMIT = {"read_file": 4, "list_dir": 3, "read_image": 4, "read_document": 4}
DELIVERY_TOOLS = ("write_file", "run_skill_script")
RETRIEVAL_TOOLS = ("web_search_tool", "wiki_tool", "weather_tool", "knowledge_search", "skill_tool")
# 检索失败时可以改用的工具，只在检索类工具之间互换。
FALLBACK_TOOL = {"web_search_tool": "wiki_tool", "wiki_tool": "web_search_tool", "weather_tool": "web_search_tool"}
_NULL_TOOLS = {"", "null", "none", "无", "不需要", "否"}


def has_math(text: str) -> bool:
    return bool(re.search(r"\d+(\.\d+)?\s*[-+*/%^]\s*\(?\s*\d", text or ""))


def wants_weather(task: str) -> bool:
    text = (task or "").lower()
    return any(k in text for k in WEATHER_KEYWORDS)


def wants_file(task: str) -> bool:
    text = (task or "").lower()
    return any(k in text for k in FILE_KEYWORDS)


def wants_shell(task: str) -> bool:
    text = (task or "").lower()
    return any(k in text for k in SHELL_KEYWORDS)


def tool_availability(task: str, memory_count: int, skill_count: int, all_tools: list[str],
                      grants: list[dict] | None = None, local_tools: bool = True,
                      script_count: int = 0, shell_available: bool = True) -> tuple[list[str], dict]:
    """返回 (可用工具, {不可用工具: 原因})。grants 是用户授权的文件夹清单；
    local_tools=False 表示当前是普通用户，不能使用本地文件和命令工具。"""
    unavailable: dict[str, str] = {}
    grants = [g for g in (grants or []) if g.get("mode") in ("read", "readwrite")]
    writable = [g for g in grants if g.get("mode") == "readwrite"]
    if not local_tools:
        for name in FILE_TOOLS:
            unavailable[name] = "普通用户不能使用本地文件和命令工具"
    elif not grants:
        for name in FILE_TOOLS:
            unavailable[name] = "当前任务没有可访问的本地文件夹（未授权或权限为禁止读写）"
    else:
        if not writable:
            unavailable["write_file"] = unavailable["run_shell"] = "文件夹权限是可读，不能写文件或执行命令"
            unavailable["run_skill_script"] = "文件夹权限是可读，skill 脚本没有地方写入结果"
        else:
            if script_count <= 0:
                unavailable["run_skill_script"] = "当前用户可用的 skill 里没有脚本"
            # 可写文件夹里始终提供 write_file：用户怎么说“写到本地”很难靠关键词穷举，
            # 是否落盘由每个任务的审批方式把关。
            if not wants_shell(task):
                unavailable["run_shell"] = "用户没有要求执行命令或安装"
            elif not shell_available:
                unavailable["run_shell"] = "本机没有可用的系统沙箱"
    if memory_count <= 0:
        unavailable["knowledge_search"] = "知识库为空，或当前用户没有可读的知识库文件夹"
    if skill_count <= 0:
        unavailable["skill_tool"] = "本地没有可用的 skill"
    if not has_math(task):
        unavailable["calculator"] = "任务里没有需要计算的数学表达式"
    if not wants_weather(task):
        unavailable["weather_tool"] = "任务和天气无关"
    available = [name for name in all_tools if name not in unavailable]
    return available, {k: v for k, v in unavailable.items() if k in all_tools}


def normalize_tool(name: Any) -> str | None:
    text = str(name or "").strip()
    if text.lower() in _NULL_TOOLS:
        return None
    return text


def _guess_tool(text: str, all_tools: list[str]) -> str | None:
    for name in all_tools:
        if name in text:
            return name
    return None


def _coerce_steps(raw: Any) -> list:
    if isinstance(raw, dict):
        for key in ("steps", "plan"):
            if isinstance(raw.get(key), list):
                return raw[key]
        return [raw]
    if isinstance(raw, list):
        return raw
    return []


def sanitize_plan(raw: Any, task: str, available: list[str], all_tools: list[str]) -> tuple[list[dict], list[str]]:
    """把模型计划规范成 [{id, goal, tool, done_when}]，返回 (计划, 被去掉步骤的说明)。"""
    steps: list[dict] = []
    dropped: list[str] = []
    seen: set[tuple] = set()
    per_tool: dict[str, int] = {}
    for item in _coerce_steps(raw):
        if isinstance(item, dict):
            goal = str(item.get("goal") or item.get("step") or item.get("description") or "").strip()
            tool = normalize_tool(item.get("tool"))
            done_when = str(item.get("done_when") or "").strip()
        else:
            goal = str(item or "").strip()
            tool = _guess_tool(goal, all_tools)
            done_when = ""
        if not goal:
            continue
        if tool and tool not in available:
            dropped.append(f"{goal}（{tool} 本次不可用）")
            continue
        key = (tool, goal)
        if key in seen:
            dropped.append(f"{goal}（重复步骤）")
            continue
        limit = PER_TOOL_LIMIT.get(tool or "", 2)
        if tool and per_tool.get(tool, 0) >= limit:
            dropped.append(f"{goal}（{tool} 已安排 {limit} 次）")
            continue
        seen.add(key)
        if tool:
            per_tool[tool] = per_tool.get(tool, 0) + 1
        steps.append({"goal": goal, "tool": tool, "done_when": done_when})
    budget = min(settings.max_plan_steps, settings.max_steps)
    if len(steps) > budget:
        # 先保住已规划的交付及脚本前的 skill 说明，再按原顺序用剩余名额。
        priority = [i for i, step in enumerate(steps) if step["tool"] in DELIVERY_TOOLS]
        if any(steps[i]["tool"] == "run_skill_script" for i in priority):
            first = next(i for i in priority if steps[i]["tool"] == "run_skill_script")
            skill = next((i for i in range(first) if steps[i]["tool"] == "skill_tool"), None)
            if skill is not None:
                priority.append(skill)
        keep = set(list(dict.fromkeys([*priority, *range(len(steps))]))[:budget])
        for i, extra in enumerate(steps):
            if i not in keep:
                dropped.append(f"{extra['goal']}（超过 {budget} 步上限）")
        steps = [step for i, step in enumerate(steps) if i in keep]
    if not steps:
        steps = [{"goal": f"直接回答：{task}", "tool": None, "done_when": "给出回答"}]
    for i, step in enumerate(steps, 1):
        step["id"] = f"s{i}"
    return steps, dropped


def classify_output(tool: str, output: str) -> str:
    """把工具返回归为 ok / empty / error。"""
    text = (output or "").strip()
    if not text:
        return "empty"
    if text.startswith(("知识库无相关内容", "无搜索结果", "没有找到地点", "文档没有可提取的内容")):
        return "empty"
    if re.match(r"^\[\w+ 错误\]", text):
        return "error"
    error_prefixes = (
        "搜索不可用", "百科不可用", "天气不可用", "[calculator 错误]", "[web_search 错误]", "[wiki 错误]",
        "[skill 错误]", "[工具异常]",
    )
    if text.startswith(error_prefixes):
        return "error"
    return "ok"


_REFUSAL = re.compile(
    r"(无法|不能|不便|不宜|不予)(回答|提供|讨论|评论|协助|透露|回应)|抱歉|敏感|作为(一个)?(AI|人工智能)|换个话题"
)
_IGNORED_KB = re.compile(
    r"(没有|未能?|无法)(找到|检索到|获取|获得|确认|提供|根据).{0,16}(信息|内容|资料|结果|故事|记录)"
    r"|无相关|知识库(里|中)?(没有|未)"
)


def cloud_answer_unusable(answer: str, kb_hit: bool) -> str:
    """云端模型的最终回答是否需要本地模型兜底；返回原因，空字符串表示可以直接用。"""
    text = (answer or "").strip()
    if not text:
        return "云端模型没有返回回答"
    if len(text) < 500 and _REFUSAL.search(text):
        return "云端模型拒绝回答"
    if kb_hit and "meKnowledge/" not in text and _IGNORED_KB.search(text) and not re.search(r"无关|不相关", text):
        return "云端模型没有使用已检索到的知识库内容"
    return ""


def unavailable_reason(tool: str, status: str, output: str) -> str:
    """工具这次的失败是否说明它在本次任务里已经用不了。"""
    text = (output or "").strip()
    if tool == "web_search_tool" and status == "error":
        return "搜索服务请求失败"
    if tool == "weather_tool" and status == "error":
        return "天气服务请求失败"
    if tool == "skill_tool" and status == "error" and text.startswith((
        "[skill 错误] 本地没有 skills 目录", "[skill 错误] skills 目录里没有当前用户可用的 skill",
    )):
        return "本地没有可用的 skill"
    return ""
