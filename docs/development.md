# 开发说明

## 1. 分阶段依赖

| 阶段 | 内容 | 前置 |
| --- | --- | --- |
| P1 Contract Gate | DTO、Protocol、OpenAPI、SSE、错误码冻结 | — |
| P1-A1 | workspace、设置、FastAPI、普通路由、存储/任务/解析占位、SDK/CLI、TS 传输层 | 契约冻结 |
| P1-A2 | 问答核心、选库/检索、证据、模型绑定的类型化占位 | 契约冻结 |
| P1-B | WebUI/WebWidget 布局与占位 | P1-A1/A2 接口可用 |
| P2 | SQLite/文件存储、解析、CRUD、上传、增量、版本、任务租约 | 新 Contract Gate |
| P3 | 模型运行平台、向量检索、证据与流式一致性 | 新 Contract Gate |
| P4 | 验收工具、反馈闭环、分发检查 | 新 Contract Gate |
| P5 | 可选 Go 桌面与平台集成 | 新 Contract Gate |

A1/A2 平行开发，只通过冻结契约交互；阶段末才在 `tests/integration/cross_stream/` 合并验证。

## 2. 环境与依赖

```bash
uv sync --all-packages --group dev
npm ci
```

- Python 3.12（`.python-version`），依赖解析在 `uv.lock`。
- Node 24 + npm；TypeScript 工作区见 `package.json`。
- `scripts/check_environment.py` 报告 Python/Go/Node/转换工具/OCR 是否在 PATH；它不启动服务、不加载模型、不扫描其他主机。未在 PATH 找到不代表机器未安装。

## 3. 数据库初始化

P1 阶段没有数据库。P2 `SQLiteStore` 已实现：构造/导入不建库，`open()` 只接入已有数据库；显式管理命令 `uv run --all-packages python -m qa_service.migrate --target head` 才创建 `QA_DATA_DIR/qa.sqlite3` 并应用 `Infrastructure/migrations/`。应用启动和测试收集不自动迁移；`var/`、`data/` 是 `.gitignore` 忽略的运行目录。

## 4. 后台任务

- P2 `qa-worker` 处理持久化导入 Job：认领租约、构建 READY 快照、显式取消的协作检查与事件按 seq 回放；没有已迁移数据库时拒绝运行，不能把业务未就绪伪装为成功。
- 模型安装/验证 Job 和上游对账仍属于 P3；P2 的 `GET /v1/jobs/{id}/events` 是可重放 JSON，不是 SSE。P3 Gate 将冻结取消未知结果、租约续期和 SSE 协商。

## 5. 解析与 OCR

- 通过工作区 `docloc` 库支持 19 种文档/电子书/帮助扩展名：`.md`、`.markdown`、`.txt`、`.rst`、`.docx`、`.doc`、`.rtf`、`.xlsx`、`.xls`、`.csv`、`.tsv`、`.pptx`、`.html`、`.htm`、`.mht`、`.mhtml`、`.epub`、`.chm` 和文本型 `.pdf`（此外 `personal_formats` 支持带 frontmatter/wikilink 的 Markdown 与源码文件）。Markdown 与 TXT 保留真实行号，支持 UTF-8、GB18030 和带 BOM 的 UTF-16、UTF-32。
- Word 97–2003 二进制 `.doc`（以及 `.doc` 扩展名的 RTF/HTML/DOCX）由 `docloc` 原生纯 Python 解析，无需 LibreOffice；更早的 Word 6.0/95 `.doc` 由 worker 调用 PATH 上的 LibreOffice 转换，转换后的段落和表格用于定位，缺少转换器时报告 `CONVERSION_UNAVAILABLE`。 [LibreOffice 下载](https://www.libreoffice.org/download/download-libreoffice/)
- 扫描 PDF 需要 worker 的 PATH 上有 Tesseract，并设置 `QA_OCR_LANGUAGE`。例如 `eng` 用于英语，`chi_sim+eng` 用于简体中文和英语。用 `tesseract --list-langs` 查看已安装语言。OCR 处理无文本层的页面并保留原 PDF 页码，包含原生文本的页面直接提取。 [Tesseract 安装与语言包](https://tesseract-ocr.github.io/tessdoc/Installation.html)
- 纯扫描 PDF 在 OCR 关闭时报告 `OCR_REQUIRED`，缺少工具或语言数据时报告 `OCR_UNAVAILABLE`，识别不到文本时报告 `OCR_NO_TEXT`。混合 PDF 的原生文本可继续导入，修订诊断会记录 OCR 问题。工具探测脚本只检查 PATH。

## 6. 运行与验证

```bash
uv run --all-packages python -m qa_service.migrate --target head  # operational 模式先显式迁移
uv run --all-packages qa-api                                      # 仅回环地址
uv run --all-packages qa-worker                                   # 单独终端
uv run --all-packages qa --help
uv run --all-packages ruff check .
uv run --all-packages pytest -q
uv run --all-packages pytest tests/integration/cross_stream -q
uv run --all-packages python scripts/export_contracts.py --check
uv run --all-packages python scripts/check_distribution.py --check
npm run typecheck && npm run build && npm run test:scaffold
npm run test:e2e  # 当前固定临时端口，同一时刻只跑一个实例
```

`scripts/dev.py` 可启动 API 或 worker，并在退出时清理自己启动的进程；不会接管已有进程。

### 6.1 单入口：`scripts/run.py`

`scripts/run.py` 把上述多步命令收成一个前台入口；它只解析并设置子进程的环境变量，不改设置文件、不改服务代码：

| 命令 | 作用 |
| --- | --- |
| `python scripts/run.py setup [--force]` | `uv sync --all-packages --group dev` + `npm ci`（`node_modules` 已存在时跳过，`--force` 强制） |
| `python scripts/run.py up` | 迁移（`operational` 且未建库时，先打印再执行）+ `qa-api` + `qa-worker` + Vite，前台监管 |
| `python scripts/run.py api` / `worker` / `web` | 只启动单个组件 |
| `python scripts/run.py migrate [--force]` | 只做显式迁移；`scaffold` 模式默认拒绝 |
| `python scripts/run.py test <suite>` | 按冻结命令跑验证套件（见下） |
| `python scripts/run.py status` | 只读：`/healthz`、`/readyz`、端口归属、Ollama 版本、数据目录 |
| `python scripts/run.py doctor` | 检查 uv/node/npm/venv/node_modules/端口/Ollama |
| `python scripts/run.py qa -- <args>` | 转发给 `qa` CLI，默认 `QA_BASE_URL` 跟随 `QA_PORT` |

环境解析顺序：**命令行 flag > 进程环境 > `.env` > 启动器默认**，每个结果都打印。`.env` 文件可选（按 `.gitignore` 不入库），格式为最小 `KEY=VALUE`。

`up` 的相关开关：`--api-port`、`--web-port`、`--data-dir`、`--chunk-target` / `--chunk-overlap`（默认 120/20，即 P4 复核报告记录的语料 profile）、`--ollama-url`、`--no-ollama`、`--scaffold`、`--no-web`、`--no-worker`、`--no-migrate`、`--open`、`--exit-after N`。

行为约束（与项目诚实性规则一致）：

- 只停止自己启动的进程；端口被占用时报出 PID/进程名，绝不代杀。
- Windows 下按进程树停止（`taskkill /T`），因为 `.venv/Scripts/python.exe` 是启动器，只杀它会留下孤儿占着端口。
- `/readyz` 为 503 是就绪探针的真实结论（例如未验证 generator 角色），不是启动失败。
- 日志同时打印并写入 `QA_DATA_DIR/logs/{api,worker,web}.log`。

套件与冻结命令的对应：`fast`（ruff + 契约导出 + 分发扫描 + TS 类型）、`backend`（全量 pytest）、`frontend`（typecheck + Vitest + build）、`gate`（三者合集 + cross_stream）、`all`（gate + 管理端 E2E）、`e2e`、`e2e-p4`（两宿主 Widget，独立 Playwright 配置）、`live`（`QA_LIVE_OLLAMA=1`）。未知套件名会原样转发给 pytest。

## 7. 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `QA_MODE` | `scaffold` | `scaffold` / `operational`；只有后者开放 P2 管理业务 |
| `QA_HOST`、`QA_PORT` | `127.0.0.1`、`8000` | 当前单用户回环部署，不代表多用户鉴权已实现 |
| `QA_DATA_DIR` | `var` | 运行数据目录；**仅显式迁移**创建数据库 |
| `QA_ALLOWED_ORIGINS` | 空 | 逗号分隔；为空时禁用 CORS |
| `QA_RUNTIME_TARGETS` | 空 | JSON 数组，服务端 allow-list；只含 `target_id`/`kind`/`display_name` |
| `QA_RUNTIME_ENDPOINTS` | 空 | JSON 对象，`target_id` → 私有端点；只允许 allow-list 内的 Ollama target，本地 target 必须 loopback |
| `QA_SOURCE_ROOTS` | 空 | JSON 对象，`root_id` → 绝对路径；客户端可筛选来源目录内的相对文件路径 |
| `QA_CHUNK_TARGET_TOKENS` / `QA_CHUNK_OVERLAP_TOKENS` | 空 | 分块参数；**无隐式默认**，须由真实语料分析确定 |
| `QA_KEYWORD_PROFILE` | `zh-bm25-context-v2` | 新建快照的 Markdown 段落使用所属标题作为关键词和向量索引的上下文。旧快照按已保存的索引配置读取。 |
| `QA_VECTOR_DIMENSION` | 空 | 设置后才启用向量索引；留空为纯关键词快照 |
| `QA_VECTOR_NORMALIZED` / `QA_VECTOR_PREPROCESSING` | `true` / `none` | 与嵌入模型文档一致 |
| `QA_VECTOR_TRUNCATION_POLICY` / `QA_VECTOR_TRUNCATION_TOKENS` | `reject` / 空 | `truncate` 必须同时给 token 上限 |
| `QA_UPLOAD_MAX_BYTES` | 209715200（200 MiB） | 单文件上传和解析上限 |
| `QA_OCR_LANGUAGE` | 空 | 启用 PDF OCR 的 Tesseract 语言，多个语言用 `+` 连接 |
| `QA_MAX_CANDIDATE_KBS` / `QA_MAX_SELECTED_KBS` / `QA_PROBE_TIMEOUT_MS` | 20 / 3 / 1500 | 选库限额 |

`.env.example` 只有占位，不含凭据。

## 8. 模型缓存与分发边界

- 权重保存在部署器（如 Ollama）管理的独立缓存或显式配置的模型卷中，不进入 Git、wheel、前端产物、容器镜像或可选 EXE。
- 本地模型缓存路径独立于应用安装目录；应用启动不自动下载。
- 运行账户需要对模型缓存有读权限；容器部署时模型卷单独挂载，不能用镜像层承载权重。
- 可选桌面 EXE（P5）通过 HTTP 调用后端，不打包 Python 后端或权重；构建步骤在 P5 补充。

## 9. 分发检查

`scripts/check_distribution.py` 扫描 Git 追踪文件、指定的分发目录，按扩展名（`.gguf/.safetensors/.bin/...`）、路径（`models/`、`.ollama/` 等）和体积标记可疑文件。它只是防误打包的启发式检查，不能替代许可证审查。

## 10. P2-A1 运营步骤（确定性业务）

1. 配置环境：`QA_MODE=operational`、`QA_DATA_DIR`、`QA_CHUNK_TARGET_TOKENS` 与 `QA_CHUNK_OVERLAP_TOKENS`（无隐式默认，须由真实语料分析确定）。
2. 显式迁移（导入/启动都不会建库）：`uv run python -m qa_service.migrate --target head`。
3. 启动 API：`uv run qa-api`；后台导入：`uv run qa-worker`（或 `--once` 单轮）。
4. 本地目录来源由服务端按 `QA_SOURCE_ROOTS` 中授权的 `root_id` 扫描。`qa content import-preview` 和 `qa content import` 均可重复传入 `--path`，例如 `--path manual.docx --path reports/sheet.xlsx`。确认时沿用预览的路径和 `--preview-hash`。省略 `--path` 即扫描全目录。
5. 上传来源：`kind=upload`；客户端 `PUT /v1/uploads/{batch}/files?relative_path=...` 的字节必须与清单摘要、大小一致，`complete` 只在全部匹配时返回 `complete=true`。
6. 预览与确认：`POST /v1/kbs/{kb}/imports/preview` 得到 `preview_hash`，再 `POST /v1/kbs/{kb}/imports`；预览后文件变化返回 409。
7. 版本：导入任务成功后产生 `ready` 快照，`POST /v1/versions/{id}/publish`（或 `/v1/kbs/{id}/publish`）以 `expected_active_version_id` 比较交换；失败或冲突不切换活动版本；`rollback` 同样基于已校验的旧快照。
8. 任务事件：`GET /v1/jobs/{id}/events` 目前返回持久化 JSON 事件（同样的 `seq` 可重放）；SSE 流式在 P3。

P2 阶段的 A2 核心关键词检索和选库可在后端端口直接运行，当时外部检索、选库和问答 HTTP 路由仍为 501。模型、向量和真实问答属于 P3。
