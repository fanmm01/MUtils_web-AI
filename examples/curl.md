# 无网页 cURL 闭环示例

本文件演示只用 `cURL` 完成 **检索 → 问答/SSE → 引用详情 → 反馈**，不经过浏览器、不直接读 SQLite。

> 下面所有命令都在临时数据目录、临时端口上执行过（见文末“实测记录”）。示例不包含任何凭据；
> 身份目前是单用户本地部署的固定操作者，不代表多主体认证已交付。

## 0. 环境变量（占位，需替换）

```bash
export QA_BASE=http://127.0.0.1:8000      # qa-api 地址
export QA_DATA_DIR=/tmp/qa-demo/var        # 临时数据目录，不要指向生产数据
export QA_KB=kb_xxxxxxxx                   # 建库后返回
export QA_PROFILE=profile_xxxxxxxx         # 推理 profile
export QA_ANSWER=answer_xxxxxxxx          # ask 返回
export QA_CITATION=chunk_xxxxxxxx          # search/ask 返回的 citation_id
```

## 1. 建库、导入、发布

```bash
curl -s -X POST "$QA_BASE/v1/kbs" \
  -H 'Content-Type: application/json' \
  -d '{"name":"curl-demo","description":"cURL example"}'

curl -s -X POST "$QA_BASE/v1/kbs/$QA_KB/documents" \
  -H 'Content-Type: application/json' \
  -d "{\"kb_id\":\"$QA_KB\",\"title\":\"install-guide\",\"text\":\"安装步骤：运行安装程序并在完成后重启服务。\"}"

# 内容编辑默认自动发布；如需显式发布某个 READY 版本：
curl -s "$QA_BASE/v1/kbs/$QA_KB/versions"
curl -s -X POST "$QA_BASE/v1/versions/<version_id>/publish" \
  -H 'Content-Type: application/json' \
  -d '{"expected_active_version_id":"<current_active_or_null>"}'
```

## 2. 检索

```bash
curl -s -X POST "$QA_BASE/v1/search" \
  -H 'Content-Type: application/json' \
  -d '{"question":"安装步骤","top_k":3}'
```

返回 `selection_result.status`、`resolved_scope` 和 `hits[]`；每个 hit 带
`chunk_id`/`kb_id`/`version_id`/`revision_id`，`chunk_id` 就是后续的 `citation_id`。

## 3. 问答

```bash
# 需要一个已包含 generator/support_checker/token_counter 的推理 profile
curl -s -X POST "$QA_BASE/v1/inference-profiles" \
  -H 'Content-Type: application/json' \
  -d '{
    "roles": {
      "generator": {"model_id":"ollama:qwen3:8b","exact_tag":"qwen3:8b","digest":"sha256:<digest>","identity_status":"resolved","runtime_target_id":"ollama"},
      "support_checker": {"model_id":"ollama:qwen3:8b","exact_tag":"qwen3:8b","digest":"sha256:<digest>","identity_status":"resolved","runtime_target_id":"ollama"},
      "token_counter": {"model_id":"ollama:qwen3:8b","exact_tag":"qwen3:8b","digest":"sha256:<digest>","identity_status":"resolved","runtime_target_id":"ollama"}
    },
    "policy_default": "local_only"
  }'

curl -s -X POST "$QA_BASE/v1/ask" \
  -H 'Content-Type: application/json' \
  -d "{\"question\":\"安装步骤\",\"inference\":{\"profile_id\":\"$QA_PROFILE\",\"policy\":\"local_only\"},\"wait_seconds\":60}"
```

- 结果 `answer.status` 为 `completed` / `refused` / `failed`；`refused` 是正常业务结论，不是系统错误。
- 无推理 profile 或运行时不可用会如实返回 `503 PROVIDER_UNAVAILABLE`；不会伪造成功。

## 4. SSE 事件流与断线续传

```bash
curl -N -H 'Accept: text/event-stream' "$QA_BASE/v1/answers/$QA_ANSWER/events"

# 断线后从最后一条事件序号继续
curl -N -H 'Accept: text/event-stream' -H 'Last-Event-ID: 3' \
  "$QA_BASE/v1/answers/$QA_ANSWER/events"

# 同一 URL 不带 Accept: text/event-stream 时返回持久化 JSON 回放
curl -s "$QA_BASE/v1/answers/$QA_ANSWER/events"
```

终态事件（`answer.completed` / `answer.refused` / `answer.failed` / `answer.cancelled`）只有一条，
且与答案行、引用、模型调用审计在同一事务提交。

## 5. 引用详情

```bash
curl -s "$QA_BASE/v1/answers/$QA_ANSWER/citations/$QA_CITATION"
```

返回固定的 `citation`（`kb_id`/`version_id`/`revision_id`/`chunk_id`/`locator`）和
`document_title`/`kb_name`。发布新版本或回滚不会改写历史引用；权限撤销后请求返回 `403`。

## 6. 反馈与问题闭环

```bash
curl -s -X POST "$QA_BASE/v1/answers/$QA_ANSWER/feedback" \
  -H 'Content-Type: application/json' \
  -d '{"rating":"dislike","comment":"missing rollback steps","idempotency_key":"curl-demo-1"}'

# 同一 key + 同一内容重放返回同一 feedback_id；改变 content 返回 409 CONFLICT
curl -s "$QA_BASE/v1/issues"
```

不认可会创建一个 `open` 问题，其 `feedback_id` 指向来源反馈、`answer_id`/`question` 为不可变溯源。
拒答（`refused`）即使没有用户提交反馈，也会自动创建一个 `source=refused_answer` 的问题，按 `answer_id` 幂等。

补充（管理端闭环）：

```bash
# 补库并发布后，对该问题发起原题复测（带幂等键，重试不产生第二个答案）
curl -s -X POST "$QA_BASE/v1/issues/<issue_id>/retest" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: retest-1' \
  -d '{}'

# 用当前 revision 解决；链接的版本必须是已发布且属于该答案的 KB
curl -s -X PATCH "$QA_BASE/v1/issues/<issue_id>" \
  -H 'Content-Type: application/json' \
  -d '{"status":"resolved","expected_revision":<revision>,"note":"补充回滚步骤","linked_version_id":"<version>","linked_revision_id":"<revision>"}'
```

## 实测记录（2026-11-09，隔离实例）

- 环境：临时数据目录、`QA_PORT=18761`、真实本机 Ollama 0.17.5（`qwen3:8b` 生成 / `bge-m3` 嵌入）。
- 结果：`/v1/search` → `resolved`，1 个 hit；`/v1/ask` → `completed`，引用该 hit；
  citation detail 返回固定 `revision_id` 与条带 locator；feedback 首次与重放返回同一 `feedback_id`，
  `/v1/issues` 出现一条 `open`、`source=user_dislike` 的问题；
  SSE 回放 7 条事件，含恰好一条 `answer.completed`。
- 未包含：多主体认证、真实外部分发产物、付费外接模型。
