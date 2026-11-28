"""混合记忆管理（Hybrid Memory 门面）。

分层设计：
- 短期记忆：当前会话的最近消息（由 context_manager 直接使用）
- 语义记忆：用户稳定的偏好与事实（category=semantic/profile）
- 情节记忆：发生过的具体事件（category=episodic）
- 关系状态：关系进展与称呼习惯（category=relationship）

已实现：分层存储、关键词检索、查看/纠正/删除。
未实现：自动抽取、冲突检测、语义向量召回（接口已留，调用会返回明确状态）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.memory.memory_store import memory_store

logger = logging.getLogger(__name__)


class MemoryManager:
    def __init__(self) -> None:
        self.settings = get_settings()

    @property
    def auto_extract_enabled(self) -> bool:
        return bool(self.settings.memory_auto_extract)

    async def retrieve(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        query: str,
        limit: int = 6,
    ) -> List[Dict[str, str]]:
        """取与当前消息相关的记忆，供上下文组装使用。"""
        memories = await memory_store.search(session, user_id=user_id, query=query, limit=limit)
        return [
            {
                "content": m.content,
                "category": m.category,
                "source_kind": m.source_kind,
                "confidence": str(m.confidence),
            }
            for m in memories
        ]

    async def extract_candidates(
        self, *, user_message: str, assistant_message: str
    ) -> List[Dict[str, Any]]:
        """自动抽取长期记忆——尚未实现，返回空列表并记录一次命中。

        不返回任何伪造的"提取结果"；等功能上线前由用户手动添加记忆。
        """
        logger.debug("memory auto-extract not implemented; skipped")
        return []

    def capabilities(self) -> Dict[str, Any]:
        return {
            "storage": True,
            "layered_categories": list(("semantic", "episodic", "relationship", "profile")),
            "keyword_retrieval": True,
            "vector_retrieval": False,
            "auto_extract": False,
            "conflict_detection": False,
            "user_manageable": True,
        }


memory_manager = MemoryManager()
