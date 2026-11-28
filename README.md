# OpenFirefly AI

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

OpenFirefly 站点中**全部 AI 相关处理**的开源实现。主站只做业务与页面，AI 请求一律转发到独立的 AI 服务，本仓库就是这两层 AI 服务：

| 目录 | 服务 | 语言/框架 | 端口 | 职责 |
| --- | --- | --- | --- | --- |
| `chat-service/` | 对话中转 | Node.js + Express + SQLite | 4000 | 会话与消息落库、上下文预算、任务队列、SSE 流式、模型调用（API / 脚本两种模式） |
| `next/` | 角色智能体后端 | Python + FastAPI + SQLAlchemy | 8787 | 人格档案、混合记忆、对话状态、知识库检索、智能体工具与向量检索 |

两个服务都不含任何页面，只提供 JSON / SSE 接口。

## 架构与数据流

```
浏览器（主站 /chat 页）
        │  POST /api/chat/send、GET /api/chat/stream/:taskId
        ▼
主站 Nginx（openfirefly.com.cn）
        │  location /api/chat/ → 127.0.0.1:4000（其余 /api/ 走 :3000 业务）
        ▼
chat-service :4000 ── 会话/消息/状态落库 ── 任务队列（并发上限 + FIFO + 超时）
        │                                       │
        │                                       └─ SSE：state → delta → done
        ▼
模型上游（OpenAI 兼容端点，DeepSeek 或自建）
        ▲
        │  同一台机器上，api 子域 Nginx 把 / 全部转到 8787
api.openfirefly.com.cn ──► next :8787 ── 人格档案 + 记忆 + 上下文 + 智能体工具
```

主站从不下发模型请求：`/api/chat/*` 在 Nginx 层被整段代理到 `chat-service`，主站点自身的业务路由不参与 AI 处理。

## chat-service（对话中转）

- **会话**：`chat_sessions` / `chat_messages`，单用户 50 会话、单会话 500 条、单条 4000 字
- **上下文**：取最近历史按 token 预算截断（`max_context`，可被每个模型的配置覆盖）
- **队列**：并发上限内立即执行，超出按 FIFO 排队并给出位置与预计等待，排队超时直接报错；`/api/chat/queue` 返回拥挤度
- **流式**：`POST /api/chat/send` 立即返回 `taskId`，`GET /api/chat/stream/:taskId` 以 SSE 推送 `state` / `delta` / `done` / `error`；`POST /api/chat/cancel/:taskId` 中断
- **模型**：后台可为每个模型单独配置服务方式（`api` 直连 OpenAI 兼容端点，或 `script` 执行脚本从输出里取端点）、模型名、温度、上下文与超时
- **人格**：`data/persona/firefly_persona.md`，按 mtime 热加载，改文件即生效，无需重启
- **对话状态**：`chat_session_states` 存确定性规则生成的状态摘要（话题/阶段/情绪/指代），注入 system prompt 维持连贯
- **预留**：`chat_memories`、`chat_knowledge_documents` / `chat_knowledge_chunks` 建表占位，记忆与知识库引擎未接入

## next（角色智能体后端）

- **人格**：`data/persona/firefly_persona.md`，会话级加载，超长截断
- **记忆**：
  - 长期记忆 `memory.db`（分类、置信度、来源）
  - 短期记忆 `shortterm.db`（近期轮次）
  - 用户工作区 `data/agent/users/<id>/`：`persona.md`、`guide.md`、`commands.json`
- **检索引擎**：本地 `bge-small-zh-v1.5` ONNX 向量（不依赖外部 embedding API），故事语料导入 `scripts/agent_import_story.py`
- **编排**：上下文预算 → 模型 → 落库 → 状态回写，见 `app/services/chat_service.py`
- **智能体**：`app/agent/` 工具调用、路径隔离、并发与超时护栏
- **知识库**：`app/knowledge/` 检索接口，`KNOWLEDGE_ENABLED=false` 时关闭
- **鉴权**：JWT（用户侧）+ `X-Internal-Token`（仅本机，内部接口，令牌为空时直接关闭）

## 目录

```
chat-service/
├── server.js                 # 路由、会话、队列编排、SSE、模型调用
├── queue.js                  # 纯逻辑任务队列（可单测）
├── lib/persona_store.js      # 人格档案热加载
├── lib/conversation_state.js # 对话状态（确定性规则）
└── data/persona/             # 人格档案
next/
├── app/api/                  # auth / chat / sessions / agent / internal / health
├── app/core/                 # 配置、模型客户端、上下文、会话、安全、令牌
├── app/memory/               # 长期 + 短期记忆
├── app/agent/                # 工具、向量检索、上下文、护栏
├── app/knowledge/            # 知识库检索
├── docs/                     # 接口、功能、变更与测试报告
└── tests/                    # 验收与回归测试
```

## 快速开始

`chat-service`：

```bash
cd chat-service
npm install
```

```bash
# 环境变量：PORT、JWT_SECRET（必须与主站一致）、DB_PATH
PORT=4000 JWT_SECRET=<与主站相同> DB_PATH=./data/chat.db node server.js
```

`next`：

```bash
cd next
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp .env.example .env      # 填 DEEPSEEK_API_KEY、AGENT_INTERNAL_TOKEN 等
```

```bash
./venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8787
```

两个服务都要求 `JWT_SECRET` 与签发 token 的主站一致，否则用户态校验失败。

## 说明

- 本仓库是线上 AI 服务的公开镜像，线上修改后由定时任务同步
- 密钥、数据库、智能体工作区与向量模型文件不入库；人格档案为纯文本，随仓库发布
- 角色人格与剧情设定属同人创作内容，与上游作品权利方无关

## 许可证

[MIT License](./LICENSE)，Copyright (c) 2026 yingmingruge。
