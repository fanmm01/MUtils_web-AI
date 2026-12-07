# 模型管理说明

## 外接 OpenAI-compatible 生成模型

在服务端设置 `QA_EXTERNAL_MODEL_ENDPOINT` 和 `QA_EXTERNAL_MODEL_API_KEY`。端点接受根地址或以 `/v1` 结尾的地址。可用 `QA_EXTERNAL_MODEL_TAG` 将发现结果和问答限制到单个模型标签。默认问答策略为 `local_only`，使用外接模型时选择 `configured`。

1. 以 `QA_MODE=operational` 启动服务。在管理端「模型」页点击「检测运行时」，或运行 `qa models discover --target openai-compatible`。网关需提供 `/v1/models` 和支持 SSE 的 `/v1/chat/completions`。
2. 新建推理配置，例如 `cloud-answer`，选择「按配置」，在「生成」角色选外接模型。关键词知识库只需配置生成角色。使用本地向量或融合检索时，为该配置选择与已发布快照匹配的本地嵌入模型。外接配置未绑定支持检查模型时，服务端使用本地规则校验可引用的原文。
3. 在 Widget 或管理端试问页选择「按配置」和 `cloud-answer`。使用 CLI 时运行 `qa ask "你的问题" --auto --inference-profile cloud-answer --inference-policy configured`。网页可在挂载时预选该配置。 [插件挂载参数](../WebWidget/README.md#推理配置与验收)

有据整理默认请求 `json_schema`。如果网关支持 JSON 模式，可设置 `QA_EXTERNAL_MODEL_RESPONSE_FORMAT=json_object`。服务端继续校验输出和引用。 [Chat Completions JSON 模式](https://developers.openai.com/api/docs/guides/structured-outputs#json-mode)

仅使用第三方生成模型时，将 `QA_RUNTIME_TARGETS` 和 `QA_RUNTIME_ENDPOINTS` 留空，使用 `python scripts/run.py up --no-ollama` 启动。发布关键词知识库时，将 `QA_VECTOR_DIMENSION` 留空。需要用关键词检索查询已有向量快照时，可设置 `QA_RETRIEVAL_MODE=keyword`。

外接请求会把本轮问题和候选原文发送到所配置的端点。凭据来自服务端进程环境。目录记录网关和模型标签的部署标识，权重摘要保持未解析。

将 `$qaModelFile` 设为本机配置文件路径。下面的 PowerShell 示例读取该文件的 `base_url`、`key`、`model` 三项设置。

```powershell
$qaRemote = @{}
Get-Content -LiteralPath $qaModelFile | ForEach-Object {
    $qaName, $qaValue = $_ -split ':', 2
    if ($qaValue) { $qaRemote[$qaName.Trim()] = $qaValue.Trim() }
}
$env:QA_EXTERNAL_MODEL_ENDPOINT = $qaRemote['base_url']
$env:QA_EXTERNAL_MODEL_TAG = $qaRemote['model']
$env:QA_EXTERNAL_MODEL_API_KEY = $qaRemote['key']
try { .\.venv\Scripts\python.exe scripts/run.py up }
finally { Remove-Item -LiteralPath Env:QA_EXTERNAL_MODEL_API_KEY }
```

## 1. 角色与运行位置

| 角色 | 说明 | 契约 |
| --- | --- | --- |
| `generator` | 生成答案 | `Generator` Protocol |
| `embedder` | 文档/查询向量 | `Embedder` Protocol，`EmbeddingProfile` 固定维度与模型身份 |
| `token_counter` | 上下文预算 | `TokenCounter` |
| `support_checker` | 证据支持校验 | `SupportChecker` |
| `reranker` | 可选重排 | `Reranker` |

角色分别验证，不因一个角色通过就宣称另一个可用。`ModelCapabilities` 与 `RuntimeCapability` 记录支持情况。

## 2. 发现（Discovery）

- `POST /v1/models/discovery` 只接受已配置的 `target_ids`。本地目标来自 `QA_RUNTIME_TARGETS`，已配置的外接目标 ID 为 `openai-compatible`。
- 请求中不得携带 URL、路径、令牌；DTO `extra="forbid"` 会拒绝这些字段。
- P1 不探测任何运行时；`/v1/models/capabilities` 返回静态 scaffold 状态。
- 状态区分：`installed`、`running`、`downloaded`、`loaded`、`verified_roles` 相互独立；未知就是未知，不推断。

## 3. 推理选择与策略

```json
{"inference": {"profile_id": "local-default", "policy": "local_only"}}
```

- `policy`：`local_only`（默认）或 `configured`。
- `local_only` 下任何远程角色或缺角色都返回 `INFERENCE_POLICY_VIOLATION` 或 `MODEL_CAPABILITY_MISSING`，不得静默 fallback。
- `configured` 只允许管理员预配置的外接 profile；调用方不能提交端点或凭据。
- 选库（`RetrievalSelection`）与推理（`InferenceSelection`）独立，互不影响。
- 会话内变更 inference 只影响下一轮；在途回答保持绑定的 `binding_id` 与 `inference_revision`，历史答案保留原模型身份。

## 4. 安装生命周期

```
preview → confirm → transfer(job) → identity → verify roles → usable
```

1. **预览** `POST /v1/model-installs/preview`：返回 `preview_id`、`preview_hash`、身份状态、已知大小、缺失层数、目标缓存、许可证链接与未知字段。零下载。
2. **确认** `POST /v1/model-installs`：必须携带 `preview_id` + `preview_hash` + `confirmed: true` + `Idempotency-Key`。预览过期或不匹配即失败。
3. **传输**：后台任务，SSE 事件带 `job_id`；`total_bytes` 未知时为 `null`，不编造百分比。
4. **身份**：下载完成后先登记实际完整身份（摘要、大小、层），再单独验证角色。
5. **取消**：返回“已请求取消/结果未知”，不得声称已终止运行时侧传输，不得杀共享部署器或删除共享层。
6. **恢复**：worker 重启后对账，区分完成、中断与未知。

没有绕过确认的 API、CLI 命令或 SDK 方法（`tests/scaffold/test_cli.py`、`test_sdk.py` 校验）。

## 5. 已观察的环境（只读，2026-11-05）

| 项 | 观察结果 | 限制 |
| --- | --- | --- |
| Ollama 可执行文件 | `C:/Users/fanmm/AppData/Local/Programs/Ollama/ollama.exe` | 仅本机单账户 |
| Ollama 版本接口 | `127.0.0.1:11434` 返回 0.17.5 | 未验证生成/嵌入/上下文容量 |
| 已下载模型 | `qwen3:8b`（约 5.23 GB，Q4_K_M）、`bge-m3:latest`（约 1.16 GB，F16） | 未加载、未验证角色、未评测质量 |
| 运行中模型 | 检查时为空 | 之后可能变化 |
| LM Studio / llama.cpp | 常见位置与默认端口未发现 | 不能认定未安装 |

官方文档在本轮未通过工具的网络校验，因此适配器协议、下载取消语义与支持版本仍是**待核验契约**，实现阶段须以可访问的官方文档和集成测试确认。

## 6. 未验证项

- 部署器版本/build 能力矩阵：未建立。
- 模型身份保证的边界（摘要与运行时不一致时如何处置）：契约定义了 `MODEL_CHANGED`，实现未验证。
- 生成质量、嵌入维度、中文召回、上下文预算：未测量。
- 安装取消/恢复的真实运行时行为：未验证。

## DeepSeek 与具名供应商

先运行 `python scripts/run.py init --preset personal-all --provider deepseek`，在服务进程环境设置
`DEEPSEEK_API_KEY`，再运行 `python scripts/run.py up --prod-web --no-ollama --open`。
使用模型页发现 `deepseek-flash`，并把它绑定到「按配置」推理配置的生成角色。

在 `QA_EXTERNAL_PROVIDERS` 数组中，每个供应商填写 `target_id`、`endpoint` 和
`api_key_env`，可选 `display_name`、`response_format`、`api_prefix`、`stream`。
默认前缀为 `/v1`。DeepSeek 预设使用空前缀、`json_object` 和 `thinking: false`。
凭据从指定环境变量读取。旧版 `QA_EXTERNAL_MODEL_ENDPOINT` 配置可同时存在。

要使用云端向量，给供应商配置 `embedding_revisions`，内容为模型标签到部署修订的映射。
部署修订由操作者确认，供应商更换对应模型时需要更新修订并重新构建快照。
在模型页验证并绑定嵌入角色，设置 `QA_VECTOR_PROFILE_ID` 指向该推理配置，
并按所选嵌入模型配置 `QA_VECTOR_DIMENSION` 及归一化、截断参数。使用同一个配置发布和查询。
