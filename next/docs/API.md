# API 接口说明

Base URL：`https://api.openfirefly.com.cn`
所有响应均为 JSON（SSE 除外）。错误统一格式：

```json
{"error": {"code": "conversation_not_found", "message": "会话不存在或无权访问"}}
```

## 身份与鉴权

服务没有账号体系，采用**匿名访问令牌**：

1. 调用 `POST /api/auth/anonymous` 获取 `access_token`（仅返回一次）。
2. 之后所有请求携带 `Authorization: Bearer <access_token>`（或 `X-Access-Token`）。
3. 服务端仅保存令牌的 SHA-256 摘要，无法反推明文。

浏览器来源限制：请求头 `Origin` 必须是
`https://openfirefly.com.cn` 或 `https://www.openfirefly.com.cn`，否则返回 403。
服务端调用（无 Origin）不受影响。

### POST /api/auth/anonymous

获取匿名身份。同一 IP 每小时最多签发 10 个。

```json
// 201
{"user_id":"usr_xxx","access_token":"ofn_xxx","token_hint":"abc123","notice":"..."}
```

## 会话

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/sessions` | 新建会话，body 可选 `{"title":"..."}` |
| GET | `/api/sessions` | 当前用户会话列表（含消息数） |
| GET | `/api/sessions/{id}?limit=200` | 会话详情：消息 + 对话状态 |
| DELETE | `/api/sessions/{id}?purge=false` | 删除会话 |
| DELETE | `/api/sessions/{id}/messages` | 清空消息并重置状态 |

删除规则：默认软删除会话，同时清除状态、解绑关联记忆；
`purge=true` 额外硬删除消息与关联记忆。会话 ID 与用户绑定，越权访问统一返回 404。

## 聊天

### POST /api/chat

请求体：

```json
{
  "conversation_id": "cnv_xxx",
  "message": "你好呀",
  "stream": false,
  "max_tokens": 300
}
```

`conversation_id` 省略时自动新建会话；`max_tokens` 可选，上限由服务端配置决定；
`stream=true` 或 `Accept: text/event-stream` 时返回 SSE。

普通响应：

```json
{
  "conversation_id": "cnv_xxx",
  "message_id": "msg_xxx",
  "reply": "……",
  "model": "deepseek-flash",
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
  "latency_ms": 1234,
  "meta": {
    "budget": 12800,
    "estimated_prompt_tokens": 2100,
    "dropped_messages": 0,
    "truncated": false,
    "persona_version": "0.1-draft",
    "memory_hits": 0,
    "knowledge_hits": 0,
    "history_messages": 12
  }
}
```

SSE 事件：

```
event: meta
data: {"type":"meta","conversation_id":"cnv_xxx","created":false,"model":"deepseek-flash","meta":{...}}

event: delta
data: {"type":"delta","text":"嗯"}

event: done
data: {"type":"done","message_id":"msg_xxx","usage":{...},"latency_ms":1234}

event: error
data: {"type":"error","code":"timeout","message":"模型响应超时，请稍后再试"}
```

限制：消息最大 4000 字符（超限 413）；每用户每分钟 12 次（超限 429）；
每用户最多 50 个会话；单日 Token 预算 2,000,000（超限 429 `daily_budget_exhausted`）。

## 记忆

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/memories?category=semantic` | 查看记忆 |
| POST | `/api/memories` | 手动添加 |
| PATCH | `/api/memories/{id}` | 纠正内容 / 分类 / 可信度 |
| DELETE | `/api/memories/{id}` | 删除（软删除） |

字段：`content`、`category`（semantic / episodic / relationship / profile）、
`source_kind`（`A` 用户现实信息 / `B` 原作信息，严格分离）、`confidence`。

注意：自动抽取尚未实现，目前记忆只能由用户显式添加。

## 健康检查

### GET /api/health

返回服务状态、数据库连通性、模型配置（不含密钥）、人格版本、能力开关与当日用量。
不返回密钥、数据库密码或服务器内部路径。

## 用量与费用统计

### GET /api/usage

需携带令牌，返回当前用户当日（UTC）的请求数、失败数、prompt / completion / 总 Token
以及服务端额度上限，用于观察费用消耗。

## Agent 接口（自建，三条固定命令）

使用独立令牌，与聊天用户体系分离。令牌用脚本生成（只显示一次）：

```bash
cd /www/wwwroot/openfirefly-next
PYTHONPATH=. ./venv/bin/python scripts/agent_token.py create "alice"
PYTHONPATH=. ./venv/bin/python scripts/agent_token.py bind 10003 "site-user"
PYTHONPATH=. ./venv/bin/python scripts/agent_token.py list
PYTHONPATH=. ./venv/bin/python scripts/agent_token.py revoke <user_id>
```

请求头：`Authorization: Bearer agt_xxx`。

### 命令（写死，不可扩展）

| 命令 | 作用 | 参数 |
| --- | --- | --- |
| `story_search` | 读取原作剧情向量库（共享、只读） | `query`（必填，≤200 字）、`top_k`（1~8） |
| `memory_read` | 读取当前用户记忆 | `query`（可空=最近）、`limit`（1~10） |
| `memory_write` | 修改当前用户记忆 | `action`=add/update/delete、`content`、`memory_id`、`category` |

- 工具定义在 `app/agent/tools.py` 中硬编码并随请求下发；模型调用其它名字返回
  `tool_not_allowed`，不执行。没有 shell、没有联网、没有文件读写工具。
- 记忆与短期记忆都按 `user_id` 隔离在自己的 `memory.db` / `shortterm.db` 里；
  跨用户读取或删除只会得到空结果 / `memory_not_found`。

### 请求装配

每次调用按 JSONL 行组装，再合并成模型 `messages`：

```
{"type":"guide","role":"system","content":"<使用指南>"}
{"type":"persona","role":"system","content":"<人格信息>"}
{"type":"commands","role":"system","content":"<可使用的命令>"}
{"type":"shortterm","role":"system","content":"<短期记忆，压缩后才有>"}
{"type":"history","role":"user|assistant","content":"<最近对话，压缩前才有>"}
{"type":"user","role":"user","content":"<用户这句话>"}
```

使用指南、人格、命令清单分别来自该用户目录下的 `guide.md`、`persona.md`、
`commands.json`（开户自动生成，运维改文件即生效，后台不提供这些文字的编辑入口）。

### 上下文压缩

估算 token 超过 `AGENT_MODEL_WINDOW × AGENT_CONTEXT_RATIO`（默认 131072 × 0.4 ≈ 52.4K）
时，请求模型把已有对话压成 ≤24 条事实写入 `shortterm.db`；此后 `history` 段不再发送，
只发送按当前问题检索到的短期记忆；累计新增对话再次超过阈值时继续压缩增量。
压缩失败（模型异常/嵌入不可用）时只截断历史，并在 `warnings` 里标注。

### 数据目录

```
data/agent/story/story.db                 原作剧情向量库（0444，导入工具产出）
data/agent/models/bge-small-zh-v1.5/      本地嵌入模型（int8 ONNX + tokenizer.json）
data/agent/users/<user_id>/
  persona.md  guide.md  commands.json
  memory.db                               用户记忆向量库
  shortterm.db                            短期记忆向量库
```

目录固定由服务端决定，客户端不能指定；越界路径直接报错。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/agent/me` | 身份、目录、五个文件是否存在、剧情库块数、记忆/短期记忆条数、嵌入状态 |
| POST | `/api/agent/run` | 发送消息，返回 `application/x-ndjson` 流 |
| GET | `/api/agent/memories` | 查看当前用户记忆 |
| POST | `/api/agent/memories` | 新增记忆（`content`、`category`） |
| DELETE | `/api/agent/memories/{id}` | 删除记忆 |

`POST /api/agent/run` 请求体：`{"message": "..."}`。
响应每行一个 JSON 事件：

```
{"type":"meta","model":"deepseek-flash","dir":"...","threshold_tokens":52428,"est_tokens":2949,
 "history_turns":2,"compacted":false,"shortterm_hits":0,"embedding":{"available":true},
 "compaction":{},"warnings":[]}
{"type":"delta","text":"你好"}
{"type":"tool","name":"memory_read","status":"running"}
{"type":"tool","name":"memory_read","status":"done"}
{"type":"usage","used":3040,"size":52428,"prompt_tokens":2877,"completion_tokens":163}
{"type":"done","reply":"...","latency_ms":4032}
```

失败时返回 `{"type":"error","code":"...","message":"..."}`，可能的 code：
`agent_prompt_blocked`、`agent_timeout`、`model_*`、`agent_empty_reply`、
`agent_context_error`、`agent_provision_failed`。

防破甲：输入先做 NFKC/去零宽归一化，命中越狱/注入特征返回 `agent_prompt_blocked`
（不调用模型）；输出中对 `sk-`/`agt_`/`ofn_` 形式密钥与令牌打码，
流式分块（含跨 chunk 拆分）同样生效。
限流：每令牌 12 次/分钟（`AGENT_RATE_LIMIT_PER_MIN`），并发上限 `AGENT_MAX_CONCURRENCY`；
每轮最多 `AGENT_MAX_STEPS` 次模型-工具往返，超时 `AGENT_TIMEOUT_SECONDS`。
运行记录写入 `agent_runs`（含调用了哪些命令、是否压缩、token 用量）。

## 内部接口（仅本机）

`POST /api/internal/agent-users`，需 `X-Internal-Token`（`AGENT_INTERNAL_TOKEN`），
仅接受 127.0.0.1/::1，供主站注册/注销同步：

```json
{"action":"create","external_id":"10003"}
{"action":"delete","external_id":"10003"}
```

`external_id` 为主站 uid，映射为确定性 Agent user_id；`create` 创建 pending 身份与目录，
`delete` 标记吊销并删除目录。发放令牌用：

```bash
PYTHONPATH=. ./venv/bin/python scripts/agent_token.py bind 10003 "alice"
```

## 接口文档

FastAPI 自动文档：`/api/docs`，OpenAPI：`/api/openapi.json`。
