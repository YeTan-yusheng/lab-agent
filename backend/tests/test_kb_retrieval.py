import hashlib
import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import app as api_router
from app.core.database import get_db
from app.core.exceptions import register_exception_handlers
from app.core.kb_lifecycle import KbDocumentStatus, KbIndexStatus
from app.core.middleware import RequestContextMiddleware
from app.core.password import hash_password
from app.models.kb_chunk import KbChunk
from app.models.kb_document import KbDocument
from app.models.user import User, UserRoles
from app.schemas.kb import RETRIEVAL_METHOD
from app.services.kb_index_service import VectorSearchHit
from app.services.kb_retrieval_service import search_kb


class _StubEmbedding:
    embedding_model = "stub"
    embedding_dim = 4

    def __init__(self, *, exc: Exception | None = None):
        self.exc = exc
        self.queries: list[str] = []

    def query_embedding(self, text: str) -> list[float]:
        self.queries.append(text)
        if self.exc is not None:
            raise self.exc
        return [1.0, 0.0, 0.0, 0.0]

    def documents_batch_embedding(self, texts):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


class _StubVectorStore:
    def __init__(self, hits=None, *, exc: Exception | None = None):
        self.hits = list(hits or [])
        self.exc = exc
        self.calls: list[dict] = []

    def query_vectors(
        self,
        query_embedding,
        *,
        top_k: int = 10,
        document_ids=None,
        min_score: float | None = None,
    ):
        self.calls.append(
            {
                "query_embedding": list(query_embedding),
                "top_k": top_k,
                "document_ids": (
                    list(document_ids) if document_ids is not None else None
                ),
                "min_score": min_score,
            }
        )
        if self.exc is not None:
            raise self.exc
        hits = list(self.hits)
        if document_ids is not None:
            allowed = set(document_ids)
            hits = [hit for hit in hits if hit.document_id in allowed]
        if min_score is not None:
            hits = [hit for hit in hits if hit.score >= min_score]
        return hits[:top_k]


def _settings(**overrides):
    values = {
        "kb_search_top_k": 5,
        "kb_vector_top_k": 10,
        "kb_bm25_top_k": 10,
        "kb_rrf_k": 60,
        "kb_max_chunks_per_document": 2,
        "kb_vector_min_score": 0.0,
        "kb_bm25_min_score": 0.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _document(
    db,
    *,
    source_name: str,
    title: str | None = None,
    version: int = 1,
    status: KbDocumentStatus = KbDocumentStatus.ACTIVE,
    index_status: KbIndexStatus = KbIndexStatus.READY,
    file_path: str = "data/kb/uploads/secret/规则.md",
) -> KbDocument:
    document = KbDocument(
        title=title or source_name.rsplit(".", 1)[0],
        source_name=source_name,
        file_path=file_path,
        mime_type="text/markdown",
        content_hash=hashlib.sha256(
            f"{source_name}-{version}".encode("utf-8")
        ).hexdigest(),
        version=version,
        status=int(status),
        index_status=int(index_status),
        chunk_count=0,
        uploaded_by=None,
    )
    db.add(document)
    db.flush()
    return document


def _chunk(
    db,
    document: KbDocument,
    content: str,
    *,
    index: int = 0,
    heading: str | None = "章节标题",
    embedding_id: str | None = None,
) -> KbChunk:
    chunk = KbChunk(
        document_id=document.id,
        chunk_index=index,
        content=content,
        heading=heading,
        token_count=10,
        char_start=0,
        char_end=len(content),
        embedding_id=embedding_id or f"emb-{document.id}-{index}",
    )
    db.add(chunk)
    db.flush()
    document.chunk_count += 1
    return chunk


def _hit(chunk: KbChunk, score: float) -> VectorSearchHit:
    return VectorSearchHit(
        embedding_id=chunk.embedding_id,
        document_id=chunk.document_id,
        chunk_index=chunk.chunk_index,
        score=score,
        distance=1.0 - score,
    )


def test_bm25_keyword_hit_returns_matching_chunk(db):
    document = _document(db, source_name="设备分布.md", title="设备分布")
    target = _chunk(db, document, "B305 实验室配备离心机", heading="设备清单")
    other = _chunk(
        db, document, "普通实验室需要提前预约", index=1, heading="预约说明"
    )
    db.commit()
    store = _StubVectorStore([])
    embedding = _StubEmbedding()

    response = search_kb(
        db,
        "B305",
        vector_store=store,
        embedding_service=embedding,
        settings=_settings(),
    )

    assert response is not None
    assert [item.chunk_id for item in response.results] == [target.id]
    assert other.id not in [item.chunk_id for item in response.results]
    assert response.results[0].bm25_score is not None
    assert response.results[0].bm25_score > 0
    assert response.results[0].vector_score is None
    assert response.degraded is False


def test_vector_and_bm25_fusion_ranking(db):
    open_doc = _document(db, source_name="开放时间.md", title="开放时间")
    open_chunk = _chunk(
        db, open_doc, "实验室开放时间为每天八点到二十二点", heading="开放时间规定"
    )
    booking_doc = _document(db, source_name="预约规则.md", title="预约规则")
    booking_chunk = _chunk(
        db, booking_doc, "预约需要提前一天提交申请", heading="预约流程"
    )
    db.commit()
    store = _StubVectorStore(
        [
            _hit(booking_chunk, 0.95),
            _hit(open_chunk, 0.80),
        ]
    )

    response = search_kb(
        db,
        "开放时间",
        vector_store=store,
        embedding_service=_StubEmbedding(),
        settings=_settings(),
    )

    assert response is not None
    assert [item.chunk_id for item in response.results] == [
        open_chunk.id,
        booking_chunk.id,
    ]
    by_id = {item.chunk_id: item for item in response.results}
    assert by_id[open_chunk.id].score == pytest.approx(1 / 62 + 1 / 61)
    assert by_id[booking_chunk.id].score == pytest.approx(1 / 61)
    assert by_id[open_chunk.id].vector_score == pytest.approx(0.80)
    assert by_id[open_chunk.id].bm25_score is not None
    assert by_id[open_chunk.id].bm25_score > 0
    assert by_id[booking_chunk.id].vector_score == pytest.approx(0.95)
    assert by_id[booking_chunk.id].bm25_score is None
    assert response.degraded is False
    assert response.retrieval_method == RETRIEVAL_METHOD.HYBRID


def test_policy_c_isolation_excludes_inactive_and_old_versions(db):
    latest = _document(
        db, source_name="隔离规则.md", title="最新隔离规则", version=2
    )
    latest_chunk = _chunk(db, latest, "隔离关键词 最新规则")
    old = _document(
        db, source_name="隔离规则.md", title="旧隔离规则", version=1
    )
    old_chunk = _chunk(db, old, "隔离关键词 旧版本")

    draft = _document(
        db,
        source_name="草稿.md",
        status=KbDocumentStatus.DRAFT,
        index_status=KbIndexStatus.READY,
    )
    draft_chunk = _chunk(db, draft, "隔离关键词 草稿")
    disabled = _document(
        db,
        source_name="停用.md",
        status=KbDocumentStatus.DISABLED,
        index_status=KbIndexStatus.READY,
    )
    disabled_chunk = _chunk(db, disabled, "隔离关键词 停用")
    pending = _document(
        db,
        source_name="待索引.md",
        status=KbDocumentStatus.ACTIVE,
        index_status=KbIndexStatus.PENDING,
    )
    pending_chunk = _chunk(db, pending, "隔离关键词 待索引")
    failed = _document(
        db,
        source_name="失败.md",
        status=KbDocumentStatus.ACTIVE,
        index_status=KbIndexStatus.FAILED,
    )
    failed_chunk = _chunk(db, failed, "隔离关键词 失败")
    db.commit()
    store = _StubVectorStore([])

    response = search_kb(
        db,
        "隔离关键词",
        vector_store=store,
        embedding_service=_StubEmbedding(),
        settings=_settings(kb_search_top_k=10, kb_max_chunks_per_document=5),
    )

    assert response is not None
    assert [item.chunk_id for item in response.results] == [latest_chunk.id]
    forbidden_ids = {
        old_chunk.id,
        draft_chunk.id,
        disabled_chunk.id,
        pending_chunk.id,
        failed_chunk.id,
    }
    assert forbidden_ids.isdisjoint(item.chunk_id for item in response.results)
    assert {item.document_id for item in response.results} == {latest.id}
    assert store.calls
    assert store.calls[0]["document_ids"] == [latest.id]


def test_title_update_reflected_without_reindex(db):
    document = _document(db, source_name="开放时间.md", title="旧标题")
    chunk = _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    settings = _settings()

    first = search_kb(
        db,
        "开放时间",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        settings=settings,
    )
    assert first is not None
    assert first.results[0].chunk_id == chunk.id
    assert first.results[0].title == "旧标题"

    document.title = "新标题"
    db.commit()

    second = search_kb(
        db,
        "开放时间",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        settings=settings,
    )
    assert second is not None
    assert second.results[0].chunk_id == chunk.id
    assert second.results[0].title == "新标题"


def test_orphan_vector_is_skipped(db):
    document = _document(db, source_name="孤儿向量.md", title="孤儿向量")
    chunk = _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    orphan = VectorSearchHit(
        embedding_id="missing-embedding-id",
        document_id=document.id,
        chunk_index=99,
        score=0.99,
        distance=0.01,
    )
    store = _StubVectorStore([orphan, _hit(chunk, 0.80)])

    response = search_kb(
        db,
        "开放时间",
        vector_store=store,
        embedding_service=_StubEmbedding(),
        settings=_settings(),
    )

    assert response is not None
    assert response.degraded is False
    assert [item.chunk_id for item in response.results] == [chunk.id]
    assert [item.chunk_index for item in response.results] == [chunk.chunk_index]


def test_low_score_no_answer_returns_empty_not_degraded(db):
    document = _document(db, source_name="安全规范.md", title="安全规范")
    chunk = _chunk(db, document, "实验室安全操作规范", heading="安全规范")
    db.commit()
    store = _StubVectorStore([_hit(chunk, 0.10)])

    response = search_kb(
        db,
        "量子纠缠",
        vector_store=store,
        embedding_service=_StubEmbedding(),
        settings=_settings(kb_vector_min_score=0.35),
    )

    assert store.calls[0]["min_score"] == pytest.approx(0.35)
    assert response is not None
    assert response.results == []
    assert response.total == 0
    assert response.degraded is False
    assert response.retrieval_method == RETRIEVAL_METHOD.HYBRID


def test_vector_exception_degrades_to_bm25_only_without_query_log(db, caplog):
    document = _document(db, source_name="开放时间.md", title="开放时间")
    chunk = _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    store = _StubVectorStore(exc=RuntimeError("vector backend unavailable"))
    secret_query = "绝密查询词XYZ 开放时间"
    caplog.set_level(logging.WARNING)

    response = search_kb(
        db,
        secret_query,
        vector_store=store,
        embedding_service=_StubEmbedding(),
        settings=_settings(),
        request_id="req-retrieval-degrade",
    )

    assert response is not None
    assert [item.chunk_id for item in response.results] == [chunk.id]
    assert response.results[0].vector_score is None
    assert response.results[0].bm25_score is not None
    assert response.results[0].bm25_score > 0
    assert response.degraded is True
    assert response.retrieval_method == RETRIEVAL_METHOD.BM25_ONLY
    assert any(record.levelno >= logging.WARNING for record in caplog.records)
    assert "绝密查询词XYZ" not in caplog.text


def test_vector_store_none_degrades_to_bm25_only_without_query_log(db, caplog):
    document = _document(db, source_name="开放时间.md", title="开放时间")
    chunk = _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    secret_query = "无向量机密 开放时间"
    caplog.set_level(logging.WARNING)

    response = search_kb(
        db,
        secret_query,
        vector_store=None,
        embedding_service=_StubEmbedding(),
        settings=_settings(),
        request_id="req-retrieval-none",
    )

    assert response is not None
    assert [item.chunk_id for item in response.results] == [chunk.id]
    assert response.results[0].vector_score is None
    assert response.results[0].bm25_score is not None
    assert response.results[0].bm25_score > 0
    assert response.degraded is True
    assert response.retrieval_method == RETRIEVAL_METHOD.BM25_ONLY
    assert "无向量机密" not in caplog.text


def test_debug_document_ids_intersect_with_policy_c_whitelist(db):
    old_a = _document(db, source_name="A规则.md", title="A旧版", version=1)
    old_chunk = _chunk(db, old_a, "调试交集关键词 旧版本A")
    new_a = _document(db, source_name="A规则.md", title="A新版", version=2)
    new_chunk = _chunk(db, new_a, "调试交集关键词 新版本A")
    doc_b = _document(db, source_name="B规则.md", title="B规则")
    chunk_b = _chunk(db, doc_b, "调试交集关键词 文档B")
    db.commit()
    settings = _settings(kb_search_top_k=10, kb_max_chunks_per_document=5)

    store = _StubVectorStore([])
    embedding = _StubEmbedding()
    only_b = search_kb(
        db,
        "调试交集关键词",
        vector_store=store,
        embedding_service=embedding,
        document_ids=[doc_b.id],
        settings=settings,
    )
    assert only_b is not None
    assert [item.chunk_id for item in only_b.results] == [chunk_b.id]
    assert store.calls[0]["document_ids"] == [doc_b.id]
    assert new_chunk.id not in [item.chunk_id for item in only_b.results]

    store = _StubVectorStore([])
    both = search_kb(
        db,
        "调试交集关键词",
        vector_store=store,
        embedding_service=_StubEmbedding(),
        document_ids=[new_a.id, doc_b.id],
        settings=settings,
    )
    assert both is not None
    assert {item.chunk_id for item in both.results} == {
        new_chunk.id,
        chunk_b.id,
    }
    assert old_chunk.id not in {item.chunk_id for item in both.results}

    store = _StubVectorStore([])
    embedding = _StubEmbedding()
    old_only = search_kb(
        db,
        "调试交集关键词",
        vector_store=store,
        embedding_service=embedding,
        document_ids=[old_a.id],
        settings=settings,
    )
    assert old_only is not None
    assert old_only.results == []
    assert old_only.degraded is False
    assert old_only.retrieval_method == RETRIEVAL_METHOD.EMPTY
    assert embedding.queries == []
    assert store.calls == []


@pytest.mark.parametrize("document_ids", [[999999], []])
def test_debug_document_ids_empty_intersection_short_circuits(db, document_ids):
    document = _document(db, source_name="A规则.md", title="A规则")
    _chunk(db, document, "调试交集关键词 文档A")
    db.commit()
    store = _StubVectorStore([])
    embedding = _StubEmbedding()

    response = search_kb(
        db,
        "调试交集关键词",
        vector_store=store,
        embedding_service=embedding,
        document_ids=document_ids,
        settings=_settings(),
    )

    assert response is not None
    assert response.results == []
    assert response.degraded is False
    assert response.retrieval_method == RETRIEVAL_METHOD.EMPTY
    assert embedding.queries == []
    assert store.calls == []


def test_per_document_limit_and_citation_has_no_file_path(db):
    document = _document(
        db,
        source_name="上限规则.md",
        title="上限规则",
        file_path="data/kb/uploads/10/1/上限规则.md",
    )
    for index in range(4):
        _chunk(
            db,
            document,
            f"上限关键词 第{index}条说明",
            index=index,
            heading=f"章节{index}",
        )
    db.commit()

    response = search_kb(
        db,
        "上限关键词",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        settings=_settings(
            kb_search_top_k=5,
            kb_max_chunks_per_document=2,
        ),
    )

    assert response is not None
    assert len(response.results) == 2
    assert response.total == 2
    assert all(item.document_id == document.id for item in response.results)
    for citation in response.results:
        assert citation.title == "上限规则"
        assert citation.source_name == "上限规则.md"
        assert citation.heading
        assert citation.citation_id
        data = citation.model_dump()
        assert "file_path" not in data
        assert "data/kb/uploads" not in str(data)


def test_citation_heading_none_is_preserved(db):
    document = _document(db, source_name="无标题文档.md", title="无标题文档")
    chunk = _chunk(
        db,
        document,
        "无标题关键词 实验室开放时间",
        heading=None,
    )
    db.commit()

    response = search_kb(
        db,
        "无标题关键词",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        settings=_settings(),
    )

    assert response is not None
    assert [item.chunk_id for item in response.results] == [chunk.id]
    assert response.results[0].heading is None
    assert response.results[0].content == chunk.content
    assert response.results[0].snippet


def test_embedding_service_none_degrades_to_bm25_only_without_query_log(
    db, caplog
):
    document = _document(db, source_name="开放时间.md", title="开放时间")
    chunk = _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    store = _StubVectorStore([_hit(chunk, 0.99)])
    secret_query = "无嵌入机密 开放时间"
    caplog.set_level(logging.WARNING)

    response = search_kb(
        db,
        secret_query,
        vector_store=store,
        embedding_service=None,
        settings=_settings(),
        request_id="req-retrieval-embedding-none",
    )

    assert response is not None
    assert [item.chunk_id for item in response.results] == [chunk.id]
    assert response.results[0].vector_score is None
    assert response.results[0].bm25_score is not None
    assert response.results[0].bm25_score > 0
    assert response.degraded is True
    assert response.retrieval_method == RETRIEVAL_METHOD.BM25_ONLY
    assert store.calls == []
    assert "无嵌入机密" not in caplog.text


def test_top_k_uses_max_of_search_and_vector_top_k(db):
    for index in range(4):
        document = _document(
            db,
            source_name=f"topk-{index}.md",
            title=f"截断文档{index}",
        )
        _chunk(
            db,
            document,
            f"截断关键词 第{index}篇说明",
            heading="截断章节",
        )
    db.commit()
    settings = _settings(
        kb_search_top_k=2,
        kb_vector_top_k=2,
        kb_max_chunks_per_document=2,
    )

    default = search_kb(
        db,
        "截断关键词",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        settings=settings,
    )
    assert default is not None
    assert len(default.results) == 2
    assert default.total == 2

    one = search_kb(
        db,
        "截断关键词",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        top_k=1,
        settings=settings,
    )
    assert one is not None
    assert len(one.results) == 2
    assert one.total == 2

    three = search_kb(
        db,
        "截断关键词",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        top_k=3,
        settings=settings,
    )
    assert three is not None
    assert len(three.results) == 3
    assert three.total == 3

    larger = search_kb(
        db,
        "截断关键词",
        vector_store=_StubVectorStore([]),
        embedding_service=_StubEmbedding(),
        top_k=10,
        settings=settings,
    )
    assert larger is not None
    assert len(larger.results) == 4
    assert larger.total == 4


@pytest.fixture()
def kb_api(db):
    app = FastAPI()
    app.include_router(api_router)
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, app=app)


def _user(db, username: str = "kb_admin", role: str = "admin") -> User:
    user = User(
        username=username,
        password=hash_password("123456"),
        name=username,
        role=role,
        status=1,
    )
    db.add(user)
    db.flush()
    db.add(UserRoles(user_id=user.id, role_code=role))
    db.commit()
    db.refresh(user)
    return user


def _login(client: TestClient, username: str) -> dict[str, str]:
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": "123456"},
    )
    assert response.json()["code"] == 200
    return {"Authorization": f"Bearer {response.json()['data']['token']}"}


def test_kb_search_api_hybrid_with_mounted_app_state(db, kb_api):
    admin = _user(db, "kb_admin", "admin")
    document = _document(
        db,
        source_name="开放时间.md",
        title="开放时间",
        file_path="data/kb/uploads/secret/开放时间.md",
    )
    chunk = _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    kb_api.app.state.kb_vector_store = _StubVectorStore([_hit(chunk, 0.90)])
    kb_api.app.state.kb_embedding_service = _StubEmbedding()
    headers = _login(kb_api.client, admin.username)

    response = kb_api.client.post(
        "/api/kb/search",
        json={"query": "开放时间"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["degraded"] is False
    assert data["retrieval_method"] == "hybrid"
    assert [item["chunk_id"] for item in data["results"]] == [chunk.id]
    citation = data["results"][0]
    assert {
        "citation_id",
        "document_id",
        "chunk_id",
        "chunk_index",
        "title",
        "source_name",
        "heading",
        "content",
        "snippet",
        "score",
        "vector_score",
        "bm25_score",
    }.issubset(citation)
    assert citation["document_id"] == document.id
    assert citation["title"] == "开放时间"
    assert citation["source_name"] == "开放时间.md"
    assert citation["heading"] == "开放时间"
    assert citation["vector_score"] == pytest.approx(0.90)
    assert citation["bm25_score"] is not None
    assert citation["bm25_score"] > 0
    assert "file_path" not in citation
    assert "data/kb/uploads" not in response.text


def test_kb_search_api_degrades_without_mounted_app_state(db, kb_api):
    admin = _user(db, "kb_admin", "admin")
    document = _document(db, source_name="开放时间.md", title="开放时间")
    chunk = _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    headers = _login(kb_api.client, admin.username)

    response = kb_api.client.post(
        "/api/kb/search",
        json={"query": "开放时间"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["degraded"] is True
    assert data["retrieval_method"] == "bm25_only"
    assert [item["chunk_id"] for item in data["results"]] == [chunk.id]
    assert data["results"][0]["vector_score"] is None
    assert data["results"][0]["bm25_score"] is not None
    assert data["results"][0]["bm25_score"] > 0


def test_kb_search_api_permission_boundaries(db, kb_api):
    _user(db, "student_user", "student")
    _user(db, "teacher_user", "teacher")

    for username in ("student_user", "teacher_user"):
        headers = _login(kb_api.client, username)
        response = kb_api.client.post(
            "/api/kb/search",
            json={"query": "开放时间"},
            headers=headers,
        )
        assert response.status_code == 403
        assert response.json()["code"] == 403

    anonymous = kb_api.client.post(
        "/api/kb/search",
        json={"query": "开放时间"},
    )
    assert anonymous.status_code == 401
    assert anonymous.json()["code"] == 401


@pytest.mark.parametrize(
    "payload",
    [
        {"query": ""},
        {"query": "   \t\n"},
        {"query": "实" * 501},
        {"query": "开放时间", "top_k": 0},
        {"query": "开放时间", "top_k": 11},
        {"query": "开放时间", "document_ids": []},
        {"query": "开放时间", "document_ids": [0]},
        {"query": "开放时间", "document_ids": [-1]},
    ],
)
def test_kb_search_api_validation_422(db, kb_api, payload):
    admin = _user(db, "kb_admin", "admin")
    headers = _login(kb_api.client, admin.username)

    response = kb_api.client.post(
        "/api/kb/search",
        json=payload,
        headers=headers,
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == 422
