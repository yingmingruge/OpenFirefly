"""内部接口：主站注册/注销时同步 Agent 用户目录；聊天中转调用 Agent 生成。

仅接受本机请求 + X-Internal-Token，令牌为空时直接关闭该接口。
注册只创建目录与 pending 身份，不自动发放可用令牌；令牌由管理员脚本 `bind` 发放。
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.provision import agent_user_id, deprovision_user, provision_user
from app.agent.service import AgentService, hash_agent_token
from app.core.config import get_settings
from app.core.security import enforce_rate_limit
from app.database.connection import get_session
from app.database.models import AgentToken

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/internal", tags=["internal"])
settings = get_settings()

EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _require_internal(request: Request, token_header: Optional[str]) -> None:
    host = (request.client.host if request.client else "") or ""
    if host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")
    expected = settings.agent_internal_token
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="internal disabled")
    if not token_header or not secrets.compare_digest(token_header, expected):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")


@router.post("/agent-users")
async def sync_agent_user(
    request: Request,
    payload: Dict[str, Any],
    x_internal_token: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    _require_internal(request, x_internal_token)

    action = str(payload.get("action") or "").strip()
    external_id = str(payload.get("external_id") or "").strip()
    if action not in {"create", "delete"}:
        raise HTTPException(status_code=422, detail="unsupported action")
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")

    user_id = agent_user_id(external_id)
    result = await session.execute(select(AgentToken).where(AgentToken.external_id == external_id))
    row = result.scalar_one_or_none()

    if action == "create":
        if row is None:
            row = AgentToken(
                user_id=user_id,
                label=f"site:{external_id}",
                token_hash=hash_agent_token(secrets.token_urlsafe(32)),
                token_hint="",
                status="pending",
                external_id=external_id,
            )
            session.add(row)
            await session.commit()
        created = provision_user(user_id)
        logger.info("agent user synced: external=%s user=%s status=%s", external_id, user_id, row.status)
        return {
            "ok": True,
            "user_id": user_id,
            "status": row.status,
            "dir": created["dir"],
            "files": created["files"],
        }

    if row is not None and row.status != "revoked":
        row.status = "revoked"
        await session.commit()
    removed = deprovision_user(user_id)
    logger.info("agent user removed: external=%s user=%s", external_id, user_id)
    return {"ok": True, "user_id": user_id, "removed": removed["removed"]}


def _sse(item: Dict[str, Any]) -> str:
    return "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"


@router.post("/agent/run")
async def internal_agent_run(
    request: Request,
    payload: Dict[str, Any],
    x_internal_token: Optional[str] = Header(default=None),
) -> StreamingResponse:
    """供本机聊天中转调用：按外部用户 ID 走 Agent 生成，事件以 SSE 下发。

    生成只经过 Agent（三条固定命令 + 用户记忆 + 总人格 + 总原作），
    调用方不接触模型密钥，也无法直接读写用户目录。
    """
    _require_internal(request, x_internal_token)
    if not settings.agent_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="agent disabled"
        )

    external_id = str(payload.get("external_id") or "").strip()
    message = str(payload.get("message") or "").strip()
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")
    if not message:
        raise HTTPException(status_code=422, detail="empty message")
    if len(message) > settings.agent_max_message_chars:
        raise HTTPException(status_code=413, detail="message too long")

    enforce_rate_limit(f"agent-internal:{external_id}", settings.agent_rate_limit_per_min)
    user_id = agent_user_id(external_id)

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for item in AgentService().run(user_id=user_id, message=message):
                yield _sse(item)
        except Exception:  # pragma: no cover - 兜底，不向调用方泄漏堆栈
            logger.exception("internal agent run failed external=%s", external_id)
            yield _sse({"type": "error", "code": "internal_error", "message": "服务内部错误"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
