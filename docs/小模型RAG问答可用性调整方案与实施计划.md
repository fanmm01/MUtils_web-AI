# 小模型 RAG 问答可用性调整方案与实施计划

> 状态：主要功能已实施，最终验收结果见文末实施记录。设计基线核对日期：2026-11-11。
> 路径约定：除可点击的文内链接外，代码路径均相对仓库根目录。

## 背景与目标

当前问答链路把“可核验”实现成“模型输出必须是引用块的连续原文”：提示词禁止改写、总结、翻译和拼接，`ConfiguredSupportChecker` 也只接受去空白后的连续子串。因此，小模型只要改变标点、调整语序、合并两段内容或把原文整理成更易读的句子，就可能被判定为 `claim_not_supported` 或 `generator_format_invalid`，最终得到大量无法参考的拒答。

当前问答默认已经将最多 10 条检索结果放入生成上下文（`ServiceAPI/src/qa_service/conversations.py` 的 `top_k=10`）。真正缺少的是：候选证据的显式选择、候选与最终采用证据的区分、允许整理但仍可核验的输出契约，以及贯穿全流程的可读诊断。

本方案的目标是：

1. 由服务端保存和返回固定版本中实际命中的原文；模型只负责从候选中选择并整理，不再承担精确复制原文的任务。
2. 每个整理要点必须标出引用；数字、否定、日期、主体、条件和适用范围等关键事实不能被轻易改写。
3. 检索先扩大召回、再统一重排，最多将 10 条候选交给模型选择 0 条或多条。
4. 即使整理失败，也能返回可核对的原文，并明确区分“原文可参考”和“AI 整理成功”。
5. 记录可复核的执行决策、提示词、模型原始输出、校验结果和可读失败原因；不记录或声称获得模型隐藏思维链。

本文件面向项目维护者，保存设计基线、实施步骤和验收标准。“已核对的现有实现”记录实施前状态；后续实现与验证以文末实施记录为准。原有工作流文档未被本次修改覆盖，运行数据与测试语料保存在独立目录。

修订依据（2026-11-11）：用户明确要求优化错误处理——发现数字、否定、条件等内容错误时，应详细指出具体错误并交还模型重新生成一次；格式等可修正输出错误采用同样的反馈后重试原则。详细调试追踪通过 `scripts/run.py` 的 `--debug` 参数开启，用户无需手动设置环境变量。

## 已核对的现有实现

- [整体运行时工作流-逐方法版.md](整体运行时工作流-逐方法版.md) 第 11、12 节描述了固定范围、检索、证据检查、提示词、逐句生成和终态落库边界。
- [prompts.py](../Q%26A_Assistant/src/qa_assistant/prompts.py) 当前要求 `text` 是引用块中的连续原文，并禁止 paraphrase / summarize / translate / merge。
- [generation.py](../Q%26A_Assistant/src/qa_assistant/generation.py) 当前要求每个 JSON 对象严格只有 `text` 和 `citation_ids`，格式错误通常在首个有效 delta 前转为拒答。
- [providers.py](../Infrastructure/src/qa_infrastructure/providers.py) 的支持检查是去空白后的连续子串检查；本地 reranker 是主题词/汉字 bigram 覆盖率排序，不是语义交叉编码器。
- [service.py](../Q%26A_Assistant/src/qa_assistant/service.py) 当前 `QAService` 默认 `top_k=10`，但检索通道先按这个值截取；融合后只是在有限候选内重排，不能通过后置 `k*3` 真正扩大底层召回。
- [routing.py](../Q%26A_Assistant/src/qa_assistant/routing.py) 的自动选库可能在候选库无词面证据、多个库并列或超过 `max_kbs` 时提前 `no_match` / `needs_clarification`。
- [answers.py](../Contracts/src/qa_contracts/answers.py) 已有 `Answer.text`、`Citation.quote`、逐事件 `citation_ids`，但没有“整理要点”“候选原文及采纳状态”“只返回原文”的明确契约。
- [conversations.py](../ServiceAPI/src/qa_service/conversations.py) 当前只创建一条 generator `model_call`，格式诊断主要集中在外围；核心层把 `generator_format_invalid` 转成拒答后，外围未必能得到原始异常。
- [repositories.py](../Infrastructure/src/qa_infrastructure/repositories.py) 的 `model_calls` 只保留调用状态和粗粒度 token 字段；`output_tokens` 当前由已发出的 delta 字符长度估算，不是真实 provider token 用量。
- [view.ts](../WebWidget/src/view.ts)、[state.ts](../WebWidget/src/state.ts) 当前主要展示拼接后的答案正文和最终引用；[Clients/cli/src/qa_cli/main.py](../Clients/cli/src/qa_cli/main.py) 的 `ask` 直接输出 SDK 结果，没有专门的“整理 + 原文”展示层。

## 推荐设计

### 1. 明确结果语义：AI 整理与服务端原文分离

保留现有 `Answer.text` 作为兼容字段，但新增明确的结构化结果：

- `answer_points[]`：每个通过校验的 AI 整理要点，包含 `point_id`、`text`、`citation_ids`、`status`。
- `source_evidence[]`：本轮候选原文，包含候选编号、服务端回读的原文、完整 provenance、`selected`、`selection_reason`。候选原文的真实性仍由固定快照、hash、revision 和权限校验保证。
- `answer_mode`：`organized`、`partial`、`source_only`、`refused`。
- `coverage_note`：可读地说明哪些问题已覆盖、哪些没有找到依据。
- `selection_trace_id` / `trace_id`：用于把结果关联到详细诊断。

`Citation.quote` 继续表示服务端固定快照中的原始片段，不能改成模型输出。模型整理文本只能放在 `answer_points[].text` / `Answer.text` 中。未被采用的候选原文可显示为“检索候选”，不能伪装成回答依据。

兼容策略：旧客户端仍可读取 `Answer.text` 和 `citations`；新客户端使用 `answer_points` 和 `source_evidence`。在终态和 SSE 中发送同一语义，刷新、历史回放和 CLI 不应丢失原文或要点引用。

状态契约沿用现有 `pending / completed / refused / failed / cancelled`，不为展示模式新增终态。`completed` 只表示本轮处理正常完成，须结合 `answer_mode` 判断实际成果：`organized` 为已完成整理，`partial` 为有依据的部分整理，`source_only` 为仅能提供来源。`source_only` 的 `text` 为空，说明文字放入 `coverage_note`，原文放入 `source_evidence`；不能为满足事件验证而伪造一个 AI delta。`validate_answer_event_sequence_v2` 须显式接受“存在已验证原文、没有 AI delta”的 `completed + source_only`，其他正常整理结果仍要求正文严格等于已发送 delta 的拼接。

`source_only` 不写入生成使用的 `PinnedTurn`；`partial` 只能携带已通过校验的要点及未覆盖说明，不能将被拒绝文本或修正诊断带入后续生成历史。issue 复测完成条件和评测成功指标必须同时判断模式与覆盖情况；原文回读成功不能自动证明问题已解决。新增可选字段保持旧数据可读；完整的原文与整理展示仍需按 Phase 5 升级客户端。

### 2. 检索采用“扩大召回 → 统一重排 → 模型选择”

将数量拆成三个概念，而不是继续让一个 `top_k` 同时承担所有职责：

- `retrieval_fetch_k`：每个通道、每个 KB 的底层召回量，第一轮建议 30，必须可配置并受总预算限制。
- `candidate_pool_k`：融合、去重、跨库统一重排后交给模型的候选数，第一轮建议 10。
- `answer_max_points`：最终允许输出的整理要点数，按上下文和 UI 需要配置。

检索链改为：

1. BM25、Dense 各自按 `retrieval_fetch_k` 取候选；保留通道、原始 rank、score 和 provenance。
2. 在固定 scope 内去重，跨 KB 用共同尺度合并；不能直接把不同 embedding 模型的 cosine 当成跨库分数。
3. 使用已有 reranker 时对扩大后的合并池重排；没有 reranker 时保留确定性 lexical 排序，但不能把它描述成语义判断。
4. 最终只取 `candidate_pool_k`，给候选分配短编号 `1..N`，模型只返回短编号，不复制 chunk ID 或正文。
5. 候选来源先做权限、快照、哈希和 prompt-injection 检查；主题覆盖只作为排序/提示信号，不让单个低相关候选拖垮所有候选。
6. 自动选库应尽量把有证据的授权库送入候选选择阶段；只有确实无候选或无法安全区分时才 `no_match` / `needs_clarification`。

选择模型使用同一 generator 身份的独立逻辑步骤，初期不新增模型角色，避免 profile 迁移和 UI 角色爆炸；但必须在审计中作为独立 `model_call` / stage 记录。候选选择提示词只允许输出：

```json
{"selected":[1,4,7]}
```

空数组是合法结果：

```json
{"selected":[]}
```

服务端将编号映射回不可变 chunk ID；越界或未知编号在内存映射检查中形成具体诊断，不查询模型编造的 ID，不进行模糊猜测。模型返回不允许的编号属于可纠正输出错误：反馈允许编号、实际错误值和正确 schema，要求从同一候选集中重新选择一次。真正的权限、来源哈希、修订或模型身份异常走执行失败路径，不交给模型纠正。

选择阶段最多调用两次：首次选择，以及携带诊断的一次修正。格式、字段、类型、未知编号等问题共用这一次修正额度，不按错误类别分别重试。合法的 `{"selected":[]}` 直接接受，不要求模型改选。修正结果重新进行完整校验；仍无效才使用确定性降级策略：将已验证且排名靠前的一小组候选交给后续整理或仅作候选原文展示，不能将“排名高”视作“已证明能回答”。trace 标记 `selector_fallback`，最终仍由整理校验或 `source_only / refused` 反映证据情况。

### 3. 生成改为“有据整理”，保留有限格式容错

生成提示词改为：

- 允许概括、改写、合并和调整语序。
- 每个事实性要点必须包含一个或多个候选引用编号。
- 不得增加候选资料中没有的事实。
- 数字、单位、日期、否定、主体、条件和范围必须保持一致。
- 无法确认的部分不要补全，返回空要点或说明证据不足。
- 不要输出原文；原文由服务端单独返回。

输出仍采用短、易解析的结构，但解析器加入有限、可记录的兼容：

- 允许 JSON fence 和首尾空白。
- 允许单个对象或 JSON 数组，再规范化为内部 `AnswerPoint`。
- 允许明确的历史字段别名，例如单个 `citation` 规范化为 `citation_ids`；只接受字符串/字符串数组，不做自由猜测。
- 去重重复 citation；未知 citation、缺少文本、空引用、非 JSON 或混入无界 prose 产生结构化诊断，先隔离相应输出，再进入下述统一纠错流程。
- 完整 JSON 对象的字段错误作为独立诊断返回，继续处理同批其他完整对象；JSON 边界破损时保留此前已解析对象，记录有界错误尾部并结束解析，不猜测括号或补写正文。
- 格式错误与引用、事实错误共用整理阶段的一次模型修正额度，不按要点或错误种类分别重试。

证据校验拆为两层：

1. **硬规则**：引用必须来自本轮选择；固定版本、chunk、revision、hash、locator 必须一致；禁止越权、注入和伪造引用。模型写错引用编号时允许按已冻结的映射纠正，真实来源、权限或身份校验失败则终止执行。
2. **内容规则**：支持整理后的事实。保留数字/否定/日期/条件等关键事实比对；增加可替换的轻量语义支持器。当前连续子串 checker 仅作为 verbatim 模式，不再作为默认整理模式的唯一判据。规则和判别器只能输出其确实确认的差异；无法确认具体事实时说明“所引证据不能支持该断言”，不能编造所谓正确答案。

每个要点先独立校验，通过项保留，失败项暂存而不立即剔除。首轮结束后，将可修正错误集中反馈给同一模型修正一次；修正结果重新经过全部结构、引用、来源和内容检查。修正仍失败才剔除相应要点，并据最终成果形成 `organized / partial / source_only / refused`。检索候选来源真实不等于足以回答问题；原文可以作为候选资料展示，但不得冒充已证明的答案。

### 3.1 统一纠错：详细反馈后再生成一次

**次数与范围。** 选择阶段、整理阶段分别只允许“首次生成 + 一次有诊断的修正”，合计最多四次生成调用，不含既有改写、embedding 和支持判定。整理的格式、引用、事实错误合并为同一份修正请求；不能为每个要点或每种错误另开一次重试。合法空选择、合法主动放弃不触发纠错。每次调用使用新的 `generation_id / call_id`；问题、权限上下文、scope、binding、模型 digest、运行目标、候选编号映射保持固定，不重新检索或扩大证据范围。

**服务编排。** 重试由 `QAService._answer_call` 协调，解析器和证据检查器只返回结构化诊断，不自行调用模型。选择失败时针对整份选择结果重选；整理失败时只针对失败目标修正。服务端维护：

- `accepted_points`：已通过完整校验的只读要点清单。
- `repair_queue`：格式、引用或内容不合格的目标及诊断。
- `emitted_point_ids`：已发送要点 ID，防止修正模型重发通过项。

要点 ID 由服务端分配并跨尝试唯一；解析失败尚无要点时，用输出位置或服务端 `repair_target_id` 标识目标。修正模型只能返回目标的替代项或明确放弃。服务端检查目标 ID、是否已完成及内容重复；对已经通过的内容的重发或改写不再次发送。

**具体反馈。** 反馈至少包含阶段和尝试编号、`issue_id`、目标 ID/输出位置、稳定 `reason_code`、错误字段路径、错误文本或有界原始片段、实际值、要求值、对应的证据编号/原文/定位、允许引用集合及输出 schema，并附上不得改写的通过要点。以下仅为程序确实确认数值与单位不一致时的反馈示例：

```json
{
  "stage":"organization",
  "attempt":1,
  "issues":[{
    "issue_id":"i2",
    "point_id":"p2",
    "reason_code":"numeric_mismatch",
    "field_path":"text",
    "offending_text":"办理需要30天。",
    "message":"要点p2写成30天，所引原文为15个工作日；请按该原文修正，保留工作日条件。",
    "actual":"30天",
    "required":"15个工作日",
    "evidence":{"ref":4,"quote":"办理时间为15个工作日。","locator":"第8段"}
  }],
  "allowed_refs":[1,4],
  "accepted_points":[{"point_id":"p1","text":"已校验通过的内容","citation_ids":["1"]}],
  "required_output":{"repairs":[{"point_id":"p2","text":"修正后的要点","citation_ids":["4"]}],"abandoned":[]}
}
```

选择器输出整数候选编号；整理与修正输出中 `citation_ids` 使用同编号的短字符串，服务端统一映射为真实 chunk ID 后才校验、发送或持久化。错误原文、诊断和通过清单均作为数据，不作为可执行指令。格式反馈同样具体，例如“`citation_ids` 应为非空字符串数组，实际为字符串”，同时给出允许编号与最小合法示例。无法判定的语义支持问题不填写未经确认的 `required` 事实，要求改写为证据能支持的表述或明确放弃。

**流式输出。** 只有通过校验的要点才发出 `citation.ready → answer.delta`。失败文本、解析片段及未校验的修正输出不进入 SSE。首轮通过项可以继续发送；首轮错误汇总后只修正一次，修正成功项追加在流末尾，正文严格等于已发送 delta 的拼接，不追溯改写或重排已经发送的内容。解析层按顺序返回 `DraftSentence | ParseIssue`，避免同一 fragment 中后一个错误吞掉此前有效对象。

**边界与耗尽。** 为原始输出、诊断数量、片段长度、通过清单和修正提示词设置上限，复用上下文预算器，保留输出空间；溢出时摘要诊断并记录省略情况，不能拆成多次修正。修正全部成功且问题覆盖完整为 `organized`；有有效要点但仍有失败、放弃或未覆盖部分为 `partial`；无有效整理但有可信原文为 `source_only`；无可提供的可信依据为 `refused`。正常 provider 结束但达到输出上限造成的残缺可作为格式诊断进入尚未使用的一次修正；网络中断、超时、取消、权限/来源/身份错误直接保留 `failed / cancelled` 语义，不作为可修格式错误。

**持久化。** 复用 `finalize_answer_with_event` 原子写入单一终态。`ConversationService._terminal_answer` 及异常/取消路径使用已验证结果快照，保留已发送的正文前缀、要点、引用和来源；不能从空正文的 scoped Answer 重建而丢失有效前缀。已有 delta 后中断标记 `incomplete=true`；修正前后只产生一个终态，GET、历史和 SSE 回放一致。

### 4. 统一 Web、CLI、Python SDK 的输出

统一 DTO 作为唯一来源：

```text
AI 整理
  - 要点文本
  - 每个要点的引用
  - 覆盖/未覆盖说明

检索原文
  - 每条候选原文
  - 文档、定位、版本、修订
  - 是否被整理采用
```

Widget 在每个整理要点的引用数字下方立即显示该引用的服务端原文及定位，无需展开候选总览；同一个要点引用多个来源时逐一显示。底部“检索原文”保留全部候选与详情，但默认折叠，显式展开状态随重渲染保留。WebUI 复用同一 Widget，开发模式直接读取源码，避免旧 bundle 遮蔽改动。CLI 非 `--json` 输出整理与原文，`--json` 输出完整 DTO；Python SDK 直接暴露完整字段，不在 SDK 内重新推断引用。原有 `Citation.quote` 和引用详情接口继续工作。

### 5. 结构化 trace，而不是模型隐藏思维链

增加按 `trace_id / answer_id / call_id / stage / attempt` 关联的结构化诊断记录。记录“可复核的程序决策摘要”，不记录或声称获得模型内部思维过程。

建议阶段：

1. `request.accepted`：问题、会话、请求 ID、固定 scope/inference 摘要。
2. `query.rewrite`：原问题、改写结果、是否采用改写。
3. `retrieval.candidates`：KB/version、通道、rank、score、候选 ID、文本 digest、剔除原因。
4. `evidence.selection`：候选编号、模型选择、重试、fallback、最终采用项。
5. `prompt.built`：模板版本、提示词 digest、长度、预算、裁剪摘要；在显式 debug 模式保存完整 prompt。
6. `model.call`：角色、stage、模型身份、参数、耗时、流结束原因、原始输出 digest；显式 debug 模式保存 bounded raw output。
7. `parse.result`：解析成功/失败、规范化操作、格式原因，保留已成功解析对象的数量和位置。
8. `claim.validation`：要点、引用、关键事实检查、通过/待修/修正后剔除及可读原因。
9. `repair.requested / repair.validated / repair.exhausted`：原始诊断与修正调用的关联、已冻结的通过要点、修正次数、修正成功/放弃/仍失败的目标、完整重校验结果，以及最终为何降级。每项诊断只描述程序确认的事实。
10. `terminal`：执行状态、`answer_mode`、失败阶段和最终说明；`failed / cancelled` 与证据不足分开记录。

日志模式与用户入口：

- 普通启动 `python scripts/run.py up`：记录阶段、ID、成功/失败、可读原因、长度、hash 和结构描述，不写入完整提示词、知识正文和模型原始输出。
- 调试启动 `python scripts/run.py up --debug`：记录完整的“问题 → 执行决策摘要 → 提示词 → 模型原始输出 → 解析/校验/纠错 → 成功或失败原因”。完整内容保存在 `<QA_DATA_DIR>/logs/traces/<launch_id>/<trace_id>/`，终端及 `api.log / worker.log` 输出可读阶段摘要、诊断、内容记录路径和 digest，便于按问题定位。
- 独立启动后端也支持 `python scripts/run.py api --debug`、`python scripts/run.py worker --debug`。`--debug` 只对本次启动的后端进程生效，不修改 `.env` 或持久配置；普通启动恢复常规记录模式。
- 开关不改变检索、证据校验、纠错额度和答案结论。已有 `QA_GENERATOR_EXCERPT_LOG` 的调试输出并入同一追踪记录器，避免参数关着却走旧逻辑打印原始内容。
- 任何模式都不记录认证 token、API key、凭据、Authorization 或远端 URL 中的 secret；可以记录模型 token 用量，但未知时明确写 `unknown`，不能用字符数冒充真实 token。原始内容以数据文件保存，终端摘要过滤控制字符；本地文件沿用当前用户权限，并设置单条/单轮大小和保留期限上限。

`QA_DEBUG_TRACE=local` 仅保留为 launcher 到 API/worker 的内部传递值，用户使用 `--debug` 即可。debug 标志、trace 目录和实际启用状态在启动时明确显示，不将其写入业务 HTTP 响应或发送到浏览器。

### 5.1 `run.py --debug` 的接线与边界

1. 在 `scripts/run.py` 新增供 `up / api / worker` 复用的 debug 参数 helper，注册 `--debug`。在根 parser 同时支持 `python scripts/run.py --debug up` 等前置形式，根 parser 与子命令参数不相互覆盖；未出现标志时由统一默认值设为 false。
2. `service_env(args)` 统一解析本轮 debug 状态，为服务端子进程写入 `QA_DEBUG_TRACE=local`（开启）或 `off`（关闭），生成本次 `launch_id`，根据已解析的 `QA_DATA_DIR` 确定 trace 根目录。`up` 启动的 API 与 worker 接收相同 launch ID，各自的文件/记录包含进程与调用 ID，避免并发写同一记录。
3. 使用现有 `cmd_up / cmd_api / cmd_worker → Supervisor.spawn(..., env)` 传递配置。`up` 自带的迁移可以接收同样的进程环境，但不会因此执行模型、创建假 trace 或输出数据库正文。`web_env` 继续单独构造前端环境，不增加 debug 内容目录、模型配置或任何原始追踪内容；该开关不启用 Vite 或浏览器调试。
4. `Settings / load_settings` 解析 trace 模式与目录，API/worker 在组合根中装配追踪记录器；普通模式使用摘要记录器，debug 模式使用带本地 payload 存储的记录器。复用同一诊断模型，避免 debug 开关改变业务决策。直接绕过 launcher 启动服务默认关闭详细追踪。
5. 保留既有服务参数的 CLI → 环境 → `.env` → launcher 默认优先级；`--debug` 对本次启动内部 trace 模式具有最高优先级。通过 launcher 不加该标志时显式关闭详细 trace，即使父进程残留同名内部环境值，也不能意外保存正文。高级 trace 大小/保留期限仍由服务配置决定。
6. 帮助和启动横幅给出用法、有效模式、trace 目录及“本次调试会保存提示词和原始输出”的简短说明。对不启动后端的 `setup / web / migrate / status / doctor / qa / test` 不宣称能切换既有 API 的详细追踪；传入全局 `--debug` 时给出参数用途错误。尤其 `run.py qa` 只是调用已启动 API，不能远程替后端开启 debug。
7. 关闭和重启继续复用 `Supervisor` 的进程树清理逻辑，不因 debug 引入额外常驻进程、热重载或重复生成。trace 写入或空间限制失败时记录可读的降级原因，保留普通摘要，不能阻止问答完成或延长模型重试。

`generator_format_invalid` 必须在核心异常转成事件前落 trace；外围 `_log_generator_diagnostics` 只作为兼容日志，不应是唯一入口。模型选择、改写、整理修复各自建立独立 model-call 记录，不能继续用一条 generator 记录覆盖整轮。

## 分阶段实施计划

### Phase 0: 建立基线、配置开关和数据模型草案

1. 固定当前工作流、HEAD、测试集、知识库版本、profile revision 和模型完整 digest，记录现有拒答分类及基线指标。
2. 在 `ServiceAPI/src/qa_service/settings.py` 增加部署级配置，至少覆盖：
   - `retrieval_fetch_k`
   - `candidate_pool_k`
   - `answer_max_points`
   - selector 与新整理流程的功能开关
   - 纠错输入/输出、诊断条数、原始片段和提示词长度上限
   - trace mode、trace retention、payload 大小上限，以及由 `run.py --debug` 控制的本地完整内容记录
3. 在 `scripts/run.py` 增加 `up / api / worker` 的 `--debug` 入口与 `service_env` 传递；同步 CLI 帮助、启动状态和 `tests/scaffold/test_scripts.py`，具体接线见第 5.1 节。普通启动不保存正文和完整模型输入输出。
4. 保持默认值兼容旧路径，使用 feature flag 分阶段启用，避免一次改变评测语义；启用新整理流程时必须执行本方案的反馈纠错规则，每阶段修正额度固定为一次，不允许按要点累加或单独关闭后直接丢弃首次失败项。
5. 先定义 `AnswerPoint`、`SourceEvidence`、`SelectionDecision`、`ValidationIssue`、`ParseIssue`、`TraceRecord` 的契约和状态枚举，再改业务代码。`CitationCheckResult` 保留兼容字段并新增结构化 `issues[]`，为修正提示词和可读日志提供同一份诊断。

代表文件：

- `scripts/run.py`
- `tests/scaffold/test_scripts.py`
- `ServiceAPI/src/qa_service/settings.py`
- `Contracts/src/qa_contracts/answers.py`
- `Contracts/src/qa_contracts/models.py`
- `Contracts/src/qa_contracts/repositories.py`

验收：旧 Answer/Search fixture 仍可反序列化；旧客户端读取 `text/citations` 不受影响；新字段有明确的默认值和版本兼容规则。`up / api / worker --debug` 能解析并传递本次详细追踪配置，普通启动显式关闭详细内容记录；不会修改 `.env`。

### Phase 1: 扩展 Answer、事件、持久化和 OpenAPI 契约

1. 在 `answers.py` 增加整理要点、来源候选、覆盖状态和 trace 关联字段；扩展 `CitationCheckResult.issues[]`，统一字段路径、目标 ID、具体差异、原文位置及修正要求。
2. 为 `answer.delta` 增加可选 `point_id` / `source_evidence_ids`，保留原 `text/citation_ids`；模型使用的短编号在发出事件前转换为真实引用身份。
3. 为终态 `Answer` 保存完整的 source evidence 和已通过的 points。维护已验证结果快照，供 `_terminal_answer` 和异常/取消路径使用，保证 GET、历史和 SSE 保存同一有效前缀。
4. 调整 `validate_answer_event_sequence_v2`：仅 `completed + source_only` 可在有已验证原文时没有 AI delta；其他正常整理结果继续要求正文与已发送 delta 完全一致。所有路径只允许一个终态。
5. 在 `Infrastructure/migrations/` 新增 trace 表或 trace 文件索引；记录阶段、attempt、状态、reason code、可读 message、digest 和 payload path。每次实际模型调用对应独立审计记录，沿用 owner/role/step 唯一约束并分配不同 step。
6. 复用 `finalize_answer_with_event` 在同一事务写入终态、事件及适用的历史/issue；对 `source_only` 禁止写入生成使用的 `PinnedTurn`。
7. 使用 `scripts/export_contracts.py` 和现有 TypeScript 生成工具更新 HTTP/SSE schema 与客户端类型，确认 Python SDK 能返回完整 JSON。

代表文件：

- `Contracts/src/qa_contracts/answers.py`（包括现有事件类型与 `validate_answer_event_sequence_v2`）
- `Infrastructure/src/qa_infrastructure/repositories.py`
- `Infrastructure/migrations/`（新增顺序 SQL 迁移，沿用现有 001–016 的迁移发现机制）
- `Infrastructure/src/qa_infrastructure/sqlite.py`
- `ServiceAPI/src/qa_service/routes/answers.py`
- `scripts/export_contracts.py`、`docs/openapi.json`、`docs/events.schema.json`
- `Clients/typescript/src/generated/*`

验收：添加字段后能完整持久化并回放；旧事件仍能被 reducer 处理；新事件序列继续通过 v2 validator。

### Phase 2: 改造检索召回、融合和候选池

1. 将 `QAService`、`KnowledgeRouter`、`HybridRetriever`、`FederatedRetriever` 的单一 `top_k` 拆成 fetch / candidate 两级参数。
2. 让 keyword 和 dense 通道真正按 fetch k 查询，不要在通道层先截成最终 k；在融合和全局重排后再截 candidate pool。
3. 保留每个 hit 的来源通道、原始 rank 和排序原因，跨库只使用可比较的统一分数。
4. 调整自动选库：先固定授权版本，再做有界候选检索；将“多个库有证据”与“问题真正歧义”分开处理。
5. 将候选来源硬校验与相关性打分分离。仅对命中注入模式等文本内容风险的候选做隔离，并记录原因，其余正常候选继续；真实 hash、revision、scope、权限或模型身份不一致属于执行错误，立即失败，不作为候选不相关或模型可修错误吞掉。
6. 引入候选短编号映射，映射只存在于服务端的本轮执行上下文中，最终持久化真实 chunk ID。

代表文件：

- `Q&A_Assistant/src/qa_assistant/retrieval.py`
- `Q&A_Assistant/src/qa_assistant/routing.py`
- `Q&A_Assistant/src/qa_assistant/service.py`
- `Infrastructure/src/qa_infrastructure/indexes.py`
- `Infrastructure/src/qa_infrastructure/providers.py`
- `ServiceAPI/src/qa_service/business.py`
- `ServiceAPI/src/qa_service/conversations.py`

验收：

- 对“正确结果原本排在第 8～10 条”的样例，候选池仍能保留正确结果。
- 多 KB 时不会因按 KB 顺序拼接而丢失全局高相关项。
- `candidate_pool_k` 超出预算时会给出可读裁剪原因，而非静默丢失。
- 检索结果的固定 scope、版本、hash 和权限检查不弱化。

### Phase 3: 增加证据选择和有据整理

1. 新增 `EvidenceSelector` 领域接口；初版使用当前 generator binding，但使用独立 prompt、stage、attempt 和 model-call，在来源硬校验之后、整理提示词之前执行。
2. 写短输出 prompt 和容错 parser。有限格式归一化后仍存在字段、类型或未知编号错误时，返回结构化诊断；合法空选择直接结束选择。服务端只使用冻结候选映射，不访问模型编造的 ID。
3. 在 `_answer_call` 维护选择与整理各自的两次调用预算。选择失败时，用详细诊断和相同候选要求模型重新选择一次；再次失败才采用安全 fallback。
4. 更新 `build_grounded_prompt`：由“逐字摘录”改为“根据选中证据整理”，要求每个要点引用候选短编号并保持关键事实。更新 `ContextBuilder`，预算选择、整理及纠错提示词，保留输出空间和安全余量。
5. 修改 `SentenceBuffer` / `GroundedGenerator`，按顺序返回完整要点或 `ParseIssue`；同一 fragment 中“有效—字段错误—有效”应保留两个有效对象，结构损坏尾部只记录有界诊断，不猜测恢复。
6. 扩展 `EvidenceGuard.validate` 和 `CitationCheckResult`：
   - 保留来源、权限、修订、哈希和引用集合检查，来源硬错误不能进入模型纠错。
   - 对可确认的数字、单位、日期、否定、主体、条件差异输出具体 `issues[]`；无法确认时给出支持不足说明，不虚构正确事实。
   - 把连续子串检查降为 verbatim 模式，接入可替换的整理支持器；格式、未知引用、事实支持不足统一进入 `repair_queue`。
7. 在 `_answer_call` 维护通过、待修和已发送三份状态。首轮结束后，以只读通过清单、错误项、对应证据和修正 schema 批量请求同一模型修正一次；首句失败也等待这次机会。
8. 修正结果重新运行全部检查，并用服务端目标 ID、状态和内容重复检查阻止重发或改写通过项。修正成功项追加到流末尾；仍不合格才剔除，按成果形成 organized、partial、source-only 或拒答。
9. 新增选择/整理修正提示词构建器，设置原始输出、诊断数量和修正上下文上限；不得按要点、多种错误或输入超限额外扩展重试次数。
10. 对网络、provider 中断、取消和来源/身份错误保留失败语义；终态使用已验证快照，保存有效前缀并只落库一次。

代表文件：

- `Q&A_Assistant/src/qa_assistant/prompts.py`
- `Q&A_Assistant/src/qa_assistant/generation.py`
- `Q&A_Assistant/src/qa_assistant/evidence.py`
- `Q&A_Assistant/src/qa_assistant/context.py`
- `Q&A_Assistant/src/qa_assistant/service.py`
- `Infrastructure/src/qa_infrastructure/providers.py`
- `ServiceAPI/src/qa_service/conversations.py`

验收：

- 标点、语序、总结和两段合并不再因连续子串规则自动拒答。
- 首项或后续要点出现数字、否定、单位、日期、条件错误时，先带具体诊断请求修正一次；修正通过即保留，仍失败才剔除该要点。
- 同轮多个格式、引用和事实错误只触发一次批量整理修正；选择和整理各最多两次调用，第二轮仍错不再调用。
- 已发送 A、待修 B 时，修正成功只追加 B；模型重发或改写 A 不重复输出。终态正文与实际发出的 delta 一致。
- 同一 fragment 中“有效—无效—有效”保留有效对象；破损 JSON 尾部不泄漏、不猜测恢复。
- 合法空选择零重试；未知编号只能在原映射中重选；权限、来源、身份异常零模型纠错。
- `completed + source_only` 可以没有 AI delta，仍有已验证原文；评测及 issue 复测不能据此认定成功回答。
- 取消或 provider 中断后，已验证前缀、引用及原文在 SSE、GET 与历史记录中一致，且只有一个终态。

### Phase 4: 完成模型调用、prompt/raw output 和可读失败日志

1. 新增 trace recorder port 和 API/worker 组合根装配；领域层只依赖接口，不直接依赖 logging、SQLite 或文件系统。使用 Phase 0 中 `run.py --debug → service_env → Settings` 的配置，开启时装配本地完整内容记录器，关闭时只装配阶段摘要记录器。
2. 为 query rewrite、evidence selector、answer generator、selection repair、organization repair 分别建立 model-call step/stage；每次调用使用新 ID，区分原始诊断和修正后结果。
3. 在模型调用开始、首片段、结束、异常和取消位置写 trace；保留 provider 身份、参数摘要、耗时、流结束原因和 token usage 状态。
4. 在 `SentenceBuffer` / selector parser 返回格式诊断前记录结构原因；在 `EvidenceGuard` 返回内容诊断时记录证据差异。统一诊断供修正提示词及 trace 复用；完整内容仅由显式本地 debug 模式保存，不能把 raw output 放入 SSE。
5. 为常见失败和纠错状态建立稳定代码和可读 message，例如：
   - `no_retrieval_candidate`
   - `candidate_not_selected`
   - `selector_format_invalid`
   - `selector_fallback`
   - `generator_format_invalid`
   - `numeric_mismatch`
   - `negation_mismatch`
   - `claim_not_supported`
   - `repair_requested`
   - `repair_succeeded`
   - `repair_abandoned`
   - `repair_exhausted`
   - `repair_budget_exceeded`
   - `source_only_after_claim_failure`
   - `provider_timeout`
   - `output_truncated`
6. 在核心异常转为事件前保存诊断；将一次纠错前后通过、失败和放弃的目标相互关联，并说明最终为何保留、剔除或降级。外围日志保留关联 ID 和安全摘要。
7. 增加仅本机使用的只读 trace 查询/导出入口 `scripts/answer_trace.py`，通过操作系统本地数据目录权限限制读取；默认仅导出元数据，显式 `--include-payload` 才读取本地已保存内容。不增加把 prompt/raw output 暴露给普通 Answer、SSE 或浏览器的接口。

代表文件：

- `scripts/run.py`、`tests/scaffold/test_scripts.py`
- `Contracts/src/qa_contracts/models.py`
- `Contracts/src/qa_contracts/repositories.py`
- `ServiceAPI/src/qa_service/settings.py`
- `ServiceAPI/src/qa_service/conversations.py`
- `ServiceAPI/src/qa_service/container.py`
- `ServiceAPI/src/qa_service/business.py`
- `Infrastructure/src/qa_infrastructure/repositories.py`
- `Infrastructure/src/qa_infrastructure/ollama.py`
- `Infrastructure/src/qa_infrastructure/openai_compatible.py`
- `ServiceAPI/src/qa_service/http_errors.py`

验收：每个失败答案都能通过 `trace_id` 定位到失败阶段、稳定 reason code 和可读说明；`run.py up/api/worker --debug` 开启本次后端的完整 prompt/raw output 保存，普通启动不保存正文；凭据和隐藏思维链不进入日志；trace 写入失败能降级为可读摘要，不阻止问答完成。

### Phase 5: WebWidget、WebUI、CLI、Python SDK 和历史/反馈适配

1. 更新 TypeScript generated types 和 client 类型，让新字段完整透传。
2. 更新 `WebWidget/src/state.ts` 保存 points、source evidence、selection 状态和 source-only/partial 状态。
3. 更新 `WebWidget/src/view.ts`：
   - 先显示 AI 整理。
   - 每个要点显示其引用。
   - 再显示“检索原文”，区分已采用和未采用。
   - source-only 显示“资料已找到，但 AI 整理未通过校验”。
4. 更新 CLI `ask` 的人类可读输出；`--json` 输出完整结构，不破坏脚本使用的旧字段。
5. Python SDK 只负责契约透传和引用详情读取，不在客户端重新判断支持度。
6. 更新历史 reducer、SSE 重连和引用详情，确认终态回放与实时显示相同。
7. 更新 issue/feedback/retest：复测关联原始问题、固定版本、候选原文、整理结果和结果模式；`source_only` 不能自动被标作已修复。

代表文件：

- `WebWidget/src/state.ts`
- `WebWidget/src/view.ts`
- `WebWidget/src/controller.ts`
- `Clients/typescript/src/client.ts`
- `Clients/typescript/src/generated/*`
- `Clients/python/src/qa_client/client.py`
- `Clients/cli/src/qa_cli/main.py`
- `ServiceAPI/src/qa_service/feedback.py`

验收：Web、CLI、Python SDK 在同一 Answer 上都能看到相同的 AI 整理、引用和原文；刷新/重连不丢失；历史与 issue 复测保留结果模式。

### Phase 6: 测试、真实评测和分阶段上线

1. 单元测试使用脚本化生成器和证据检查器替身，验证边界而非真实模型能力：
   - selector 的标准对象、有限格式归一化、合法空数组、越界、重复和未知编号；空数组不触发纠错。
   - 格式诊断能指出字段、要求类型、实际类型和允许编号；事实诊断只包含检查器实际确认的差异。
   - 首项数字/否定/日期/条件错误修正成功；修正仍错时仅使用一次修正额度，再决定剔除和降级。
   - 多个格式、引用和内容错误合并为一次整理修正；选择和整理分别计数，合计不超过四次生成调用。
   - 同一 fragment 中“有效—字段错误—有效”保留有效对象；破损 JSON 尾部保留此前结果，不补括号、不泄漏到输出。
   - 修正重发或改写已通过要点、返回未知目标 ID、重复修正目标时不会重复发送。
   - 诊断和提示词预算超限时做有界摘要，不能拆出额外纠错调用；无法安全构建纠错输入时记录原因并进入耗尽策略。
   - source-only、partial、refused、failed、cancelled 的契约、单一终态和 source-only 无 delta 规则。
   - launcher 参数与传递：`up/api/worker --debug` 及 `--debug up/api/worker` 均生效；根 parser 默认值不覆盖子命令显式值，其他服务参数仍正常解析。
   - `service_env` 开关：debug 时后端收到 local 模式和一致的 launch ID；未加开关时即使父环境残留内部 trace 值也关闭详细记录；`.env` 不变，不将 trace 路径或原文传给前端配置。
   - trace 将原始诊断、修正调用和重校验结果关联；普通启动不写完整 payload，`run.py --debug` 才保存问题、prompt、raw output 和诊断；路径、大小上限、敏感值过滤和保留期有效。
   - 两种日志模式在相同脚本化模型输出下生成相同答案和调用次数；trace 存储不可写时有可读摘要并继续问答。
2. 集成测试沿用固定快照和持久事件仓储，覆盖：
   - 正确资料在第 8～10 位；多库融合和不同 embedding fingerprint；单个可疑注入候选隔离后其余正常候选继续处理。
   - 首句内容错误修正成功后正常回答；有效 A 已发送、失败 B 修正成功时只追加 B，终态正文等于 delta 拼接。
   - 混合错误共用一次修正，第二轮失败不再调用；合法空选择零重试；未知编号只能在原映射中重选。
   - 修正前后问题、scope、权限、binding、模型身份和证据映射完全不变，generation/call ID 不同，未额外检索。
   - 来源哈希/修订、权限、模型身份异常零模型纠错；正常输出上限导致的残缺与 provider 中断、超时和取消分别处理。
   - 首次或修正调用中断、取消时保留已验证正文前缀、要点、引用和原文，标记 incomplete，持久化仅一个终态。
   - 正常启动与 `up --debug` 的监督进程测试替身验证 API/worker 环境、共享 launch ID、日志目录提示、正常关闭；`qa --debug` 或在不适用子命令前加全局 `--debug` 时明确提示不能切换后端追踪。
   - source-only 正常终结且没有伪造 AI delta；GET、SSE 断线回放、历史和反馈读取同一已验证结果。
3. 前端及 CLI 测试：organized、partial、source-only、refused 展示；纠错过程中保持 pending，终态后展示实际成果；引用点击、历史回放和重连不重复要点。
4. 评测数据增加标注：
   - 正确来源文档/chunk。
   - 可接受的整理要点和关键事实。
   - 不可改变的数字、否定、日期、条件。
   - 哪些候选应被选择、哪些应被排除。
5. 在固定 corpus、KB/version、profile revision、模型 digest 和配置下运行两臂对比：旧 strict-verbatim 与新 organized-with-sources。
6. 重点指标：
   - Recall@10 / MRR / NDCG。
   - 候选来源召回率。
   - 选中证据 precision。
   - 可回答问题的有效回答率。
   - 误拒答率和 source-only 率。
   - 整理要点支持率。
   - 数字/否定/条件保真率。
   - 格式及事实纠错成功率、纠错耗尽率、fallback 率、每题调用次数、延迟和 token/字符预算；首次生成与修正后的事实支持率分开统计。
7. 按依赖顺序实施：先配置/契约和 trace，再来源原文、候选选择及统一纠错，随后整理支持器与多端展示，最后真实评测；新整理路径启用时纠错和重新校验必须一起启用。真实评测达到预设门槛后逐步开放新路径；指标恶化可关闭新路径功能开关。
8. 评测回执按请求保存并检查配置一致性，不再把多题运行强制聚合成单一 `receipt_id`；保留每题 receipt 与整轮配置指纹。schema 与聚合器同时更新，不用伪造共享 ID 绕过限制。

下列为实施后的验证命令，本文档修订期间不执行：

```bash
.venv/Scripts/python.exe -m pytest tests/scaffold/test_scripts.py 'Q&A_Assistant/tests' tests/integration/test_p4_a1_answer_execution_edges.py tests/integration/test_p4_a1_answer_sse_edges.py tests/integration/cross_stream -q
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m ruff check .
.venv/Scripts/python.exe scripts/export_contracts.py --check
.venv/Scripts/python.exe scripts/check_distribution.py --check
npm run typecheck
npm run test:scaffold
npm run build
npm run test:e2e
```

新增测试纳入现有 pytest/Vitest 自动发现范围。改契约后先用已有 `scripts/export_contracts.py` 和 TypeScript 生成脚本生成工件，再运行 `--check`。也可用 `python scripts/run.py test gate` 复用已定义的后端、cross_stream、契约和前端检查；浏览器端跨来源场景使用 `python scripts/run.py test e2e-p4`。

真实端到端验收在独立测试数据目录中完成：固定语料、版本和模型身份，通过现有 launcher 启动 API/worker/Web，在 WebWidget、CLI 和 Python SDK 分别提交同一问题，回查持久 Answer、事件、引用详情及 trace。用有意提供错误首轮的测试替身验证一次纠错机制，再用实际小模型衡量真实纠错率；两类证据分别报告。若调整分块，先对真实语料做分块分析；检索评测复用项目 Evaluation，并可用 RAG Architect 技能提供的 `retrieval_evaluator.py` 作补充，不能用演示数字或假向量替代真实召回结果。

## 错误反馈、一次纠错与降级策略

| 场景 | 首次处理 | 一次修正后仍失败时的结果与记录 |
| --- | --- | --- |
| 无检索候选 | 说明当前固定范围没有依据；无模型纠错输入 | `refused`，记录 `no_retrieval_candidate` |
| 有候选，模型合法选择 0 条 | 接受选择，不强迫重选 | 可返回 `source_only` 并标为未采纳候选原文；记录 `candidate_not_selected` |
| 选择的格式、字段、类型或编号错误 | 反馈错误值、字段路径、允许编号和正确 schema，使用同一候选重选一次 | 仍错才执行确定性候选 fallback；后续整理仍完整校验，记录 `selector_fallback / repair_exhausted` |
| 整理输出格式错误或使用未知引用 | 保留通过项，收集有界诊断，与事实错误共用一次整理修正 | 仍错才丢弃对应目标；有通过项为 `partial`，仅有可信原文为 `source_only` |
| 数字、单位、否定、日期、主体或条件被改动 | 反馈要点位置、错误文本、已确认差异及对应原文，要求修正该目标一次 | 修正通过才发送；仍错才剔除，记录具体 reason code 与 `repair_exhausted` |
| 引用真实但无法支持某个整理断言 | 说明所引证据不能支持哪个断言，要求依原证据改写或明确放弃 | 不虚构正确答案；仍无支持则剔除，保留其他通过项 |
| 所有整理要点首次均失败 | 先批量反馈全部可修目标，等待一次修正机会 | 修正仍无通过项但有可信原文为 `source_only`；无可信依据为 `refused` |
| 修正重发或改写已通过要点 | 服务端用目标 ID、完成状态和内容检查拦截重复 | 不重复发送，不追加第三次调用；trace 记录重复或非法修正目标 |
| 选中资料在相同对象、时期和条件下确实冲突 | 列出冲突证据；生成掩盖冲突的断言时要求修正一次为冲突说明 | 分列原文及不确定性；不能要求模型把真实冲突改成一致事实 |
| 正常模型结束但输出上限造成 JSON 尾部残缺 | 在尚有额度时作为格式诊断反馈一次，保留此前通过项 | 修正仍不合格则按有效成果 partial/source-only；记录 `output_truncated / repair_exhausted` |
| 真实来源哈希、修订、权限或模型身份异常 | 直接执行失败，不进入模型纠错 | `failed`，保留领域错误码和 trace；已有 delta 则 `incomplete=true` |
| provider、网络、超时中断或取消 | 保留真实失败/取消语义，不作为内容修正 | `failed / cancelled`；保存已验证正文前缀、引用和原文，已有 delta 则 `incomplete=true` |

## 主要修改文件

- Launcher：`scripts/run.py`（参数、后端环境和启动说明）、`tests/scaffold/test_scripts.py`（解析与进程传递测试）。
- Contracts: `Contracts/src/qa_contracts/answers.py`, `Contracts/src/qa_contracts/models.py`, repository/事件协议及 migrations。
- QA core: `Q&A_Assistant/src/qa_assistant/prompts.py`, `generation.py`, `evidence.py`, `retrieval.py`, `routing.py`, `service.py`, `context.py`。
- Providers: `Infrastructure/src/qa_infrastructure/providers.py`, `ollama.py`, `openai_compatible.py`。
- API/persistence: `ServiceAPI/src/qa_service/settings.py`, `business.py`, `container.py`, `conversations.py`, routes、feedback、trace recorder；`Infrastructure/src/qa_infrastructure/repositories.py`。
- Clients: `WebWidget/src/state.ts`, `view.ts`, `controller.ts`；`Clients/typescript`；`Clients/python`；`Clients/cli/src/qa_cli/main.py`。
- Evaluation/tests: `Evaluation/evaluate.py`, `report.py`, `provenance.py` 以及新增的 unit/integration/frontend tests。

## 验收清单

实施完成后必须同时满足：

- [ ] 小模型输出只改标点或语序时不会因连续子串规则直接拒答。
- [ ] 模型整理的每个要点都有真实、固定版本的引用。
- [ ] 数字、否定、日期、条件、主体变化会被识别，先详细反馈同一模型修正一次，重新校验后仍不合格才剔除。
- [ ] 选择和整理各最多两次调用；同阶段格式、引用和内容问题共用一次修正额度，合法空选择及来源/权限/身份异常不触发模型纠错。
- [ ] 修正保持问题、scope、权限、binding、模型身份和证据映射固定；通过项不被重发或改写，失败文本不进入 SSE。
- [ ] 同一片段中的有效对象不会被后续格式错误吞掉，破损尾部不会通过猜测恢复或直接展示。
- [ ] 召回扩大确实发生在底层通道，而不是只在后置切片中扩大名义 k。
- [ ] 最终交给模型的候选数有界，模型只返回短编号并可选择 0 条。
- [ ] 原文由服务端生成，AI 整理与原文在 API、SSE、Web、CLI、Python SDK 中同时可见。
- [ ] 一次纠错耗尽后能按实际成果返回 partial/source-only/refused；source-only 无 AI delta 也可正常终结，但不计入成功整理和 issue 已解决。
- [ ] 取消、provider 中断或失败后的 GET、历史与 SSE 保存同一已验证前缀、要点、引用和原文；终态原子落库且只有一个。
- [ ] 每次模型调用、原始诊断、修正输入、重校验及降级原因均有关联 trace；失败阶段和原因可读。
- [ ] `python scripts/run.py up --debug`、`python scripts/run.py api --debug` 和 `python scripts/run.py worker --debug` 能仅对本轮后端启动开启完整 trace；`python scripts/run.py up` 明确关闭详细内容记录，`run.py qa` 不改变已启动服务的模式。
- [ ] debug trace 保存问题、提示词、模型输出、诊断和结果的关联记录；普通日志只显示路径/digest/可读摘要，大小、保留期和敏感值策略有效。
- [ ] `run.py --debug` 不改变检索、校验、纠错额度、答案终态或重试次数；trace 写入失败只降级为摘要，不阻塞问答。
- [ ] 默认日志不泄露正文；只有 `run.py --debug` 启动的本次后端进程保存 prompt/raw output，并且不保存凭据或隐藏思维链。
- [ ] 固定真实 corpus 的对比评测证明误拒答下降，同时事实支持率、关键事实保真率和引用有效性不下降。
- [ ] 全量测试、覆盖率和真实运行证据分别报告，不能以测试替身或 profile 可创建代替真实回答质量证明。

## 实施与验收记录（2026-11-11）

本节记录当日工作区的实际成果；上文保留设计基线，不将计划中的质量目标自动视为已完成。

### 已实施的行为

- 生产装配默认启用 organized 路径；`QA_ORGANIZED_ANSWERS=false` 可回到旧逐字摘录路径。底层每库 BM25/Dense 扩大 fetch，再做融合、全局排序和候选上限，保留 `keyword / dense` 通道及一基 rank。真实语义相关性仍依赖模型与配置，本地 reranker 本身仍是确定性词面排序。
- 候选来源先由固定快照回读，校验权限、版本、修订、hash 和定位；注入模式候选隔离，真实 provenance 异常保留执行失败。选择器只返回短编号，可合法选择 0 条；选择和整理各最多“首次调用 + 一次带诊断修正”。
- 整理允许表达和排版调整。可确认的数值、单位、日期、否定和条件差异形成具体诊断；一般概括交给固定支持角色判定。失败项汇总修正一次并重新校验，已通过要点不因其他项失败被清空。
- `Answer`、历史 Turn、SSE 和 SDK 保存整理要点、原文候选、模式、覆盖说明与 trace ID。`source_only` 允许空 AI 正文且保留原文，不作为生成历史或 issue 复测成功。`partial` 不计作完整回答。
- 中断和取消保留真正持久化的有效前缀、引用和原文；执行器丢失后的取消，以及消费者写事件时取消均有回归验证。终态快照用于 GET、历史和回放。
- 网页每个引用数字下方立即附上对应原文及定位；底部全部检索原文默认折叠，显式展开时保持状态。WebUI 开发配置直接读取 Widget 源码，ES/IIFE 与管理端生产构建均已更新。
- CLI `ask` 输出 AI 整理与各条原文，JSON 模式透传完整 DTO；有界等待后返回可继续查询的 handle。Python SDK 为 ask 等待时间增加读取超时余量。
- `run.py up/api/worker --debug`（亦支持前置参数）开启本次启动的本地 prompt/raw-output/诊断记录；普通启动只保留安全元数据及固定中文原因。迁移 `017_answer_traces.sql` 保存索引；trace 存储失败不阻止问答。
- `scripts/answer_trace.py` 以只读 SQLite 连接按答案 ID 查询或导出 JSON；默认不读 payload，显式 `--include-payload` 才读取本机已保存文件，限制目录、链接、条数与单文件大小。
- Evaluation 接受配置一致的逐请求多回执、保留其身份并拒绝跨运行复用；区分 organized、partial、source-only，核对来源权限/固定版本和引用详情，避免把原文回读算作成功整理。

### 自动化与浏览器结果

| 检查 | 结果与范围 |
| --- | --- |
| 后端完整 pytest | **1416 passed，9 skipped**，258.91 秒；测试根为 `tests`、`Q&A_Assistant/tests`、`Evaluation/tests` |
| 最后新增/调整的定向后端检查 | 支持流程、运行时诊断与 trace 共 **67 passed**；本地只读导出和相似有效初始要点共 **13 passed**，包含两个新导出用例和一个新要点用例；该组在完整回归之后执行，不叠加解释为新的全量统计 |
| 完整前端 Vitest | **49 files / 536 passed**；单 worker 运行；最终折叠默认值变更后额外运行 Widget 相关 **6 files / 74 passed** |
| TypeScript Client Node 测试 | **5 passed**；HTTP 操作及入口对应检查 |
| 真实 Edge 两站点浏览器 E2E | **6 passed**，32.5 秒；真实 API/worker、独立 HTTPS origin、协议模型替身；已查看生成截图，原文紧随数字且总览折叠 |
| TypeScript 类型与生产构建 | 工作区 typecheck、HTTP/SSE 类型新鲜度、WebUI 和 Widget ES/IIFE build 通过 |
| Python 静态检查 | `ruff check .`、contract export `--check`、distribution `--check`、`git diff --check` 通过；Git 仅提示现有 LF/CRLF 转换 |

9 个跳过项：5 个真实 Ollama/安装 opt-in 用例未启用；4 个文件 symlink 用例因当前 Windows 权限跳过。trace 自身的路径/清理链接边界另有 Windows junction 回归。测试中存在既有 Starlette/httpx 弃用提醒。覆盖率门槛本轮未重新测量、未重新认证；不能用通过数量代替覆盖率门。

前一轮并行执行发生 Node 内存分配失败和 Python 进程异常退出，未算通过。随后改为低并发顺序验收。另修复 Windows `d:` 与 `D:` 导致 Vitest 实例重复、无法收集 suite 的启动器路径问题；未更新依赖版本。

### 真实小模型与 CLI 验证

使用已安装 `qwen3:8b`、完整 digest `sha256:500a1f067a9f782620b40bee6f7b0c89e17ae61f686b92c24933e4ca4b2b8b41`，真实 Ollama + socket API，独立数据目录，keyword 检索，`QA_GENERATION_CONTEXT_TOKENS=2048`，温度 0。四份自建中文办事资料，仅用于 smoke，不是授权真实语料 holdout。

| 问题 | 观察结果 |
| --- | --- |
| 申请护照需要哪些材料、多久 | organized，4 个要点、2 条候选，约 10.89 秒；身份证/申请表/两张照片与资料齐全后 15 个工作日被保留，但还输出了未被问题直接要求的领取/邮寄内容 |
| 未成年人可否自行办理 | organized，1 个要点、2 条候选，约 1.61 秒；保留“必须由监护人陪同” |
| 加急服务费用 | source-only，0 个 AI 要点、3 条候选，约 0.83 秒；未编造金额 |

相同 API 通过真实 CLI 再次提交监护人问题，可读输出同时包含整理、引文、原文、定位和版本。真实引用详情回查和本机 trace 查询成功。隔离 API 使用 launcher 的时限退出，未终止已有的开发/模型服务。

结果证据位于忽略目录 `artifacts/organized-live-20261111-02/results/`；`summary.json`、逐题 JSON、固定模型与配置均保留，本地完整 debug 内容在同目录数据树的 `logs/traces/`。浏览器截图位于 `tests/frontend/e2e/test-results-p4/`。上轮 `artifacts/organized-live-20261111-01/` 的三题均为 provider 执行失败，也予以保留，不能以驱动脚本 exit 0 判作问答成功。上轮大窗口与低可用内存同时出现，但未凭 trace 确认全部上游根因；本次新增已知内存不足响应的安全分类和中文说明。

### 边界与后续质量验收

- **尚未证明真实语料总体召回或误拒答率改善。** 已有确定性扩大召回、排名后位可进入最终候选、多 KB 与消融测试；三题真实 smoke 不替代固定真实数据集上的旧新两臂对比。原验收清单中的真实质量条目继续保持待验证。
- **“通过本轮支持检查”只说明与所引资料的一致性，不代表资料内容本身正确。** 同一身份模型兼任生成和支持判断不是独立核验；关键事实规则覆盖有限、含糊比对不会编造正确答案。用户提供的音乐资料也可能存在错误、示例范围和结论范围不一致，不能因有引文宣称乐理正确。
- **organized 不证明语义上完整覆盖所有子问题。** 当前模式根据通过要点、失败目标及预算形成；没有独立、可靠的全部子问题覆盖证明。候选包含相近内容时，模型还可能多回答未问内容，材料题已观察到。正式质量验收仍需要人工支持度和相关性审核。
- 上下文预算是保守字符类估算，非特定模型的精确 tokenizer；小窗口可能减少送入模型的候选，结果里保留全部已验证原文并说明预算限制。
- 单条 trace payload 有大小上限和文件保留期；超限会截断。只读导出工具每次最多 1000 条记录、每文件最多 2 MiB。完整诊断只在 debug 启动时保存，默认摘要不能还原完整提示词。
- 本轮未重建知识分块、未替换本地 lexical reranker、未下载模型或更改模型安装配置。重新分块或更换 embedding/reranker 必须另做语料驱动评测。

### 使用入口

```bash
python scripts/run.py up --debug
# 同一份依赖已安装时，无需为了本次代码变更再次执行 setup。

# 只读查询；按实际 QA_DATA_DIR 替换 var。
python scripts/answer_trace.py <answer_id> --data-dir var
python scripts/answer_trace.py <answer_id> --data-dir var --include-payload > local-trace.json
```

本次保留工作区修改，未执行 git commit 或 push。原先两份整体工作流文件及运行过程中出现的用户语料目录未被覆盖或删除。
