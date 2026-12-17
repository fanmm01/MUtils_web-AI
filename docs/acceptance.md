# 验收记录

课程任务三的本轮验收记录含真实 Agent Insight 宿主的安装方法、逐项结果和截图。下文保留原阶段记录。[任务三课程验收](../integrations/agent-insight/README.md)

> **2026-11-09 当前状态：P4 与 P1–P4 原目标正在独立验收，尚未签收。** [P4 整体验收与原需求追溯台账](P4整体验收与P1-P4需求追溯-2026-11-09.md) 逐项列出缺陷、归属、复现、修复要求和当前证据。owner 正在共享工作树修复；其间 Ruff、单测、E2E 和覆盖率的任何数字都是特定时间点的初步结果，不是项目总通过证明。正式结果应在所有 owner 停写后，绑定同一源码/语料/模型指纹重新汇总并替换本提示。
>
> 用户已要求**跳过 P5**；课程验收第 8 项真实 Agent Insight 集成没有因跳过而完成，记为 **未交付/未验收**；可选 Go 桌面端记为**未纳入本轮**。目前双普通宿主仅证明已有协议替身路径，不替代真实模型质量、私有站点身份或人工移动端/读屏验收。冻结 Python/TS 覆盖门、同版本四模式消融、真实业务语料保留集和独立盲审仍需同源证据。

## 当前验收导航（不替代逐条 case_id）

| 课程维度 | 目前可引用的证据 | 未满足或待复核的关键条件 |
|---|---|---|
| 1 建库/多格式 | P2/P4 解析、导入及 CLI/浏览器测试 | .doc 与 OCR 真环境成功样本、逐文件定位与所有入口实测 |
| 2 CRUD/版本 | 已有内容修订、CAS、发布与回滚测试 | 大库编辑持写锁重建、取消与自动发布竞争、撤权及旧引用同源复验 |
| 3 增量同步/QA | 来源差异、部分清单不删、QA 入快照测试 | 真语料增量调用次数、修改后活动指针与原引用证据 |
| 4 插件/多轮 | 两普通宿主既有真实浏览器+协议替身测试 | 当前树重新跑双宿主；三轮纯指代与跨段携用户问题、私有票据/双主体 |
| 5 准确性/引用 | 固定引用与授权详情路径，历史真语料试验 | 中文证据闸门反例、真实可答/拒答与盲审，不能用旧 0/4 当新成绩 |
| 6 检索/流式 | 关键词/向量/RRF 与持久 SSE 回归 | 中文公共语义重排、同快照四模式消融、真实异写/性能报告 |
| 7 反馈/补库 | 幂等、问题状态机、补库复测的真 API 测试 | 无用户评分的拒答自动入问题、复测证据有效性和真模型闭环 |
| 8 Agent Insight | 无真实宿主提交和运行证据 | 按用户要求跳过 P5：未交付/未验收，不能用两普通宿主替代 |

## 历史 P1 记录（非当前功能结论）

下表和“P1 框架层证据”只记录 **历史 P1**。P2 最新实测、独立缺口和 P3 分工见 [P2阶段复核与P3分工计划.md](P2阶段复核与P3分工计划.md)；完整 P4 现态以本页顶部导航和总验收台账为准。以下 150 项及端口 8765 冒烟只代表当时环境，**不是**现在 operational 功能或模型质量的验收结果。

## 1. 七项课程功能

| # | 课程要求（原文行号） | 最终目标 | P1 状态 | 业务验收阶段 |
| --- | --- | --- | --- | --- |
| 1 | 207 / 225 / 249 | CLI、网页均能建库，本地/上传目录全部或部分导入，多格式解析 | 路由、DTO、CLI 命令与解析器能力声明已就位；有效请求 501 | P2 |
| 2 | 209 / 227 / 255 | 内容增删改查完整，更新不破坏其他资料 | 路由与 DTO 已冻结；501 | P2 |
| 3 | 211 / 229 / 261 | 源文档增量同步，直接录入问答对 | 路由、来源清单与 QA DTO 已冻结；501 | P2 |
| 4 | 213 / 231 / 267 | 任意网站便捷嵌入，悬浮图标与弹窗，多轮上下文 | WebWidget 悬浮图标、弹窗、生命周期、选库与推理占位控件已完成（P1-B）；提问得到 501 | P3 / P4 |
| 5 | 215 / 233 / 273 | 有据回答、引用详情、证据不足友好拒答 | 引用/证据 DTO 与错误码已冻结；回答为 501 | P3 |
| 6 | 217 / 235 / 279 | 检索改进有效、语义异写可召回、真实流式输出 | SSE 事件 schema 与终态规则已冻结；流式端点预检即 501 | P3 / P4 |
| 7 | 219 / 237 / 285 | 认可/不认可反馈，未回答问题可用于补库 | 反馈 DTO 与路由已冻结；501 | P3 |
| — | 239 / 291 | Agent Insight 实际集成 | **延期**；未识别仓库 URL、版本与挂载点 | 未排期 |

用户补充要求：

| 要求 | P1 状态 | 验收阶段 |
| --- | --- | --- |
| 同会话随时切库；显式单库/多库/自动选库 | `RetrievalSelection` 联合已冻结并校验；接口 501 | P3 |
| 外接模型与本地 Ollama 均可问答；发现/选择/按需安装；权重不随包分发 | 模型 DTO、发现/安装/验证路由与占位已冻结；无真实探测 | P3 |
| 工程与分发：无权重、无自动下载 | `scripts/check_distribution.py` 可运行；无模型缓存路径引用 | P4 |

## 2. P1 框架层证据

环境：Windows 11（10.0.26200），Python 3.12.13，uv 0.10.x，Node 24.15.0，Go 1.27.1；仓库根 `D:\Datastruct\MUtils_web&AI`。

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 包边界与无副作用 | `pytest tests/scaffold/test_packages.py` | 通过：导入/工厂不建目录、不联网 |
| 路由行为 | `pytest tests/scaffold/test_api.py` | 通过：health 200 `mode=scaffold`；readyz 503；业务 501；参数 422 |
| CLI | `pytest tests/scaffold/test_cli.py` | 通过：无安装绕过；未实现退出码 3；JSON 错误 |
| 存储/解析占位 | `pytest tests/scaffold/test_storage_placeholders.py` | 通过：构造不建库，方法抛 `FeatureNotImplemented` |
| SDK | `pytest tests/scaffold/test_sdk.py` | 通过：错误封装映射、非 JSON 安全、SSE UTF-8 分块 |
| 契约 | `pytest tests/contracts` | 通过：DTO 判别联合、错误码、OpenAPI/SSE schema、provider/consumer fixtures |
| 契约制品 | `python scripts/export_contracts.py --check` | 退出码 0，`docs/openapi.json`、`docs/events.schema.json` 与代码一致 |
| Lint | `ruff check .` | 通过 |
| TS 传输层 | `tsc --noEmit`、`node --test` | 通过 |
| 环境报告 | `python scripts/check_environment.py` | 输出 JSON；仅查 PATH，未启动服务、未探测模型 |
| 分发检查 | `python scripts/check_distribution.py --check` | 扫描 Git 追踪文件与源码树，未发现权重（启发式） |
| 工程脚本 | `pytest tests/scaffold/test_scripts.py` | 通过：只读、不探测、不联网，权重标记与跳过依赖目录正确 |
| 前端类型检查与构建 | `npm ci`、`npm run typecheck`、`npm run build` | 退出码 0：`@qa/client`、`@qa/webui`、`@qa/widget` 三个工作区 |
| 前端框架测试 | `npm run test:scaffold` | 原 P1 运行时 `@qa/client` 1 项通过、前端 9 项通过；后续复核新增 Widget 分发测试，当前 10 项前端测试（见阶段报告） |

全套 Python 测试：`150 passed`（`tests/scaffold` + `tests/contracts`），1 条 Starlette 弃用警告。

启动冒烟（原始 P1 历史记录，非当前 P2 Gate 实测）：`qa-api --port 8765` → `/healthz` 200 `{"status":"ok","mode":"scaffold","schema_version":1}`、`/readyz` 503、`GET /v1/kbs` 501、`POST /v1/search {}` 422（`field=question`）；运行后临时数据目录未被创建。当前 Gate 的 HTTP schema_version 已变更为 2，须按新契约重跑真实进程冒烟。

前端冒烟（真实进程）：`qa-api` 与 WebUI 开发服务器（`npm run dev -w @qa/webui`，127.0.0.1:5173）同时运行，经开发服务器代理访问 `/healthz` 200、`/readyz` 503、两个 capabilities 接口 200，`/v1/kbs`、`/v1/knowledge-catalog`、`/v1/issues`、`/v1/models/runtimes`、`POST /v1/sessions` 均为 501。构建出的 `qa-widget.iife.js` 在 jsdom 中按 data 属性只挂载一次，样式只在 Shadow DOM 内，销毁后移除节点。

## 3. 未验证与延期项（以下 P1 历史记录，当前状态见 P2 阶段复核）

以下每条描述**原始 P1 时点**，与现在的 P2 管理端实现和真实浏览器 E2E 不同；不要据此推断 P2 仍没有数据库、解析、关键词索引或 Playwright。

- P1-A2 的核心 scaffold 与事件测试现已纳入默认 pytest 收集；独立审查及 P2 Gate 修复结果见阶段复核报告。原始 P1 的 150 项记录未包括核心测试。
- P1-B（WebUI/WebWidget）只在 jsdom 中测试，未在真实浏览器中手动点测；`test:e2e`（Playwright）随 P3/P4 的插件与管理端用例建立。
- 真实语料、多格式解析、OCR、数据库、任务队列、模型发现/安装/推理、检索质量与延迟：全部未执行，不得引用为通过。
- 本轮未访问 Ollama/LM Studio 官方文档（网络校验未通过），适配器协议与取消语义仍是待核验契约；本机只读观察到 0.17.5 与两个已下载模型，未加载、未验证角色。
- Agent Insight：延期，验收材料缺失。

## 4. P1 历史复现（非当前 operational 启动步骤）

```bash
uv sync --all-packages --group dev
uv run --all-packages pytest tests/scaffold tests/contracts -q
uv run --all-packages python scripts/export_contracts.py --check
uv run --all-packages ruff check .
uv run qa-api   # 另开终端：curl -s http://127.0.0.1:8000/healthz
```
