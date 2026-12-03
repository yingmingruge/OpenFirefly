# OpenFirefly Next

流萤（Firefly）角色智能体后端。基于 DeepSeek API + 人格档案 + 对话状态 + 上下文预算，
不使用任何模型微调（无 LoRA / SFT）。

- 服务地址：`https://api.openfirefly.com.cn`（Nginx 反代 → `127.0.0.1:8787`）
- 运行方式：FastAPI + Uvicorn + systemd（单 worker）
- 数据存储：独立 SQLite（`data/db/openfirefly_next.db`），与现有站点数据库完全隔离

## 1. 目录结构

```
openfirefly-next/
├── app/
│   ├── main.py                     # 应用入口、CORS / Origin 限制、错误处理
│   ├── api/                        # auth / chat / sessions / health 路由
│   ├── core/                       # config、model_client、context_manager、
│   │                               # conversation_manager、security、tokens
│   ├── persona/persona_loader.py   # 人格档案加载（内容在 data/persona）
│   ├── memory/                     # 混合记忆存储与管理
│   ├── knowledge/                  # 原作知识库检索接口（未启用）
│   ├── database/                   # SQLAlchemy 模型与连接
│   ├── schemas/                    # 请求/响应模型
│   └── services/chat_service.py    # 编排：上下文 → 模型 → 落库 → 状态
├── data/
│   ├── persona/firefly_persona.md  # 人格档案（可直接编辑，免重启生效）
│   ├── db/                         # SQLite 数据库
│   └── logs/                       # 应用日志（按天轮转）
├── scripts/                        # run.sh、check_model.py
├── tests/                          # 验收测试
├── .env.example
└── requirements.txt
```

## 2. 部署与运维

```bash
# 启动 / 停止 / 重启 / 状态
systemctl start openfirefly-next
systemctl stop openfirefly-next
systemctl restart openfirefly-next
systemctl status openfirefly-next

# 查看日志
tail -f /www/wwwroot/openfirefly-next/data/logs/app.log
tail -f /www/wwwroot/openfirefly-next/data/logs/service.log

# 健康检查
curl -s https://api.openfirefly.com.cn/api/health
```

- 监听：`127.0.0.1:8787`（仅本机，公网入口由 Nginx 提供）
- Nginx：无需修改，`api.openfirefly.com.cn` 现有反代已指向 8787
- 进程守护：`Restart=always`，异常退出 3 秒后自动拉起
- 日志轮转：`/etc/logrotate.d/openfirefly-next`，按天切分保留 14 天

### 环境变量

密钥只存在于 `/www/wwwroot/openfirefly-next/.env`（权限 600，属主 www），
通过 `DEEPSEEK_API_KEY` 注入，不写入代码、不返回给浏览器、不进入日志。
模板见 `.env.example`。

修改 `.env` 或人格档案后的生效方式：

```bash
systemctl restart openfirefly-next   # 修改 .env 后
# 人格档案修改无需重启（按文件 mtime 自动重新加载）
```

## 3. 已有站点隔离说明

- 现有站点与 `chat-service`（Node，127.0.0.1:4000）**未做任何修改**
- 本服务使用独立目录、独立虚拟环境、独立数据库
- Nginx 配置未改动：新服务直接占用既有反代目标端口 8787
- API Key 由现有站点配置复用（仅写入本服务 .env，权限 600）

## 3.1 Agent 接口（自建，三条固定命令）

- 入口：`POST /api/agent/run`，Bearer 令牌，返回 NDJSON 流（`meta`/`delta`/`tool`/`usage`/`done`/`error`）
- **只有三条命令**，写死在 `app/agent/tools.py`，模型无法新增、改名或调用其它工具：
  - `story_search`：读取原作剧情向量库（所有用户共享、只读）
  - `memory_read`：读取当前用户记忆
  - `memory_write`：新增/修改/删除当前用户记忆
  其它工具名一律返回 `tool_not_allowed`，不执行、不透传
- **没有 shell、没有联网、没有文件读写**：进程内只做 SQLite 向量检索与模型调用
- **请求装配（JSONL）**：每次请求按行组装为
  `使用指南 → 人格信息 → 可使用的命令 → 短期记忆或对话上下文 → 用户这句话`，
  再合并成模型 `messages`；工具定义随请求下发（function calling）
- **本地嵌入**：`bge-small-zh-v1.5` int8 ONNX（`onnxruntime` + `tokenizers`），
  512 维、单条约 3~5ms、常驻约 100MB，不出网、无额外费用；
  模型文件缺失时明确返回 `embedding_unavailable` 并降级为关键词检索，不伪造向量结果
- **上下文压缩**：估算 token 超过 `AGENT_MODEL_WINDOW × AGENT_CONTEXT_RATIO`
  （默认 131072 × 0.4 ≈ 52.4K）时，请求模型把历史压成事实写进该用户
  `shortterm.db`；此后不再发送原始历史，只用短期记忆检索结果；
  新增对话再次超过阈值时继续压缩增量
- **目录布局**（固定位置，服务端决定，客户端不可指定）：

  ```
  data/agent/
    story/story.db                  原作剧情向量库（0444，只读）
    models/bge-small-zh-v1.5/       本地嵌入模型
    guide.md                        使用指南（共享，所有用户同一份）
    commands.json                   可用命令清单（共享，由代码生成）
    users/<user_id>/
      memory.db                     用户记忆向量库
      shortterm.db                  短期记忆向量库
  ```

  人格档案全局唯一（`data/persona/firefly_persona.md`），指南与命令清单也各只有一份；
  三者都不放进用户目录。开户（`scripts/agent_token.py create|bind`、主站注册同步）
  自动创建用户目录下这两个记忆库；注销（`revoke`、主站注销同步）自动删除整个用户目录，
  数据库审计记录保留
- **额度**：注册赠送 20 万 token、每日登录领取 5 万（东八区，一天一次，上限 100 万）；
  平台 Key 按用量扣费，命中 DeepSeek 前缀缓存的输入按 0.1 折算；余额为 0 返回
  `insufficient_quota` 并提示领取。流水在 `agent_wallets` / `agent_wallet_ledger`，
  每日领取在 `agent_daily_claims`（主键去重）
- **用户自填 Key**：仅支持 DeepSeek，`sk-` 开头校验；用 `WALLET_KEY_SECRET` 派生密钥做
  HMAC-CTR 加密后存 `agent_user_keys`，接口只回 `...abcd`；使用时直连官方地址，
  不扣平台额度，鉴权失败也不回落到平台 Key；密文损坏（密钥被轮换）时返回
  `user_key_invalid` 并禁用该记录，不静默扣平台额度
- 旧每日上限 `DAILY_TOKEN_BUDGET` 只约束平台 Key 用户，自填 Key 用户不受限；
  注册赠送同样受 `WALLET_MAX_BALANCE` 封顶
- **防破甲**：输入先做 NFKC + 去零宽归一化，再拦截套取提示词、忽略规则、角色覆盖、
  密钥探测、越狱、破坏性命令（命中返回 `agent_prompt_blocked`，不调模型）；
  输出侧对流式分块做密钥/令牌打码，跨 chunk 拆分也不会漏出
- 限流：每令牌 `AGENT_RATE_LIMIT_PER_MIN`（默认 12 次/分钟）；并发上限 `AGENT_MAX_CONCURRENCY`
- 服务单元：`ProtectSystem=full`、`PrivateTmp=true`、`ProtectHome=read-only`，
  `ReadWritePaths` 只放开本项目 `data`

## 4. 接口

详见 [`docs/API.md`](docs/API.md)。

## 5. 测试

```bash
cd /www/wwwroot/openfirefly-next
TEST_BASE_URL=https://api.openfirefly.com.cn ./venv/bin/python tests/test_acceptance.py
```

结果写入 `tests/last_run.json`，报告见 `docs/TEST_REPORT.md`。

## 6. 当前能力边界

- 已实现：人格注入、上下文预算与截断、会话与消息持久化、SSE 流式、
  用户隔离、限流、费用上限；Agent 侧的三条固定命令、本地向量检索、
  用户记忆读写、上下文自动压缩、每用户文件生命周期。
- 原作剧情库**当前为空**（服务器上没有任何经审核的原作语料）。
  导入方式：`scripts/agent_import_story.py <文件或目录>`，导入后
  `story_search` 才会返回内容；库里没有内容时 Agent 会明确说记不清，不会编造。
- 未实现：记忆自动抽取、冲突检测、对话摘要的定期归档、后台编辑人格/指南文案
  （人格与指南以文件为准，后台不再提供这些文字的编辑入口）。
- 人格档案为 v0.1 草稿，剧情细节尚未逐条对照官方文本审核。
