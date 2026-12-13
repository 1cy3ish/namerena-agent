# Agent 配置

[qa-assistant.md](qa-assistant.md) 是问答 agent 的通用提示词初稿，供未来机器人或 AI 客户端适配使用。当前未绑定模型、平台、检索实现或运行时，也不会自动启动子 agent。

[qq-group-bot.md](qq-group-bot.md) 是 QQ 群聊场景的提示词，配合 [mcp/server.py](../mcp/server.py) 提供的工具使用：查词、按需深查技能机制、把群友教的新说法写成待审草案，以及在知识库残缺时先记录缺口再追问。工具已经可以本地运行，但部署成常驻群机器人仍需宿主自己做权限校验与连接管理。

使用时向 agent 提供 `knowledge/` 的文件访问或检索能力。以后接入 MCP 时，须以实际实现和服务端声明为准；`mcp/README.md` 中列出的能力与 [mcp/server.py](../mcp/server.py) 的实现保持一致。
