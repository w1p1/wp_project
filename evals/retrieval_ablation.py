"""第2天检索评测：30 条标注期望引用片段的问答集 + 混合检索/重排消融对比 + 10 问抽样。"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.capabilities.rag import RAGService
from app.config import BASE_DIR, settings
from app.data.vector_store import VectorStore

MODES = [
    ("vector_only", "仅向量检索"),
    ("bm25_only", "仅 BM25 检索"),
    ("hybrid", "向量+BM25+RRF 融合（无重排）"),
    ("hybrid_rerank", "向量+BM25+RRF+重排（生产配置）"),
]


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s).replace("～", "~").replace("≥", ">=")


def is_hit(chunk, item: dict) -> bool:
    text = _norm(f"{chunk.doc_title} {chunk.section} {chunk.content}")
    return chunk.doc_id in item["expected_doc_ids"] and _norm(item["expected_snippet"]) in text


async def main() -> None:
    # 使用本地离线向量后端跑消融，保证无外部服务也可复现
    store = VectorStore("http://127.0.0.1:1", "ablation")
    rag = RAGService(store, BASE_DIR / "corpus")
    n_chunks = await rag.build_index(force=True)
    cases = json.loads((BASE_DIR / "evals" / "test_qa_30.json").read_text(encoding="utf-8"))

    summary = {}
    detail = {}
    for mode, label in MODES:
        hits5 = 0
        hits1 = 0
        rr = 0.0
        rows = []
        for item in cases:
            ranked = await rag.rank(item["question"], mode=mode, topn=5)
            rank_hit = next((i + 1 for i, (_, c) in enumerate(ranked) if is_hit(c, item)), None)
            ok = rank_hit is not None
            hits5 += int(ok)
            hits1 += int(rank_hit == 1)
            if rank_hit:
                rr += 1.0 / rank_hit
            rows.append({
                "id": item["id"], "question": item["question"], "hit": ok, "rank": rank_hit,
                "top_doc_ids": [c.doc_id for _, c in ranked[:3]],
            })
        summary[mode] = {
            "label": label,
            "hit_at_5": round(hits5 / len(cases) * 100, 2),
            "hit_at_1": round(hits1 / len(cases) * 100, 2),
            "mrr_at_5": round(rr / len(cases), 4),
            "hits": hits5,
        }
        detail[mode] = rows

    # 第2天检查点：抽 10 问输出具体命中片段与相似度
    sample_ids = ["TQ01", "TQ05", "TQ06", "TQ12", "TQ15", "TQ19", "TQ22", "TQ24", "TQ27", "TQ29"]
    samples = []
    for tid in sample_ids:
        item = next(x for x in cases if x["id"] == tid)
        ranked = await rag.rank(item["question"], mode="hybrid_rerank", topn=3)
        samples.append({
            "id": tid, "question": item["question"],
            "expected_doc_ids": item["expected_doc_ids"], "expected_snippet": item["expected_snippet"],
            "hits": [
                {"rank": i + 1, "doc_id": c.doc_id, "doc_title": c.doc_title, "section": c.section,
                 "format": c.format, "score": round(min(1.0, score / 1.6), 4), "snippet": c.content[:180]}
                for i, (score, c) in enumerate(ranked)
            ],
        })

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "kb_version": settings.kb_version,
        "chunk_params": {"chunk_size": settings.chunk_size, "chunk_overlap": settings.chunk_overlap,
                         "vector_topk": settings.retrieve_vector_topk, "bm25_topk": settings.retrieve_bm25_topk,
                         "rrf_k": settings.rrf_k, "rerank_topn": settings.rerank_topn,
                         "relevance_threshold": settings.relevance_threshold,
                         "min_core_coverage": settings.min_core_coverage},
        "corpus_chunks": n_chunks,
        "case_count": len(cases),
        "modes": summary,
        "detail": detail,
    }
    (BASE_DIR / "evals" / "day2_retrieval_ablation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (BASE_DIR / "evals" / "day2_retrieval_sample.json").write_text(
        json.dumps({"generated_at": report["generated_at"], "samples": samples}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("chunks:", n_chunks, "| cases:", len(cases))
    for mode, label in MODES:
        s = summary[mode]
        print(f"{mode:15s} {label:28s} Hit@5={s['hit_at_5']:6.2f}%  Hit@1={s['hit_at_1']:6.2f}%  MRR@5={s['mrr_at_5']:.4f}")


if __name__ == "__main__":
    asyncio.run(main())
