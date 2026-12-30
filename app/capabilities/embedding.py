"""能力层：向量化适配。

cloud：OpenAI 兼容 /embeddings；local：确定性特征哈希（256维，零密钥零外网，用于离线降级演示）。
"""
from __future__ import annotations

import hashlib
import math
import re

import httpx
import numpy as np

from app.config import settings
from app.infra.logging import get_logger

logger = get_logger(__name__)
LOCAL_DIM = 256
TOKEN_RE = re.compile(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]")


def _features(text: str) -> list[str]:
    t = (text or "").lower()
    feats: list[str] = []
    for part in TOKEN_RE.findall(t):
        if re.match(r"[a-zA-Z0-9]", part):
            feats.append("w:" + part)
            continue
        # 中文单字 + 二元组 + 三元组，兼顾关键词与短语匹配
        feats.append("c:" + part)
        for n in (2, 3):
            for i in range(len(part) - n + 1):
                feats.append(f"g{n}:" + part[i:i + n])
    return feats


def local_embed(text: str, dim: int = LOCAL_DIM) -> list[float]:
    vec = np.zeros(dim, dtype="float32")
    for feat in _features(text):
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign
    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec /= norm
    return [round(float(x), 6) for x in vec]


async def embed(text: str) -> tuple[list[float], str]:
    """返回向量与实际使用的后端名称（cloud / local）。"""
    if settings.cloud_embedding_enabled:
        try:
            async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
                r = await client.post(
                    f"{settings.embedding_base_url.rstrip('/')}/embeddings",
                    headers={"Authorization": f"Bearer {settings.embedding_api_key}"},
                    json={"model": settings.embedding_model, "input": text[:8000]},
                )
                r.raise_for_status()
                vec = r.json()["data"][0]["embedding"]
                return [float(x) for x in vec], "cloud"
        except Exception as exc:  # noqa: BLE001
            logger.warning("cloud embedding failed -> local fallback: %s", exc)
    return local_embed(text), "local"


async def embed_dim() -> int:
    vec, _ = await embed("维度探测")
    return len(vec)
