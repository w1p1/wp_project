"""全局配置：全部来自环境变量，兼容无 .env 的一键冷启动。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass
class Settings:
    app_name: str = os.getenv("APP_NAME", "慢病健康管理问答助手（教学演示）")
    app_env: str = os.getenv("APP_ENV", "dev")
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    sqlite_path: str = os.getenv("SQLITE_PATH", str(BASE_DIR / "data" / "chronic_qa.db"))

    qdrant_url: str = os.getenv("QDRANT_URL", "http://127.0.0.1:6333")
    qdrant_collection: str = os.getenv("QDRANT_COLLECTION", "guideline_chunks")

    # cloud=OpenAI 兼容接口；local=离线确定性降级（零密钥、零外网）
    model_mode: str = os.getenv("MODEL_MODE", "local")
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "deepseek-chat")
    embedding_base_url: str = os.getenv("EMBEDDING_BASE_URL", "")
    embedding_api_key: str = os.getenv("EMBEDDING_API_KEY", "")
    embedding_model: str = os.getenv("EMBEDDING_MODEL", "")
    llm_timeout_seconds: float = _float("LLM_TIMEOUT_SECONDS", 8.0)
    llm_max_retries: int = _int("LLM_MAX_RETRIES", 1)

    chunk_size: int = _int("CHUNK_SIZE", 500)
    chunk_overlap: int = _int("CHUNK_OVERLAP", 80)
    retrieve_vector_topk: int = _int("RETRIEVE_VECTOR_TOPK", 20)
    retrieve_bm25_topk: int = _int("RETRIEVE_BM25_TOPK", 20)
    rrf_k: int = _int("RRF_K", 60)
    rerank_topn: int = _int("RERANK_TOPN", 5)
    relevance_threshold: float = _float("RELEVANCE_THRESHOLD", 0.35)
    min_core_coverage: float = _float("MIN_CORE_COVERAGE", 0.30)

    jwt_secret: str = os.getenv("JWT_SECRET", "change-me-in-production-must-be-random")
    jwt_expire_hours: int = _int("JWT_EXPIRE_HOURS", 24)
    login_max_failures: int = _int("LOGIN_MAX_FAILURES", 5)
    login_lock_minutes: int = _int("LOGIN_LOCK_MINUTES", 5)
    disclaimer: str = os.getenv(
        "DISCLAIMER",
        "本内容为AI生成的健康科普与自我管理参考，不构成诊断、处方或治疗建议；数据均为虚构演示数据。",
    )

    # 编排护栏上限
    max_steps: int = 6
    request_timeout_seconds: float = 15.0
    tool_timeout_seconds: float = 3.0
    session_window_minutes: int = 30

    prompt_version: str = "v1.2.0-day4"
    kb_version: str = "demo-2020-2022-day2"

    @property
    def cloud_llm_enabled(self) -> bool:
        return self.model_mode == "cloud" and bool(self.llm_api_key)

    @property
    def cloud_embedding_enabled(self) -> bool:
        return self.model_mode == "cloud" and bool(self.embedding_base_url and self.embedding_api_key)


settings = Settings()
