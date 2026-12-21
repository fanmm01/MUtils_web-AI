# 问答小助手（知识库问答插件）

课程任务三的实现仓库。P2 的知识库管理、上传/导入、关键词检索内核、版本快照与管理端已交付；P3/P4 的模型运行、向量检索、有据回答、完整会话与 Widget 问答已接线，但**可用性取决于运行时与推理配置**，未就绪时返回 `PROVIDER_UNAVAILABLE` / `MODEL_CAPABILITY_MISSING` 等具体错误。P2 审查与 P3 分工见 [docs/P2阶段复核与P3分工计划.md](docs/P2阶段复核与P3分工计划.md)，P1 审查与 P2 Gate 见 [docs/P1阶段复核与P2分工计划.md](docs/P1阶段复核与P2分工计划.md)，错误排查见 [docs/错误详解.md](docs/错误详解.md)。

实施计划见 [Q&A_Assistant/plan-q-a-kbmanagement-exe-go-sharded-umbrella.md](Q&A_Assistant/plan-q-a-kbmanagement-exe-go-sharded-umbrella.md)，课程原始要求见 [docs/course/课程任务.md](docs/course/课程任务.md)。

## 模块职责

| 目录 | 职责 | 当前状态 |
| --- | --- | --- |
| [Contracts/](Contracts/) | 共享 DTO、错误码、Protocol、SSE/事件定义；不依赖 FastAPI、数据库或模型 SDK | HTTP 契约 v2；事件 v2 |
| [Q&A_Assistant/](Q&A_Assistant/) | 问答核心：选库、检索融合、上下文、证据、生成、模型绑定 | 关键词检索、选库、证据校验与有据生成已实现 |
| [KBManagement/](KBManagement/) | 知识库、内容、导入、来源、版本、解析 | SQLite CRUD、解析、上传/增量、不可变关键词快照、显式发布与回滚可用 |
| [Infrastructure/](Infrastructure/) | SQLite/文件存储、索引、Ollama 与 OpenAI-compatible 适配器等具体实现 | SQLite/文件/BM25、Ollama 适配器可用 |
| [ServiceAPI/](ServiceAPI/) | FastAPI 应用工厂、设置、依赖注入、路由、错误映射、worker 入口 | 管理、问答、模型、反馈路由均已接线；依赖运行时与 profile 配置 |
| [Clients/python/](Clients/python/) | 薄 Python HTTP/SSE SDK | 管理/上传/版本/答案 SSE 可用 |
| [Clients/cli/](Clients/cli/) | Typer CLI（`qa`） | 管理、目录上传、模型与问答命令可用 |
| [Clients/typescript/](Clients/typescript/) | 共享 TypeScript HTTP/SSE 传输层（`@qa/client`） | OpenAPI/事件类型生成及 parity 门；管理端复用 |
| [WebUI/](WebUI/)、[WebWidget/](WebWidget/) | 浏览器管理端与网页插件 | 管理端页面齐全，含模型页；Widget 可嵌入并支持问答 |
| [docs/](docs/) | 架构、API、验收、开发、模型说明；生成契约 | 阶段验收以 P2 报告为准 |
| [scripts/](scripts/) | 契约导出、环境检查、分发检查、开发启动 | 基础检查已实现 |

依赖方向：界面/CLI/插件 → HTTP API → 领域包 → `Contracts`；`ServiceAPI` 负责装配 `Infrastructure`。领域包不得导入传输或存储实现。

## 运行模式与尚未实现功能

- 默认 `QA_MODE=scaffold`：`/healthz` 为 200，`/readyz` 为 503，业务操作仍返回 501；启动、导入与生成契约不建库、不探测运行时。
- 显式迁移、配置 `QA_MODE=operational` 并启动 API 与 worker 后，管理 CRUD/导入/任务/版本路由工作；`GET /v1/capabilities` 列出当前已实现/未实现功能。当前 `/readyz` 即使在 operational 模式仍返回 503，不把管理功能可用误报为完整问答就绪。
- 具体能力以 `GET /v1/capabilities` 为准，不要从本文件的阶段描述推断。**scaffold** 模式下有效业务请求返回 501；operational 模式下管理路由已接线，问答/检索/模型/反馈路由是否可用取决于运行时与 profile 配置，未就绪时返回 `PROVIDER_UNAVAILABLE` 等具体错误而非 501。
- Job 事件目前是持久化 JSON 回放，**不是 SSE**。
- 参数错误为 `422 VALIDATION_FAILED`，统一错误信封；不要把当前仅单用户回环部署的管理端误用作有多用户鉴权的公网服务。

## 错误排查

完整的错误清单（HTTP 错误码全表、答案失败/拒答原因、Job 终态、一次“所有问题都失败”的分层复盘与自检步骤）见 **[docs/错误详解.md](docs/错误详解.md)**。

最常需要分清的三件事：

| 现象 | 通道 | 含义 |
| --- | --- | --- |
| `POST` 返回非 2xx + `{"error":{"code":...}}` | HTTP | 请求本身被拒绝，`code` 见 [错误码表](docs/错误详解.md#2-通道-ahttp-错误码全表) |
| 先 `202`，答案终态 `failed` | 答案执行 | 我们执行不了：策略/配置/模型问题，看 `answers.error_code` |
| 先 `202`，答案终态 `refused` | 答案执行 | 我们决定不答：证据不足或模型输出不合格，看 `refusal_reason`，**不是故障** |

```bash
python scripts/run.py status                          # API/readyz、端口、Ollama、数据目录
curl -s http://127.0.0.1:8000/v1/inference-profiles   # profile 的 policy_default 与角色是否齐全
curl -s http://127.0.0.1:8000/v1/answers/<id>/events  # 逐事件看停在哪一步
```

答案事件链正常顺序：`answer.accepted` → `inference.bound` → `selection.resolved` → `retrieval.completed` → `citation.ready`/`answer.delta` → 终态；停在哪一步就说明失败在哪一层。

## 安装

要求 Python 3.12 与 Node 24（仅 TypeScript 包需要）。

```bash
uv sync --all-packages --group dev
npm ci
```

## 启动

P2 运营模式须先设置 `QA_MODE=operational`、独立的 `QA_DATA_DIR` 和经语料选择的 `QA_CHUNK_TARGET_TOKENS` / `QA_CHUNK_OVERLAP_TOKENS`，再显式迁移（不在启动时自动建库）。运行顺序见 [docs/development.md](docs/development.md) §10。

### 推荐：一步启动（`scripts/run.py`）

```bash
python scripts/run.py setup      # uv sync --all-packages --group dev + npm ci
python scripts/run.py init --preset personal-all --provider deepseek
python scripts/run.py up --prod-web --no-ollama --open  # 单端口，默认浏览器打开 WebUI
python scripts/run.py up         # 迁移(如未建库) + qa-api + qa-worker + Vite，前台单进程监管
python scripts/run.py up --debug # 本轮启用问题、提示词、原始输出及纠错诊断的本地追踪
python scripts/run.py up --no-web --exit-after 20   # 只验后端，20 秒后自动清理
python scripts/run.py test gate  # ruff + 契约 + 分发 + pytest + 跨流 + TS 门禁
python scripts/run.py status     # 只读：API/readyz、端口归属、Ollama、数据目录
```

它会加载 `.env`、在 `QA_RUNTIME_TARGETS`/`QA_RUNTIME_ENDPOINTS` 为空（`.env.example` 的 `[]`/`{}`）时探测 `http://127.0.0.1:11434`，并把解析出的每个值打印出来。**本机 Ollama 的常见场景应优先用这个入口**，否则模型路由会如实返回 `PROVIDER_UNAVAILABLE`。

问答默认使用“候选选择 → 有据整理 → 失败项反馈修正一次”的流程。每个整理要点保留引用，网页在引用数字下方直接显示对应原文；底部的全部检索原文默认折叠。`partial` 表示只保留已验证的部分要点，`source_only` 表示没有通过的 AI 整理、仅提供可信来源，不能视为问题已解决。CLI 的 `ask` 同样输出整理与原文，`--json` 保留完整结构。

引用位置现为可点击的阅读链接：网页悬停显示该引用附近的上下文（默认上 4 行、下 8 行），点击在新标签页打开该答案固定修订的 Markdown 阅读页并自动定位到引用正文。WebUI“内容”页的文档列表标题也复用同一能力，固定到列表所示的修订。CLI 的 `ask` 会随每条原文显示有界上下文与 HTML/Markdown 全文地址；`--full-source` 才下载完整 Markdown，可用 `--source-output DIR` 保存。`--json` 默认仍输出原始 DTO，显式 `--include-context` 才附加引用上下文。其他 AI agent 应直接读取引用详情 JSON 或 `GET .../document?format=markdown` 的 `text/markdown`，不要解析 HTML 或终端排版。

详细排查使用 `up --debug`（独立 `api --debug` / `worker --debug` 也可）：日志位置在启动时打印，摘要位于 `<QA_DATA_DIR>/logs/launches/<launch_id>/`，提示词、原始输出和纠错诊断保存在 `logs/traces/<launch_id>/<answer_id>/`。普通启动不保存完整内容；开关仅对本次启动有效，不修改 `.env`。凭据和模型隐藏思维不会记录。

本机按答案查询：`python scripts/answer_trace.py <answer_id> --data-dir var`。默认只输出元数据 JSON；需要本地已保存的脱敏提示词/输出时显式加 `--include-payload`，可用重定向导出。该命令以只读方式打开数据库，不会启动服务、迁移或开启 debug。

资源有限时可设置 `QA_GENERATION_CONTEXT_TOKENS=2048` 限制模型窗口；默认 8192。窗口过小会减少传给模型的候选，未进入模型的原文仍可查看。`QA_RETRIEVAL_FETCH_K=30` 是每库每通道召回量，`QA_CANDIDATE_POOL_K=10` 是最终候选上限，`QA_ANSWER_MAX_POINTS=8` 是整理要点上限；这些是起始配置，需用真实语料评测。需要复现旧逐字摘录路径时设置 `QA_ORGANIZED_ANSWERS=false`。

完整设计和实施记录见[小模型 RAG 调整方案](docs/小模型RAG问答可用性调整方案与实施计划.md)。

### 使用第三方模型生成回答

在服务端配置 OpenAI-compatible 网关，在管理端「模型」页发现模型后新建「按配置」推理配置，把外接模型绑定到「生成」角色。试问页和插件可选择该配置，嵌入网页时也可直接预选。搭配关键词检索时，可用 `python scripts/run.py up --no-ollama` 启动，无需安装本地模型。 [外接模型配置](docs/models.md#外接-openai-compatible-生成模型) · [插件挂载](WebWidget/README.md#推理配置与验收)

### 高级：分步启动（需自行导出 runtime 配置）

```bash
uv run --all-packages python -m qa_service.migrate --target head
uv run --all-packages qa-api      # 默认仅监听 127.0.0.1:8000
uv run --all-packages qa-worker   # 另一个终端；处理持久导入任务
uv run --all-packages qa --help
```

> `qa-api` **只读进程环境**，不读 `.env`、也不探测本机 Ollama。走这条路时请自行导出 `QA_RUNTIME_TARGETS` 与 `QA_RUNTIME_ENDPOINTS`（例如 `export QA_RUNTIME_TARGETS='[{"target_id":"ollama","kind":"ollama"}]'`、`export QA_RUNTIME_ENDPOINTS='{"ollama":"http://127.0.0.1:11434"}'`），并在管理端执行一次模型发现、建好 inference profile，否则 `/v1/ask` 会返回 `PROVIDER_UNAVAILABLE`。


- 每个被解析出的环境值都会打印（模式、数据目录、端口、分块参数、模型端点），不做隐式默认。
- 迁移仍是显式动作：`up` 会先打印再执行，`--no-migrate` 可跳过，`scaffold` 模式不迁移。
- 只停止自己启动的进程；已有监听者只报告 PID，绝不代杀。
- 子进程按进程树停止（`.venv/Scripts/python.exe` 是启动器，只杀它会留下占端口的孤儿）。
- `/readyz` 返回 503 是诚实的就绪结论，不代表启动失败。

套件：`fast` / `backend` / `frontend` / `gate` / `all` / `e2e` / `e2e-p4` / `live`，`python scripts/run.py test --list` 查看说明。

## 最短 API 调用链

```bash
curl -s http://127.0.0.1:8000/healthz
# {"status":"ok","mode":"scaffold","schema_version":2}

curl -s -X POST http://127.0.0.1:8000/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"question":"如何升级？","selection":{"mode":"explicit","targets":[{"kb_id":"kb_product"}]}}'
# HTTP 501，{"error":{"code":"FEATURE_NOT_IMPLEMENTED",...},"request_id":"..."}
```

统一错误封装与 `X-Request-ID` 回显见 [docs/api.md](docs/api.md)。

## 测试与检查

```bash
uv run --all-packages pytest -q
uv run --all-packages pytest tests/integration/cross_stream -q
uv run --all-packages ruff check .
uv run --all-packages python scripts/export_contracts.py --check
uv run --all-packages python scripts/check_distribution.py --check
npm run typecheck && npm run build && npm run test:scaffold
npm run test:e2e     # 真实 Edge + 临时 qa-api/qa-worker；同一时刻只运行一次
```

当前有独立旧 `qa-api.exe` 进程占用本机 `.venv` entrypoint 时，`uv run` 的环境同步可能报 WinError 32；测试可临时使用 `uv run --no-sync --all-packages ...`，不能以此取代未来正常 `uv sync` 验收，也不要擅自终止他人的进程。TypeScript 类型更新用 `npm run gen:types -w @qa/client`，生成物新鲜度由 typecheck 门禁检查。

## 后续阶段

P3 按 [P2 复核与 P3 分工](docs/P2阶段复核与P3分工计划.md) 先执行短 Contract Gate，再由 A1 模型运行平台与 A2 向量/问答核心并行实现，后端验收后 B 接入模型页和 Widget；P4 负责质量与分发/反馈验收，P5 才是可选桌面/平台集成。Agent Insight 工作区集成提供独立的启动脚本、宿主补丁和浏览器验收用例。[接入说明](integrations/agent-insight/README.md)

## 导入个人资料

导入页支持网页 URL 和本机目录。用已有知识库 ID 执行以下命令可批量剪藏或自动同步。

    qa ingest-url kb_notes https://example.com/article
    qa ingest-url kb_notes --url-file urls.txt
    qa watch kb_notes D:/Notes --debounce 3.0
    qa watch --config var/watch.json

多目录配置使用 {"roots":[{"kb_id":"kb_notes","path":"D:/Notes","debounce":3.0}]}。
每个目录有独立来源，首次启动对账，此后上传变化并发布。删除需要通过来源和修订校验，
手动编辑导致冲突时会在监听器中报告。MCP 和桌面客户端配置见 docs/mcp.md。

## 多轮追问与排查检索

启用 QA_ENABLE_QUERY_REWRITE=true 自动改写有历史上下文的追问。设置
QA_ANSWER_STYLE=conversational 可使用较自然的有据整理。试问页可展开检索原文查看各通道
分数，内容页可按固定修订预览切片，问题页可按反馈类型和拒答原因查看全量聚合。

安装 Infrastructure 的 numpy extra 或使用仓库 dev 依赖可启用向量加速。
QA_DENSE_NUMPY_DISK_CACHE=true 可缓存派生矩阵，索引仍由内容寻址的 JSON 快照校验。
