"""记忆持久化层（Hybrid Memory 的数据基础）。

当前实现的是存储与关键词检索；语义向量检索与自动抽取尚未接入，
对应方法会显式返回"未实现"，不伪造能力。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Memory, utcnow

CATEGORIES = ("semantic", "episodic", "relationship", "profile")


class MemoryStore:
    async def add(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        content: str,
        category: str = "semantic",
        source_kind: str = "A",
        source_note: str = "",
        confidence: float = 0.6,
        conversation_id: Optional[str] = None,
    ) -> Memory:
        if category not in CATEGORIES:
            category = "semantic"
        if source_kind not in ("A", "B"):
            source_kind = "A"
        memory = Memory(
            user_id=user_id,
            conversation_id=conversation_id,
            category=category,
            content=content.strip()[:1000],
            source_kind=source_kind,
            source_note=source_note[:200],
            confidence=max(0.0, min(1.0, confidence)),
            status="active",
        )
        session.add(memory)
        await session.commit()
        await session.refresh(memory)
        return memory

    async def list(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        category: Optional[str] = None,
        include_deleted: bool = False,
        limit: int = 100,
    ) -> List[Memory]:
        stmt = select(Memory).where(Memory.user_id == user_id)
        if not include_deleted:
            stmt = stmt.where(Memory.status == "active")
        if category:
            stmt = stmt.where(Memory.category == category)
        stmt = stmt.order_by(Memory.updated_at.desc()).limit(limit)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def get(self, session: AsyncSession, *, user_id: str, memory_id: str) -> Optional[Memory]:
        result = await session.execute(
            select(Memory).where(Memory.id == memory_id, Memory.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def update(
        self,
        session: AsyncSession,
        memory: Memory,
        *,
        content: Optional[str] = None,
        category: Optional[str] = None,
        confidence: Optional[float] = None,
    ) -> Memory:
        if content is not None:
            memory.content = content.strip()[:1000]
        if category and category in CATEGORIES:
            memory.category = category
        if confidence is not None:
            memory.confidence = max(0.0, min(1.0, confidence))
        memory.updated_at = utcnow()
        await session.commit()
        await session.refresh(memory)
        return memory

    async def delete(self, session: AsyncSession, memory: Memory) -> None:
        memory.status = "deleted"
        memory.updated_at = utcnow()
        await session.commit()

    async def count(self, session: AsyncSession, user_id: str) -> int:
        result = await session.execute(
            select(func.count()).select_from(Memory).where(
                Memory.user_id == user_id, Memory.status == "active"
            )
        )
        return int(result.scalar_one() or 0)

    async def search(self, session: AsyncSession, *, user_id: str, query: str, limit: int = 6) -> List[Memory]:
        """关键词检索（语义向量检索尚未接入）。"""
        query = (query or "").strip()
        if not query:
            return []
        result = await session.execute(
            select(Memory)
            .where(Memory.user_id == user_id, Memory.status == "active")
            .order_by(Memory.confidence.desc(), Memory.updated_at.desc())
            .limit(200)
        )
        candidates = list(result.scalars().all())
        scored: List[tuple[int, Memory]] = []
        for memory in candidates:
            score = 0
            for token in set(_keywords(query)):
                if token and token in memory.content:
                    score += 1
            if score:
                scored.append((score, memory))
        scored.sort(key=lambda x: (x[0], x[1].confidence), reverse=True)
        return [m for _, m in scored[:limit]]


def _keywords(text: str) -> List[str]:
    """极简切词：中文按 2 字滑窗，英文按单词。"""
    import re

    tokens: List[str] = re.findall(r"[A-Za-z0-9]{2,}", text)
    cjk = re.findall(r"[\u4e00-\u9fff]+", text)
    for block in cjk:
        for i in range(len(block) - 1):
            tokens.append(block[i : i + 2])
    return tokens[:60]


memory_store = MemoryStore()
