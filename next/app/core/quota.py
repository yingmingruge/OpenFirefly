"""每日用量配额：按用户统计 Agent 当天 token 消耗。

数据来自 agent_runs.meta_json 里的 usage.total_tokens（每次运行都会写），
达到 daily_token_budget 后直接拒绝，避免单个账号把额度跑穿。
"""
from __future__ import annotations

import logging
import sqlite3

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def daily_tokens_used(user_id: str) -> int:
    path = str(get_settings().db_file)
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = con.execute(
                "SELECT COALESCE(SUM(CAST(json_extract(meta_json, '$.usage.total_tokens') AS INTEGER)), 0) "
                "FROM agent_runs WHERE user_id = ? AND date(created_at) = date('now')",
                (user_id,),
            ).fetchone()
        finally:
            con.close()
        return int((row or [0])[0] or 0)
    except sqlite3.Error:
        logger.warning("统计每日用量失败：%s", path)
        return 0


def exceeded(user_id: str) -> bool:
    if get_settings().is_unlimited(user_id):
        return False
    budget = int(get_settings().daily_token_budget)
    return budget > 0 and daily_tokens_used(user_id) >= budget
