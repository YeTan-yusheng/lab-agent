import io
import logging
from pathlib import Path

import pytest
from docx import Document as DocxDocument
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import select

from app.api import app as api_router
from app.core.database import get_db
from app.core.exceptions import BusinessException, register_exception_handlers
from app.core.kb_parser import KbParseError, parse_document, safe_filename
from app.core.middleware import RequestContextMiddleware
from app.core.password import hash_password
from app.models import KbChunk, KbDocument, User, UserRoles
from app.models.base import Base
from app.schemas.kb import KbUpdateRequest
from app.services import kb_document_service
from app.services.kb_index_service import ChromaVectorStore


@pytest.fixture()
def upload_root(tmp_path, monkeypatch):
    root = tmp_path / "kb_uploads"
    monkeypatch.setattr(kb_document_service, "KB_UPLOAD_DIR", root)
    return root


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(api_router)
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client


def _user(db, username="kb_admin", role="admin"):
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


def _upload(filename, content: bytes):
    return UploadFile(
        filename=filename,
        file=io.BytesIO(content),
        size=None,
    )


def _login(client, username):
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": "123456"},
    )
    assert response.json()["code"] == 200
    return {"Authorization": f"Bearer {response.json()['data']['token']}"}


def test_parse_md_txt_and_safe_filename(tmp_path):
    md = tmp_path / "规则.md"
    md.write_bytes("\ufeff# 标题\r\n\r\n内容".encode("utf-8"))
    txt = tmp_path / "说明.txt"
    txt.write_bytes("第一行\r\n第二行".encode("utf-8"))

    assert parse_document(md) == "# 标题\n\n内容"
    assert parse_document(txt) == "第一行\n第二行"
    assert safe_filename(r"..\上传\规则.md") == "规则.md"
    assert safe_filename("../../etc/passwd") == "passwd"

    with pytest.raises(KbParseError):
        safe_filename("../../")
    with pytest.raises(KbParseError):
        parse_document(tmp_path / "不支持.html")


def test_parse_docx(tmp_path):
    path = tmp_path / "说明.docx"
    document = DocxDocument()
    document.add_heading("实验规则", level=1)
    document.add_paragraph("进入实验室须穿实验服。")
    document.save(path)

    text = parse_document(path)
    assert "实验规则" in text
    assert "实验服" in text


def test_parse_pdf_samples(tmp_path):
    sample = (
        Path(__file__).resolve().parents[1]
        / "data"
        / "kb"
        / "documents"
        / "实验室预约与开放管理制度.pdf"
    )
    assert "实验室" in parse_document(sample)

    blank = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with blank.open("wb") as file:
        writer.write(file)
    assert parse_document(blank) == ""


def test_create_document_and_duplicate_hash(db, upload_root):
    admin = _user(db)
    first = kb_document_service.create_document(
        db, admin, _upload("预约规则.md", "# 预约规则\n\n内容".encode())
    )

    assert first.version == 1
    assert first.status == 1
    assert first.index_status == 0
    assert first.title == "预约规则"

    stored = db.get(KbDocument, first.id)
    assert stored.file_path is not None
    assert (upload_root / str(first.id) / "1" / "预约规则.md").exists()

    with pytest.raises(BusinessException) as exc:
        kb_document_service.create_document(
            db, admin, _upload("预约规则.md", "# 预约规则\n\n内容".encode())
        )
    assert exc.value.code == 409


def test_same_source_new_content_creates_next_version(db, upload_root):
    admin = _user(db)
    first = kb_document_service.create_document(
        db, admin, _upload("设备使用.md", b"version one")
    )
    second = kb_document_service.create_document(
        db, admin, _upload("设备使用.md", b"version two")
    )

    assert first.version == 1
    assert second.version == 2
    assert second.id != first.id


def test_upload_rejects_unsupported_empty_and_oversized_files(
    db, upload_root, monkeypatch
):
    admin = _user(db)

    with pytest.raises(BusinessException) as unsupported:
        kb_document_service.create_document(
            db, admin, _upload("script.js", b"alert(1)")
        )
    assert unsupported.value.code == 422

    with pytest.raises(BusinessException) as empty:
        kb_document_service.create_document(db, admin, _upload("empty.md", b""))
    assert empty.value.code == 422

    monkeypatch.setattr(kb_document_service, "MAX_KB_FILE_SIZE", 10)
    with pytest.raises(BusinessException) as oversized:
        kb_document_service.create_document(
            db, admin, _upload("large.md", b"12345678901")
        )
    assert oversized.value.code == 413
    assert list(upload_root.rglob("*.part")) == []


def test_empty_pdf_is_marked_index_failed(db, upload_root, tmp_path):
    admin = _user(db)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    buffer = io.BytesIO()
    writer.write(buffer)

    result = kb_document_service.create_document(
        db, admin, _upload("空白.pdf", buffer.getvalue())
    )

    assert result.index_status == 3
    assert result.index_error == "未提取到文本"
    assert (upload_root / str(result.id) / "1" / "空白.pdf").exists()


def test_upload_uses_basename_for_path_traversal(db, upload_root):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload(r"..\上传\规则.md", b"# rules")
    )

    assert created.source_name == "规则.md"
    assert (upload_root / str(created.id) / "1" / "规则.md").exists()


def test_update_rejects_null_status(db, upload_root):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("规则.md", b"# rules")
    )

    with pytest.raises(BusinessException) as exc:
        kb_document_service.update_document(
            db, admin, created.id, KbUpdateRequest(title="新标题", status=None)
        )
    assert exc.value.code == 422


def test_batch_upload_returns_per_file_results(db, upload_root):
    admin = _user(db)

    result = kb_document_service.create_documents(
        db,
        admin,
        [
            _upload("规则一.md", b"# one"),
            _upload("规则二.md", b"# two"),
        ],
    )

    assert result.total == 2
    assert result.succeeded == 2
    assert result.failed == 0
    assert {item.source_name for item in result.items} == {"规则一.md", "规则二.md"}


def test_batch_upload_keeps_successful_files_when_one_fails(db, upload_root):
    admin = _user(db)
    kb_document_service.create_document(db, admin, _upload("规则.md", b"# same"))

    result = kb_document_service.create_documents(
        db,
        admin,
        [
            _upload("规则.md", b"# same"),
            _upload("新规则.md", b"# new"),
        ],
    )

    assert result.total == 2
    assert result.succeeded == 1
    assert result.failed == 1
    assert result.items[0].source_name == "新规则.md"
    assert result.errors[0].source_name == "规则.md"
    assert result.errors[0].code == 409


def test_batch_upload_rejects_more_than_ten_files(db, upload_root):
    admin = _user(db)
    files = [_upload(f"规则{i}.md", f"# {i}".encode()) for i in range(11)]

    with pytest.raises(BusinessException) as exc:
        kb_document_service.create_documents(db, admin, files)
    assert exc.value.code == 422


def test_update_list_and_delete_document(db, upload_root):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("规则.md", b"# rules")
    )

    updated = kb_document_service.update_document(
        db, admin, created.id, KbUpdateRequest(title="新标题", status=2)
    )
    assert updated.title == "新标题"
    assert updated.status == 2

    page = kb_document_service.get_document_page_list(
        db, page=1, page_size=10, keywords="新标题"
    )
    assert page.total == 1
    item = page.list[0].model_dump()
    assert "file_path" not in item
    assert item["source_name"] == "规则.md"

    kb_document_service.delete_document(db, admin, created.id)
    db.expire_all()
    assert db.get(KbDocument, created.id) is None
    assert not (upload_root / str(created.id)).exists()

    with pytest.raises(BusinessException) as missing:
        kb_document_service.get_document(db, created.id)
    assert missing.value.code == 404


def test_reindex_clears_chunks_and_resets_status(db, upload_root):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("规则.md", b"# rules")
    )
    document = db.get(KbDocument, created.id)
    document.index_status = 2
    db.add(
        KbChunk(
            document_id=document.id,
            chunk_index=0,
            content="旧内容",
            token_count=2,
        )
    )
    db.commit()

    result = kb_document_service.reindex_document(db, admin, document.id)
    db.expire_all()

    assert result.index_status == 0
    assert result.chunk_count == 0
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == document.id)
    ).all() == []


def test_indexing_document_cannot_be_deleted_or_reindexed(db, upload_root):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("规则.md", b"# rules")
    )
    document = db.get(KbDocument, created.id)
    document.index_status = 1
    db.commit()

    with pytest.raises(BusinessException) as delete_error:
        kb_document_service.delete_document(db, admin, document.id)
    assert delete_error.value.code == 409

    with pytest.raises(BusinessException) as reindex_error:
        kb_document_service.reindex_document(db, admin, document.id)
    assert reindex_error.value.code == 409


def test_student_cannot_upload_knowledge_document(db, upload_root):
    student = _user(db, username="kb_student", role="student")

    with pytest.raises(BusinessException) as exc:
        kb_document_service.create_document(
            db, student, _upload("规则.md", b"# rules")
        )
    assert exc.value.code == 403


def test_kb_batch_api(client, db, upload_root):
    _user(db, username="kb_batch_admin")
    headers = _login(client, "kb_batch_admin")

    response = client.post(
        "/api/kb/documents/batch",
        headers=headers,
        files=[
            ("files", ("规则一.md", b"# one", "text/markdown")),
            ("files", ("规则二.md", b"# two", "text/markdown")),
        ],
        data={"status": "1"},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["total"] == 2
    assert payload["succeeded"] == 2
    assert payload["failed"] == 0
    assert {item["source_name"] for item in payload["items"]} == {
        "规则一.md",
        "规则二.md",
    }

    listing = client.get("/api/kb/documents", headers=headers)
    assert listing.json()["data"]["total"] == 2


def test_kb_api_permissions_and_upload(client, db, upload_root):
    admin = _user(db, username="kb_api_admin")
    student = _user(db, username="kb_api_student", role="student")
    admin_headers = _login(client, "kb_api_admin")
    student_headers = _login(client, "kb_api_student")

    assert client.get("/api/kb/documents").status_code == 401
    assert (
        client.get("/api/kb/documents", headers=student_headers).status_code
        == 403
    )

    response = client.post(
        "/api/kb/documents",
        headers=admin_headers,
        files={"file": ("规则.md", "# rules".encode(), "text/markdown")},
        data={"title": "接口上传", "status": "1"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["title"] == "接口上传"

    listing = client.get("/api/kb/documents", headers=admin_headers)
    assert listing.status_code == 200
    assert listing.json()["data"]["total"] == 1
    assert "file_path" not in listing.json()["data"]["list"][0]

    document_id = payload["data"]["id"]
    updated = client.put(
        f"/api/kb/documents/{document_id}",
        headers=admin_headers,
        json={"status": 2},
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["status"] == 2

    deleted = client.delete(
        f"/api/kb/documents/{document_id}", headers=admin_headers
    )
    assert deleted.status_code == 200
    assert client.get(
        f"/api/kb/documents/{document_id}", headers=admin_headers
    ).status_code == 404


def _vector_store(tmp_path: Path) -> ChromaVectorStore:
    return ChromaVectorStore(
        persist_dir=tmp_path / "chroma",
        collection_name="kb_document_vectors",
        embedding_model="fake_embedding",
        embedding_dim=4,
    )


def _add_chunk(db, document_id: int, embedding_id: str) -> None:
    db.add(
        KbChunk(
            document_id=document_id,
            chunk_index=0,
            content="旧内容",
            token_count=2,
            embedding_id=embedding_id,
        )
    )
    db.commit()


def _add_vector(store: ChromaVectorStore, document_id: int, vector_id: str) -> None:
    store.replace_document_vectors(
        document_id=document_id,
        ids=[vector_id],
        embeddings=[[0.1, 0.2, 0.3, 0.4]],
        documents=["旧内容"],
        metadatas=[{"document_id": document_id, "title": "测试文档"}],
    )


class _FailingVectorStore:
    def delete_document_vectors(self, document_id: int):
        raise RuntimeError("chroma unavailable")


def test_delete_document_clears_db_chunks_file_and_vectors(db, upload_root, tmp_path):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("删除测试.md", b"# rules")
    )
    vector_id = f"vec-{created.id}"
    _add_chunk(db, created.id, vector_id)
    store = _vector_store(tmp_path)
    _add_vector(store, created.id, vector_id)
    document_dir = upload_root / str(created.id)
    assert document_dir.exists()
    assert store.get_document_vector_ids(created.id) == [vector_id]

    kb_document_service.delete_document(
        db, admin, created.id, vector_store=store
    )
    db.expire_all()

    assert db.get(KbDocument, created.id) is None
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == created.id)
    ).all() == []
    assert not document_dir.exists()
    assert store.get_document_vector_ids(created.id) == []


def test_delete_document_vector_failure_still_deletes_and_logs_warning(
    db, upload_root, tmp_path, caplog
):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("告警.md", b"# rules")
    )
    _add_chunk(db, created.id, f"vec-{created.id}")
    document_dir = upload_root / str(created.id)
    caplog.set_level(logging.WARNING)

    kb_document_service.delete_document(
        db, admin, created.id, vector_store=_FailingVectorStore()
    )
    db.expire_all()

    assert db.get(KbDocument, created.id) is None
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == created.id)
    ).all() == []
    assert not document_dir.exists()
    assert "知识库向量索引删除失败" in caplog.text


def test_delete_document_without_vector_store(db, upload_root):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("无向量库.md", b"# rules")
    )
    _add_chunk(db, created.id, f"vec-{created.id}")
    document_dir = upload_root / str(created.id)

    kb_document_service.delete_document(db, admin, created.id)
    db.expire_all()

    assert db.get(KbDocument, created.id) is None
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == created.id)
    ).all() == []
    assert not document_dir.exists()


def test_delete_indexing_document_returns_409_without_side_effects(
    db, upload_root, tmp_path
):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("索引中删除.md", b"# rules")
    )
    vector_id = f"vec-{created.id}"
    _add_chunk(db, created.id, vector_id)
    store = _vector_store(tmp_path)
    _add_vector(store, created.id, vector_id)
    document = db.get(KbDocument, created.id)
    document.index_status = 1
    db.commit()
    document_dir = upload_root / str(created.id)

    with pytest.raises(BusinessException) as exc:
        kb_document_service.delete_document(
            db, admin, created.id, vector_store=store
        )
    db.expire_all()

    assert exc.value.code == 409
    assert db.get(KbDocument, created.id) is not None
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == created.id)
    ).all()
    assert document_dir.exists()
    assert store.get_document_vector_ids(created.id) == [vector_id]


def test_reindex_document_clears_chunks_and_vectors(db, upload_root, tmp_path):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("重建.md", b"# rules")
    )
    vector_id = f"vec-{created.id}"
    _add_chunk(db, created.id, vector_id)
    store = _vector_store(tmp_path)
    _add_vector(store, created.id, vector_id)
    document = db.get(KbDocument, created.id)
    document.index_status = 2
    db.commit()
    document_dir = upload_root / str(created.id)

    result = kb_document_service.reindex_document(
        db, admin, created.id, vector_store=store
    )
    db.expire_all()

    assert result.index_status == 0
    assert result.chunk_count == 0
    assert result.indexed_at is None
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == created.id)
    ).all() == []
    assert store.get_document_vector_ids(created.id) == []
    assert document_dir.exists()


def test_reindex_document_vector_failure_still_queues_and_warns(
    db, upload_root, caplog
):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("重建告警.md", b"# rules")
    )
    _add_chunk(db, created.id, f"vec-{created.id}")
    caplog.set_level(logging.WARNING)

    result = kb_document_service.reindex_document(
        db, admin, created.id, vector_store=_FailingVectorStore()
    )
    db.expire_all()

    assert result.index_status == 0
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == created.id)
    ).all() == []
    assert "知识库向量索引删除失败" in caplog.text


def test_reindex_indexing_document_returns_409_without_deleting(
    db, upload_root, tmp_path
):
    admin = _user(db)
    created = kb_document_service.create_document(
        db, admin, _upload("索引中重建.md", b"# rules")
    )
    vector_id = f"vec-{created.id}"
    _add_chunk(db, created.id, vector_id)
    store = _vector_store(tmp_path)
    _add_vector(store, created.id, vector_id)
    document = db.get(KbDocument, created.id)
    document.index_status = 1
    db.commit()

    with pytest.raises(BusinessException) as exc:
        kb_document_service.reindex_document(
            db, admin, created.id, vector_store=store
        )
    db.expire_all()

    assert exc.value.code == 409
    assert db.get(KbDocument, created.id).index_status == 1
    assert db.scalars(
        select(KbChunk).where(KbChunk.document_id == created.id)
    ).all()
    assert store.get_document_vector_ids(created.id) == [vector_id]


def test_reindex_missing_document_returns_404(db):
    admin = _user(db)

    with pytest.raises(BusinessException) as exc:
        kb_document_service.reindex_document(db, admin, 999999)

    assert exc.value.code == 404