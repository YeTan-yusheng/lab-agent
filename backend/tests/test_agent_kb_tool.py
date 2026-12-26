import hashlib
import json
import logging

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.kb_lifecycle import KbDocumentStatus, KbIndexStatus
from app.core.password import hash_password
from app.models.base import Base
from app.models.kb_chunk import KbChunk
from app.models.kb_document import KbDocument
from app.models.process_audit import AgentToolCallingAudit
from app.models.user import User, UserRoles
from app.services import agent_tools, kb_retrieval_service
from app.services.kb_index_service import VectorSearchHit

PASSWORD_HASH = hash_password("123456")


@pytest.fixture(autouse=True)
def _stable_retrieval_settings(monkeypatch):
    values = {
        "kb_search_top_k": 5,
        "kb_vector_top_k": 10,
        "kb_bm25_top_k": 10,
        "kb_rrf_k": 60,
        "kb_max_chunks_per_document": 2,
        "kb_vector_min_score": 0.35,
        "kb_bm25_min_score": 0.0,
    }
    for key, value in values.items():
        monkeypatch.setattr(kb_retrieval_service.settings, key, value)


class _StubEmbedding:
    embedding_model = "stub"
    embedding_dim = 4

    def __init__(self):
        self.queries: list[str] = []

    def query_embedding(self, text: str) -> list[float]:
        self.queries.append(text)
        return [1.0, 0.0, 0.0, 0.0]

    def documents_batch_embedding(self, texts):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


class _StubVectorStore:
    def __init__(self, hits=None):
        self.hits = list(hits or [])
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
        hits = list(self.hits)
        if document_ids is not None:
            allowed = set(document_ids)
            hits = [hit for hit in hits if hit.document_id in allowed]
        if min_score is not None:
            hits = [hit for hit in hits if hit.score >= min_score]
        return hits[:top_k]


@pytest.fixture()
def session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestSessionLocal = sessionmaker(bind=engine, autoflush=False)
    yield TestSessionLocal
    engine.dispose()


@pytest.fixture()
def db(session_factory):
    with session_factory() as session:
        yield session


def _user(db, username: str = "kb_tool_student") -> User:
    user = User(
        username=username,
        password=PASSWORD_HASH,
        name=username,
        role="student",
        status=1,
    )
    db.add(user)
    db.flush()
    db.add(UserRoles(user_id=user.id, role_code="student"))
    db.commit()
    db.refresh(user)
    return user


def _document(
    db,
    *,
    source_name: str,
    title: str = "知识库文档",
    version: int = 1,
    status: KbDocumentStatus = KbDocumentStatus.ACTIVE,
    index_status: KbIndexStatus = KbIndexStatus.READY,
    file_path: str = "data/kb/uploads/secret/规则.md",
) -> KbDocument:
    document = KbDocument(
        title=title,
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


def _search_tool(
    db,
    user,
    session_factory,
    *,
    embedding_service=None,
    vector_store=None,
    request_id: str = "req-agent-kb",
):
    tools = agent_tools.build_tools(
        db,
        user,
        request_id=request_id,
        audit_session_factory=session_factory,
        embedding_service=embedding_service,
        vector_store=vector_store,
    )
    return next(tool for tool in tools if tool.name == "search_lab_docs")


def _audits(db):
    db.expire_all()
    return db.scalars(
        select(AgentToolCallingAudit).order_by(AgentToolCallingAudit.id)
    ).all()


def test_search_lab_docs_returns_structured_json_and_complete_citations(
    db, session_factory
):
    user = _user(db)
    active = _document(
        db,
        source_name="隔离规则.md",
        title="隔离规则",
        version=2,
        file_path="data/kb/uploads/secret/隔离规则.md",
    )
    active_chunk = _chunk(
        db,
        active,
        "隔离关键词 最新规则 开放时间每天八点到二十二点",
        heading="最新章节",
    )
    old = _document(
        db,
        source_name="隔离规则.md",
        title="旧版规则",
        version=1,
        file_path="data/kb/uploads/secret/旧版规则.md",
    )
    _chunk(db, old, "隔离关键词 旧版本规则")
    disabled = _document(
        db,
        source_name="停用规则.md",
        title="停用规则",
        status=KbDocumentStatus.DISABLED,
        file_path="data/kb/uploads/secret/停用规则.md",
    )
    _chunk(db, disabled, "隔离关键词 停用规则")
    db.commit()
    store = _StubVectorStore([_hit(active_chunk, 0.88)])
    tool = _search_tool(
        db,
        user,
        session_factory,
        embedding_service=_StubEmbedding(),
        vector_store=store,
        request_id="req-agent-kb-hybrid",
    )

    result = tool.invoke({"query": "隔离关键词"})

    assert isinstance(result, str)
    payload = json.loads(result)
    assert payload["ok"] is True
    assert payload["code"] == 200
    assert payload["has_answer"] is True
    assert payload["degraded"] is False
    assert payload["retrieval_method"] == "hybrid"
    assert payload["total"] == 1
    assert len(payload["citations"]) == 1

    citation = payload["citations"][0]
    assert {
        "index",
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
    assert citation["index"] == 1
    assert citation["document_id"] == active.id
    assert citation["chunk_id"] == active_chunk.id
    assert citation["chunk_index"] == 0
    assert citation["title"] == "隔离规则"
    assert citation["source_name"] == "隔离规则.md"
    assert citation["heading"] == "最新章节"
    assert citation["content"] == active_chunk.content
    assert citation["score"] > 0
    assert citation["vector_score"] == pytest.approx(0.88)
    assert citation["bm25_score"] > 0
    assert "file_path" not in citation
    assert "data/kb/uploads" not in result
    assert "旧版本规则" not in result
    assert "停用规则" not in result
    assert store.calls[0]["document_ids"] == [active.id]

    audits = _audits(db)
    assert len(audits) == 1
    assert audits[0].tool_name == "search_lab_docs"
    assert audits[0].result == "success"
    assert audits[0].request_id == "req-agent-kb-hybrid"


def test_search_lab_docs_no_hit_returns_has_answer_false(db, session_factory):
    user = _user(db)
    document = _document(db, source_name="安全规范.md", title="安全规范")
    _chunk(db, document, "实验室安全操作规范")
    db.commit()
    tool = _search_tool(db, user, session_factory, request_id="req-agent-kb-miss")

    result = tool.invoke({"query": "量子纠缠"})

    payload = json.loads(result)
    assert payload["ok"] is True
    assert payload["code"] == 200
    assert payload["has_answer"] is False
    assert payload["message"] == "没有找到知识库依据"
    assert payload["citations"] == []
    assert payload["total"] == 0
    assert payload["degraded"] is True
    assert payload["retrieval_method"] == "bm25_only"


def test_search_lab_docs_degrades_without_vector_dependencies_and_writes_audit(
    db, session_factory
):
    user = _user(db)
    document = _document(
        db,
        source_name="开放时间.md",
        title="开放时间",
        file_path="data/kb/uploads/secret/开放时间.md",
    )
    chunk = _chunk(
        db,
        document,
        "开放时间每天八点到二十二点",
        heading="开放时间",
    )
    db.commit()
    tool = _search_tool(db, user, session_factory, request_id="req-agent-kb-bm25")

    result = tool.invoke({"query": "开放时间"})

    payload = json.loads(result)
    assert payload["ok"] is True
    assert payload["has_answer"] is True
    assert payload["degraded"] is True
    assert payload["retrieval_method"] == "bm25_only"
    assert len(payload["citations"]) == 1
    citation = payload["citations"][0]
    assert citation["chunk_id"] == chunk.id
    assert citation["vector_score"] is None
    assert citation["bm25_score"] > 0
    assert "file_path" not in citation

    audits = _audits(db)
    assert len(audits) == 1
    audit = audits[0]
    assert audit.user_id == user.id
    assert audit.capability == "use_ai"
    assert audit.tool_name == "search_lab_docs"
    assert audit.result == "success"
    assert audit.error_code is None
    assert audit.request_id == "req-agent-kb-bm25"


def test_search_lab_docs_logs_do_not_leak_query(db, session_factory, caplog):
    user = _user(db)
    document = _document(db, source_name="开放时间.md", title="开放时间")
    _chunk(db, document, "开放时间每天八点到二十二点", heading="开放时间")
    db.commit()
    tool = _search_tool(db, user, session_factory, request_id="req-agent-kb-log")
    secret_query = "机密原始查询XYZ 开放时间"
    caplog.set_level(logging.INFO)

    result = tool.invoke({"query": secret_query})

    payload = json.loads(result)
    assert payload["has_answer"] is True
    assert caplog.records
    assert secret_query not in caplog.text
    assert "机密原始查询XYZ" not in caplog.text
    for record in caplog.records:
        assert "机密原始查询XYZ" not in str(record.__dict__)
