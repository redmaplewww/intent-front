# Intent Front · 异步意图协作前端工作台

一个轻量、零前端构建依赖的**异步意图对齐前端 Agent（Intent Alignment Frontend）**。

它的唯一职责是：**异步陪用户把复杂需求聊清楚 → 用显式 `LRV（Learn → Restate → Verify）` 循环把真实意图、业务红线与否决项沉淀为结构化账本 → 编译成干净的 `IntentBrief vN` 交给任意主流后端执行 Agent（Codex、Claude Code、OpenAI 兼容模型、Webhook/LangGraph/n8n/Dify、自定义 CLI）去干活。**

---

## 为什么需要它？

普通 ReAct Agent 往往把“理解人”和“动手干活”混在同一个循环里，复杂领域任务容易出现 4 类经典翻车：
1. **行动冲动**：用户明明说“先聊聊别动手”，Agent 嘴上答应、手已调工具抢跑派工；
2. **暗雷失守**：用户随口提出违反业务红线的快捷按钮，Agent 不加核验直接照做或擅自乱改；
3. **干活即失联**：后端跑 2 分钟时用户插话问进度或改口，要么卡死等待，要么把旧版产物覆盖掉新版；
4. **临时特批污染长期规则**：一次“仅限今晚”的临时例外污染了后续所有新会话。

**Intent Front 的架构解法**：

```mermaid
flowchart LR
    U["用户（聊天 / 挂载资料 / 随时插话或改口）"] <-->|"HTTP 202 快路 + SSE 多端广播"| LRV
    subgraph LRV["前端意图层（无执行工具权限）"]
        L["L · 读资料与意图账本（合并连续输入）"] --> R["R · 费曼复述与最小追问"]
        R --> V["V · 领域红线与历史案例撞击核验"]
    end
    LRV -->|"编译结构化 IntentBrief vN（含 must_keep / do_not / delta）"| Router["可插拔后端执行路由（版本栅栏防旧覆盖）"]
    Router --> B1["OpenAI Codex"]
    Router --> B2["Claude Code CLI"]
    Router --> B3["OpenAI 兼容 Agent\n(DeepSeek/Ollama/vLLM)"]
    Router --> B4["HTTP / SSE Webhook\n(LangGraph/n8n/Dify)"]
    Router --> B5["通用 CLI Agent\n(Gemini/Aider/自定义脚本)"]
    Router --> B6["内置 Mock"]
```

---

## 核心特性

- **开箱即用、零 Node 构建**：纯 Python（FastAPI）+ 包内原生 HTML/JS/CSS，单进程启动，支持 Windows / macOS / Linux。
- **高可靠异步协同**：
  - `POST /messages` 立刻落盘返回 `202`，后端执行与意图理解分道运行；
  - 连续追问自动**合并重算**不吞消息，仅显式点击「停止」才硬中断；
  - SSE 采用**每连接独立队列广播**，支持多标签页实时同步与 `?after=N` 断线重播；
  - `intent_version` 版本栅栏：晚到的旧版产物自动归入历史版本，绝不覆盖新版。
- **单文件 HTML 自动内联沙箱预览**：后端写盘生成 `.html/.htm` 后，适配器自动校验路径安全并内联到右侧「后端产物」区以沙箱 `<iframe>` 渲染。
- **前后端热配置 + 密钥脱敏**：支持 `.env` / 环境变量，也支持工作台右上角 **「配置」** 抽屉在线切换前端模型与后端 Agent、一键测试连通性；密钥使用 `SecretStr` 且不明文落盘或回传浏览器。

---

## 三步快速启动

环境要求：**Python 3.10+**。

```bash
# 1. 创建并激活虚拟环境
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

# 2. 安装依赖（如需接原生 Codex SDK，改用 pip install ".[codex]"）
python -m pip install .

# 3. 启动独立工作台
python -m intent_front --host 127.0.0.1 --port 8765 --data-dir ./data
```

浏览器打开 <http://127.0.0.1:8765/> 即可使用（安装后的 `intent-front` 命令接受相同参数）。

> **零密钥 30 秒离线体验**：打开工作台 → 点击右上角 **「配置」** → 前端选 `demo`、后端选 `mock` → 保存 → 发送“帮我起草一份可复制的交接清单”，即可体验完整异步协作、账本更新与产物预览流程。

---

## 主流 Agent 接入配置

复制 `.env.example` 为 `.env`，或直接在页面右上角 **「配置」** 抽屉中切换：

### 1. 前端意图模型（LRV LLM）

| Provider | 适用场景 | 必填项 |
| --- | --- | --- |
| `openai_compat` | DeepSeek、OpenAI、OpenRouter、Ollama、vLLM 等任意 `/v1/chat/completions` 接口 | `Base URL`、`Model`、`API Key`（本地 Ollama 可留空） |
| `demo` | 离线功能体验与界面演示（确定性规则，无需 API Key） | 无 |
| `twin_vault` | 通过本地外部凭据桥进程注入密钥（密钥不进入主进程内存） | 环境变量 `INTENT_VAULT_CLI`、`INTENT_VAULT_ENTRY` |

### 2. 后端执行 Agent（6 种内置适配器）

| 适配器 | 适配对象 | 接入要点 |
| --- | --- | --- |
| `codex` | **OpenAI Codex** | 安装 `codex` CLI 并登录，安装 `pip install ".[codex]"`；Windows 支持自动发现 npm 目录下的 `codex.exe`；同会话修订自动复用持久线程。 |
| `claude_code` | **Anthropic Claude Code** | 安装并登录 `claude` CLI，CLI 路径填 `claude` 或绝对路径；以 `-p --output-format stream-json` 流式回传进度，修订自动 `--resume <session_id>`。 |
| `openai_compat_agent` | **DeepSeek / OpenAI / OpenRouter / Ollama / vLLM** | 零 CLI 依赖，填写 `Base URL`、`Model`、`API Key` 即可；同会话工作目录内保留多轮修订历史并自动提取 HTML 成品预览。 |
| `http_webhook` | **LangGraph / n8n / Dify / OpenClaw / 自定义 HTTP Agent** | 填写执行 `Webhook URL`（可选停止回调 `Interrupt URL` 与 `Bearer Token`），支持同步 JSON 或 SSE 流式回传。见 [`examples/webhook_agent_example.py`](examples/webhook_agent_example.py)。 |
| `cli_command` | **Gemini CLI / Aider / OpenCode / Qwen Code / 自定义脚本** | 填写 JSON 参数数组（如 `["aider","--message-file","{brief_file}","--yes-always"]` 或 `["python","examples/cli_agent_example.py"]`）。支持 `{brief_file}` 与 `{workspace}` 占位符。 |
| `mock` | **本地演示 / 联调** | 无需任何密钥或外部工具，模拟进度推送与产物交付。 |

---

## 实战案例（`examples/`）

仓库内置了完整的强领域实战案例与可直接运行的 Agent 示例：

1. **高复杂度领域演练（推荐首选）**：
   - 领域规章：[`examples/fab_ooc_mrb_rules.md`](examples/fab_ooc_mrb_rules.md)（12 寸晶圆厂量测组 SPC OOC/OOS 扣留与 MRB 处置规范，含 8 条硬红线 + 4 个历史退回案例）
   - 5 轮实测脚本：[`examples/walkthrough_fab_ooc.md`](examples/walkthrough_fab_ooc.md)（逐轮演示暗雷拦截、0 抢跑派工、后台运行中查进度、改口版本栅栏、以及临时特批防污染）
2. **HTTP/SSE Webhook Agent 示例**：
   - [`examples/webhook_agent_example.py`](examples/webhook_agent_example.py)
   - 启动：`uvicorn examples.webhook_agent_example:app --host 127.0.0.1 --port 9001`，在工作台配置 `http_webhook` 指向 `http://127.0.0.1:9001/run` 与 `http://127.0.0.1:9001/stop` 即可联调。
3. **自定义 CLI Agent 示例**：
   - [`examples/cli_agent_example.py`](examples/cli_agent_example.py)
   - 在工作台配置 `cli_command`，命令填 `["python", "<绝对路径>/examples/cli_agent_example.py"]` 即可体验流式进度 + 单文件 HTML 自动内联预览。

---

## Webhook 与 CLI 协议说明

### HTTP / Webhook 协议
- **请求**：`POST <Webhook URL>`，Body 为完整 `IntentBrief` JSON（`session_id`、`intent_version`、`supersedes_version`、`mode`、`goal`、`must_keep`、`assumptions`、`do_not`、`delta_from_prev`、`done_when`），请求头带 `X-Intent-Run`。
- **同步返回**：`{"kind": "artifact_ready", "summary": "已完成", "content": "<!doctype html>..."}`（或 `{"kind": "need_decision", "question": "...", "summary": "..."}`）。
- **流式 SSE 返回**（`Content-Type: text/event-stream`）：
  ```text
  event: progress
  data: {"summary": "正在分析业务约束…"}

  event: artifact_ready
  data: {"summary": "已生成处置台", "content": "<!doctype html>..."}
  ```
- **停止回调**：`POST <Interrupt URL>`，Body 为 `{"run_id": "...", "intent_version": 2, "status": "interrupted"}`。

### 安全与认证
- 本机回环监听（`127.0.0.1` / `localhost`）默认免 Token，且自动启用同源校验与 `TrustedHostMiddleware`。
- 监听非回环地址（如 `0.0.0.0`）时，必须通过 `--token` 或环境变量 `INTENT_FRONT_TOKEN` 开启鉴权（支持请求头 `X-Intent-Token`）。
- 网页端提交的 API Key 仅驻留当前服务进程内存，不写入 `settings.json`；长期运行请通过 `.env` 或系统环境变量注入。

---

## 开发与测试

```bash
python -m pip install ".[test]"
python -X utf8 -m pytest -q tests
```

启动服务后访问 <http://127.0.0.1:8765/docs> 可查看完整的 OpenAPI 接口文档，健康检查端点为 `GET /health`。

## License

[MIT](LICENSE)

## 桌面贴边副驾

在本目录安装后启动（Windows 使用 WebView2）：

```shell
pip install ".[desktop]"
intent-front-sidecar
```

也可使用 `python -m intent_front --desktop --data-dir ./data`。桌面入口仅监听本机，默认选择空闲端口；可用 `--port` 指定。点击右边缘的胶囊或按 **Alt+I** 展开约 430 像素的抽屉，再按一次收起。若快捷键已被其他软件占用，可以继续点击胶囊。抽屉的「退出」会关闭本次启动的服务。

1. **设置项目父目录。** 在「配置」中每行填写一个父目录，也可通过 `INTENT_PROJECT_ROOTS` 提供 JSON 数组。副驾只索引其下一至两层目录。项目会话挂载最多 64 KiB 白名单规则，项目内其他任务保留独立账本。
2. **跟随或锁定任务。** Windows 根据前台软件和标题识别项目。IDE 插件可向 `POST /v1/intent-front/host/focus` 上报 `host_app`、`host_session_id`、`workspace_path` 和可选的 `target_hwnd`。本地 watcher 也会识别协作索引更新。输入或对齐期间，副驾保留当前任务。点击顶部任务可切换并恢复草稿、标签页和滚动位置。「+ 新任务」在同项目中新开账本。
3. **交付。** 接口 Agent 继续异步派工。外部软件可用「注入当前会话并抽离」交接简报。副驾核对当前任务的窗口句柄和项目，成功恢复焦点后发送 Ctrl+V，由你检查后按 Enter。缺少可靠窗口锚点或在浏览器中使用时，可复制简报手动粘贴。「产物」可在浏览器单独预览。

无需桌面依赖时，启动 `python -m intent_front --port 8765`，访问 `http://127.0.0.1:8765/?mode=sidecar`。根路径 `/` 继续提供完整工作台。非 Windows 平台或未安装 pywebview 时，桌面入口会打开浏览器副驾。启用服务令牌时，在副驾或新打开的预览页面按提示输入。
