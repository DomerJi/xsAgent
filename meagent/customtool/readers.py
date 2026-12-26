"""
readers.py —— 读取 Excel / CSV / Word 表格 / PDF 表格，把文档里的列名映射成工具包的统一字段
  - 表头不一定在第一行：在前 10 行里找能对上最多字段的那一行当表头；
  - 每行记下来源「文件名 第 N 行」，报告里的每个结论都能追溯到原始数据；
  - 类型转换失败不报错，保留原值并记在 _bad 里，交给校验规则判断；
  - Word / PDF 里可能有多张表：选表头能对上最多字段的表，表头相同的几张（跨页的表）接在一起。
"""
from __future__ import annotations

import csv
import datetime as dt
import os
import re

TABLE_EXT = (".xlsx", ".xlsm", ".csv", ".tsv", ".docx", ".pdf")
HEADER_SCAN_ROWS = 10
MAX_ROWS = 50000


class ReadError(Exception):
    pass


def _docx_tables(path: str) -> list[list[list]]:
    import docx
    try:
        doc = docx.Document(path)
    except Exception as e:
        raise ReadError(f"{os.path.basename(path)}：无法打开（{type(e).__name__}）") from e
    return [[[cell.text.strip() for cell in row.cells] for row in table.rows] for table in doc.tables]


def _pdf_tables(path: str) -> list[list[list]]:
    import pymupdf
    try:
        doc = pymupdf.open(path)
    except Exception as e:
        raise ReadError(f"{os.path.basename(path)}：无法打开（{type(e).__name__}）") from e
    tables = []
    with doc:
        for page in doc:
            try:
                found = page.find_tables()
            except Exception:
                continue
            for table in found.tables:
                rows = [[(c or "").replace("\n", "").strip() for c in row] for row in table.extract()]
                if rows:
                    tables.append(rows)
    return tables


def read_tables(path: str, sheet: str | None = None) -> list[list[list]]:
    """一个文件里的所有表格（Excel / CSV 只有一张）。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        return _docx_tables(path)
    if ext == ".pdf":
        return _pdf_tables(path)
    return [read_table(path, sheet)]


def read_table(path: str, sheet: str | None = None) -> list[list]:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".tsv"):
        for enc in ("utf-8-sig", "gbk"):
            try:
                with open(path, encoding=enc, newline="") as f:
                    return [row for row in csv.reader(f, delimiter="\t" if ext == ".tsv" else ",")][:MAX_ROWS]
            except UnicodeDecodeError:
                continue
        raise ReadError(f"{os.path.basename(path)}：无法识别文件编码（请另存为 UTF-8）")
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        except Exception as e:
            raise ReadError(f"{os.path.basename(path)}：无法打开（{type(e).__name__}）") from e
        try:
            if sheet and sheet not in wb.sheetnames:
                raise ReadError(f"{os.path.basename(path)}：没有工作表「{sheet}」，现有：{'、'.join(wb.sheetnames)}")
            ws = wb[sheet] if sheet else wb.worksheets[0]
            rows = []
            for row in ws.iter_rows(values_only=True):
                rows.append(list(row))
                if len(rows) >= MAX_ROWS:
                    break
            return rows
        finally:
            wb.close()
    raise ReadError(f"{os.path.basename(path)}：暂不支持 {ext} 格式（表格支持 Excel、CSV、Word、PDF）")


def _norm(text) -> str:
    return re.sub(r"[\s（）()：:]", "", str(text or "")).lower()


def _header(rows: list[list], fields: dict[str, list[str]]) -> tuple[int, dict[str, int]]:
    best = (-1, {})
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        names = [_norm(c) for c in row]
        found = {}
        for std, aliases in fields.items():
            for alias in [std] + aliases:
                if _norm(alias) in names:
                    found[std] = names.index(_norm(alias))
                    break
        if len(found) > len(best[1]):
            best = (i, found)
    return best


def to_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"[,，¥￥\s元]", "", str(value or ""))
    neg = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if neg else number


def to_date(value):
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d", "%Y年%m月%d日", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def load_rows(path: str, fields: dict[str, list[str]], types: dict[str, str], sheet: str | None = None,
              label: str = "") -> list[dict]:
    """读出一个表格文件，返回 [{统一字段: 值, "_src": 来源, "_bad": [转换失败的字段]}]。"""
    tables = [t for t in read_tables(path, sheet) if t]
    if not tables:
        raise ReadError(f"{label or os.path.basename(path)}：没有找到表格")
    scored = [(_header(t, fields), t) for t in tables]
    best = max(len(cols) for (_, cols), _ in scored)
    first = next(i for i, ((_, c), _) in enumerate(scored) if len(c) == best)
    (head, cols), rows = scored[first]
    for (h, c), t in scored[first + 1:]:
        if c == cols:
            rows = rows + t[h + 1:]
    missing = [k for k in fields if k not in cols]
    if head < 0 or missing:
        sample = "、".join(str(c) for c in (rows[head] if head >= 0 else (rows[0] if rows else [])) if c not in (None, ""))
        raise ReadError(f"{label or os.path.basename(path)}：找不到字段 {'、'.join(missing or list(fields))}。"
                        f"表头是：{sample or '（空）'}。请检查文件，或在工具包里补充这一列的其他叫法")
    out = []
    for n, row in enumerate(rows[head + 1:], head + 2):
        if not any(c not in (None, "") for c in row):
            continue
        item, bad = {"_src": f"{label or os.path.basename(path)} 第 {n} 行"}, []
        for std, idx in cols.items():
            raw = row[idx] if idx < len(row) else None
            kind = types.get(std, "text")
            if raw in (None, ""):
                item[std] = None
            elif kind == "number":
                item[std] = to_number(raw)
                if item[std] is None:
                    item[std] = raw
                    bad.append(std)
            elif kind == "date":
                item[std] = to_date(raw)
                if item[std] is None:
                    item[std] = raw
                    bad.append(std)
            else:
                item[std] = str(raw).strip()
        item["_bad"] = bad
        out.append(item)
    return out
