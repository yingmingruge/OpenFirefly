# 功能清单（已完成 / 已验证 / 未实现）

更新时间：2026-11-15　版本：0.1.0

## A. 已实现且通过真实测试

| 模块 | 内容 | 证据 |
| --- | --- | --- |
| 模型调用层 | DeepSeek Chat Completions，流式与非流式，超时/重试/错误码映射 | 验收测试、异常路径测试 |
| 模型名称核实 | `/models` 接口返回 `deepseek-flash`、`deepseek-v4-pro`，当前使用 `deepseek-flash` | `scripts/check_model.py` |
| 人格引擎 | 独立 `data/persona/firefly_persona.md`，按 mtime 热加载 | 人格采样 5 组 |
| 上下文管理 | 12800 Token 预算、历史截断、系统提示独立、完整性校验 | 多轮测试（history 递增至 20 条消息） |
| 对话状态 | 话题、阶段、情绪、疑问、指代对象规则化维护 | 会话详情 `state` 字段 |
| 会话管理 | 新建/列表/详情/清空/删除，服务端持久化 | 验收测试 |
| 多用户隔离 | 匿名令牌 + SHA-256 摘要；跨用户读写删一律 404 | 验收测试 |
| SSE 流式 | `meta / delta / done / error` 事件 | 验收测试，52 个事件 |
| 安全 | Origin 白名单、CORS、安全响应头、错误脱敏 | 验收测试 |
| 限流 | 每用户 12 次/分钟；同一 IP 每小时 10 个令牌 | 验收测试（第 13 次起 429） |
| 输入限制 | 4000 字符上限、空消息拒绝 | 验收测试（413 / 422） |
| 费用控制 | 单日 2,000,000 Token 预算、输出上限、用量表 | `api_usage` 表、`/api/usage` |
| 记忆 | 分层存储（semantic/episodic/relationship/profile）、关键词检索、查看/纠正/删除 | 验收测试 |
| 进程守护 | systemd `Restart=always`，kill -9 后 3 秒自动恢复 | 崩溃恢复测试 |
| 日志轮转 | logrotate 按天、保留 14 天 | `logrotate -d` 校验 |
| 重启恢复 | 重启后会话、消息、状态、上下文均保留 | 重启测试（蓝闪蝶） |
| Agent 运行 | 自建循环：JSONL 装配 → 流式 function calling → NDJSON 输出；Bearer 令牌（只存 SHA-256） | 真实对话 4 轮、401 测试 |
| Agent 命令 | 只有 `story_search`/`memory_read`/`memory_write` 三条，代码写死，未知工具名拒绝 | 5 个非法工具名全部 `tool_not_allowed` |
| 本地向量检索 | bge-small-zh-v1.5 int8 ONNX（512 维，CPU），SQLite 存向量 + 余弦检索，关键词兜底 | 检索命中 0.58、嵌入 3 条 11ms、常驻约 100MB |
| 原作剧情库 | 固定路径共享只读（0444），导入工具切块建库；空库时明确说记不清 | 导入 1 块后真实问答引用到原文 |
| 用户记忆 | 每人独立 `memory.db`，增/改/删/近似去重；跨用户读写不可见 | A 记 2 条、B 读空、B 删 A 得 404 |
| 上下文压缩 | 超 40% 实用预算时压成事实写入 `shortterm.db`，此后只发短期记忆 | 阈值调低实测：8 条事实、后续轮次 `compacted=true` |
| Agent 用户文件生命周期 | 开户自动建 persona/guide/commands/memory.db/shortterm.db；注销整目录删除 | 创建/删除实测，主站 uid 10003 已建档 |
| Agent 注册绑定 | 主站注册/注销经内部接口同步（pending 身份 + 目录） | 真实注册/注销各 1 次 |
| Agent 防破甲 | 提示前置安全段；6 类注入拦截；归一化防变形；流式打码 | 5 组攻击拦截、零宽变形拦截、跨块无泄露 |

## B. 仅建立接口 / 尚未实现

| 模块 | 当前状态 |
| --- | --- |
| 记忆自动抽取 | `MemoryManager.extract_candidates()` 恒返回空列表，`MEMORY_AUTO_EXTRACT=false` |
| 记忆冲突检测 | 未实现 |
| 语义向量检索 | 未实现；`memories` / `knowledge_chunks` 已预留 embedding 字段 |
| 对话摘要模型 | `conversation_states.summary` 恒为 `null`；当前用规则摘要 |
| 原作知识库 RAG | `KNOWLEDGE_ENABLED=false`；检索接口存在但无审核语料，返回空 |
| 知识库导入/切分/BM25/Reranker | 未实现 |
| PostgreSQL / pgvector | 未安装，当前使用 SQLite；Schema 保持可迁移 |
| Redis | 未接入（第一版可选） |
| 前端页面 | 未开发；本期只交付后端与接口 |
| 用户账号体系 | 未接入主站登录，使用匿名令牌 |

## C. 尚未验证

- 高并发与压力测试（单 worker、2 核 2G 环境未做压测）
- 移动端真机界面（无前端页面，仅接口层 HTTPS 可用）
- 长时间（数天）运行下的内存与 WAL 增长趋势
- 上游服务故障（5xx / 超时）下的端到端体验：仅验证了错误码映射，未做真实故障注入
- 真实多用户大规模数据下的隔离与性能

## D. 已知风险

- `deepseek-flash` 为思考型模型，`reasoning_tokens` 与正文共用输出预算，
  已设置 512 下限规避空回复；若上游调整计费口径需复核。
- 人格档案为 v0.1 草稿，剧情细节未逐条对照官方文本。
- 单进程内存限流器在扩展为多 worker 后需改为 Redis 等共享存储。
- 现有站点把 API Key 明文存于业务表，建议后续轮换并改为密钥托管。
- 本地嵌入模型（bge-small-zh）对长梗、方言和专有名词的召回一般；语料量大时
  SQLite 全量点积会变慢（当前单用户记忆 < 500、语料数千块，实测毫秒级）。
- 原创剧情库为空时 `story_search` 只能返回"没有内容"，剧情问答会明显变弱，
  需要先导入语料才谈得上 RAG 效果。
- Agent 无沙箱、无 shell、无联网，攻击面仅剩模型输出与两条记忆命令；
  但模型仍可能把用户输入写进记忆，已用长度限制、近似去重与条数上限约束。
