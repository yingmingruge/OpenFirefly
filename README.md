# OpenFirefly AI

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

OpenFirefly 站点中**全部 AI 相关处理**的开源实现。主站只做业务与页面，AI 请求一律转发到 api 子域，本仓库就是这一层的三个服务：

| 目录 | 服务 | 语言/框架 | 端口 | 职责 |
| --- | --- | --- | --- | --- |
| `chat-service/` | 聊天中转 | Node.js + Express + SQLite | 4000 | 会话与消息落库、任务队列、SSE 流转发；**不调用模型** |
| `next/` | 角色智能体 | Python + FastAPI + SQLAlchemy | 8787 | Agent 生成、三条命令、用户记忆、总人格与总原作、防破甲、内容审核 |
| `relay/` | 本机中转 | Node.js | 3050 | **上游 Key 只在这里**；Agent 只持下游 Key；上游失败自动切兜底；限流与日配额 |

## 架构与数据流

```
浏览器（主站 /chat 页）
        │  POST /api/chat/send、GET /api/chat/stream/:taskId
        ▼
主站 Nginx（openfirefly.com.cn）
        │  /api/chat/ → 127.0.0.1:4000（其余 /api/ 走 :3000 业务）
        ▼
chat-service :4000 ── 会话/消息落库 ── 队列（并发上限 + FIFO + 超时）
        │  POST /api/internal/agent/run（本机 + X-Internal-Token）
        ▼
next :8787 ── Agent：防破甲 → 内容审核 → 人格 + 原作 + 记忆 → 三条命令
        │  Bearer <下游 Key>（下一跳地址 127.0.0.1:3050/v1）
        ▼
relay :3050 ── 上游 Key 只存在这里；主力失败切兜底；分钟级限流 + 单日配额
        │
        ▼
模型上游（OpenAI 兼容，DeepSeek）

api.openfirefly.com.cn ──► 同一进程 8787（对外 API 与内部调用共用）
```

生成只有一个入口：`chat-service` 不持有密钥，Agent 只拿下游 Key，真正的上游 Key 只在 `relay` 里。

## Agent 规则（代码强制）

- **只有三条命令**：`story_search`（读总原作）、`memory_read` / `memory_write`（读写本用户记忆）；不存在 shell、联网、文件读写
- **记忆按用户隔离**：`data/agent/users/<id>/memory.db`，工具上下文只绑定该用户；越界路径直接报错
- **共享只读**：总人格 `data/persona/firefly_persona.md`、总原作 `data/agent/story/story.db`
- **目录生命周期**：主站注册 → `POST /api/internal/agent-users {action:create}` 建 `data/agent/users/<id>/`（persona.md、guide.md、commands.json、memory.db、shortterm.db）；注销 → 同接口 `action:delete` 递归删除
- **防破甲**：提示词前置安全边界；输入命中套取系统提示 / 忽略规则 / 角色覆盖 / 探测密钥 / 沙箱逃逸 / 破坏命令即拒绝并审计；输出对 `sk-`、`agt_`、`ofn_` 打码（含流式跨 chunk）
- **内容审核**：输入命中词表 → 统一拒绝；输出命中 → 打「＊」；词表 `data/moderation/blocked.txt` 热加载
- **限流与预算**：按用户分钟级限流（8 次/分）、单日 token 配额（30 万），上下文预算超阈值自动压缩进短期记忆

## 目录

```
chat-service/
├── server.js                 # 会话、队列、SSE，生成转给 Agent
├── queue.js                  # 纯逻辑任务队列（可单测）
└── tests/queue.test.js
next/
├── app/api/                  # chat / sessions / agent / internal / health
├── app/agent/                # runner（主循环）、tools（三条命令）、guard（防破甲）、
│                             # context（装配与压缩）、vector_store、provision（用户目录）
├── app/core/                 # config、model_client、moderation（内容审核）、security
├── app/memory/               # 长期 + 短期记忆
├── data/persona/             # 总人格档案（热加载）
├── data/moderation/          # 审核词表
└── docs/ tests/ scripts/
```

## 快速开始

`next`：

```bash
cd next
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp .env.example .env      # DEEPSEEK_API_KEY、AGENT_INTERNAL_TOKEN、MODERATION_*
./venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8787
```

`chat-service`：

```bash
cd chat-service
npm install
cp .env.example .env      # JWT_SECRET 与主站一致；AGENT_INTERNAL_TOKEN 与 next 一致
node server.js
```

## 说明

- 本仓库是线上 AI 服务的公开镜像，每周由定时任务同步
- 密钥、数据库、用户记忆与向量模型不入库；人格档案与审核词表随仓库发布
- 角色人格与剧情设定属同人创作，与上游作品权利方无关

## 许可证

[MIT License](./LICENSE)，Copyright (c) 2026 yingmingruge。
