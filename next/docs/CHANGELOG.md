# 变更记录

## 2026-11-14 首次部署（v0.1.0）

### 新增（全部为新建，未覆盖任何已有文件）

| 路径 | 说明 |
| --- | --- |
| `/www/wwwroot/openfirefly-next/` | 新项目目录、虚拟环境、源码、数据 |
| `/www/wwwroot/openfirefly-next/.env` | 环境变量，权限 `600 www:www`，含模型密钥 |
| `/www/wwwroot/openfirefly-next/data/db/openfirefly_next.db` | 独立 SQLite 数据库 |
| `/www/wwwroot/openfirefly-next/data/persona/firefly_persona.md` | 人格档案 v0.1（待完善） |
| `/etc/systemd/system/openfirefly-next.service` | 进程守护，监听 127.0.0.1:8787 |
| `/etc/logrotate.d/openfirefly-next` | 日志按天轮转，保留 14 天 |

### 未修改

- Nginx 主配置与站点配置：0 处改动（`api.openfirefly.com.cn` 既有反代目标即为 8787）
- 现有站点 `/www/wwwroot/openfirefly.com.cn`：0 处改动
- 现有服务 `/www/wwwroot/api.openfirefly.com.cn/chat-service`（127.0.0.1:4000）：0 处改动，
  部署前后 PID 539167 未重启
- 既有数据库 `/var/lib/openfirefly/openfirefly.db`：只读查询配置，未写入
- 未安装系统级依赖；所有 Python 包仅装在项目 venv 内

### 复用的既有信息

- DeepSeek API Key：从现有站点配置读取后写入新项目 `.env`（权限 600），
  未修改原配置，未在日志或响应中出现
- 证书与 HTTPS：沿用 `api.openfirefly.com.cn` 既有 Let's Encrypt 证书

### 回滚方式

```bash
systemctl disable --now openfirefly-next
rm -f /etc/systemd/system/openfirefly-next.service /etc/logrotate.d/openfirefly-next
systemctl daemon-reload
# 项目目录按需保留或删除
```

回滚不影响现有站点、Nginx 配置与旧 chat-service。
