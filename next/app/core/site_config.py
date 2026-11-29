"""统一密钥来源：本服务只持有中转的下游 Key。

上游 Key（真正能调 DeepSeek 的那把）只在主站后台「模型」页维护，
由本机中转 /www/wwwroot/openfirefly-relay 读取；Agent 永远拿不到上游 Key。

- 下游 Key：site_config.relay_key_agent
- 中转地址：RELAY_BASE_URL（默认 http://127.0.0.1:3050/v1）
只读打开，30 秒缓存。
"""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Dict, List

from app.core.config import get_settings

logger = logging.getLogger(__name__)

TTL_SECONDS = 30.0
_cache: Dict[str, object] = {"at": 0.0, "targets": []}


def _load_relay_key() -> str:
    path = str(get_settings().site_db_file)
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = con.execute(
                "SELECT value FROM site_config WHERE key = 'relay_key_agent'"
            ).fetchone()
        finally:
            con.close()
        return (row[0] or "").strip() if row else ""
    except sqlite3.Error:
        logger.warning("读取中转下游密钥失败：%s", path)
        return ""


def get_chat_targets() -> List[Dict[str, str]]:
    now = time.monotonic()
    if now - float(_cache["at"]) < TTL_SECONDS:
        return list(_cache["targets"])  # type: ignore[arg-type]

    key = _load_relay_key()
    targets: List[Dict[str, str]] = []
    if key:
        targets.append(
            {
                "key": key,
                "base": get_settings().relay_base_url.rstrip("/"),
                "model": get_settings().deepseek_model,
                "role": "relay",
            }
        )
    _cache["at"] = now
    _cache["targets"] = targets
    return list(targets)
