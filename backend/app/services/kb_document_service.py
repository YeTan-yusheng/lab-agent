import hashlib
import logging
import mimetypes
import shutil
import uuid
from pathlib import Path
from fastapi import UploadFile
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import BASE_DIR
from app.core.exceptions import BusinessException
from app.core.kb_lifecycle import KbDocumentStatus, KbErrorCode, KbIndexStatus
from app.core.pagination import paginate
from app.core.permissions import Capability, get_role_profile
from app.core.response import PageResponse
from app.models.kb_chunk import KbChunk
from app.models.kb_document import KbDocument
from app.models.user import User
from app.schemas.kb import (
    KbBatchUploadError,
    KbBatchUploadResponse,
    KbDocumentResponse,
    KbUpdateRequest,
)
from app.core.kb_parser import (
    MAX_KB_FILE_SIZE,
    SUPPORTED_KB_EXTENSIONS,
    KbParseError,
    parse_document,
    safe_filename,
)
from app.services.kb_index_service import ChromaVectorStore

logger = logging.getLogger(__name__)

KB_UPLOAD_DIR = BASE_DIR / "data" / "kb" / "uploads"
READ_CHUNK_SIZE = 1024 * 1024
MAX_BATCH_UPLOAD_FILES = 10


def _require_manage_kb(user: User) -> None:
    """检查用户是否有管理知识库的权限"""
    if not get_role_profile(user).has(Capability.manage_kb):
        raise BusinessException(code=403, message="无权限管理知识库")


def _validate_status(status: int) -> None:
    """验证知识库文档状态是否合法"""
    if status not in {
        KbDocumentStatus.DRAFT,
        KbDocumentStatus.ACTIVE,
        KbDocumentStatus.DISABLED,
    }:
        raise BusinessException(code=422, message="文档状态不合法")


def _validate_index_status(index_status: int) -> None:
    """验证知识库文档索引状态是否合法"""
    if index_status not in {
        KbIndexStatus.PENDING,
        KbIndexStatus.INDEXING,
        KbIndexStatus.READY,
        KbIndexStatus.FAILED,
    }:
        raise BusinessException(code=422, message="索引状态不合法")


def _get_document(db: Session, document_id: int) -> KbDocument:
    """根据 ID 获取知识库文档"""
    document = db.get(KbDocument, document_id)
    if document is None:
        raise BusinessException(
            code=404,
            message="知识库文档不存在",
            error_code=KbErrorCode.DOCUMENT_NOT_FOUND.value,
        )
    return document


def _validate_upload(file: UploadFile) -> tuple[str, str]:
    """验证上传文件是否符合要求"""
    try:
        filename = safe_filename(file.filename or "")
    except KbParseError as exc:
        raise BusinessException(
            code=422,
            message=str(exc),
            error_code=KbErrorCode.INVALID_FILE.value,
        ) from exc

    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_KB_EXTENSIONS:
        raise BusinessException(
            code=422,
            message=f"不支持的文件类型：{suffix or '无后缀'}",
            error_code=KbErrorCode.INVALID_FILE.value,
        )
    return filename, suffix


def _resolve_title(title: str | None, filename: str) -> str:
    """根据文件名或标题解析文档标题"""
    value = title.strip() if title is not None else Path(filename).stem
    if not value:
        raise BusinessException(code=422, message="文档标题不能为空")
    if len(value) > 200:
        raise BusinessException(code=422, message="文档标题不能超过 200 个字符")
    return value


def _mime_type(filename: str, content_type: str | None) -> str:
    """根据文件名和上传的 Content-Type 解析 MIME 类型"""
    value = (content_type or "").split(";", 1)[0].strip()
    if not value or len(value) > 100:
        value = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return value[:100]


def _save_to_temp(file: UploadFile) -> tuple[Path, int, str]:
    """将上传的文件保存到临时目录，并计算 SHA256 哈希值"""
    if file.size is not None and file.size > MAX_KB_FILE_SIZE:
        raise BusinessException(
            code=413,
            message="文件大小不能超过 10 MB",
            error_code=KbErrorCode.INVALID_FILE.value,
        )

    temp_dir = KB_UPLOAD_DIR / ".tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_path = temp_dir / f"{uuid.uuid4().hex}.part"
    digest = hashlib.sha256()
    total = 0

    try:
        with temp_path.open("wb") as target:
            while True:
                chunk = file.file.read(READ_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_KB_FILE_SIZE:
                    raise BusinessException(
                        code=413,
                        message="文件大小不能超过 10 MB",
                        error_code=KbErrorCode.INVALID_FILE.value,
                    )
                digest.update(chunk)
                target.write(chunk)
        if total == 0:
            raise BusinessException(
                code=422,
                message="文件内容为空",
                error_code=KbErrorCode.INVALID_FILE.value,
            )
        return temp_path, total, digest.hexdigest()
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _evaluate_index(path: Path) -> tuple[int, str | None]:
    """尝试解析文件内容，返回索引状态和错误信息"""
    try:
        text = parse_document(path)
    except KbParseError as exc:
        return int(KbIndexStatus.FAILED), str(exc)[:500]
    except Exception:
        logger.warning("kb_document_parse_unexpected", exc_info=True)
        return int(KbIndexStatus.FAILED), "文件解析失败"
    if not text.strip():
        return int(KbIndexStatus.FAILED), "未提取到文本"
    return int(KbIndexStatus.PENDING), None


def _relative_path(path: Path) -> str:
    """将绝对路径转换为相对于 BASE_DIR 的路径"""
    try:
        return path.relative_to(BASE_DIR).as_posix()
    except ValueError:
        return path.as_posix()


def _stored_path(value: str | None) -> Path | None:
    """将相对路径转换为绝对路径"""
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else BASE_DIR / path


def _cleanup_dir(document_id: int) -> None:
    """删除知识库文档的临时目录"""
    shutil.rmtree(KB_UPLOAD_DIR / str(document_id), ignore_errors=True)


def _delete_chroma_vectors(
    vector_store: ChromaVectorStore, document_id: int, request_id: str | None
) -> None:
    """删除知识库文档的向量索引"""
    try:
        vector_store.delete_document_vectors(document_id)
    except Exception:
        logger.warning(
            "知识库向量索引删除失败",
            extra={"document_id": document_id, "request_id": request_id},
            exc_info=True,
        )


def get_document_page_list(
    db: Session,
    page: int = 1,
    page_size: int = 10,
    keywords: str | None = None,
    status: int | None = None,
    index_status: int | None = None,
) -> PageResponse:
    if status is not None:
        _validate_status(status)
    if index_status is not None:
        _validate_index_status(index_status)

    stmt = select(KbDocument)
    if keywords and keywords.strip():
        pattern = f"%{keywords.strip()}%"
        stmt = stmt.where(
            or_(KbDocument.title.ilike(pattern), KbDocument.source_name.ilike(pattern))
        )
    if status is not None:
        stmt = stmt.where(KbDocument.status == status)
    if index_status is not None:
        stmt = stmt.where(KbDocument.index_status == index_status)

    items, total = paginate(
        db,
        stmt,
        page=page,
        page_size=page_size,
        order_by=KbDocument.id.desc(),
    )
    return PageResponse(
        list=[KbDocumentResponse.model_validate(item) for item in items],
        total=total,
    )


def get_document(db: Session, document_id: int) -> KbDocumentResponse:
    return KbDocumentResponse.model_validate(_get_document(db, document_id))


def create_document(
    db: Session,
    current_user: User,
    file: UploadFile,
    *,
    title: str | None = None,
    status: int = KbDocumentStatus.ACTIVE,
    request_id: str | None = None,
) -> KbDocumentResponse:
    _require_manage_kb(current_user)
    _validate_status(int(status))
    filename, _ = _validate_upload(file)
    document_title = _resolve_title(title, filename)

    temp_path, _, content_hash = _save_to_temp(file)
    document_dir: Path | None = None

    try:
        existing = (
            db.execute(select(KbDocument).where(KbDocument.source_name == filename))
            .scalars()
            .all()
        )
        if any(item.content_hash == content_hash for item in existing):
            raise BusinessException(
                code=409,
                message="内容未变化，请勿重复上传",
                error_code=KbErrorCode.DOCUMENT_CONFLICT.value,
            )
        version = max((item.version for item in existing), default=0) + 1

        document = KbDocument(
            title=document_title,
            source_name=filename,
            file_path=None,
            mime_type=_mime_type(filename, file.content_type),
            content_hash=content_hash,
            version=version,
            status=int(status),
            index_status=int(KbIndexStatus.PENDING),
            chunk_count=0,
            uploaded_by=current_user.id,
        )
        db.add(document)
        db.flush()

        document_dir = KB_UPLOAD_DIR / str(document.id) / str(version)
        document_dir.mkdir(parents=True, exist_ok=True)
        final_path = document_dir / filename
        shutil.move(str(temp_path), final_path)
        temp_path = None
        document.file_path = _relative_path(final_path)

        index_status, index_error = _evaluate_index(final_path)
        document.index_status = index_status
        document.index_error = index_error

        db.commit()
        db.refresh(document)
        logger.info(
            "kb_document_created",
            extra={
                "document_id": document.id,
                "source_name": filename,
                "version": version,
                "index_status": document.index_status,
                "request_id": request_id,
            },
        )
        return KbDocumentResponse.model_validate(document)
    except BusinessException:
        db.rollback()
        if document_dir is not None:
            shutil.rmtree(document_dir.parent, ignore_errors=True)
        raise
    except IntegrityError as exc:
        db.rollback()
        if document_dir is not None:
            shutil.rmtree(document_dir.parent, ignore_errors=True)
        raise BusinessException(
            code=409,
            message="文档版本冲突，请重试",
            error_code=KbErrorCode.DOCUMENT_CONFLICT.value,
        ) from exc
    except Exception:
        db.rollback()
        if document_dir is not None:
            shutil.rmtree(document_dir.parent, ignore_errors=True)
        logger.exception(
            "kb_document_create_failed",
            extra={"source_name": filename, "request_id": request_id},
        )
        raise
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def create_documents(
    db: Session,
    current_user: User,
    files: list[UploadFile],
    *,
    status: int = KbDocumentStatus.ACTIVE,
    request_id: str | None = None,
) -> KbBatchUploadResponse:
    _require_manage_kb(current_user)
    _validate_status(int(status))
    if not files:
        raise BusinessException(code=422, message="请选择至少一个文件")
    if len(files) > MAX_BATCH_UPLOAD_FILES:
        raise BusinessException(
            code=422,
            message=f"单次最多上传 {MAX_BATCH_UPLOAD_FILES} 个文件",
        )

    items: list[KbDocumentResponse] = []
    errors: list[KbBatchUploadError] = []
    for file in files:
        try:
            items.append(
                create_document(
                    db,
                    current_user,
                    file,
                    status=status,
                    request_id=request_id,
                )
            )
        except BusinessException as exc:
            errors.append(
                KbBatchUploadError(
                    source_name=file.filename or "",
                    code=exc.code,
                    message=exc.message,
                )
            )

    return KbBatchUploadResponse(
        total=len(files),
        succeeded=len(items),
        failed=len(errors),
        items=items,
        errors=errors,
    )


def update_document(
    db: Session,
    current_user: User,
    document_id: int,
    payload: KbUpdateRequest,
    *,
    request_id: str | None = None,
) -> KbDocumentResponse:
    _require_manage_kb(current_user)
    document = _get_document(db, document_id)
    data = payload.model_dump(exclude_unset=True)

    if "title" in data:
        title = (data["title"] or "").strip()
        if not title:
            raise BusinessException(code=422, message="文档标题不能为空")
        if len(title) > 200:
            raise BusinessException(code=422, message="文档标题不能超过 200 个字符")
        document.title = title

    if "status" in data:
        if data["status"] is None:
            raise BusinessException(code=422, message="文档状态不能为空")
        _validate_status(int(data["status"]))
        document.status = int(data["status"])

    db.commit()
    db.refresh(document)
    logger.info(
        "kb_document_updated",
        extra={"document_id": document.id, "request_id": request_id},
    )
    return KbDocumentResponse.model_validate(document)


def delete_document(
    db: Session,
    current_user: User,
    document_id: int,
    *,
    request_id: str | None = None,
    vector_store: ChromaVectorStore | None = None,
) -> None:
    _require_manage_kb(current_user)
    try:
        document = db.execute(
            select(KbDocument).where(KbDocument.id == document_id).with_for_update()
        ).scalar_one_or_none()
        if document is None:
            raise BusinessException(
                code=404,
                message="知识库文档不存在",
                error_code=KbErrorCode.DOCUMENT_NOT_FOUND.value,
            )
        if document.index_status == KbIndexStatus.INDEXING:
            raise BusinessException(
                code=409,
                message="文档正在索引，暂不能删除",
                error_code=KbErrorCode.DOCUMENT_CONFLICT.value,
            )

        stored_path = _stored_path(document.file_path)

        db.execute(delete(KbChunk).where(KbChunk.document_id == document_id))
        db.delete(document)
        db.commit()
    except Exception:
        db.rollback()
        raise

    if stored_path is not None:
        try:
            stored_path.unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "kb_document_file_cleanup_failed",
                extra={"document_id": document_id, "path": str(stored_path)},
                exc_info=True,
            )
    _cleanup_dir(document_id)

    if vector_store is not None:
        _delete_chroma_vectors(vector_store, document_id, request_id)

    logger.info(
        "kb_document_deleted",
        extra={"document_id": document_id, "request_id": request_id},
    )


def reindex_document(
    db: Session,
    current_user: User,
    document_id: int,
    *,
    request_id: str | None = None,
    vector_store: ChromaVectorStore | None = None,
) -> KbDocumentResponse:
    _require_manage_kb(current_user)

    try:
        result = db.execute(
            update(KbDocument)
            .where(
                KbDocument.id == document_id,
                KbDocument.index_status != KbIndexStatus.INDEXING,
            )
            .values(
                index_status=KbIndexStatus.PENDING,
                index_error=None,
                chunk_count=0,
                indexed_at=None,
            )
        )

        if result.rowcount != 1:
            db.rollback()
            exists = db.execute(
                select(KbDocument.id).where(KbDocument.id == document_id)
            ).scalar_one_or_none()
            if exists is None:
                raise BusinessException(
                    code=404,
                    message="知识库文档不存在",
                    error_code=KbErrorCode.DOCUMENT_NOT_FOUND.value,
                )
            raise BusinessException(
                code=409,
                message="文档正在索引，暂不能重新索引",
                error_code=KbErrorCode.DOCUMENT_CONFLICT.value,
            )

        db.execute(delete(KbChunk).where(KbChunk.document_id == document_id))
        document = db.execute(
            select(KbDocument).where(KbDocument.id == document_id)
        ).scalar_one_or_none()
        db.commit()
        db.refresh(document)

        response = KbDocumentResponse.model_validate(document)
    except Exception:
        db.rollback()
        raise

    if vector_store is not None:
        _delete_chroma_vectors(vector_store, document_id, request_id)

    logger.info(
        "kb_document_reindex_queued",
        extra={"document_id": document_id, "request_id": request_id},
    )
    return response
