"""原作知识库检索接口。

第一版没有经过审核的原作语料，因此默认 disabled；检索返回空列表，
上下文组装不会注入任何未核实内容。结构与字段已为后续
PostgreSQL + pgvector + BM25 + Reranker 预留。
"""
from __future__ import annotations

from typing import Any, Dict, List

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.database.models import KnowledgeChunk, KnowledgeDocument


class KnowledgeRetriever:
    def __init__(self) -> None:
        self.settings = get_settings()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.knowledge_enabled)

    async def search(
        self,
        session: AsyncSession,
        *,
        query: str,
        limit: int = 4,
    ) -> List[Dict[str, str]]:
        if not self.enabled or not query.strip():
            return []
        # 当前仅有字符包含匹配的降级实现；未接入向量与 BM25
        result = await session.execute(
            select(KnowledgeChunk, KnowledgeDocument.title)
            .join(KnowledgeDocument, KnowledgeChunk.document_id == KnowledgeDocument.id)
            .where(KnowledgeDocument.status == "approved")
            .limit(200)
        )
        rows = result.all()
        hits: List[Dict[str, str]] = []
        for chunk, title in rows:
            if query[:4] and query[:4] in chunk.content:
                hits.append({"content": chunk.content[:400], "source": title})
            if len(hits) >= limit:
                break
        return hits

    async def stats(self, session: AsyncSession) -> Dict[str, Any]:
        docs = await session.execute(select(func.count()).select_from(KnowledgeDocument))
        chunks = await session.execute(select(func.count()).select_from(KnowledgeChunk))
        return {
            "enabled": self.enabled,
            "documents": int(docs.scalar_one() or 0),
            "chunks": int(chunks.scalar_one() or 0),
            "retrieval_backend": "none",
            "planned_backend": "postgresql+pgvector+bm25+reranker",
        }


knowledge_retriever = KnowledgeRetriever()
