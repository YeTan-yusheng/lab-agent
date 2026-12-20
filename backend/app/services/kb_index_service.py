import asyncio
import hashlib
import math
import time
import chromadb
import logging
from dataclasses import dataclass
from pathlib import Path
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session
from datetime import datetime, timedelta

from app.services.kb_embedding import (
    EmbeddingDimError,
    EmbeddingError,
    EmbeddingService,
    create_embedding_model,
)
from app.models.kb_document import KbDocument
from app.models.kb_chunk import KbChunk
from app.core.kb_parser import KbParseError, parse_document
from app.core.kb_chunker import split_text
from app.core.kb_lifecycle import KbIndexStatus
from app.core.database import SessionLocal
from app.schemas.kb import DocumentIndexResponse
from app.config import BASE_DIR
from app.config import settings

logger = logging.getLogger(__name__)


class ChromaVectorStoreError(Exception):
    """向量存储异常"""

    pass


@dataclass(frozen=True)
class VectorSearchHit:
    """向量存储检索结果"""

    embedding_id: str
    document_id: int
    chunk_index: int | None
    score: float
    distance: float


class ChromaVectorStore:
    def __init__(
        self,
        persist_dir: str | Path,
        collection_name: str,
        embedding_model: str,
        embedding_dim: int,
    ):
        if persist_dir is None or (
            isinstance(persist_dir, str) and persist_dir.strip() == ""
        ):
            raise ChromaVectorStoreError("Chroma 持久化目录未配置")
        if collection_name is None or collection_name.strip() == "":
            raise ChromaVectorStoreError("Chroma Collection 名称未配置")
        if embedding_model is None or embedding_model.strip() == "":
            raise ChromaVectorStoreError("Chroma 嵌入模型未配置")
        if (
            embedding_dim is None
            or isinstance(embedding_dim, bool)
            or not isinstance(embedding_dim, int)
            or embedding_dim <= 0
        ):
            raise EmbeddingDimError("Chroma 嵌入维度未配置或不合法")
        Path(persist_dir).mkdir(parents=True, exist_ok=True)
        self.persist_dir = persist_dir
        self.collection_name = collection_name.strip()
        self.embedding_model = embedding_model.strip()
        self.embedding_dim = embedding_dim
        self.collection = self._verify_collection()

    def query_vectors(
        self,
        query_embedding: list[float],
        *,
        top_k: int = 10,
        document_ids: list[int] | None = None,
        min_score: float | None = None,
    ) -> list[VectorSearchHit]:
        """向量查询检索"""
        if not isinstance(query_embedding, (list, tuple)):
            raise ChromaVectorStoreError("查询向量必须是列表或元组")
        if len(query_embedding) != self.embedding_dim:
            raise EmbeddingDimError(f"查询向量维度必须为 {self.embedding_dim}")
        for value in query_embedding:
            if isinstance(value, bool) or not isinstance(value, (float, int)):
                raise ChromaVectorStoreError("查询向量必须是浮点数列表")
            if not math.isfinite(value):
                raise ChromaVectorStoreError("查询向量必须是浮点数列表")
            value = float(value)
        if top_k <= 0 or document_ids == []:
            return []

        # 过滤重复文档ID
        seen = set()
        candidate_ids = []
        if document_ids is not None:
            for doc_id in document_ids:
                self._validate_document_id(doc_id)
                if doc_id not in seen:
                    seen.add(doc_id)
                    candidate_ids.append(doc_id)
            if not candidate_ids:
                return []

        total = self.count()
        if total == 0:
            return []
        n_results = min(top_k, total)

        query_kwargs = {
            "query_embeddings": [query_embedding],
            "n_results": n_results,
            "include": ["metadatas", "distances"],
        }
        if document_ids is not None:
            query_kwargs["where"] = {"document_id": {"$in": candidate_ids}}

        results = self.collection.query(**query_kwargs)

        vector_hits = []
        ids = (results.get("ids") or [[]])[0]
        metadatas = (results.get("metadatas") or [[]])[0]
        distances = (results.get("distances") or [[]])[0]

        for embedding_id, metadata, distance in zip(
            ids, metadatas, distances, strict=True
        ):
            metadata = metadata or {}
            document_id = metadata.get("document_id")
            chunk_index = metadata.get("chunk_index")

            if (
                embedding_id is None
                or document_id is None
                or distance is None
                or not isinstance(distance, (float, int))
            ):
                continue

            score = max(0.0, min(1.0, 1.0 - float(distance)))
            if min_score is not None and score < min_score:
                continue

            vector_hits.append(
                VectorSearchHit(
                    embedding_id=embedding_id,
                    document_id=document_id,
                    chunk_index=chunk_index,
                    score=score,
                    distance=float(distance),
                )
            )
        vector_hits = sorted(vector_hits, key=lambda x: (-x.score, x.embedding_id))

        return vector_hits[:top_k]

    def delete_document_vectors(self, document_id: int):
        """按文档删除向量存储"""
        self._validate_document_id(document_id)

        self.collection.delete(where={"document_id": document_id})
        logger.info(f"已删除文档ID '{document_id}' 的所有向量存储记录。")
        return

    def replace_document_vectors(
        self,
        document_id: int,
        ids: list,
        embeddings: list,
        documents: list,
        metadatas: list,
    ):
        """替换文档向量"""
        self._validate_document_id(document_id)

        if not (len(ids) == len(embeddings) == len(documents) == len(metadatas)):
            raise ChromaVectorStoreError(
                "ids、embeddings、documents 和 metadatas 的长度必须相同"
            )
        if len(ids) == 0:
            raise ChromaVectorStoreError("向量数据不能为空")
        if not len(set(ids)) == len(ids):
            raise ChromaVectorStoreError("向量 ID 不允许重复")
        for idx, id in enumerate(ids):
            if not isinstance(id, str) or id.strip() == "":
                raise ChromaVectorStoreError(f"第 {idx} 个向量的 ID 不合法")
        for embedding in embeddings:
            if not isinstance(embedding, list) or len(embedding) != self.embedding_dim:
                raise EmbeddingDimError(f"每个向量的维度必须为 {self.embedding_dim}")
        for document in documents:
            if not isinstance(document, str):
                raise ChromaVectorStoreError("每个文档必须是字符串类型")
        sanitized_metadatas = []
        for metadata in metadatas:
            if not isinstance(metadata, dict):
                raise ChromaVectorStoreError("每个元数据必须是字典类型")
            if metadata.get("document_id") != document_id:
                raise ChromaVectorStoreError("向量文档id不匹配")
            sanitized_metadata = {}
            for key, value in metadata.items():
                if key in {"file_path", "uploaded_by", "source", "status"}:
                    raise ChromaVectorStoreError(
                        f"元数据字段 '{key}' 是保留字段，不能使用"
                    )
                sanitized_metadata[key] = "" if value is None else value
            sanitized_metadatas.append(sanitized_metadata)
        # 删除旧向量
        self.delete_document_vectors(document_id)

        # 添加新向量
        self.collection.upsert(
            ids=ids,
            embeddings=embeddings,
            documents=documents,
            metadatas=sanitized_metadatas,
        )
        logger.info(f"已替换文档ID '{document_id}' 的向量存储记录。")

    def get_document_vector_ids(self, document_id: int) -> list:
        """获取文档所有向量ID"""
        self._validate_document_id(document_id)
        results = self.collection.get(where={"document_id": document_id}, include=[])
        return results.get("ids") if results.get("ids") is not None else []

    def count(self, document_id=None) -> int:
        """统计向量数量"""
        if document_id is None:
            return self.collection.count()
        return len(self.get_document_vector_ids(document_id))

    def _validate_document_id(self, document_id):
        """验证文档ID是否合法"""
        if (
            isinstance(document_id, bool)
            or not isinstance(document_id, int)
            or document_id <= 0
        ):
            raise ChromaVectorStoreError("文档ID不合法")

    def _verify_collection(self) -> chromadb.Collection:
        """验证集合是否存在，如果不存在则创建"""
        client = chromadb.PersistentClient(path=str(self.persist_dir))
        self._client = client

        expected_metadata = {
            "source": "kb",
            "hnsw:space": "cosine",
            "embedding_model": self.embedding_model,
            "embedding_dim": self.embedding_dim,
        }
        collection = client.get_or_create_collection(
            self.collection_name,
            metadata=expected_metadata,
        )
        meta = collection.metadata or {}

        if (
            meta.get("hnsw:space") != "cosine"
            or meta.get("embedding_model") != self.embedding_model
        ):
            raise ChromaVectorStoreError(
                f"Collection '{self.collection_name}' 已存在，但空间类型、嵌入模型不同。"
            )
        if meta.get("embedding_dim") != self.embedding_dim:
            raise EmbeddingDimError(
                f"Collection '{self.collection_name}' 已存在，但嵌入维度不同。"
            )
        return collection


def build_vector_store(
    settings, embedding_service: EmbeddingService
) -> ChromaVectorStore:
    """构建向量存储"""
    chroma_db_path = settings.chroma_db_path
    chroma_collection_name = settings.chroma_collection_name
    if (
        chroma_db_path is None
        or str(chroma_db_path).strip() == ""
        or chroma_collection_name is None
        or str(chroma_collection_name).strip() == ""
    ):
        raise ChromaVectorStoreError("Chroma 数据库路径或集合名称未配置")

    embedding_model = embedding_service.embedding_model
    embedding_dim = embedding_service.embedding_dim
    if not embedding_model or not embedding_dim:
        raise ChromaVectorStoreError("嵌入模型或维度未配置")

    return ChromaVectorStore(
        persist_dir=chroma_db_path,
        collection_name=chroma_collection_name,
        embedding_model=embedding_model,
        embedding_dim=embedding_dim,
    )


def _generate_unique_embedding_id(
    document_id: int, chunk_index: int, content: str
) -> str:
    """生成确定的唯一向量ID"""
    digest = hashlib.sha256()
    content = f"{document_id}-{chunk_index}:{content}"
    digest.update(content.encode("utf-8"))
    return digest.hexdigest()[:32]  # 取前32位作为唯一ID


def _validate_path(value: str | None, root_dir: str | Path = BASE_DIR) -> Path:
    """校验路径对应的是文件"""
    if (
        value is None
        or str(value).strip() == ""
        or root_dir is None
        or str(root_dir).strip() == ""
    ):
        raise FileNotFoundError("路径不能为空")
    try:
        base_path = Path(root_dir).resolve()
        value_path = Path(value).expanduser()
        candidate = value_path if value_path.is_absolute() else base_path / value_path
        document_path = candidate.resolve(strict=True)
        document_path.relative_to(base_path)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise FileNotFoundError("路径无效、文件不存在或不在允许目录内") from exc

    if not document_path.is_file():
        raise FileNotFoundError("路径不是文件")

    return document_path


def _sanitize_index_error(exc: Exception) -> str:
    """错误脱敏"""
    if isinstance(exc, OSError):
        return "原文件不存在或无法读取"
    elif isinstance(
        exc, (KbParseError, EmbeddingError, EmbeddingDimError, ChromaVectorStoreError)
    ):
        message = " ".join(str(exc).split())
        return message[:500] if message else "索引处理失败，请查看服务端日志"
    else:
        return "索引处理失败，请查看服务端日志"


def _mark_index_failed(
    db: Session, document_id: int, error_message: str, clear_chunk: bool
):
    """标记索引失败"""
    db.rollback()
    try:
        document = db.execute(
            select(KbDocument).where(KbDocument.id == document_id)
        ).scalar_one_or_none()
        if document is None:
            return
        document.index_status = KbIndexStatus.FAILED
        document.index_error = error_message
        if clear_chunk:
            document.chunk_count = 0
            document.indexed_at = None
            db.execute(delete(KbChunk).where(KbChunk.document_id == document_id))
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception(f"数据库异常-{exc}")
        raise


def index_document(
    db: Session,
    document_id: int,
    embedding_service: EmbeddingService,
    vector_store: ChromaVectorStore,
    now: datetime | None = None,
    request_id: str | None = None,
    root_dir: str | Path | None = None,
) -> DocumentIndexResponse:
    """索引文档向量"""
    stage = "index_document_start"
    chroma_written = False  # 是否成功写入Chroma数据库

    start_time = time.perf_counter()
    document = db.execute(
        select(KbDocument).where(KbDocument.id == document_id)
    ).scalar_one_or_none()
    if document is None:
        return DocumentIndexResponse(
            document_id=document_id,
            chunk_count=0,
            duration_ms=int(round((time.perf_counter() - start_time) * 1000)),
            request_id=request_id,
            found=False,
        )

    path = document.file_path
    title = document.title if document.title else ""
    source_name = document.source_name if document.source_name else ""

    try:
        stage = "validate_path"
        document_path = _validate_path(
            path, root_dir if root_dir is not None else BASE_DIR
        )

        stage = "parse_document"
        normalize_text = parse_document(document_path)

        stage = "split_text"
        chunks = split_text(normalize_text, title)

        if len(chunks) == 0:
            stage = "no_chunks"
            vector_store.delete_document_vectors(document_id)
            _mark_index_failed(
                db, document_id, error_message="未生成有效分块", clear_chunk=True
            )
            logger.info(f"文档ID '{document_id}' 未生成有效分块，已清空索引状态")
            return DocumentIndexResponse(
                document_id=document_id,
                chunk_count=0,
                duration_ms=int(round((time.perf_counter() - start_time) * 1000)),
                request_id=request_id,
                found=True,
                index_status=KbIndexStatus.FAILED,
                index_error="未生成有效分块",
            )

        embedding_ids = []
        for chunk in chunks:
            embedding_ids.append(
                _generate_unique_embedding_id(
                    document_id, chunk.chunk_index, chunk.content
                )
            )
        stage = "embedding"
        embeddings = embedding_service.documents_batch_embedding(
            [chunk.content for chunk in chunks]
        )

        stage = "vector_store"
        vector_store.replace_document_vectors(
            document_id,
            embedding_ids,
            embeddings,
            documents=[chunk.content for chunk in chunks],
            metadatas=[
                {
                    "document_id": document_id,
                    "chunk_index": chunk.chunk_index,
                    "title": title,
                    "source_name": source_name,
                    "heading": chunk.heading,
                }
                for chunk in chunks
            ],
        )
        chroma_written = True
        stage = "db_commit"
        document = db.execute(
            select(KbDocument).where(KbDocument.id == document_id)
        ).scalar_one_or_none()
        if document is None:
            try:
                vector_store.delete_document_vectors(document_id)
            except Exception as inner_exc:
                logger.warning(
                    f"文档ID '{document_id}' 索引失败，尝试清理Chroma向量存储时发生异常-{inner_exc}"
                )
            return DocumentIndexResponse(
                document_id=document_id,
                chunk_count=0,
                duration_ms=int(round((time.perf_counter() - start_time) * 1000)),
                request_id=request_id,
                found=False,
                index_status=None,
                index_error=None,
            )

        db.execute(delete(KbChunk).where(KbChunk.document_id == document_id))
        db.flush()
        db.add_all(
            [
                KbChunk(
                    document_id=document_id,
                    chunk_index=chunk.chunk_index,
                    content=chunk.content,
                    heading=chunk.heading,
                    token_count=chunk.token_count,
                    embedding_id=embedding_id,
                    char_start=chunk.char_start,
                    char_end=chunk.char_end,
                )
                for chunk, embedding_id in zip(chunks, embedding_ids, strict=True)
            ]
        )
        db.flush()
        db.execute(
            update(KbDocument)
            .where(KbDocument.id == document_id)
            .values(
                index_status=KbIndexStatus.READY,
                index_error=None,
                chunk_count=len(chunks),
                indexed_at=now or datetime.now(),
            )
        )
        db.commit()
        logger.info(f"文档ID '{document_id}' 的分块数据已保存到数据库，索引状态已更新")
        return DocumentIndexResponse(
            document_id=document_id,
            chunk_count=len(chunks),
            duration_ms=int(round((time.perf_counter() - start_time) * 1000)),
            request_id=request_id,
            found=True,
            index_status=KbIndexStatus.READY,
        )
    except Exception as exc:
        db.rollback()
        if chroma_written:
            try:
                vector_store.delete_document_vectors(document_id)
            except Exception as inner_exc:
                logger.warning(
                    f"文档ID '{document_id}' 索引失败，尝试清理Chroma向量存储时发生异常-{inner_exc}"
                )
        error_message = _sanitize_index_error(exc)
        logger.exception(
            f"文档ID '{document_id}' 索引失败，错误信息：{error_message}，错误位置：{stage}，耗时:{int(round((time.perf_counter() - start_time) * 1000))}，request-id:{request_id}"
        )
        _mark_index_failed(
            db, document_id, error_message=error_message, clear_chunk=False
        )
        return DocumentIndexResponse(
            document_id=document_id,
            chunk_count=0,
            duration_ms=int(round((time.perf_counter() - start_time) * 1000)),
            request_id=request_id,
            index_status=KbIndexStatus.FAILED,
            index_error=error_message[:500],
        )


def _recover_stale(db: Session, now: datetime) -> int:
    """恢复长时间未处理的索引任务"""
    stale_time = now - timedelta(minutes=settings.kb_index_max_minutes)
    result = db.execute(
        update(KbDocument)
        .where(
            KbDocument.index_status == KbIndexStatus.INDEXING,
            KbDocument.update_time < stale_time,
        )
        .values(index_status=KbIndexStatus.PENDING, update_time=now)
    )
    db.commit()
    recovered_count = result.rowcount or 0
    if recovered_count:
        logger.info(
            "kb_index_recovered",
            extra={
                "request_id": "system:kb_index",
                "recovered_count": recovered_count,
            },
        )
    return recovered_count


def process_kb_index(
    db: Session | None = None,
    *,
    now: datetime | None = None,
    embedding_service: EmbeddingService | None = None,
    vector_store: ChromaVectorStore | None = None,
    batch_size: int | None = None,
    root_dir: str | Path | None = None,
) -> int:
    """处理一批知识库索引任务；返回本次实际处理的文档数。"""
    owns_session = db is None
    if db is None:
        db = SessionLocal()

    now = now or datetime.now()
    batch_size = max(1, int(batch_size or settings.kb_index_batch_size))
    processed_count = 0

    try:
        embedding_service = embedding_service or create_embedding_model(settings)
        vector_store = vector_store or build_vector_store(settings, embedding_service)
        _recover_stale(db, now)
        while True:
            started_at = time.perf_counter()
            candidate_document_ids = db.scalars(
                select(KbDocument.id)
                .where(KbDocument.index_status == KbIndexStatus.PENDING)
                .order_by(KbDocument.id)
                .limit(batch_size)
            ).all()
            if not candidate_document_ids:
                break

            indexed_count = 0
            failed_count = 0
            claimed_count = 0
            for document_id in candidate_document_ids:
                claim = db.execute(
                    update(KbDocument)
                    .where(
                        KbDocument.id == document_id,
                        KbDocument.index_status == KbIndexStatus.PENDING,
                    )
                    .values(index_status=KbIndexStatus.INDEXING, update_time=now)
                )
                db.commit()
                if claim.rowcount != 1:
                    continue  # 其他进程已抢占，跳过
                claimed_count += 1

                try:
                    result = index_document(
                        db=db,
                        document_id=document_id,
                        embedding_service=embedding_service,
                        vector_store=vector_store,
                        now=now,
                        request_id=f"system:kb_index:{document_id}",
                        root_dir=root_dir if root_dir is not None else BASE_DIR,
                    )
                except Exception as e:
                    db.rollback()
                    logger.exception(
                        f"文档ID '{document_id}' 索引失败，错误信息：{e}",
                        extra={
                            "request_id": f"system:kb_index:{document_id}",
                            "document_id": f"{document_id}",
                        },
                    )
                    failed_count += 1
                    processed_count += 1
                    continue
                else:
                    if result.index_status == KbIndexStatus.READY:
                        indexed_count += 1
                    elif result.index_status == KbIndexStatus.FAILED:
                        failed_count += 1
                    processed_count += 1

            logger.info(
                "kb_index_batch",
                extra={
                    "request_id": "system:kb_index",
                    "candidate_count": len(candidate_document_ids),
                    "indexed_count": indexed_count,
                    "failed_count": failed_count,
                    "duration_ms": int(
                        round((time.perf_counter() - started_at) * 1000)
                    ),
                },
            )
            if len(candidate_document_ids) < batch_size or claimed_count == 0:
                break
        return processed_count
    except Exception:
        db.rollback()
        raise
    finally:
        if owns_session:
            db.close()


async def run_kb_index_scan(
    embedding_service: EmbeddingService | None = None,
    vector_store: ChromaVectorStore | None = None,
):
    """异步运行知识库索引扫描"""
    embedding_service = embedding_service or create_embedding_model(settings)
    vector_store = vector_store or build_vector_store(settings, embedding_service)

    while True:
        try:
            await asyncio.to_thread(
                process_kb_index,
                embedding_service=embedding_service,
                vector_store=vector_store,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "kb_index_scan_failed",
                extra={"request_id": "system:kb_index"},
            )
        await asyncio.sleep(settings.kb_index_interval_seconds)


def init_kb_index(settings) -> tuple[EmbeddingService, ChromaVectorStore] | None:
    """初始化知识库索引服务"""
    if not settings.kb_index_worker_enabled:
        return None
    if settings.embedding_backend.strip().lower() == "openai_compatible":
        if (
            settings.embedding_api_key is None
            or settings.embedding_api_key.strip() == ""
            or settings.embedding_base_url is None
            or settings.embedding_base_url.strip() == ""
        ):
            logger.warning("未配置 OpenAI 兼容 Embedding，跳过启动知识库索引 Worker")
            return None

    embedding_service = create_embedding_model(settings)
    vector_store = build_vector_store(settings, embedding_service)
    return embedding_service, vector_store
