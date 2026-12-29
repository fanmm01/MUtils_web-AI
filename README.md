# grounded-kb-qa — 面向开源知识库的可嵌入有据问答小助手

<p align="center">
  <strong>中文</strong> · <a href="README.en.md">English</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12" />
  <img src="https://img.shields.io/badge/Node.js-24-339933?logo=nodedotjs&logoColor=white" alt="Node.js 24" />
  <a href="https://pypi.org/project/docloc/"><img src="https://img.shields.io/badge/docloc-0.3.0-1F7A8C?logo=pypi&logoColor=white" alt="docloc 0.3.0" /></a>
  <img src="https://img.shields.io/badge/Agent_Insight-0.9.0_Integrated-1B365D" alt="Agent Insight 0.9.0 Integrated" />
  <img src="https://img.shields.io/badge/Tests-1895_Py_+_588_TS_Passing-2E7D32" alt="Tests Passing" />
</p>

**grounded-kb-qa** 是一套从零构建、契约优先、可嵌入任意网站的多格式知识库有据问答系统，已完成与开源可观测平台 [Agent Insight 0.9.0](https://gitcode.com/openJiuwen/agent-insight) 的真实宿主集成。系统围绕“**有据可依、精确溯源、诚实拒答、持续闭环**”设计，即便在本地 8B 乃至 2.7 GB 超小端侧模型上，也能稳定输出零幻觉引用、可逐句核验固定版本原文的流式回答。

---

## 核心特性

- **多格式解析与可验证坐标（独立子仓库 [`docloc 0.3.0`](https://github.com/fanmm01/docloc)）**
  - 底层解析与结构感知切块已独立发布至 PyPI（`pip install docloc`），纯 Python 免外部办公软件即支持 **14 类文档 / 19 个扩展名**（`.md`/`.markdown`/`.txt`/`.rst`/`.csv`/`.tsv`/`.docx`/`.doc`/`.rtf`/`.xlsx`/`.xls`/`.pptx`/`.html`/`.htm`/`.mht`/`.mhtml`/`.epub`/`.chm`/`.pdf`），并预留 Tesseract OCR 扩展扫描版 PDF。
  - 每块保留不可篡改的真实原文坐标（行号、页码、幻灯片、段落/表格序号、Excel 工作表与单元格区间），结合内容哈希增量同步、不可变快照发布与一键回滚，确保历史回答引用永不因后续文档修改而错位。
- **五阶段有据问答与诚实拒答**
  - 采用 `候选选择 → 有据整理 → 覆盖度与支持度双校验 → 失败项单次纠错 → 终态裁决` 流水线。
  - SSE 严格**先发引用（`citation.ready`）再推已过审正文（`answer.delta`）**，未通过校验的草稿绝不外泄；网页悬停即可预览有界上下文，点击直达固定修订 Markdown 全文阅读页。
  - 区分完整回答、`partial`、`source_only` 与 `refused`；库外、证据不足或文档互相矛盾时诚实拒答且清空无关原文。
- **融合章节标题的混合检索与邻块补充**
  - 将“用于检索的文本”与“用于溯源的原文”分离：索引时自动拼入 Markdown 章节标题，原文哈希与行号一丝不改；检索采用 `BM25 + bge-m3` 倒数排名融合（RRF）并按章节边界自动补充前后邻块，解决标题与代码块/列表切开漏召问题。
- **服务端确定性计算引擎**
  - 纯标准库 `Decimal` 引擎在核验原文操作数后直接计算并返回算式与引文（零额外模型心算），支持多步四则与百分比变化链、物理量纲换算（隔离不可等价单位）以及单表/跨表 Markdown 数值汇总（跨切片去重与冲突拦截）。
- **安全多轮改写与反馈补库闭环**
  - 多轮追问严格按当前权限、活动快照与推理配置过滤历史后改写；用户点踩、系统拒答或仅给原文时自动写入待处理问题清单。补录发布新快照后须同题复测并通过新修订引用核验，未经复测返回 `HTTP 422` 拒绝关单。
- **全生态多端接入**
  - 提供 Shadow-DOM 悬浮插件 `WebWidget`（一行 `<script>` 或 JS API 挂载）、`WebUI` 管理端、`qa` CLI、Python/TypeScript SDK、`qa-mcp`（5 工具适配 Antigravity / Cursor / Claude Desktop）及 OpenAI 兼容接口 `/v1/openai`。

---

## 系统架构与模块清单

依赖方向严格单向：**多端入口（WebUI / WebWidget / CLI / MCP / SDK） → `ServiceAPI` → 领域包（`KBManagement` / `Q&A_Assistant` / `docloc`） → `Contracts`**；`ServiceAPI` 统一装配 `Infrastructure`，领域包不依赖任何 Web 框架、数据库或模型 SDK。

```mermaid
flowchart TB
    subgraph Clients["多端入口与宿主集成"]
        AI["Agent Insight 0.9.0 宿主 (widget.patch)"]
        WW["WebWidget 悬浮插件 (Shadow DOM)"]
        UI["WebUI 管理端"]
        CLI["qa CLI / qa-mcp / Python & TS SDK"]
    end

    API["ServiceAPI (FastAPI · HTTP/SSE · Worker · /v1/openai · 回环边界)"]

    subgraph Core["纯领域层与基础库"]
        QA["Q&A_Assistant (改写 · RRF融合 · 五阶段校验 · Decimal计算)"]
        KB["KBManagement (哈希增量 · 不可变快照 · 发布回滚 · 阅读投影)"]
        DL["packages/docloc 0.3.0 (Git Submodule · 19 扩展名解析定位)"]
        INF["Infrastructure (SQLite · BM25/Dense · Ollama / llama.cpp / OpenAI网关)"]
    end

    CT["Contracts (共享 DTO · 错误码 · OpenAPI & SSE 事件契约)"]

    AI --> API
    WW --> API
    UI --> API
    CLI --> API
    API --> QA
    API --> KB
    API --> INF
    KB --> DL
    QA --> CT
    KB --> CT
    INF --> CT
```

流式问答事件链：`answer.accepted` → `inference.bound` → `selection.resolved` → `retrieval.completed` → `citation.ready*` → `answer.delta+` → `completed / refused / failed`。

| 路径 | 职责与说明 |
| --- | --- |
| [packages/docloc/](packages/docloc/) | **Git Submodule**（指向 [fanmm01/docloc](https://github.com/fanmm01/docloc) `v0.3.0` / [PyPI](https://pypi.org/project/docloc/) / [Gitee](https://gitee.com/fan-yixu/docloc)）：纯 Python 19 扩展名解析、结构感知切块、溯源证明与阅读预览库 |
| [Contracts/](Contracts/) | 共享数据契约、统一错误信封与 SSE 事件规范；自动导出 [docs/openapi.json](docs/openapi.json) 与 [docs/events.schema.json](docs/events.schema.json) |
| [KBManagement/](KBManagement/) | 知识库 CRUD、目录/URL/上传来源、哈希增量同步、不可变快照、显式发布与回滚 |
| [Q&A_Assistant/](Q&A_Assistant/) | 选库路由、多轮改写、融合检索、五阶段有据生成、证据核验与确定性计算引擎 |
| [Infrastructure/](Infrastructure/) | SQLite 事务存储、内容寻址快照、BM25/向量索引（可选 NumPy 加速）、Ollama / llama.cpp / OpenAI-compatible 适配器 |
| [ServiceAPI/](ServiceAPI/) | FastAPI 应用工厂、权限与策略守卫、后台导入 Worker、固定修订阅读页、`/v1/openai` 兼容入口 |
| [Clients/python/](Clients/python/)、[Clients/cli/](Clients/cli/) | 薄 Python HTTP/SSE SDK 与 Typer 命令行客户端（`qa`：`kb`/`content`/`models`/`ask`/`watch`/`ingest-url`/`feedback`） |
| [Clients/typescript/](Clients/typescript/) | `@qa/client` TypeScript HTTP/SSE SDK（自动从 OpenAPI 生成类型并做新鲜度门禁校验） |
| [Clients/mcp/](Clients/mcp/) | `qa-mcp` MCP Server（提供 `list_kbs`、`search_kb`、`ask_kb`、`read_citation`、`read_document` 五工具） |
| [WebUI/](WebUI/)、[WebWidget/](WebWidget/) | 浏览器管理端（知识库/版本对比回滚/模型/试问/问题闭环）与可嵌入悬浮插件（详见 [WebWidget/README.md](WebWidget/README.md)） |
| [integrations/agent-insight/](integrations/agent-insight/) | Agent Insight 0.9.0 零侵入补丁、一键演示启动器与 Playwright 浏览器验收（详见 [接入说明](integrations/agent-insight/README.md)） |
| [Evaluation/](Evaluation/)、[examples/](examples/) | 离线检索/问答评测框架、双站点插件挂载示例与 `curl` 调用示例 |
| [scripts/](scripts/)、[docs/](docs/) | 一步启动器 `run.py`、契约导出/校验、离线追踪、压测探针、报告生成脚本与全套架构/API/课程文档 |

---

## 核心实证数据与质量门禁

所有评测均在固定快照与独立临时库上实测留存（原始 JSON 证据位于 [docs/course/evidence/](docs/course/evidence/)，详细图表与分析见终版 6 页技术报告）：

| 评测维度 | 关键实测结果 | 证据入口 |
| --- | --- | --- |
| **检索质量（29 题）** | 启用章节标题上下文索引后，RRF 融合 Top-3 命中 **`29/29`**；乐理 9 题（含 6 道语义异写）MRR@3 从 `0.426` 提升至 **`0.944`**；合成 20 题 MRR@3 达 **`0.975`** | [第 6 项验收记录](docs/course/第6项-检索质量与流式交互-验收-2026-11-20.md) |
| **端到端问答（36 题，双模型）** | 本地 `qwen3:8b` 与云端 `deepseek-v4.1-flash` 均达 **`25/25` 有据答对、`11/11` 规范拒答、`52/52` 精确定位、`0` 失败**（对照：裸模型 `1/25` 且 `7/11` 乱编；4K 全文提示词 `18/25`） | [第 5 项验收记录](docs/course/第5项-回答准确性与引用溯源-验收-2026-11-20.md) |
| **端侧超小模型对照（`qwen3.5:2b`）** | 同硬件（RTX 5060）与同代码库下：`2B`（2.7 GB）接入本系统 RAG 达 **`21/25` 可答、`10/11*` 拒答、`0` 无效引用、`0` 失败**，Holdout 中位延迟由 `7.59 s` 降至 **`6.11 s`**（`*` 新版计算引擎已精确解出 `U10`，余 10 道不可答题 `10/10` 拒答） | [2B 证据目录](docs/course/evidence/qwen3_5_2b/) |
| **大窗口零截断体量退化（375 次/模型）** | 文档体量从 `1.2K` 增至 `9.8K tokens`（全档 0% 截断）：`qwen3:8b`（12K 窗）精准行号 **`93.3% → 62.7%`**、四项全合规 **`90.7% → 54.7%`**；`qwen3.5:2b`（16K 窗）全区间在 **`37.3%–62.7%`** 波动，实证单纯扩窗无法替代检索与服务端坐标核验 | [8B 散点 JSON](docs/course/evidence/doc_scale_scatter_qwen3_8b.json) · [2B 散点 JSON](docs/course/evidence/qwen3_5_2b/doc_scale_scatter_qwen3_5_2b.json) |
| **多轮追问与反馈闭环** | 24 道保留题可答追问 **`20/20`**、澄清/拒答 **`4/4`**、错引 **`0/23`**；真实 Edge 走通点踩/拒答自动入单 → 补录发布 → 同题复测验证 → 关单闭环 | [第 4 项验收](docs/course/第4项-插件集成与多轮问答-验收-2026-11-20.md) · [第 7 项验收](docs/course/第7项-反馈与持续优化-验收-2026-11-21.md) |
| **全栈工程自动化回归** | 经两轮独立代码审查全面收口：Python pytest **`1,895 passed, 3 skipped, 0 failed`**；`ruff` 0 告警；OpenAPI & TS 契约一致；Vitest **`583/583`** + `@qa/client` **`5/5`**；`docloc 0.3.0` `mypy --strict` 24/24 与 `verify_release.py` 全绿 | `python scripts/run.py test gate` |

---

## 真实开源宿主集成：Agent Insight 0.9.0

系统已通过轻量同源补丁 [widget.patch](integrations/agent-insight/widget.patch) 无侵入挂载到 openJiuwen 的 [Agent Insight 0.9.0](https://gitcode.com/openJiuwen/agent-insight) 工作区（固定提交 `9c7d5cb0`），宿主业务与数据库零改动，模型 / 问答 API / 宿主 / 管理页运行于独立回环端口（`28580–28583`）。

| 宿主工作区首轮问答（定位 `qa.md` L46） | 点击引用查看固定版本原文高亮 |
| :---: | :---: |
| ![Agent Insight 工作区首轮问答](docs/course/evidence/agent-insight/workspace-qa.png) | ![固定版本引用核验](docs/course/evidence/agent-insight/citation.png) |

一键启动演示与浏览器自动化验收详见 [integrations/agent-insight/README.md](integrations/agent-insight/README.md)：

```powershell
.\.venv\Scripts\python.exe integrations/agent-insight/demo.py
# 另开终端执行真实浏览器端到端验收：
node integrations/agent-insight/verify.mjs
```

---

## 安装与快速上手

### 环境前置

- **Python `3.12`** 与 [`uv`](https://docs.astral.sh/uv/)
- **Node.js `24`**（用于构建 `WebUI`、`WebWidget` 与 `@qa/client`）
- **模型运行时（二选一或混用）**：本机 [Ollama](https://ollama.com/)（推荐 `qwen3:8b` + `bge-m3:latest`）、`llama.cpp` 或任意 OpenAI-compatible 网关

### 1. 克隆仓库并安装依赖

普通 `git clone` 即可，随后运行 `python scripts/run.py setup` 时会自动检测并初始化 `packages/docloc` 子仓库，无需额外手工步骤：

```bash
git clone https://github.com/fanmm01/grounded-kb-qa.git
cd grounded-kb-qa

# 自动初始化缺失子仓库（packages/docloc）+ 安装全仓 Python 包与前端依赖
python scripts/run.py setup
```

> 若跳过 `run.py setup` 直接手动执行 `uv sync`，请在克隆时附带 `--recurse-submodules`（或执行 `git submodule update --init --recursive`）。

### 2. 初始化配置并一步启动（推荐）

```bash
# 生成个人使用预设 .env（支持 personal-all / personal-notes / tech-docs / legal-docs）
python scripts/run.py init --preset personal-all --provider deepseek

# 一键迁移（如未建库）并启动 qa-api + qa-worker + WebUI
python scripts/run.py up
# 单端口生产前端 + 跳过本地 Ollama（外接云端模型）：
python scripts/run.py up --prod-web --no-ollama --open
# 仅验后端并在 20 秒后自动退出清理：
python scripts/run.py up --no-web --exit-after 20
# 启用本轮脱敏提示词与纠错追踪（仅当次生效，不修改 .env）：
python scripts/run.py up --debug
```

`scripts/run.py` 会加载 `.env`、打印每一项生效配置（模式、数据目录、端口、分块参数、模型端点），并在 `QA_RUNTIME_TARGETS` / `QA_RUNTIME_ENDPOINTS` 为空时自动探测本机 `http://127.0.0.1:11434`，且按进程树安全停止仅由其拉起的子进程。

<details>
<summary><strong>高级：分步手动启动与最短 API 探测</strong></summary>

> `qa-api` 仅读取进程环境变量，不自动加载 `.env` 或探测本机 Ollama；分步启动前请自行设置 `QA_MODE=operational`、`QA_DATA_DIR`、`QA_CHUNK_TARGET_TOKENS`、`QA_CHUNK_OVERLAP_TOKENS` 以及 `QA_RUNTIME_TARGETS` / `QA_RUNTIME_ENDPOINTS`（详见 [docs/development.md](docs/development.md) §10）。

```bash
uv sync --all-packages --group dev
npm ci
uv run --all-packages python -m qa_service.migrate --target head
uv run --all-packages qa-api       # 默认监听 127.0.0.1:8000
uv run --all-packages qa-worker    # 另一终端处理异步导入任务
uv run --all-packages qa --help
```

最短健康与契约探测（默认 `QA_MODE=scaffold` 下业务端点诚实返回 `501`）：

```bash
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/v1/capabilities
```

</details>

---

## 多端接入与常用工作流

### 1. 网页悬浮插件（`WebWidget`）

构建产物为独立 IIFE（`dist/qa-widget.iife.js`）与 ES 模块（`dist/qa-widget.js`），样式隔离在 Shadow DOM 内；服务端须在 `QA_ALLOWED_ORIGINS` 中配置宿主完整来源。完整属性与 JS API 见 [WebWidget/README.md](WebWidget/README.md) 与 [WebWidget/README.md#推理配置与验收](WebWidget/README.md#推理配置与验收)。

```html
<script
  src="https://qa.example.com/widget/qa-widget.iife.js"
  data-api-base="https://qa.example.com"
  data-title="知识库问答"
  data-kb-ids="kb_product,kb_faq"
  data-max-kbs="2"
  defer
></script>
```

### 2. CLI 知识库同步、网页剪藏与问答

```bash
qa kb list --json
qa ingest-url kb_notes https://example.com/article
qa ingest-url kb_notes --url-file urls.txt
qa watch kb_notes ./notes --debounce 3.0
qa watch --config var/watch.json          # {"roots":[{"kb_id":"kb_notes","path":"./notes","debounce":3.0}]}
qa ask --kb kb_notes "部署需要什么环境？"   # 加 --full-source / --source-output DIR 保存全文，或 --json --include-context
```

> 其他 AI Agent 如需消费知识库，建议直接调用引用详情 JSON 或 `GET .../document?format=markdown` 的纯 Markdown，或通过下方 MCP 工具接入，无需解析 HTML / 终端排版。

### 3. MCP 客户端与 OpenAI 兼容入口

- **MCP（`qa-mcp`）**：`uv sync` 后入口位于 `.venv/Scripts/qa-mcp.exe`（Windows）或 `.venv/bin/qa-mcp`（macOS / Linux），提供 `list_kbs`、`search_kb`、`ask_kb`、`read_citation`、`read_document` 五个工具，可接入 Antigravity、Cursor 与 Claude Desktop。
- **OpenAI 兼容网关**：配置 `QA_OPENAI_PROFILE_ID` 后，任意客户端可将 Base URL 设为 `http://127.0.0.1:8000/v1/openai`，模型名选 `kb:auto` 或 `kb:<kb_id>`。
- 详细配置见 [docs/mcp.md](docs/mcp.md) 与 [docs/models.md#外接-openai-compatible-生成模型](docs/models.md#外接-openai-compatible-生成模型)。

---

## 运行模式、排查与调优速查

### 运行模式语义

- **`QA_MODE=scaffold`（默认）**：`/healthz` 返回 `200`，`/readyz` 返回 `503`，业务路由诚实返回 `501`，不建库、不探测模型运行时。
- **`QA_MODE=operational`**：须先显式迁移并启动 `qa-api` 与 `qa-worker`；实际开放能力以 `GET /v1/capabilities` 为准；未就绪模型返回 `PROVIDER_UNAVAILABLE` / `MODEL_CAPABILITY_MISSING` 等明确错误码。
- Job 事件通过持久化 JSON 接口回放（非 SSE），答案流式通道支持 `Last-Event-ID` 断点续传。

### 三通道故障速查（完整清单见 [docs/错误详解.md](docs/错误详解.md)）

| 现象 | 通道 | 含义与定位方式 |
| --- | --- | --- |
| `POST` 返回非 2xx + `{"error":{"code":...}}` | HTTP | 请求被拒绝，查 [HTTP 错误码全表](docs/错误详解.md#2-通道-ahttp-错误码全表) 与 `X-Request-ID` |
| 先返回 `202`，答案终态为 `failed` | 答案执行 | 策略 / 配置 / 模型故障，查 `answers.error_code` 与事件断点 |
| 先返回 `202`，答案终态为 `refused` | 答案执行 | 证据不足、冲突或未过核验而诚实拒答，查 `refusal_reason`（**非系统故障**） |

```bash
python scripts/run.py status                                   # 只读核查 API/readyz、端口、Ollama、数据目录
python scripts/run.py doctor                                   # 检查本机 Python/uv/Node 工具链
python scripts/answer_trace.py <answer_id> --data-dir var      # 只读查单次回答追踪（加 --include-payload 含脱敏提示词/输出）
curl -s http://127.0.0.1:8000/v1/inference-profiles
curl -s http://127.0.0.1:8000/v1/answers/<answer_id>/events
```

<details>
<summary><strong>常用调优环境变量（完整列表见 <code>.env.example</code>）</strong></summary>

| 环境变量 | 说明 |
| --- | --- |
| `QA_GENERATION_CONTEXT_TOKENS` | 生成上下文上限（默认 `8192`，资源受限时可降至 `2048`） |
| `QA_RETRIEVAL_FETCH_K` / `QA_CANDIDATE_POOL_K` | 每库每通道召回量（默认 `30`）与最终候选池上限（默认 `10`） |
| `QA_ANSWER_MAX_POINTS` | 单次有据整理最大要点数（默认 `8`） |
| `QA_ENABLE_QUERY_REWRITE=true` | 启用带会话上下文的多轮追问自动改写 |
| `QA_ANSWER_STYLE=conversational` | 切换更自然的有据整理风格 |
| `QA_DENSE_NUMPY_DISK_CACHE=true` | 启用向量索引 NumPy 派生矩阵磁盘缓存（仍受内容寻址 JSON 快照校验） |
| `QA_ORGANIZED_ANSWERS=false` | 复现旧一代逐字摘录路径（默认 `true` 为五阶段有据整理） |

</details>

---

## 测试与质量门禁

```bash
# 推荐：一键运行完整质量门禁（ruff + 契约 + 分发 + pytest + 跨流 + TS 类型/构建/测试）
python scripts/run.py test gate
python scripts/run.py test --list     # 查看 fast / backend / frontend / gate / all / e2e / e2e-p4 / live

# 或分项执行：
uv run --all-packages pytest -q
uv run --all-packages ruff check .
uv run --all-packages python scripts/export_contracts.py --check
uv run --all-packages python scripts/check_distribution.py --check
npm run typecheck && npm run build && npm run test:scaffold
npm run test:e2e                      # 真实 Edge + 临时 qa-api/qa-worker（同一时刻仅运行一次）
```

> 若修改契约后需同步 TypeScript 类型，运行 `npm run gen:types -w @qa/client`；Windows 下如有独立 `qa-api.exe` 占用 `.venv` 入口，可临时使用 `uv run --no-sync --all-packages ...` 执行检查。

---

## 课程终版交付物与文档导航

### 终版课程交付物（`docs/course/`）

- 6 页终版技术报告（含 `qwen3.5:2b` 对比图 5，Word/WPS 双引擎 6 页验证）：[开源社区实践作业-任务三-问答小助手-文字报告-6页终版.docx](docs/course/开源社区实践作业-任务三-问答小助手-文字报告-6页终版.docx)
- 答辩演示文稿（含备答附页）：[开源社区实践作业-任务三-答辩PPT-优化v3-含备答附页.pptx](docs/course/开源社区实践作业-任务三-答辩PPT-优化v3-含备答附页.pptx)
- 答辩文字稿终版：[开源社区实践作业-任务三-答辩文字稿-v3.md](docs/course/开源社区实践作业-任务三-答辩文字稿-v3.md)
- 课程原始任务说明：[docs/course/课程任务.md](docs/course/课程任务.md)

### 核心工程文档

| 文档 | 内容 |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) · [docs/整体运行时工作流-简版.md](docs/整体运行时工作流-简版.md) | 分层架构、依赖边界与完整运行时数据流 |
| [docs/api.md](docs/api.md) · [docs/openapi.json](docs/openapi.json) · [docs/events.schema.json](docs/events.schema.json) | HTTP 接口、错误信封、SSE 事件规范与生成契约 |
| [docs/models.md](docs/models.md) · [docs/mcp.md](docs/mcp.md) | 本机 Ollama / 外接 OpenAI-compatible 网关、MCP 与客户端配置 |
| [docs/development.md](docs/development.md) · [docs/acceptance.md](docs/acceptance.md) | 开发环境、显式迁移、运营启动与验收标准 |
| [docs/错误详解.md](docs/错误详解.md) | 三通道错误码全表、典型故障复盘与排障步骤 |
| [docs/小模型RAG问答可用性调整方案与实施计划.md](docs/小模型RAG问答可用性调整方案与实施计划.md) · [docs/引用上下文预览与Markdown阅读方案.md](docs/引用上下文预览与Markdown阅读方案.md) | 五阶段有据问答与固定修订阅读定位详细设计 |

---

## 部署边界与开源致谢

- **安全边界**：当前部署默认面向单用户本机回环或可控内网环境（`POST /v1/widget/tickets` 签发结果尚未用于请求级身份校验）。对接公网多租户私有知识库前，请在反向代理或网关层前置 OAuth / RBAC 知识库级鉴权与限流。
- **团队分工**：范亦胥（选题、架构与实验迭代）、陈嘉民（Agent Insight 宿主集成与测试）、姜炳丞（演示文稿与答辩材料）；代码实现由小组成员协作并与 LLM 共同完成。
- **相关仓库**：
  - 主工程：[github.com/fanmm01/grounded-kb-qa](https://github.com/fanmm01/grounded-kb-qa)（原名 `MUtils_web-AI`）
  - 独立文档解析定位库 `docloc`：[GitHub](https://github.com/fanmm01/docloc) · [Gitee](https://gitee.com/fan-yixu/docloc) · [PyPI](https://pypi.org/project/docloc/)
  - 集成宿主平台：[openJiuwen / Agent Insight](https://gitcode.com/openJiuwen/agent-insight)
