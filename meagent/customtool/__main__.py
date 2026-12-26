"""
命令行：
  python -m meagent.customtool list               列出工具包（管理员视角）
  python -m meagent.customtool demo <文件夹> [种类]  在指定文件夹里生成示例数据，种类：
        bank 银行对账 / invoice 发票报销 / expense 费用分析 / contract 合同 / fx 外币折算 / all 全部（默认）
  python -m meagent.customtool examples           把删掉的示例工具包重新装回来
示例数据故意放了一些问题，用来演示工具包怎么发现和处理：
  银行对账：对方户名为空、流水号重复、金额录错、两边各有未达账项；
  发票报销：发票号码重复、金额 + 税额不等于价税合计、报销金额和发票不一致、有发票没报销、有一张是图片（文字识别）；
  费用分析：异常大额招待费、差旅费连续上涨、同一供应商同一天拆成几笔、月末集中报销；
  合同：缺到期日期、已过期、即将到期、超过 100 万；外币折算：一个查不到汇率的币种、一笔大额。
"""
from __future__ import annotations

import datetime as dt
import os
import random
import sys

BANK = [
    ("交易日期", "交易流水号", "对方户名", "摘要", "发生额"),
    (dt.date(2026, 11, 2), "B20261102001", "北京华通科技有限公司", "货款", 58000.00),
    (dt.date(2026, 11, 5), "B20261105002", "上海明远贸易有限公司", "采购付款", -23650.50),
    (dt.date(2026, 11, 8), "B20261108003", "", "服务费", 12000.00),
    (dt.date(2026, 11, 12), "B20261112004", "国家税务总局", "缴税", -8650.00),
    (dt.date(2026, 11, 12), "B20261112004", "国家税务总局", "缴税", -8650.00),
    (dt.date(2026, 11, 18), "B20261118005", "杭州云帆网络有限公司", "货款", 31500.00),
    (dt.date(2026, 11, 25), "B20261125006", "员工工资", "代发工资", -96000.00),
    (dt.date(2026, 11, 30), "B20261130007", "银行", "账户管理费", -25.00),
]
LEDGER = [
    ("记账日期", "凭证号", "摘要", "金额"),
    (dt.date(2026, 11, 2), "记-001", "收北京华通货款", 58000.00),
    (dt.date(2026, 11, 3), "记-002", "付上海明远采购款", -23650.50),
    (dt.date(2026, 11, 8), "记-003", "收服务费", 1200.00),
    (dt.date(2026, 11, 12), "记-004", "缴纳增值税", -8650.00),
    (dt.date(2026, 11, 20), "记-005", "收杭州云帆货款", 31500.00),
    (dt.date(2026, 11, 25), "记-006", "发放工资", -96000.00),
    (dt.date(2026, 11, 29), "记-007", "开出支票付房租（未兑付）", -15000.00),
]


INVOICES = [  # (文件名, 发票号码, 开票日期, 销售方, 项目, 金额, 税额, 价税合计)
    ("办公用品.pdf", "24312000000123456781", "2026年11月03日", "上海明远贸易有限公司", "办公用品", 1000.00, 130.00, 1130.00),
    ("会议费.pdf", "24312000000123456782", "2026年11月06日", "杭州西湖国际酒店有限公司", "会议服务", 8000.00, 480.00, 8480.00),
    ("会议费-再次提交.pdf", "24312000000123456782", "2026年11月06日", "杭州西湖国际酒店有限公司", "会议服务", 8000.00, 480.00, 8480.00),
    ("培训费.pdf", "24312000000123456783", "2026年11月12日", "北京知行教育咨询有限公司", "培训服务", 5000.00, 300.00, 5800.00),
    ("软件服务.pdf", "24312000000123456784", "2026年11月20日", "深圳云图软件有限公司", "软件服务", 12000.00, 720.00, 12720.00),
]
TAXI = ("出租车.png", "24312000000123456785", "2026年11月21日", "北京首汽出租汽车有限公司", "客运服务", 97.09, 2.91, 100.00)
CLAIMS = [
    ("报销单号", "报销人", "部门", "发票号码", "报销金额", "报销日期"),
    ("BX-1101", "张伟", "行政部", "24312000000123456781", 1130.00, dt.date(2026, 11, 5)),
    ("BX-1102", "李娜", "销售部", "24312000000123456782", 8480.00, dt.date(2026, 11, 8)),
    ("BX-1103", "李娜", "销售部", "24312000000123456782", 8480.00, dt.date(2026, 11, 15)),
    ("BX-1104", "王强", "人事部", "24312000000123456783", 5800.00, dt.date(2026, 11, 14)),
    ("BX-1105", "赵敏", "研发部", "24312000000123456784", 12270.00, dt.date(2026, 11, 22)),
    ("BX-1106", "张伟", "行政部", "24312000000123456785", 100.00, dt.date(2026, 11, 22)),
    ("BX-1107", "刘洋", "销售部", "24312000000123456799", 2300.00, dt.date(2026, 11, 28)),
]


def _invoice_text(no, date, seller, item, amount, tax, total) -> list[str]:
    return ["电子发票（增值税专用发票）", f"发票号码：{no}", f"开票日期：{date}",
            "购买方 名称：北京示例科技有限公司", f"销售方 名称：{seller}",
            "项目名称  金额  税率  税额", f"{item}  {amount:.2f}  6%  {tax:.2f}",
            f"合 计 ¥{amount:.2f} ¥{tax:.2f}", f"价税合计（大写）（略） （小写）¥{total:.2f}"]


def _xlsx(path: str, title: str, rows: list) -> str:
    import openpyxl
    os.makedirs(os.path.dirname(path), exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    if title:
        ws.append([title])
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    return path


def _font() -> str:
    for path in ("/System/Library/Fonts/STHeiti Medium.ttc", "/System/Library/Fonts/PingFang.ttc",
                 "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
        if os.path.exists(path):
            return path
    return ""


def _demo_bank(folder: str) -> list[str]:
    return [_xlsx(os.path.join(folder, "银行流水", "2026-11.xlsx"), "银行流水（示例数据）", BANK),
            _xlsx(os.path.join(folder, "账簿", "总账-2026-11.xlsx"), "账簿（示例数据）", LEDGER)]


def _demo_invoice(folder: str) -> list[str]:
    import pymupdf
    out = []
    os.makedirs(os.path.join(folder, "发票"), exist_ok=True)
    for name, *fields in INVOICES:
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=320)
        for i, line in enumerate(_invoice_text(*fields)):
            page.insert_text((40, 40 + i * 28), line, fontname="china-s", fontsize=13)
        path = os.path.join(folder, "发票", name)
        doc.save(path)
        doc.close()
        out.append(path)
    font = _font()
    if font:
        from PIL import Image, ImageDraw, ImageFont
        name, *fields = TAXI
        im = Image.new("RGB", (1100, 560), "white")
        draw, f = ImageDraw.Draw(im), ImageFont.truetype(font, 30)
        for i, line in enumerate(_invoice_text(*fields)):
            draw.text((40, 30 + i * 58), line, fill="black", font=f)
        path = os.path.join(folder, "发票", name)
        im.save(path)
        out.append(path)
    out.append(_xlsx(os.path.join(folder, "报销单", "2026-11 报销单.xlsx"), "", CLAIMS))
    return out


def _demo_expense(folder: str) -> list[str]:
    rnd = random.Random(7)
    people = ["张伟", "李娜", "王强", "赵敏", "刘洋", "陈静"]
    depts = {"张伟": "行政部", "李娜": "销售部", "王强": "人事部", "赵敏": "研发部", "刘洋": "销售部", "陈静": "财务部"}
    kinds = {"差旅费": (800, 3000, ["携程商旅", "中国国航", "如家酒店"]), "办公费": (100, 900, ["京东", "得力文具"]),
             "招待费": (500, 2500, ["全聚德", "海底捞", "西贝"]), "交通费": (30, 300, ["滴滴出行", "首汽约车"])}
    rows = [("日期", "部门", "费用类别", "报销人", "供应商", "金额")]
    growth = {6: 1.0, 7: 1.0, 8: 1.05, 9: 1.3, 10: 1.7, 11: 2.6}
    for month in range(6, 12):
        for _ in range(40):
            kind = rnd.choice(list(kinds))
            lo, hi, vendors = kinds[kind]
            who = rnd.choice(people)
            amount = round(rnd.uniform(lo, hi) * (growth[month] if kind == "差旅费" else 1), 2)
            rows.append((dt.date(2026, month, rnd.randint(1, 26)), depts[who], kind, who, rnd.choice(vendors), amount))
        for day in (28, 29, 30):
            rows.append((dt.date(2026, month, day), "销售部", "招待费", "刘洋", "全聚德", float(rnd.choice([2000, 3000]))))
    rows.append((dt.date(2026, 11, 16), "销售部", "招待费", "刘洋", "金悦会所", 48000.00))
    for amount in (4800.00, 4900.00, 4950.00):
        rows.append((dt.date(2026, 11, 18), "行政部", "办公费", "张伟", "京东", amount))
    rows[1:] = sorted(rows[1:], key=lambda r: r[0])
    return [_xlsx(os.path.join(folder, "费用明细", "2026 下半年费用.xlsx"), "费用明细（示例数据）", rows)]


def _demo_contract(folder: str) -> list[str]:
    import docx
    import pymupdf
    today = dt.date.today()
    items = [
        ("HT-2026-001", "办公楼租赁合同", "北京示例科技有限公司", "北京华茂物业管理有限公司", "1,200,000.00",
         today - dt.timedelta(days=300), today + dt.timedelta(days=25)),
        ("HT-2026-002", "软件服务合同", "北京示例科技有限公司", "深圳云图软件有限公司", "180,000.00",
         today - dt.timedelta(days=200), today + dt.timedelta(days=180)),
        ("HT-2026-003", "保洁服务合同", "北京示例科技有限公司", "北京洁美家政服务有限公司", "36,000.00",
         today - dt.timedelta(days=380), today - dt.timedelta(days=12)),
        ("HT-2026-004", "设备采购合同", "北京示例科技有限公司", "上海明远贸易有限公司", "86,500.00",
         today - dt.timedelta(days=30), None),
    ]
    os.makedirs(os.path.join(folder, "合同"), exist_ok=True)
    out = []
    for i, (no, name, a, b, money, signed, end) in enumerate(items):
        lines = [name, f"合同编号：{no}", f"甲方（委托方）：{a}", f"乙方（服务方）：{b}",
                 f"一、合同金额：合同总金额人民币 ¥{money} 元。", "二、付款方式：按季度支付。",
                 f"签订日期：{signed:%Y年%m月%d日}", f"生效日期：{signed:%Y年%m月%d日}"]
        if end:
            lines.append(f"到期日期：{end:%Y年%m月%d日}")
        if i == 1:
            doc = pymupdf.open()
            page = doc.new_page(width=595, height=400)
            for j, line in enumerate(lines):
                page.insert_text((40, 40 + j * 30), line, fontname="china-s", fontsize=13)
            path = os.path.join(folder, "合同", f"{no} {name}.pdf")
            doc.save(path)
            doc.close()
        else:
            d = docx.Document()
            for line in lines:
                d.add_paragraph(line)
            path = os.path.join(folder, "合同", f"{no} {name}.docx")
            d.save(path)
        out.append(path)
    return out


def _demo_fx(folder: str) -> list[str]:
    rows = [("日期", "币种", "金额", "说明"),
            (dt.date(2026, 11, 3), "USD", 1200.00, "海外云服务器"),
            (dt.date(2026, 11, 9), "EUR", 860.00, "展会报名费"),
            (dt.date(2026, 11, 15), "JPY", 152000.00, "样品采购"),
            (dt.date(2026, 11, 21), "USD", 9800.00, "软件授权（年费）"),
            (dt.date(2026, 11, 26), "XYZ", 500.00, "币种填错的记录")]
    return [_xlsx(os.path.join(folder, "外币费用", "2026-11 外币费用.xlsx"), "外币费用（示例数据）", rows)]


DEMOS = {"bank": _demo_bank, "invoice": _demo_invoice, "expense": _demo_expense, "contract": _demo_contract, "fx": _demo_fx}


def write_demo(folder: str, kind: str = "all") -> list[str]:
    out = []
    for name, fn in DEMOS.items():
        if kind in ("all", name):
            out += fn(folder)
    return out


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "demo" and len(sys.argv) > 2:
        kind = sys.argv[3] if len(sys.argv) > 3 else "all"
        if kind != "all" and kind not in DEMOS:
            print(f"种类只能是 {' / '.join(DEMOS)} / all")
            return 2
        for path in write_demo(os.path.abspath(os.path.expanduser(sys.argv[2])), kind):
            print("已生成", path)
        print("把这个文件夹添加为任务文件夹，发送任务时在输入框右上方选择对应的工具包即可。")
        return 0
    if cmd == "examples":
        from meagent.customtool import store
        added = store.install_examples()
        print("已装回：" + "、".join(added) if added else "示例工具包都在，不需要装回。")
        return 0
    if cmd == "list":
        from meagent.customtool import store
        for tk in store.list_for({"role": "root", "kb_folders": [""]}):
            print(f"{tk['id']:20s} {tk['name']}（{'、'.join(tk['scope_labels'])}）")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
