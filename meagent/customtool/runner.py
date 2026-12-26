"""
runner.py —— 运行工具包
  - preflight：运行前检查需要的文件 / 文件夹是否存在、有没有权限、接口和密钥是否配好，缺什么用文字列出来；
  - run：按步骤执行。不合格或异常的数据按分支处理；分支是 ask 时调用 ask(问题) 等用户选择
    （图里用 LangGraph interrupt 实现：恢复时节点从头重跑，计算结果相同，ask 按顺序拿回已做的选择；
     大模型提取有文件缓存、接口调用有本次运行的缓存，重跑不会重复花钱或重复请求）；
  - 结果是一份 Markdown 报告（每条异常都带来源文件和行号）、交给大模型做分析的提示词，
    报告步骤设置了 export 时还会导出一份异常清单 Excel。
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import json
import os
import re
import time
import uuid

from meagent import paths
from meagent.auth import users
from meagent.customtool import connectors, folders, ops
from meagent.customtool.docs import DOC_EXT
from meagent.customtool.extract import extract_rows
from meagent.customtool.model import ToolkitError
from meagent.customtool.readers import TABLE_EXT, ReadError, load_rows, to_date, to_number
from meagent.kb import core as kb
from meagent.tools import workspace

SHOW_ROWS = 15
ACTION_LABEL = {"mark": "标记后继续", "skip": "去掉这些数据后继续", "stop": "停止后续步骤"}
RULE_LABEL = {"required": "必填", "number": "数字", "date": "日期", "range": "范围", "regex": "格式", "unique": "不重复",
              "in_list": "取值范围", "sum_equals": "金额勾稽", "due": "到期"}
OP_LABEL = {"load": "读取", "extract": "提取", "api": "接口", "check": "校验", "lookup": "查找补充", "compute": "计算",
            "match": "核对", "total": "合计", "anomaly": "异常值", "trend": "趋势", "pattern": "规律", "report": "分析"}
EXPORT_KEEP_DAYS = 30
_API_CACHE: dict[tuple, tuple[float, object]] = {}
_API_CACHE_TTL = 3600


class _Stop(Exception):
    pass


# ---------------------------------------------------------------- 输入文件
def _list(folder: str, pattern: str, exts: tuple) -> list[str]:
    out = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith((".", "~$")) or not name.lower().endswith(exts):
                continue
            if pattern and not fnmatch.fnmatch(name, pattern):
                continue
            out.append(os.path.join(root, name))
    return out


def authorized_kb_file(path: str, user: dict | None) -> str:
    """同时检查用户看到的路径与实际打开的文件，返回真实路径。"""
    root = users.kb_root()
    logical, real = os.path.abspath(path), os.path.realpath(path)
    if not all(p.startswith(root + os.sep) and users.can_read_kb(user, os.path.relpath(p, root))
               for p in (logical, real)):
        raise workspace.WorkspaceError("没有这个知识库文件的查阅权限")
    return real


def input_files(step: dict, folder: str | None, user: dict | None, tk_dir: str = "") -> tuple[list[tuple[str, str]], str]:
    """返回（[(真实路径, 报告里显示的名字)], 问题说明）。问题说明为空表示没问题。
    tk_dir：任务文件夹里的「工具包同名」文件夹，先在它里面找，找不到再找任务文件夹根目录。"""
    inp = step["input"]
    exts, kind = (DOC_EXT, "图片 / PDF / Word 文件") if step["op"] == "extract" else (TABLE_EXT, "Excel / CSV / Word / PDF 表格")
    rel, pattern = inp["path"], inp["pattern"]
    want = f"「{rel}」" + (f"（{pattern}）" if pattern else "")
    if inp["source"] == "kb":
        root = users.kb_root()
        candidate = os.path.join(root, rel)
        real = os.path.realpath(candidate)
        if not (real == root or real.startswith(root + os.sep)):
            return [], f"第「{step['title']}」步：知识库路径不合法：{rel}"
        suffix = "" if os.path.isfile(real) else "/_"
        if not all(users.can_read_kb(user, name + suffix) for name in (rel, os.path.relpath(real, root))):
            return [], f"第「{step['title']}」步：你没有知识库 {want} 的查阅权限"
        show = lambda p: "meKnowledge/" + os.path.relpath(p, root)  # noqa: E731
        candidates = [candidate]
        check = lambda p: authorized_kb_file(p, user)  # noqa: E731
    else:
        if not folder:
            return [], f"第「{step['title']}」步需要任务文件夹里的 {want}"
        candidates = [os.path.join(folder, p) for p in ([f"{tk_dir}/{rel}", rel] if tk_dir else [rel])]
        if tk_dir:
            want = f"「{tk_dir}/{rel}」" + (f"（{pattern}）" if pattern else "")
        show = lambda p: os.path.relpath(p, folder)  # noqa: E731
        check = workspace.resolve
    problems, found_dir = [], False
    for candidate in candidates:
        try:
            if inp["source"] != "kb":
                check(candidate)
            if os.path.isdir(candidate):
                found_dir = True
                paths = _list(candidate, pattern, exts)
            else:
                paths = [candidate] if os.path.isfile(candidate) and candidate.lower().endswith(exts) else []
            files = []
            for path in paths:
                try:
                    real = check(path)
                except workspace.WorkspaceError as e:
                    problems.append(str(e))
                    continue
                if real.lower().endswith(exts) and os.path.isfile(real):
                    files.append((real, show(path)))
            if files:
                return files, ""
        except workspace.WorkspaceError as e:
            problems.append(str(e))
    if problems:
        return [], f"第「{step['title']}」步：{problems[0]}"
    where = "任务文件夹" if inp["source"] == "workspace" else "知识库"
    if found_dir:
        return [], f"第「{step['title']}」步：文件夹 {want} 里没有找到 {kind}"
    return [], f"第「{step['title']}」步：{where}里缺少 {want}"


def preflight(tk: dict, folder: str | None, user: dict | None) -> list[str]:
    problems = []
    for step in tk["steps"]:
        if step["op"] in ("load", "extract"):
            problem = input_files(step, folder, user, folders.dir_name(tk))[1]
        elif step["op"] == "api":
            try:
                conn = connectors.get(step["connector"])
                problem = "" if connectors.can_use(user, conn) else f"第「{step['title']}」步：你没有使用接口「{conn['name']}」的权限"
                problem = problem or connectors.secret_ready(conn)
            except ToolkitError as e:
                problem = f"第「{step['title']}」步：{e}"
        else:
            problem = ""
        if problem:
            problems.append(problem)
    return problems


# ---------------------------------------------------------------- 报告格式
def _fmt(value) -> str:
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, dt.date):
        return value.isoformat()
    return "" if value is None else str(value).replace("|", "/").replace("\n", " ")


def _row_text(row: dict) -> str:
    return "，".join(f"{k} {_fmt(v)}" for k, v in row.items() if not k.startswith("_") and v not in (None, ""))


def _table(items: list[tuple[str, str]], head: tuple[str, str] = ("来源", "内容")) -> str:
    lines = [f"| {head[0]} | {head[1]} |", "| --- | --- |"]
    lines += [f"| {_fmt(src)} | {_fmt(text)} |" for src, text in items[:SHOW_ROWS]]
    if len(items) > SHOW_ROWS:
        lines.append(f"| …… | 共 {len(items)} 条，只显示前 {SHOW_ROWS} 条 |")
    return "\n".join(lines)


def _grid(head: list[str], rows: list[list]) -> str:
    lines = ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)]
    lines += ["| " + " | ".join(_fmt(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


# ---------------------------------------------------------------- 接口
def _typed(value, kind: str):
    if value is None or value == "":
        return None, False
    if kind == "number":
        number = to_number(value)
        return (number, False) if number is not None else (value, True)
    if kind == "date":
        day = to_date(value)
        return (day, False) if day is not None else (value, True)
    return (json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value).strip()), False


def _api_rows(step: dict, data: dict, run_key: str) -> tuple[list[dict], int, list[str]]:
    """返回（行，调用次数，失败说明）。per_row 时逐行调用并把结果并到那一行上。"""
    conn = connectors.get(step["connector"])
    rows_path = conn["endpoints"].get(step["endpoint"], {}).get("rows", "")

    def call(params: dict):
        key = (run_key, conn["id"], step["endpoint"], json.dumps(params, ensure_ascii=False, sort_keys=True, default=str))
        hit = _API_CACHE.get(key)
        if run_key and hit and time.time() - hit[0] < _API_CACHE_TTL:
            return hit[1]
        result = connectors.records(connectors.request(conn, step["endpoint"], params), rows_path)
        if run_key:
            _API_CACHE[key] = (time.time(), result)
        return result

    def mapped(record: dict, src: str) -> dict:
        row, bad = {"_src": src}, []
        for std, path in step["fields"].items():
            row[std], wrong = _typed(connectors.pick(record, path), step["types"].get(std, "text"))
            if wrong:
                bad.append(std)
        row["_bad"] = bad
        return row

    for key in [k for k, (at, _) in _API_CACHE.items() if time.time() - at > _API_CACHE_TTL]:
        _API_CACHE.pop(key, None)
    name = f"接口 {conn['name']}·{step['endpoint']}"
    if not step["per_row"]:
        params = {k: v for k, v in step["params"].items()}
        return [mapped(r, f"{name} 第 {i} 条") for i, r in enumerate(call(params), 1)], 1, []
    source = data[step["per_row"]["source"]][:step["per_row"]["max"]]
    out, failures = [], []
    for row in source:
        params = {k: (re.sub(r"\{([^{}]+)\}", lambda m: _fmt(row.get(m.group(1))), v) if isinstance(v, str) else v)
                  for k, v in step["params"].items()}
        try:
            found = call(params)
        except ToolkitError as e:
            failures.append(f"{row['_src']}：{e}")
            found = []
        extra = mapped(found[0], f"{row['_src']}（{name}）") if found else {"_bad": []}
        merged = {**row, **{k: v for k, v in extra.items() if not k.startswith("_")}}
        merged["_bad"] = list(row.get("_bad") or []) + extra["_bad"]
        merged["_api_missing"] = not found
        out.append(merged)
    return out, len(source), failures


# ---------------------------------------------------------------- 导出
def _export_dir(user: dict | None) -> str:
    base = os.getenv("TOOLKIT_EXPORT_DIR") or paths.data("toolkit_exports")
    folder = os.path.join(base, f"u{(user or {}).get('id', 0)}")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return folder


def export_path(user: dict | None, name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_\-]+\.xlsx", name or ""):
        raise ToolkitError("文件名不正确")
    path = os.path.join(_export_dir(user), name)
    if not os.path.isfile(path):
        raise ToolkitError("文件不存在或已过期（异常清单保留 30 天）")
    return path


def _export(tk: dict, user: dict | None, issues: list[dict]) -> str:
    import openpyxl
    folder = _export_dir(user)
    for old in os.listdir(folder):
        full = os.path.join(folder, old)
        if os.path.isfile(full) and time.time() - os.path.getmtime(full) > EXPORT_KEEP_DAYS * 86400:
            os.remove(full)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "异常清单"
    ws.append(["序号", "步骤", "类型", "来源", "说明", "处理", "数据"])
    for i, it in enumerate(issues, 1):
        ws.append([i, it["step"], it["kind"], it["src"], it["message"], it.get("action", ""), it.get("data", "")])
    for col, width in zip("ABCDEFG", (6, 18, 12, 34, 60, 16, 80)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    name = f"{tk['id']}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:12]}.xlsx"
    path = os.path.join(folder, name)
    wb.save(path)
    os.chmod(path, 0o600)
    return name


# ---------------------------------------------------------------- 执行
_CAUSAL = ("请用中文输出三部分：\n1. 结论（一两句话）；\n"
           "2. 因果分析：对每类主要异常，按「现象 → 直接原因 → 根本原因 → 证据（引用来源文件和行号）→ 影响」逐条写，"
           "分清「数据已证实」和「推测，需要核实」，不同异常之间如果有关联要指出来；\n"
           "3. 处理建议和预警：谁来做、做什么、先做哪个，以及以后怎么提前发现。")
_SUMMARY = "请用中文输出三部分：结论（一两句话）、异常原因分析（逐条，引用来源文件和行号）、处理建议和预警。"


def run(tk: dict, folder: str | None, user: dict | None, ask, task: str = "", llm=None, run_key: str = "") -> dict:
    """llm(prompt) -> 回复文字（提取字段用，可为 None）；run_key 用来缓存本次运行的接口结果。"""
    data: dict[str, list[dict]] = {}
    titles = {s["id"]: re.sub(r"^(读取|提取|查询)", "", s["title"]) for s in tk["steps"]}
    sections, decisions, records, issues = [], [], [], []
    report_step: dict | None = None
    local_only = False
    local_folders = kb.local_only_folders() if any(s.get("input", {}).get("source") == "kb" for s in tk["steps"]) else []

    def branch(branch: dict, step: dict, summary: str, details: list[str]) -> str:
        action = branch["action"]
        if action == "ask":
            answer = ask({
                "type": "toolkit_choice", "toolkit": tk["name"], "step": step["title"],
                "question": f"{branch['question']}（{summary}）",
                "details": details[:SHOW_ROWS] + ([f"……共 {len(details)} 条"] if len(details) > SHOW_ROWS else []),
                "options": [o["label"] for o in branch["options"]],
            })
            opt = next((o for o in branch["options"] if o["label"] == answer), branch["options"][-1])
            action = opt["action"]
            decisions.append(f"「{step['title']}」{summary}：你选择了「{opt['label']}」")
        return action

    def add_issues(step: dict, kind: str, items: list[tuple[dict, str]], action: str):
        for row, message in items:
            issues.append({"step": step["title"], "kind": kind, "src": row.get("_src", ""), "message": message,
                           "action": ACTION_LABEL.get(action, ""), "data": _row_text(row)})

    def handle(step: dict, kind: str, branch_cfg: dict, summary: str, items: list[tuple[dict, str]],
               sources: list[str], parts: list[str]) -> None:
        """一组有问题的数据：按分支处理（标记 / 去掉 / 停止 / 询问），写进报告和异常清单。"""
        action = branch(branch_cfg, step, summary, [f"{r.get('_src', '')}：{m}" for r, m in items])
        parts.append(f"⚠️ {summary}（处理：{ACTION_LABEL[action]}）\n\n" + _table([(r.get("_src", ""), m) for r, m in items]))
        add_issues(step, kind, items, action)
        if action == "skip":
            bad = {id(r) for r, _ in items}
            for source in sources:
                data[source] = [r for r in data[source] if id(r) not in bad]
        if action == "stop":
            sections.append("\n\n".join(parts))
            raise _Stop()

    def apply_checks(step: dict, source: str, checks: list[dict], parts: list[str]) -> int:
        problems = 0
        for rule in checks:
            fails = ops.check(data[source], rule)
            if fails:
                problems += 1
                summary = f"{len(fails)} 条没通过「{'、'.join(rule['fields'])}{RULE_LABEL[rule['rule']]}」校验"
                handle(step, "校验", rule["on_fail"], summary, [(f["row"], f["message"]) for f in fails], [source], parts)
        return problems

    def record(step: dict, output: str, ok: bool = True):
        records.append({"name": f"工具包·{OP_LABEL.get(step['op'], step['op'])}", "input": step["title"],
                        "output": output if ok else f"[工具包 错误] {output}"})

    def read_files(step: dict) -> tuple[list[dict], list[tuple[str, str]], str, list[tuple[dict, str]]]:
        """表格读不出来是配置或文件问题，直接停止；文档（图片、扫描件）个别读不出来就跳过，列在报告里。"""
        nonlocal local_only
        files, problem = input_files(step, folder, user, folders.dir_name(tk))
        if problem:
            raise ToolkitError(problem)
        rows, notes, failed = [], [], []
        for path, label in files:
            restricted = step["input"]["source"] == "kb" and (
                kb.is_local_only(label.removeprefix("meKnowledge/"), local_folders)
                or kb.is_local_only(os.path.relpath(path, users.kb_root()), local_folders)
            )
            local_only = local_only or restricted
            try:
                if step["op"] == "load":
                    rows += load_rows(path, step["fields"], step["types"], step["input"].get("sheet"), label)
                else:
                    got, info = extract_rows(path, label, step, llm, local_only=restricted)
                    rows += got
                    notes.append(info)
            except ReadError as e:
                if step["op"] == "load":
                    raise ToolkitError(str(e)) from e
                failed.append(({"_src": label}, str(e).split("：", 1)[-1]))
        how = ""
        if notes:
            ocr = sum(1 for n in notes if n["how"] == "文字识别")
            by = {k: sum(1 for n in notes if n["by"] == k) for k in ("大模型", "缓存", "规则")}
            how = "；" + "，".join([f"{ocr} 个用文字识别"] * bool(ocr) +
                                  [f"{v} 个由{k}提取" if k != "缓存" else f"{v} 个用了之前的提取结果" for k, v in by.items() if v])
        return rows, files, how, failed

    stopped = ""
    try:
        for n, step in enumerate(tk["steps"], 1):
            op, parts = step["op"], [f"### {n}. {step['title']}"]
            if op in ("load", "extract"):
                rows, files, how, failed = read_files(step)
                data[step["id"]] = rows
                text = f"读取 {len(files)} 个文件，共 {len(rows)} 行{how}：{'、'.join(lbl for _, lbl in files[:5])}" + \
                       ("……" if len(files) > 5 else "")
                if failed:
                    text += f"；{len(failed)} 个文件读不出来"
                if op == "extract" and rows:
                    shown = [k for k in rows[0] if not k.startswith("_")]
                    parts += [text, _grid(["来源"] + shown, [[r["_src"]] + [r.get(k) for k in shown] for r in rows[:SHOW_ROWS]])]
                else:
                    parts.append(text)
                if failed:
                    parts.append(f"⚠️ {len(failed)} 个文件读不出来，已跳过：\n\n" + _table([(r["_src"], why) for r, why in failed]))
                    add_issues(step, "读取", failed, "skip")
                problems = apply_checks(step, step["id"], step["checks"], parts)
                record(step, text + (f"；{problems} 项校验有问题" if problems else "；校验全部通过"))
            elif op == "api":
                if local_only and step["per_row"]:
                    raise ToolkitError("输入包含仅本地处理的知识库数据，已停止逐行调用外部接口。")
                rows, calls, failures = _api_rows(step, data, run_key)
                data[step["id"]] = rows
                text = f"调用接口 {calls} 次，得到 {len(rows)} 行"
                parts.append(text)
                if failures:
                    parts.append(f"⚠️ {len(failures)} 次调用失败：\n\n" + "\n".join(f"- {f}" for f in failures[:SHOW_ROWS]))
                missing = [(r, "接口没有返回数据") for r in rows if r.get("_api_missing")]
                if missing:
                    handle(step, "接口", {"action": "mark"}, f"{len(missing)} 行接口没有查到", missing, [step["id"]], parts)
                problems = apply_checks(step, step["id"], step["checks"], parts)
                record(step, text + (f"；{len(failures)} 次失败" if failures else "") + (f"；{problems} 项校验有问题" if problems else ""))
            elif op == "check":
                problems = apply_checks(step, step["source"], step["checks"], parts)
                if not problems:
                    parts.append("✅ 校验全部通过")
                record(step, f"{problems} 项校验有问题" if problems else "校验全部通过")
            elif op == "lookup":
                missing = ops.lookup(data[step["source"]], data[step["from"]], step["key"], step["from_key"], step["copy"])
                text = (f"按「{step['key']}」从「{titles[step['from']]}」补充 {'、'.join(step['copy'])}："
                        f"找到 {len(data[step['source']]) - len(missing)} 行，没找到 {len(missing)} 行")
                parts.append(text)
                if missing:
                    handle(step, "查找", step["on_missing"], f"{len(missing)} 行在「{titles[step['from']]}」里没找到",
                           [(r, f"{step['key']} {_fmt(r.get(step['key']))} 没找到") for r in missing], [step["source"]], parts)
                record(step, text)
            elif op == "compute":
                failed = ops.compute(data[step["source"]], step["field"], step["expr"], step["round"])
                text = f"{step['field']} = {step['expr']}：算出 {len(data[step['source']]) - len(failed)} 行"
                parts.append(text + (f"，{len(failed)} 行算不出来" if failed else ""))
                if failed:
                    parts.append(_table([(r["_src"], why) for r, why in failed]))
                    add_issues(step, "计算", failed, "mark")
                record(step, text)
            elif op == "match":
                res = ops.match(data[step["left"]], data[step["right"]], step["keys"], step["date"])
                left_name, right_name = titles[step["left"]], titles[step["right"]]
                shifted = sum(1 for _, _, gap in res["matched"] if gap)
                text = (f"配对成功 {len(res['matched'])} 条" + (f"（其中 {shifted} 条日期不在同一天）" if shifted else "")
                        + f"；只在「{left_name}」里 {len(res['left_only'])} 条；只在「{right_name}」里 {len(res['right_only'])} 条")
                parts.append(text)
                unmatched = [(r, f"只在「{left_name}」：{_row_text(r)}") for r in res["left_only"]] + \
                            [(r, f"只在「{right_name}」：{_row_text(r)}") for r in res["right_only"]]
                if unmatched:
                    handle(step, "未配对", step["on_unmatched"], f"{len(unmatched)} 条没有配对上", unmatched,
                           [step["left"], step["right"]], parts)
                if shifted:
                    parts.append("日期不在同一天的配对：\n\n" + _table(
                        [(a["_src"], f"对应 {b['_src']}，相差 {gap} 天：{_row_text(a)}") for a, b, gap in res["matched"] if gap]))
                record(step, text)
            elif op == "total":
                (a, b) = step["items"]
                sa, na = ops.total(data[a["source"]], a["field"])
                sb, nb = ops.total(data[b["source"]], b["field"])
                diff = round(sa - sb, 2)
                ok = abs(diff) <= step["tolerance"] + 1e-9
                text = (f"「{titles[a['source']]}」{a['field']}合计 {_fmt(sa)}（{na} 行）；"
                        f"「{titles[b['source']]}」{b['field']}合计 {_fmt(sb)}（{nb} 行）；差额 {_fmt(diff)}")
                parts.append(text + ("　✅ 一致" if ok else "　⚠️ 不一致"))
                if not ok:
                    action = branch(step["on_fail"], step, f"合计差额 {_fmt(diff)}", [text])
                    parts.append(f"处理：{ACTION_LABEL[action]}")
                    issues.append({"step": step["title"], "kind": "合计", "src": "", "message": text,
                                   "action": ACTION_LABEL[action], "data": ""})
                    if action == "stop":
                        sections.append("\n\n".join(parts))
                        raise _Stop()
                record(step, text)
            elif op == "anomaly":
                found = ops.anomaly(data[step["source"]], step["field"], step["method"], step["threshold"], step["group_by"])
                way = "四分位距" if step["method"] == "iqr" else "标准差"
                text = (f"按{way}检查「{titles[step['source']]}」的 {step['field']}"
                        + (f"（按 {step['group_by']} 分组）" if step["group_by"] else "") + f"：发现 {len(found)} 个异常值")
                parts.append(text + ("" if found else "　✅"))
                if found:
                    handle(step, "异常值", step["on_found"], f"{len(found)} 个异常值",
                           [(f["row"], f["message"]) for f in found], [step["source"]], parts)
                record(step, text)
            elif op == "trend":
                res = ops.trend(data[step["source"]], step["date_field"], step["value_field"], step["period"],
                                step["group_by"], step["rise_pct"], step["fall_pct"], step["consecutive"])
                name = step["value_field"] or "条数"
                table_rows = []
                for group, points in sorted(res["series"].items(), key=lambda kv: -(kv[1][-1][1] if kv[1] else 0))[:10]:
                    for key, value, change in points[-6:]:
                        table_rows.append(([group] if step["group_by"] else []) +
                                          [key, value if step["value_field"] else f"{value:g}",
                                           "" if change is None else f"{change:+.1f}%"])
                head = ([step["group_by"]] if step["group_by"] else []) + ["期间", name, "环比"]
                text = f"按{ {'month': '月', 'week': '周', 'day': '天'}[step['period']] }汇总 {name}：预警 {len(res['alerts'])} 条"
                parts += [text, _grid(head, table_rows) if table_rows else "（没有可用的日期数据）"]
                if res["alerts"]:
                    alerts = [(a["rows"][0] if a["rows"] else {}, a["message"]) for a in res["alerts"]]
                    handle(step, "趋势预警", step["on_alert"], f"{len(alerts)} 条趋势预警", alerts, [], parts)
                record(step, text)
            elif op == "pattern":
                res = ops.pattern(data[step["source"]], step["group_by"], step["value_field"], step["top"],
                                  step["round_unit"], step["split_below"], step["period_end_days"], step["date_field"])
                for field, rows in res["tables"]:
                    head = [field, "条数"] + ([f"{step['value_field']}合计"] if step["value_field"] else []) + ["占比"]
                    parts.append(f"「{field}」分布（前 {step['top']}）：\n\n" + _grid(
                        head, [[k, c] + ([s] if step["value_field"] else []) + [f"{p}%"] for k, c, s, p in rows]))
                if res["findings"]:
                    parts.append("发现的规律：\n\n" + "\n".join(f"- {f}" for f in res["findings"]))
                    add_issues(step, "规律", res["flagged"], "mark")
                else:
                    parts.append("没有发现明显的集中、拆分或月末集中。")
                record(step, f"发现 {len(res['findings'])} 条规律")
            elif op == "report":
                report_step = step
                record(step, "交给大模型分析")
                continue
            sections.append("\n\n".join(parts))
    except _Stop:
        stopped = "按分支设置，后续步骤已停止。"
    except ToolkitError as e:
        stopped = str(e)
        records.append({"name": "工具包·错误", "input": tk["name"], "output": f"[工具包 错误] {e}"})

    body = [f"## 工具包「{tk['name']}」运行结果"] + sections
    if decisions:
        body.append("### 处理记录\n\n" + "\n".join(f"- {d}" for d in decisions))
    export_name = ""
    if report_step and report_step["export"] and issues:
        export_name = _export(tk, user, issues)
        body.append(f"📥 [下载异常清单（{len(issues)} 条，Excel）](/toolkits/exports/{export_name})")
    if stopped:
        body.append(f"> {stopped}")
    if local_only:
        body.append("> 本次包含仅本地处理的知识库资料，未将这些资料用于云端提取或报告分析。")
    markdown = "\n\n".join(body)
    prompt = ""
    if report_step and not local_only and not (stopped and not sections):
        prompt = (f"你是审核助理。下面是工具包「{tk['name']}」按固定规则算出的结果，数字都已由程序核对过，"
                  f"不要重新计算，也不要编造报告里没有的数据。\n用户的要求：{task or '（无）'}\n"
                  f"分析要求：{report_step['prompt']}\n\n{markdown[:10000]}\n\n"
                  + (_CAUSAL if report_step["style"] == "causal" else _SUMMARY))
    return {"markdown": markdown, "analysis_prompt": prompt, "records": records, "stopped": stopped,
            "issues": len(issues), "export": export_name, "local_only": local_only,
            "plan": [{"goal": s["title"], "tool": None, "done_when": ""} for s in tk["steps"]]}
