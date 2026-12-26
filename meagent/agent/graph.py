"""
graph.py —— LangGraph 编排核心
作用：用 StateGraph 把四大机制串成闭环：
  retrieve_memory → plan → execute(ReAct)
    → 若要写文件 / 执行命令且需要询问: approve_write(interrupt 等人审批) → reflect
    → 否则直接 reflect
    → continue: advance
    → retry / switch_tool 且未超重试上限: 回到 execute
    → stop 或超过 max_steps: finalize
  advance → 计划未完成: execute / 计划完成或超步数: finalize → END

关键设计：
  - plan 前按规则筛选可用工具（policy.py），计划是 [{id, goal, tool, done_when}]，并经代码校验。
  - execute 只能调用当前步骤指定的工具；同样的「工具 + 入参」不重复调用；
    工具确认不可用后记入 tool_health，后续步骤直接跳过。
  - reflect 规则优先：失败/为空/跳过由代码判断，只有检索工具成功返回时才调用模型判断够不够用。
  - retry_count 在 retry / switch_tool 时加一，advance 进入下一步时清零。
  - max_steps 限制 execute 次数，max_reflections 限制同一步骤的重试次数。
  - checkpoint=True 时使用 SQLite（settings.checkpoint_db），进程重启后仍可 get_state。
  - write_file / run_shell / run_skill_script 会改动本地环境：按任务的审批方式（每次询问 / 智能询问 / 全部允许）
    判断要不要问；要问时 execute 只登记 pending_write，approve_write 里 interrupt，
    调用方用同一 thread_id + Command(resume=...) 恢复。

可能面对的情况与微调：
  - 死循环：调小 max_steps / max_reflections，并依赖下面的终止判定。
  - 反思总失败：放宽阈值，或依赖 execute 读取 reflection.fix_hint 回灌修正。
  - 并行加速：用 Send API 做 map-reduce 扇出（见文末注释）。
"""
from __future__ import annotations
import functools
import re
import time
from typing import Any, Literal

from meagent.agent.runtime import (  # noqa: F401  collect_interrupts 等供 api / cli / 测试从 graph 导入
    END, START, AIMessage, HumanMessage, StateGraph, collect_interrupts, get_sqlite_checkpointer,
    interrupt, jsonable, pack_run_result, thread_config,
)
from meagent.agent.records import (
    APPROVAL_TOOLS, READ_CACHE_PREFIXES, _add_usage, _append_calls, _call_record, _display_input, _parse_json,
    _skip_record, _step_goal, _step_label, _stringify_input, _tool_args, _tool_category,
)

from meagent.agent.state import AgentState
from meagent.config import settings
from meagent.agent import streams
from meagent.agent.llm import build_llm, route_model
from meagent.agent.memory import memory
from meagent.agent.prompts import PLANNER_PROMPT, REACT_PROMPT, REFLECT_PROMPT, FINALIZE_PROMPT, tool_desc
from meagent.tools.skills import catalog as skill_catalog, list_skills, skill_empty_reason
from meagent.tools import workspace
from meagent.auth import users
from meagent.tools.registry import TOOLS, TOOLS_BY_NAME
from meagent.agent.policy import (
    FALLBACK_TOOL, RETRIEVAL_TOOLS, classify_output, cloud_answer_unusable, normalize_tool, sanitize_plan,
    tool_availability, unavailable_reason,
)

ALL_TOOL_NAMES = [t.name for t in TOOLS]

def _reached_max_steps(state: AgentState) -> bool:
    """execute 次数达到上限后必须停，避免反思失败或计划过长时无限循环。"""
    return state.get("loop_count", 0) >= settings.max_steps


def _invoke_tool(tool_name: str, tool_input: Any) -> str:
    try:
        if tool_name in ("write_file", "skill_tool", "run_skill_script"):
            return TOOLS_BY_NAME[tool_name].invoke(_tool_args(tool_name, tool_input))
        if tool_name == "run_shell":
            return TOOLS_BY_NAME[tool_name].invoke(_tool_args(tool_name, tool_input)["command"])
        return TOOLS_BY_NAME[tool_name].invoke(tool_input)
    except Exception as e:  # 工具兜底：错误交给反思处理
        return f"[工具异常] {e}"


def _stream_llm(llm, prompt: str, record: dict, on_delta) -> str:
    """边生成边把文字交给 on_delta；不支持流式的模型（离线模拟）一次性交出。"""
    if not hasattr(llm, "stream"):
        resp = llm.invoke([HumanMessage(content=prompt)])
        _add_usage(record, resp)
        on_delta(resp.content or "")
        return resp.content or ""
    parts, usage = [], None
    for chunk in llm.stream([HumanMessage(content=prompt)]):
        text = chunk.content if isinstance(chunk.content, str) else ""
        if text:
            parts.append(text)
            on_delta(text)
        if getattr(chunk, "usage_metadata", None):
            usage = chunk
    if usage is not None:
        _add_usage(record, usage)
    return "".join(parts)


def _ask_llm(state: AgentState, stage: str, prompt: str, model: str | None = None,
             step: str = "", raise_errors: bool = True, on_delta=None) -> tuple[str, list[dict]]:
    """调用大模型并登记一条 llm_calls 记录，返回（回复文本，新的 llm_calls 列表）。给了 on_delta 时流式生成。"""
    llm = build_llm(model)
    record = {
        "stage": stage,
        "model": "mock" if llm.__class__.__name__ == "_MockLLM"
        else getattr(llm, "model_name", None) or model or settings.agent_model,
        "step": step,
        "ok": True,
        "error": "",
        "at": time.time(),
    }
    started = time.perf_counter()
    try:
        if on_delta:
            content = _stream_llm(llm, prompt, record, on_delta)
        else:
            resp = llm.invoke([HumanMessage(content=prompt)])
            content = resp.content or ""
            _add_usage(record, resp)
    except Exception as e:
        content = ""
        record["ok"], record["error"] = False, str(e)[:200]
        if raise_errors:
            raise
    finally:
        record["ms"] = int((time.perf_counter() - started) * 1000)
    return content, list(state.get("llm_calls") or []) + [record]


def _ask_object(state: AgentState, stage: str, prompt: str, step: str, valid) -> tuple[dict | None, list[dict]]:
    """模型格式不对时修正一次，不凭空猜工具参数。"""
    llm_calls = list(state.get("llm_calls") or [])
    for i in range(2):
        fix = "\n上一次响应的格式无效。请按要求只返回一个带完整字段的 JSON 对象，不要返回数组。" if i else ""
        content, llm_calls = _ask_llm({**state, "llm_calls": llm_calls}, stage, prompt + fix, step=step,
                                      raise_errors=not _local_possible(state))
        if _cloud_failed(llm_calls):
            break
        data = _parse_json(content)
        if isinstance(data, dict) and valid(data):
            return data, llm_calls
    return None, llm_calls


# ---------- 节点 1：长期记忆检索 ----------
def retrieve_memory(state: AgentState) -> dict:
    hits = memory.search(_memory_user(), state["task"], k=3)
    knowledge_output = "；".join(hits) if hits else ""
    knowledge_record = _call_record(
        "knowledge",
        "memory.search",
        state.get("task", ""),
        knowledge_output,
        "retrieve_memory",
    )
    if not hits:
        knowledge_record["ok"] = False
        knowledge_record["empty_reason"] = "长期记忆库为空，或没有与当前任务匹配的内容。"
    skills = list_skills()
    if skills:
        skill_record = _call_record(
            "skill",
            "list_skills",
            "./skills",
            "；".join(item["name"] for item in skills),
            "retrieve_memory",
        )
    else:
        skill_record = _call_record("skill", "list_skills", "./skills", "", "retrieve_memory")
        skill_record["ok"] = False
        skill_record["empty_reason"] = skill_empty_reason()
    # 知识库自动检索：用户有可读的知识库文件时，每个任务先检索一次，命中的片段直接交给规划、执行和汇总，
    # 不再依赖模型“想到要调用 knowledge_search”（模型经常直接回答或改去联网搜索）。
    kb_record, kb_hits, hit_list, local_reason = _auto_kb_search(state.get("task", ""))
    kb_strong = any(h.get("relevance", 1.0) >= _strong_relevance() for h in hit_list)
    if not _cloud_enabled():
        # 关闭了云端模型：不规划、不调用工具，整个任务交给本地模型；只有强相关的片段才按原文回答
        local_reason = CLOUD_OFF_REASON
        hit_list = [h for h in hit_list if h.get("relevance", 1.0) >= _strong_relevance()]
    if local_reason or kb_strong:  # 可能要本地模型回答：趁云端模型规划时在后台把它准备好
        from meagent.agent import local_llm
        local_llm.warm_up()
    # 新任务从 retrieve_memory 开始，这里重置调用记录，避免沿用上一次残留。
    return {"long_mem": hits, "kb_hits": kb_hits, "kb_hit_list": hit_list, "local_reason": local_reason,
            "local_only": bool(local_reason),
            "kb_strong": kb_strong,
            "call_log": [knowledge_record, skill_record] + ([kb_record] if kb_record else []), "llm_calls": []}


def _auto_kb_search(task: str) -> tuple[dict | None, str, list[dict], str]:
    """返回（调用记录，可以给云端模型看的片段文本，全部片段，改由本地模型回答的原因）。"""
    from meagent.kb import core as kb
    from meagent.agent import local_llm
    if _kb_count() <= 0:
        return None, "", [], ""
    try:
        hits = kb.search(users.current(), task, k=5)
    except Exception as e:
        record = _call_record("knowledge", "kb.auto_search", task, "", "retrieve_memory")
        record["ok"] = False
        record["empty_reason"] = f"知识库检索失败：{e}"[:200]
        return record, "", [], ""
    found = len(hits)
    hits, _ = kb.relevant(hits)
    if not _cloud_enabled():  # 不会发给云端，仅本地处理的文件夹也可以用
        record = _call_record("knowledge", "kb.auto_search", task, kb.format_hits(hits) if hits else "", "retrieve_memory")
        if not hits:
            record["ok"] = False
            record["empty_reason"] = "知识库里没有找到与任务相关的内容。"
        return record, "", hits, ""
    safe, hidden = kb.cloud_safe(hits)
    local_reason = ""
    hidden_strong = any(h.get("relevance", 1.0) >= kb.strong_relevance() for h in hits if h not in safe)
    if hidden_strong and local_llm.available():
        # 命中仅本地处理的文件夹：片段一律不发给云端，整个任务交给本地模型
        local_reason = "命中了仅本地处理的文件夹，内容没有发给云端模型"
        text, cloud_text = kb.format_hits(hits), ""
    else:
        text = cloud_text = kb.format_hits(safe) if safe else ""
        if hidden:
            text += f"\n（另有 {hidden} 条来自仅本地处理的文件夹，不发给云端模型，已省略）"
        hits = safe
    record = _call_record("knowledge", "kb.auto_search", task, text, "retrieve_memory")
    if not hits:
        record["ok"] = False
        record["empty_reason"] = (f"检索到 {found} 个片段，但与任务的相关度都太低，没有交给模型。" if found
                                  else "知识库里没有找到与任务相关的内容。")
    return record, cloud_text, hits, local_reason


def _strong_relevance() -> float:
    from meagent.kb import core as kb
    return kb.strong_relevance()


CLOUD_OFF_REASON = "已关闭云端模型"


def _cloud_enabled() -> bool:
    from meagent import modelconfig
    return modelconfig.cloud_enabled()


def _local_possible(state: AgentState) -> bool:
    from meagent.agent import local_llm
    return bool(state.get("kb_hit_list")) and local_llm.available()


def _cloud_failed(llm_calls: list[dict]) -> str:
    last = llm_calls[-1] if llm_calls else {}
    return "" if last.get("ok", True) else f"云端模型报错：{last.get('error', '')[:80]}"


# ---------- 本地模型回答（仅本地处理的文件夹，或云端模型兜底） ----------
def _local_answer_streaming(state: AgentState, reason: str) -> tuple[str, dict]:
    from meagent.agent import local_llm
    sid = state.get("stream_id")
    streams.reset(sid, f"> 改由本地模型根据知识库原文整理（{reason}），大约需要半分钟…\n\n")
    return local_llm.answer(state.get("task", ""), state.get("kb_hit_list") or [], reason,
                            on_delta=(lambda d: streams.push(sid, d)) if sid else None)


def _local_chat_streaming(state: AgentState) -> tuple[str, dict]:
    from meagent.agent import local_llm
    sid = state.get("stream_id")
    streams.reset(sid, "> 已关闭云端模型，由本地模型回答，大约需要半分钟…\n\n")
    return local_llm.chat(state.get("task", ""), state.get("context") or "",
                          on_delta=(lambda d: streams.push(sid, d)) if sid else None)


def local_answer(state: AgentState) -> dict:
    reason = state.get("local_reason") or "云端模型没有给出可用的回答"
    if reason == CLOUD_OFF_REASON and not state.get("kb_hit_list"):
        content, record = _local_chat_streaming(state)
    else:
        content, record = _local_answer_streaming(state, reason)
    if not state.get("local_only"):
        _remember_preference(state.get("task", ""))
    return {"messages": [AIMessage(content=content)], "done": True,
            "llm_calls": list(state.get("llm_calls") or []) + [record]}


def route_after_retrieve(state: AgentState) -> Literal["plan", "local_answer"]:
    return "local_answer" if state.get("local_reason") else "plan"


def route_after_plan(state: AgentState) -> Literal["execute", "local_answer"]:
    return "local_answer" if state.get("local_reason") else "execute"


# ---------- 节点 2：规划（Plan-and-Execute） ----------
def plan(state: AgentState) -> dict:
    task = state["task"]
    usable_skills = list_skills()
    available, unavailable = tool_availability(
        task, _kb_count(), len(usable_skills), ALL_TOOL_NAMES,
        grants=workspace.active_grants(),
        local_tools=users.current() is None or users.is_admin(users.current()),
        script_count=sum(len(s["scripts"]) for s in usable_skills),
        shell_available=workspace.shell_available() if workspace.active_grants() else True,
    )
    prompt = PLANNER_PROMPT.format(
        tool_desc=tool_desc(available),
        skills=skill_catalog() if "skill_tool" in available else "（无）",
        max_steps=settings.max_plan_steps,
        task=task,
        long_mem=state.get("long_mem", []),
        kb_hits=state.get("kb_hits") or "（没有检索到，或当前用户没有知识库权限）",
        context=state.get("context") or "（无）",
    )
    content, llm_calls = _ask_llm(state, "plan", prompt, route_model(task), raise_errors=not _local_possible(state))
    if _cloud_failed(llm_calls):
        return {"local_reason": _cloud_failed(llm_calls), "llm_calls": llm_calls, "plan": [], "done": True}
    steps, dropped = sanitize_plan(_parse_json(content), task, available, ALL_TOOL_NAMES)
    lines = [f"可用：{'、'.join(available) or '无'}"]
    if unavailable:
        lines.append("不可用：" + "；".join(f"{k}（{v}）" for k, v in unavailable.items()))
    if dropped:
        lines.append("已从计划中去掉：" + "；".join(dropped))
    policy_record = _call_record("tool", "规划前工具检查", task, "\n".join(lines), "plan")
    gaps = [entry for entry in dropped if "步上限" in entry]
    # 新任务开始时把循环计数和工具状态清零，避免沿用上一次 checkpoint 里的旧值。
    return {
        "plan": steps,
        "step_index": 0,
        "retry_count": 0,
        "loop_count": 0,
        "pending_write": {},
        "allowed_tools": available,
        "tool_health": {},
        "tool_cache": {},
        "step_tools": {},
        "last_outcome": {},
        "reflection": {},
        "scratchpad": [f"[规划] 下列步骤未执行：{'；'.join(gaps)}"] if gaps else [],
        "call_log": _append_calls(state, [policy_record]),
        "llm_calls": llm_calls,
        "done": False,
    }


# ---------- 节点 3：执行（ReAct 一步） ----------
def _target_tool(state: AgentState, step: dict) -> str | None:
    """本次执行要用的工具：默认是计划指定的工具，反思要求换工具时改用 next_tool。"""
    reflection = state.get("reflection") or {}
    if state.get("retry_count", 0) > 0 and reflection.get("action") in ("switch_tool", "retry"):
        next_tool = reflection.get("next_tool")
        if next_tool in (state.get("allowed_tools") or []):
            return next_tool
    return step.get("tool") if isinstance(step, dict) else None


def _skip_step(state: AgentState, step: dict, tool: str, reason: str, loop_count: int) -> dict:
    label = _step_label(step)
    record = _skip_record(_tool_category(tool), tool, _step_goal(step), reason, label)
    return {
        "scratchpad": state.get("scratchpad", []) + [f"[{label}] 未调用 {tool}：{reason}"],
        "loop_count": loop_count,
        "pending_write": {},
        "last_outcome": {"status": "skipped", "tool": tool, "step_id": step.get("id"), "observation": reason},
        "call_log": _append_calls(state, [record]),
    }


def _valid_execution(decision: dict, target: str | None) -> bool:
    if not target:
        return isinstance(decision.get("thought"), str)
    value = decision.get("tool_input")
    if not value or value in ("null", "None"):
        return False
    if target in APPROVAL_TOOLS and normalize_tool(decision.get("tool")) != target:
        return False
    if target in ("write_file", "run_skill_script"):
        value = _parse_json(value) if isinstance(value, str) else value
        return isinstance(value, dict) or (target == "write_file" and isinstance(value, list))
    return isinstance(value, (str, dict))


def execute(state: AgentState) -> dict:
    i = state.get("step_index", 0)
    plan = state.get("plan", [])
    loop_count = state.get("loop_count", 0) + 1  # 每进入一次 execute 记一步，供 max_steps 判断
    if i >= len(plan):
        return {"done": True, "loop_count": loop_count, "pending_write": {}}
    step = plan[i] if isinstance(plan[i], dict) else {"id": f"s{i + 1}", "goal": str(plan[i]), "tool": None}
    step_id = step.get("id") or f"s{i + 1}"
    label = _step_label(step)
    goal = _step_goal(step)
    target = _target_tool(state, step)
    health = state.get("tool_health") or {}
    used = list((state.get("step_tools") or {}).get(step_id, []))

    # 硬规则先于模型：已确认不可用的工具、本步调用次数已满，都不再调用。
    if target and target in health:
        return _skip_step(state, step, target, f"本次任务中 {target} 已不可用（{health[target]}），跳过调用。", loop_count)
    if target and len(used) >= settings.max_tool_calls_per_step:
        return _skip_step(state, step, target, f"本步已调用 {len(used)} 次工具，达到上限。", loop_count)

    prompt = REACT_PROMPT.format(
        task=state.get("task", ""),
        step=goal,
        assigned_tool=target or "无",
        done_when=step.get("done_when") or "完成本步目标",
        tool_desc=tool_desc([target]) if target else "（本步不调用工具）",
        workspace=workspace.describe(),
        context=state.get("context") or "（无）",
        kb_hits=state.get("kb_hits") or "（无）",
        scratchpad=state.get("scratchpad", [])[-5:],
    )
    # 重试时把上一轮反思给出的修正建议回灌给执行器，否则重试只是原样再跑一遍。
    retry_count = state.get("retry_count", 0)
    reflection = state.get("reflection") or {}
    if retry_count > 0:
        prompt += (
            f"\n这是当前步骤的第 {retry_count} 次重试。"
            f"上次原因：{reflection.get('reason', '')}。"
            f"修正建议：{reflection.get('fix_hint') or '请调整输入后再试。'}"
        )
    decision, llm_calls = _ask_object(
        state, "execute", prompt, label,
        lambda d: _valid_execution(d, target),
    )
    if _cloud_failed(llm_calls):
        return {"local_reason": _cloud_failed(llm_calls), "llm_calls": llm_calls, "loop_count": loop_count,
                "pending_write": {}, "done": True}
    if decision is None:
        message = "模型两次未返回有效执行参数，未调用工具。"
        return {**_skip_step(state, step, target or "模型执行", message, loop_count), "llm_calls": llm_calls}
    chosen = normalize_tool(decision.get("tool"))
    tool_input = decision.get("tool_input") or ""

    # 本步不需要工具：直接采用执行器的结论，不产生调用记录。
    if not target:
        observation = decision.get("thought") or "（本步无需工具，直接推理）"
        return {
            "scratchpad": state.get("scratchpad", []) + [f"[{label}] {observation}"],
            "loop_count": loop_count,
            "pending_write": {},
            "last_outcome": {"status": "no_tool", "tool": None, "step_id": step_id, "observation": observation},
            "llm_calls": llm_calls,
        }

    note = f"执行器选择了 {chosen}，已按计划改用 {target}。" if chosen and chosen != target else ""
    if retry_count > 0 and reflection.get("action") == "retry":
        note = f"审查认为结果不够，重试：{reflection.get('fix_hint') or reflection.get('reason') or '调整输入'}"
    elif target != step.get("tool"):
        note = f"{step.get('tool')} 没有拿到结果，按规则改用 {target}。"
    step_tools = dict(state.get("step_tools") or {})
    step_tools[step_id] = used + [target]

    # write_file / run_shell / run_skill_script 会改动本地环境，按任务的审批方式决定是否先停下来等人审批。
    # 这里只登记请求，不调用 interrupt：LangGraph 恢复时会从被中断节点的开头重跑，
    # 审批节点里不能再调用一次 LLM。
    if target in APPROVAL_TOOLS:
        parsed = _tool_args(target, tool_input)
        shown = _display_input(target, parsed)
        try:
            extra = workspace.prepare(target, parsed)
        except workspace.WorkspaceError as e:
            # 请求本身越界或不合法：不打扰用户审批，直接当作失败交给反思。
            observation = f"[{target} 错误] {e}"
            record = _call_record(_tool_category(target), target, shown, observation, label, "未进入审批：请求没有通过范围检查。")
            return {
                "scratchpad": state.get("scratchpad", []) + [f"[{label}] {observation}"],
                "loop_count": loop_count,
                "pending_write": {},
                "step_tools": step_tools,
                "last_outcome": {"status": "invalid_input", "tool": target, "step_id": step_id, "observation": observation},
                "call_log": _append_calls(state, [record]),
                "llm_calls": llm_calls,
            }
        ask, why = workspace.needs_approval(target, parsed, extra)
        if not ask:
            # 任务设置为全部允许，或智能询问判断为低风险：不暂停，直接执行。
            observation = str(_invoke_tool(target, parsed) or "")
            status = classify_output(target, observation)
            cache = {k: v for k, v in (state.get("tool_cache") or {}).items()
                     if not k.startswith(READ_CACHE_PREFIXES)}
            record = _call_record(_tool_category(target), target, shown, observation, label, f"未询问：{why}")
            return {
                "scratchpad": state.get("scratchpad", []) + [f"[{label}] {observation}"],
                "loop_count": loop_count,
                "pending_write": {},
                "tool_cache": cache,
                "step_tools": step_tools,
                "last_outcome": {"status": status, "tool": target, "step_id": step_id, "observation": observation},
                "call_log": _append_calls(state, [record]),
                "llm_calls": llm_calls,
            }
        pending_record = _skip_record(
            _tool_category(target), target, shown,
            f"{target} 需要人工审批，批准前不会执行，因此暂无返回。", label,
        )
        return {
            "loop_count": loop_count,
            "step_tools": step_tools,
            "pending_write": {
                "type": "tool_approval",
                "tool": target,
                "tool_input": tool_input,
                "parsed_input": parsed,
                "step": label,
                "step_id": step_id,
                "thought": decision.get("thought") or "",
                "approval_reason": why,
                **extra,
            },
            "call_log": _append_calls(state, [pending_record]),
            "llm_calls": llm_calls,
        }

    cache = dict(state.get("tool_cache") or {})
    cache_key = f"{target}|{_stringify_input(tool_input).strip()}"
    if cache_key in cache:
        observation = cache[cache_key]
        note = (note + " " if note else "") + "与之前相同的调用，复用上次结果，没有重复请求。"
    else:
        observation = str(_invoke_tool(target, tool_input) or "")
    status = classify_output(target, observation)
    if status == "ok":
        cache[cache_key] = observation
    health = dict(health)
    reason = unavailable_reason(target, status, observation)
    if reason:
        health[target] = reason
    record = _call_record(_tool_category(target), target, tool_input, observation, label, note)
    return {
        "scratchpad": state.get("scratchpad", []) + [f"[{label}] {observation}"],
        "loop_count": loop_count,
        "pending_write": {},
        "tool_cache": cache,
        "tool_health": health,
        "step_tools": step_tools,
        "last_outcome": {"status": status, "tool": target, "step_id": step_id, "observation": observation},
        "call_log": _append_calls(state, [record]),
        "llm_calls": llm_calls,
    }


# ---------- 节点 3b：write_file / run_shell / run_skill_script 人工审批 ----------
def approve_write(state: AgentState) -> dict:
    pending = state.get("pending_write") or {}
    if interrupt is None:
        raise RuntimeError("当前环境不支持 interrupt，无法审批")
    # 第一次到达这里会暂停，并把 pending 内容返回给调用方。
    # 恢复时本节点从头执行，interrupt() 直接返回 Command(resume=...) 传入的值。
    decision = interrupt(pending)
    approved = False
    if isinstance(decision, dict):
        approved = bool(decision.get("approved"))
    else:
        approved = bool(decision)
    tool = pending.get("tool") or "write_file"
    step = pending.get("step") or "等待审批的操作"
    write_input = pending.get("parsed_input") or pending.get("tool_input")
    cache = dict(state.get("tool_cache") or {})
    if approved:
        try:
            current = workspace.prepare(tool, write_input)
            if tool == "write_file" and current.get("files") != pending.get("files"):
                raise workspace.WorkspaceError("写入目标已变化，请重新发起任务并确认")
            observation = str(_invoke_tool(tool, write_input) or "")
        except workspace.WorkspaceError as e:
            observation = f"[{tool} 错误] {e}"
        status = classify_output(tool, observation)
        # 文件或环境可能已被改动，之前缓存的读取结果不能再复用。
        cache = {k: v for k, v in cache.items() if not k.startswith(READ_CACHE_PREFIXES)}
    else:
        observation = f"[用户拒绝执行 {tool}]"
        status = "rejected"
    record = _call_record(_tool_category(tool), tool, _display_input(tool, write_input), observation, step)
    scratch = state.get("scratchpad", []) + [f"[{step}] {observation}"]
    return {
        "scratchpad": scratch,
        "pending_write": {},
        "tool_cache": cache,
        "last_outcome": {
            "status": status, "tool": tool,
            "step_id": pending.get("step_id"), "observation": observation,
        },
        "call_log": _append_calls(state, [record]),
    }


def route_after_execute(state: AgentState) -> Literal["approve_write", "reflect", "local_answer"]:
    if state.get("local_reason"):
        return "local_answer"
    if state.get("pending_write"):
        return "approve_write"
    return "reflect"


# ---------- 节点 4：反思（Reflexion） ----------
def _fallback_for(state: AgentState, tool: str | None, step_id: str) -> str | None:
    """检索失败时可改用的工具：必须本次可用、未被标记不可用、本步还没用过。"""
    candidate = FALLBACK_TOOL.get(tool or "")
    if not candidate:
        return None
    if candidate not in (state.get("allowed_tools") or []):
        return None
    if candidate in (state.get("tool_health") or {}):
        return None
    if candidate in (state.get("step_tools") or {}).get(step_id, []):
        return None
    return candidate


def _llm_reflect(state: AgentState, step: dict, outcome: dict, fallback: str | None) -> tuple[dict, list[dict]]:
    prompt = REFLECT_PROMPT.format(
        step=_step_goal(step),
        done_when=step.get("done_when") or "完成本步目标",
        tool=outcome.get("tool") or "无",
        observation=outcome.get("observation") or "",
        fallback_tools=fallback or "无可换工具",
    )
    res, llm_calls = _ask_object(
        state, "reflect", prompt, _step_label(step),
        lambda d: d.get("action") in ("continue", "retry", "switch_tool", "stop")
        or isinstance(d.get("pass"), bool),
    )
    if res is None:
        return {"action": "continue", "reason": "没有收到有效的审查结果，保留工具实际返回。",
                "fix_hint": "", "next_tool": None, "by": "rule"}, llm_calls
    action = res.get("action")
    if action not in ("continue", "retry", "switch_tool", "stop"):
        action = "continue" if res.get("pass", True) else "retry"
    next_tool = normalize_tool(res.get("next_tool"))
    if action == "switch_tool" and next_tool != fallback:
        action, next_tool = "continue", None
    if action == "retry":
        next_tool = outcome.get("tool")  # 重试沿用刚才成功返回的工具，而不是回到计划里已失败的工具
    return {
        "action": action,
        "reason": res.get("reason") or "",
        "fix_hint": res.get("fix_hint") or "",
        "next_tool": next_tool if action in ("switch_tool", "retry") else None,
        "by": "llm",
    }, llm_calls


def reflect(state: AgentState) -> dict:
    i = state.get("step_index", 0)
    plan = state.get("plan", [])
    step = plan[i] if i < len(plan) and isinstance(plan[i], dict) else {"goal": _step_goal(plan[i]) if i < len(plan) else "完成"}
    outcome = state.get("last_outcome") or {}
    status = outcome.get("status")
    tool = outcome.get("tool")
    step_id = step.get("id") or f"s{i + 1}"
    used = (state.get("step_tools") or {}).get(step_id, [])
    retries_left = (
        state.get("retry_count", 0) < settings.max_reflections
        and len(used) < settings.max_tool_calls_per_step
        and settings.max_steps - state.get("loop_count", 0) > max(0, len(plan) - i - 1)
    )
    fallback = _fallback_for(state, tool, step_id) if retries_left else None

    llm_calls = None
    # 规则优先：失败、为空、跳过、被拒绝都不需要模型判断。
    if status in ("error", "empty", "skipped", "invalid_input"):
        if fallback:
            res = {"action": "switch_tool", "next_tool": fallback, "by": "rule",
                   "reason": f"{tool} 没有拿到结果，改用 {fallback}。", "fix_hint": ""}
        elif retries_left and (status == "invalid_input" or (
            status in ("error", "empty") and tool in (
                "list_dir", "read_file", "read_document", "read_image", "skill_tool", "knowledge_search",
            ) and tool not in (state.get("tool_health") or {})
        )):
            res = {"action": "retry", "next_tool": tool, "by": "rule",
                   "reason": str(outcome.get("observation") or "没有可用内容")[:400],
                   "fix_hint": "根据错误和已确认的资料，修正路径、名称、查询或参数；不要重复原来的错误输入。"}
        else:
            res = {"action": "continue", "next_tool": None, "by": "rule",
                   "reason": f"{tool or '本步'} 没有拿到结果，也没有可换的工具，进入下一步。", "fix_hint": ""}
    elif status == "ok" and tool in RETRIEVAL_TOOLS and retries_left:
        res, llm_calls = _llm_reflect(state, step, outcome, fallback)
    else:
        res = {"action": "continue", "next_tool": None, "by": "rule",
               "reason": "本步已完成。" if status != "rejected" else "用户拒绝写入，继续后续步骤。",
               "fix_hint": ""}
    updates: dict = {"reflection": res}
    if llm_calls is not None:
        updates["llm_calls"] = llm_calls
    if res["action"] in ("retry", "switch_tool"):
        updates["retry_count"] = state.get("retry_count", 0) + 1
    return updates


# ---------- 路由：反思之后去重试 / 下一步 / 强制结束 ----------
def route_after_reflect(state: AgentState) -> Literal["execute", "advance", "finalize"]:
    # 先看总步数：即使需要重试，也不能突破 max_steps。
    if _reached_max_steps(state):
        return "finalize"
    action = (state.get("reflection") or {}).get("action", "continue")
    if action == "stop":
        return "finalize"
    # retry / switch_tool 在 reflect 里已经检查过重试余量。
    if action in ("retry", "switch_tool"):
        return "execute"
    return "advance"


# ---------- 路由：推进之后去做下一步，或汇总结束 ----------
def route_after_advance(state: AgentState) -> Literal["execute", "finalize"]:
    if state.get("done") or _reached_max_steps(state):
        return "finalize"
    return "execute"


# ---------- 节点 5：推进步骤 ----------
def advance(state: AgentState) -> dict:
    i = state.get("step_index", 0) + 1
    done = i >= len(state.get("plan", []))
    # 进入下一步时清零重试计数和反思结果；loop_count 不清零，因为它统计的是整次任务的 execute 次数。
    return {"step_index": i, "retry_count": 0, "reflection": {}, "done": done}


# ---------- 节点 6：汇总 ----------
_SETUP_CALLS = {"memory.search", "list_skills", "规划前工具检查", "kb.auto_search"}


def _plan_calls(state: AgentState) -> list[dict]:
    return [c for c in (state.get("call_log") or []) if c.get("name") not in _SETUP_CALLS]


def _call_summary(state: AgentState) -> str:
    lines = []
    for c in _plan_calls(state):
        target = f"{c.get('name')}（{c.get('input') or '无入参'}）"
        if c.get("ok"):
            lines.append(f"- {target}：成功")
        else:
            lines.append(f"- {target}：没有结果，原因：{c.get('empty_reason') or '未知'}")
    return "\n".join(lines) or "（本次没有调用工具）"


def _fallback_markdown(state: AgentState) -> str:
    """模型汇总失败时，把任务、计划和执行记录整理成可读的 Markdown。"""
    parts = [f"## 任务\n\n{state.get('task') or ''}", "", "## 计划", ""]
    for i, step in enumerate(state.get("plan") or [], 1):
        parts.append(f"{i}. {_step_label(step)}")
    parts += ["", "## 执行记录", ""]
    scratch = state.get("scratchpad") or []
    if scratch:
        parts.extend(f"- {item}" for item in scratch)
    else:
        parts.append("- （无执行记录）")
    failed = [c for c in _plan_calls(state) if not c.get("ok")]
    if failed:
        parts += ["", "## 信息缺口", ""]
        parts.extend(f"- {c.get('name')}：{c.get('empty_reason')}" for c in failed)
    if _reached_max_steps(state) and not state.get("done"):
        parts += ["", f"> 已达到 max_steps={settings.max_steps}，提前结束"]
    return "\n".join(parts)


def finalize(state: AgentState) -> dict:
    fallback = _fallback_markdown(state)
    content = fallback
    prompt = FINALIZE_PROMPT.format(
        task=state.get("task", ""),
        plan="\n".join(f"- {_step_label(step)}" for step in (state.get("plan") or [])) or "（无）",
        scratchpad="\n".join(state.get("scratchpad") or []) or "（无）",
        call_summary=_call_summary(state),
        kb_hits=state.get("kb_hits") or "（无）",
        context=state.get("context") or "（无）",
    )
    sid = state.get("stream_id")
    drafted, llm_calls = _ask_llm(state, "finalize", prompt, raise_errors=False,
                                  on_delta=(lambda d: streams.push(sid, d)) if sid else None)
    if drafted.strip():
        content = drafted.strip()
    reason = _cloud_failed(llm_calls) or cloud_answer_unusable(drafted, bool(state.get("kb_hits") and state.get("kb_strong")))
    if reason and _local_possible(state):
        content, record = _local_answer_streaming(state, reason)
        llm_calls = llm_calls + [record]
    if _reached_max_steps(state) and not state.get("done") and "max_steps" not in content:
        content += f"\n\n> 已达到 max_steps={settings.max_steps}，提前结束"
    _remember_preference(state.get("task", ""))
    return {"messages": [AIMessage(content=content)], "llm_calls": llm_calls}


# ---------- 工具包：按固定步骤执行（不走自由规划） ----------
def route_start(state: AgentState) -> Literal["retrieve_memory", "run_toolkit"]:
    return "run_toolkit" if state.get("toolkit") else "retrieve_memory"


def _toolkit_choice(payload: dict) -> str:
    """分支要用户选择时暂停；恢复时 interrupt 返回 /resume 传入的 {"choice": 选项}。"""
    decision = interrupt(payload)
    return str((decision or {}).get("choice") or "") if isinstance(decision, dict) else ""


def run_toolkit(state: AgentState) -> dict:
    from meagent.customtool import runner, store
    from meagent.customtool.model import ToolkitError
    user, folder = users.current(), state.get("folder") or ""
    try:
        tk = store.get(state["toolkit"], user)
    except ToolkitError as e:
        return {"messages": [AIMessage(content=str(e))], "done": True,
                "call_log": _append_calls(state, [_call_record("toolkit", "工具包·检查", state["toolkit"], f"[工具包 错误] {e}")])}
    created = _prepare_toolkit_folder(tk, folder)
    missing = runner.preflight(tk, folder, user)
    if missing:
        lines = [f"工具包「{tk['name']}」还不能运行，缺少下面这些文件或文件夹："] + [f"- {m}" for m in missing]
        if not folder and any(s.get("input", {}).get("source") == "workspace" for s in tk["steps"]):
            lines.append("\n当前是普通对话，没有任务文件夹。请切换到包含这些文件的任务文件夹再发送（任务文件夹由管理员添加）。")
        else:
            if created:
                lines.append(f"\n已在任务文件夹里创建：{'、'.join(created)}，把要处理的文件放进去。")
            lines.append("\n补齐后重新发送即可。")
        content = "\n".join(lines)
        record = _call_record("toolkit", "工具包·运行前检查", tk["name"], "[工具包 错误] " + "；".join(missing))
        return {"messages": [AIMessage(content=content)], "done": True, "call_log": _append_calls(state, [record])}
    llm_calls = list(state.get("llm_calls") or [])

    def extract_llm(prompt: str) -> str:
        nonlocal llm_calls
        text, llm_calls = _ask_llm({**state, "llm_calls": llm_calls}, "toolkit_extract", prompt, raise_errors=False)
        return text

    # 关闭云端模型时按规则提取字段：本地小模型读不下整份文档，逐个文件调用也太慢
    result = runner.run(tk, folder, user, _toolkit_choice, state.get("task", ""),
                        llm=extract_llm if _cloud_enabled() else None, run_key=state.get("stream_id") or "")
    records = [_call_record("toolkit", r["name"], r["input"], r["output"]) for r in result["records"]]
    return {"plan": result["plan"], "toolkit_report": result["markdown"], "toolkit_prompt": result["analysis_prompt"],
            "toolkit_export": result["export"], "call_log": _append_calls(state, records), "llm_calls": llm_calls,
            "local_only": bool(result["local_only"])}


def _toolkit_grant(folder: str) -> dict | None:
    if not folder or (users.current() is not None and not users.is_admin(users.current())):
        return None
    grant = next((g for g in workspace.list_grants() if g["path"] == folder), None)
    return grant if grant and grant["mode"] == "readwrite" else None


def _prepare_toolkit_folder(tk: dict, folder: str) -> list[str]:
    """任务文件夹里创建「工具包同名」文件夹和工具包要读取的文件夹（已存在就不动）。"""
    from meagent.customtool import folders
    if not _toolkit_grant(folder):
        return []
    try:
        return folders.prepare(tk, folder)
    except (OSError, workspace.WorkspaceError):
        return []


def _save_toolkit_results(state: AgentState, content: str) -> str:
    """把最终结果写到「工具包同名/结果_月_日_时_分」，返回附在回答末尾的一句说明。"""
    from meagent.customtool import folders, runner, store
    folder = state.get("folder") or ""
    if not _toolkit_grant(folder):
        if folder and any(g["path"] == folder and g["mode"] == "read" for g in workspace.active_grants()):
            return "\n\n---\n\n> 当前任务文件夹为只读，结果未写入任务文件夹。"
        return ""
    user = users.current()
    try:
        tk = store.get(state["toolkit"], user)
        export = runner.export_path(user, state["toolkit_export"]) if state.get("toolkit_export") else ""
        where = folders.save_results(tk, folder, content, export)
    except Exception as e:  # noqa: BLE001  保存失败不影响回答
        return f"\n\n---\n\n> 结果没有保存到任务文件夹：{type(e).__name__}"
    files = "报告.md" + ("、异常清单.xlsx" if state.get("toolkit_export") else "")
    return f"\n\n---\n\n📁 结果已保存到任务文件夹：{where}/（{files}）"


def route_after_toolkit(state: AgentState) -> Literal["toolkit_answer", "__end__"]:
    return END if state.get("done") else "toolkit_answer"


def toolkit_answer(state: AgentState) -> dict:
    report, prompt = state.get("toolkit_report") or "", state.get("toolkit_prompt") or ""
    sid = state.get("stream_id")
    if sid:
        streams.push(sid, report)
    if not prompt:
        saved = _save_toolkit_results(state, report)
        if sid and saved:
            streams.push(sid, saved)
        return {"messages": [AIMessage(content=report + saved)], "done": True}
    head = "\n\n## 分析与建议\n\n"
    if sid:
        streams.push(sid, head)
    if _cloud_enabled():
        analysis, llm_calls = _ask_llm(state, "toolkit", prompt, raise_errors=False,
                                       on_delta=(lambda d: streams.push(sid, d)) if sid else None)
        why = "大模型暂时不可用"
    else:  # 报告太长，本地小模型读不下
        analysis, llm_calls = "", list(state.get("llm_calls") or [])
        why = "已关闭云端模型"
    if not analysis.strip():
        analysis = f"（{why}，没有生成分析。上面的核对结果由程序按规则算出，可以直接使用。）"
        if sid:
            streams.push(sid, analysis)
    content = report + head + analysis.strip()
    saved = _save_toolkit_results(state, content)
    if sid and saved:
        streams.push(sid, saved)
    return {"messages": [AIMessage(content=content + saved)], "llm_calls": llm_calls, "done": True}


def _in_folder_scope(fn):
    """节点运行时带上「谁在用、用哪个任务文件夹」：记忆只读这个用户的，文件工具只看这个任务的文件夹。"""
    @functools.wraps(fn)
    def wrapper(state: AgentState) -> dict:
        user = state.get("user") or None
        folder = state.get("folder") if user is None or users.is_admin(user) else ""
        with users.acting_as(user), workspace.owner(user["id"] if user else None), workspace.scope(folder):
            return fn(state)
    return wrapper


def _memory_user():
    user = users.current()
    return user["id"] if user else "default"


def _kb_count() -> int:
    from meagent.kb import core as kb
    try:
        return kb.readable_count(users.current())
    except Exception:
        return 0


_REMEMBER = re.compile(r"(?:请|帮我)?(?:记住|以后都?|今后都?)[:：，, ]*(.{2,200})")


def _remember_preference(task: str) -> None:
    """用户明确说“记住…/以后…”时，把这句话存成这个用户的长期偏好（跨任务共享）。"""
    user = users.current()
    match = _REMEMBER.search(task or "")
    if user and match:
        users.add_memory(user["id"], match.group(0).strip())


def build_graph(checkpoint: bool = True):
    g = StateGraph(AgentState)
    g.add_node("retrieve_memory", _in_folder_scope(retrieve_memory))
    g.add_node("plan", _in_folder_scope(plan))
    g.add_node("execute", _in_folder_scope(execute))
    g.add_node("approve_write", _in_folder_scope(approve_write))
    g.add_node("reflect", _in_folder_scope(reflect))
    g.add_node("advance", _in_folder_scope(advance))
    g.add_node("finalize", _in_folder_scope(finalize))
    g.add_node("local_answer", _in_folder_scope(local_answer))
    g.add_node("run_toolkit", _in_folder_scope(run_toolkit))
    g.add_node("toolkit_answer", _in_folder_scope(toolkit_answer))

    # 选了工具包：按工具包的固定步骤执行；否则走记忆检索 → 规划的自由流程。
    g.add_conditional_edges(START, route_start, {"retrieve_memory": "retrieve_memory", "run_toolkit": "run_toolkit"})
    g.add_conditional_edges("run_toolkit", route_after_toolkit, {"toolkit_answer": "toolkit_answer", END: END})
    g.add_edge("toolkit_answer", END)
    # 命中仅本地处理的文件夹 → 本地模型；云端模型在规划、执行时报错 → 本地模型兜底
    g.add_conditional_edges("retrieve_memory", route_after_retrieve, {"plan": "plan", "local_answer": "local_answer"})
    g.add_conditional_edges("plan", route_after_plan, {"execute": "execute", "local_answer": "local_answer"})
    # execute 若登记了待审批的操作，先去审批节点；否则进入反思。
    g.add_conditional_edges(
        "execute",
        route_after_execute,
        {"approve_write": "approve_write", "reflect": "reflect", "local_answer": "local_answer"},
    )
    g.add_edge("approve_write", "reflect")
    # 反思之后只有三条真实出路：重试 execute、进入 advance、或因超步数直接 finalize。
    g.add_conditional_edges(
        "reflect",
        route_after_reflect,
        {"execute": "execute", "advance": "advance", "finalize": "finalize"},
    )
    # 推进一步后：计划做完或步数耗尽 → finalize；否则回到 execute 做下一步。
    g.add_conditional_edges(
        "advance",
        route_after_advance,
        {"execute": "execute", "finalize": "finalize"},
    )
    g.add_edge("finalize", END)
    g.add_edge("local_answer", END)

    # checkpoint=True：SQLite 持久化。interrupt 必须配合 checkpointer + thread_id 才能恢复。
    saver = get_sqlite_checkpointer() if checkpoint else None
    return g.compile(checkpointer=saver)


# 说明：如需「多 Agent 并行/扇出」，可将 execute 替换为 Send 动态分发：
#   from langgraph.types import Send
#   def fanout(state): return [Send("execute", {**state, "step_index": k}) for k in range(len(state["plan"]))]
#   g.add_conditional_edges("plan", fanout, ["execute"])  # 并行执行各步骤后再汇总
