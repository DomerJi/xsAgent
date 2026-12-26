"""
wizard.py —— 创建向导：用一句话描述想做的流程，大模型参考样例文件生成工具包配置草稿
  1. 看样例：任务文件夹（或有权限的知识库文件夹）里每个子文件夹的文件，表格读出表头和前几行；
  2. 大模型按 model.py 的格式写配置；配置不合法就把错误交回去改一次；
  3. 大模型不可用时按文件夹结构生成一份骨架（每个子文件夹一个读取 / 提取步骤，最后一步分析），再手动补充。
  草稿不会自动保存，用户在编辑页检查、修改后再保存。
"""
from __future__ import annotations

import os
import re
import time

from meagent.customtool import connectors, model
from meagent.customtool.docs import DOC_EXT
from meagent.customtool.extract import _parse_json
from meagent.customtool.readers import read_tables

MAX_FOLDERS = 12
MAX_FILES_EACH = 3
SHEET_EXT = (".xlsx", ".xlsm", ".csv", ".tsv")


def _sample_table(path: str) -> tuple[str, list[str]]:
    """（前几行的文字，猜出来的表头）。表头取前几行里填得最满的一行（第一行常常是标题）。"""
    try:
        tables = [t for t in read_tables(path) if t]
    except Exception:  # noqa: BLE001  样例读不出来不影响生成草稿
        return "（读不出来）", []
    if not tables:
        return "（没有表格）", []
    rows = [[("" if c is None else str(c))[:20] for c in row] for row in tables[0][:6]]
    header = max(rows, key=lambda r: sum(1 for c in r if c.strip()), default=[])
    return "\n".join("    " + " | ".join(r) for r in rows if any(r)), [c.strip() for c in header if c.strip()]


def samples(base: str, show_base: str, prefix: str = "", *, authorize=None, is_local=None) -> list[dict]:
    """base 下每个子文件夹（和 base 本身）的文件样例：[{path, kind, files, preview}]。"""
    out = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))[:MAX_FOLDERS]
        resolved = {}
        protected = False
        for name in sorted(files):
            if name.startswith((".", "~$")) or not name.lower().endswith(SHEET_EXT + DOC_EXT):
                continue
            path = os.path.join(root, name)
            real = authorize(path) if authorize else path
            if real and os.path.isfile(real):
                resolved[name] = real
                protected = protected or bool(is_local and is_local(path, real))
        files = resolved
        tables = [f for f in files if f.lower().endswith(SHEET_EXT)]
        docs = [f for f in files if f.lower().endswith(DOC_EXT)]
        if not tables and not docs:
            continue
        rel = os.path.relpath(root, base)
        rel = "" if rel == "." else rel
        shown = os.path.join(show_base, rel) if rel else show_base
        rel = "/".join(p for p in (prefix, rel) if p)
        preview, headers = [], []
        for name in tables[:MAX_FILES_EACH]:
            text, header = _sample_table(resolved[name])
            preview.append(f"  {name}:\n{text}")
            headers = headers or header
        out.append({"path": rel, "label": shown, "tables": tables, "docs": docs,
                    "preview": "\n".join(preview), "headers": headers, "local_only": protected})
        if len(out) >= MAX_FOLDERS:
            break
    return out


def _guide(user: dict | None) -> str:
    conns = [c for c in connectors.list_all() if connectors.can_use(user, c)]
    lines = [f"- {c['id']}（{c['name']}）：" + "；".join(f"{k} {v['method']} {v['path']} {v['description']}"
                                                         for k, v in c["endpoints"].items()) for c in conns]
    return (model.__doc__ or "") + ("\n可用的接口连接（api 步骤的 connector / endpoint）：\n" + "\n".join(lines) if lines else
                                    "\n现在没有可用的接口连接，不要写 api 步骤。")


def _prompt(description: str, found: list[dict], source: str, user: dict | None, error: str = "", draft: str = "") -> str:
    files = "\n".join(
        f"文件夹「{s['path'] or '（根目录）'}」：表格 {len(s['tables'])} 个，图片/文档 {len(s['docs'])} 个"
        + (f"，例如 {'、'.join((s['tables'] + s['docs'])[:4])}" if s["tables"] or s["docs"] else "")
        + (f"\n{s['preview']}" if s["preview"] else "") for s in found) or "（没有样例文件）"
    ask = (f"你是流程设计助手。按下面的格式为用户写一份「工具包」配置（JSON）。\n\n格式说明：\n{_guide(user)}\n\n"
           f"用户想做的流程：{description}\n\n样例文件（input.source 用 {source}，path 写相对路径）：\n{files}\n\n"
           "要求：\n- 只输出一个 JSON 对象，不要解释；id 用英文小写和下划线；name、title 用中文；\n"
           "- fields 的统一字段名用中文，别名里写上样例表头里实际出现的列名；数字字段 types 写 number，日期写 date；\n"
           "- 发票类图片或 PDF 用 extract + preset invoice，合同用 preset contract；\n"
           "- 合理加上校验（必填、重复、金额勾稽、到期等）、异常值 / 趋势 / 规律分析，需要人判断的地方用 ask 分支；\n"
           "- 最后一步是 report，style 用 causal，export 为 true。")
    if error:
        ask += f"\n\n你上一次写的配置有错误：{error}\n上一次的配置：\n{draft[:6000]}\n请改正后重新输出完整 JSON。"
    return ask


def _slug(_description: str) -> str:
    return f"tk_{int(time.time())}"


def skeleton(description: str, found: list[dict], source: str) -> dict:
    steps = []
    for s in found:
        if not s["path"]:
            continue
        sid = re.sub(r"[^A-Za-z0-9_]", "", s["path"].replace("/", "_"))[:20] or f"s{len(steps) + 1}"
        sid = sid if sid not in {x["id"] for x in steps} and not sid[0].isdigit() else f"s{len(steps) + 1}"
        name = os.path.basename(s["path"])
        if s["tables"]:
            header = s["headers"][:8]
            steps.append({"id": sid, "op": "load", "title": f"读取{name}",
                          "input": {"source": source, "path": s["path"], "pattern": ""},
                          "fields": {c: [c] for c in header} or {"金额": ["金额"]}})
        else:
            preset = "invoice" if "发票" in name else "contract" if "合同" in name else ""
            steps.append({"id": sid, "op": "extract", "title": f"提取{name}",
                          "input": {"source": source, "path": s["path"], "pattern": ""},
                          "preset": preset, "fields": {} if preset else {"编号": "", "日期": "", "金额": ""}})
    steps.append({"id": "report", "op": "report", "title": "分析与建议", "style": "causal", "export": True,
                  "prompt": description or "总结结果，分析异常原因并给出处理建议。"})
    return {"id": _slug(description), "name": (description or "新工具包")[:20], "description": description,
            "scope": [], "steps": steps}


def draft(description: str, user: dict | None, base: str = "", show_base: str = "", source: str = "workspace",
          llm=None, prefix: str = "", *, authorize=None, is_local=None) -> dict:
    """返回 {config, error, by, samples}。config 已按格式检查过；error 不为空表示还要手动改。"""
    found = samples(base, show_base, prefix, authorize=authorize, is_local=is_local) if base and os.path.isdir(base) else []
    info = [{"path": s["path"], "tables": len(s["tables"]), "docs": len(s["docs"])} for s in found]
    protected = any(s["local_only"] for s in found)
    if llm and not protected:
        raw, error, last = "", "", None
        for _ in range(2):
            raw = llm(_prompt(description, found, source, user, error, raw))
            parsed = _parse_json(raw)
            if not isinstance(parsed, dict) or not parsed.get("steps"):
                error = "没有输出包含 steps 的 JSON 对象"
                continue
            parsed.setdefault("id", _slug(description))
            parsed["id"] = re.sub(r"[^A-Za-z0-9_\-]", "_", str(parsed["id"]))[:40] or _slug(description)
            parsed.setdefault("scope", [])
            try:
                return {"config": model.validate(parsed), "error": "", "by": "大模型", "samples": info}
            except model.ToolkitError as e:
                error, last = str(e), parsed
        if last is not None:
            return {"config": last, "error": error, "by": "大模型", "samples": info}
    config = skeleton(description, found, source)
    try:
        model.validate(config)
        error = ""
    except model.ToolkitError as e:
        error = str(e)
    notice = "样例包含仅本地处理的资料，已在本地生成配置骨架" if protected else "大模型不可用，按文件夹结构生成了骨架"
    return {"config": config, "error": "；".join(s for s in (notice, error or "请补充字段、校验和分析步骤") if s),
            "by": "骨架", "samples": info}

