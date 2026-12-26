"""
records.py —— 调用记录与工具入参整理（前端「调用记录」里展示的每一行）
"""
from __future__ import annotations
import json
import time
from typing import Any

from meagent.agent.llm import estimate_cost, usage_of
from meagent.agent.policy import DELIVERY_TOOLS, FILE_TOOLS, classify_output
from meagent.agent.state import AgentState
from meagent.tools import workspace


def _parse_json(text: str):
    """容错解析 LLM 的 JSON 输出（截取首个 { 或 [ 到末尾）。"""
    try:
        return json.loads(text)
    except Exception:
        for a, b in (("[", "]"), ("{", "}")):
            i, j = text.find(a), text.rfind(b)
            if i != -1 and j != -1:
                try:
                    return json.loads(text[i:j + 1])
                except Exception:
                    pass
        return None


# 会改动本地环境的工具：执行前必须经过人工审批。
APPROVAL_TOOLS = (*DELIVERY_TOOLS, "run_shell")
READ_CACHE_PREFIXES = ("read_file|", "read_image|", "read_document|", "list_dir|")


def _tool_args(tool_name: str, tool_input: Any) -> dict:
    if tool_name == "skill_tool":
        data = tool_input if isinstance(tool_input, dict) else _parse_json(str(tool_input or ""))
        if isinstance(data, dict):
            return {"name": str(data.get("name") or data.get("skill") or ""), "file": str(data.get("file") or "")}
        return {"name": str(tool_input or "").strip(), "file": ""}
    return workspace.args_of(tool_name, tool_input)


def _display_input(tool_name: str, args: Any) -> Any:
    """调用记录里展示的入参：命令只显示命令本身，写文件不把整段内容塞进记录。"""
    if tool_name == "run_shell" and isinstance(args, dict):
        return args.get("command", "")
    if tool_name == "write_file" and isinstance(args, dict):
        return "；".join(f"{f.get('path', '')}（{len(str(f.get('content', '')))} 字符）"
                        for f in args.get("files") or [])
    if tool_name == "run_skill_script" and isinstance(args, dict):
        data = args.get("input") if isinstance(args.get("input"), dict) else {}
        if args.get("script") == "make_pptx.py":
            slides = data.get("slides") if isinstance(data.get("slides"), list) else []
            images = sum(1 for s in slides if isinstance(s, dict) and s.get("image"))
            return (f"{args.get('skill', '')}/make_pptx.py → {data.get('path', '')}"
                    f"（{len(slides) + bool(data.get('title'))} 页，{images} 张图）")
        size = len(json.dumps(args.get("input") or {}, ensure_ascii=False))
        return f"{args.get('skill', '')}/{args.get('script', '')}（参数 {size} 字符）"
    return args


def _stringify_input(tool_input: Any) -> str:
    if isinstance(tool_input, (dict, list)):
        return json.dumps(tool_input, ensure_ascii=False)
    return str(tool_input or "")


def _step_goal(step: Any) -> str:
    if isinstance(step, dict):
        return str(step.get("goal") or "")
    return str(step or "")


def _step_label(step: Any) -> str:
    """前端和提示词里展示的一行步骤文字。"""
    if not isinstance(step, dict):
        return str(step or "")
    goal = _step_goal(step)
    return f"{goal}（工具：{step['tool']}）" if step.get("tool") else goal


def _empty_reason(category: str, name: str, output: str) -> str:
    text = (output or "").strip()
    if not text:
        return "调用已发出，但没有返回内容。"
    if text.startswith("知识库无相关内容"):
        return "本地知识库没有匹配内容。常见原因是记忆库为空，或查询词与已存内容对不上。"
    if text.startswith("[用户拒绝执行 "):
        return text
    if classify_output(name, text) != "ok":
        return text
    return ""


def _call_record(category: str, name: str, tool_input: Any, output: str, step: str = "", note: str = "") -> dict:
    reason = _empty_reason(category, name, output)
    return {
        "category": category,
        "name": name,
        "input": _stringify_input(tool_input),
        "output": output or "",
        "ok": not bool(reason),
        "empty_reason": reason,
        "note": note,
        "step": step,
        "at": time.time(),
    }


def _skip_record(category: str, name: str, tool_input: Any, reason: str, step: str) -> dict:
    record = _call_record(category, name, tool_input, "", step)
    record["ok"] = False
    record["empty_reason"] = reason
    return record


def _append_calls(state: AgentState, records: list[dict]) -> list[dict]:
    return list(state.get("call_log") or []) + records


def _add_usage(record: dict, resp) -> None:
    tokens_in, tokens_out = usage_of(resp)
    if tokens_in or tokens_out:
        record.update(tokens_in=tokens_in, tokens_out=tokens_out,
                      cost=estimate_cost(record["model"], tokens_in, tokens_out))


def _tool_category(tool_name: str) -> str:
    if tool_name == "knowledge_search":
        return "knowledge"
    if tool_name == "skill_tool":
        return "skill"
    if tool_name in FILE_TOOLS:
        return "file"
    return "tool"
