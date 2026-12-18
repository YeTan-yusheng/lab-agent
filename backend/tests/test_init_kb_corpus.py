from datetime import datetime
from pathlib import Path

from docx import Document as DocxDocument
from sqlalchemy import select

from app.core.kb_lifecycle import KbIndexStatus
from app.models.kb_chunk import KbChunk
from app.models.kb_document import KbDocument
from app.services.kb_embedding import FakeEmbeddingService
from app.services.kb_index_service import ChromaVectorStore
from scripts.init_kb_corpus import (
    CorpusImportResult,
    CorpusIndexResult,
    CorpusRunResult,
    build_arg_parser,
    import_corpus,
    run_init_corpus,
    scan_corpus_files,
)
from app.config import KB_DIR
import scripts.init_kb_corpus as init_kb_corpus_module

DIM = 8
OLD_COLLECTION = "kb_corpus_old"
NEW_COLLECTION = "kb_corpus_new"


def _write_corpus(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    documents = root / "documents"
    documents.mkdir(parents=True)
    (root / "规则.md").write_text(
        "# 预约规则\n\n" + "预约必须提前提交并等待审核。" * 80,
        encoding="utf-8",
    )
    (root / "安全.md").write_text(
        "## 安全规范\n\n" + "进入实验室必须穿实验服。" * 80,
        encoding="utf-8",
    )
    docx = DocxDocument()
    docx.add_paragraph("实验附件说明。")
    docx.add_paragraph("设备使用后需要填写登记。" * 20)
    docx.save(documents / "附件说明.docx")

    uploads = root / "uploads"
    uploads.mkdir()
    (uploads / "应忽略.md").write_text("# 忽略\n\n不应被扫描。", encoding="utf-8")
    return root


def _store(tmp_path: Path, collection_name: str = OLD_COLLECTION) -> ChromaVectorStore:
    return ChromaVectorStore(
        persist_dir=tmp_path / "chroma",
        collection_name=collection_name,
        embedding_model="fake_embedding",
        embedding_dim=DIM,
    )


def _documents(db) -> list[KbDocument]:
    return list(
        db.scalars(select(KbDocument).order_by(KbDocument.id)).all()
    )


def _chunk_count(db, document_id: int) -> int:
    return len(
        db.scalars(
            select(KbChunk).where(KbChunk.document_id == document_id)
        ).all()
    )


def _resolve_path(root: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def test_scan_corpus_files_sorted_and_excludes_uploads(tmp_path):
    corpus = _write_corpus(tmp_path)

    files = scan_corpus_files(corpus)

    assert [path.name for path in files] == [
        "安全.md",
        "规则.md",
        "附件说明.docx",
    ]
    assert all("uploads" not in path.parts for path in files)


def test_first_import_and_index(db, tmp_path):
    corpus = _write_corpus(tmp_path)
    upload_dir = tmp_path / "uploaded"
    sources = {path: path.read_bytes() for path in scan_corpus_files(corpus)}
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    now = datetime(2026, 12, 11, 10, 0, 0)

    result = run_init_corpus(
        db,
        corpus,
        upload_dir,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
        now=now,
    )

    assert result.import_result.new_count == 3
    assert len(result.import_result.pending_ids) == 3
    assert result.import_result.failures == []
    assert result.index_result is not None
    assert result.index_result.ready == 3
    assert result.index_result.failed == 0
    assert result.index_result.mismatches == []

    documents = _documents(db)
    assert len(documents) == 3
    total_chunks = 0
    for document in documents:
        assert document.index_status == KbIndexStatus.READY
        assert document.chunk_count > 0
        assert document.indexed_at == now
        assert document.file_path is not None
        copied = _resolve_path(tmp_path, document.file_path)
        assert copied.exists()
        assert upload_dir in copied.parents
        count = _chunk_count(db, document.id)
        total_chunks += count
        assert count == document.chunk_count
        assert store.count(document.id) == count
    assert store.count() == total_chunks
    assert all(path.read_bytes() == content for path, content in sources.items())


def test_second_run_is_idempotent(db, tmp_path):
    corpus = _write_corpus(tmp_path)
    upload_dir = tmp_path / "uploaded"
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    run_init_corpus(
        db,
        corpus,
        upload_dir,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
    )
    documents_before = _documents(db)

    second = import_corpus(db, corpus, upload_dir, root_dir=tmp_path)

    assert second.new_count == 0
    assert second.upgraded_count == 0
    assert second.skipped_count == 3
    assert second.pending_ids == []
    documents_after = _documents(db)
    assert [doc.id for doc in documents_after] == [
        doc.id for doc in documents_before
    ]
    assert all(doc.version == 1 for doc in documents_after)


def test_source_change_creates_next_version_and_indexes(db, tmp_path):
    corpus = _write_corpus(tmp_path)
    upload_dir = tmp_path / "uploaded"
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    run_init_corpus(
        db,
        corpus,
        upload_dir,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
    )

    (corpus / "规则.md").write_text(
        "# 预约规则\n\n" + "修改后的预约规则内容。" * 80,
        encoding="utf-8",
    )
    result = run_init_corpus(
        db,
        corpus,
        upload_dir,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
    )

    assert result.import_result.new_count == 0
    assert result.import_result.upgraded_count == 1
    assert len(result.import_result.pending_ids) == 1
    assert result.index_result is not None
    assert result.index_result.ready == 1

    versions = list(
        db.scalars(
            select(KbDocument)
            .where(KbDocument.source_name == "规则.md")
            .order_by(KbDocument.version)
        ).all()
    )
    assert [doc.version for doc in versions] == [1, 2]
    assert versions[1].index_status == KbIndexStatus.READY
    assert versions[1].chunk_count > 0
    assert _chunk_count(db, versions[1].id) == store.count(versions[1].id)


def test_failed_document_is_requeued_and_repaired_in_place(db, tmp_path):
    corpus = _write_corpus(tmp_path)
    upload_dir = tmp_path / "uploaded"
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)
    run_init_corpus(
        db,
        corpus,
        upload_dir,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
    )
    target = db.scalars(
        select(KbDocument).where(KbDocument.source_name == "规则.md")
    ).one()
    target_id = target.id
    target.index_status = KbIndexStatus.FAILED
    target.index_error = "previous failure"
    db.commit()
    count_before = len(_documents(db))

    result = run_init_corpus(
        db,
        corpus,
        upload_dir,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
    )

    assert result.import_result.new_count == 0
    assert result.import_result.upgraded_count == 0
    assert result.import_result.requeued_count == 1
    assert result.import_result.pending_ids == [target_id]
    assert len(_documents(db)) == count_before
    db.expire_all()
    saved = db.get(KbDocument, target_id)
    assert saved.index_status == KbIndexStatus.READY
    assert saved.index_error is None


def test_dry_run_and_no_index(db, tmp_path):
    corpus = _write_corpus(tmp_path)
    upload_dir = tmp_path / "uploaded"
    store = _store(tmp_path)
    embedding = FakeEmbeddingService(DIM)

    dry_result = run_init_corpus(
        db,
        corpus,
        upload_dir,
        dry_run=True,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
    )

    assert dry_result.import_result.new_count == 3
    assert dry_result.index_result is None
    assert _documents(db) == []
    assert not upload_dir.exists()
    assert store.count() == 0

    no_index_result = run_init_corpus(
        db,
        corpus,
        upload_dir,
        no_index=True,
        embedding_service=embedding,
        vector_store=store,
        root_dir=tmp_path,
    )

    assert no_index_result.import_result.new_count == 3
    assert no_index_result.index_result is None
    documents = _documents(db)
    assert len(documents) == 3
    assert all(doc.index_status == KbIndexStatus.PENDING for doc in documents)
    assert store.count() == 0
    assert all(_resolve_path(tmp_path, doc.file_path).exists() for doc in documents)


def test_blue_green_rebuild_with_new_collection(db, tmp_path):
    corpus = _write_corpus(tmp_path)
    upload_dir = tmp_path / "uploaded"
    old_store = _store(tmp_path, OLD_COLLECTION)
    embedding = FakeEmbeddingService(DIM)
    run_init_corpus(
        db,
        corpus,
        upload_dir,
        embedding_service=embedding,
        vector_store=old_store,
        root_dir=tmp_path,
    )
    documents = _documents(db)
    old_ids = {
        doc.id: set(old_store.get_document_vector_ids(doc.id))
        for doc in documents
    }
    old_total = old_store.count()
    assert old_total > 0

    new_store = _store(tmp_path, NEW_COLLECTION)
    result = run_init_corpus(
        db,
        corpus,
        upload_dir,
        rebuild=True,
        embedding_service=embedding,
        vector_store=new_store,
        root_dir=tmp_path,
    )

    assert result.import_result.new_count == 0
    assert result.import_result.skipped_count == 3
    assert result.index_result is not None
    assert result.index_result.ready == 3
    assert new_store.count() == old_total
    for doc in _documents(db):
        assert doc.index_status == KbIndexStatus.READY
        assert new_store.count(doc.id) == _chunk_count(db, doc.id)
    for doc_id, expected_ids in old_ids.items():
        assert set(old_store.get_document_vector_ids(doc_id)) == expected_ids
    assert old_store.count() == old_total


def test_main_returns_1_on_index_failure_and_warns_collection_switch(
    monkeypatch, tmp_path, capsys
):
    import scripts.seed as seed_module

    monkeypatch.setattr(init_kb_corpus_module.settings, "app_env", "development")
    monkeypatch.setattr(
        init_kb_corpus_module.settings,
        "test_database_url",
        f"sqlite:///{tmp_path / 'main.db'}",
    )
    monkeypatch.setattr(seed_module, "check_migration", lambda db: None)
    failed = CorpusRunResult(
        import_result=CorpusImportResult(new_count=1),
        index_result=CorpusIndexResult(
            total=1,
            ready=0,
            failed=1,
            mismatches=[{"document_id": 1, "chunk_count": 0, "vector_count": 1}],
        ),
    )
    monkeypatch.setattr(
        init_kb_corpus_module, "run_init_corpus", lambda *args, **kwargs: failed
    )

    code = init_kb_corpus_module.main(
        [
            "--target",
            "test",
            "--no-index",
            "--rebuild",
            "--collection-name",
            "kb_new",
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "不要切换 CHROMA_COLLECTION_NAME" in captured.err
    assert "INDEX_MISMATCH" in captured.err


def test_main_returns_0_on_success_and_prints_collection_switch(
    monkeypatch, tmp_path, capsys
):
    import scripts.seed as seed_module

    monkeypatch.setattr(init_kb_corpus_module.settings, "app_env", "development")
    monkeypatch.setattr(
        init_kb_corpus_module.settings,
        "test_database_url",
        f"sqlite:///{tmp_path / 'main.db'}",
    )
    monkeypatch.setattr(seed_module, "check_migration", lambda db: None)
    success = CorpusRunResult(
        import_result=CorpusImportResult(new_count=1),
        index_result=CorpusIndexResult(total=1, ready=1),
    )
    monkeypatch.setattr(
        init_kb_corpus_module, "run_init_corpus", lambda *args, **kwargs: success
    )

    code = init_kb_corpus_module.main(
        [
            "--target",
            "test",
            "--no-index",
            "--collection-name",
            "kb_new",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "CHROMA_COLLECTION_NAME" in captured.out
    assert "不要切换" not in captured.err


def test_single_file_copy_failure_does_not_rollback_previous_imports(
    db, tmp_path, monkeypatch
):
    corpus = _write_corpus(tmp_path)
    upload_dir = tmp_path / "uploaded"
    original_ensure_copy = init_kb_corpus_module._ensure_copy

    def flaky_ensure_copy(source, upload, document, *, root_dir):
        if source.name == "规则.md":
            raise OSError("disk full")
        return original_ensure_copy(
            source, upload, document, root_dir=root_dir
        )

    monkeypatch.setattr(
        init_kb_corpus_module, "_ensure_copy", flaky_ensure_copy
    )

    result = import_corpus(db, corpus, upload_dir, root_dir=tmp_path)

    documents = _documents(db)
    assert {document.source_name for document in documents} == {
        "安全.md",
        "附件说明.docx",
    }
    assert result.new_count == 2
    assert len(result.pending_ids) == 2
    assert len(result.failures) == 1
    assert result.failures[0]["source_name"] == "规则.md"
    assert not list(upload_dir.rglob("规则.md"))


def test_real_builtin_corpus_scan_smoke():
    files = scan_corpus_files(KB_DIR)

    assert len(files) == 21
    assert sum(1 for path in files if path.suffix.lower() == ".md") == 17
    assert sum(1 for path in files if path.suffix.lower() in {".docx", ".pdf"}) == 4
    assert all(
        "uploads" not in path.relative_to(KB_DIR).parts for path in files
    )


def test_cli_parser_defaults_and_flags():
    parser = build_arg_parser()

    defaults = parser.parse_args([])
    assert defaults.target == "test"
    assert defaults.no_index is False
    assert defaults.rebuild is False
    assert defaults.collection_name is None
    assert defaults.dry_run is False

    parsed = parser.parse_args(
        [
            "--target",
            "main",
            "--no-index",
            "--rebuild",
            "--collection-name",
            "kb_new",
            "--dry-run",
        ]
    )
    assert parsed.target == "main"
    assert parsed.no_index is True
    assert parsed.rebuild is True
    assert parsed.collection_name == "kb_new"
    assert parsed.dry_run is True