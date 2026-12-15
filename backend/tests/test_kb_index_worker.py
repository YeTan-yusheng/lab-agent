import asyncio
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import chromadb
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.base import Base
from app.models.kb_document import KbDocument
from app.services import kb_index_service
from app.services.kb_embedding import (
    EmbeddingDimError,
    EmbeddingError,
    FakeEmbeddingService,
)
from app.services.kb_index_service import (
    ChromaVectorStore,
    ChromaVectorStoreError,
    _recover_stale,
    init_kb_index,
    process_kb_index,
)

DIM = 8
COLLECTION = "kb_index_worker"


def _document(db, name: str, *, content: str | None = None) -> KbDocument:
    path = Path(content) if content is not None else None
    document = KbDocument(
        title=name,
        source_name=f"{name}.md",
        file_path=str(path) if path is not None else None,
        mime_type="text/markdown",
        content_hash="a" * 64,
        version=1,
        status=1,
        index_status=0,
        chunk_count=0,
        uploaded_by=None,
    )
    db.add(document)
    db.commit()
    db.refresh(document)
    return document


def _file_document(db, tmp_path, name: str) -> tuple[KbDocument, Path]:
    path = tmp_path / f"{name}.md"
    path.write_text("## 标题\n\n" + "正文内容。" * 300, encoding="utf-8")
    return _document(db, name, content=str(path)), path


def _store(tmp_path: Path) -> ChromaVectorStore:
    return ChromaVectorStore(
        persist_dir=tmp_path / "chroma",
        collection_name=COLLECTION,
        embedding_model="fake_embedding",
        embedding_dim=DIM,
    )


def _settings(tmp_path: Path, **overrides):
    values = {
        "kb_index_worker_enabled": True,
        "embedding_backend": "openai_compatible",
        "embedding_api_key": "test-key",
        "embedding_base_url": "http://test.local/v1",
        "embedding_model": "text-embedding-v4",
        "embedding_dim": 1024,
        "embedding_batch_size": 16,
        "embedding_timeout_seconds": 10,
        "embedding_max_retries": 2,
        "chroma_db_path": str(tmp_path / "chroma"),
        "chroma_collection_name": "kb_init",
        "kb_index_interval_seconds": 30,
        "kb_index_batch_size": 10,
        "kb_index_max_minutes": 10,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_recover_stale_indexing_is_requeued_and_indexed(db, tmp_path):
    document, _ = _file_document(db, tmp_path, "stale-first")
    old_time = datetime.now() - timedelta(minutes=30)
    document.index_status = 1
    document.update_time = old_time
    document.indexed_at = None
    db.commit()
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    now = datetime.now()

    processed = process_kb_index(
        db=db,
        now=now,
        embedding_service=embedding,
        vector_store=store,
        batch_size=10,
        root_dir=tmp_path,
    )
    db.expire_all()

    saved = db.get(KbDocument, document.id)
    assert processed == 1
    assert saved.index_status == 2
    assert saved.indexed_at is not None
    assert saved.chunk_count > 0


def test_non_stale_indexing_is_not_recovered(db):
    document = _document(db, "still-indexing")
    document.index_status = 1
    document.update_time = datetime.now()
    db.commit()

    recovered = _recover_stale(db, datetime.now())

    db.expire_all()
    assert recovered == 0
    assert db.get(KbDocument, document.id).index_status == 1


def test_stale_recovery_keeps_chunk_count_and_indexed_at(db):
    document = _document(db, "keep-fields")
    old_indexed_at = datetime(2026, 12, 1, 9, 0, 0)
    document.index_status = 1
    document.update_time = datetime.now() - timedelta(minutes=30)
    document.chunk_count = 7
    document.indexed_at = old_indexed_at
    db.commit()

    recovered = _recover_stale(db, datetime.now())
    db.expire_all()
    saved = db.get(KbDocument, document.id)

    assert recovered == 1
    assert saved.index_status == 0
    assert saved.chunk_count == 7
    assert saved.indexed_at == old_indexed_at


def test_two_sessions_only_one_worker_processes_document(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'worker.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    setup = Session()
    try:
        path = tmp_path / "worker-cas.md"
        path.write_text("## 标题\n\n" + "正文内容。" * 200, encoding="utf-8")
        document = _document(setup, "worker-cas", content=str(path))
        document_id = document.id
    finally:
        setup.close()

    store = _store(tmp_path)
    claimed = threading.Event()
    release = threading.Event()
    original_index_document = kb_index_service.index_document

    def slow_index_document(*args, **kwargs):
        claimed.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test did not release index_document")
        return original_index_document(*args, **kwargs)

    monkeypatch.setattr(kb_index_service, "index_document", slow_index_document)
    results = {}
    now = datetime(2026, 12, 11, 12, 0, 0)

    def run_worker(name):
        session = Session()
        try:
            results[name] = process_kb_index(
                db=session,
                now=now,
                embedding_service=FakeEmbeddingService(DIM),
                vector_store=store,
                batch_size=10,
                root_dir=tmp_path,
            )
        finally:
            session.close()

    first = threading.Thread(target=run_worker, args=("first",))
    second = threading.Thread(target=run_worker, args=("second",))
    try:
        first.start()
        assert claimed.wait(timeout=5)
        second.start()
        second.join(timeout=10)
        assert not second.is_alive()
        release.set()
        first.join(timeout=10)
        assert not first.is_alive()
    finally:
        release.set()
        first.join(timeout=10)
        second.join(timeout=10)

    session = Session()
    try:
        saved = session.get(KbDocument, document_id)
        assert saved.index_status == 2
    finally:
        session.close()
    assert results == {"first": 1, "second": 0}
    assert store.get_document_vector_ids(document_id)


def test_batch_isolates_missing_file_and_unexpected_exception(
    db, tmp_path, monkeypatch, caplog
):
    broken, _ = _file_document(db, tmp_path, "infra-error")
    missing = _document(db, "missing", content=str(tmp_path / "missing.md"))
    healthy, _ = _file_document(db, tmp_path, "healthy")
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    caplog.set_level(logging.INFO)

    original_index_document = kb_index_service.index_document

    def flaky_index_document(*args, **kwargs):
        document_id = kwargs.get("document_id")
        if document_id is None:
            document_id = args[1]
        if document_id == broken.id:
            raise RuntimeError("infrastructure failure")
        return original_index_document(*args, **kwargs)

    monkeypatch.setattr(kb_index_service, "index_document", flaky_index_document)

    processed = process_kb_index(
        db=db,
        now=datetime.now(),
        embedding_service=embedding,
        vector_store=store,
        batch_size=10,
        root_dir=tmp_path,
    )
    db.expire_all()

    assert processed == 3
    assert db.get(KbDocument, missing.id).index_status == 3
    assert db.get(KbDocument, healthy.id).index_status == 2
    assert db.get(KbDocument, healthy.id).chunk_count > 0
    assert store.get_document_vector_ids(healthy.id)
    batch_records = [
        record for record in caplog.records if record.getMessage() == "kb_index_batch"
    ]
    assert batch_records
    batch_record = batch_records[-1]
    assert batch_record.indexed_count == 1
    assert batch_record.failed_count == 2


def test_empty_queue_returns_zero(db, tmp_path):
    processed = process_kb_index(
        db=db,
        now=datetime.now(),
        embedding_service=FakeEmbeddingService(DIM),
        vector_store=_store(tmp_path),
        batch_size=10,
        root_dir=tmp_path,
    )

    assert processed == 0


def test_init_kb_index_disabled_returns_none(tmp_path):
    settings = _settings(tmp_path, kb_index_worker_enabled=False)

    assert init_kb_index(settings) is None


def test_init_kb_index_missing_openai_config_warns(tmp_path, caplog):
    settings = _settings(tmp_path, embedding_api_key=None)
    caplog.set_level(logging.WARNING)

    assert init_kb_index(settings) is None
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_init_kb_index_fake_backend_without_key(tmp_path):
    settings = _settings(
        tmp_path,
        embedding_backend="fake_embedding",
        embedding_api_key=None,
        embedding_base_url=None,
        embedding_dim=DIM,
    )

    result = init_kb_index(settings)

    assert result is not None
    embedding_service, vector_store = result
    assert isinstance(embedding_service, FakeEmbeddingService)
    assert isinstance(vector_store, ChromaVectorStore)


def test_lifespan_with_disabled_kb_worker_starts_and_stops(monkeypatch):
    import app.main as main_module

    async def noop_expire_scan():
        return

    monkeypatch.setattr(
        main_module.reservation_service, "run_expire_scan", noop_expire_scan
    )
    monkeypatch.setattr(main_module.settings, "kb_index_worker_enabled", False)
    monkeypatch.setattr(main_module.settings, "email_worker_enabled", False)

    async def run_lifespan():
        async with main_module.lifespan(main_module.app):
            pass

    asyncio.run(run_lifespan())


def test_init_kb_index_invalid_backend_raises(tmp_path):
    settings = _settings(tmp_path, embedding_backend="unknown")

    with pytest.raises(EmbeddingError):
        init_kb_index(settings)


def test_init_kb_index_chroma_conflict_raises(tmp_path):
    settings = _settings(tmp_path)
    client = chromadb.PersistentClient(path=settings.chroma_db_path)
    client.create_collection(
        settings.chroma_collection_name,
        metadata={
            "hnsw:space": "cosine",
            "embedding_model": "other-model",
            "embedding_dim": settings.embedding_dim,
        },
    )

    with pytest.raises((ChromaVectorStoreError, EmbeddingDimError)):
        init_kb_index(settings)
