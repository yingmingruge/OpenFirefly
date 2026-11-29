"""健康检查：只暴露服务状态，不泄漏密钥、密码与内部路径。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import get_current_user
from app.database.connection import db_healthy, get_session, tokens_used_today
from app.database.models import ApiUsage, Message, User, utcnow
from app.knowledge.knowledge_manager import knowledge_retriever
from app.memory.memory_manager import memory_manager
from app.persona.persona_loader import persona_meta

router = APIRouter(prefix="/api", tags=["health"])
settings = get_settings()


@router.get("/health")
async def health(session: AsyncSession = Depends(get_session)) -> Dict[str, Any]:
    db_ok = await db_healthy()
    used_today = await tokens_used_today() if db_ok else 0
    last_error = None
    if db_ok:
        result = await session.execute(
            select(ApiUsage).where(ApiUsage.status != "ok").order_by(ApiUsage.created_at.desc()).limit(1)
        )
        row = result.scalar_one_or_none()
        if row:
            last_error = {
                "code": row.error_code,
                "at": row.created_at.isoformat(),
            }
    persona = persona_meta()
    knowledge = await knowledge_retriever.stats(session) if db_ok else {"enabled": False}
    total_messages = 0
    if db_ok:
        cnt = await session.execute(select(func.count()).select_from(Message))
        total_messages = int(cnt.scalar_one() or 0)

    from app.core.site_config import get_api_keys

    api_keys = get_api_keys()
    key_configured = bool(api_keys.get("api_key_chat"))

    return {
        "status": "ok" if db_ok and key_configured else "degraded",
        "service": settings.app_name,
        "version": settings.app_version,
        "time": datetime.now(timezone.utc).isoformat(),
        "checks": {
            "database": "ok" if db_ok else "error",
            "model_key_configured": key_configured,
            "fallback_key_configured": bool(api_keys.get("api_key_chat_fallback")),
        },
        "model": {
            "provider": settings.model_provider,
            "name": settings.deepseek_model,
            "max_output_tokens": settings.model_max_output_tokens,
            "timeout_seconds": settings.model_timeout_seconds,
        },
        "persona": persona,
        "memory": memory_manager.capabilities(),
        "knowledge": knowledge,
        "limits": {
            "context_budget_tokens": settings.context_budget_tokens,
            "max_message_chars": settings.max_message_chars,
            "rate_limit_per_minute": settings.rate_limit_per_minute,
            "daily_token_budget": settings.daily_token_budget,
            "tokens_used_today": used_today,
        },
        "stats": {"messages": total_messages},
        "last_error": last_error,
    }


@router.get("/usage")
async def my_usage(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """当前用户的用量与费用统计（按 UTC 自然日）。"""
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    result = await session.execute(
        select(
            func.count(ApiUsage.id),
            func.coalesce(func.sum(ApiUsage.prompt_tokens), 0),
            func.coalesce(func.sum(ApiUsage.completion_tokens), 0),
            func.coalesce(func.sum(ApiUsage.total_tokens), 0),
        ).where(ApiUsage.user_id == user.id, ApiUsage.created_at >= today)
    )
    requests, prompt_tokens, completion_tokens, total_tokens = result.one()
    result = await session.execute(
        select(func.count(ApiUsage.id)).where(
            ApiUsage.user_id == user.id, ApiUsage.created_at >= today, ApiUsage.status != "ok"
        )
    )
    failed = int(result.scalar_one() or 0)
    return {
        "date": today.date().isoformat(),
        "requests": int(requests or 0),
        "failed_requests": failed,
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "total_tokens": int(total_tokens or 0),
        "daily_token_budget": settings.daily_token_budget,
        "rate_limit_per_minute": settings.rate_limit_per_minute,
    }
