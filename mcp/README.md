# MCP 接入与知识工具

本目录提供基于 Python 标准库实现的轻量 stdio MCP server（[server.py](server.py)），底层复用 [qqbot_knowledge.py](../scripts/qqbot_knowledge.py) 读取、记录与维护 `knowledge/` 共享知识，无需额外安装第三方依赖。

## 启动方式

```bash
python3 mcp/server.py
```

如果需要直接导出 Gemini / OpenAI Function Calling 工具声明 JSON，或通过命令行测试与查看日志：

```bash
python3 scripts/qqbot_knowledge.py schema
python3 scripts/qqbot_knowledge.py lookup 符木
python3 scripts/qqbot_knowledge.py mechanics 潜行
python3 scripts/qqbot_knowledge.py mechanics 命中算法
python3 scripts/qqbot_knowledge.py scan "这波 cqp 又符木了，白板号也能打"
python3 scripts/qqbot_knowledge.py log-stats --days 7
```

## 已提供工具

| 工具名 | 权限 | 用途 |
| --- | --- | --- |
| `lookup_term` | 只读 | 按词条名、别名或 ID 精确/模糊查询完整词条说明、语境补充与来源 ID |
| `search_knowledge` | 只读 | 按关键词和分类检索最相关的词条摘要 |
| `get_source` | 只读 | 根据 `source_id` 查询来源标题、链接、日期和局限 |
| `lookup_mechanics` | 只读 | 查询技能或通用战斗机制的进阶细节（判定、命中公式、数值、叠加、例外）；群友只问「是什么」时不要用它 |
| `scan_terms_in_text` | 只读 | 扫描一段群聊消息中的黑话与缩写，返回轻量定义（自动跳过单字高频日常字以减少误报） |
| `propose_term` | 暂存写入 | 将群友提供的新黑话或补充写入独立草案文件 `knowledge/community/qq-bots/pending-proposals.json`，**不改正式知识库** |
| `capture_unknown` | 暂存写入 | 遇到看不懂的新说法时先记录线索（词、原句、说话人、待问问题），不需要已知含义 |
| `complete_proposal` | 暂存写入 | 群友补充解释后，把 `needs_info` 记录补全成可审核草案 |
| `list_proposals` | 只读 | 查看待审核、已采纳或已拒绝的草案列表 |
| `approve_proposal` | 管理员写入 | 仅在管理员明确确认采纳后，将草案正式写入 `glossary.json`、`sources.json` 与 `qq-bots/terminology.json` |
| `reject_proposal` | 管理员审核 | 将指定草案标记为已拒绝，不改动正式知识库 |
| `log_bot_interaction` | 日志写入 | 记录一轮群聊对话（群友消息、Bot 回复、调用工具、命中黑话、耗时及反馈），方便事后调优 |
| `get_log_summary` | 只读 | 汇总最近 N 天日志：未命中查询榜、高频词、单字触发情况、草案转化与报错 |

## 运行日志说明

所有工具调用与 MCP 请求都会自动写入 `.qqbot-logs/`（已在 `.gitignore` 中忽略，可通过环境变量 `NAMERENA_LOG_DIR` 修改目录）：

- `.qqbot-logs/events-YYYY-MM-DD.jsonl`：按天切分的结构化 JSONL 事件日志（含时间戳、耗时、未命中查询、扫描命中、草案审核轨迹、对话反馈、错误等），方便脚本分析缺失词条。
- `.qqbot-logs/qqbot.log`：人类可读的文本滚动日志（单文件 5MB、保留 5 份）。
- `mcp/server.py` 还会把调用摘要和异常打到 `stderr`，不影响 `stdout` 的 JSON-RPC 通信。

## 边界说明

- 知识库只提供静态规则、黑话、机制与工具说明，不内置对战模拟器或实时测号算分服务；未在工具中实测的对局结果不要编造。
- 普通群聊用户只能触发只读查询或 `propose_term` 暂存草案，真正修改正式知识库必须由机器人宿主端校验管理员身份后调用 `approve_proposal`。
