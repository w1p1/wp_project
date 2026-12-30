"""能力层工具：把 RAG 检索封装为 Agent 可调用的知识库检索工具（指导 2.4 三要素拼装）。"""
from __future__ import annotations

from typing import Any

from app.capabilities.rag import RAGService


async def knowledge_search(query: str, rag: RAGService | None = None) -> dict[str, Any]:
    service = rag or RAGService()
    return await service.retrieve(query)
