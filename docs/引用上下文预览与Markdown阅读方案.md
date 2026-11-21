# 引用上下文预览与 Markdown 阅读方案

## 摘要

本方案把 AI 整理中的“文档名 · 定位”变成固定版本的阅读入口：网页支持悬停查看引用附近上下文、点击在新标签页打开 Markdown 全文并自动定位；CLI 随答输出上下文和全文地址；其他 AI agent 使用 JSON 上下文与 `text/markdown` 接口获取同一份内容。实现日期为 2026-11-11/12，基线提交 `3c9bb39`。

## 解决的实际问题

原引用只展示服务端原文片段和“文档名 · 第 N 行”文字，读者无法直接查看上下文或整篇资料；CLI 只有片段；其他程序只能读取片段。更要紧的是，不能把原始 `locator` 直接当作已保存正文的行号：导入时解析块会被拼接、去空行，原文第 5 行可能成为保存正文第 3 行；PDF、Word、Excel 的定位还分别是页、段落和区域。

## 实现

### 固定修订的阅读投影

- 新增 `KBManagement/src/kb_management/reading.py`：按固定 `Revision.normalized_text` 生成阅读正文，并通过唯一精确匹配、可靠行号提示、表格表头/行分片或可靠多片段匹配，把 chunk 映射到阅读行号。
- 无法可靠定位时返回 `ambiguous` / `unavailable` 与已核验 quote，不取第一次出现冒充准确位置。
- 新导入的 Markdown/TXT 在解析时保留完整阅读正文（`ParsedDocument.reading_text/reading_format`），构建快照时写入 `reading.json` sidecar。该文件由快照 seal 纳入摘要校验，不改变 `Revision.digest()`、chunk 身份或检索索引。
- 手工编辑、手工新建文档和没有 sidecar 的旧快照从固定 `Revision.normalized_text` 回退生成投影；不读取当前源文件。

### 契约与接口

- `CitationDetail` 兼容新增 `document_id`、`document_path`、`document_markdown_path`、`context`。
- `CitationReadingContext` 包含状态、依据、引用范围、窗口逐行文本、引用行标记、总行数与截断标记；`DocumentReadingPreview` 用于文档列表的显式修订预览。
- `GET /v1/answers/{answer_id}/citations/{citation_id}`：保留原有字段，并返回有界上下文和路径。
- `GET /v1/answers/{answer_id}/citations/{citation_id}/document`：默认安全 HTML 阅读页；`?format=markdown` 返回 `text/markdown`。
- `GET /v1/documents/{document_id}/preview?revision_id=...`：文档列表的显式修订预览；`GET /v1/documents/{document_id}/read?revision_id=...`：对应阅读页。两者必填 revision，不冒充已发布快照。
- 所有入口复用答案归属、当前 KB 权限、固定 snapshot/revision、引用 provenance 和摘要校验；不增加未绑定答案的任意 revision 读取路径。
- 阅读页使用 `markdown-it-py`（`html=False`），限制链接协议，不执行原文 HTML、不自动加载外部图片；设置禁止脚本的 CSP、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff` 和 `Cache-Control: private, no-store`。
- 正文锚点按包含引用行的最具体块生成；长文档定位到实际段落/列表项/表格行，纯文本定位到引用行，不是页首提示。

### 网页与 CLI

- Widget 引用元数据改为 `target="_blank" rel="noopener noreferrer"` 的原生链接，首次渲染即可点击；继续保留数字后立即显示原文、底部检索原文默认折叠。
- 新增共享 `WebWidget/src/preview.ts`：稳定浮层、延迟显示/关闭、hover/focus、Esc 优先关闭、视口内定位、请求取消、有限内存缓存（32 项/2 MiB/30 秒）；WebUI 文档列表复用同一组件。
- WebUI 文档列表标题成为阅读链接，保留“查看/编辑”；预览请求带列表该行的 `latest_revision_id`。
- CLI `ask` 随每条原文显示有界上下文、HTML/Markdown 地址；`--full-source` 才拉取完整 Markdown，`--source-output DIR` 保存；`--json` 兼容旧 DTO，`--include-context` 才附加上下文。
- Python SDK 增加 `get_citation_markdown()`、`citation_document_url()`、`get_document_preview()`、`document_reading_url()`；TypeScript SDK 增加对应 URL helper、文档预览和阅读地址方法。

## 自动化与浏览器证据

| 检查 | 结果 |
| --- | --- |
| 后端完整 pytest | **1425 passed，9 skipped**；跳过项为未启用的 opt-in live Ollama 和 Windows 文件 symlink 权限 |
| 前端完整 Vitest | **49 files / 538 passed** |
| 真实 Edge 两独立 HTTPS 宿主 E2E | **6 passed**：跨源问答/引用/反馈，悬停预览，点击新标签页，`#citation` 正文进入视口 |
| TypeScript 全量 typecheck | 通过（client/WebUI/Widget/测试） |
| 生产构建 | client/WebUI/Widget ES + IIFE 通过 |
| `ruff check .` | 通过 |
| 契约导出 `--check`、分发检查、`git diff --check` | 通过；Git 仅提示既有 LF/CRLF 转换 |

新增定向测试包括：`tests/integration/test_document_reading.py`（显式修订、未知修订/缺参数、编辑后旧链接不变）、`test_organized_answer_execution.py` 的引用上下文/HTML 锚点/Markdown 全文、CLI 的 `--full-source`/地址/`--json` 兼容，以及 Widget/Admin 的链接、悬停与预览请求。

## 已验证边界与限制

- 手工录入文档走整库重建，没有原解析块，只能把整篇固定正文作为一个块定位；不会伪造更细行号。通过上传导入的 Markdown 才有逐段映射。
- 历史导入没有保存原始文件字节/解析块映射；旧快照只能从固定 `normalized_text` 做确定性投影，丢失的空白、Word 版式和 PDF 表格无法恢复。不提供 byte-for-byte 原文件下载。
- 新导入的 TXT/Markdown 保留原文阅读正文；PDF/Word/Excel 仍使用既有抽取文本，不等同于完整 Markdown 结构还原。
- 当前为单用户本机 `local-operator` 部署，新标签页可沿用现有访问方式；未来 Bearer-only 部署需另行解决导航认证，普通链接不会自动继承 SDK 内存凭据，URL 不含 token。
- 浏览器 E2E 的模型是确定性协议替身，只证明 HTTP/SSE、定位与界面行为，不证明真实模型质量。

## 使用入口

```bash
python scripts/run.py up --debug
npm run test:e2e:p4
python scripts/answer_trace.py <answer_id> --data-dir var
```

网页：引用数字下方显示原文；元数据链接悬停预览，点击新标签页阅读。CLI：`qa ask "问题"` 随答输出上下文和全文地址，`--full-source` 下载完整 Markdown。Agent：读取引用详情 JSON 或 `GET .../document?format=markdown`。

本次未提交或推送，保留工作区修改；未重建用户语料或覆盖无关文件。
