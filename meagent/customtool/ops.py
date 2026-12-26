"""
ops.py —— 校验、对比匹配、合计比较、查找补充、计算字段、异常值、趋势、规律（纯计算，不调用大模型）
"""
from __future__ import annotations

import ast
import datetime as dt
import operator
import re
import statistics
from collections import Counter, defaultdict


def today() -> dt.date:
    return dt.date.today()


def _money(v: float) -> str:
    return f"{v:,.2f}"


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def check(rows: list[dict], rule: dict) -> list[dict]:
    """返回不合格的 [{row, field, message}]。"""
    kind, fails = rule["rule"], []
    if kind == "sum_equals":
        tol = float(rule.get("tolerance") or 0.01)
        for row in rows:
            parts, target = [row.get(f) for f in rule["fields"]], row.get(rule["equals"])
            if not all(isinstance(v, float) for v in parts) or not isinstance(target, float):
                continue
            total_ = round(sum(parts), 2)
            if abs(total_ - target) > tol + 1e-9:
                fails.append({"row": row, "field": rule["equals"], "message": rule.get("message") or
                              f"{' + '.join(rule['fields'])} = {_money(total_)}，和 {rule['equals']} {_money(target)} 不相等"
                              f"（差 {_money(target - total_)}）"})
        return fails
    for field in rule["fields"]:
        if kind == "unique":
            seen: dict = {}
            for row in rows:
                value = row.get(field)
                if _blank(value):
                    continue
                if value in seen:
                    fails.append({"row": row, "field": field,
                                  "message": rule.get("message") or f"{field} 重复（和 {seen[value]['_src']} 相同：{value}）"})
                else:
                    seen[value] = row
            continue
        for row in rows:
            value = row.get(field)
            msg = ""
            if kind == "required" and _blank(value):
                msg = f"{field} 为空"
            elif kind == "number" and not _blank(value) and not isinstance(value, float):
                msg = f"{field} 不是数字：{value}"
            elif kind == "date" and not _blank(value) and not isinstance(value, dt.date):
                msg = f"{field} 不是日期：{value}"
            elif kind == "range" and isinstance(value, float):
                lo, hi = rule.get("min"), rule.get("max")
                if (lo is not None and value < float(lo)) or (hi is not None and value > float(hi)):
                    msg = f"{field} 超出范围 [{lo if lo is not None else '-∞'}, {hi if hi is not None else '+∞'}]：{value:g}"
            elif kind == "regex" and not _blank(value) and not re.fullmatch(str(rule.get("pattern")), str(value)):
                msg = f"{field} 格式不对：{value}"
            elif kind == "in_list" and not _blank(value) and str(value) not in [str(v) for v in rule.get("values") or []]:
                msg = f"{field} 不在允许的范围内：{value}"
            elif kind == "due" and isinstance(value, dt.date):
                left = (value - today()).days
                if left < 0:
                    msg = f"{field} {value.isoformat()} 已过期 {-left} 天"
                elif left <= int(rule.get("days") or 30):
                    msg = f"{field} {value.isoformat()}，{left} 天后到期"
            if msg:
                fails.append({"row": row, "field": field, "message": rule.get("message") or msg})
    return fails


def _same(a, b, tolerance: float) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= tolerance + 1e-9
    return not _blank(a) and a == b


def match(left: list[dict], right: list[dict], keys: list[dict], date: dict | None) -> dict:
    """逐条配对：所有 key 在容差内、日期相差不超过 days 天；有多个候选时取日期最近的。"""
    used: set[int] = set()
    matched, left_only = [], []
    for row in left:
        best, best_gap = None, None
        for j, cand in enumerate(right):
            if j in used:
                continue
            if not all(_same(row.get(k["field"]), cand.get(k["right_field"]), k["tolerance"]) for k in keys):
                continue
            gap = 0
            if date:
                a, b = row.get(date["field"]), cand.get(date["right_field"])
                if not isinstance(a, dt.date) or not isinstance(b, dt.date):
                    continue
                gap = abs((a - b).days)
                if gap > date["days"]:
                    continue
            if best_gap is None or gap < best_gap:
                best, best_gap = j, gap
        if best is None:
            left_only.append(row)
        else:
            used.add(best)
            matched.append((row, right[best], best_gap))
    right_only = [r for j, r in enumerate(right) if j not in used]
    return {"matched": matched, "left_only": left_only, "right_only": right_only}


def total(rows: list[dict], field: str) -> tuple[float, int]:
    """合计数字字段，返回（合计，参与合计的行数）。非数字的行不计入。"""
    values = [r.get(field) for r in rows if isinstance(r.get(field), float)]
    return round(sum(values), 2), len(values)


def _key(value) -> str:
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, dt.date):
        return value.isoformat()
    return re.sub(r"\s", "", str(value or "")).upper()


def lookup(rows: list[dict], others: list[dict], key: str, from_key: str, copy: list[str]) -> list[dict]:
    """按 key 从 others 里找到对应的一行，把 copy 里的字段补到 rows 上；返回找不到的行。"""
    index = {}
    for other in others:
        k = _key(other.get(from_key))
        if k and k not in index:
            index[k] = other
    missing = []
    for row in rows:
        found = index.get(_key(row.get(key)))
        if found is None:
            missing.append(row)
            continue
        for field in copy:
            row[field] = found.get(field)
    return missing


_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def _eval(node, row: dict):
    if isinstance(node, ast.Expression):
        return _eval(node.body, row)
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name):
        value = row.get(node.id)
        if not isinstance(value, float):
            raise ValueError(f"{node.id} 不是数字")
        return value
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, row)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        return _BIN[type(node.op)](_eval(node.left, row), _eval(node.right, row))
    raise ValueError("公式不支持")


def compute(rows: list[dict], field: str, expr: str, digits: int = 2) -> list[tuple[dict, str]]:
    """按公式给每行算出新字段；返回算不出来的 [(行, 原因)]。公式在保存工具包时已检查过只含四则运算。"""
    tree = ast.parse(expr, mode="eval")
    failed = []
    for row in rows:
        try:
            row[field] = round(_eval(tree, row), digits)
        except ZeroDivisionError:
            row[field] = None
            failed.append((row, "除数是 0"))
        except ValueError as e:
            row[field] = None
            failed.append((row, str(e)))
    return failed


def _groups(rows: list[dict], group_by: str) -> dict:
    out = defaultdict(list)
    for row in rows:
        out[str(row.get(group_by) or "（空）") if group_by else ""].append(row)
    return out


def anomaly(rows: list[dict], field: str, method: str = "iqr", threshold: float = 1.5, group_by: str = "") -> list[dict]:
    """异常值：iqr 用四分位距（适合金额这类偏态数据），zscore 用标准差。每组至少 5 个数才判断。"""
    found = []
    for group, items in _groups(rows, group_by).items():
        values = [r[field] for r in items if isinstance(r.get(field), float)]
        if len(values) < 5:
            continue
        where = f"同组（{group_by}={group}）" if group_by else "全部数据"
        median = statistics.median(values)
        if method == "zscore":
            mean, sd = statistics.fmean(values), statistics.pstdev(values)
            if sd == 0:
                continue
            for r in items:
                v = r.get(field)
                if isinstance(v, float) and abs(v - mean) / sd > threshold:
                    found.append({"row": r, "value": v, "message": f"{field} {_money(v)} 明显{'偏高' if v > mean else '偏低'}"
                                  f"（{where}平均 {_money(mean)}，偏离 {abs(v - mean) / sd:.1f} 倍标准差）"})
        else:
            q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
            iqr = q3 - q1
            if iqr == 0:
                continue
            lo, hi = q1 - threshold * iqr, q3 + threshold * iqr
            for r in items:
                v = r.get(field)
                if isinstance(v, float) and (v < lo or v > hi):
                    found.append({"row": r, "value": v, "message": f"{field} {_money(v)} 明显{'偏高' if v > hi else '偏低'}"
                                  f"（{where}中位数 {_money(median)}，正常范围 {_money(lo)} ~ {_money(hi)}）"})
    return found


def period_of(value: dt.date, period: str) -> str:
    if period == "day":
        return value.isoformat()
    if period == "week":
        year, week, _ = value.isocalendar()
        return f"{year}-W{week:02d}"
    return f"{value.year}-{value.month:02d}"


def trend(rows: list[dict], date_field: str, value_field: str, period: str, group_by: str,
          rise_pct: float | None, fall_pct: float | None, consecutive: int) -> dict:
    """按期汇总（合计或条数），算环比；最近一期涨跌超过阈值、或连续 N 期上升时预警。"""
    series, alerts = {}, []
    for group, items in _groups(rows, group_by).items():
        sums: dict[str, float] = defaultdict(float)
        members: dict[str, list] = defaultdict(list)
        for r in items:
            d = r.get(date_field)
            if not isinstance(d, dt.date):
                continue
            key = period_of(d, period)
            if value_field:
                if not isinstance(r.get(value_field), float):
                    continue
                sums[key] += r[value_field]
            else:
                sums[key] += 1
            members[key].append(r)
        keys = sorted(sums)
        points = []
        for i, k in enumerate(keys):
            prev = sums[keys[i - 1]] if i else None
            change = (sums[k] - prev) / abs(prev) * 100 if prev else None
            points.append((k, round(sums[k], 2), None if change is None else round(change, 1)))
        series[group] = points
        if len(points) < 2:
            continue
        label = f"「{group}」" if group_by else ""
        last, (k, v, change) = points[-2], points[-1]
        name = value_field or "条数"
        if change is not None and rise_pct is not None and change >= rise_pct:
            alerts.append({"group": group, "rows": members[k], "message":
                           f"{label}{k} {name} {_fmt_val(v, value_field)}，比上期 {_fmt_val(last[1], value_field)} 增长 {change:.1f}%"})
        if change is not None and fall_pct is not None and change <= -fall_pct:
            alerts.append({"group": group, "rows": members[k], "message":
                           f"{label}{k} {name} {_fmt_val(v, value_field)}，比上期 {_fmt_val(last[1], value_field)} 下降 {-change:.1f}%"})
        if consecutive and len(points) > consecutive and all((p[2] or 0) > 0 for p in points[-consecutive:]):
            alerts.append({"group": group, "rows": members[k], "message":
                           f"{label}{name} 连续 {consecutive} 期上升：" + " → ".join(_fmt_val(p[1], value_field)
                                                                           for p in points[-consecutive - 1:])})
    return {"series": series, "alerts": alerts}


def _fmt_val(v: float, value_field: str) -> str:
    return _money(v) if value_field else f"{v:g}"


def pattern(rows: list[dict], group_by: list[str], value_field: str, top: int, round_unit: float,
            split_below: float, period_end_days: int, date_field: str) -> dict:
    """规律发现：分布和集中度、整数金额、疑似拆分（同一对象同一天多笔都略低于限额）、月末集中。
    整数金额和月末集中既看整体，也看分组字段里的每个对象（某个人、某家供应商）。"""
    findings, flagged, tables = [], [], []
    n = len(rows)
    for field in group_by:
        counts, sums = Counter(), defaultdict(float)
        for r in rows:
            k = str(r.get(field) or "（空）")
            counts[k] += 1
            if value_field and isinstance(r.get(value_field), float):
                sums[k] += r[value_field]
        if not counts:
            continue
        base = sum(sums.values()) if value_field else n
        ranked = sorted(counts, key=lambda k: -(sums[k] if value_field else counts[k]))[:top]
        tables.append((field, [(k, counts[k], round(sums[k], 2) if value_field else None,
                                round((sums[k] if value_field else counts[k]) / base * 100, 1) if base else 0) for k in ranked]))
        first = ranked[0]
        share = (sums[first] if value_field else counts[first]) / base * 100 if base else 0
        if share >= 50 and len(counts) > 1:
            findings.append(f"「{field}」高度集中：{first} 占 {share:.0f}%（{counts[first]} 条）")
    values = [r for r in rows if value_field and isinstance(r.get(value_field), float) and r[value_field]]

    def by_member(items: list[dict]):
        yield "", items
        for field in group_by:
            members = defaultdict(list)
            for r in items:
                if not _blank(r.get(field)):
                    members[f"{field} {r[field]}"].append(r)
            for name, group in members.items():
                if len(group) >= 5:
                    yield name, group

    if round_unit and values:
        for name, group in by_member(values):
            rounded = [r for r in group if abs(r[value_field]) % round_unit == 0]
            share = len(rounded) / len(group) * 100
            if len(rounded) >= 3 and share >= (30 if not name else 50):
                findings.append(f"{name + ' 的' if name else ''}整数金额（{round_unit:g} 的整数倍）{len(rounded)} 条，"
                                f"占 {share:.0f}%，明显偏多")
                flagged += [(r, f"{value_field} {_money(r[value_field])} 是 {round_unit:g} 的整数倍") for r in rounded]
    if split_below and values and date_field:
        who = group_by[0] if group_by else ""
        buckets = defaultdict(list)
        for r in values:
            if isinstance(r.get(date_field), dt.date) and split_below * 0.8 <= abs(r[value_field]) < split_below:
                buckets[(str(r.get(who) or "") if who else "", r[date_field])].append(r)
        for (name, day), items in sorted(buckets.items(), key=lambda kv: kv[0][1]):
            total_ = sum(abs(r[value_field]) for r in items)
            if len(items) >= 2 and total_ >= split_below:
                text = (f"疑似拆分：{(who + ' ' + name + ' ') if who else ''}{day.isoformat()} 共 {len(items)} 笔，"
                        f"每笔都略低于 {_money(split_below)}，合计 {_money(total_)}")
                findings.append(text)
                flagged += [(r, text) for r in items]
    if period_end_days and date_field:
        dated = [r for r in rows if isinstance(r.get(date_field), dt.date)]
        def month_end(d: dt.date) -> bool:
            nxt = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
            return (nxt - d).days <= period_end_days
        expect = period_end_days / 30
        for name, group in by_member(dated):
            late = [r for r in group if month_end(r[date_field])]
            share = len(late) / len(group) if group else 0
            if len(late) >= 3 and share >= (max(2 * expect, 0.3) if not name else max(3 * expect, 0.4)):
                findings.append(f"{name + ' ' if name else ''}月末集中：每月最后 {period_end_days} 天发生 {len(late)} 条，"
                                f"占 {share * 100:.0f}%（平均分布约 {expect * 100:.0f}%）")
                flagged += [(r, f"月末发生（{r[date_field].isoformat()}）") for r in late]
    return {"findings": findings, "flagged": flagged, "tables": tables}
