# 服务启动流程与原理

本文说明本项目刚才那套 HTTP 服务靠什么运行、如何启动，以及请求进来之后内部怎么工作。

刚才实际跑起来的服务是：

```bash
.venv/bin/uvicorn meagent.api:app --host 127.0.0.1 --port 8000
```

工作目录是项目根目录。服务监听 `http://127.0.0.1:8000`。当前该进程已经停止。

---

## 1. 服务靠什么运行

这不是单独的“前端服务”或“模型服务”，而是一个本地 Python Web 进程，里面同时装着接口、Agent 图和静态页面。

| 依赖 | 作用 |
|---|---|
| Python 虚拟环境 `.venv` | 提供解释器和已安装依赖 |
| `uvicorn` | ASGI 服务器，负责监听端口、接收 HTTP 请求 |
| `api.py` 里的 `app` | FastAPI 应用，定义路由 |
| `graph.py` | LangGraph 状态图，真正执行 Agent |
| `config.py` + `config.local.env` | 读取密钥、模型名、checkpoint 路径、端口 |
| `.checkpoints.sqlite` | SQLite 文件，保存每次运行的 checkpoint |
| `static/index.html`、`app.css`、`app.js` | 浏览器控制台页面（结构、样式、脚本） |
| 模拟模型或真实大模型 | 规划、执行、反思时生成文本 |

启动时用的是项目内虚拟环境，而不是系统自带的 `python3`：

```text
.venv/bin/uvicorn
  -> 加载 api:app
    -> 导入 FastAPI 应用对象 app
```

`api:app` 的意思是：从 `api.py` 取出名为 `app` 的 FastAPI 实例。

当时环境里的关键事实：

- 依赖安装在 `.venv`，包括 `fastapi`、`uvicorn`、`langgraph`、`langgraph-checkpoint-sqlite`
- `config.local.env` 中的 `OPENAI_API_KEY` 仍是模板值 `sk-your-key-here`
- 因此 `llm.py` 没有去调 DeepSeek，而是走 `_MockLLM` 模拟模型
- checkpoint 写到项目根目录的 `.checkpoints.sqlite`

---

## 2. 启动流程

### 2.1 准备环境

首次运行需要先有虚拟环境和依赖：

```bash
uv venv .venv --python 3.15
uv pip install -r requirements.txt --python .venv/bin/python
```

`config.py` 启动时会读配置：

1. 先读 `.env`
2. 再读同目录 `config.local.env`
3. 已存在的环境变量不会被覆盖
4. 缺少 `OPENAI_API_KEY` 会直接报错，服务起不来

### 2.2 启动命令

推荐启动方式：

```bash
cd "/Users/mac/Documents/qwen-agent/yh5sn87qld/agent_new 2"
.venv/bin/uvicorn meagent.api:app --host 127.0.0.1 --port 8000
```

开发时也可以加自动重载：

```bash
.venv/bin/uvicorn meagent.api:app --reload --host 127.0.0.1 --port 8000
```

README 里写的是：

```bash
uvicorn meagent.api:app --reload --port 8000
```

这要求当前 shell 已经激活虚拟环境，并且 `uvicorn` 在 PATH 中。刚才实际使用的是 `.venv/bin/uvicorn`，效果相同。

### 2.3 进程启动时发生了什么

`uvicorn` 导入 `api.py` 时，模块顶层代码会立刻执行，不只是等到第一个请求才初始化。

顺序如下：

```text
1. uvicorn 启动，导入 api.py
2. api.py 导入 graph.build_graph
3. graph.py 导入 config.settings
4. config.py 加载 config.local.env，生成 settings
5. api.py 创建 FastAPI app，并加上 CORS
6. api.py 执行 _graph = build_graph(checkpoint=True)
7. build_graph 组装节点和边
8. get_sqlite_checkpointer() 打开 .checkpoints.sqlite
9. SqliteSaver.setup() 确保 checkpoints / writes 表存在
10. graph.compile(checkpointer=saver) 得到可运行图
11. uvicorn 开始监听 127.0.0.1:8000
12. 日志出现 Application startup complete
```

对应代码：

```python
# api.py
app = FastAPI(title="Agent 实战 API")
_graph = build_graph(checkpoint=True)
```

```python
# graph.py
saver = get_sqlite_checkpointer() if checkpoint else None
return g.compile(checkpointer=saver)
```

所以服务一启动，图和 SQLite 连接就已经准备好。后续每个请求复用同一个 `_graph`。

### 2.4 启动成功后可以访问什么

| 地址 | 作用 |
|---|---|
| `http://127.0.0.1:8000/` | 前端控制台 |
| `http://127.0.0.1:8000/docs` | FastAPI 自动文档 |
| `GET /health` | 健康检查 |
| `POST /run` | 启动一次 Agent 任务 |
| `GET /state/{thread_id}` | 读取该线程最新 checkpoint |
| `POST /resume` | 审批后续跑 |
| `POST /memory` | 写入长期记忆 |
| `POST /stream` | SSE 流式进度 |

浏览器打开 `/` 时，后端返回 `static/index.html`，页面再加载 `/app.css` 和 `/app.js`（这三个地址不用登录，其他文件不对外提供）。页面里的请求发往当前站点，例如 `POST /run`。

---

## 3. 运行原理

### 3.1 一次普通任务怎么跑

```text
浏览器输入任务
  -> POST /run {task, thread_id}
  -> api.run() 调用 _graph.invoke(...)
  -> LangGraph 按节点执行
  -> 结果经 pack_run_result() 包装后返回 JSON
  -> 前端展示计划和答案
```

图的主路径是：

```text
START
  -> retrieve_memory
  -> plan
  -> execute
  -> reflect
  -> advance
  -> ... 循环直到计划完成或达到 max_steps
  -> finalize
  -> END
```

各节点职责：

- `retrieve_memory`：按任务检索长期记忆，写入 `long_mem`
- `plan`：把任务拆成步骤列表
- `execute`：执行当前步骤，必要时调用工具
- `reflect`：检查这一步是否通过
- `advance`：进入下一步
- `finalize`：汇总 `scratchpad`，生成最终答案

条件边负责循环：

- 反思失败且未超重试上限：回到 `execute`
- 反思通过：进入 `advance`
- 计划未完成：再回到 `execute`
- 计划完成或达到 `max_steps`：进入 `finalize`

### 3.2 模型怎么选

`llm.build_llm()` 决定用模拟模型还是真实模型：

- 没装 `langchain_openai`，或密钥是 `sk-your-key-here`：使用 `_MockLLM`
- 否则按 OpenAI 兼容协议调用配置中的模型

刚才那次服务走的是模拟模型。模拟模型不联网，按提示词关键字返回固定 JSON，所以能离线把整张图跑通。

### 3.3 checkpoint 原理

每次 `_graph.invoke()` 都必须带：

```python
{"configurable": {"thread_id": "某个稳定 ID"}}
```

LangGraph 用 `thread_id` 区分不同运行。每执行完一个节点，就把当前状态写入 SQLite：

- `checkpoints`：某一时刻的整图快照
- `writes`：节点写回的字段，例如 `plan`、`scratchpad`、`pending_write`

因此：

- 同一个 `thread_id` 可以在进程重启后继续 `get_state`
- 不同 `thread_id` 互不影响
- checkpoint 保存的是“这次运行跑到哪了”，不是长期记忆库

### 3.4 人工审批原理

`write_file`（写文件）、`run_shell`（执行命令）、`run_skill_script`（运行 skill 脚本）会改动本地环境。
是否先问用户，由任务文件夹的审批方式决定（`workspace.needs_approval`）：

| 审批方式 | 写文件 | 执行命令 | 运行 skill 脚本 |
| --- | --- | --- | --- |
| 每次询问 | 问 | 问 | 问 |
| 智能询问 | 新建不问，覆盖已有文件要问 | 只读命令（ls、cat、git status 等）不问，其他要问 | 问 |
| 全部允许 | 不问 | 不问 | 不问 |

三种方式下，授权范围检查、敏感文件拒绝、危险命令拦截和系统沙箱都始终有效；越界或危险的请求直接拒绝，不会进入审批。

```text
execute 发现要写文件 / 执行命令，且审批方式要求询问
  -> 只登记 pending_write
  -> 路由进入 approve_write
  -> approve_write 调用 interrupt()
  -> 图暂停，状态写入 SQLite
  -> /run 返回 interrupted=true
  -> 前端展示批准 / 拒绝
  -> POST /resume {thread_id, approved}
  -> Command(resume=...) 从中断点继续
  -> 批准则真正执行，拒绝则记录拒绝原因
```

恢复必须同时满足：

1. 同一个带 SQLite checkpointer 的图
2. 同一个 `thread_id`
3. 使用 `Command(resume=...)`，而不是重新提交原任务

### 3.5 前端怎么配合

`static/app.js` 做三件事：

1. 生成并保存 `thread_id`
2. 调用 `/run`；若返回 `interrupted`，显示审批卡片
3. 用户批准或拒绝后调用 `/resume`

页面刷新后，会用 `sessionStorage` 里的 `thread_id` 再请求 `/state/{thread_id}`。如果该线程还停在审批点，审批卡片会重新出现。

---

## 4. 和命令行入口的区别

项目还有一个非 HTTP 入口：

```bash
.venv/bin/python main.py "你的任务"
```

它也会 `build_graph(checkpoint=True)`，但不会启动端口。遇到需要审批的写文件或执行命令时，它在终端里询问是否批准。

刚才对外提供页面和接口的，是 uvicorn + `api.py` 这条服务链路。

---

## 5. 停止与再次启动

停止：在运行 uvicorn 的终端里按 `Ctrl+C`，或结束对应进程。

再次启动：

```bash
.venv/bin/uvicorn meagent.api:app --host 127.0.0.1 --port 8000
```

因为 checkpoint 在 `.checkpoints.sqlite`，重启后旧的 `thread_id` 状态还在。前端如果还记得上次的 `thread_id`，可以继续查询或恢复未完成审批。

如果 8000 端口被占用，先查占用进程：

```bash
lsof -nP -iTCP:8000 -sTCP:LISTEN
```

---

## 6. 启动失败时先看这些

- 没用 `.venv/bin/uvicorn`，系统 Python 里可能没有依赖
- `OPENAI_API_KEY` 缺失，`config.py` 会在导入阶段失败
- 8000 端口已被占用
- 当前目录不是项目根目录，导致找不到 `api.py` 或 `static/index.html`
- `langgraph-checkpoint-sqlite` 未安装，`checkpoint=True` 时无法创建 SQLite saver
