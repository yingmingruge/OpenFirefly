"""匿名身份签发。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import client_ip, create_anonymous_user, enforce_rate_limit, limiter
from app.database.connection import get_session
from app.schemas.chat import AnonymousIdentity

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/anonymous", response_model=AnonymousIdentity, status_code=status.HTTP_201_CREATED)
async def issue_anonymous_identity(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> AnonymousIdentity:
    ip = client_ip(request)
    # 限制同一 IP 的令牌签发频率，避免刷号占用存储
    ok, retry_after = limiter.check(f"auth:{ip}", 10, window=3600)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "rate_limited", "message": "令牌签发过于频繁，请稍后再试"},
            headers={"Retry-After": str(retry_after)},
        )
    user, token = await create_anonymous_user(session)
    return AnonymousIdentity(user_id=user.id, access_token=token, token_hint=user.token_hint)
