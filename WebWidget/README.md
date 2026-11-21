# 问答插件（WebWidget）

在普通网页中嵌入悬浮问答入口。访客打开对话框后可以连续提问、查看流式回答和固定版本的原文引用，也可以提交反馈。

## 构建

```bash
npm run build -w @qa/widget
```

产物：

- `dist/qa-widget.iife.js`：普通 `<script>` 引入，暴露 `window.QAWidget` 并自动挂载。
- `dist/qa-widget.js`：ES 模块，供打包工具引入。

样式在 Shadow DOM 内，不污染宿主页面，宿主 CSS 也改不到插件内部。

## 一段 script 接入

启动 `operational` 模式的问答服务，发布演示知识库，并将 IIFE 构建产物部署到宿主或静态资源站。HTTPS 宿主应使用 HTTPS 的脚本与 API 地址。设置服务端 `QA_ALLOWED_ORIGINS` 为宿主的完整来源，包含协议与端口。若宿主启用 CSP，在 `script-src` 中允许脚本来源，在 `connect-src` 中允许 API 来源。

```html
<script
  src="https://qa.example.com/widget/qa-widget.iife.js"
  data-api-base="https://qa.example.com"
  data-title="产品问答"
  data-position="bottom-right"
  data-kb-ids="kb_product,kb_faq"
  data-max-kbs="2"
  defer
></script>
```

| 属性 | 说明 |
| --- | --- |
| `data-api-base` | 问答服务绝对地址；缺省时不自动挂载 |
| `data-title` | 弹窗标题，默认“问答助手” |
| `data-position` | `bottom-right`（默认）或 `bottom-left` |
| `data-selection-mode` | `auto`（默认）或 `explicit` |
| `data-kb-ids` | 逗号分隔；auto 模式下为候选库，explicit 模式下为检索库 |
| `data-max-kbs` | auto 模式最多选几个库 |
| `data-inference-profile` | 首次会话使用的服务端推理配置 ID |
| `data-inference-policy` | 指定配置 ID 时的策略，默认 `local_only`，外接模型用 `configured` |
| `data-open` | `true` 时挂载后直接展开 |
| `data-auto-mount` | `false` 时只加载脚本，由宿主调用 `QAWidget.mount()` |

data 属性只放非敏感配置。可访问的知识库范围由服务端配置决定。

## 代码挂载

使用 ES 模块导入 `mount`，或在 IIFE 脚本上设置 `data-auto-mount="false"` 后调用全局方法：

```js
const handle = QAWidget.mount({
  apiBase: "https://qa.example.com",
  initialSelection: { mode: "explicit", targets: [{ kb_id: "kb_product" }] },
});

handle.open();
handle.close();
await handle.setSelection({ mode: "auto", max_kbs: 2 });
handle.getSelection();
handle.destroy(); // 移除 DOM 与全部事件监听
```

每次挂载会创建一个独立的组件实例。提交首问时创建会话，后续问题沿用同一会话。演示中可以刷新页面或销毁后重新挂载来开始新会话。问答、范围选择和推理配置均使用服务端 API。

## 推理配置与验收

在服务端发现第三方模型并新建推理配置后，可以在插件中选择「按配置」和该配置，或由宿主预选。以 `cloud-answer` 为例，在 `<script>` 上添加 `data-inference-profile="cloud-answer"` 和 `data-inference-policy="configured"`。代码挂载使用以下参数。 [服务端模型配置](../docs/models.md#外接-openai-compatible-生成模型)

```js
QAWidget.mount({
  apiBase: "https://qa.example.com",
  initialInference: { profile_id: "cloud-answer", policy: "configured" },
});
```

若宿主固定使用该配置，可同时传入 `showInferenceSelector: false` 隐藏选择器。推理配置 ID 可以放在网页上，网关地址和密钥在问答服务端配置。

在本地 Ollama 安装 `qwen3:8b` 和 `bge-m3:latest`，发现模型运行时并发布知识库。在模型页新建本地推理配置，或通过 `POST /v1/inference-profiles` 写入配置。将已发现的本地 `qwen3:8b` 绑定为 `generator`、`rewriter`、`support_checker` 和 `token_counter`，将 `bge-m3:latest` 绑定为 `embedder`，保存 `local_only` 策略。在插件的推理选择器中选中该配置。参见[模型运行与配置](../docs/models.md)。

从仓库根目录运行以下命令。测试会启动独立的 API、worker 和两个 HTTPS 宿主，分别验证脚本自动挂载和代码挂载。需要本机 Ollama、Edge 和 OpenSSL，可用 `QA_OPENSSL` 指定 OpenSSL 路径。

```powershell
npm.cmd run build
$env:QA_P4_LIVE = '1'
npm.cmd run test:e2e:p4 -w @qa/webui
Remove-Item Env:QA_P4_LIVE
```

## 身份与部署边界

仓库当前部署以单用户本地操作者身份处理请求。浏览器演示应运行在隔离环境，使用专用测试数据库和知识库。SDK 的 `getCredential` 可为已接好身份校验的服务提供短期凭据。仓库当前 API 的身份依赖固定为本地操作者，`POST /v1/widget/tickets` 的签发结果目前未用于校验请求身份。对接真实私有知识库前，需要由部署方在可信入口实施身份校验与访问控制。
