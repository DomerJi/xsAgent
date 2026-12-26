# Agent 实战项目（LangGraph + LangChain 生态）

一个**可运行**的 Agent 闭环：Planning（规划）→ Memory（记忆）→ Tool Use（工具）→ Reflection（反思），用 LangGraph 的 StateGraph 编排，含全栈接口与前端。

## 界面预览

主界面：左侧是任务列表，右侧是对话。普通对话不访问本地文件。

![主界面](docs/images/ui-overview.png)

任务文件夹：每个文件夹是一个任务，点开后可改文件权限和写文件/命令权限。

<img src="docs/images/ui-tasks.png" alt="任务与权限" width="200" />

知识库：查看可检索文件数、切片数、Elasticsearch 和向量模型状态；管理员可增量更新或重新建立。

<img src="docs/images/ui-knowledge.png" alt="知识库" width="300" />

账号菜单：修改密码、用户管理、模型设置、我的长期偏好、退出登录。

<img src="docs/images/ui-account-menu.png" alt="账号菜单" width="200" />

## 一、快速开始

### 一键启动（推荐）
- macOS：在访达里双击 `start.command`（第一次如提示无法验证开发者：右键 → 打开）；或终端运行 `scripts/start.sh`。
- Windows：双击 `start.bat`。没有 Python 3.10+ 时会询问是否自动安装（用 uv 下载 Python 3.12 到用户目录，不需要管理员权限；失败时再试 winget）；依赖从默认源装失败会自动改用清华镜像。知识库和 macOS 一样：双击 `kb_setup.bat` 下载 Windows 版 Elasticsearch、BGE-M3 向量模型、Gemma 3 4B 本地模型和预编译的 llama-cpp-python（不需要 Visual Studio），之后 `start.bat` / `stop.bat` 会顺带启停 Elasticsearch。Windows 没有系统沙箱，命令执行默认关闭，只能运行内置 Office 脚本。
- 关闭服务：macOS 双击 `stop.command`（或 `scripts/stop.sh`），Windows 双击 `stop.bat`；也可以直接关掉启动时的终端窗口。
- 第一次会自动创建 `.venv`、安装依赖；之后再双击几秒就能打开 http://127.0.0.1:8000/ 。
- 大模型（接口地址、模型名、API Key）由管理员登录后设置：没配置时登录会自动弹出「模型设置」，以后在账号菜单 →「模型设置」修改，可先「测试连接」。保存到本机 `config.local.env`，立即生效；API Key 只写不读，页面上不会显示。
- 手机访问：手机和电脑连同一个 WiFi，点页面右上角「连接」，用相机扫码打开，再用账号登录。服务会接受这台电脑当前局域网地址的访问；其他 Host 仍会被拒绝。macOS 防火墙若弹出询问，选允许。
- 打包给别的电脑：运行 `scripts/pack.sh`，把 `dist/` 里的 zip 拷过去解压后双击启动即可。包里不含密钥、对话记录和授权文件夹清单。
- 带当前配置一起移植：双击 `export.command`（或 `scripts/export.sh [--kb] [--users]`），几秒生成 `dist/agent-export-日期.tar.gz`（约 300 KB）。包含代码、本机配置（密钥清空）、工具包和接口连接；`--kb` 加知识库原文件，`--users` 加用户账号。不含 `vendor/` 和 `.venv/`，新电脑按包里的 `MIGRATE.txt` 运行 `start.command`、`kb_setup.command` 自动装好。

### 手动启动（在项目根目录）
```bash
.venv/bin/python -m meagent.cli "分析 LangGraph 与 LangChain 的区别，并给出选型建议"   # 命令行跑
.venv/bin/uvicorn meagent.api:app --reload --port 8000                              # 起服务
scripts/test.sh                                                                     # 跑全部测试（每个文件单独进程）
scripts/test.sh kb stream                                                           # 只跑 tests/test_kb.py、test_stream.py
```
跑测试前先装一次开发依赖：`.venv/bin/pip install -r requirements-dev.txt`。

### 日常维护
- **备份**：服务运行时每 24 小时自动备份账号库、对话记录、知识库清单和密钥到 `data/backups/`，保留 7 份（`BACKUP_DIR`、`BACKUP_KEEP` 可改）。
  手动：`.venv/bin/python -m meagent.backup now|list`；恢复要先关闭服务，再 `.venv/bin/python -m meagent.backup restore <文件名>`，恢复前的文件会先挪到 `data/pre-restore-时间/`。
- **日志**：`data/logs/agent.log`，每天零点滚动，保留 14 天（`LOG_KEEP_DAYS`）。每个任务一行 `task {...}`，含耗时、工具和模型调用次数、token 数和估算费用（价格用 `LLM_PRICE_DEFAULT` / `LLM_PRICES` 设置）。
- **知识库相关度阈值**：每次增量更新 / 重新建立后按当前资料自动校准，知识库弹窗里能看到当前阈值；
  手动校准 `.venv/bin/python -m meagent.kb calibrate`；想固定阈值就在 `config.local.env` 写 `KB_MIN_RELEVANCE` / `KB_STRONG_RELEVANCE`。
- **联网搜索**：默认解析必应网页；在 `config.local.env` 写 `SEARCH_PROVIDER=bocha|tavily|brave` 和 `SEARCH_API_KEY=...` 改用正式搜索接口，接口失败时自动退回必应网页。
- **工具包（自定义流程）**：按固定步骤处理文件，数字都由程序算，大模型只负责提取字段和最后的分析。
  - 能读：Excel / CSV、Word 和 PDF 里的表格；从图片、扫描件、PDF、Word 里提取字段（自带发票、合同两套字段）；
    调用管理员配置的接口（跨系统查数据）。图片用 macOS / Windows 自带的文字识别（离线免费）；其他系统在
    `config.local.env` 配置视觉模型 `VISION_MODEL`（可选 `VISION_BASE_URL` / `VISION_API_KEY`），`OCR_ENGINE` 可强制指定。
  - 能做：必填 / 格式 / 重复 / 取值范围 / 金额勾稽 / 到期预警校验，按关键字段补字段、公式计算，两份数据逐条核对、合计比较，
    异常值（四分位距或标准差，可分组）、趋势预警（环比大涨大跌、连续上涨）、规律发现（集中度、整数金额、拆分报销、月末集中）。
  - 不合格或异常的数据按配置标记、跳过、停止，或弹出选项问你；最后大模型做分析（可选因果分析），可导出异常清单 Excel（保留 30 天）。
  - 在可写任务里选择工具包会创建「工具包同名」文件夹和输入文件夹（已存在不动，也兼容放在任务根目录的素材）。
    运行后，报告.md 和异常清单.xlsx 保存到「工具包同名/结果_月_日_时_分」。只读任务不会创建目录或落盘，仍可在页面查看和下载结果。
  - 包含仅本地处理的知识库资料时，工具包使用本地解析和规则，不把受限资料发送给云端 OCR、字段提取或报告分析，也不把这轮内容带入后续云端对话。
  - 发送任务前在输入框右上方选择工具包；管理员在任务文件夹里选择时会绑定为这个任务的默认工具包；缺少文件、接口密钥没配时会先列出来。
  - 新建：工具包面板里「新建工具包」，用一句话描述流程，大模型参考样例文件生成配置草稿，检查、修改后保存（也可以直接写 JSON）。
    所有登录用户都能建；普通用户只能共享给自己有权限的知识库文件夹（不写就只有自己能用），只能读有权限的知识库、用有权限的接口。
  - 谁能用和知识库权限一致（scope 写知识库文件夹）；创建人和管理员能修改、删除，删除前要输入自己的登录密码。
  - 接口连接只有管理员能配置（工具包面板 →「接口连接」）：密钥不写进配置，写环境变量名，值放 `config.local.env`；
    只能访问配置的地址、不跟随跳转、返回最多 5 MB；默认不允许访问内网和本机地址，内网系统要打开 `allow_private`。
  - 工具包放在 `data/customtools/`（接口连接在其中的 `connectors/`），格式见 `meagent/customtool/model.py` 和 `connectors.py`。
    自带示例：月度银行对账、发票报销核对、费用异常与趋势分析、合同要素与到期检查、外币费用折算（汇率接口，需要外网）。
    生成示例数据：`.venv/bin/python -m meagent.customtool demo <文件夹>`；示例删掉后装回：`.venv/bin/python -m meagent.customtool examples`。
- **PPT、Word、Excel 和图片**（管理员，任务里授权可写文件夹）：说“把素材文件夹里的资料做成汇报 PPT”即可。
  - PPT 由 `skills/office-docs/scripts/make_pptx.py` 生成可编辑的 16:9 .pptx：12 种版式（封面、章节、要点、两栏、图文、整页图、表格、原生图表、关键数字、引用、流程、结束页），
    4 套主题（商务蓝、科技深色、简约灰、中国红）；自动选字号，要点、表格、流程放不下自动拆成「（续）」页；回答里附每页大纲。
  - `read_image` 工具查看授权文件夹里的图片：格式、尺寸、拍摄信息和图中文字（文字识别同上）；配置了 `VISION_MODEL` 还会描述画面。
    PPT 和 Word（`![说明](素材/图.png)`）都能插图，按比例缩放不拉伸，图片只能用授权文件夹里的相对路径。
  - 管理员在可读或可写任务中可用 `read_document` 预览 Word、PDF 和 Excel；它不修改原件，也不会把预览当成整份文档。
  - macOS 访达的空格预览打不开带演讲备注的 PPT（会一直转圈），用 PowerPoint 或 WPS 打开正常；所以只在你要演讲稿/备注时才写备注。
- **天气**：`weather_tool` 用 Open-Meteo（免费、不需要 key），任务里提到天气、气温、下雨等才会提供给规划模型；查不到时改用联网搜索。

## 二、目录结构
```
start.command / stop.command / start.bat / stop.bat   双击启动、关闭
kb_setup / kb_update / kb_rebuild / reset_root.command 知识库安装与更新、重设 root 密码（Windows 是同名的 .bat）
config.example.env → config.local.env                 配置模板 → 本机配置（含 API Key，不打包）
meagent/                代码
  paths.py              所有固定位置（项目根、data/、skills/、模型目录）的唯一来源
  config.py             配置与密钥、模型参数
  api.py                FastAPI 接口
  migrate.py            把旧版本放在根目录的数据搬进 data/（启动时自动运行）
  cli.py                命令行调试入口
  backup.py / logs.py   自动备份、运行日志
  agent/                graph（状态图节点与编排）、runtime（checkpoint 与结果整理）、records（调用记录）、
                        state、prompts、policy（工具可用性与兜底判断）、llm（模型工厂、路由与费用估算）、
                        local_llm（本地小模型）、memory（短期 + 长期记忆，长期记忆用 BGE-M3 向量检索）、
                        streams（最终回答的流式输出）
  tools/                registry（工具清单）、web（搜索/百科/天气/计算）、skills（skill 机制）、
                        workspace（授权文件夹、文件与命令、系统沙箱）
  customtool/           工具包：model（配置格式）、store（保存与权限）、readers（读表格）、docs（文档文字和文字识别）、
                        extract（提取字段）、ops（校验/核对/计算/异常值/趋势/规律）、connectors（接口连接）、
                        runner（运行前检查、按步骤执行、分支处理、报告和导出）、wizard（创建向导）、examples/（示例）
  kb/                   本地知识库（解析、切片、向量、Elasticsearch 检索）、calibrate（相关度阈值校准）；
                        python -m meagent.kb update|rebuild|status|calibrate
  auth/                 users（用户、会话、权限）、auth_core（密码哈希）、reset_root
static/                 对话式前端：index.html（页面结构）、app.css、app.js
skills/                 skill（SKILL.md + references/ + scripts/）
meKnowledge/            知识库原文件（不打包）
data/                   运行时数据：账号库、对话记录、知识库索引、密钥、Elasticsearch 数据和日志（权限 700，不打包）
vendor/                 Elasticsearch 和本地模型（不打包）
scripts/                start / stop / pack / kb_services / kb_setup / test（Windows 用 kb_services.ps1、kb_setup.ps1）
tests/                  固定测试题，运行时数据放临时目录，不碰 data/
docs/                   说明文档和界面截图（docs/images/）
```

任何人都不能把项目目录（含 data/）选作任务文件夹，命令沙箱也禁止读写它。没有可用系统沙箱时不提供 `run_shell`；内置 Office 生成脚本和普通文档读写仍按任务权限运行。

## 三、四大机制落地对照
- **Planning**：`plan` 节点用 Plan-and-Execute 产出 JSON 步骤；难任务路由强模型。
- **Memory**：`retrieve_memory` 按语义取长期记忆（BGE-M3 向量，回答风格类偏好总会带上）；`messages` 为短期窗口；`summarize_messages` 压缩防溢出。
- **Tool Use**：`meagent/tools/registry.py` 用 `@tool` + description 描述边界；异常返回结构化错误供重试。
- **Reflection**：`reflect` 节点自检，`route_after_reflect` 失败回灌 `execute` 重试，超限前进防死循环。

## 四、生产化 checklist
- 高并发：异步 + 队列 + 限流；checkpoint 换 Postgres。
- 高可用：多副本、健康检查、降级到小模型。
- 可观测：已有按天滚动的运行日志和每个任务的 token / 费用统计；可再接 astream_events 打点。
- 安全：工具白名单、越权拦截、密钥托管。
- 评测：离线评测集 + A/B，持续优化提示词与路由阈值。

## 五、二次开发建议
1. 长期记忆条数很多（上万）时，改用向量库存储。
2. 用 `Send` 做多 Agent 并行扇出（`meagent/agent/graph.py` 末尾有示例）。
3. 接入 Human-in-the-loop：敏感工具前 `interrupt` 等审批。
4. 增加 DeepResearch 模式：检索-反思迭代 + 引用溯源。

## auth_secret 是什么
data/auth_secret 是这台机器上的一把随机密钥，32 字节，第一次启动时自动生成，权限 600，只有你的 macOS 账号能读。保存密码分两步：先用这把密钥对密码做一次 HMAC 运算，再用 argon2id 算出哈希，数据库里只存最后的哈希。

好处：即使有人把 users.sqlite 拷走，没有这把密钥也没法离线暴力猜密码。
代价：这个文件丢了，或者把 users.sqlite 单独拷到另一台电脑上，所有旧密码都会失效。自动备份会连同这个文件一起备份，所以从备份恢复不受影响。
不要删除，也不要发给别人。 如果真的丢了，可以用 reset_root.command 重设 root 密码，再由管理员重置其他人的密码。
