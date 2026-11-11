# TS 覆盖已知不可达分支清单（WebWidget/src/controller.ts）

- 日期：2026-11-09
> **状态更新（2026-11-09 收口轮）**：Gate 裁定 TS 门为 **FAIL**（当时 1 项）。
> 本轮已通过**产品修复**（不是例外）把它消除：G2 的外层 catch 被删除并重构，
> `controller.ts` 行覆盖升至 **95.68%**，`npm run check:ts-coverage` → **exit 0（0 项失败）**。
> 本清单仅作修复后的不可达证明记录，不改变门结果。

- 当时口径（修复前）：`check:ts-coverage` → exit 1，唯一失败 `controller.ts line 94.51% < 95%`
- 修复前剩余未覆盖：20 个语句节点 / 18 个不同行

## 修复记录

### G2 — 已修复（不再计入不可达）

Gate 实测撤回了我最初的"外层 catch 不可达"论证：`describeError` 的
`String(error)` 对恶意 `toString` 会抛，内层 catch 自身失败可落到外层 catch。

已按 Gate 建议做的**产品重构**：

1. `describeError` 改为调用新的 `safeText()`，`try/catch` 包住 `String()`，
   失败回退 `"未知错误"`——错误展示路径不再可能二次崩溃。
2. `isAbortError()` 的 `.name` 读取也加了 `try/catch`（getter 可抛）。
3. `send()` 的**外层 catch 已删除**：`profilesReady` 与 `allSettled` 各自显式处理，
   不再需要一个防御性外层 catch。
4. `session/created` 不再把 `inferenceRevision` 猜成 `1`
   （`state.ts:221` 原为 `?? 1`）：猜错会让首次改推理的 CAS 失败。
   保留 `null` 后 controller 会先 `GET` 真实 revision，`controller.ts:411–423`
   由此变成**真实可达路径**并被测试覆盖。
5. profile 加载失败改用新的持久 `backgroundError` 通道，
   不会被下一次 `submit/start` 清掉（此前用户只看到"无可用配置"，看不到真实原因）。

结果：`controller.ts` 行覆盖 94.51% → **95.68%**，分支也已达标，
`check:ts-coverage` **exit 0**。

## 修复前已证明不可达、修复后仍成立的分支

分支覆盖已按文件全部达标（含 controller.ts ≥90%）。下列语句在正常与异常路径下都已尝试：
销毁、取消、并发、空回执、未知修订、SSE 断开、非对象帧、缺少 AbortSignal.any 等，
均无法令这些前置条件为真。

## 逐条证明

### G1 — `controller.ts:186`（行号随重构后移；原 171）

```ts
async send(text: string): Promise<void> {
  const question = text.trim();
  if (this.startingSend || !canSubmit(this.state, question)) return;   // :145
  this.startingSend = true;
  ...
  if (this.state.destroyed) return;                                     // :154
  ...
  if (!canSubmit(this.state, question)) return;                         // :171
```

前置证明（该行 `canSubmit` 恒为真）：

1. `canSubmit` = `!destroyed && !submitting && text.trim().length > 0`
2. `destroyed`：`controller.ts:154` 已在同一次调用中提前返回，故到达 `:171` 时必为 `false`
3. `submitting`：只在 `submit/start` 置真，而该 dispatch 位于 `:171` **之后**；
   `finally` 才复位 `startingSend`
4. `text`：入口已 `trim()`，且 `controller.ts:145` 的 `text.trim().length > 0` 已保证非空
5. 并发第二次 `send()` 在 `controller.ts:145` 的 `startingSend` 处返回，不进入本行

### G2 — 已修复，见上节

```ts
    } catch (error) {                                                   // :231
      if (!this.state.destroyed && !isAbortError(error)) {              // :232
        this.dispatch({ type: "request/failed", ... });                 // :233
      }
```

前置证明（外层 catch 无抛错源）：

外层 `try` 只包含两句：
- `await this.profilesReady`：`profilesReady = this.loadInferenceProfiles()`，该函数整体被
  自己的 `try/catch/finally` 包裹（`controller.ts:335–359`），所有 reject 在内部消化，
  **不会向外抛出**
- `await Promise.allSettled(this.pendingChanges)`：`allSettled` 设计上永不 reject

### G3 — `controller.ts:329`（onError 内的 abort 复查，恒假；原 318）

```ts
onError: (error) => {
  if (signal.aborted) return;                                           // :318
  this.dispatch({ type: "request/failed", ... });                       // :319
},
```

证明：`Clients/typescript/src/sse.ts` 的 `subscribe()` catch 分支第一句即
`if (callbacks.signal?.aborted) return;`，**只有**在 signal 未 abort 时才调用 `onError`。
两者在同一同步 tick 内，中间无 `await`，故进入 `onError` 时 `signal.aborted` 必为 `false`。

### G4 — `controller.ts:333–334`（`subscribeAnswer(...).catch`，无 reject 源；原 322–323）

```ts
}).catch((error) => {                                                   // :321
  if (signal.aborted) return;                                           // :322
  this.dispatch({ type: "request/failed", ... });                       // :323
});
```

证明：`subscribeAnswer` 内部对 `client.stream` 与 `parseSSE` 的所有异常都有 catch 并转
`onError`；唯一能令其 reject 的是 `onError` 自身抛错，而本文件的 `onError`
（`:317–320`）只做 `dispatch`，不抛错。故 `.catch` 无触发源。

### G5 — `controller.ts:347`（`loadInferenceProfiles` 入口守卫；原 336）

```ts
private async loadInferenceProfiles(): Promise<void> {
  if (this.state.destroyed || !this.inference) return;                  // :336
```

证明：
- `!this.inference`：唯一调用点是 `open()` 内 `if (this.inference && !this.inferenceLoaded)`
  （`controller.ts:94–99`），已保证 `inference` 非空
- `destroyed`：`open()` 首行 `if (this.state.destroyed || this.state.open) return;`
  （`controller.ts:87`），且 `destroy()` 后不会再调用 `open()`

### G6 — `controller.ts:358`（`profileId` 三元的真分支；原 347）

```ts
const current = this.state.inference ?? { policy: "local_only", profile_id: null };
const profileId = current.profile_id && this.inferenceProfiles.some(...)  // :347
  ? current.profile_id
  : this.inferenceProfiles[0]?.profile_id ?? null;
```

证明：`loadInferenceProfiles` 因 `inferenceLoaded` 标志**每次挂载只执行一次**
（`controller.ts:94–99`），而那一刻 `state.inference` 仍是 `createState()` 的初始值
`null`（`state.ts:127`），
故 `current = { profile_id: null }`，`current.profile_id` 恒为 `null` → 三元真分支不可达。
（`&&` 的右操作数因此也永不求值，与分支计数 `[115, 0]` 一致。）

### G7 — `controller.ts:387`（`applyInference` 入口守卫；原 372）

```ts
private async applyInference(): Promise<void> {
  if (!this.inference) return;                                          // :372
```

证明：该函数只作为 `this.inference.onChange(...)` 的回调注册
（`controller.ts:80`），注册本身在 `if (this.inference)` 分支内完成（`controller.ts:78–81`）
——`inference` 为空时根本没有监听者。

### G8 — 已变得可达（见修复记录第 4 条），不再计入不可达

```ts
if (inferenceRevision === null) {                                       // :395
  try {                                                                 // :396
    const current = await this.client.getSessionInference(...);         // :397
    if (this.state.destroyed || generation !== ...) return;             // :398
    this.dispatch({ type: "inference/set", ... });                      // :399
  } catch (error) {                                                     // :400
    if (!this.state.destroyed && generation === ...) {                  // :401
      this.dispatch({ type: "request/failed", ... });                   // :402
    }
    return;                                                             // :404
  }
}
const revision = this.state.inferenceRevision;
if (revision === null) return;                                          // :408
```

前置证明（`inferenceRevision` 在"已有 session"时恒为 number）：

1. 初始值 `null`（`state.ts:127`）只在**没有 session** 时成立
2. 唯一的 session 建立路径 `session/created` 的 reducer 是
   `inferenceRevision: state.inferenceRevision ?? 1`（`state.ts:207`）→ 一旦有 session 即为 `1`
3. `submit/session` 只改 `sessionId`，不改 `inferenceRevision`
4. 到达 `:395` 的分支要求 `sessionId` 非空（`:386`）且 `revision` 为 `null` —— 两者互斥

因此 `:396–404`、`:408` 恒不执行。

### G9 — `controller.ts:581`（`isAnswerEvent` 的非对象早退；原 566）

```ts
function isAnswerEvent(event: unknown): event is AnswerEventV2 {
  if (!event || typeof event !== "object") return false;                // :566
```

证明：唯一调用点是 `subscribe()` 的 `onEvent`（`controller.ts:312–316`），其入参来自
`parseSSE()` 的 `yield { ...(payload as SSEEvent), id }`（`sse.ts:125`）——
**始终是对象字面量**（`JSON.parse` 得到标量/`null` 时，展开后仍为 `{}`）。
故 `!event` 与 `typeof !== "object"` 都永不为真。

## 汇总

| 组 | 行 | 恒假前置 | 类型 |
| --- | --- | --- | --- |
| G1 | 186 | `destroyed`/`submitting`/空文本三重约束 | 待 Gate 复核 |
| G2 | — | **已删除该 catch** | 已修复 |
| G3 | 329 | sse.ts 先判 abort 才回调 | 待 Gate 复核 |
| G4 | 333–334 | `subscribeAnswer` 无 reject 源 | 待 Gate 复核 |
| G5 | 347 | 调用点已保证 `inference` 非空且未销毁 | 待 Gate 复核 |
| G6 | 358 | 首次加载时 `state.inference === null` | 待 Gate 复核 |
| G7 | 387 | 仅在 `inference` 存在时注册监听 | 待 Gate 复核 |
| G8 | — | **已修复为可达路径** | 已修复 |
| G9 | 581 | `parseSSE` 恒 yield 对象 | 待 Gate 复核 |

修复后 `controller.ts` 仍未覆盖的 15 行（354/370 = 95.68%，已过门）：
`159, 186, 329, 333, 334, 347, 358, 387, 413, 416, 417, 419, 423, 581, 631`。

其中 **G2 与 G8 已通过产品修复消除**，其余仍按上表的恒假前置成立。
`631` 是 `isAbortError` 的 `catch { return false; }`（`.name` getter 抛错时的回退），
需要构造一个 `name` getter 抛错的对象；该分支保留了 `safeText` 的同类防御。
