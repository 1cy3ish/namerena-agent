# QQ 群「必须 @ 才回复」机器人

[bot.py](bot.py) 是一个只用 Python 标准库的 QQ 群机器人：事件由 NapCat 通过 HTTP 上报（`httpClients`），回复走 OneBot 11 的 `send_group_msg`，知识问答复用 `scripts/qqbot_knowledge.py`。

## 行为

- **只在指定群和私聊生效**：`groups` 列表里的群才响应（空列表表示不限群），且群里必须 @ 机器人（`at` 片段 qq 等于登录账号）；私聊由 `private_mode` 控制：`admins` 只回管理员、`all` 回所有人、`off` 关闭。
- 回答分两档：先给 `lookup_term` 的简要解释；问题里出现「机制/怎么算/触发/数值/叠加/判定」等词时，再补 `lookup_mechanics` 的进阶片段。
- 顺手认出句中其他黑话：`scan_terms_in_text` 命中时列出简短释义。
- 完全没收录时先 `capture_unknown` 记录缺口，再回一句具体追问（是号、战队、评分还是操作），不会只回「不知道」。
- 管理员（配置里的 `admins`）可以用 `/kb 待审`、`/kb 草案 <编号>`、`/kb 采纳 <编号>`、`/kb 退回 <编号> <理由>`、`/kb 状态`。
- 每条回复都会写 `log_bot_interaction` 日志，之后可用 `python scripts/qqbot_knowledge.py log-stats` 复盘。
- 同一群同一人默认 3 秒冷却，回复超过 800 字会截断。

## 部署

1. 复制 [config.example.json](config.example.json) 到仓库外（例如 `D:\napcat\bot-config.json`），填入 OneBot token、上报 token、管理员 QQ。
2. 在 NapCat 的 `onebot11.json` 里加一个 HTTP 上报客户端，指向本服务：

```json
"httpClients": [{
  "name": "knowledge-bot",
  "enable": true,
  "url": "http://127.0.0.1:3002/",
  "messagePostFormat": "array",
  "reportSelfMessage": false,
  "token": "与配置里的 webhook_token 一致",
  "debug": false
}]
```

3. 启动：

```bash
python bots/qq/bot.py --config D:/napcat/bot-config.json
```

4. 先在群里 @ 机器人发一句话验证；不想连 QQ 时可以用 `--self-test "符木是什么"` 只测回答逻辑。

## 接模型（可选）

默认 `llm.enabled` 为 `false`，走纯检索回答。打开后在 `bot-config.json` 里配置：

```json
"llm": {
  "enabled": true,
  "provider": "openai",          // openai = OpenAI 兼容协议；gemini = Gemini 原生
  "base_url": "https://api.deepseek.com/v1",
  "model": "deepseek-chat",
  "api_key": "sk-...",           // 或改用 api_key_env 指向环境变量
  "api_key_env": "",
  "temperature": 0.6,
  "max_tokens": 800,
  "timeout": 25
}
```

- 模型只负责组织口语化回答；检索结果（命中词条、进阶机制片段）由代码拼进 prompt，未收录时仍由代码 `capture_unknown` 记缺口。
- 模型调用失败（超时、限流、key 无效）会自动退回纯检索回答，不会让群友看到报错。
- `gemini` 分支走 `generateContent`，`model` 填实际模型 ID。

## 边界

- 这是检索型机器人，不接大模型：回答来自知识库，不会即兴闲聊或编造机制；要接模型时在 `answer()` 里加一层调用即可。
- 目前只处理文本、@、表情片段；图片、引用、合并转发的内容会被忽略。
