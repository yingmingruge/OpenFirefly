"""集中配置：全部可变参数从环境变量 / .env 读取，代码中不出现密钥明文。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 基础
    app_name: str = "OpenFirefly Next"
    app_version: str = "0.1.0"
    environment: str = "production"
    host: str = "127.0.0.1"
    port: int = 8787
    log_level: str = "INFO"

    # 模型调用层
    deepseek_api_key: str = ""
    # 兜底密钥：主力密钥鉴权/余额/网络异常时自动切换（留空则不启用）
    deepseek_api_key_fallback: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    # 兜底接口地址（留空沿用主地址）
    deepseek_base_url_fallback: str = ""
    deepseek_model: str = "deepseek-chat"
    model_provider: str = "deepseek"
    model_temperature: float = 0.85
    model_timeout_seconds: float = 60.0
    model_max_retries: int = 1
    model_max_output_tokens: int = 800
    # deepseek-flash 为思考型模型：reasoning_tokens 与正文共用 max_tokens，
    # 预算过小会出现"只思考不输出"，因此设置输出下限。
    model_min_output_tokens: int = 512

    # 上下文管理
    context_budget_tokens: int = 12800
    history_max_messages: int = 60
    persona_max_chars: int = 12000

    # 请求与费用限制
    max_message_chars: int = 4000
    rate_limit_per_minute: int = 12
    daily_token_budget: int = 2_000_000
    max_sessions_per_user: int = 50
    session_message_limit: int = 400

    # 跨域：仅允许主站页面调用
    allowed_origins: str = "https://openfirefly.com.cn,https://www.openfirefly.com.cn"

    # 存储路径
    database_path: str = ""
    persona_path: str = ""
    # 主站数据库：中转下游密钥存放在它的 site_config 里
    site_db_path: str = ""
    # 本机中转地址（Agent 只访问这里，拿不到上游 Key）
    relay_base_url: str = "http://127.0.0.1:3050/v1"

    # 功能开关（未实现的模块保持关闭，避免伪造能力）
    knowledge_enabled: bool = False
    memory_auto_extract: bool = False

    # ===== Agent（自建，仅三条固定命令，无 shell / 无联网）=====
    agent_enabled: bool = True
    # 数据根目录：每个用户在此有独立目录（memory.db/shortterm.db），共享文件在根目录
    agent_data_dir: str = ""
    agent_story_dir: str = ""
    agent_embedding_dir: str = ""
    # 上下文预算：超过 ratio 比例即压缩；此处用"实用预算"而非模型物理上限
    agent_model_window: int = 131072
    agent_context_ratio: float = 0.4
    agent_history_turns: int = 12
    agent_max_steps: int = 3
    agent_memory_topk: int = 6
    agent_story_topk: int = 6
    agent_shortterm_topk: int = 5
    agent_memory_max_items: int = 500
    agent_timeout_seconds: float = 120.0
    agent_max_concurrency: int = 2
    agent_max_message_chars: int = 8000
    agent_rate_limit_per_min: int = 12
    # 主站注册/注销同步用的内部令牌（仅本机调用）
    agent_internal_token: str = ""

    # ===== 额度（按 token 计）=====
    wallet_enabled: bool = True
    # 注册赠送 / 每日登录领取 / 余额上限
    wallet_register_grant: int = 200_000
    wallet_daily_claim: int = 50_000
    wallet_max_balance: int = 1_000_000
    # 命中 DeepSeek 前缀缓存的输入按此比例计费（缓存单价约 1/10）
    wallet_cache_hit_discount: float = 0.1
    # 用户自填 Key 的加密密钥（留空则用内部令牌派生）
    wallet_key_secret: str = ""
    # 不限额账号（Agent user_id，agu_ 前缀，逗号分隔）：不扣余额、不受每日配额限制
    unlimited_user_ids: str = ""

    # ===== 内容审核 =====
    moderation_enabled: bool = True
    # 词表文件：每行一个词，# 开头为注释；改文件即热加载
    moderation_words_path: str = ""
    # 输入命中前的统一拒绝文案
    moderation_block_reply: str = "这个问题我不能回应，我们聊点别的吧。"

    @property
    def db_file(self) -> Path:
        return Path(self.database_path) if self.database_path else DATA_DIR / "db" / "openfirefly_next.db"

    @property
    def persona_file(self) -> Path:
        return Path(self.persona_path) if self.persona_path else DATA_DIR / "persona" / "firefly_persona.md"

    @property
    def agent_root(self) -> Path:
        return Path(self.agent_data_dir) if self.agent_data_dir else DATA_DIR / "agent"

    @property
    def agent_story_root(self) -> Path:
        return Path(self.agent_story_dir) if self.agent_story_dir else self.agent_root / "story"

    @property
    def agent_embedding_path(self) -> Path:
        if self.agent_embedding_dir:
            return Path(self.agent_embedding_dir)
        return self.agent_root / "models" / "bge-small-zh-v1.5"

    @property
    def site_db_file(self) -> Path:
        if self.site_db_path:
            return Path(self.site_db_path)
        return Path("/var/lib/openfirefly/openfirefly.db")

    @property
    def moderation_words_file(self) -> Path:
        if self.moderation_words_path:
            return Path(self.moderation_words_path)
        return DATA_DIR / "moderation" / "blocked.txt"

    @property
    def unlimited_ids(self) -> set[str]:
        return {x.strip() for x in self.unlimited_user_ids.split(",") if x.strip()}

    def is_unlimited(self, user_id: str) -> bool:
        return str(user_id or "") in self.unlimited_ids

    @property
    def origins(self) -> List[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def has_api_key(self) -> bool:
        return bool(self.deepseek_api_key.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
