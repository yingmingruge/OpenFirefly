"""会话管理接口：创建、列表、详情、删除、清空，全部按用户隔离。"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.conversation_manager import conversation_manager
from app.core.security import get_current_user
from app.database.connection import get_session
from app.database.models import Conversation, ConversationState, Memory, Message, User, utcnow
from app.schemas.chat import (
    MemoryCreate,
    MemoryOut,
    MemoryUpdate,
    MessageOut,
    SessionCreate,
    SessionDetail,
    SessionOut,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["sessions"])
settings = get_settings()


async def _owned(session: AsyncSession, user: User, conversation_id: str) -> Conversation:
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None or conversation.status != "active" or conversation.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "conversation_not_found", "message": "会话不存在或无权访问"},
        )
    return conversation


@router.post("/sessions", response_model=SessionOut, status_code=status.HTTP_201_CREATED)
async def create_session(
    payload: Optional[SessionCreate] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> SessionOut:
    total = await session.execute(
        select(func.count()).select_from(Conversation).where(
            Conversation.user_id == user.id, Conversation.status == "active"
        )
    )
    if int(total.scalar_one() or 0) >= settings.max_sessions_per_user:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "too_many_sessions", "message": "会话数量已达上限"},
        )
    title = (payload.title if payload and payload.title else "新的对话")[:80]
    conversation = Conversation(user_id=user.id, title=title, model=settings.deepseek_model)
    session.add(conversation)
    await session.commit()
    await session.refresh(conversation)
    return SessionOut(**{**conversation.__dict__, "message_count": 0})


@router.get("/sessions", response_model=List[SessionOut])
async def list_sessions(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[SessionOut]:
    counts = (
        select(Message.conversation_id, func.count().label("cnt"))
        .group_by(Message.conversation_id)
        .subquery()
    )
    result = await session.execute(
        select(Conversation, func.coalesce(counts.c.cnt, 0))
        .outerjoin(counts, counts.c.conversation_id == Conversation.id)
        .where(Conversation.user_id == user.id, Conversation.status == "active")
        .order_by(Conversation.updated_at.desc())
        .limit(settings.max_sessions_per_user)
    )
    items: List[SessionOut] = []
    for conversation, cnt in result.all():
        items.append(
            SessionOut(
                id=conversation.id,
                title=conversation.title,
                model=conversation.model,
                created_at=conversation.created_at,
                updated_at=conversation.updated_at,
                message_count=int(cnt or 0),
            )
        )
    return items


@router.get("/sessions/{conversation_id}", response_model=SessionDetail)
async def get_session_detail(
    conversation_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> SessionDetail:
    conversation = await _owned(session, user, conversation_id)
    result = await session.execute(
        select(Message)
        .where(Message.conversation_id == conversation.id)
        .order_by(Message.seq.asc())
        .limit(limit)
    )
    messages = [MessageOut.model_validate(m) for m in result.scalars().all()]
    count = await session.execute(
        select(func.count()).select_from(Message).where(Message.conversation_id == conversation.id)
    )
    state = await conversation_manager.get_state(session, conversation.id)
    return SessionDetail(
        session=SessionOut(
            id=conversation.id,
            title=conversation.title,
            model=conversation.model,
            created_at=conversation.created_at,
            updated_at=conversation.updated_at,
            message_count=int(count.scalar_one() or 0),
        ),
        messages=messages,
        state=state,
    )


@router.delete("/sessions/{conversation_id}")
async def delete_session(
    conversation_id: str,
    purge: bool = Query(default=False, description="true 时同时删除消息与关联记忆"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """删除规则：默认软删除会话并清除状态、解绑记忆；purge=true 硬删除消息与记忆。"""
    conversation = await _owned(session, user, conversation_id)
    conversation.status = "deleted"
    conversation.updated_at = utcnow()
    await session.execute(
        delete(ConversationState).where(ConversationState.conversation_id == conversation.id)
    )
    if purge:
        await session.execute(delete(Message).where(Message.conversation_id == conversation.id))
        await session.execute(delete(Memory).where(Memory.conversation_id == conversation.id))
    else:
        await session.execute(
            Memory.__table__.update()
            .where(Memory.conversation_id == conversation.id, Memory.user_id == user.id)
            .values(conversation_id=None)
        )
    await session.commit()
    return {"ok": True, "conversation_id": conversation.id, "purged": purge}


@router.delete("/sessions/{conversation_id}/messages")
async def clear_session(
    conversation_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    conversation = await _owned(session, user, conversation_id)
    await session.execute(delete(Message).where(Message.conversation_id == conversation.id))
    await conversation_manager.reset_state(session, conversation.id)
    conversation.updated_at = utcnow()
    await session.commit()
    return {"ok": True, "conversation_id": conversation.id, "cleared": True}


# ---------------- 记忆管理（用户可查看 / 纠正 / 删除） ----------------
@router.get("/memories", response_model=List[MemoryOut])
async def list_memories(
    category: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[MemoryOut]:
    from app.memory.memory_store import memory_store

    rows = await memory_store.list(session, user_id=user.id, category=category)
    return [MemoryOut.model_validate(r) for r in rows]


@router.post("/memories", response_model=MemoryOut, status_code=status.HTTP_201_CREATED)
async def add_memory(
    payload: MemoryCreate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> MemoryOut:
    from app.memory.memory_store import memory_store

    row = await memory_store.add(
        session,
        user_id=user.id,
        content=payload.content,
        category=payload.category,
        source_kind=payload.source_kind,
        source_note="user-provided",
        confidence=payload.confidence,
    )
    return MemoryOut.model_validate(row)


@router.patch("/memories/{memory_id}", response_model=MemoryOut)
async def update_memory(
    memory_id: str,
    payload: MemoryUpdate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> MemoryOut:
    from app.memory.memory_store import memory_store

    row = await memory_store.get(session, user_id=user.id, memory_id=memory_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "memory_not_found", "message": "记忆不存在"},
        )
    row = await memory_store.update(
        session, row, content=payload.content, category=payload.category, confidence=payload.confidence
    )
    return MemoryOut.model_validate(row)


@router.delete("/memories/{memory_id}")
async def delete_memory(
    memory_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    from app.memory.memory_store import memory_store

    row = await memory_store.get(session, user_id=user.id, memory_id=memory_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "memory_not_found", "message": "记忆不存在"},
        )
    await memory_store.delete(session, row)
    return {"ok": True, "memory_id": memory_id}
