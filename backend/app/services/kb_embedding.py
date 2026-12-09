import time
import re
import hashlib
import math
import unicodedata
import logging
from typing import Any, Protocol
from collections.abc import Callable, Sequence
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    OpenAI,
)

logger = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """Embedding异常"""

    pass


class EmbeddingDimError(EmbeddingError):
    """Embedding 向量维度异常"""

    pass


class EmbeddingService(Protocol):
    """Embedding 接口"""

    @property
    def embedding_model(self) -> str:
        """获取嵌入向量模型"""
        ...

    @property
    def embedding_dim(self) -> int:
        """获取嵌入向量维度"""
        ...

    def query_embedding(self, text: str) -> list[float]:
        """查询向量化"""
        ...

    def documents_batch_embedding(self, texts: Sequence[str]) -> list[list[float]]:
        """文档批量向量化"""
        ...


class FakeEmbeddingService:
    """Fake Embedding 服务，用于测试"""

    def __init__(self, embedding_dim: int = 1024):
        if embedding_dim <= 0:
            raise EmbeddingDimError("embedding_dim 必须大于 0")
        self._embedding_model = "fake_embedding"
        self._embedding_dim = embedding_dim

    @property
    def embedding_model(self) -> str:
        """获取嵌入向量模型"""
        return self._embedding_model

    @property
    def embedding_dim(self) -> int:
        """获取嵌入向量维度"""
        return self._embedding_dim

    def query_embedding(self, text: str) -> list[float]:
        """查询向量化"""
        feats = _extract_features(text)
        return _to_dense_vector(feats, self._embedding_dim, text)

    def documents_batch_embedding(self, texts: Sequence[str]) -> list[list[float]]:
        """文档批量向量化"""
        return [self.query_embedding(text) for text in texts]


class OpenAICompatibleEmbeddingService:
    """OpenAI 兼容的 Embedding 服务"""

    def __init__(
        self,
        client: Any | None = None,
        *,
        embedding_model: str | None = None,
        embedding_dim: int = 1024,
        embedding_batch_size: int = 16,
        embedding_timeout_seconds: int = 10,
        embedding_max_retries: int = 2,
        embedding_api_key: str | None = None,
        embedding_base_url: str | None = None,
        sleep: Callable[[float], None] | None = None,
        send_dimensions: bool = True,
    ):

        if embedding_model is None or embedding_model.strip() == "":
            raise EmbeddingError("embedding_model 不能为空")
        if embedding_dim <= 0:
            raise EmbeddingDimError("embedding_dim 必须大于 0")
        if embedding_batch_size <= 0:
            raise EmbeddingError("embedding_batch_size 必须大于 0")
        if embedding_timeout_seconds <= 0:
            raise EmbeddingError("embedding_timeout_seconds 必须大于 0")
        if embedding_max_retries < 0:
            raise EmbeddingError("embedding_max_retries 必须大于等于 0")
        if sleep is not None and not callable(sleep):
            raise EmbeddingError("sleep 必须是可调用的函数")

        if client is None:
            if embedding_api_key is None or embedding_api_key.strip() == "":
                raise EmbeddingError("embedding_api_key 不能为空")
            if embedding_base_url is None or embedding_base_url.strip() == "":
                raise EmbeddingError("embedding_base_url 不能为空")

        self._client = (
            client
            if client is not None
            else OpenAI(
                base_url=embedding_base_url.strip(),
                api_key=embedding_api_key.strip(),
                timeout=embedding_timeout_seconds,
                max_retries=0,
            )
        )
        self._model_name = embedding_model.strip()
        self._embedding_dim = embedding_dim
        self._embedding_batch_size = embedding_batch_size
        self._embedding_timeout_seconds = embedding_timeout_seconds
        self._embedding_max_retries = embedding_max_retries
        self._sleep = sleep if sleep else time.sleep
        self._send_dimensions = send_dimensions

    @property
    def embedding_model(self) -> str:
        """获取嵌入向量模型"""
        return self._model_name

    @property
    def embedding_dim(self) -> int:
        """获取嵌入向量维度"""
        return self._embedding_dim

    def query_embedding(self, text: str) -> list[float]:
        """查询向量化"""
        if text is None or text.strip() == "":
            raise EmbeddingError("text 不能为空")
        start_time = time.perf_counter()
        res = self._embed_batch_with_retries([text])

        end_time = time.perf_counter()
        logger.info(
            "查询向量化成功",
            extra={
                "model": self._model_name,
                "dim": self._embedding_dim,
                "text_count": 1,
                "batch_count": 1,
                "duration_ms": round((end_time - start_time) * 1000, 2),
            },
        )

        return res[0]

    def documents_batch_embedding(self, texts: Sequence[str]) -> list[list[float]]:
        """文档批量向量化"""
        if texts is None:
            raise EmbeddingError("texts 不能为空")
        if len(texts) == 0:
            return []

        for text in texts:
            if text is None or text.strip() == "":
                raise EmbeddingError("texts 中的文本不能为空")

        start_time = time.perf_counter()
        res = [None] * len(texts)
        for i in range(0, len(texts), self._embedding_batch_size):
            batch = texts[i : i + self._embedding_batch_size]
            res[i : i + len(batch)] = self._embed_batch_with_retries(batch)
        end_time = time.perf_counter()

        logger.info(
            "文档批量向量化成功",
            extra={
                "model": self._model_name,
                "dim": self._embedding_dim,
                "text_count": len(texts),
                "batch_count": (len(texts) + self._embedding_batch_size - 1)
                // self._embedding_batch_size,
                "duration_ms": round((end_time - start_time) * 1000, 2),
            },
        )

        return res

    def _embed_batch_once(self, batch: Sequence[str]) -> list[list[float]]:
        """单次批量向量化"""
        kwargs = {
            "model": self._model_name,
            "input": list(batch),
        }
        if self._send_dimensions:
            kwargs["dimensions"] = self._embedding_dim
        response = self._client.embeddings.create(**kwargs)

        data = getattr(response, "data", None)
        if data is None or len(data) != len(batch):
            raise EmbeddingError("嵌入向量化失败，返回数据异常")

        res_list = [None] * len(batch)

        for item in data:
            idx = getattr(item, "index", None)
            if (
                idx is None
                or isinstance(idx, bool)
                or not isinstance(idx, int)
                or idx < 0
                or idx >= len(batch)
            ):
                raise EmbeddingError("嵌入向量化失败，返回数据异常")
            if res_list[idx] is not None:
                raise EmbeddingError("嵌入向量化失败，返回数据异常")

            raw_vector = getattr(item, "embedding", None)
            if raw_vector is None or not isinstance(raw_vector, list):
                raise EmbeddingError("嵌入向量化失败，返回数据异常")
            if len(raw_vector) != self._embedding_dim:
                raise EmbeddingDimError("嵌入向量维度异常")
            # 逐元素数值校验
            vector: list[float] = []
            for v in raw_vector:
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise EmbeddingError("嵌入向量化失败，返回数据异常")
                v = float(v)
                if not math.isfinite(v):
                    raise EmbeddingError("嵌入向量化失败，返回数据异常")
                vector.append(v)
            res_list[idx] = vector
        return res_list

    def _embed_batch_with_retries(self, batch: Sequence[str]) -> list[list[float]]:
        """可重试的批量向量化"""
        for attempt in range(self._embedding_max_retries + 1):
            try:
                return self._embed_batch_once(batch)
            except EmbeddingError:
                raise
            except (APITimeoutError, APIConnectionError, APIStatusError) as exc:
                status_code = getattr(exc, "status_code", None)
                log_kwargs = {
                    "msg": "嵌入向量化失败，错误",
                    "extra": {
                        "error_type": type(exc).__name__,
                        "batch_size": len(batch),
                        "attempt": attempt,
                        "status_code": status_code,
                    },
                }

                if status_code is not None and (
                    status_code not in (408, 409, 429) and status_code < 500
                ):
                    logger.error(**log_kwargs)
                    raise EmbeddingError(
                        f"嵌入向量化失败，{type(exc).__name__} 错误 {status_code if status_code is not None else ''}"
                    ) from exc

                if attempt >= self._embedding_max_retries:
                    logger.error(**log_kwargs)
                    raise EmbeddingError(
                        f"嵌入向量化失败，{type(exc).__name__} 错误 {status_code if status_code is not None else ''}"
                    ) from exc

                logger.warning(**log_kwargs)
                if self._sleep is not None:
                    self._sleep(0.5 * (2**attempt))
            except Exception as exc:
                logger.error(
                    "嵌入向量化失败，错误",
                    extra={
                        "error_type": type(exc).__name__,
                        "batch_size": len(batch),
                        "attempt": attempt,
                    },
                )
                raise EmbeddingError("嵌入向量化失败，错误") from exc


def create_embedding_model(settings) -> EmbeddingService:
    """创建 Embedding 服务"""
    if settings.embedding_backend is None or settings.embedding_backend.strip() == "":
        raise EmbeddingError("embedding_backend 不能为空")

    embedding_backend = settings.embedding_backend.strip().lower()
    if embedding_backend == "fake_embedding":
        return FakeEmbeddingService(embedding_dim=settings.embedding_dim)
    elif embedding_backend == "openai_compatible":
        return OpenAICompatibleEmbeddingService(
            embedding_model=settings.embedding_model,
            embedding_api_key=settings.embedding_api_key,
            embedding_base_url=settings.embedding_base_url,
            embedding_dim=settings.embedding_dim,
            embedding_batch_size=settings.embedding_batch_size,
            embedding_timeout_seconds=settings.embedding_timeout_seconds,
            embedding_max_retries=settings.embedding_max_retries,
        )
    elif embedding_backend == "ollama":
        raise NotImplementedError("Ollama Embedding 服务尚未实现")
    elif embedding_backend == "fastembed":
        raise NotImplementedError("FastEmbed Embedding 服务尚未实现")

    raise EmbeddingError(f"不支持的 embedding_backend: {embedding_backend}")


ZH_RE = re.compile(r"[\u4e00-\u9fff]+")
TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9]+")


def _extract_features(text: str) -> list[str]:
    """提取文本特征，中文按字拆分，英文按单词拆分"""
    text = unicodedata.normalize("NFKC", text)
    feats = []
    for m in TOKEN_RE.finditer(text):
        s = m.group(0)

        if ZH_RE.fullmatch(s):  # 连续的中文拆分
            # 单个汉字
            feats.extend(list(s))
            # 相邻双字
            feats.extend(s[i : i + 2] for i in range(len(s) - 1))
        else:  # 英文数字连续词
            feats.append(s.lower())

    return feats


def _feature_bucket_sign(feat: str, n_buckets: int) -> tuple[int, int]:
    """把文本特征转成哈希桶"""
    if n_buckets <= 0:
        raise EmbeddingError("n_buckets 必须大于 0")
    digest = hashlib.blake2b(
        feat.encode("utf-8"),
        digest_size=16,
        key="kb_embedding".encode("utf-8"),
    ).digest()
    h = int.from_bytes(digest[:8], byteorder="little", signed=False)
    bucket = h % n_buckets
    sign = 1 if (digest[8] & 1) == 0 else -1
    return bucket, sign


def _to_dense_vector(
    feats: list[str], n_buckets: int, fallback_text: str
) -> list[float]:
    """把文本特征列表转成稠密向量"""
    dense_vec = [0.0] * n_buckets
    for feat in feats:
        bucket, sign = _feature_bucket_sign(feat, n_buckets)
        dense_vec[bucket] += sign

    norm = math.sqrt(sum(value * value for value in dense_vec))
    if norm == 0:
        bucket, _ = _feature_bucket_sign(fallback_text, n_buckets)
        dense_vec[bucket] = 1.0
        return dense_vec
    dense_vec = [value / norm for value in dense_vec]

    return dense_vec
