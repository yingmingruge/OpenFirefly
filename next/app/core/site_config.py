"""统一密钥来源：直接读主站数据库。

聊天密钥只在后台「模型」页维护，这里按顺序给出调用目标：
1. 主力：`chat_default_model` 指向的 chat_models 行（密钥 / 地址 / 上游模型名，留空则用全局兜底配置）
2. 备用：全局兜底配置（site_config 的 chat_api_key / chat_api_url / chat_model）

翻译密钥（api_key_translate）由主站自己的接口读取，不经过本服务。
只读打开，30 秒缓存；后台改完最多半分钟生效，无需重启。
"""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Dict, List

from app.core.config import get_settings

logger = logging.getLogger(__name__)

TTL_SECONDS = 30.0
_SITE_KEYS = (
    "chat_default_model",
    "chat_api_url",
    "chat_api_key",
    "chat_model",
)

_cache: Dict[str, object] = {"at": 0.0, "targets": []}


def _connect():
    path = str(get_settings().site_db_file)
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)


def _load() -> List[Dict[str, str]]:
    cfg: Dict[str, str] = {}
    default_row = None
    try:
        con = _connect()
        try:
            rows = con.execute(
                "SELECT key, value FROM site_config WHERE key IN (?, ?, ?, ?)", _SITE_KEYS
            ).fetchall()
            cfg = {k: (v or "").strip() for k, v in rows}
            slug = cfg.get("chat_default_model", "")
            if slug:
                row = con.execute(
                    "SELECT api_url, api_key, upstream_model FROM chat_models WHERE slug = ?",
                    (slug,),
                ).fetchone()
                default_row = row
        finally:
            con.close()
    except sqlite3.Error:
        logger.warning("读取站点模型配置失败")
        return []

    global_url = cfg.get("chat_api_url", "")
    global_key = cfg.get("chat_api_key", "")
    global_model = cfg.get("chat_model", "") or get_settings().deepseek_model
    global_base = (global_url or get_settings().deepseek_base_url).rstrip("/")

    targets: List[Dict[str, str]] = []
    if default_row:
        api_url, api_key, upstream = default_row
        key = (api_key or "").strip() or global_key
        base = ((api_url or "").strip() or global_base).rstrip("/")
        model = (upstream or "").strip() or global_model
        if key:
            targets.append({"key": key, "base": base, "model": model, "role": "primary"})

    # 兜底：全局配置，且必须与主力不同（密钥或地址任一不同）
    if global_key:
        differs = not targets or targets[0]["key"] != global_key or targets[0]["base"] != global_base
        if differs:
            targets.append(
                {"key": global_key, "base": global_base, "model": global_model, "role": "fallback"}
            )
    return targets


def get_chat_targets() -> List[Dict[str, str]]:
    now = time.monotonic()
    if now - float(_cache["at"]) < TTL_SECONDS:
        return list(_cache["targets"])  # type: ignore[arg-type]
    targets = _load()
    _cache["at"] = now
    _cache["targets"] = targets
    return list(targets)
