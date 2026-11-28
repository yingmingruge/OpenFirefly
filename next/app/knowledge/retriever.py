"""知识库检索器别名模块。

保留独立文件以满足模块划分：实际实现位于 knowledge_manager.KnowledgeRetriever，
后续接入 pgvector / BM25 / Reranker 时在此实现多路召回与重排。
"""
from app.knowledge.knowledge_manager import KnowledgeRetriever, knowledge_retriever

__all__ = ["KnowledgeRetriever", "knowledge_retriever"]
