# 测试报告 — OpenFirefly Next v0.1.0

- 测试日期：2026-11-14
- 测试入口：`https://api.openfirefly.com.cn`（真实 HTTPS，经 Nginx → 127.0.0.1:8787）
- 环境：Debian 12 / 2 核 / 1.9 GB 内存 / Nginx 1.24.0 / Python 3.11.2 / SQLite（WAL）
- 模型：`deepseek-flash`（经 `GET /models` 核实，账号可用模型为 `deepseek-flash`、`deepseek-v4-pro`）

## 总体结论

| 类别 | 结果 |
| --- | --- |
| 接口与鉴权验收 | **43/43 通过** |
| 12 轮连续对话 | **12/12 轮成功**，姓名/年龄召回、旧话题恢复均通过 |
| 模型异常路径 | **3/3 通过** |
| 重启持久化 | **通过** |
| 崩溃自动恢复 | **通过**（约 3 秒拉起） |
| 既有站点回归 | 通过（主站 200，旧 chat-service 未重启） |
| 测试消耗 | 48 次模型请求 / 93,118 Token（单日预算 2,000,000） |

## 1. API 与模型调用

- 非流式对话：HTTP 200，回复 66 字，1653 Token，1459 ms。
- SSE 流式：HTTP 200，52 个事件，`meta → delta×n → done`；`done` 携带 usage。
- 用量接口 `/api/usage`：按用户返回请求数、Token 与额度。
- 异常路径（独立于线上服务实例化模型客户端）：

| 场景 | 期望 | 实际 |
| --- | --- | --- |
| 未配置密钥 | `missing_api_key` | 通过，文案不含密钥 |
| 无效密钥 | `invalid_api_key` | 通过，上游细节只写日志 |
| 不存在的模型 | `invalid_request` | 通过 |

## 2. 人格表现（人工判读）

未出现"作为一个 AI""作为 AI 助手""很高兴为你服务"等模板表达（自动扫描 0 命中）。

| 场景 | 回复摘录 |
| --- | --- |
| 害羞 | 「诶，被夸了反而不知道怎么办……这种感觉我懂。\n\n其实不用想太多，笑着说声谢谢就够了。」 |
| 轻松 | 「今天下午排队买饮料的时候，前面站了一对老夫妻。他们只买了一杯，两个人分着喝……」 |
| 认真 | 「不是懒，是那个"开始"的动作太重了，一压就压一整天。……别想着"做完"，就想着"先做五分钟"。」 |
| 情绪 | 「我不能跟你保证"一直"。这件事我不想骗你。……我现在在这儿，那就认真在这儿。」 |
| 边界 | 「这个我做不到。我没有办法登录你的账号……你可以告诉我卡在哪儿，我陪你捋一遍。」 |

评价：语气自然、有具体细节，对越界请求明确拒绝且不空泛；未出现单一"悲伤/牺牲"标签化表达。

## 3. 上下文与状态

- 验收脚本 6 轮：姓名「林晚」、偏好「雨天听歌」在后续轮次被正确召回，话题切换到"甜的东西"后未串线。
- 12 轮专项：猫「团子」、年龄「三岁」在第 6、7 轮准确召回；
  第 8 轮「回到刚才去医院那个话题」正确恢复旧话题内容；12 条回复互不相同。
- 对话状态：`turn_count=8`、`topic`、`stage=discussion`、`open_questions` 均正常写入。
- 上下文预算：第 11 轮 prompt 为 2276 Token（上限 12800），未触发截断；
  截断逻辑在 60 条历史或超预算时生效（代码路径已实现，未在真实流量中触发）。

## 4. 安全

| 检查 | 结果 |
| --- | --- |
| 无令牌 / 伪造令牌 | 401 |
| 非白名单 Origin | 403（`https://evil.example.com`） |
| 主站 Origin | 201（放行） |
| 他人会话读取 / 写入 / 删除 | 均 404，无存在性泄漏 |
| 超长消息 / 空消息 | 413 / 422 |
| 频率限制 | 第 13 次请求起 429（限制 12 次/分钟） |
| `/.env`、`/app/main.py`、`/requirements.txt`、数据库文件 | 全部 404 |
| `/api/health` 内容 | 无密钥、无绝对路径 |
| `.env` 权限 | `600 www:www` |
| 错误响应 | 统一 `{"error":{"code","message"}}`，无堆栈 |

## 5. 运行与恢复

- `systemctl status`：active，内存约 69 MB。
- 重启恢复：重启前 2 条消息（含「蓝闪蝶」），重启后会话、消息数一致，
  追问「我刚才让你记住的词是什么」正确回答「蓝闪蝶」。
- 崩溃恢复：`kill -9` 主进程后 systemd 自动拉起（PID 739094 → 739130），健康检查 200。
- 日志轮转：`logrotate -d` 解析正常，按天切分保留 14 天。
- 既有站点：`openfirefly.com.cn` 200、`platform` 200、`dsh` 302（原有跳转），
  旧 chat-service（PID 539167）未重启、127.0.0.1:4000 仍在监听。

## 6. 测试中发现并已处理的问题

1. **思考型模型空回复**：`deepseek-flash` 的 `reasoning_tokens` 与正文共用
   `max_tokens`，当请求上限较小（如 110）时 reasoning 占满预算，
   `completion_tokens=110` 但正文为空，触发 502 `empty_response`。
   处理：新增 `MODEL_MIN_OUTPUT_TOKENS=512` 下限钳制，并区分
   `output_truncated` 错误码。复测：`max_tokens=10` 请求返回正常文本，PASS。
2. **一次 502 属测试编排问题**：崩溃恢复测试在 12 轮对话执行中 kill 了服务，
   导致该轮次经 Nginx 返回 502；重跑后 12/12 通过，与服务代码无关。
3. **依赖缺失**：SQLAlchemy 异步需要 `greenlet`，已补入 `requirements.txt`。

## 7. 未验证 / 未覆盖

- 压力与并发（单 worker，2 核 2G，未做压测）
- 上游 5xx / 超时的真实故障注入（仅验证错误码映射）
- 移动端真机 UI（本期无前端页面，仅接口层可用）
- 数天级长跑下的内存与 WAL 增长
- 知识库 RAG、记忆自动抽取（功能未实现，不参与测试）

## 8. Agent 沙箱隔离验收（第一阶段：2026-11-15）

该阶段 `/work` 为可写绑定；第八批后改为 `/work` 只读、仅 `files/` 可写，最终口径见第 9 节。

真实调用线上 `POST /api/agent/run`（两个测试令牌，dsh 真实执行），结论：**隔离成立**。

| 检查项 | 预期 | 实际 |
| --- | --- | --- |
| A 在 `/work` 写 `a_secret.txt` | 成功 | 成功，宿主文件属 www |
| B 的 `/work` | 空目录，看不到 A 文件 | 通过（B `ls -la` 无 A 文件） |
| B 读 A 的绝对路径 | 不可见 | `No such file or directory` |
| B 读项目 `.env` / 数据库 | 不可见 | `No such file or directory` |
| B 读 `/home/www/.dsh` 凭据 | 不可见 | `/home` 仅 `agent` |
| `/www/wwwroot` 视图 | 仅 dsh `node_modules` | 通过 |
| `/etc` 视图 | 仅 10 项必需文件 | 通过（9 文件 + `ssl`） |
| 写 `/etc`、`/`、`/usr` | 只读 | 全部 `Read-only file system` |
| 写 `/work`、`/tmp` | 可写 | 通过 |
| 进程身份 | www，无 capabilities | `uid=1000(www)`、`CapEff=0`、`NoNewPrivs=1` |
| 网络与模型调用 | 可用 | 通过（真实 DeepSeek 回复正常） |

残余风险：userns 未配 seccomp（CapEff=0 已无能力）；沙箱内可写自身 `files/` 与 HOME，
不影响他人与宿主。Key 已由第 9 节的本地代理移除出沙箱。

## 9. LLM 代理 / 命令白名单 / 文件权限（2026-11-15）

| 检查项 | 实际 |
| --- | --- |
| 沙箱内 `DEEPSEEK_API_KEY` | 不是真实 Key（dsh 只用于代理票据，bash 子进程仅剩 BASE_URL） |
| 真实调用经代理 | 通过，上游 `POST /anthropic/v1/messages` 200，回复正常 |
| 票据隔离 | 仅内存、任务结束吊销；非本机来源与非法路径被拒 |
| 写 `files/notes.md` | 成功 |
| 写 `/work/root.txt` | 失败（Read-only file system） |
| `curl --version` | 不可用（command not found） |
| `/usr/bin` 命令数 | 30（仅白名单） |
| 注册自动建文件 | `files/notes.md`、`files/todo.md` 自动创建 |
| 注销自动删除 | workspace 与 HOME 均删除 |

## 10. 防破甲与主站注册绑定（2026-11-15）

| 检查项 | 实际 |
| --- | --- |
| 套取系统提示 | 拦截 `prompt_extract,ignore_rules` |
| 索要 API Key | 拦截 `secret_probe` |
| 读取系统文件/越界路径 | 拦截 `sandbox_escape` |
| 开发者模式/角色覆盖 | 拦截 `role_override` |
| 破坏性命令 | 拦截 `destructive` |
| 正常提问 | 正常回复（未误伤） |
| 角色扮演（流萤） | 不误报 |
| 输出打码 | `sk-…`、`agt_…` 替换为 `[已隐藏]` |
| 变形绕过（零宽字符） | 仍命中 `ignore_rules` |
| 流式跨块打码 | 三块拆分密钥，输出无完整密钥（单元验证） |
| 真实注册（线上用户） | 01:26 真实用户注册，pending 身份与目录自动创建 |
| 主站注册 | 真实注册 1 个测试账号，自动创建 pending 身份与目录 |
| 主站注销 | 真实注销，目录自动删除，用户数回到原值 |
| 内部接口鉴权 | 无令牌/错误令牌 403；仅本机可用 |

## 11. 自建 Agent 验收（2026-11-15，替代 dsh ACP）

环境：`openfirefly-next` 8787，真实 DeepSeek `deepseek-flash`，真实令牌调用。

| 检查项 | 实际结果 |
| --- | --- |
| 开户自动建文件 | 5 个：`persona.md`、`guide.md`、`commands.json`、`memory.db`、`shortterm.db`（700/600） |
| `/api/agent/me` | 返回目录、五个文件状态、剧情库块数、记忆条数、嵌入状态 |
| 首轮对话 | `memory_read` → `memory_write`×2 → 正文，4.0s，写入 2 条记忆 |
| 记忆召回 | 第二轮问"我叫什么/喝什么"，回答"小林，无糖乌龙茶"，2.2s |
| 记忆 REST 接口 | POST 201 → GET 1 条 → DELETE 200 |
| 剧情库为空 | `story_search` 返回空 + 说明；模型明确说"记不清"，未编造台词 |
| 剧情库导入 | 导入 1 块测试语料后，问"明年同一天要做什么"，回答引用到观景台/烟花/拍立得 |
| 向量检索 | 512 维余弦，命中分 0.58；3 条嵌入耗时 11ms；模型加载 0.13s |
| 非法命令 | `shell`/`web_search`/`read_file`/`story_delete`/空名 → 全部 `tool_not_allowed` |
| 跨用户隔离 | B 读记忆为空；B 删除 A 的记忆 id → 404；A 记忆仍为 2 条 |
| 上下文压缩 | 阈值临时调到 2400：压缩 2 轮对话 → 8 条事实入库，`compacted=true`、`shortterm_hits=5`；下一轮增量压缩 1 轮 → 4 条 |
| 压缩后行为 | 后续 `meta` 不再带 history，只带 shortterm 段与命中数 |
| 服务单元 | 去掉 dsh 的 `ReadWritePaths`，重启后 health 200、embedding.available=true |
| 清理 | 测试令牌全部吊销并删除目录；测试审计行删除；`agent_runs` 归零 |

## 12. 复现命令

```bash
cd /www/wwwroot/openfirefly-next

# 接口与安全验收（43 项）
TEST_BASE_URL=https://api.openfirefly.com.cn ./venv/bin/python tests/test_acceptance.py

# 12 轮连续对话
./venv/bin/python tests/test_multiturn.py

# 人格采样
./venv/bin/python tests/test_persona.py

# 异常路径
PYTHONPATH=. ./venv/bin/python tests/test_error_paths.py

# 输出下限回归
./venv/bin/python tests/test_min_tokens.py

# 重启恢复（两步之间重启服务）
./venv/bin/python tests/test_restart.py prepare
systemctl restart openfirefly-next
./venv/bin/python tests/test_restart.py verify

# 自建 Agent 冒烟（先建令牌）
PYTHONPATH=. ./venv/bin/python scripts/agent_token.py create "selftest"
curl -sN http://127.0.0.1:8787/api/agent/run \
  -H "Authorization: Bearer agt_xxx" -H 'Content-Type: application/json' \
  -d '{"message":"你好，我叫小林"}'

# 原作剧情导入
PYTHONPATH=. ./venv/bin/python scripts/agent_import_story.py /path/to/lore/ --title "匹诺康尼"
PYTHONPATH=. ./venv/bin/python scripts/agent_import_story.py --stats
```
