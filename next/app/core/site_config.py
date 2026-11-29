"""统一密钥来源：直接读主站数据库 site_config。

后台「站点设置」里维护三把密钥（明文），这里是唯一的读取入口：
- api_key_chat            聊天主力
- api_key_chat_fallback   聊天兜底
翻译用的 api_key_translate 由主站自己的接口读取，不经过本服务。

只读打开，30 秒缓存；后台改完最多半分钟生效，无需重启。
"""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Dict

from app.core.config import get_settings

logger = logging.getLogger(__name__)

TTL_SECONDS = 30.0
KEYS = ("api_key_chat", "api_key_chat_fallback")

_cache: Dict[str, object] = {"at": 0.0, "data": {}}


def get_api_keys() -> Dict[str, str]:
    """返回 {api_key_chat: str, api_key_chat_fallback: str}；读不到时返回空值。"""
    now = time.monotonic()
    if now - float(_cache["at"]) < TTL_SECONDS:
        return dict(_cache["data"])  # type: ignore[arg-type]

    data: Dict[str, str] = {}
    path = str(get_settings().site_db_file)
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = con.execute(
                "SELECT key, value FROM site_config WHERE key IN (?, ?)", KEYS
            ).fetchall()
        finally:
            con.close()
        for key, value in rows:
            data[key] = (value or "").strip()
    except sqlite3.Error:
        logger.warning("读取站点配置失败：%s", path)

    _cache["at"] = now
    _cache["data"] = data
    return dict(data)
