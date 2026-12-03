from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from app.models import KbChunk, KbDocument, User, UserRoles
from app.services import user_service


def _user(db, username="kb_user", role="student"):
    user = User(
        username=username,
        password="hashed",
        name=username,
        role=role,
        status=1,
    )
    db.add(user)
    db.flush()
    db.add(UserRoles(user_id=user.id, role_code=role))
    db.flush()
    return user


def _document(db, user, flush=True, **overrides):
    values = {
        "title": "预约规则",
        "source_name": "预约规则.md",
        "mime_type": "text/markdown",
        "content_hash": "a" * 64,
        "uploaded_by": user.id,
    }
    values.update(overrides)
    document = KbDocument(**values)
    db.add(document)
    if flush:
        db.flush()
    return document


def _chunk(db, document, chunk_index=0, flush=True, **overrides):
    values = {
        "document_id": document.id,
        "chunk_index": chunk_index,
        "content": f"第 {chunk_index} 段内容",
    }
    values.update(overrides)
    chunk = KbChunk(**values)
    db.add(chunk)
    if flush:
        db.flush()
    return chunk


def test_kb_document_defaults(db):
    user = _user(db)
    document = _document(db, user)
    db.commit()
    db.refresh(document)

    assert document.version == 1
    assert document.status == 0
    assert document.index_status == 0
    assert document.chunk_count == 0
    assert document.index_error is None
    assert document.indexed_at is None


def test_kb_chunk_defaults(db):
    user = _user(db)
    document = _document(db, user)
    chunk = _chunk(db, document)
    db.commit()
    db.refresh(chunk)

    assert chunk.token_count == 0
    assert chunk.embedding_id is None
    assert chunk.char_start is None
    assert chunk.char_end is None


def test_kb_document_status_check(db):
    user = _user(db)
    _document(db, user, flush=False, status=9)

    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_kb_document_index_status_check(db):
    user = _user(db)
    _document(db, user, flush=False, index_status=9)

    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_kb_document_source_version_unique(db):
    user = _user(db)
    _document(db, user, source_name="规则.md", version=1)
    _document(db, user, source_name="规则.md", version=2)
    db.commit()

    _document(db, user, flush=False, source_name="规则.md", version=1)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_kb_chunk_document_index_unique(db):
    user = _user(db)
    document = _document(db, user)
    _chunk(db, document, chunk_index=0)
    db.commit()

    _chunk(db, document, chunk_index=0, flush=False)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_kb_chunk_embedding_id_unique(db):
    user = _user(db)
    first_document = _document(db, user, source_name="第一份.md")
    second_document = _document(db, user, source_name="第二份.md")
    _chunk(db, first_document, embedding_id="kb-1-0")
    db.commit()

    _chunk(db, second_document, embedding_id="kb-1-0", flush=False)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_kb_document_chunk_relationship(db):
    user = _user(db)
    document = _document(db, user)
    _chunk(db, document, chunk_index=0)
    _chunk(db, document, chunk_index=1)
    db.commit()
    db.expire_all()

    loaded = db.scalars(
        select(KbDocument).where(KbDocument.id == document.id)
    ).one()
    assert len(loaded.chunks) == 2
    assert all(chunk.document.id == loaded.id for chunk in loaded.chunks)


def test_kb_indexes_exist(db):
    inspector = inspect(db.get_bind())

    document_indexes = {
        item["name"] for item in inspector.get_indexes("kb_documents")
    }
    chunk_indexes = {item["name"] for item in inspector.get_indexes("kb_chunks")}

    assert "idx_kb_document_status_index_status_id" in document_indexes
    assert "idx_kb_document_content_hash" in document_indexes
    assert "idx_kb_chunk_document_id" in chunk_indexes


def test_delete_user_keeps_kb_document_and_clears_uploader(db):
    admin = _user(db, username="kb_admin", role="admin")
    uploader = _user(db, username="kb_uploader")
    document = _document(db, uploader)
    _chunk(db, document)
    db.commit()

    request = SimpleNamespace(
        state=SimpleNamespace(request_id="delete-kb-uploader")
    )
    user_service.delete_user(request, db, uploader.id, admin)
    db.expire_all()

    assert db.get(User, uploader.id) is None
    saved = db.get(KbDocument, document.id)
    assert saved is not None
    assert saved.uploaded_by is None
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == document.id)
    ).all()