"""生成 Excel 表格（.xlsx）：多个工作表，表头加粗冻结，自动列宽，数字保持数值，= 开头的写成公式。

参数（标准输入 JSON）：
  path       输出文件，授权文件夹里的相对路径，如 "人员对比.xlsx"
  sheets     工作表列表，每个为 {"name": "表名", "headers": ["列1", ...], "rows": [[值, ...], ...]}
  overwrite  可选，文件已存在时是否覆盖，默认 false
"""
import re

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from _common import ScriptError, output_path, run, save

MAX_ROWS = 20000
NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


def _sheet_name(name: str, used: set) -> str:
    clean = re.sub(r"[\[\]:*?/\\]", "", str(name or "").strip())[:31] or "Sheet"
    base, n = clean, 2
    while clean in used:
        clean = f"{base[:28]}_{n}"
        n += 1
    used.add(clean)
    return clean


def _value(v):
    if isinstance(v, (int, float)) or v is None:
        return v
    text = str(v).strip()
    # 手机号、身份证号、以 0 开头的编号保持文本，否则 Excel 会改成科学计数或丢掉前导 0
    digits = text.lstrip("-").replace(".", "")
    if len(digits) >= 11 or (len(text) > 1 and text.startswith("0") and not text.startswith("0.")):
        return text
    if NUMBER.match(text):
        return float(text) if "." in text else int(text)
    return text


def _width(v) -> int:
    text = str(v if v is not None else "")
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)


def main(data: dict) -> str:
    sheets = data.get("sheets")
    if not isinstance(sheets, list) or not sheets:
        raise ScriptError("缺少 sheets（至少一个工作表）")
    full, shown = output_path(data, ".xlsx")
    wb = Workbook()
    wb.remove(wb.active)
    used: set = set()
    thin = Side(style="thin", color="D1D5DB")
    total = 0
    for sheet in sheets:
        if not isinstance(sheet, dict):
            raise ScriptError("sheets 里的每一项都要是 {name, headers, rows}")
        headers = [str(h) for h in sheet.get("headers") or []]
        rows = sheet.get("rows") or []
        if len(rows) > MAX_ROWS:
            raise ScriptError(f"一个工作表最多 {MAX_ROWS} 行")
        ws = wb.create_sheet(_sheet_name(sheet.get("name"), used))
        widths: dict[int, int] = {}
        if headers:
            ws.append(headers)
            for j, h in enumerate(headers, 1):
                c = ws.cell(row=1, column=j)
                c.font = Font(bold=True)
                c.fill = PatternFill("solid", fgColor="F3F4F6")
                c.border = Border(bottom=thin)
                c.alignment = Alignment(vertical="center")
                widths[j] = _width(h)
        for row in rows:
            values = [_value(v) for v in (row if isinstance(row, list) else [row])]
            ws.append(values)
            for j, v in enumerate(values, 1):
                widths[j] = max(widths.get(j, 0), _width(v))
                if isinstance(v, str) and len(v) > 40:
                    ws.cell(row=ws.max_row, column=j).alignment = Alignment(wrap_text=True, vertical="top")
        for j, w in widths.items():
            ws.column_dimensions[get_column_letter(j)].width = min(max(w + 2, 8), 60)
        if headers:
            ws.freeze_panes = "A2"
            if rows:
                ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"
        total += len(rows)
    save(wb, full)
    return f"已生成 Excel：{shown}（{len(sheets)} 个工作表，共 {total} 行数据）"


if __name__ == "__main__":
    run(main)
