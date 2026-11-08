# P3-B 执行清单与当前状态（前端）

> 更新时间：2026-11-08。基线：未提交共享树（HEAD `376c8b1`），后端 A1/A2 修复后的树。
> 本文只记录 P3-B 前端交付；A1/A2/Gate 的状态见各自执行清单，本文件不修改它们。

## 1. 交付范围

| 面 | 文件 | 状态 |
|---|---|---|
| 冲突三策略 UI | `WebUI/src/pages/imports.ts` | 已交付 |
| 模型页 | `WebUI/src/pages/models.ts` | 已交付 |
| Widget 问答/推理 | `WebWidget/src/{controller,state,view,selector,styles}.ts` | 已交付 |
| SDK SSE 终态 | `Clients/typescript/src/sse.ts` | 已交付 |
| 前端假服务 | `tests/frontend/fake-api.ts` | 已对齐真实语义 |
| 前端测试 | `tests/frontend/{admin,scaffold}.spec.ts`、`tests/frontend/e2e/{admin,import-conflict,models-page,partial-upload}.e2e.ts` | 已交付 |

## 2. 三类证据（必须分开读）

### 2.1 fake 证据（不证明真实后端）

- `npm run test:scaffold -w @qa/webui`：**32 passed**。
- 覆盖：冲突默认阻断/三选一/显式 resolve/`resolution_id` 传递；模型页 installed/running/downloaded/loaded/verified_roles/unknown 渲染、未知不推断、验证请求带 `Idempotency-Key`、安装先预览后确认；Widget 单/多/auto、inference 选择、v2 SSE 句子与引用、拒答、取消、destroy。
- `fake-api.ts` 按真实语义对齐：`source_divergences` 以 `(source_id, path)` 保存 `{sourceDigest, manualRevisionId}`，仅两项同时匹配才抑制冲突；`use_source`/普通导入清除 divergence；`fork_document` 分配新 doc id 并命名为 `manual copy <document_id>`；resolve 拒绝同 key 异体，apply 复验 baseline/active version。

### 2.2 真实 API/真实浏览器证据

- `npm run test:e2e`（Playwright，真实 `qa-api` + `qa-worker`，Edge）：
  - `admin main flow` 1 passed
  - `import conflict requires an explicit strategy and applies the resolution` 1 passed
  - `models page shows backend-host facts only and never auto-probes` 1 passed
  - `partial browser upload keeps unselected source content` 1 passed
  - **合计 4 passed**，端口 `28765/24180`（Playwright 配置默认测试端口），运行时间 2026-11-08 02:14–02:26。
- 冲突 E2E 断言：服务端报告的冲突存在 → 确认按钮禁用 → 三种策略单选且默认未选 → 选择后生成 resolve（带 `Idempotency-Key`）→ 导入请求携带 `resolution_id` → 作业成功 → 手工文本未被覆盖。
- 版本漂移：apply 在基线/活动版本变化后返回 409，界面显示“这份预览已失效”，不假成功。
- 模型页 E2E：无实时运行时（本机未配置 Ollama endpoint）时显示服务端 `PROVIDER_UNAVAILABLE` 与空表，不伪造模型；页面加载不触发 discovery/install；无 provider URL/凭据字段。
- 两独立宿主：**未验收/blocked**。现只有 WebUI 一个宿主；`WebWidget` 已在 fake 和 WebUI 内挂载验证，但 plan §71 要求的“两个不同 origin/样式的普通宿主示例”尚未创建，不能把管理端 E2E 折算为两宿主证据。

### 2.3 未交付 / 明确边界

- 两个独立普通宿主站点（不同 origin/样式）的小型示例与跨域 Playwright：未交付。
- 真实 Ollama/真实模型生成：本环境未配置运行时；模型页只验证了“无运行时”诚实状态与后端能力读取。
- Widget 真实模型问答（真实嵌入/生成/引用内容）：fake SSE 已验事件消费；真实 `/v1/ask` 的模型质量未在本机验证。
- WebUI 源目录 partial 选择 UI、反馈/问题页动作仍按 P4 延期，不在 P3-B 声称完成。

## 3. 命令与结果

| 命令 | 结果 |
|---|---|
| `npm run typecheck` | 通过（client/webui/widget） |
| `npm run build` | 通过 |
| `npm run test:scaffold -w @qa/client` | 5/5 passed（scaffold + parity） |
| `npm run test:scaffold -w @qa/webui` | 32/32 passed |
| `npm run test:e2e`（端口 28765/24180） | 4/4 passed |
| `git diff --check` | 通过（仅 CRLF 提示） |

## 4. 依赖与口径

- 本清单的通过结果运行在**未提交共享树**上，后端 A1/A2 仍有并行改动；E2E 结果只能作为该时间点的过程基线。
- 后端契约、`Contracts/*`、生成型 `Clients/typescript/src/generated/*` 均未由 B 手改。
- **P4 Contract Gate 冻结后由评审官在端口 29765/25180 重跑真实 E2E：4/4 passed（20.0s，2026-11-08 03:03；HEAD `376c8b1` + 未提交改动，后端最后一次写入 02:57）。** 第 2.2 节的 4/4 是 2026-11-08 02:14–02:26 的早期过程快照；两次都只覆盖 WebUI 一个宿主，**不是两独立宿主证据**。
- 两独立普通宿主站点：P3 未交付/blocked；P4-B 必须补两个不同 origin 的宿主示例后再验。
- 已知 P3 遗留反向不一致（P4-B 开工时处理，不在 P3-B 声称范围）：真实 `GET /v1/issues` 已可返回 200，但 `WebUI/src/pages/issues.ts` 文案、`tests/frontend/fake-api.ts` 默认分支和 `tests/frontend/admin.spec.ts` 的负例仍按 501 表达；P4-B 前需改为真实 200 列表 + 可切换的 501 负例。

