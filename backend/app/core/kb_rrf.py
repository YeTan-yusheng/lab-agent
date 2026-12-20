from collections import defaultdict
from dataclasses import dataclass


class KbRrfError(Exception):
    """KB RRF错误基类"""

    pass


@dataclass(frozen=True)
class RetrievalCandidate:
    chunk_id: int
    document_id: int
    score: float


@dataclass(frozen=True)
class FusedCandidate:
    chunk_id: int
    document_id: int
    rrf_score: float
    vector_score: float | None = None
    bm25_score: float | None = None


def rrf_fuse(
    vector_hits: list[RetrievalCandidate],
    bm25_hits: list[RetrievalCandidate],
    *,
    k: int = 60,
    top_k: int = 5,
    max_chunks_per_document: int = 2
) -> list[FusedCandidate]:
    """融合函数"""
    if k <= 0 or max_chunks_per_document <= 0:
        raise KbRrfError("k和max_chunks_per_document必须大于0")
    if top_k <= 0:
        return []

    scores: dict[int, float] = defaultdict(float)
    vector_scores: dict[int, float] = {}
    bm25_scores: dict[int, float] = {}

    candidates: dict[int, RetrievalCandidate] = {}
    seen: set[int] = set()

    # 去重，计算RRF分数
    for hits, score_map in ((vector_hits, vector_scores), (bm25_hits, bm25_scores)):
        seen.clear()
        rank = 0
        for hit in hits:
            chunk_id = hit.chunk_id
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            rank += 1
            scores[chunk_id] += 1.0 / (k + rank)
            score_map[chunk_id] = hit.score
            if chunk_id not in candidates:
                candidates[chunk_id] = hit

    sorted_scores = sorted(scores, key=lambda chunk_id: (-scores[chunk_id], chunk_id))

    doc_chunk_counts: dict[int, int] = defaultdict(int)
    results: list[FusedCandidate] = []

    # 过滤出符合要求的文档
    for chunk_id in sorted_scores:
        candidate = candidates[chunk_id]
        doc_id = candidate.document_id
        if doc_chunk_counts[doc_id] >= max_chunks_per_document:
            continue

        doc_chunk_counts[doc_id] += 1

        results.append(
            FusedCandidate(
                chunk_id=chunk_id,
                document_id=doc_id,
                rrf_score=scores[chunk_id],
                vector_score=vector_scores.get(chunk_id),
                bm25_score=bm25_scores.get(chunk_id),
            )
        )
        if len(results) >= top_k:
            break

    return results
