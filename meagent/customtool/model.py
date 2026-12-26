"""
model.py —— 工具包配置格式与校验

{
  "id": "bank_reconcile", "name": "月度银行对账", "description": "...",
  "scope": ["财务"],        # 能使用的知识库文件夹；[] 表示所有登录用户（普通用户建的工具包 scope 为空时只有自己能用）
  "steps": [ {"id": "...", "op": "...", "title": "...", ...}, ... ]
}

产生数据的步骤（后面的步骤用它的 id 引用这份数据）：
  load     读表格：Excel / CSV，Word 和 PDF 里的表格
           input {source: workspace|kb, path, pattern, sheet}，fields {统一字段: [文档里可能的列名]}，types，checks
  extract  从文档里提取字段：图片（文字识别）、PDF、Word、txt；每个文件一行（multi=true 时一个文件可出多行）
           input 同上，preset: invoice|contract（自带常用字段），fields {字段: "说明"}，types，checks
  api      调用管理员配置的接口：connector, endpoint, params {参数: 值或 "{字段}"}，
           per_row {source, max}（对某份数据逐行调用，结果并到那一行上），fields {统一字段: "返回 JSON 里的路径"}，types，checks
处理数据的步骤：
  check    再做一轮校验：source, checks
  lookup   按关键字段从另一份数据补字段：source, from, key, from_key, copy [字段], on_missing
  compute  算一个新字段：source, field, expr（只能用字段名、数字和 + - * / ( )），round
  match    两份数据逐条配对：left, right, keys [{field, right_field, tolerance}], date {field, right_field, days}, on_unmatched
  total    比较两份数据的合计：items [{source, field}] ×2, tolerance, on_fail
  anomaly  异常值：source, field, method zscore|iqr, threshold, group_by, on_found
  trend    趋势预警：source, date_field, value_field（空=按条数）, period month|week|day, group_by,
           rise_pct, fall_pct, consecutive, on_alert
  pattern  规律发现：source, group_by [字段], value_field, top, round_unit, split_below, period_end_days
  report   交给大模型分析：prompt, style summary|causal（因果分析）, export（导出异常清单 Excel）

校验规则 checks：required 必填 / number 数字 / date 日期 / range 范围(min,max) / regex 格式(pattern) / unique 不重复 /
  in_list 只能是(values) / sum_equals 几个字段之和等于(equals, tolerance) / due 到期预警(days，已过期或 N 天内到期)
分支 on_*：{"action": mark 标记后继续 | skip 去掉这些数据后继续 | stop 停止后续步骤 | ask 询问用户,
           "question": "...", "options": [{"label": "...", "action": mark|skip|stop}, ...]}
"""
from __future__ import annotations

import ast
import re

DATA_OPS = ("load", "extract", "api")
OPS = DATA_OPS + ("check", "lookup", "compute", "match", "total", "anomaly", "trend", "pattern", "report")
RULES = ("required", "number", "date", "range", "regex", "unique", "in_list", "sum_equals", "due")
TYPES = ("text", "number", "date")
ACTIONS = ("mark", "skip", "stop")
SOURCES = ("workspace", "kb")
PRESETS = ("invoice", "contract")
PERIODS = ("month", "week", "day")
MAX_PER_ROW = 500
_ID = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
_EXPR_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Add, ast.Sub, ast.Mult, ast.Div,
               ast.USub, ast.UAdd, ast.Constant, ast.Name, ast.Load)


class ToolkitError(Exception):
    """工具包配置不合法、不存在或没有权限。消息会原样显示给用户。"""


def _branch(raw, where: str, default: str = "mark") -> dict:
    raw = raw or {"action": default}
    action = raw.get("action")
    if action in ACTIONS:
        return {"action": action}
    if action != "ask":
        raise ToolkitError(f"{where}：分支只能是 mark / skip / stop / ask")
    options = []
    for opt in raw.get("options") or []:
        if not isinstance(opt, dict) or opt.get("action") not in ACTIONS or not str(opt.get("label") or "").strip():
            raise ToolkitError(f"{where}：ask 的每个选项都要有 label 和 action（mark / skip / stop）")
        options.append({"label": str(opt["label"]).strip(), "action": opt["action"]})
    if len(options) < 2:
        raise ToolkitError(f"{where}：ask 至少要有 2 个选项")
    return {"action": "ask", "question": str(raw.get("question") or "发现不合格数据，怎么处理？"), "options": options}


def _check(rule: dict, where: str) -> dict:
    if not isinstance(rule, dict) or rule.get("rule") not in RULES:
        raise ToolkitError(f"{where}：规则只能是 {' / '.join(RULES)}")
    fields = rule.get("fields") or []
    if not fields or not all(isinstance(f, str) for f in fields):
        raise ToolkitError(f"{where}：规则要写明检查哪些字段（fields）")
    out = {"rule": rule["rule"], "fields": fields, "on_fail": _branch(rule.get("on_fail"), where)}
    for key in ("min", "max", "pattern", "message", "values", "equals", "tolerance", "days"):
        if key in rule:
            out[key] = rule[key]
    if out["rule"] == "regex":
        try:
            re.compile(str(out.get("pattern") or ""))
        except re.error as e:
            raise ToolkitError(f"{where}：正则表达式不正确：{e}") from e
    if out["rule"] == "in_list" and not isinstance(out.get("values"), list):
        raise ToolkitError(f"{where}：in_list 要给出允许的值列表（values）")
    if out["rule"] == "sum_equals" and not isinstance(out.get("equals"), str):
        raise ToolkitError(f"{where}：sum_equals 要写明等于哪个字段（equals）")
    if out["rule"] == "due":
        out["days"] = int(out.get("days") or 30)
    return out


def _checks(step: dict, where: str) -> list[dict]:
    return [_check(c, f"{where} 规则 {j}") for j, c in enumerate(step.get("checks") or [], 1)]


def expr_fields(expr: str, where: str = "") -> list[str]:
    """检查计算公式只用了字段名、数字和四则运算，返回用到的字段名。字段名是中文也可以（Python 标识符）。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ToolkitError(f"{where}：公式写得不对：{expr}") from e
    for node in ast.walk(tree):
        if not isinstance(node, _EXPR_NODES) or (isinstance(node, ast.Constant) and not isinstance(node.value, (int, float))):
            raise ToolkitError(f"{where}：公式只能用字段名、数字和 + - * / ( )：{expr}")
    return sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name)})


def _input(step: dict, where: str) -> dict:
    inp = step.get("input") or {}
    if inp.get("source", "workspace") not in SOURCES or not str(inp.get("path") or "").strip():
        raise ToolkitError(f"{where}：input 要写明 source（workspace / kb）和 path")
    return {"source": inp.get("source", "workspace"), "path": str(inp["path"]).strip("/"),
            "pattern": str(inp.get("pattern") or ""), "sheet": inp.get("sheet")}


def _types(step: dict, where: str) -> dict:
    types = step.get("types") or {}
    if not isinstance(types, dict) or any(t not in TYPES for t in types.values()):
        raise ToolkitError(f"{where}：字段类型只能是 {' / '.join(TYPES)}")
    return types


def _ref(step: dict, key: str, datasets: set, where: str) -> str:
    value = step.get(key)
    if value not in datasets:
        raise ToolkitError(f"{where}：{key} 要指向前面某个读取 / 提取 / 接口步骤的 id")
    return value


def _step(step: dict, where: str, datasets: set) -> dict:
    op = step.get("op")
    out = {"id": step["id"], "op": op, "title": str(step.get("title") or step["id"])}
    if op == "load":
        fields = {k: ([v] if isinstance(v, str) else list(v)) for k, v in (step.get("fields") or {}).items()}
        if not fields:
            raise ToolkitError(f"{where}：要写明读取哪些字段（fields）")
        out.update(input=_input(step, where), fields=fields, types=_types(step, where), checks=_checks(step, where))
    elif op == "extract":
        preset = step.get("preset") or ""
        if preset and preset not in PRESETS:
            raise ToolkitError(f"{where}：preset 只能是 {' / '.join(PRESETS)}")
        fields = {str(k): str(v or "") for k, v in (step.get("fields") or {}).items()}
        if not fields and not preset:
            raise ToolkitError(f"{where}：要写明提取哪些字段（fields），或者用 preset")
        out.update(input=_input(step, where), preset=preset, fields=fields, types=_types(step, where),
                   multi=bool(step.get("multi")), checks=_checks(step, where))
    elif op == "api":
        if not _ID.match(str(step.get("connector") or "")) or not str(step.get("endpoint") or "").strip():
            raise ToolkitError(f"{where}：要写明用哪个接口连接（connector）和接口名（endpoint）")
        fields = {str(k): str(v) for k, v in (step.get("fields") or {}).items()}
        if not fields:
            raise ToolkitError(f"{where}：要写明从返回结果里取哪些字段（fields：统一字段 → JSON 路径）")
        per_row = step.get("per_row")
        if per_row:
            per_row = {"source": _ref(per_row, "source", datasets, where),
                       "max": max(1, min(int(per_row.get("max") or 100), MAX_PER_ROW))}
        params = step.get("params") or {}
        if not isinstance(params, dict):
            raise ToolkitError(f"{where}：params 必须是 {{参数: 值}}")
        out.update(connector=step["connector"], endpoint=str(step["endpoint"]), params=params, per_row=per_row,
                   fields=fields, types=_types(step, where), checks=_checks(step, where))
    elif op == "check":
        out.update(source=_ref(step, "source", datasets, where), checks=_checks(step, where))
    elif op == "lookup":
        copy = step.get("copy") or []
        if not step.get("key") or not copy:
            raise ToolkitError(f"{where}：要写明按哪个字段查（key）和补哪些字段（copy）")
        out.update(source=_ref(step, "source", datasets, where), **{"from": _ref(step, "from", datasets, where)},
                   key=str(step["key"]), from_key=str(step.get("from_key") or step["key"]),
                   copy=[str(c) for c in copy], on_missing=_branch(step.get("on_missing"), where))
    elif op == "compute":
        if not step.get("field") or not step.get("expr"):
            raise ToolkitError(f"{where}：要写明新字段名（field）和公式（expr）")
        expr_fields(str(step["expr"]), where)
        out.update(source=_ref(step, "source", datasets, where), field=str(step["field"]), expr=str(step["expr"]),
                   round=int(step.get("round", 2)))
    elif op == "match":
        left, right = _ref(step, "left", datasets, where), _ref(step, "right", datasets, where)
        keys = [{"field": k["field"], "right_field": k.get("right_field") or k["field"],
                 "tolerance": float(k.get("tolerance") or 0)} for k in step.get("keys") or []]
        if not keys:
            raise ToolkitError(f"{where}：要写明按哪些字段匹配（keys）")
        date = step.get("date")
        out.update(left=left, right=right, keys=keys,
                   date={"field": date["field"], "right_field": date.get("right_field") or date["field"],
                         "days": int(date.get("days") or 0)} if date else None,
                   on_unmatched=_branch(step.get("on_unmatched"), where))
    elif op == "total":
        items = step.get("items") or []
        if len(items) != 2 or any(it.get("source") not in datasets or not it.get("field") for it in items):
            raise ToolkitError(f"{where}：items 要给出两项 {{source, field}}，source 指向前面的读取步骤")
        out.update(items=[{"source": it["source"], "field": it["field"]} for it in items],
                   tolerance=float(step.get("tolerance") or 0), on_fail=_branch(step.get("on_fail"), where))
    elif op == "anomaly":
        method = step.get("method") or "iqr"
        if method not in ("zscore", "iqr") or not step.get("field"):
            raise ToolkitError(f"{where}：要写明检查哪个数字字段（field），method 只能是 zscore / iqr")
        out.update(source=_ref(step, "source", datasets, where), field=str(step["field"]), method=method,
                   threshold=float(step.get("threshold") or (3 if method == "zscore" else 1.5)),
                   group_by=str(step.get("group_by") or ""), on_found=_branch(step.get("on_found"), where))
    elif op == "trend":
        period = step.get("period") or "month"
        if period not in PERIODS or not step.get("date_field"):
            raise ToolkitError(f"{where}：要写明日期字段（date_field），period 只能是 month / week / day")
        out.update(source=_ref(step, "source", datasets, where), date_field=str(step["date_field"]),
                   value_field=str(step.get("value_field") or ""), period=period,
                   group_by=str(step.get("group_by") or ""),
                   rise_pct=float(step["rise_pct"]) if step.get("rise_pct") is not None else None,
                   fall_pct=float(step["fall_pct"]) if step.get("fall_pct") is not None else None,
                   consecutive=int(step.get("consecutive") or 0), on_alert=_branch(step.get("on_alert"), where))
    elif op == "pattern":
        group_by = step.get("group_by") or []
        group_by = [group_by] if isinstance(group_by, str) else [str(g) for g in group_by]
        out.update(source=_ref(step, "source", datasets, where), group_by=group_by,
                   value_field=str(step.get("value_field") or ""), top=int(step.get("top") or 5),
                   round_unit=float(step.get("round_unit") or 0), split_below=float(step.get("split_below") or 0),
                   period_end_days=int(step.get("period_end_days") or 0),
                   date_field=str(step.get("date_field") or ""))
    elif op == "report":
        style = step.get("style") or "summary"
        if style not in ("summary", "causal"):
            raise ToolkitError(f"{where}：style 只能是 summary / causal")
        out.update(prompt=str(step.get("prompt") or "总结结果，分析异常的可能原因并给出处理建议。"),
                   style=style, export=bool(step.get("export")))
    return out


def validate(raw: dict) -> dict:
    """检查并规范化一份工具包配置，返回规范后的副本。"""
    if not isinstance(raw, dict):
        raise ToolkitError("工具包配置必须是 JSON 对象")
    tid = str(raw.get("id") or "")
    if not _ID.match(tid):
        raise ToolkitError("工具包 id 只能用字母、数字、下划线和短横线，最多 40 个字符")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ToolkitError("工具包要有名称（name）")
    scope = raw.get("scope") or []
    if not isinstance(scope, list) or not all(isinstance(s, str) for s in scope):
        raise ToolkitError("scope 必须是知识库文件夹列表")
    steps, seen, datasets = [], set(), set()
    for i, step in enumerate(raw.get("steps") or [], 1):
        if not isinstance(step, dict):
            raise ToolkitError(f"第 {i} 步必须是 JSON 对象")
        sid = str(step.get("id") or "")
        where = f"第 {i} 步（{sid or '没有 id'}）"
        if not _ID.match(sid) or sid in seen:
            raise ToolkitError(f"{where}：每一步要有唯一的 id（字母、数字、下划线）")
        if step.get("op") not in OPS:
            raise ToolkitError(f"{where}：op 只能是 {' / '.join(OPS)}")
        steps.append(_step(step, where, datasets))
        seen.add(sid)
        if step["op"] in DATA_OPS:
            datasets.add(sid)
    if not steps:
        raise ToolkitError("工具包至少要有一个步骤")
    return {"id": tid, "name": name, "description": str(raw.get("description") or ""), "scope": scope,
            "private": bool(raw.get("private")), "steps": steps, "version": int(raw.get("version") or 1),
            "created_by": raw.get("created_by") or "", "created_at": raw.get("created_at") or 0}
