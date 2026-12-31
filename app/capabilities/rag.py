"""能力层：RAG 知识库构建与混合检索（向量 + BM25 + RRF 融合 + 重排）。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from rank_bm25 import BM25Okapi

from app.capabilities.embedding import embed, embed_dim
from app.capabilities.parser import SUPPORTED_SUFFIXES, parse_document
from app.config import BASE_DIR, settings
from app.data.db import get_conn
from app.data.vector_store import VectorStore
from app.infra.logging import get_logger

logger = get_logger(__name__)

DOMAIN_TERMS = (
    "血压", "高血压", "低压", "高压", "舒张压", "收缩压", "血糖", "糖尿病", "糖化", "胰岛素",
    "低血糖", "高血糖", "降压", "服药", "用药", "药物", "漏服", "随访", "转诊", "体检", "筛查",
    "饮食", "膳食", "食盐", "限盐", "控糖", "蔬菜", "水果", "运动", "散步", "身体活动", "体重", "BMI", "腰围",
    "眼底", "足部", "肾病", "急救", "120", "危急", "症状", "指南", "免责声明", "AI", "档案", "会话",
    "慢病", "健康", "血脂", "心率", "脉搏",
)

STOP_WORDS = re.compile(
    r"(请问|一下|可以|应该|需要|是不是|什么|怎么|如何|多少|哪些|是否|为什么|患者|人群|自己|今天|我的|我们|你们|这个|那个|的|了|吗|呢|啊|是|在|有|和|与|或|及|对|把|被|给|吗)"
)


def core_keywords(text: str) -> list[str]:
    """提取问题核心词：去除疑问词/虚词后取 2~4 字中文词块及其二元组。"""
    out: list[str] = []
    for seg in STOP_WORDS.split(text or ""):
        seg = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", seg)
        if len(seg) >= 2:
            out.append(seg[:4])
            out.extend(seg[i:i + 2] for i in range(len(seg) - 1))
        elif seg:
            out.append(seg)
    return list(dict.fromkeys(out))


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    doc_title: str
    source: str
    publisher: str
    year: str
    format: str
    license: str
    section: str
    content: str
    vector: list[float] = None  # type: ignore[assignment]


def semantic_split(text: str, chunk_size: int = 500, overlap: int = 80) -> list[tuple[str, str]]:
    """按标题层级语义切分，长段滑动窗口重叠切分，过短碎片合并。"""
    sections: list[tuple[str, str]] = []
    cur_title = "正文"
    buf: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^(#{1,4})\s+(.+)$", line.strip())
        if m:
            if buf:
                sections.append((cur_title, "\n".join(buf).strip()))
                buf = []
            cur_title = m.group(2).strip()
        else:
            if line.strip():
                buf.append(line.strip())
    if buf:
        sections.append((cur_title, "\n".join(buf).strip()))

    chunks: list[tuple[str, str]] = []
    for title, body in sections:
        if not body:
            continue
        if len(body) <= chunk_size:
            chunks.append((title, body))
            continue
        start = 0
        while start < len(body):
            end = min(start + chunk_size, len(body))
            part = body[start:end].strip()
            if len(part) >= 60:
                chunks.append((title, part))
            if end >= len(body):
                break
            start = end - overlap
    return chunks


def parse_frontmatter(content: str) -> tuple[dict[str, str], str]:
    """支持文档头部的 --- key: value --- 元数据块。"""
    meta: dict[str, str] = {}
    if not content.startswith("---"):
        return meta, content
    lines = content.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return meta, content
    for line in lines[1:end]:
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, "\n".join(lines[end + 1:]).strip()


def doc_id_of(path: Path) -> str:
    return hashlib.md5(path.name.encode("utf-8")).hexdigest()[:12]


class RAGService:
    def __init__(self, vector_store: VectorStore | None = None, corpus_dir: Path | None = None):
        self.vector_store = vector_store or VectorStore()
        self.corpus_dir = corpus_dir or BASE_DIR / "corpus"
        self.chunks: list[Chunk] = []
        self.bm25: BM25Okapi | None = None
        self.bm25_tokens: list[list[str]] = []
        self.embed_backend = "local"
        self._ready = False

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        t = re.sub(r"\s+", "", (text or "").lower())
        grams = [t[i:i + 2] for i in range(len(t) - 1)]
        return grams or [t]

    async def build_index(self, force: bool = False) -> int:
        """从 corpus/ 加载语料 -> 语义切分 -> 向量化 -> Qdrant/离线库写入 -> 构建 BM25。"""
        if self._ready and not force:
            return len(self.chunks)
        files = sorted(
            p for p in self.corpus_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
        )
        dim = await embed_dim()
        await self.vector_store.ensure_collection(dim)
        if force:
            await self.vector_store.clear()

        self.chunks = []
        points = []
        for path in files:
            raw = parse_document(path)
            meta, body = parse_frontmatter(raw)
            doc_id = meta.get("doc_id") or doc_id_of(path)
            title = meta.get("doc_title") or (path.stem)
            publisher = meta.get("publisher", "")
            year = meta.get("year", "")
            source = meta.get("source", path.name)
            lic = meta.get("license", "公开资料，仅用于教学演示")
            fmt = path.suffix.lstrip(".").lower()
            for idx, (section, content) in enumerate(semantic_split(body, settings.chunk_size, settings.chunk_overlap)):
                cid = f"{doc_id}-{idx:04d}"
                vec, backend = await embed(f"{title} {section} {content}")
                self.embed_backend = backend
                payload = {
                    "doc_id": doc_id, "doc_title": title, "source": source, "publisher": publisher,
                    "year": year, "format": fmt, "license": lic, "section": section,
                    "content": content, "kb_version": settings.kb_version,
                }
                self.chunks.append(Chunk(cid, doc_id, title, source, publisher, year, fmt, lic, section, content, vec))
                points.append({"id": cid, "vector": vec, "payload": payload})

        if points:
            await self.vector_store.upsert(points)
        if not self.chunks:
            # 向量库已有数据的场景：从离线 SQLite 回读（保证 compose 重启后不丢语料）
            async with get_conn() as conn:
                cur = await conn.execute("SELECT * FROM kb_chunk WHERE enabled = 1")
                for row in await cur.fetchall():
                    vec = json.loads(row["vector_json"]) if row["vector_json"] else [0.0] * dim
                    self.chunks.append(Chunk(
                        row["id"], row["doc_id"], row["doc_title"], row["source"],
                        row["publisher"] or "", row["year"] or "", row["format"], row["license"] or "",
                        row["section"] or "", row["content"], vec,
                    ))
        self.bm25_tokens = [self._tokenize(f"{c.doc_title} {c.section} {c.content}") for c in self.chunks]
        self.bm25 = BM25Okapi(self.bm25_tokens) if self.bm25_tokens else None
        self._ready = True
        logger.info("rag index built: chunks=%d, embed=%s, store=%s", len(self.chunks), self.embed_backend, self.vector_store.mode)
        return len(self.chunks)

    @staticmethod
    def _rrf(ranks: list[list[str]], k: int = 60) -> list[tuple[str, float]]:
        scores: dict[str, float] = {}
        for rank_list in ranks:
            for pos, cid in enumerate(rank_list, start=1):
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + pos)
        return sorted(scores.items(), key=lambda x: x[1], reverse=True)

    async def rank(
        self, query: str, mode: str = "hybrid_rerank", topn: int | None = None
    ) -> list[tuple[float, Chunk]]:
        """检索排序，支持消融对比：vector_only / bm25_only / hybrid / hybrid_rerank。"""
        await self.build_index()
        if not self.chunks:
            return []
        limit = topn or settings.rerank_topn
        by_id = {c.chunk_id: c for c in self.chunks}

        qvec, _ = await embed(query)
        vector_hits = await self.vector_store.search(qvec, min(settings.retrieve_vector_topk, len(self.chunks)))
        vec_ids = [h["id"] for h in vector_hits if h["id"] in by_id]

        bm25_scored: list[tuple[float, Chunk]] = []
        bm25_ids: list[str] = []
        if self.bm25:
            scores = self.bm25.get_scores(self._tokenize(query))
            order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
            bm25_ids = [self.chunks[i].chunk_id for i in order[:settings.retrieve_bm25_topk] if scores[i] > 0]
            bm25_scored = [(float(scores[i]), self.chunks[i]) for i in order[:limit] if scores[i] > 0]

        if mode == "vector_only":
            return [(float(h["score"]), by_id[h["id"]]) for h in vector_hits[:limit] if h["id"] in by_id]
        if mode == "bm25_only":
            return bm25_scored
        if not vec_ids and not bm25_ids:
            return []

        fused = self._rrf([vec_ids, bm25_ids], settings.rrf_k)
        if mode == "hybrid":
            return [(score, by_id[cid]) for cid, score in fused[:limit]]

        # 重排：RRF 分 + 核心词块覆盖率（去停用词）+ 字符覆盖率 + 数值命中加权
        q_chars = set(re.sub(r"\s+", "", query.lower()))
        q_nums = set(re.findall(r"\d+(?:\.\d+)?", query))
        q_core = core_keywords(query)
        bp_only = ("血压" in query or "高血压" in query) and not any(
            k in query for k in ("血糖", "糖尿病", "糖化", "胰岛素")
        )
        dm_only = any(k in query for k in ("血糖", "糖尿病", "糖化", "胰岛素", "低血糖")) and "血压" not in query
        reranked = []
        for cid, rrf_score in fused:
            c = by_id[cid]
            text = f"{c.doc_title} {c.section} {c.content}".lower()
            core_cov = sum(1 for k in q_core if k in text) / max(len(q_core), 1)
            coverage = len(q_chars & set(text)) / max(len(q_chars), 1)
            num_bonus = sum(1 for n in q_nums if n in text)
            # 领域实体互斥：仅问血压时抑制纯糖尿病主题片段，反之亦然（以标题/章节判定主题）
            head = f"{c.doc_title} {c.section}".lower()
            domain_bias = 0.0
            if bp_only and any(k in head for k in ("血糖", "糖尿病", "低血糖")) and "血压" not in head:
                domain_bias = -0.50
            elif dm_only and not any(k in head for k in ("血糖", "糖尿病", "低血糖")) and (
                "血压" in head or "高血压" in head
            ):
                domain_bias = -0.50
            # 权威指南优先于自编 FAQ（同等相关度下优先展示可溯源的一手依据）
            authority_bias = 0.15 if c.doc_id.startswith("G") else 0.0
            final = rrf_score * 6.0 + core_cov * 1.2 + coverage * 0.2 + num_bonus * 0.15 + domain_bias + authority_bias
            reranked.append((final, c))
        reranked.sort(key=lambda x: x[0], reverse=True)
        return reranked[:limit]

    async def retrieve(self, query: str) -> dict[str, object]:
        """混合检索 + RRF + 重排 + 阈值拒答。返回 citations 与上下文。"""
        if not any(term in query for term in DOMAIN_TERMS):
            return {"passed": False, "reason": "未命中慢病自我管理领域词，判定为超出服务范围", "citations": [], "context": ""}
        top = await self.rank(query, "hybrid_rerank", settings.rerank_topn)
        if not top:
            return {"passed": False, "reason": "无检索命中", "citations": [], "context": ""}

        best = top[0][0]
        # 重排分归一化到 0~1 后与阈值比较
        normalized_best = min(1.0, best / 1.6)
        if normalized_best < settings.relevance_threshold:
            return {"passed": False, "reason": "证据相关度低于阈值，触发拒答", "citations": [], "context": ""}
        # 核心词覆盖门槛：防止泛化用字（如「吃」「怎么」）导致域外问题误召回
        q_core = core_keywords(query)
        best_core = max(
            sum(1 for k in q_core if k in f"{c.doc_title} {c.section} {c.content}".lower()) / max(len(q_core), 1)
            for _, c in top
        )
        if best_core < settings.min_core_coverage:
            return {"passed": False, "reason": "核心词覆盖不足，判定为域外或证据不足，触发拒答", "citations": [], "context": ""}

        citations = []
        context_lines = []
        for i, (score, c) in enumerate(top, start=1):
            citations.append({
                "index": i, "doc_id": c.doc_id, "doc_title": c.doc_title, "publisher": c.publisher,
                "year": c.year, "source": c.source, "section": c.section, "format": c.format,
                "snippet": c.content[:220], "score": round(min(1.0, score / 1.6), 4), "license": c.license,
            })
            context_lines.append(f"[{i}] 《{c.doc_title}》（{c.publisher}，{c.year}）{c.section}：{c.content}")
        return {"passed": True, "citations": citations, "context": "\n\n".join(context_lines)}
