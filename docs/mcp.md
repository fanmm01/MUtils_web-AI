# 在本机 AI 客户端中使用知识库

启动 MUtils API，并在模型页创建生成角色可用的推理配置。运行
    uv sync --all-packages --group dev
后，MCP 入口位于 .venv/Scripts/qa-mcp.exe，macOS 和 Linux 对应 .venv/bin/qa-mcp。

在对应客户端的配置文件中合并下面的 JSON 对象，将路径与 profile ID 替换为本机值。

- **Antigravity** 使用工作区的 `.agents/mcp_config.json`，也可从 MCP Servers 的管理界面打开原始配置。[Antigravity MCP 文档](https://antigravity.google/docs/mcp?hl=en)
- **Cursor** 使用工作区的 `.cursor/mcp.json`。
- **Claude Desktop** 在 Windows 使用 `%APPDATA%/Claude/claude_desktop_config.json`，保存后重启应用。[MCP SDK 客户端配置](https://py.sdk.modelcontextprotocol.io/get-started/real-host/)

在应用中刷新 MCP 连接后应列出五个工具。

    {
      "mcpServers": {
        "mutils": {
          "command": "D:/Datastruct/MUtils_web&AI/.venv/Scripts/qa-mcp.exe",
          "args": [],
          "env": {
            "QA_BASE_URL": "http://127.0.0.1:8000",
            "QA_MCP_PROFILE_ID": "my-profile"
          }
        }
      }
    }

list_kbs 和 search_kb 可以查看授权范围内的库与命中。查询已有向量索引时使用对应嵌入配置。
ask_kb 返回有据整理、部分回答、仅来源或拒答。read_citation 返回有界上下文，
read_document 读取固定修订的完整 Markdown。

## OpenAI 兼容客户端

在服务的进程环境或 .env 中设置 QA_OPENAI_PROFILE_ID，并重启服务。
客户端的 Base URL 填 http://127.0.0.1:8000/v1/openai。
选择 kb:auto 自动选库，或选择目录里列出的 kb:<kb_id> 固定选库。
如果客户端要求填写 API Key，可使用本地占位值，外接供应商凭据只由 MUtils 管理。
