"""
prompts.py —— 提示词中心
作用：集中管理各阶段 Prompt，便于 AIGC 提示词调优与版本管理。
包含：规划、执行(ReAct)、反思(Reflexion)、汇总 四套模板。
分工：
  - 工具是否可用、步数上限、重复调用、审批等硬规则写在 policy.py / graph.py，
    提示词只负责「这一步该怎么判断」。
微调建议：
  - 效果差先改这里的措辞与示例（few-shot），再考虑换模型。
  - 输出务必要求「结构化」（JSON/列表），便于代码解析与校验。
"""

# 1) Planning：输出最短可行计划（Plan-and-Execute）
PLANNER_PROMPT = """你是严谨的任务规划器。根据用户任务输出最短可行的执行计划。
本次可用工具（只能从中选择，或填 null）：
{tool_desc}
可用 skill（团队沉淀的操作规范，名字：什么时候用）：
{skills}
规划规则：
- 任务符合某个 skill 的描述时，第 1 步安排 skill_tool 读取它（goal 里写明 skill 名称），后续步骤按 skill 的要求安排；
  需要生成 Word/Excel/PPT 等文件、且 skill 带脚本时，安排 run_skill_script 步骤，不要用 write_file 手写这类文件；
- 要做 PPT/幻灯片/演示文稿时，用上面能生成 PPT 的 skill 和它的脚本；需要插图或理解图片内容时，先用 list_dir 找图、read_image 看图；
- 用户要求交付文件时，为生成步骤预留名额；素材多时优先读最必要的几份，不要把所有步骤用在预检上；
- 读取授权目录里的 Word、PDF 或 Excel 用 read_document，纯文本才用 read_file；
- 步骤数量按任务复杂度决定：简单问答 1 步即可，最多 {max_steps} 步；
- 不要为了使用工具而拆步骤，不要安排目的相同的重复检索；
- 只有需要外部事实时才安排检索工具，能直接回答的步骤 tool 填 null；
- calculator 只用于计算明确的数学表达式；
- 用户要求写代码、生成项目/demo、创建或修改文件、“写到本地”时，安排 write_file 把文件写进授权文件夹，不要只在回答里贴代码；
- write_file 一次可以写多个文件：整个工程只安排 1 个 write_file 步骤，不要每个文件一步；
- list_dir / read_file / read_image / write_file / run_shell 只能访问用户授权的文件夹；run_shell 只在用户要求执行命令、安装、编译或运行时才安排；
- 读文件前如果不知道文件名，先用 list_dir 看目录，不要猜测路径；
- 最终回答由系统统一整理，不需要单独安排“总结/撰写回答”步骤。
只输出 JSON 数组，每个元素格式：{{"goal": "本步目标", "tool": "工具名或null", "done_when": "完成条件"}}
用户任务：{task}
长期记忆参考：{long_mem}
本地知识库已自动检索到的内容（来自用户有权限的 meKnowledge 文件夹）：
{kb_hits}
同一任务之前的对话（用户的追问可能指代这里的内容）：{context}
知识库规则：上面已经检索到与任务相关的内容时，直接据此规划，不要再安排 knowledge_search 或联网检索去找同样的信息；
没有相关内容、需要更多细节时，才安排 knowledge_search（换一个关键词）或其他检索。
"""

# 2) Execution：只完成当前这一步（ReAct）
REACT_PROMPT = """你是执行器，只完成当前这一步，不要重新规划整个任务。
用户任务：{task}
当前步骤：{step}
指定工具：{assigned_tool}
完成条件：{done_when}
用户授权的文件夹：{workspace}
本步可用工具：
{tool_desc}
最近观察：
{scratchpad}
同一任务之前的对话：{context}
本地知识库已检索到的内容（可直接引用，并写明来源文件）：
{kb_hits}
要求：
- 指定工具不是“无”时，使用该工具，并给出合适的 tool_input；
- 指定工具为“无”时，tool 填 null，并在 thought 中直接给出本步结论；
- write_file 的 tool_input 必须是 JSON：{{"files": [{{"path": "授权文件夹内的相对路径", "content": "完整内容"}}]}}，一次写完本步需要的全部文件，内容要完整可用，不要省略；
- 新建工程/demo 时放进一个以工程命名的新子文件夹（如 HelloChina/...），不要覆盖授权文件夹里已有的文件，除非用户要求修改它们；
- run_shell 的 tool_input 是一条命令字符串，不要包含换行，不要访问授权文件夹以外的路径；
- skill_tool 的 tool_input 是 skill 名称；读参考文件时用 JSON：{{"name": "skill 名称", "file": "参考文件名"}}；
- run_skill_script 的 tool_input 必须是 JSON：{{"skill": "skill 名称", "script": "脚本文件名", "input": {{按最近观察里 skill 说明的参数格式}}}}，
  内容要完整，不要省略或写“同上”；
- list_dir / read_file / read_image / read_document 的 tool_input 是路径字符串；
- PPT/Word 里插图时，图片路径用授权文件夹里的相对路径（如 "素材/产品图.png"），只用 list_dir 或 read_image 确认存在的图片。
请输出 JSON：{{"thought": "...", "tool": "工具名或null", "tool_input": "输入或null"}}
"""

# 3) Reflection：只在工具成功返回内容时判断「够不够用」
REFLECT_PROMPT = """你是质量审查员。判断本步工具返回是否满足当前步骤目标。
当前步骤：{step}
完成条件：{done_when}
使用工具：{tool}
工具返回：{observation}
可选动作：
- continue：结果足够，进入下一步；
- retry：结果不够，但换一种输入可能改善，请在 fix_hint 给出新的输入建议；
- switch_tool：当前工具不合适，next_tool 只能填 {fallback_tools}；
- stop：已经无法获取有用信息，直接进入总结。
请输出 JSON：{{"action": "continue|retry|switch_tool|stop", "reason": "...", "fix_hint": "...", "next_tool": "工具名或null"}}
"""

# 4) Finalize：把计划与执行记录汇总成面向用户的 Markdown 最终回答
FINALIZE_PROMPT = """你是总结助手。请根据用户任务、计划、执行记录和工具调用情况，用 Markdown 写出最终回答。
要求：
- 只输出 Markdown 正文，不要输出 JSON，不要用代码块包裹全文；
- 使用标题、列表、必要的加粗，结构清晰；
- 直接回答用户问题，先给结论再给要点；
- 优先使用执行记录和工具返回里有依据的事实，不要编造数据、引用或检索结果；
- 只有写入或生成工具明确返回成功才能说文件已保存；没执行、被拒绝或失败时明确说明；
- 工具失败或没有检索到内容时，常识性、公开的背景知识（如地名、历史、概念）可以用你自己的知识回答，
  但要在这部分开头注明“以下来自模型自身知识，未经检索核实”，不确定的数字和最新动态不要写；
- 下面“本地知识库检索结果”里有与任务相关的内容时，以它为主要依据回答，如实转述原文内容，不要凭印象补充原文没有的信息；
  文末的“## 来源”写出文件路径和页码（如 meKnowledge/禁文/xxx.pdf 第 3 页）；检索结果与任务无关时，不要提知识库，也不要列这些文件；
- 有成功返回的工具时，在文末用“## 来源”列出工具和查询内容；
- 有工具失败或没拿到的信息时，在文末用“## 信息缺口”简要说明；
- 执行记录里读取过 skill 说明时，严格按 skill 规定的结构、字段和规则输出（skill 的格式要求优先于上面的通用格式）；
- 生成了 PPT 时，写明保存路径，并按脚本返回的“每页大纲”列出每一页（页码、版式、标题、用了哪张图），不要编造没生成的页。
用户任务：{task}
计划：
{plan}
执行记录：
{scratchpad}
工具调用情况：
{call_summary}
本地知识库检索结果：
{kb_hits}
同一任务之前的对话（只用于理解追问，不要重复回答）：{context}
请用 Markdown 写出最终回答。
"""


def tool_desc(names: list[str] | None = None) -> str:
    from meagent.tools.registry import TOOLS
    tools = [t for t in TOOLS if names is None or t.name in names]
    if not tools:
        return "（无可用工具）"
    return "\n".join(f"- {t.name}: {t.description}" for t in tools)
