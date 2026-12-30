"""数据层：向量库适配。

主路径：Qdrant REST（compose 拉起的独立向量库服务）。
降级路径：SQLite kb_chunk.vector_json + numpy 余弦相似度（网络异常或 Qdrant 不可用时自动切换，
对应开题指导 6.3「网络异常降级预案：切换本地模型或离线知识库」）。
"""
from __future__ import annotations

import json
from typing import Any

import httpx

from app.config import settings
from app.data.db import get_conn
from app.infra.logging import get_logger

logger = get_logger(__name__)


class VectorStore:
    def __init__(self, url: str | None = None, collection: str | None = None):
        self.url = (url or settings.qdrant_url).rstrip("/")
        self.collection = collection or settings.qdrant_collection
        self.mode = "qdrant"
        self._dim: int | None = None

    async def health(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"{self.url}/healthz")
                return {"status": "up" if r.status_code == 200 else "degraded", "mode": "qdrant"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("qdrant unavailable, fallback to local sqlite vector: %s", exc)
            return {"status": "degraded", "mode": "local", "reason": str(exc)}

    async def ensure_collection(self, dim: int) -> None:
        self._dim = dim
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                r = await client.get(f"{self.url}/collections/{self.collection}")
                if r.status_code == 200:
                    existing = r.json().get("result", {}).get("config", {}).get("params", {}).get("vector", {}).get("size")
                    if existing == dim:
                        self.mode = "qdrant"
                        return
                    # 维度变化时重建集合，避免切换 embedding 模型后写入失败
                    await client.delete(f"{self.url}/collections/{self.collection}")
                payload = {"vectors": {"size": dim, "distance": "Cosine"}}
                r = await client.put(f"{self.url}/collections/{self.collection}", json=payload)
                r.raise_for_status()
                self.mode = "qdrant"
        except Exception as exc:  # noqa: BLE001
            self.mode = "local"
            logger.warning("qdrant init failed -> local vector mode: %s", exc)

    async def upsert(self, points: list[dict[str, Any]]) -> None:
        """points: [{"id": str, "vector": list[float], "payload": {...}}]"""
        if not points:
            return
        if self.mode == "qdrant":
            try:
                body = {"points": [{"id": p["id"], "vector": p["vector"], "payload": p["payload"]} for p in points]}
                async with httpx.AsyncClient(timeout=8.0) as client:
                    r = await client.put(f"{self.url}/collections/{self.collection}/points?wait=true", json=body)
                    r.raise_for_status()
                    return
            except Exception as exc:  # noqa: BLE001
                self.mode = "local"
                logger.warning("qdrant upsert failed -> local: %s", exc)
        # 离线降级：落 SQLite
        async with get_conn() as conn:
            for p in points:
                pl = p["payload"]
                await conn.execute(
                    """INSERT OR REPLACE INTO kb_chunk
                       (id, doc_id, doc_title, source, publisher, year, format, license,
                        section, content, vector_json, kb_version, enabled)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                    (
                        p["id"], pl.get("doc_id", ""), pl.get("doc_title", ""), pl.get("source", ""),
                        pl.get("publisher", ""), str(pl.get("year", "")), pl.get("format", "md"),
                        pl.get("license", ""), pl.get("section", ""), pl.get("content", ""),
                        json.dumps(p["vector"]), pl.get("kb_version", settings.kb_version),
                    ),
                )
            await conn.commit()

    async def search(self, vector: list[float], topk: int) -> list[dict[str, Any]]:
        if self.mode == "qdrant":
            try:
                body = {"vector": vector, "limit": topk, "with_payload": True}
                async with httpx.AsyncClient(timeout=5.0) as client:
                    r = await client.post(f"{self.url}/collections/{self.collection}/points/search", json=body)
                    r.raise_for_status()
                    hits = []
                    for item in r.json().get("result", []):
                        hits.append({"id": str(item["id"]), "score": float(item["score"]), "payload": item.get("payload", {})})
                    return hits
            except Exception as exc:  # noqa: BLE001
                self.mode = "local"
                logger.warning("qdrant search failed -> local: %s", exc)
        return await self._local_search(vector, topk)

    async def _local_search(self, vector: list[float], topk: int) -> list[dict[str, Any]]:
        import numpy as np

        q = np.asarray(vector, dtype="float32")
        qn = float(np.linalg.norm(q)) or 1.0
        async with get_conn() as conn:
            cur = await conn.execute("SELECT * FROM kb_chunk WHERE enabled = 1 AND vector_json IS NOT NULL")
            rows = await cur.fetchall()
        hits = []
        for row in rows:
            try:
                v = np.asarray(json.loads(row["vector_json"]), dtype="float32")
                if v.shape != q.shape:
                    continue
                score = float(np.dot(q, v) / ((qn * float(np.linalg.norm(v))) or 1.0))
            except Exception:  # noqa: BLE001
                continue
            hits.append({
                "id": row["id"],
                "score": round(score, 4),
                "payload": {
                    "doc_id": row["doc_id"], "doc_title": row["doc_title"], "source": row["source"],
                    "publisher": row["publisher"], "year": row["year"], "format": row["format"],
                    "license": row["license"], "section": row["section"], "content": row["content"],
                    "kb_version": row["kb_version"],
                },
            })
        hits.sort(key=lambda x: x["score"], reverse=True)
        return hits[:topk]

    async def clear(self) -> None:
        if self.mode == "qdrant":
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.delete(f"{self.url}/collections/{self.collection}")
            except Exception:  # noqa: BLE001
                pass
        from app.data.db import init_db
        await init_db()
        async with get_conn() as conn:
            await conn.execute("DELETE FROM kb_chunk")
            await conn.commit()
