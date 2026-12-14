from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from app.core.kb_parser import parse_document
from app.models.kb_chunk import KbChunk
from app.models.kb_document import KbDocument
from app.services.kb_embedding import EmbeddingError, FakeEmbeddingService
from app.services.kb_index_service import ChromaVectorStore, index_document

DIM = 8
COLLECTION = "kb_index_document"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _document(db, path: Path, *, title="索引测试文档") -> KbDocument:
    document = KbDocument(
        title=title,
        source_name=path.name,
        file_path=str(path),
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


def _store(tmp_path: Path) -> ChromaVectorStore:
    return ChromaVectorStore(
        persist_dir=tmp_path / "chroma",
        collection_name=COLLECTION,
        embedding_model="fake_embedding",
        embedding_dim=DIM,
    )


class _FailingEmbeddingService:
    embedding_model = "fake_embedding"
    embedding_dim = DIM

    def query_embedding(self, text: str):
        raise EmbeddingError("upstream secret failure")

    def documents_batch_embedding(self, texts):
        raise EmbeddingError("upstream secret failure")


def test_index_document_success_writes_db_chunks_and_vectors(
    db, tmp_path
):
    path = _write(
        tmp_path / "规则.md",
        "# 预约规则\n\n"
        + "预约必须提前提交并等待审核。" * 80
        + "\n\n## 取消规则\n\n"
        + "已通过预约需要至少提前十二小时取消。" * 60,
    )
    document = _document(db, path)
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    now = datetime(2026, 12, 11, 10, 30, 0)

    result = index_document(
        db, document.id, embedding, store, now=now, root_dir=tmp_path
    )
    db.expire_all()

    saved = db.get(KbDocument, document.id)
    chunks = db.scalars(
        select(KbChunk)
        .where(KbChunk.document_id == document.id)
        .order_by(KbChunk.chunk_index)
    ).all()
    assert result.index_status == 2
    assert saved.index_status == 2
    assert saved.chunk_count == len(chunks) > 0
    assert saved.indexed_at == now
    assert saved.index_error is None

    assert {chunk.embedding_id for chunk in chunks} == set(
        store.get_document_vector_ids(document.id)
    )
    text = parse_document(path)
    for chunk in chunks:
        assert chunk.heading == "预约规则" or chunk.heading == "预约规则 - 取消规则"
        assert chunk.char_start is not None
        assert chunk.char_end is not None
        assert text[chunk.char_start : chunk.char_end] == chunk.content
        assert chunk.token_count > 0


def test_reindex_shorter_document_removes_old_ids(db, tmp_path):
    path = _write(
        tmp_path / "可替换.md",
        "# 标题\n\n" + "旧内容。" * 600,
    )
    document = _document(db, path)
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)

    index_document(db, document.id, embedding, store, now=datetime.now(), root_dir=tmp_path)
    old_ids = set(store.get_document_vector_ids(document.id))
    assert len(old_ids) > 1

    _write(path, "# 标题\n\n只剩一段短内容。")
    index_document(db, document.id, embedding, store, now=datetime.now(), root_dir=tmp_path)
    db.expire_all()

    chunks = db.scalars(
        select(KbChunk).where(KbChunk.document_id == document.id)
    ).all()
    new_ids = set(store.get_document_vector_ids(document.id))
    assert len(chunks) == 1
    assert len(new_ids) == 1
    assert new_ids.isdisjoint(old_ids)
    assert {chunk.embedding_id for chunk in chunks} == new_ids


def test_duplicate_paragraphs_get_distinct_embedding_ids(db, tmp_path):
    paragraph = "完全相同的正文内容。" * 100
    path = _write(
        tmp_path / "重复.md",
        f"## 标题\n\n{paragraph}\n\n{paragraph}",
    )
    document = _document(db, path)
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)

    index_document(db, document.id, embedding, store, now=datetime.now(), root_dir=tmp_path)
    db.expire_all()

    chunks = db.scalars(
        select(KbChunk)
        .where(KbChunk.document_id == document.id)
        .order_by(KbChunk.chunk_index)
    ).all()
    ids = [chunk.embedding_id for chunk in chunks]
    assert len(chunks) >= 2
    assert len(ids) == len(set(ids))
    assert set(ids) == set(store.get_document_vector_ids(document.id))


def test_missing_document_returns_not_found(db, tmp_path):
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)

    result = index_document(
        db, 999999, embedding, store, now=datetime.now(), root_dir=tmp_path
    )

    assert result.found is False
    assert result.index_status is None
    assert result.chunk_count == 0


def test_path_outside_root_is_rejected_without_leaking_path(db, tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    outside = _write(tmp_path / "outside.md", "## 标题\n\n外部文件内容。")
    document = _document(db, outside)
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)

    result = index_document(
        db, document.id, embedding, store, now=datetime.now(), root_dir=root
    )
    db.expire_all()

    saved = db.get(KbDocument, document.id)
    assert result.index_status == 3
    assert saved.index_status == 3
    assert saved.index_error
    assert str(tmp_path) not in saved.index_error
    assert "outside" not in saved.index_error
    assert store.count(document.id) == 0


def test_zero_chunk_document_marks_failed_and_clears_old_index(
    db, tmp_path
):
    path = _write(
        tmp_path / "先有内容.md",
        "## 标题\n\n" + "旧内容。" * 300,
    )
    document = _document(db, path)
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    index_document(db, document.id, embedding, store, now=datetime.now(), root_dir=tmp_path)
    assert store.count(document.id) > 0

    _write(path, "# 只有标题\n")
    index_document(db, document.id, embedding, store, now=datetime.now(), root_dir=tmp_path)
    db.expire_all()

    saved = db.get(KbDocument, document.id)
    chunks = db.scalars(
        select(KbChunk).where(KbChunk.document_id == document.id)
    ).all()
    assert saved.index_status == 3
    assert saved.chunk_count == 0
    assert saved.indexed_at is None
    assert saved.index_error
    assert chunks == []
    assert store.get_document_vector_ids(document.id) == []


def test_missing_or_broken_file_marks_failed_with_sanitized_error(
    db, tmp_path
):
    missing = tmp_path / "missing" / "secret-file.md"
    document = _document(db, missing)
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)

    index_document(db, document.id, embedding, store, now=datetime.now(), root_dir=tmp_path)
    db.expire_all()

    saved = db.get(KbDocument, document.id)
    assert saved.index_status == 3
    assert saved.index_error
    assert str(tmp_path) not in saved.index_error
    assert "missing" not in saved.index_error
    assert "secret-file" not in saved.index_error
    assert store.count(document.id) == 0


def test_embedding_failure_marks_failed_and_keeps_old_vectors(
    db, tmp_path
):
    path = _write(
        tmp_path / "稳定.md",
        "## 标题\n\n" + "原始内容。" * 200,
    )
    document = _document(db, path)
    store = _store(tmp_path)
    good_embedding = FakeEmbeddingService(DIM)
    index_document(
        db, document.id, good_embedding, store, now=datetime.now(), root_dir=tmp_path
    )
    old_ids = set(store.get_document_vector_ids(document.id))
    old_chunks = db.scalars(
        select(KbChunk)
        .where(KbChunk.document_id == document.id)
        .order_by(KbChunk.chunk_index)
    ).all()
    old_chunk_snapshot = [
        (chunk.id, chunk.embedding_id, chunk.content) for chunk in old_chunks
    ]
    assert old_ids
    assert old_chunks

    result = index_document(
        db,
        document.id,
        _FailingEmbeddingService(),
        store,
        now=datetime.now(),
        root_dir=tmp_path,
    )
    db.expire_all()

    saved = db.get(KbDocument, document.id)
    chunks = db.scalars(
        select(KbChunk)
        .where(KbChunk.document_id == document.id)
        .order_by(KbChunk.chunk_index)
    ).all()
    assert saved.index_status == 3
    assert saved.index_error
    assert result.index_status == 3
    assert result.index_error
    assert saved.chunk_count == len(old_chunks) > 0
    assert saved.indexed_at is not None
    assert [
        (chunk.id, chunk.embedding_id, chunk.content) for chunk in chunks
    ] == old_chunk_snapshot
    assert set(store.get_document_vector_ids(document.id)) == old_ids


def test_db_commit_failure_rolls_back_chunks_and_compensates_vectors(
    db, tmp_path, monkeypatch
):
    path = _write(
        tmp_path / "提交失败.md",
        "## 标题\n\n" + "提交失败测试内容。" * 200,
    )
    document = _document(db, path)
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    original_commit = db.commit
    commit_calls = {"count": 0}

    def flaky_commit():
        commit_calls["count"] += 1
        if commit_calls["count"] == 1:
            raise RuntimeError("database commit failed")
        return original_commit()

    monkeypatch.setattr(db, "commit", flaky_commit)

    index_document(db, document.id, embedding, store, now=datetime.now(), root_dir=tmp_path)
    monkeypatch.setattr(db, "commit", original_commit)
    db.expire_all()

    saved = db.get(KbDocument, document.id)
    chunks = db.scalars(
        select(KbChunk).where(KbChunk.document_id == document.id)
    ).all()
    assert saved.index_status == 3
    assert saved.index_error
    assert chunks == []
    assert store.get_document_vector_ids(document.id) == []