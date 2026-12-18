"""导入内置知识库语料，并可选执行索引/重建。"""

import argparse
import mimetypes
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import BASE_DIR, KB_DIR, settings
from app.core.kb_lifecycle import KbDocumentStatus, KbIndexStatus
from app.core.kb_parser import (
    SUPPORTED_KB_EXTENSIONS,
    KbParseError,
    parse_document,
    sha256_file,
)
from app.models.kb_chunk import KbChunk
from app.models.kb_document import KbDocument
from app.services.kb_index_service import (
    ChromaVectorStore,
    build_vector_store,
    index_document,
)

ROOT_EXTENSIONS = frozenset({".md"})
DOCUMENT_EXTENSIONS = SUPPORTED_KB_EXTENSIONS


@dataclass
class CorpusImportResult:
    new_count: int = 0
    upgraded_count: int = 0
    skipped_count: int = 0
    requeued_count: int = 0
    pending_ids: list[int] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class CorpusIndexResult:
    total: int = 0
    ready: int = 0
    failed: int = 0
    mismatches: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)


@dataclass
class CorpusRunResult:
    import_result: CorpusImportResult
    index_result: CorpusIndexResult | None = None


def scan_corpus_files(corpus_dir: str | Path) -> list[Path]:
    """确定性扫描内置语料：根目录 md + documents 下的支持格式，排除 uploads。"""
    root = Path(corpus_dir)
    files: list[Path] = []
    if not root.exists():
        return files

    for path in sorted(root.iterdir(), key=lambda item: item.name):
        if path.is_file() and path.suffix.lower() in ROOT_EXTENSIONS:
            files.append(path)

    documents_dir = root / "documents"
    if documents_dir.is_dir():
        for path in sorted(
            documents_dir.rglob("*"), key=lambda item: item.as_posix()
        ):
            if not path.is_file():
                continue
            relative_parts = path.relative_to(root).parts
            if "uploads" in relative_parts:
                continue
            if path.suffix.lower() in DOCUMENT_EXTENSIONS:
                files.append(path)

    return files


def _latest_document(db: Session, source_name: str) -> KbDocument | None:
    return db.execute(
        select(KbDocument)
        .where(KbDocument.source_name == source_name)
        .order_by(KbDocument.version.desc())
        .limit(1)
    ).scalar_one_or_none()


def _title_for(path: Path) -> str:
    return path.stem[:200]


def _mime_type_for(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _resolve_under_root(value: str | Path, root_dir: str | Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    return Path(root_dir) / path


def _ensure_copy(
    source: Path,
    upload_dir: Path,
    document: KbDocument,
    *,
    root_dir: str | Path = BASE_DIR,
) -> None:
    root = Path(root_dir)
    current = (
        _resolve_under_root(document.file_path, root)
        if document.file_path
        else None
    )
    if current is not None and current.is_file():
        return
    target = upload_dir / str(document.id) / str(document.version) / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(source, target)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    try:
        document.file_path = target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        document.file_path = str(target)


def import_corpus(
    db: Session,
    corpus_dir: str | Path,
    upload_dir: str | Path,
    *,
    dry_run: bool = False,
    root_dir: str | Path = BASE_DIR,
) -> CorpusImportResult:
    """扫描并导入语料，复用 parse_document 校验和 SHA-256 去重。"""
    corpus_root = Path(corpus_dir)
    upload_root = Path(upload_dir)
    result = CorpusImportResult()

    for path in scan_corpus_files(corpus_root):
        source_name = path.name
        try:
            text = parse_document(path)
            if not text.strip():
                raise KbParseError("未提取到文本")
            content_hash = sha256_file(path)
        except Exception as exc:
            result.failures.append(
                {
                    "source_name": source_name,
                    "path": str(path),
                    "error": str(exc),
                }
            )
            continue

        existing = _latest_document(db, source_name)
        if existing is not None and existing.content_hash == content_hash:
            if existing.index_status in {
                KbIndexStatus.PENDING,
                KbIndexStatus.FAILED,
            }:
                if dry_run:
                    result.requeued_count += 1
                    result.pending_ids.append(existing.id)
                    continue
                try:
                    _ensure_copy(path, upload_root, existing, root_dir=root_dir)
                    with db.begin_nested():
                        existing.index_status = KbIndexStatus.PENDING
                        existing.index_error = None
                        db.flush()
                    db.commit()
                except Exception as exc:
                    db.rollback()
                    result.failures.append(
                        {
                            "source_name": source_name,
                            "path": str(path),
                            "error": f"重新入队失败: {exc}",
                        }
                    )
                    continue
                result.requeued_count += 1
                result.pending_ids.append(existing.id)
            else:
                result.skipped_count += 1
                if existing.index_status == KbIndexStatus.INDEXING:
                    result.warnings.append(
                        f"文档 {source_name} 正在索引，跳过本次导入"
                    )
            continue

        version = 1
        if existing is not None:
            version = existing.version + 1
        if dry_run:
            if existing is None:
                result.new_count += 1
            else:
                result.upgraded_count += 1
            continue

        try:
            with db.begin_nested():
                document = KbDocument(
                    title=_title_for(path),
                    source_name=source_name,
                    file_path=None,
                    mime_type=_mime_type_for(path),
                    content_hash=content_hash,
                    version=version,
                    status=1,
                    index_status=KbIndexStatus.PENDING,
                    chunk_count=0,
                    uploaded_by=None,
                )
                db.add(document)
                db.flush()
                _ensure_copy(path, upload_root, document, root_dir=root_dir)
            db.commit()
        except Exception as exc:
            db.rollback()
            result.failures.append(
                {
                    "source_name": source_name,
                    "path": str(path),
                    "error": str(exc),
                }
            )
            continue
        result.pending_ids.append(document.id)
        if existing is None:
            result.new_count += 1
        else:
            result.upgraded_count += 1

    if not dry_run:
        db.commit()
    return result


def index_corpus_documents(
    db: Session,
    document_ids: list[int],
    embedding_service,
    vector_store: ChromaVectorStore,
    *,
    root_dir: str | Path,
    now: datetime | None = None,
) -> CorpusIndexResult:
    """复用 index_document 逐文档索引，并核对向量数与 kb_chunks 数。"""
    result = CorpusIndexResult(total=len(document_ids))
    for document_id in document_ids:
        index_document(
            db,
            document_id,
            embedding_service,
            vector_store,
            now=now,
            request_id=f"init_kb_corpus:{document_id}",
            root_dir=root_dir,
        )

    for document_id in document_ids:
        document = db.get(KbDocument, document_id)
        chunk_count = (
            db.scalar(
                select(func.count())
                .select_from(KbChunk)
                .where(KbChunk.document_id == document_id)
            )
            or 0
        )
        vector_count = len(vector_store.get_document_vector_ids(document_id))
        if document is None or document.index_status != KbIndexStatus.READY:
            result.failed += 1
        else:
            result.ready += 1
        if chunk_count != vector_count or (
            document is not None and document.chunk_count != chunk_count
        ):
            result.mismatches.append(
                {
                    "document_id": document_id,
                    "chunk_count": chunk_count,
                    "vector_count": vector_count,
                    "document_chunk_count": (
                        document.chunk_count if document is not None else None
                    ),
                }
            )
    return result


def select_rebuild_document_ids(db: Session) -> tuple[list[int], list[dict]]:
    """蓝绿重建只选启用文档中每个来源的最新版本，跳过 INDEXING。"""
    documents = list(
        db.scalars(
            select(KbDocument)
            .where(KbDocument.status == KbDocumentStatus.ACTIVE)
            .order_by(KbDocument.source_name, KbDocument.version.desc())
        ).all()
    )
    latest: dict[str, KbDocument] = {}
    for document in documents:
        if document.source_name not in latest:
            latest[document.source_name] = document

    document_ids: list[int] = []
    skipped: list[dict] = []
    for document in sorted(latest.values(), key=lambda item: item.id):
        if document.index_status == KbIndexStatus.INDEXING:
            skipped.append(
                {
                    "document_id": document.id,
                    "source_name": document.source_name,
                    "reason": "indexing",
                }
            )
            continue
        document_ids.append(document.id)
    return document_ids, skipped


def run_init_corpus(
    db: Session,
    corpus_dir: str | Path,
    upload_dir: str | Path,
    *,
    dry_run: bool = False,
    no_index: bool = False,
    rebuild: bool = False,
    embedding_service=None,
    vector_store: ChromaVectorStore | None = None,
    root_dir: str | Path | None = None,
    now: datetime | None = None,
) -> CorpusRunResult:
    effective_root = root_dir if root_dir is not None else BASE_DIR
    import_result = import_corpus(
        db,
        corpus_dir,
        upload_dir,
        dry_run=dry_run,
        root_dir=effective_root,
    )
    if dry_run or no_index:
        return CorpusRunResult(import_result=import_result)

    rebuild_skipped: list[dict] = []
    if rebuild:
        document_ids, rebuild_skipped = select_rebuild_document_ids(db)
    else:
        document_ids = list(import_result.pending_ids)

    if not document_ids:
        return CorpusRunResult(
            import_result=import_result,
            index_result=CorpusIndexResult(
                total=len(rebuild_skipped), skipped=rebuild_skipped
            ),
        )
    if embedding_service is None or vector_store is None:
        raise ValueError("索引需要 embedding_service 和 vector_store")

    index_result = index_corpus_documents(
        db,
        document_ids,
        embedding_service,
        vector_store,
        root_dir=effective_root,
        now=now,
    )
    if rebuild_skipped:
        index_result.skipped.extend(rebuild_skipped)
        index_result.total += len(rebuild_skipped)
    return CorpusRunResult(
        import_result=import_result,
        index_result=index_result,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="导入内置知识库语料")
    parser.add_argument(
        "--target",
        choices=("test", "main"),
        default="test",
        help="写入测试库或主库，默认 test",
    )
    parser.add_argument(
        "--no-index",
        action="store_true",
        help="只导入文档记录和副本，不调用 embedding",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="全量重建模式，对所有文档重新执行索引",
    )
    parser.add_argument(
        "--collection-name",
        default=None,
        help="覆盖 Chroma collection 名称，配合 --rebuild 做蓝绿重建",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只扫描并汇报计划，不写数据库、不拷贝、不索引",
    )
    parser.add_argument("--force", action="store_true", help="非开发环境显式确认")
    return parser


def _mask_url(url: str) -> str:
    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:
        return "<invalid database url>"


def _print_summary(run_result: CorpusRunResult, dry_run: bool) -> None:
    imported = run_result.import_result
    prefix = "[dry-run] " if dry_run else ""
    print(
        f"{prefix}新增: {imported.new_count}, 升版本: {imported.upgraded_count}, "
        f"跳过: {imported.skipped_count}, 重新入队: {imported.requeued_count}, "
        f"失败: {len(imported.failures)}"
    )
    if run_result.index_result is not None:
        indexed = run_result.index_result
        print(
            f"索引: total={indexed.total}, ready={indexed.ready}, "
            f"failed={indexed.failed}, mismatches={len(indexed.mismatches)}"
        )


def _run_failed(run_result: CorpusRunResult) -> bool:
    if run_result.import_result.failures:
        return True
    indexed = run_result.index_result
    return bool(
        indexed is not None
        and (indexed.failed > 0 or indexed.mismatches or indexed.skipped)
    )


def _print_failures(run_result: CorpusRunResult) -> None:
    imported = run_result.import_result
    for failure in imported.failures:
        print(
            f"IMPORT_FAILED source={failure.get('source_name')} "
            f"error={failure.get('error')}",
            file=sys.stderr,
        )
    indexed = run_result.index_result
    if indexed is None:
        return
    if indexed.failed:
        print(f"INDEX_FAILED count={indexed.failed}", file=sys.stderr)
    for mismatch in indexed.mismatches:
        print(f"INDEX_MISMATCH {mismatch}", file=sys.stderr)
    for skipped in indexed.skipped:
        print(f"INDEX_SKIPPED {skipped}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    from scripts.seed import check_migration

    args = build_arg_parser().parse_args(argv)

    if settings.app_env == "production" and not args.force:
        print(
            "APP_ENV=production，拒绝执行；如确需执行请加 --force",
            file=sys.stderr,
        )
        return 2
    if settings.app_env not in ("development", "test") and not args.force:
        print(
            f"APP_ENV={settings.app_env} 不允许执行；如确需执行请加 --force",
            file=sys.stderr,
        )
        return 2

    target_url = (
        settings.database_url
        if args.target == "main"
        else settings.test_database_url
    )
    if not target_url:
        print("DATABASE_URL 或 TEST_DATABASE_URL 未配置", file=sys.stderr)
        return 2
    print(f"target database: {_mask_url(target_url)}")

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    try:
        engine = create_engine(target_url)
    except Exception as exc:
        print(f"数据库连接配置错误: {exc}", file=sys.stderr)
        return 2

    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    run_settings = settings
    if args.collection_name:
        run_settings = settings.model_copy(
            update={"chroma_collection_name": args.collection_name}
        )
    upload_dir = KB_DIR / "uploads" / "seed"

    try:
        with SessionLocal() as db:
            try:
                check_migration(db)
                embedding_service = None
                vector_store = None
                if not args.dry_run and not args.no_index:
                    from app.services.kb_embedding import create_embedding_model

                    embedding_service = create_embedding_model(run_settings)
                    vector_store = build_vector_store(run_settings, embedding_service)
                result = run_init_corpus(
                    db,
                    KB_DIR,
                    upload_dir,
                    dry_run=args.dry_run,
                    no_index=args.no_index,
                    rebuild=args.rebuild,
                    embedding_service=embedding_service,
                    vector_store=vector_store,
                    root_dir=BASE_DIR,
                )
                if args.dry_run:
                    db.rollback()
            except Exception as exc:
                db.rollback()
                print(f"init_kb_corpus failed: {exc}", file=sys.stderr)
                return 1
    finally:
        engine.dispose()

    _print_summary(result, args.dry_run)
    for warning in result.import_result.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if _run_failed(result):
        _print_failures(result)
        if args.rebuild or args.collection_name:
            print(
                "WARNING: 重建/新 collection 未通过校验，请不要切换 CHROMA_COLLECTION_NAME",
                file=sys.stderr,
            )
        print("init failed", file=sys.stderr)
        return 1
    if args.collection_name and result.index_result is not None:
        print(
            f"蓝绿重建完成：请将 CHROMA_COLLECTION_NAME 切换为 {args.collection_name}；"
            "回滚时保留旧 collection 和原配置。"
        )
    print("dry-run complete, no changes written" if args.dry_run else "init complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())