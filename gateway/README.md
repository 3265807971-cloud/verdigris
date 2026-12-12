# Verdigris Memory Gateway（记忆网关）

轻量级 Node.js 记忆接入网关（默认监听 `127.0.0.1:3003`，**0 个本地 AI 模型**）。夹在任意 OpenAI / Anthropic 兼容聊天前端与上游大模型之间，负责把 Verdigris 引擎召回的记忆以“缓存友好 + 阅后即焚”的方式注入每轮对话。

## 模块职责
- **多供应商路由**（`server.js`）：支持默认 `/v1/chat/completions`、`/v1/messages`、`/v1/models`，也可在 `gateway.config.json` 的 `providers` 里配置多前缀路由（`/:provider/v1/...`）
- **长度感知查询构建**（`memory.js`）：最新用户消息 `≥20` 字时独立检索，避免被前几轮指令带偏；短句或指代词才结合近几轮对话与相似度拼装
- **上下文真在去重**（`memory.js`）：同时核对请求间隔与“卡正文是否真的还在近期消息里”——已被阅后即焚撤走的卡，在用户追问时会放行重推
- **缓存友好的动静分离拼装**（`memory.js` / `clock_tail.js`）：静态系统前缀逐字节不变，本轮召回卡按「日期 + 《标题》（有才印）+ 正文」包进 `<gateway_volatile_context>` 插在缓存断点之后，下轮自动撤掉
- **SSE 原样透传与流尾协议截获**（`server.js` / `card_tags.js`）：增量 UTF-8 解码，完整保留空行与结束帧；流尾自动截获 `[记住]...[/记住]` 写入引擎 `/api/hold` 并回传 `[记住结果:...]`，解析 `[展开:group_id]` 实现免工具故事线分页

## 快速启动

```bash
cd gateway
npm install

# 1. 复制配置示例
cp ../examples/gateway.config.example.json gateway.config.json

# 2. 注入上游模型地址与密钥（也支持在 gateway.config.json 的 providers 里按供应商配置）
export UPSTREAM_BASE_URL="https://api.openai.com/v1"
export UPSTREAM_API_KEY="sk-..."

# 3. 启动网关（确保 engine 已在 127.0.0.1:8000 运行）
npm start
```

## 常用环境变量

| 环境变量 | 说明 | 默认值 |
|---|---|---|
| `VERDIGRIS_GATEWAY_CONFIG` | JSON 配置文件路径 | `./gateway.config.json` |
| `VERDIGRIS_GATEWAY_HOST` / `PORT` | 监听地址与端口 | `127.0.0.1` / `3003` |
| `VERDIGRIS_ENGINE_URL` | Verdigris 引擎地址 | `http://127.0.0.1:8000` |
| `UPSTREAM_BASE_URL` | 默认上游 LLM Base URL | 空（从配置读取） |
| `UPSTREAM_API_KEY` | 默认上游 LLM API Key | 空（透传客户端请求头） |
| `GATEWAY_ACCESS_TOKEN` | 可选网关访问令牌（防公网滥用） | 空（仅本机监听时不拦截） |
| `VERDIGRIS_INJECT_ENABLED` | 强制开关记忆注入（也支持热改配置文件 `injectEnabled`） | `true` |
| `CARD_TAGS` | 设为 `0` 可关闭流尾 `[记住]` 截获 | 开启 |

## 诊断接口
- `GET /health` — 网关健康检查与当前注入开关状态
- `GET /debug/injection?q=阳台的小绿植` — 在不调用上游大模型的情况下，直接预览网关的关键词切分、引擎召回结果与最终格式化卡片
