"""身份、令牌与请求限流。

匿名身份方案：首次调用签发随机访问令牌（仅返回一次），服务端只保存
SHA-256 摘要；后续所有会话接口都必须携带该令牌，会话按 user_id 隔离。
"""
from __future__ import annotations

import hashlib
import secrets
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.database.connection import get_session
from app.database.models import User, utcnow

TOKEN_PREFIX = "ofn_"
settings = get_settings()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def create_anonymous_user(session: AsyncSession) -> Tuple[User, str]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    user = User(token_hash=hash_token(token), token_hint=token[-6:], kind="anonymous")
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user, token


def _extract_token(authorization: Optional[str], x_access_token: Optional[str]) -> Optional[str]:
    if authorization:
        parts = authorization.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return authorization.strip()
    if x_access_token:
        return x_access_token.strip()
    return None


async def get_current_user(
    authorization: Optional[str] = Header(default=None),
    x_access_token: Optional[str] = Header(default=None, alias="X-Access-Token"),
    session: AsyncSession = Depends(get_session),
) -> User:
    token = _extract_token(authorization, x_access_token)
    if not token or len(token) < 16:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "missing_token", "message": "缺少访问令牌"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    result = await session.execute(select(User).where(User.token_hash == hash_token(token)))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_token", "message": "访问令牌无效"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    user.last_seen_at = utcnow()
    await session.commit()
    return user


class SlidingWindowLimiter:
    """进程内滑动窗口限流（单 worker 部署下有效）。"""

    def __init__(self) -> None:
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    def check(self, key: str, limit: int, window: float = 60.0) -> Tuple[bool, int]:
        now = time.monotonic()
        q = self._hits[key]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            retry_after = int(window - (now - q[0])) + 1
            return False, max(retry_after, 1)
        q.append(now)
        # 防止键无限增长
        if len(self._hits) > 5000:
            for k in [k for k, v in self._hits.items() if not v]:
                self._hits.pop(k, None)
        return True, 0


limiter = SlidingWindowLimiter()


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(key: str, limit: int) -> None:
    ok, retry_after = limiter.check(key, limit)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "rate_limited", "message": "请求过于频繁，请稍后再试"},
            headers={"Retry-After": str(retry_after)},
        )
