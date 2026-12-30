"""pytest 公共夹具：使用临时 SQLite，避免污染演示数据。"""
import pytest

from app.config import BASE_DIR, settings
from app.data.db import init_db
from app.data.vector_store import VectorStore
from app.capabilities.rag import RAGService
from app.orchestration.pipeline import Pipeline


@pytest.fixture
async def pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "qdrant_url", "http://127.0.0.1:1")  # 强制离线降级，保证测试不依赖外部服务
    await init_db()
    rag = RAGService(VectorStore("http://127.0.0.1:1", "test_collection"), BASE_DIR / "corpus")
    return Pipeline(rag)
