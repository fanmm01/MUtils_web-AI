# P4-B 执行清单与退出状态（前端）

> 更新时间：2026-11-08。基线：未提交共享树，HEAD `376c8b1`；本轮开始前 `211a4659` 已把 P4-B 自行暂停，用户随后明确说“你可以继续了”，据此恢复 B 的实施。本文只记录 P4-B 前端交付；A1/A2/Gate 状态见各自清单与 [P4 复核与真实语料验收](P4复核与真实语料验收.md)。**A1 覆盖率门槛未通过、A2 质量门槛 blocked 仍是项目风险，不由 B 的任何结果抵销。**

## 0. 范围与边界

- 本轮 B 独占并实际改动：`WebWidget/src/{state,view,controller,styles}.ts|css`、`WebUI/src/pages/{issues,models}.ts`、`WebUI/src/components/jobs.ts`、`tests/frontend/**`、`docs/P4-B执行清单.md`、`.gitignore`（仅新增 P4 E2E 输出目录）。
- 新增：`examples/widget-site-a/**`、`examples/widget-site-b/**`、`tests/frontend/e2e/{p4-widget-serve.mjs,p4-widget-hosts.e2e.ts,playwright.p4.config.ts}`、`tests/frontend/issues-p4.spec.ts`、`tests/integration/test_p4_b_refusal_issue.py`。
- 未改：`Contracts/**`、`docs/openapi.json`、`docs/events.schema.json`、`Clients/typescript/src/generated/**`、任何后端文件。

## 1. fake 证据（Vitest + in-memory fake；不证明真实后端）

| 检查 | 结果 |
|---|---|
| `npm run typecheck`（client/webui/widget + tests + e2e tsconfig） | 通过 |
| `npm run test:scaffold`（SDK） | 5/5 |
| `npm run test:scaffold -w @qa/webui`（Vitest） | **38/38 passed**（5 个 spec 文件） |
| `npm run build` | 三工作区通过（含 `qa-widget.js` / `qa-widget.iife.js`） |

本轮新增/修正的 fake 用例：

- `widget keeps the profile binding when the policy switches back to local_only`（评审 B-1）：切到 configured 再切回 local_only，两次 `PATCH /inference` 都保留 `profile_id`；下一问的答案请求同样携带。
- `widget retains turns, loads pinned citation details, records feedback idempotently, and reports failures`：多回合保留、引用详情、反馈幂等键、403 引用错误如实显示。
- `issues-p4.spec.ts`（5 条）：创建补充与发布分离、发布后复测、CAS 解决、过期 revision 409 后刷新、引用权限负例、离开页面中止在途请求。
- 旧“问题页 501 + 整页禁用”断言已替换为真实 501 负例 + 公开 API 形态的列表/分页/审计详情。

## 2. 真实 API / 真实浏览器证据

### 2.1 双独立宿主（真实 qa-api + qa-worker + 真实浏览器）

命令：`cd WebUI && node scripts/run-bin.mjs @playwright/test playwright test --config ../tests/frontend/e2e/playwright.p4.config.ts`

- 端口：API `28765`，API TLS `28766`，site A `28767`，site B `28768`，Ollama 协议替身 `28769`，探测 `28770`（不与 18765/14180 冲突）。
- 站点：`examples/widget-site-a`（Northstar Help Center）与 `examples/widget-site-b`（Fieldnotes Service Desk），各自 HTTPS origin、不同样式、CSP、`frame-ancestors 'none'`、`referrer-policy`；插件使用同一 `WebWidget/dist/qa-widget.iife.js`。
- **结果：4 passed（11.6s，2026-11-08 19:2x，Microsoft Edge headless）**
  1. `site A: cross-origin ask, streaming, citation detail and feedback`
  2. `site B: cross-origin ask, streaming, citation detail and feedback`
  3. `site A: destroy stops requests, remount and two concurrent instances stay isolated`
  4. `site B: narrow mobile viewport keeps the panel inside the viewport and keyboard usable`
- **模型口径：生成来自确定性 Ollama 协议替身，不是真实模型质量证据。** 替身实现 `/api/version`、`/api/tags`、`/api/generate`，从真实 `PINNED_CONTEXT_JSON` 中取证据 chunk 并返回逐字句子，因此证明的是公开 HTTP/SSE、CORS、引用和反馈契约，不是模型效果。
- 旧的 `serve-api.mjs` 与 4 条管理端 E2E 未改动，仍可单独运行；modelless 的 `models-page.e2e.ts` 假定未配置运行时，故 P4 双宿主配置与其分开。

### 2.2 真实 HTTP 下的拒答→补库结论

`tests/integration/test_p4_b_refusal_issue.py`（真实 ASGI app、真实 SQLite、真实 HTTP 形状；仅模型传输为录制替身）：**3 passed，连续 3 次稳定**。

- 证据不足拒答（本轮实现）：`status=refused`，`resolved_scope` **非空**（范围已在拒答前解析），`requested_selection` 同样保留；反馈 `source=refused_answer`；同 KB 补库→发布→链接新修订→解决返回 200；跨 KB 链接被 403/422 拒绝。
- 选库未解析拒答：`resolved_scope` **为 null**、`requested_selection` 仍在。UI 正是据此回退到显式请求目标或知识库目录，并把最终鉴权交给服务端。
- auto 选库拒答：无法凭一条库版本伪造“已链接解决”，服务端返回非 2xx——UI 不会显示伪成功（用例 `test_auto_selection_refusal_cannot_record_a_linked_version`）。
- 已知服务端行为（记录、不归 B 修）：经 `POST /sessions/{id}/answers` 的未解析拒答在 TestClient 后端后台任务不推进时可能停在 `pending`；走公开 `POST /v1/ask`（`wait_seconds`）可得到终态。该点建议 A1 确认后台任务调度语义。

### 2.3 评审意见的修复对照

| 评审项 | 处理 |
|---|---|
| B-1 `local_only` 丢失 `profile_id` → 503 | 已修：`view.ts:read()` 不再按 policy 丢弃 profile；`loadInferenceProfiles` 只按是否可用选 profile，不把 `policy_default` 当过滤；无 profile 时明确提示而不是静默发送。回归：`widget keeps the profile binding...`（fake）+ 真实 API 双宿主 E2E 的每次问答都携带 profile。 |
| 双宿主无浏览器用例 | 已补：4 条真实浏览器用例、独立端口、独立配置；协议替身与真实模型分开标注（见 2.1）。 |
| 拒答→补库被 UI 堵死 | 已修并给出真实 HTTP 结论：`resolved_scope` 为空时回退 `requested_selection`，再为空才给目录候选，并明确提示服务端最终鉴权；三种拒答形态均有真实 HTTP 用例（见 2.2）。 |
| 缺退出证据文档 | 本文。 |
| `jobs.ts` 未知状态/恢复 | `STATE_LABEL` 容错但仍以 `TERMINAL` 集合判定终态（`outcome_unknown` 属终态）；恢复按钮仅对 `kind=model_install` 且 `outcome_unknown` 显示；失败只追加状态文本，不清空事件日志。 |
| `history/loaded` 误把失败/取消显示为完成 | 现在按真实 `terminal` 字段映射；空 `answer_id` 的回合不进入历史。 |
| 模型页刷新后残留旧 profile | 列表刷新时若当前选项消失，回落到首个选项并重新读取修订；编辑器保留服务器返回的 `roles`，保存时带 `expected_revision`。 |
| issue 分页与筛选竞态 | 每次加载递增 generation，旧响应被丢弃；cursor 采用最后一个 `issue_id`，与服务端 `issue_id > cursor` 一致。 |

## 3. 未做 / blocked（不得折算为通过）

| 项 | 状态 | 原因 / 责任 |
|---|---|---|
| 真实模型质量（Recall@10、MRR@10、拒答正确率、零幻觉） | **blocked** | 需用户批准运行时/网络/预算；P4-B 双宿主 E2E 使用协议替身，只证明协议与 UI，不构成模型质量。责任：A2 + 用户。 |
| 真实屏幕阅读器、真实移动设备、真实用户视觉/权限见证 | **pending（用户见证）** | 本轮只做自动化键盘、窄视口与语义检查，不能代替人工见证。责任：用户；B 提供步骤与预期。 |
| 两个普通宿主之外的 Agent Insight 第 8 项 | **P5/blocked** | 不在 P4 范围。 |
| A1 覆盖率门槛、A2 质量门槛 | **未通过/blocked（属 A 组）** | 见各自清单；B 不代签、不降标。 |
| 真实权重 pull/续传 | **未验收（A1）** | 同上。 |
| 多主体认证 | **未交付（A1 边界）** | 当前部署仍是 `local-operator` 单主体；UI 只按服务端返回的身份展示，不推断权限。 |
| `POST /sessions/{id}/answers` 未解析拒答可能停 pending | **待 A1 确认** | 真实 HTTP 观察；B 不改后端，也不在 UI 假装完成。 |
| 模型页 profile 编辑的完整角色校验 | **部分** | 当前可保留并提交既有 `roles`，但页面没有新增角色身份编辑 UI；真实角色验证仍需后端 runtime。 |

## 4. 命令与结果（本树）

```text
npm run typecheck                                  通过（client/webui/widget + tests + e2e）
npm run test:scaffold                              SDK 5/5，WebUI Vitest 38/38，5 个 spec 文件
npm run build                                      三工作区通过
playwright test --config .../playwright.p4.config.ts   4/4 passed（端口 28765–28770，11.6s）
pytest tests/integration/test_p4_b_refusal_issue.py 3 passed
pytest tests/integration/test_p4_b_refusal_issue.py \
       tests/integration/test_p4_a1_closed_loop.py    6 passed
```

## 5. 证据与边界声明

- 本文所有数字均为本轮在本树上的实际运行结果；未运行项写 blocked/pending。
- 双宿主 E2E 的“生成”来自确定性协议替身，**不是真实模型**；真实模型质量与四个检索消融仍保持 blocked。
- fake 通过不等于真实后端通过；真实 API 结论均单独列在 §2.2。
- 未修改 `Contracts/**`、生成文件、`docs/openapi.json`、`docs/events.schema.json`。
