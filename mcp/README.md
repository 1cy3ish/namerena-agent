# MCP 接入与知识工具

本目录提供基于 Python 标准库实现的轻量 stdio MCP server（[server.py](server.py)），底层复用 [qqbot_knowledge.py](../scripts/qqbot_knowledge.py) 读取与维护 `knowledge/` 共享知识，无需额外安装第三方依赖。

## 启动方式

```bash
python3 mcp/server.py
```

如果需要直接导出 Gemini / OpenAI Function Calling 工具声明 JSON，或通过命令行测试：

```bash
python3 scripts/qqbot_knowledge.py schema
python3 scripts/qqbot_knowledge.py lookup 符木
python3 scripts/qqbot_knowledge.py scan "这波 cqp 又符木了，白板号也能打"
```

## 已提供工具

| 工具名 | 权限 | 用途 |
| --- | --- | --- |
| `lookup_term` | 只读 | 按词条名、别名或 ID 精确/模糊查询完整词条说明、语境补充与来源 ID |
| `search_knowledge` | 只读 | 按关键词和分类检索最相关的词条摘要 |
| `get_source` | 只读 | 根据 `source_id` 查询来源标题、链接、日期和局限 |
| `scan_terms_in_text` | 只读 | 扫描一段群聊消息中的黑话与缩写，返回轻量定义（自动跳过单字高频日常字以减少误报） |
| `propose_term` | 暂存写入 | 将群友提供的新黑话或补充写入独立草案文件 `knowledge/community/qq-bots/pending-proposals.json`，**不改正式知识库** |
| `list_proposals` | 只读 | 查看待审核、已采纳或已拒绝的草案列表 |
| `approve_proposal` | 管理员写入 | 仅在管理员明确确认采纳后，将草案正式写入 `glossary.json`、`sources.json` 与 `qq-bots/terminology.json` |
| `reject_proposal` | 管理员审核 | 将指定草案标记为已拒绝，不改动正式知识库 |

## 边界说明

- 知识库只提供静态规则、黑话、机制与工具说明，不内置对战模拟器或实时测号算分服务；未在工具中实测的对局结果不要编造。
- 普通群聊用户只能触发只读查询或 `propose_term` 暂存草案，真正修改正式知识库必须由机器人宿主端校验管理员身份后调用 `approve_proposal`。
