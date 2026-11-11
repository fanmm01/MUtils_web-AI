# P4 前端整体 Code Review

- 审查日期：2026-11-09
- 审查范围：`WebUI/**`、`WebWidget/**`、`Clients/typescript/src/**`（不含 `generated/`）、`examples/widget-site-a|b/**`、`tests/frontend/**`
- 审查方式：逐文件阅读 + 关键路径代码追踪 + 实际运行（Vitest、默认 Playwright 配置、P4 harness）
- 性质：代码审查 + 修复记录，不是 P4 Gate 签收
- 环境：Windows 11 10.0.26200，Node v24.15.0，仓库 `D:\Datastruct\MUtils_web&AI`

## 0. 结论摘要

> **状态（2026-11-09 修复轮）**：X-1/X-2/X-3、M-1…M-12、m-1…m-13、n-1…n-9 已全部修复并带回归用例。
> 复验：`npm run typecheck` 三工作区通过；`npm run test:scaffold` SDK 5/5、Vitest **47/47**（6 个 spec 文件）；
> `npm run build` 三工作区通过；默认 `npm run test:e2e` **4/4 passed**；P4 双宿主 `playwright.p4.config.ts` **4/4 passed**。
> 详见 §9 修复对照与复验证据。

| 等级 | 数量 | 含义 |
| --- | --- | --- |
| BLOCKER | 3 | 当前测试入口不可用 / 证据失真，必须先修 |
| MAJOR | 12 | 真实功能缺陷或竞态，会在正常操作下产生错误结果 |
| MINOR | 13 | 边界、可访问性、诚实性细节 |
| NIT | 9 | 重复代码、死代码、样式重复 |
| 优点 | 10 | 见 §5 |

审查时的实际运行结果（修复前）：

- `npm run test:scaffold`：SDK 5/5、WebUI Vitest 38/38 通过（当时基线）。
- 默认 Playwright 配置（`npm run test:e2e` 使用的配置）：`--list` 收集到 8 条用例，其中 4 条来自 `p4-widget-hosts.e2e.ts`；实跑 `site A: cross-origin ask...` 失败（`page.goto https://127.0.0.1:28767` 连接被拒）。即 **`npm run test:e2e` 当时整体是红的**（X-1）。
- `node tests/frontend/e2e/p4-widget-serve.mjs` 在 Git Bash 中可启动；在普通 Windows 环境（PowerShell / 系统 PATH）中因找不到 OpenSSL 直接退出（X-2，已定位到根因）。

最需要先处理的 5 件事：

1. X-1 默认 E2E 配置收集了需要专属 harness 的用例 → `npm run test:e2e` 必然失败。
2. X-2 手动实例化测试的 harness 依赖 `openssl`，在 Windows 默认 PATH 下不可用，且报错信息误导。
3. M-4 管理端无法创建第一个推理配置：全新部署下 Widget 问答必然 503。
4. M-1/M-2 问题反馈页存在"打开 A 却显示 B"的竞态，且共享状态节点会被搬进详情区，列表错误从此不可见。
5. M-6 Widget 的历史请求竞态会抹掉刚完成的回答（多轮场景直接丢内容）。

---

## 1. BLOCKER

### X-1 默认 E2E 套件收集了专属 harness 的用例，`npm run test:e2e` 必然失败

- 位置：[tests/frontend/e2e/playwright.config.ts:22](../tests/frontend/e2e/playwright.config.ts#L22)（`testMatch: "*.e2e.ts"`）、[tests/frontend/e2e/p4-widget-hosts.e2e.ts:13-14](../tests/frontend/e2e/p4-widget-hosts.e2e.ts#L13-L14)（SITE_A/SITE_B 固定 `https://127.0.0.1:28767/28768`）
- 证据（实跑）：

```text
$ node scripts/run-bin.mjs @playwright/test playwright test --list --config ../tests/frontend/e2e/playwright.config.ts
  ... p4-widget-hosts.e2e.ts:55:3 › site A: cross-origin ask, streaming, citation detail and feedback
  ... p4-widget-hosts.e2e.ts:89:1 › site A: destroy stops requests, remount and two concurrent instances stay isolated
Total: 8 tests in 5 files

$ playwright test --config .../playwright.config.ts --grep "site A: cross-origin"
  navigating to "https://127.0.0.1:28767/" ... 1 failed
```

- 失败机制：默认配置只启动 `serve-api.mjs`（18765）和 Vite（14180），不启动 28767/28768 的 HTTPS 宿主，也不启动协议替身。P4 用例被收集后必然 `ERR_CONNECTION_REFUSED`。
- 影响：README 与 `docs/development.md` 推荐的 `npm run test:e2e` 现在会红；P4 之前"4 条管理端 E2E 未改动、仍可单独运行"的记录已被破坏。
- 修复：默认配置 `testMatch: ["admin.e2e.ts","import-conflict.e2e.ts","partial-upload.e2e.ts","models-page.e2e.ts"]`（或 `testIgnore: "p4-widget-hosts.e2e.ts"`）；`playwright.p4.config.ts` 保持 `testMatch: "p4-widget-hosts.e2e.ts"`。给根 `package.json` 拆一个 `test:e2e:p4` 更清楚。

### X-2 P4 harness 在 Windows 默认环境找不到 OpenSSL，且错误信息误导

- 位置：[tests/frontend/e2e/p4-widget-serve.mjs:120-125](../tests/frontend/e2e/p4-widget-serve.mjs#L120-L125)

```js
const certResult = spawnSync("openssl", [...], { cwd: workDir, stdio: "ignore" });
if (certResult.status !== 0) throw new Error("Could not create the throwaway HTTPS certificate; OpenSSL is required");
```

- 根因（已复现，见附录 A）：本机 OpenSSL 来自 Git for Windows，位于 `D:\Program Files\Git\mingw64\bin\openssl.exe`；但 **Windows 系统 PATH 只有 `D:\Program Files\Git\cmd`**。Git Bash 会额外注入 `mingw64\bin`，所以从 Git Bash 运行成功、从 PowerShell/VSCode 任务运行失败。`spawnSync` 返回 `{status: null, error: ENOENT}`，`stdio: "ignore"` 又把原因吞掉，最终只剩误导性的"OpenSSL is required"。
- 影响：手动实例化/双宿主验证（用户当前正要做的事）在默认环境不可用；失败信息无法定位。
- 修复（任一）：
  1. 解析候选路径：`where.exe openssl` → 失败后尝试 `%ProgramFiles%\Git\mingw64\bin\openssl.exe`、`%ProgramFiles%\Git\usr\bin\openssl.exe`；
  2. 使用 Node 内置能力生成自签证书（如引入 `selfsigned` 依赖，需评估新增依赖）；
  3. 至少在错误信息中带上 `certResult.error?.code` 与尝试过的路径；
  4. 改 `stdio: "pipe"` 并在失败时打印 stderr。
- 附带：[p4-widget-serve.mjs:22](../tests/frontend/e2e/p4-widget-serve.mjs#L22) 把 Python 固定为 `.venv/Scripts/python.exe`，没有像 `serve-api.mjs` 那样按平台分支（`serve-api.mjs:22-23`），跨平台会直接失败（见 M-13）。

### X-3 fake 历史接口伪造"已完成 + 固定文本"，使历史相关 UI 断言失去意义

- 位置：[tests/frontend/fake-api.ts:629-637](../tests/frontend/fake-api.ts#L629-L637)

```js
.map((answer) => ({ turn_id: `turn_${answer.answer_id}`, answer_id: answer.answer_id,
  question: answer.question, answer_text: "请先下载安装包。", terminal: "completed", ... }))
```

- 问题：无论真实答案是 `refused`、`failed` 还是 `cancelled`，fake 一律返回 `terminal: "completed"` 和同一段固定文本。P4-B 报告里"`history/loaded` 误把失败/取消显示为完成"是靠**改前端代码**修的，但 fake 仍然在服务端侧伪造成功，因此没有任何测试能防止回归；同样也覆盖不到 M-6 的历史竞态。
- 影响：`admin.spec.ts:200`（"widget retains turns..."）等用例在"历史渲染错误"时依然会绿。属于测试证据失真，不只是覆盖率问题。
- 修复：fake 按 `state.answers` 的真实 `status` 返回 `terminal`，`answer_text` 取真实事件文本；补一条"历史中 refused/failed/cancelled 的回合渲染"用例。

---

## 2. MAJOR

### M-1 问题反馈页：先后点开 A、B 时，慢返回的 A 会覆盖 B

- 位置：[WebUI/src/pages/issues.ts:79-84](../WebUI/src/pages/issues.ts#L79-L84)

```ts
async function openSelected(issueId: string): Promise<void> {
  detail.replaceChildren(note("正在读取问题和原回答…"));
  const outcome = await attempt(status, "读取问题", () => ctx.client.getIssue(issueId, ...));
  if (!outcome.ok || ctx.signal.aborted) return;
  detail.replaceChildren(await issueWorkspace(ctx, outcome.value, status, ...));
}
```

- 失败场景：操作员点 A（网络慢），再点 B；B 先返回并渲染，A 后返回，把 B 的工作区替换成 A。操作员随后在"看起来是 B"的详情里对 A 执行创建补充/复测/记录解决。
- 与已有做法的对比：列表 `load()` 用了 `generation`（[issues.ts:51-66](../WebUI/src/pages/issues.ts#L51-L66)），`openSelected` 却没有同样的令牌。
- 修复：`let detailGeneration = 0; const current = ++detailGeneration;`，`await issueWorkspace(...)` 之后比较 `current === detailGeneration` 再 `replaceChildren`；`issueWorkspace` 内部长链路也要在关键 await 后检查。

### M-2 问题反馈页：页面级状态节点被搬进详情区，列表错误从此不可见

- 位置：[WebUI/src/pages/issues.ts:32](../WebUI/src/pages/issues.ts#L32)（创建）、[:91](../WebUI/src/pages/issues.ts#L91)（放进"问题列表" section）、[:141](../WebUI/src/pages/issues.ts#L141) 与 [:383](../WebUI/src/pages/issues.ts#L383)（作为详情 `article` 的最后一个子节点）
- 机制：同一个 `status.element` 先挂在列表区；打开工作区时被 `append` 到详情 `article`，DOM 会**移动**它。此后列表查询的错误/进度渲染到详情区；切走页面后详情被移除，节点脱离文档，后续列表失败再也看不到。
- 附加影响：`issueWorkspace` 内的多个子加载（getAnswer、getKnowledgeCatalog、getKB、listProfiles）共用这个页面级 status，错误位置与语义都错位。
- 修复：给工作区单独建 `workspaceStatus`；页面级 `status` 只用于列表查询，且永远不移动到别处。补一条"打开详情后列表加载失败仍显示在列表区"的用例。

### M-3 导入冲突：解决记录请求返回后，会覆盖操作员期间改过的策略

- 位置：[WebUI/src/pages/imports.ts:551-589](../WebUI/src/pages/imports.ts#L551-L589)；策略变更在 [:535-541](../WebUI/src/pages/imports.ts#L535-L541)

```ts
// 单选变化时
choices.set(...); resolution = null; resolveSlot.replaceChildren(); update();
...
// runResolve 请求返回后（无令牌、无中止）
resolution = outcome.value;
status.ok("已生成冲突解决记录。...");
update();
```

- 失败场景：操作员点"生成冲突解决记录"（`keep_manual`），请求未返回时把可见选项改成 `use_source`（此时 `resolution=null`、确认按钮禁用，界面提示"策略已更改，请重新生成"）；旧请求返回后 `resolution` 被重新赋值，确认按钮重新可用，最终以 `keep_manual` 提交。服务端只校验"决策完整且与观测冲突一致"，不会知道操作员想要的是 `use_source`，因此静默按旧策略导入。
- 修复：`runResolve` 开头记录 `const requestChoices = new Map(choices)`，返回后若 `requestChoices` 与当前 `choices` 不一致，则丢弃结果并保留"请重新生成"提示；或以 `generation` 计数丢弃过期响应。

### M-4 模型页无法创建第一个推理配置，全新部署无法问答

- 位置：[WebUI/src/pages/models.ts:211-231](../WebUI/src/pages/models.ts#L211-L231)

```ts
const saveProfile = async (): Promise<void> => {
  const previous = selectedProfile;
  if (savingProfile || !previous || previous.profile_id !== profileRevision.value) {
    profileStatus.done("请先加载推理配置修订，再保存。");
    return;
  }
  ... ctx.client.putProfile(previous.profile_id, {...})
```

- 事实：`WebUI/src` 中 **没有任何** `createProfile` 调用（`grep createProfile WebUI/src` 为空），只有 `putProfile`；页面只能编辑已存在的配置。客户端方法存在（[client.ts:257](../Clients/typescript/src/client.ts#L257)），后端路由也存在（`POST /v1/inference-profiles`）。
- 失败场景：全新部署 → 模型页"推理配置"为空 → 无任何创建入口 → Widget 首次问答时服务端因 `inference.profile_id is None` 返回 `PROVIDER_UNAVAILABLE`（[conversations.py:360-365](../ServiceAPI/src/qa_service/conversations.py#L360-L365)）。这正是 `p4-widget-serve.mjs` 必须用 curl/fetch 直接建 profile 的原因。
- 影响：课程验收第 5/7 项在纯 WebUI 操作路径下无法完成；用户只能靠脚本/curl 绕过。
- 修复：在配置区加"新建推理配置"（选择已通过角色验证的模型、policy），提交 `createProfile`；无模型时明确提示先去"角色验证"。补一条"空配置 → 新建 → Widget 可问答"的 Vitest 用例。

### M-5 继续安装后展示的是替换任务，但没有继续跟踪它

- 位置：[WebUI/src/components/jobs.ts:140-163](../WebUI/src/components/jobs.ts#L140-L163)

```ts
const resume = async (): Promise<void> => {
  ...
  render(await client.resumeJob(jobId, { signal: options.signal }));  // 只渲染一次
  status.done("已请求继续安装；以服务端返回的任务状态为准。");
```

- 服务端语义：`POST /v1/jobs/{id}/resume` 对 `outcome_unknown` 安装会**新建**任务并返回 replacement（`operations.py:152-232`），原任务置为 cancelled。而卡片的轮询循环（`jobs.ts:194-220`）在原任务 `outcome_unknown`（终态）时已结束，不会跟随新任务。
- 失败场景：操作员点"继续安装任务"，卡片显示新 job_id，但进度、完成/失败、逐文件诊断永远不再更新。
- 修复：`resume()` 返回替换任务时，用 `watchJob` 新建卡片（或让 `watchJob` 内部支持 jobId 切换并重启循环），旧卡片标为"已被 resume 取代"。

### M-6 Widget：迟到的历史响应会抹掉刚完成的回答

- 位置：[WebWidget/src/controller.ts:131-133](../WebWidget/src/controller.ts#L131-L133)（fire-and-forget）、[WebWidget/src/state.ts:249-267](../WebWidget/src/state.ts#L249-L267)（整体替换 history）

```ts
void this.client.getHistory(sessionId, ...).then((turns) => {
  this.dispatch({ type: "history/loaded", turns });
}).catch(() => undefined);
...
case "history/loaded":
  const activeIds = new Set(state.answer ? [state.answer.answerId] : []);
  const turns = event.turns.filter((turn) => !activeIds.has(turn.answer_id)).map(...)
  return { ...state, history: turns };
```

- 失败场景：首问发出时历史请求在途且返回 `[]`（服务端此刻还没有该回合）；回答先完成并被移入 `history`，之后历史响应到达，`activeIds` 为空、`turns` 为空 → `history: []`，刚完成的回答凭空消失。慢网/小模型（生成快于二次请求）下可复现。
- 修复：`history/loaded` 只做"合并"，不覆盖本地回合；或给历史请求带令牌，完成/离开时作废。

### M-7 Widget 会话不自动滚动，多轮问答需要手动往下拖

- 位置：[WebWidget/src/view.ts:217-245](../WebWidget/src/view.ts#L217-L245)（只 `append`）；滚动容器在 [styles.css:109-113](../WebWidget/src/styles.css#L109-L113)（`.qa-body { overflow-y: auto; }`）；全仓库无 `scrollTop`/`scrollIntoView`
- 失败场景：第一屏（检索范围 + 消息）占满面板，回答与后续回合追加在下方，用户输入框固定但消息区停在顶部；每轮都要手动滚动才能看到新回答，引用与反馈按钮更是找不到。
- 修复：`renderAnswers` 末尾（且仅当用户原本已接近底部时）把 `.qa-body`（或消息容器）滚到底；发送后无条件滚到最新回合。注意不要把滚动容器放在 `.qa-messages` 上而破坏 scope 区。

### M-8 Widget 每个流事件都重建全部回合，且 aria-live 会反复重读整段会话

- 位置：[WebWidget/src/view.ts:227-234](../WebWidget/src/view.ts#L227-L234)、消息区声明 [:66-72](../WebWidget/src/view.ts#L66-L72)

```ts
parts.messages.querySelectorAll(".qa-turn").forEach((node) => node.remove());
for (const answer of [...history, ...(current ? [current] : [])]) parts.messages.append(renderTurn(answer));
```

- 机制：`answer.delta` 每来一小段就触发一次 reduce → `render()` → 整个会话的 DOM 全量删除重建；`role="log" aria-live="polite"` 挂在被重建的容器上，辅助技术会把整段历史当作新内容反复播报。
- 影响：长会话 O(n²) DOM 操作；屏幕阅读器用户几乎无法使用多轮问答；选中文本在每次增量时丢失。
- 修复：增量更新当前回合（只更新 `.qa-answer-body` 与引用列表），历史回合不重建；把 live region 缩小到"当前回合的状态/回答"，历史区改用 `aria-live="off"`。

### M-9 Widget 在配置未加载完时提问，会拿到 503 而不是可用配置

- 位置：[WebWidget/src/controller.ts:74-82](../WebWidget/src/controller.ts#L74-L82)（`open()` 才异步加载 profiles）、[:111-137](../WebWidget/src/controller.ts#L111-L137)（`send()` 直接发）、[state.ts:45-46](../WebWidget/src/state.ts#L45-L46)（初始 `inference: null`）
- 失败场景：打开面板立刻输入（或 `openOnMount` 后脚本自动提问），`listProfiles` 尚未返回，`send()` 不带 `inference`；服务端 `accept` 因 `inference.profile_id is None` 返回 503。与此同时选择器的 note 显示"服务端没有提供可用的推理配置；请先在管理端创建配置。"（`view.ts:139-142`），把"加载中"误报成"没有配置"。
- 修复：发送前若 `inferenceProfiles` 仍在加载则等待（`await this.profilesReady`）；note 增加"加载中…"状态；或在发送时由服务端默认 profile 兜底（需契约变更，属 A 组决策）。

### M-10 Widget：改完范围/推理后立刻回车，这一轮仍用旧值

- 位置：[WebWidget/src/controller.ts:114-116](../WebWidget/src/controller.ts#L114-L116)（发送时快照 `state.inference`）、[:263-303](../WebWidget/src/controller.ts#L263-L303)（`applyInference` 异步 PATCH）、[:314-344](../WebWidget/src/controller.ts#L314-L344)（`applySelection` 异步 PATCH）
- 失败场景：会话已存在，操作员把"下一轮使用"改成新配置/新知识库后立即回车；`send()` 读到的是 PATCH 返回前的旧 `inference`，并**显式**把它放进 `submitAnswer` 请求体（服务端 `request.inference or session.inference` 会优先用请求体），于是本轮按旧配置执行；范围同理（请求体不带 selection，服务端用尚未 PATCH 的旧 session.selection）。界面显示"下一轮使用：新值"，实际回答用旧值。
- 修复：`applyInference`/`applySelection` 期间禁用发送或让 `send()` 等待在途 PATCH（保存 promise）；至少在本轮回答的 `answer-meta` 中如实展示服务端返回的 effective 值（已有 `resolved_scope`，inference 只在 SSE `inference.bound` 与 `answer.received` 时更新，可再显式提示"将在下一轮生效"）。

### M-11 模型页"检测运行时"发送的是 kind，不是 allow-list 的 target_id

- 位置：[WebUI/src/pages/models.ts:328-338](../WebUI/src/pages/models.ts#L328-L338)（`runtimeCapabilities.set(runtime.kind, runtime)`）、[:372-380](../WebUI/src/pages/models.ts#L372-L380)（`const targets = [...runtimeCapabilities.keys()]`）
- 服务端语义：[Contracts/src/qa_contracts/model_ports.py:34-40](../Contracts/src/qa_contracts/model_ports.py#L34-L40) 用 `target.target_id` 建索引，非 allow-list 项返回 `VALIDATION_FAILED`。
- 失败场景：任何 `target_id != kind` 的部署（P4 harness 用的就是 `target_id=p4-widget-protocol, kind=ollama`）点"检测运行时"都会 422；只有 `target_id` 恰好叫 `ollama` 的部署能工作。
- 修复：从 `runtimeTargets` 取 `target_id`，按 `runtimeCapabilities.has(runtime.kind)` 过滤；把 `loadCapabilities` 返回的 kind 集合与 target 列表分开命名，避免再混用。

### M-12 fake 的 discovery 校验同样用 kind，掩盖了 M-11

- 位置：[tests/frontend/fake-api.ts:695-700](../tests/frontend/fake-api.ts#L695-L700)

```ts
if (targets.some((target) => !modelCapabilities.runtimes.some((runtime) => runtime.kind === target)))
  return invalid("target_ids", "unknown runtime target");
```

- 影响：fake 与真实后端语义相反。即使有人把 M-11 的 bug 写进 UI，Vitest 也会绿；反之，正确实现（发送 target_id）在 fake 下会被拒。
- 修复：fake 维护 `state.targets`（`target_id` ↔ `kind`），按 `target_id` 校验；补一条 `target_id != kind` 的用例。

---

## 3. MINOR

| ID | 位置 | 问题 | 建议 |
| --- | --- | --- | --- |
| m-1 | [models.ts:282-292](../WebUI/src/pages/models.ts#L282-L292) | 连续两次"生成安装预览"，旧响应后到会覆盖新预览（无令牌）；表单显示的是新输入，预览事实来自旧输入 | 加 generation 令牌，丢弃过期响应 |
| m-2 | [models.ts:294-299](../WebUI/src/pages/models.ts#L294-L299) | 确认安装没有传 `signal: ctx.signal`，离开页面后仍会建任务，卡片挂到已卸载的页面 | 传 signal；或在离开后明确提示任务已创建并给 job id |
| m-3 | [models.ts:361-363](../WebUI/src/pages/models.ts#L361-L363) | 模型列表只取第一页（默认 50），后续模型不出现在表格与"角色验证"下拉 | 跟随 `next_cursor` 或提供"加载更多"；至少显示"仅前 50 个" |
| m-4 | [issues.ts:67-70](../WebUI/src/pages/issues.ts#L67-L70) | "加载更多"失败会把已加载的 50 条替换成错误行，并隐藏加载更多 | 追加错误行，保留已有行与重试按钮 |
| m-5 | [issues.ts:75-76](../WebUI/src/pages/issues.ts#L75-L76) | 用"本页是否等于 PAGE_SIZE"推断是否还有下一页；服务端游标在 `X-Next-Cursor` 响应头（[feedback.py:44-48](../ServiceAPI/src/qa_service/routes/feedback.py#L44-L48)），SDK 不暴露响应头 | 让 SDK 暴露 next cursor，或接受"最后一页多一次空请求"并在文档写明 |
| m-6 | [issues.ts:318-329](../WebUI/src/pages/issues.ts#L318-L329) | 复测终态为 failed/cancelled 时仍启用"记录解决结论" | 服务端允许（[feedback.py:151-166](../ServiceAPI/src/qa_service/feedback.py#L151-L166) 只校验是本次记录的 retest），所以不算越权；但 UI 应在按钮旁如实显示"复测失败，仍可记录结论" |
| m-7 | [issues.ts:79-84](../WebUI/src/pages/issues.ts#L79-L84) | 打开详情后焦点不移动，键盘/读屏用户不知道内容已更新 | 仿照 [content.ts:131](../WebUI/src/pages/content.ts#L131) 聚焦工作区 `h3`（加 `tabindex=-1`） |
| m-8 | [WebWidget/src/controller.ts:193-208](../WebWidget/src/controller.ts#L193-L208) + [state.ts:241-248](../WebWidget/src/state.ts#L241-L248) | 反馈失败后保留 `feedbackKey`；改选另一评分重试会复用旧 key，服务端按 `request_hash` 判 409（[repositories.py:2544-2548](../Infrastructure/src/qa_infrastructure/repositories.py#L2544-L2548)），此后该回答无法再反馈 | 失败且评分变化时清空 key；把 409 映射成可重试的新 key |
| m-9 | [WebWidget/src/controller.ts:229-236](../WebWidget/src/controller.ts#L229-L236) + [sse.ts:43-75](../Clients/typescript/src/sse.ts#L43-L75) | 事件流持续 403/404 时无限重连；`request/failed` 不清 `submitting`，发送按钮一直禁用 | 4xx 永久错误不重连；`request/failed` 对邮箱/流错误设置终态或提供"停止等待" |
| m-10 | [state.ts:167-168](../WebWidget/src/state.ts#L167-L168)、[:281-354](../WebWidget/src/state.ts#L281-L354) | 一次瞬时流错误后，即便随后正常完成，红色错误条仍保留（流事件不清 `error`） | 收到新的 delta/终态时清除非终态错误，或在完成时折叠为"曾重连" |
| m-11 | [imports.ts:505-517](../WebUI/src/pages/imports.ts#L505-L517) vs [:550](../WebUI/src/pages/imports.ts#L550) | `missingDetails` 分支在 `const resolve` 声明前调用 `update()`，命中时 TDZ `ReferenceError`（该防御分支的说明永远不会显示，预览区整体渲染失败） | 把 `resolve`/`confirm` 声明提前，或让 `update()` 用可选检查 |
| m-12 | [WebUI/src/pages/qa.ts:12](../WebUI/src/pages/qa.ts#L12)、[tests/frontend/scaffold.spec.ts:241-249](../tests/frontend/scaffold.spec.ts#L241-L249) | 试问页仍显示"尚未实现…将在 P3 实现"横幅，与 P3/P4 已交付事实不符；测试还把 `qa` 排除在 `IMPLEMENTED_PAGES` 外，锁定了这句过期文案 | 改用 `pageIntro`，并更新 scaffold 用例 |
| m-13 | [p4-widget-serve.mjs:22](../tests/frontend/e2e/p4-widget-serve.mjs#L22) | 固定 `.venv/Scripts/python.exe`，无平台分支；macOS/Linux 直接报"Missing ..." | 与 `serve-api.mjs:22-23` 相同的平台分支 |

---

## 4. NIT

| ID | 位置 | 问题 |
| --- | --- | --- |
| n-1 | [WebWidget/src/styles.css:210,270](../WebWidget/src/styles.css#L210) | `.qa-message-refusal` 规则重复两遍（第 210、270 行） |
| n-2 | [WebWidget/src/styles.css:262,346](../WebWidget/src/styles.css#L262) | `.qa-cancel:focus-visible` 在两组焦点规则中重复 |
| n-3 | [WebUI/src/pages/models.ts:482-496](../WebUI/src/pages/models.ts#L482-L496) | `loadProfileDetail` 无调用方（死代码），且不带 signal |
| n-4 | [WebUI/src/pages/issues.ts:96-101](../WebUI/src/pages/issues.ts#L96-L101)、[:136](../WebUI/src/pages/issues.ts#L136) | `filterIssues` 无调用方；`historyStatus` 创建后从不写入 |
| n-5 | [models.ts:502-507](../WebUI/src/pages/models.ts#L502-L507) vs [imports.ts:723-726](../WebUI/src/pages/imports.ts#L723-L726) | 两份 `formatBytes/formatSize`：同一大小在模型页显示 GB、导入页显示 MB，口径不一致 |
| n-6 | [models.ts:509-512](../WebUI/src/pages/models.ts#L509-L512)、[imports.ts](../WebUI/src/pages/imports.ts)、[issues.ts:420-425](../WebUI/src/pages/issues.ts#L420-L425) | 三份 idempotency key 生成器 |
| n-7 | [WebWidget/src/state.ts:70-85](../WebWidget/src/state.ts#L70-L85) | `AnswerState.sessionId` 与 citation 的 `revision_digest/content_hash` 在 Widget 内无消费方，每次更新都复制 |
| n-8 | [WebWidget/src/state.ts:208-228](../WebWidget/src/state.ts#L208-L228) vs [:281-354](../WebWidget/src/state.ts#L281-L354) | 立即终态与 SSE 终态的字段映射分叉：同一 failed 答案走不同传输会得到不同的 `incomplete`/citations 结果 |
| n-9 | [Clients/typescript/src/sse.ts:85,98](../Clients/typescript/src/sse.ts#L85-L98) | `eventId` 在 flush 后不重置；若某事件缺 `id:` 行会继承上一个 id，重连去重可能误丢事件（服务端目前每个事件都带 id，属防御性缺陷） |

另：`examples/widget-site-a|b` 的 `site.js` 均未演示 `getCredential`，而 `POST /v1/widget/tickets` 已实现（[operations.py:230](../ServiceAPI/src/qa_service/routes/operations.py#L230)）；示例与能力的宣传口径不一致，建议补一个票据示例或明确写"仅公开知识库"。

---

## 5. 做得好的地方（有出处）

1. **文本安全**：全仓库无 `innerHTML/insertAdjacentHTML/eval/localStorage`；所有服务端文本经 `renderSafeText` 文本节点插入（[WebWidget/src/render.ts:24-31](../WebWidget/src/render.ts#L24-L31)，`grep` 全量核查）。
2. **中止贯穿**：页面切换 `AbortController` 统一作废在途请求（[WebUI/src/main.ts:152-154](../WebUI/src/main.ts#L152-L154)）；`attempt` 统一把 abort 呈现为"请求已中止"（[ui.ts:197-211](../WebUI/src/components/ui.ts#L197-L211)）。
3. **CAS 纪律**：版本发布、文档/问答修订、推理配置、会话范围与推理都带 `expected_*`（[imports.ts:565-568](../WebUI/src/pages/imports.ts#L565-L568)、[models.ts:222-227](../WebUI/src/pages/models.ts#L222-L227)、[controller.ts:290-293](../WebWidget/src/controller.ts#L290-L293)），冲突映射为 409 并给操作建议。
4. **不伪造成功**：501/503/409/404 分别呈现，页面文案明确"以服务端返回为准"（[ui.ts:100-126](../WebUI/src/components/ui.ts#L100-L126)、[state.ts:447-467](../WebWidget/src/state.ts#L447-L467)）；未发现任何本地推断出的成功状态。
5. **任务卡片只信服务端**：轮询 + 事件回放 + 失败重试按钮 + abort-aware sleep，终态由 `TERMINAL` 集合判定（[jobs.ts:194-246](../WebUI/src/components/jobs.ts#L194-L246)）。
6. **Shadow DOM 与样式隔离**：`attachShadow` + `adoptedStyleSheets` 回退 `<style>`，`:host { all: initial }`，宿主样式无法污染插件（[view.ts:186-190](../WebWidget/src/view.ts#L186-L190)、[:324-334](../WebWidget/src/view.ts#L324-L334)）。
7. **SDK 边界**：base URL 拒绝凭据/查询串/片段；路径强制同源；安装/验证强制幂等键；上传超时单独放宽（[client.ts:296-312](../Clients/typescript/src/client.ts#L296-L312)、[:654-656](../Clients/typescript/src/client.ts#L654-L656)）。
8. **SSE 解析质量**：增量 UTF-8 解码、CRLF、注释行、`Last-Event-ID` 续传、按契约识别终态（[sse.ts:77-158](../Clients/typescript/src/sse.ts#L77-L158)）。
9. **测试的诚实性设计**：管理端 spec 覆盖 501、409、422 的真实呈现（[admin.spec.ts:515](../tests/frontend/admin.spec.ts#L515)）；静态用例禁止存储、注入、本地探测与夹具（[scaffold.spec.ts:317](../tests/frontend/scaffold.spec.ts#L317)）。
10. **E2E harness 隔离**：独立端口段、独立临时数据目录、启动前清空、Windows 下 `taskkill /T /F` 杀进程树、退出清理临时目录（[p4-widget-serve.mjs:7-38](../tests/frontend/e2e/p4-widget-serve.mjs#L7-L38)、[:265-290](../tests/frontend/e2e/p4-widget-serve.mjs#L265-L290)）。

---

## 6. 反向核查：检查过但不构成缺陷的点

- **发布冲突后重试**：问题工作区"发布失败后重新读取活动版本再试"（[issues.ts:283-288](../WebUI/src/pages/issues.ts#L283-L288)）看似绕过 CAS，但"发布某个快照"在快照模型下本就是"把活动版本指向它"，服务端 `expected_active_version_id` 仍会拦截并发；真正的风险是**补库快照基于旧版本**，会覆盖他人随后发布的独立内容——这是产品语义问题（快照发布 vs 增量合并），建议由 P4 Gate owner 决定是否要求二次确认，而非直接判为 UI bug。
- **复测失败仍可记录结论**：服务端明确允许（note/linked revision/retest 三者之一即可），UI 未越权；已在 m-6 里降级为文案问题。
- **`qa-launcher` 固定定位**：嵌入 WebUI 的试问页也使用 `position: fixed` 浮层，这是插件的一致行为，不是布局缺陷。
- **`send()` 不传 selection**：会话已存在时服务端会用 session.selection，本身符合契约；问题只在"PATCH 在途"的时序（M-10）。

---

## 7. 建议修复顺序

1. X-1、X-2（半小时级，恢复测试入口与手动 harness）。
2. M-4（全新部署无法问答，阻塞验收演示）。
3. M-1、M-2、M-3（问题反馈/导入的审计正确性）。
4. M-6、M-7、M-8（多轮问答可用性与可访问性）。
5. M-5、M-9、M-10、M-11、M-12。
6. X-3 与其余 MINOR/NIT。

每项修复都应带回归用例；M-11 的回归必须在 fake 中先修正 target_id/kind 语义（M-12），否则修了 UI 反而变红。

---

## 8. 本次审查的边界

- 未跑完整 `npm run test:e2e`（会起真实 API/worker/browser，耗时且与用户的 P4 进程可能冲突）；只跑了 `--list` 与一条 P4 用例以证明 X-1。
- 未连接真实 Ollama，未验证真实模型输出；M-9/M-10 的 503 路径依据服务端代码追踪，未用真实流复现。
- 未做真实屏幕阅读器/移动设备见证；M-8 的播报行为按 ARIA live region 与 DOM 重建机制判定，建议用户见证时确认。
- 未审查 `Clients/typescript/src/generated/**`（生成物）与 `WebUI/dist`（构建产物）。
- 本报告不构成 P4 Gate 通过结论；未运行项不折算为通过。

---

## 附录 A：OpenSSL 根因复现记录

```text
# 1) Git Bash 中可见（Git 注入 mingw64/bin）
$ command -v openssl
/mingw64/bin/openssl

# 2) 真实 Windows PATH（机器级 + 用户级）只含 Git\cmd
MACHINE: D:\Program Files\Git\cmd
USER:    (空)

# 3) 用真实 PATH 让 Node 生成证书：ENOENT
$ node -e "spawnSync('openssl', ['version'], {env: {...process.env, PATH:'<machine>;<user>'}})"
status null error ENOENT

# 4) 实际文件存在于 mingw64
$ ls "D:/Program Files/Git/mingw64/bin/openssl.exe"
-rwxr-xr-x ... openssl.exe

# 5) 在 Git Bash 中运行 harness：成功启动
$ node tests/frontend/e2e/p4-widget-serve.mjs
schema version 14; applied 14, skipped 0
P4 widget protocol E2E ready: https://127.0.0.1:28767 and https://127.0.0.1:28768; API https://127.0.0.1:28766
```

结论：X-2 不是"机器没装 OpenSSL"，而是"Node 进程的 PATH 看不到 Git 附带的 OpenSSL"，且 harness 的 `stdio: "ignore"` 隐藏了 `ENOENT`。

## 附录 B：本次实际执行的命令

```bash
npm run test:scaffold                      # SDK 5/5，WebUI 38/38
cd WebUI && node scripts/run-bin.mjs @playwright/test playwright test --list \
  --config ../tests/frontend/e2e/playwright.config.ts        # 8 tests，含 4 条 P4 宿主用例
cd WebUI && node scripts/run-bin.mjs @playwright/test playwright test \
  --config ../tests/frontend/e2e/playwright.config.ts --grep "site A: cross-origin"   # 1 failed
node tests/frontend/e2e/p4-widget-serve.mjs                # Git Bash 下启动成功
node -e "spawnSync('openssl', ...)"                        # 默认 PATH 下 ENOENT
```

---

## 9. 修复对照（2026-11-09 修复轮）

### 9.1 BLOCKER

| ID | 修复 | 位置 | 回归证据 |
| --- | --- | --- | --- |
| X-1 | 默认配置 `testIgnore: "p4-widget-hosts.e2e.ts"`；新增 `npm run test:e2e:p4` 走 `playwright.p4.config.ts` | [playwright.config.ts:22](../tests/frontend/e2e/playwright.config.ts#L22)、[WebUI/package.json:13-14](../WebUI/package.json#L13-L14) | `--list` 只剩 4 条管理端用例；默认 E2E 4/4 passed |
| X-2 | harness 显式解析 OpenSSL（`QA_OPENSSL` → PATH 探测 → ProgramFiles 下 Git 的两个安装位置），失败时打印真实原因；Python 路径按平台分支 | [p4-widget-serve.mjs:114-160](../tests/frontend/e2e/p4-widget-serve.mjs#L114-L160)、[playwright.p4.config.ts:20-35](../tests/frontend/e2e/playwright.p4.config.ts#L20-L35) | 在 **真实 Windows 系统 PATH**（不含 Git mingw64）下实跑 harness，输出 `P4 widget protocol E2E ready`；P4 E2E 4/4 passed |
| X-3 | fake 历史接口按真实终态与真实文本返回，不再伪造 `completed` + 固定串 | [fake-api.ts:629-650](../tests/frontend/fake-api.ts#L629-L650) | 新增 `widget-state.spec.ts` 的历史合并用例（含 refused 回合） |

### 9.2 MAJOR

| ID | 修复 | 位置 |
| --- | --- | --- |
| M-1 | `openSelected` 引入 `detailGeneration` 令牌，慢返回的旧请求被丢弃 | [issues.ts:79-100](../WebUI/src/pages/issues.ts#L79-L100) |
| M-2 | 工作区改用独立 `workspaceStatus`；页面级 status 只服务列表，错误另在详情区显示 | [issues.ts:141-160](../WebUI/src/pages/issues.ts#L141-L160)、[:458-460](../WebUI/src/pages/issues.ts#L458-L460) |
| M-3 | `resolveGeneration` + 请求时快照策略；期间改选策略则丢弃响应 | [imports.ts:497-499](../WebUI/src/pages/imports.ts#L497-L499)、[:548-596](../WebUI/src/pages/imports.ts#L548-L596) |
| M-4 | 模型页新增"新建推理配置"：只列已通过角色验证且身份已解析的模型，提交 `createProfile` | [models.ts:196-268](../WebUI/src/pages/models.ts#L196-L268) |
| M-5 | `resume` 检测到替换任务后把原卡片标为已被取代，并用 `watchJob` 跟踪新任务 | [jobs.ts:157-186](../WebUI/src/components/jobs.ts#L157-L186) |
| M-6 | `history/loaded` 改为按 id 合并，本地回合优先 | [state.ts:262-292](../WebWidget/src/state.ts#L262-L292) |
| M-7 | 视图新增 `nearBottom`/`scrollToLatest`；打开、追加、流式渲染时保持最新回合可见 | [view.ts:207-215](../WebWidget/src/view.ts#L207-L215)、[:254-256](../WebWidget/src/view.ts#L254-L256) |
| M-8 | 只重建发生变化的回合，历史 DOM 不动；live region 从消息容器移到"正在生成"的回答体 | [view.ts:229-260](../WebWidget/src/view.ts#L229-L260)、[:302-308](../WebWidget/src/view.ts#L302-L308) |
| M-9 | `send()` 先等待 `profilesReady`；推理选择器区分"读取中"与"确实没有配置" | [controller.ts:114-124](../WebWidget/src/controller.ts#L114-L124)、[:82-88](../WebWidget/src/controller.ts#L82-L88)、[view.ts:169-174](../WebWidget/src/view.ts#L169-L174) |
| M-10 | `pendingChanges` 跟踪在途 PATCH，发送前 `allSettled` | [controller.ts:286-292](../WebWidget/src/controller.ts#L286-L292)、[:342-360](../WebWidget/src/controller.ts#L342-L360) |
| M-11 | discovery 改发 allow-list 的 `target_id` | [models.ts:456-466](../WebUI/src/pages/models.ts#L456-L466) |
| M-12 | fake 的 discovery / install preview 都按 `target_id` 校验 | [fake-api.ts:695-706](../tests/frontend/fake-api.ts#L695-L706)、[:760-764](../tests/frontend/fake-api.ts#L760-L764) |

### 9.3 MINOR / NIT

- m-1 预览竞态：`previewGeneration` 令牌。m-2 确认安装传 `signal`。m-3 模型列表跟随 `next_cursor` 取全量。
- m-4/m-5：问题列表改用 `listIssuesPage`（SDK 读取 `X-Next-Cursor`，fake 同步返回该响应头）；翻页失败保留已加载行并显示重试。
- m-6 复测终态非 completed 时明确提示"不能视为已验证"。m-7 工作区 `h3` 可聚焦并在打开后获得焦点。
- m-8 反馈 idempotency key 与评分绑定（新增 `feedbackRating`），换评分自动换 key。
- m-9 SSE 遇到永久 4xx（408/429 除外）不再重连；`stream/ended` 把挂起的回合落为 `failed/STREAM_DISCONNECTED`。m-10 恢复的 delta/终态清除瞬时错误条。
- m-11 `imports.ts` TDZ：`resolve` 在 `update()` 之前声明。m-12 试问页改用 `pageIntro`，scaffold 用例同步。m-13 Python 路径平台分支。
- n-1/n-2 删除重复 CSS 规则；n-3 删除死代码 `loadProfileDetail`；n-4 删除死代码 `filterIssues` 与从未写入的 `historyStatus`；n-5 统一 `formatBytes`；n-6 统一 `newId`；n-7 未再复制无消费方字段（保留字段，仅去掉重复逻辑）；n-8 `stream/ended` 与终态映射统一；n-9 SSE `eventId` 每条事件后重置。

### 9.4 修复期间发现的后端契约变化（前端侧适配，不是前端 bug）

修复轮中，后端被改为「普通内容编辑与确认导入默认自动发布，`stage=true` 为显式退出」（`KBManagement/src/kb_management/content.py`、`ServiceAPI/src/qa_service/worker.py`、`business.py`）。前端与 E2E 相应调整：

- [publish.ts:40-52](../WebUI/src/components/publish.ts#L40-L52)：活动版本等于本次结果版本时，不再断言"内容没有变化，未产生新版本"，改为如实说明"可能已由服务端自动发布"并保留版本 ID。
- [content.ts:272-276](../WebUI/src/pages/content.ts#L272-L276)：保存后的提示改为"是否已进入问答以服务端活动版本为准"。
- [publish-helpers.ts](../tests/frontend/e2e/publish-helpers.ts)：E2E 无论服务端自动发布还是留给显式发布，最终都以 `GET /v1/kbs` 的活动版本为准断言，不依赖按钮是否存在。
- [admin.e2e.ts:165-183](../tests/frontend/e2e/admin.e2e.ts#L165-L183)：版本页断言改为"与服务端活动指针一致，且只有一行标记活动版本"，不再写死某个版本。

### 9.5 复验命令与结果（本轮本树实际运行）

```text
npm run typecheck                    @qa/client、@qa/webui、@qa/widget 全部通过
npm run test:scaffold                SDK 5/5；Vitest 47/47（6 spec 文件）
npm run build                        三个工作区均 built
npm run test:e2e                     4 passed（默认配置，admin/import-conflict/models-page/partial-upload）
npm run test:e2e -w @qa/webui -- ... playwright.p4.config.ts    4 passed（双宿主）
node tests/frontend/e2e/p4-widget-serve.mjs（真实 Windows PATH）→ "P4 widget protocol E2E ready"
```

### 9.6 仍未处理 / 明确不在本次范围

- 真实模型质量、真实屏幕阅读器与真机见证仍是用户/P4 Gate 责任，代码修复不改变这些结论（报告 §8 边界仍然成立）。
- 示例站点的 `getCredential` 票据演示未加（需要先确定宿主侧票据端点形态）。
- 后端自动发布是本次修复期间的外部变化，其语义正确性属 A 组；前端只保证如实呈现。
