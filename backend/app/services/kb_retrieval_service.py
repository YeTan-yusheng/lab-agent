import time
import logging
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.schemas.kb import RETRIEVAL_METHOD, KbSearchCitation, KbSearchResponse
from app.core.kb_lifecycle import KbDocumentStatus, KbIndexStatus
from app.core.kb_bm25 import BM25Document, BM25Index
from app.models.kb_document import KbDocument
from app.models.kb_chunk import KbChunk
from app.config import settings
from app.services.kb_index_service import ChromaVectorStore
from app.services.kb_embedding import EmbeddingService
from app.core.kb_rrf import RetrievalCandidate, rrf_fuse

logger = logging.getLogger(__name__)


def _get_active_document(
    db: Session, limit_doc_ids: list[int] | None = None
) -> list[KbDocument]:
    """获取有效的最新启用文档"""
    if limit_doc_ids is not None:
        if len(limit_doc_ids) == 0:
            return []

    documents = list(
        db.scalars(
            select(KbDocument)
            .where(
                KbDocument.status == KbDocumentStatus.ACTIVE,
                KbDocument.index_status == KbIndexStatus.READY,
            )
            .order_by(KbDocument.source_name, KbDocument.version.desc())
        ).all()
    )

    latest: dict[str, KbDocument] = {}
    res_docs: list[KbDocument] = []
    for document in documents:
        if document.source_name not in latest:
            latest[document.source_name] = document
            res_docs.append(document)

    if limit_doc_ids is not None:
        allowed_ids = set(limit_doc_ids)
        res_docs = [doc for doc in res_docs if doc.id in allowed_ids]

    return res_docs


def _build_snippet(content) -> str:
    """构建内容摘要"""
    snippet = " ".join((content or "").split())
    if len(snippet) > 200:
        snippet = snippet[:200] + "..."
    return snippet


def search_kb(
    db: Session,
    query: str,
    *,
    vector_store: ChromaVectorStore,
    embedding_service: EmbeddingService,
    document_ids: list[int] | None = None,
    top_k: int | None = None,
    settings=settings,
    request_id: str | None = None,
) -> KbSearchResponse:
    """搜索知识库"""
    start_time = time.perf_counter()
    degraded = False
    effective_top_k = settings.kb_search_top_k if top_k is None else top_k
    clean_query = (query or "").strip()
    if clean_query == "":
        return KbSearchResponse(query=clean_query, results=[], degraded=False)

    active_docs = _get_active_document(db, document_ids)
    if len(active_docs) == 0:
        return KbSearchResponse(query=clean_query, results=[], degraded=degraded)
    active_doc_ids = [doc.id for doc in active_docs]

    kb_chunks = db.scalars(
        select(KbChunk).where(KbChunk.document_id.in_(active_doc_ids))
    ).all()
    if len(kb_chunks) == 0:
        return KbSearchResponse(query=clean_query, results=[], degraded=degraded)

    docs_by_id: dict[int, KbDocument] = {doc.id: doc for doc in active_docs}
    chunks_by_id: dict[int, KbChunk] = {}
    chunks_by_embedding_id: dict[str, KbChunk] = {}

    bm25_documents: list[BM25Document] = []
    for chunk in kb_chunks:
        chunks_by_id[chunk.id] = chunk
        if chunk.embedding_id is not None:
            chunks_by_embedding_id[chunk.embedding_id] = chunk
        bm25_documents.append(
            BM25Document(
                chunk_id=chunk.id,
                document_id=chunk.document_id,
                text=chunk.content,
                heading=chunk.heading,
            )
        )

    # 向量检索
    retrieval_candidates: list[RetrievalCandidate] = []
    if vector_store is None or embedding_service is None:
        degraded = True
    else:
        try:
            query_embedding = embedding_service.query_embedding(clean_query)
            vector_hits = vector_store.query_vectors(
                query_embedding,
                top_k=max(settings.kb_vector_top_k, effective_top_k),
                document_ids=active_doc_ids,
                min_score=settings.kb_vector_min_score,
            )
            for hit in vector_hits:
                if hit is not None and hit.embedding_id in chunks_by_embedding_id:
                    retrieval_candidates.append(
                        RetrievalCandidate(
                            chunk_id=chunks_by_embedding_id[hit.embedding_id].id,
                            document_id=hit.document_id,
                            score=hit.score,
                        )
                    )
                else:
                    logger.warning(f"命中向量为空")

        except Exception as exc:
            degraded = True
            retrieval_candidates = []
            logger.warning(
                f"向量检索失败",
                extra={
                    "error_type": type(exc).__name__,
                    "request_id": request_id,
                    "query_len": len(clean_query),
                    "hit_count": len(retrieval_candidates),
                    "degraded": degraded,
                    "duration_ms": int((time.perf_counter() - start_time) * 1000),
                },
            )

    # BM25检索
    bm25_index = BM25Index(bm25_documents)
    bm25_hits = bm25_index.search(
        clean_query, top_k=settings.kb_bm25_top_k, min_score=settings.kb_bm25_min_score
    )
    bm25_candidates = [
        RetrievalCandidate(
            chunk_id=hit.chunk_id, document_id=hit.document_id, score=hit.score
        )
        for hit in bm25_hits
    ]

    # rrf融合
    fused_candidates = rrf_fuse(
        vector_hits=retrieval_candidates,
        bm25_hits=bm25_candidates,
        k=settings.kb_rrf_k,
        top_k=max(settings.kb_vector_top_k, effective_top_k),
        max_chunks_per_document=settings.kb_max_chunks_per_document,
    )

    # 构建返回结果
    kb_search_citations: list[KbSearchCitation] = []
    for candidate in fused_candidates:
        candidate_chunk = chunks_by_id.get(candidate.chunk_id)
        if candidate_chunk is None:
            continue
        kb_search_citations.append(
            KbSearchCitation(
                citation_id=f"doc:{candidate.document_id}-chunk:{candidate_chunk.id}",
                document_id=candidate.document_id,
                chunk_id=candidate_chunk.id,
                chunk_index=candidate_chunk.chunk_index,
                title=docs_by_id[candidate_chunk.document_id].title,
                source_name=docs_by_id[candidate_chunk.document_id].source_name,
                heading=candidate_chunk.heading,
                content=candidate_chunk.content,
                snippet=_build_snippet(candidate_chunk.content),
                score=candidate.rrf_score,
                vector_score=candidate.vector_score,
                bm25_score=candidate.bm25_score,
            )
        )
    logger.info(
        "知识库查询成功",
        extra={
            "request_id": request_id,
            "query_len": len(clean_query),
            "hit_count": len(kb_search_citations),
            "degraded": degraded,
            "retrieval_method": (
                RETRIEVAL_METHOD.HYBRID if not degraded else RETRIEVAL_METHOD.BM25_ONLY
            ),
            "duration_ms": int((time.perf_counter() - start_time) * 1000),
        },
    )
    return KbSearchResponse(
        query=clean_query,
        results=kb_search_citations,
        total=len(kb_search_citations),
        duration_ms=int((time.perf_counter() - start_time) * 1000),
        degraded=degraded,
        retrieval_method=(
            RETRIEVAL_METHOD.HYBRID if not degraded else RETRIEVAL_METHOD.BM25_ONLY
        ),
    )
