"""
tools.py —— 工具层（Tool Use 机制）
作用：
  定义 Agent 可调用的外部能力，用 JSON Schema 描述边界。
  包含：计算器、联网搜索、百科、天气、知识库检索、skill，以及授权文件夹里的读写文件和执行命令（受控）。
设计要点：
  - name + description 写清「能做什么/不能做什么」，LLM 才能正确选择。
  - 每个工具做异常兜底，返回结构化错误而非抛异常（供 LLM 重试/换工具）。
  - 写文件、执行命令只能在用户授权的文件夹里，并按任务的审批方式询问用户。
可能面对的情况与微调：
  - 工具选错：优化 description、加 few-shot 示例。
  - 工具失败：返回错误字符串，让 Reflection 决定是否重试。
  - 新增能力：用 @tool 装饰器加一个函数即可，图无需改动。
"""
from __future__ import annotations
try:
    from langchain_core.tools import tool
except Exception:  # 离线回退：提供最小 @tool 装饰器（带 name/description/invoke）
    def tool(fn):
        fn.name = fn.__name__
        fn.description = (fn.__doc__ or "").strip()
        fn.invoke = lambda self, x: fn(x)
        return fn
from meagent.tools.web import safe_eval, weather, web_search, wiki_lookup
from meagent.tools.skills import load_skill
from meagent.tools import workspace

@tool
def calculator(expression: str) -> str:
    """当需要精确数学计算时使用。入参为数学表达式字符串，如 '3*(2+1)'。
    不支持函数与变量；非法表达式返回错误说明。"""
    try:
        return f"计算结果：{safe_eval(expression)}"
    except Exception as e:
        return f"[calculator 错误] {e}"


@tool
def web_search_tool(query: str) -> str:
    """当需要最新/外部信息时使用，返回若干条摘要。
    入参为关键词；无结果或网络异常时返回错误说明。"""
    try:
        return web_search(query)
    except Exception as e:
        return f"[web_search 错误] {e}"


@tool
def wiki_tool(topic: str) -> str:
    """当需要权威名词解释/背景知识时使用。入参为词条名。"""
    try:
        return wiki_lookup(topic)
    except Exception as e:
        return f"[wiki 错误] {e}"


@tool
def weather_tool(city: str) -> str:
    """查询某个城市的实时天气和未来 3 天预报（温度、天气、降水概率、湿度、风速）。
    入参为城市名：国内城市用中文（如「邯郸」「上海浦东」），国外城市用英文（如「New York」「Tokyo」）；一次只查一个城市。"""
    try:
        return weather(city)
    except Exception as e:
        return f"[weather 错误] {e}"


@tool
def knowledge_search(query: str) -> str:
    """检索本地知识库（meKnowledge 里的文档、表格、PPT、代码等）。入参为查询语句，
    返回最相关的片段和来源文件；只会检索当前用户有权限的文件夹。"""
    from meagent.kb import core as kb
    from meagent.auth import users
    try:
        hits, _ = kb.relevant(kb.search(users.current(), query, k=5))
        hits, hidden = kb.cloud_safe(hits)
        text = kb.format_hits(hits)
        if hidden:
            text += f"\n（另有 {hidden} 条结果来自仅本地处理的文件夹，不提供给云端模型。）"
        return text
    except kb.KBError as e:
        return f"[knowledge_search 错误] {e}"


@tool
def skill_tool(name: str, file: str = "") -> str:
    """读取一个 skill 的操作说明（规范、模板、步骤）。tool_input 为 skill 名称；
    要读它的参考文件时用 JSON：{"name": "skill 名称", "file": "参考文件名"}。按说明完成后续步骤。"""
    try:
        return load_skill(name, file)
    except Exception as e:
        return f"[skill 错误] {e}"


@tool
def run_skill_script(skill: str, script: str, input: dict | None = None) -> str:
    """运行某个 skill 自带的脚本（如生成 Word/Excel），结果写入可写的授权文件夹。
    tool_input 为 JSON：{"skill": "skill 名称", "script": "脚本文件名", "input": {脚本参数，格式见该 skill 的说明}}。
    先用 skill_tool 读过说明再调用；是否需要用户确认由任务的审批方式决定。"""
    return _guarded("run_skill_script", workspace.run_skill_script,
                    {"skill": skill, "script": script, "input": input or {}})


def _guarded(name: str, fn, *args) -> str:
    try:
        return fn(*args)
    except workspace.WorkspaceError as e:
        return f"[{name} 错误] {e}"
    except Exception as e:
        return f"[{name} 错误] {e}"


@tool
def list_dir(path: str) -> str:
    """列出用户授权文件夹里的内容。入参为文件夹路径，'.' 表示第一个授权文件夹。
    只能访问用户授权的范围，范围外会返回错误说明。"""
    return _guarded("list_dir", workspace.list_directory, path)


@tool
def read_file(path: str) -> str:
    """读取用户授权文件夹里的一个文本文件。入参为文件路径（可用相对路径）。
    内容过长会被截断；敏感文件（.env、密钥等）和范围外的路径会被拒绝。"""
    return _guarded("read_file", workspace.read_text, path)


@tool
def read_image(path: str) -> str:
    """查看用户授权文件夹里的一张图片（png/jpg/gif/webp 等）：返回格式、尺寸、拍摄信息和图中识别出的文字，
    配置了视觉模型时还会描述画面。入参为图片路径（可用相对路径）。做 PPT/Word 需要插图时，先用它确认图片内容。"""
    return _guarded("read_image", workspace.read_image, path)


@tool
def read_document(path: str) -> str:
    """预览授权文件夹中的 Word（docx）、PDF 或 Excel（xlsx/xlsm）内容。入参为文件路径字符串，可用相对路径。
    只返回有限的文字或表格预览，不修改原件；纯文本用 read_file，图片用 read_image。"""
    return _guarded("read_document", workspace.read_document, path)


@tool
def write_file(files: list[dict]) -> str:
    """在用户授权的可读写文件夹里创建或覆盖文件，一次可以写多个文件（如整个工程）。
    tool_input 为 JSON：{"files": [{"path": "相对路径", "content": "完整内容"}, ...]}，
    只写一个文件时也可以用 {"path": ..., "content": ...}。是否需要用户确认由任务的审批方式决定。"""
    return _guarded("write_file", workspace.write_files, files)


@tool
def run_shell(command: str) -> str:
    """在用户授权的可读写文件夹里执行一条命令，如安装依赖、运行脚本或测试。
    tool_input 为命令字符串；一次一条，不能提权、不能访问授权范围外的路径，有 60 秒超时。每次都需要用户审批。"""
    return _guarded("run_shell", workspace.run_command, command)


TOOLS = [calculator, web_search_tool, wiki_tool, weather_tool, knowledge_search, skill_tool,
         list_dir, read_file, read_image, read_document, write_file, run_shell, run_skill_script]
TOOLS_BY_NAME = {t.name: t for t in TOOLS}