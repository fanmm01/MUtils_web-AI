# Agent Insight 集成与课程验收

问答工程基于已合并的 `main`（提交 `cb0485f`；原 PR #1 提交基于 `aa555bc` 形成 `cli-formats.json`）。宿主采用 openJiuwen 的 Agent Insight 0.9.0，固定到 `9c7d5cb0b4a8178fa852b9d7167e45a18fe2ae4f`。插件随登录后的工作区加载，使用宿主同源分发的 Widget 和独立的问答 API。课程演示仅监听回环地址，使用公开文档和单用户问答服务。[问答工程基线](https://github.com/fanmm01/grounded-kb-qa/tree/cb0485f) · [Agent Insight 宿主](https://gitcode.com/openJiuwen/agent-insight)

## 本机演示

从问答仓库根目录运行以下命令。默认查找同级目录 `../agent-insight` 和 `../.tools` 中的本地运行时与模型。

```powershell
.\.venv\Scripts\python.exe integrations/agent-insight/demo.py
```

启动器依次检查端口、启动模型、迁移问答数据库、运行 API 和 worker、导入官方 FAQ 并启动宿主及管理页。默认端口 28580、28581、28582、28583 分别对应模型、问答 API、宿主和管理页。重复执行会复用演示知识库与推理配置，以同一来源重新同步文档。按 Ctrl+C 停止服务，已发布知识和反馈保存在 `var/course-host`。启动日志在该目录的 `logs` 下。[启动器](demo.py) · [导入与配置脚本](prepare.py)

## 在另一台电脑准备环境

将本仓库克隆到 `grounded-kb-qa`，从其父目录运行以下 PowerShell 命令。需要 Python 3.12、uv 和带 npm 的现代 Node.js。启动器会将补丁应用到同级的宿主源码目录。

```powershell
git clone https://gitcode.com/openJiuwen/agent-insight.git agent-insight
git -C agent-insight checkout 9c7d5cb0b4a8178fa852b9d7167e45a18fe2ae4f
cd grounded-kb-qa
uv sync --locked --all-packages --group dev
npm.cmd ci
npm.cmd run build
cd ../agent-insight
$env:AGENT_INSIGHT_HOME = [IO.Path]::GetFullPath((Join-Path $PWD '../.tools/insight-home'))
npm.cmd ci
cd ../grounded-kb-qa
```

解压 llama.cpp 的 `llama-server`，准备 GGUF 权重，再将下面两个路径换为实际位置。实测使用 b13032 的 Windows CPU 版本、Qwen2.5-1.5B-Instruct 的 Q4_K_M 量化和 8192 token 上下文。[llama.cpp 版本](https://github.com/ggml-org/llama.cpp/releases/tag/b13032) · [官方 Qwen GGUF 文件](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/tree/main)

```powershell
.\.venv\Scripts\python.exe integrations/agent-insight/demo.py --llama-server C:\models\llama-server.exe --model-file C:\models\qwen2.5-1.5b-instruct-q4_k_m.gguf
```

已有 Ollama 或已配置网关的同学也可以启动原有问答服务、worker 和自己的宿主，运行以下命令。脚本检查并应用宿主补丁，把已构建的脚本复制到 `public/mutils-qa`，通过 SDK 从宿主源文件上传 FAQ，等待活动快照发布，并输出四项 `NEXT_PUBLIC_QA_*` 环境配置。把它们设置到宿主进程后启动或重新构建 Next.js。在服务端的 `QA_ALLOWED_ORIGINS` 中填写宿主的完整来源。宿主页面只使用公开配置；知识库访问范围由问答服务端控制。[宿主补丁](widget.patch) · [推理配置](../../docs/models.md)

```powershell
.\.venv\Scripts\python.exe integrations/agent-insight/prepare.py --host ../agent-insight --api http://127.0.0.1:8000 --profile YOUR_PROFILE_ID
```

## 八项验收

本轮浏览器验收环境为 Windows、Python 3.12、Node.js 24.15.0、无头 Edge（159.0.4402.55）、SQLite、真实 Next.js 宿主及本地 Ollama `qwen3:8b`。问答输入为固定宿主版本的 `docs/zh/how-to/platform/qa.md`。`cli-formats.json` 保留自此前基于 `aa555bc` 的五格式 CLI 验证。宿主演示采用关键词检索，服务端支持配置向量和融合检索。

| 课程维度 | 验收操作与依据 |
| --- | --- |
| 1. 建库和导入 | CLI 先选部分文件，再全量导入并检索标记。MD、TXT、DOCX、XLSX、文本型 PDF 均命中，表格定位到 Fixture!A1:B1，PDF 定位到第 2 页。管理端 Edge 测试也通过了五格式和部分目录上传。[CLI 回执](../../docs/course/evidence/agent-insight/cli-formats.json) · [网页用例](../../tests/frontend/e2e/partial-upload.e2e.ts) |
| 2. 内容管理 | 管理端真实 API 流程和后端回归覆盖文档、问答对的增删改查，校验修订、发布和回滚。[管理端用例](../../tests/frontend/e2e/admin.e2e.ts) · [事务回归](../../tests/integration/test_a1_content_atomicity.py) |
| 3. 增量与问答对 | 同一来源的部分上传保留未选择文件，导入冲突需要显式选择解决方式。问答对可直接录入并随版本发布。[部分上传](../../tests/frontend/e2e/partial-upload.e2e.ts) · [冲突复验](../../tests/frontend/e2e/import-conflict.e2e.ts) · [SDK 和 CLI 补库复测](../../tests/integration/test_p4_a1_closed_loop.py) |
| 4. 插件与多轮 | 从真实工作区打开悬浮入口，首问和“它的默认端口是多少？”使用同一会话。切换至评测数据集后，页面上有一个插件实例，三轮历史仍在。[浏览器回执](../../docs/course/evidence/agent-insight/result.json) · [追问截图](../../docs/course/evidence/agent-insight/followup.png) |
| 5. 准确性与溯源 | 官方 FAQ 第 46 行支持 Node.js 版本要求，第 50 行支持默认端口。浏览器点击引用并核对 `#citation` 中的原文。库外午餐问题返回 `no_evidence`，引用数为零。[引用截图](../../docs/course/evidence/agent-insight/citation.png) · [逐轮结果](../../docs/course/evidence/agent-insight/result.json) |
| 6. 检索与流式 | 两道可答题均在 SSE 中先发引用，再发已核验正文，最后发完成事件。FAQ 短原文命中时可以直接交付已核验摘录。上游另有 29 题检索对照，本轮未复测向量模型的召回指标。[SSE 回执](../../docs/course/evidence/agent-insight/result.json) · [上游融合检索对照](../../docs/course/第6项-检索质量与流式交互-验收-2026-11-20.md) |
| 7. 反馈与优化 | 浏览器点踩首问，随后问库外问题，两者分别进入问题列表并指回对应回答。补库、发布、同题复测和关闭问题由 SDK、CLI 集成回归覆盖。[问题回执](../../docs/course/evidence/agent-insight/result.json) · [闭环回归](../../tests/integration/test_p4_a1_closed_loop.py) |
| 8. Agent Insight 真实集成 | 通过宿主登录，进入链路追踪页，完成问答、引用、反馈和原站导航。宿主读取自身数据库，插件读取独立问答服务。浏览器脚本使用真实 HTTP 和模型推理路径。[工作区截图](../../docs/course/evidence/agent-insight/workspace-qa.png) · [可复跑的浏览器用例](verify.mjs) |

## 复验与已知限制

保持演示运行，在问答仓库另开终端，执行 `node integrations/agent-insight/verify.mjs`。它在本地测试实例登录演示邮箱、提交问题与反馈，并将回执和截图写到 `artifacts/agent-insight`。可用 `QA_BROWSER_CHANNEL=chrome` 切换浏览器，或用 `INSIGHT_URL`、`QA_API_URL` 和 `QA_EVIDENCE_DIR` 指定部署及输出位置。

基于合并后 `main`（`cb0485f`）的 Python 全量回归为 **1533 通过、9 跳过、0 失败**（跳过项为 Windows 符号链接权限及需 `QA_LIVE_OLLAMA=1` 的实机测试）；本次 `service.py` 澄清兜底改动后已通过 `ruff check .` 与 `Q&A_Assistant/tests/` 全量回归及针对性改写测试。真实宿主浏览器验收（`verify.mjs`）已基于当前 `main` 与本地 Ollama `qwen3:8b` 重跑并通过，截图与回执已更新至 `docs/course/evidence/agent-insight/`。前端组件测试、TypeScript SDK 测试与管理端浏览器验收沿用此前通过记录，本轮未重跑宿主全库测试。[本轮浏览器回执](../../docs/course/evidence/agent-insight/result.json)

演示资料为公开 FAQ，插件使用单用户回环服务。更换语料、模型或推理配置后，需要重新核对回答质量。当前真实宿主用例涵盖两道有据题与一道库外题，未测多租户权限和公网部署。
