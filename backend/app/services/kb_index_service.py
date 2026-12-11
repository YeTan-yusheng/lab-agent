from pathlib import Path
import chromadb
import logging

from app.services.kb_embedding import EmbeddingDimError, EmbeddingService

logger = logging.getLogger(__name__)


class ChromaVectorStoreError(Exception):
    """向量存储异常"""

    pass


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
