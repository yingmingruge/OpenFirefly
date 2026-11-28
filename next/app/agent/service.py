"""Agent 服务门面：令牌鉴权 + 运行入口。

真正的对话循环在 `app/agent/runner.py`；这里只保留鉴权、令牌工具函数
和对外的稳定接口（供 API 层与脚本调用）。
"""
from __future__ import annotations

import hashlib
import secrets
from typing import Any, AsyncIterator, Dict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.paths import workspace_name_for
from app.agent.runner import AgentError, AgentRunner
from app.core.config import get_settings
from app.database.models import AgentToken

TOKEN_PREFIX = "agt_"

__all__ = [
    "AgentError",
    "AgentService",
    "TOKEN_PREFIX",
    "hash_agent_token",
    "lookup_agent_token",
    "new_agent_token",
    "workspace_name_for",
]


def hash_agent_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_agent_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


async def lookup_agent_token(session: AsyncSession, token: str) -> AgentToken | None:
    if not token or not token.startswith(TOKEN_PREFIX):
        return None
    result = await session.execute(
        select(AgentToken).where(
            AgentToken.token_hash == hash_agent_token(token), AgentToken.status == "active"
        )
    )
    return result.scalar_one_or_none()


class AgentService:
    """保持旧调用方式不变：service.run(user_id=..., message=...)。"""

    def __init__(self) -> None:
        self._runner = AgentRunner()

    async def run(self, *, user_id: str, message: str) -> AsyncIterator[Dict[str, Any]]:
        async for event in self._runner.run(user_id=user_id, message=message):
            yield event
