---
name: Word、Excel 和 PPT 文档生成
description: 把内容导出成 Word（.docx）、Excel（.xlsx）或 PPT 演示文稿（.pptx，自动排版、主题配色、图表、插图），保存到授权文件夹。用户说“导出 Word/Excel”“做个 PPT/幻灯片/演示文稿/汇报材料”“生成文档/表格文件”“存成 docx/xlsx/pptx”时使用。
roles: [admin]
---

## 什么时候用
- 用户要的是**文件**，不只是回答里的文字：报告、纪要、周报导出为 Word；名单、对比表、统计数据导出为 Excel；汇报、方案、培训材料做成 PPT。
- 只想在页面上看内容时不要用。

## 步骤
1. 先把要导出的内容整理好（可以先按其他 skill 的格式写，如会议纪要、人员对比表）。
2. 要插图时，先用 list_dir 找到图片，再用 read_image 确认内容；只用确认存在的图片。
3. 调用 run_skill_script，一次生成一个文件：
   - Word：`{"skill": "office-docs", "script": "make_docx.py", "input": {"path": "...", "title": "...", "markdown": "..."}}`
   - Excel：`{"skill": "office-docs", "script": "make_xlsx.py", "input": {"path": "...", "sheets": [{"name": "...", "headers": [...], "rows": [[...]]}]}}`
   - PPT：`{"skill": "office-docs", "script": "make_pptx.py", "input": {"path": "...", "title": "...", "theme": "business", "slides": [...]}}`
4. 在最终回答里告诉用户文件保存的相对路径和内容概要；PPT 按脚本返回的“每页大纲”逐页列出。

## 通用参数规则
- `path` 是授权文件夹里的相对路径，用中文文件名也可以，带上日期更好找，如 `周报/2026-第52周.docx`。
- 不要覆盖已有文件；脚本提示已存在时换一个文件名。只有用户明确要求覆盖时才传 `"overwrite": true`。
- 图片路径都是授权文件夹里的相对路径，如 `素材/产品图.png`（支持 png/jpg/gif/bmp/tif/webp，最大 20 MB）。
- 数据来自知识库或文件时如实填写，缺失的写“未提及”，不要编造。

## Word
- `markdown` 支持：`#` 标题、段落、`-` 列表、`1.` 编号、`|` 表格、`>` 引用、代码块、`**加粗**`。内容要完整，不要写“略”。
- 插图：单独一行写 `![图片说明](素材/图.png)`，图片居中、按比例缩放，说明文字显示在图下方。

## Excel
- 每行的值个数和 `headers` 一致；数字直接写数字（不要带千分位逗号和单位，单位写进表头，如“金额（元）”）；
  手机号、身份证号写成字符串；需要合计时可以写公式字符串，如 `"=SUM(C2:C10)"`。
- 一个工作表最多 20000 行。

## PPT
顶层参数：`path`；`title`（有就自动生成封面，可配 `subtitle` / `author` / `date`）；
`theme`：`business` 商务蓝（默认）、`tech` 科技深色、`minimal` 简约灰、`red` 中国红。
`slides` 每页一个对象，`layout` 选下面一种；每页可带 `notes`（演讲备注，只在用户要演讲稿/备注时写）。

| layout | 用途 | 字段 |
|---|---|---|
| section | 章节过渡页 | title，可选 index（如 "01"）、subtitle |
| bullets | 要点 | title，bullets（字符串，或 {"text": "...", "sub": ["二级要点"]}），可选 text（导语） |
| two_column | 对比 / 两类 | title，left 和 right：{"heading": "...", "bullets": [...]} |
| image | 图文 | title，image，可选 bullets、text、caption、image_side（"left"/"right"）、fit（"contain"/"cover"） |
| full_image | 整页大图 | image，可选 title、caption |
| table | 表格 | title，headers，rows（每行个数和 headers 一致），可选 caption |
| chart | 原生图表 | title，chart（column/bar/line/pie/doughnut），categories，series：[{"name": "...", "values": [数字]}]，可选 bullets |
| big_number | 关键数字 | 可选 title，numbers：[{"value": "35%", "label": "收入增长"}]（最多 4 个） |
| quote | 金句 / 引用 | text，可选 author |
| steps | 流程 / 时间线 | title，steps：[{"title": "调研", "text": "1 月完成"}] |
| ending | 结束页 | 可选 title（默认“谢谢”）、subtitle |

排版规则（脚本会自动选字号、超量自动拆成“（续）”页，但内容要先写好）：
- 先列大纲再写页：封面 → 每章一个 section → 内容页 → ending。10 分钟汇报约 8–12 页。
- 一页只讲一件事；标题直接写结论（“收入同比增长 **35%**”，而不是“收入情况”），可用 `**加粗**` 突出关键数字。
- 每页要点不超过 6 条、每条不超过 30 个字；数字对比用 chart 或 big_number，明细用 table（每页不超过 10 行），流程用 steps（不超过 5 步）。
- 版式要有变化，不要整套都是 bullets；有图片素材时优先用 image / full_image。
- 图表数值只写数字（不要带单位和逗号），单位写进标题或系列名；pie 只用一个系列。
