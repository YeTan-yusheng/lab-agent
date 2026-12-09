import logging
import math
from types import SimpleNamespace

import httpx
import pytest
from openai import APITimeoutError, APIStatusError

from app.services.kb_embedding import (
    EmbeddingDimError,
    EmbeddingError,
    FakeEmbeddingService,
    OpenAICompatibleEmbeddingService,
    create_embedding_model,
)


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    return dot / (left_norm * right_norm)


def _assert_valid_vector(vector: list[float], dim: int) -> None:
    assert len(vector) == dim
    assert all(math.isfinite(value) for value in vector)
    assert math.sqrt(sum(value * value for value in vector)) == pytest.approx(
        1.0, rel=1e-9, abs=1e-12
    )


@pytest.mark.parametrize("dim", [0, -8])
def test_invalid_dimension_is_rejected(dim):
    with pytest.raises(EmbeddingDimError):
        FakeEmbeddingService(dim)


def test_model_and_dimension_contract():
    service = FakeEmbeddingService(64)

    assert service.embedding_model == "fake_embedding"
    assert service.embedding_dim == 64


def test_query_vector_length_finiteness_and_norm():
    service = FakeEmbeddingService(128)
    vector = service.query_embedding("实验室周末开放时间")

    _assert_valid_vector(vector, 128)
    assert all(isinstance(value, float) for value in vector)


def test_batch_empty_and_multiple_documents():
    service = FakeEmbeddingService(64)

    assert service.documents_batch_embedding([]) == []

    texts = ["预约规则", "设备使用与维护", "安全规范"]
    vectors = service.documents_batch_embedding(texts)

    assert len(vectors) == len(texts)
    for vector in vectors:
        _assert_valid_vector(vector, 64)

    for text, vector in zip(texts, vectors):
        assert vector == service.query_embedding(text)


def test_same_text_is_deterministic_across_instances():
    first = FakeEmbeddingService(96)
    second = FakeEmbeddingService(96)

    assert first.query_embedding("同一段文本") == first.query_embedding("同一段文本")
    assert first.query_embedding("同一段文本") == second.query_embedding("同一段文本")
    assert first.documents_batch_embedding(["A", "B"]) == second.documents_batch_embedding(
        ["A", "B"]
    )


def test_nfkc_and_lowercase_normalization():
    service = FakeEmbeddingService(96)

    assert service.query_embedding("Lab") == service.query_embedding("lab")
    assert service.query_embedding("Ａ１０１") == service.query_embedding("A101")


def test_semantic_similarity_distinguishes_related_and_unrelated():
    service = FakeEmbeddingService(256)
    question = "实验室周末开放时间"
    related = "周末实验室几点开放"
    unrelated = "危险化学品废弃物处理规范"

    assert _cosine(
        service.query_embedding(question), service.query_embedding(question)
    ) == pytest.approx(1.0, rel=1e-9)
    related_score = _cosine(
        service.query_embedding(question), service.query_embedding(related)
    )
    unrelated_score = _cosine(
        service.query_embedding(question), service.query_embedding(unrelated)
    )

    assert related_score > unrelated_score


@pytest.mark.parametrize(
    "text",
    ["", "   ", "！？。，...", "\u3000\t\n"],
)
def test_edge_texts_do_not_crash_or_produce_invalid_vectors(text):
    service = FakeEmbeddingService(64)

    vector = service.query_embedding(text)
    _assert_valid_vector(vector, 64)

    batch = service.documents_batch_embedding([text])
    assert len(batch) == 1
    _assert_valid_vector(batch[0], 64)
    assert batch[0] == vector


def test_edge_batch_keeps_output_aligned():
    service = FakeEmbeddingService(64)
    texts = ["", "   ", "！？。，..."]

    vectors = service.documents_batch_embedding(texts)

    assert len(vectors) == len(texts)
    for vector in vectors:
        _assert_valid_vector(vector, 64)


def _request() -> httpx.Request:
    return httpx.Request("POST", "http://test.local/v1/embeddings")


def _status_error(status_code: int, message: str = "embedding failed") -> APIStatusError:
    return APIStatusError(
        message,
        response=httpx.Response(status_code, request=_request()),
        body={"error": message},
    )


def _timeout_error() -> APITimeoutError:
    return APITimeoutError(request=_request())


def _response(vectors: list[list[float]], indexes: list[int] | None = None):
    data = []
    for position, vector in enumerate(vectors):
        index = indexes[position] if indexes is not None else position
        data.append(SimpleNamespace(index=index, embedding=vector))
    return SimpleNamespace(data=data)


class _FakeEmbeddings:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class _FakeClient:
    def __init__(self, results):
        self.embeddings = _FakeEmbeddings(results)


def _service(client, *, dim=4, batch_size=16, max_retries=2, sleep=None):
    return OpenAICompatibleEmbeddingService(
        client=client,
        embedding_model="test-embedding",
        embedding_dim=dim,
        embedding_batch_size=batch_size,
        embedding_timeout_seconds=1,
        embedding_max_retries=max_retries,
        sleep=sleep,
    )


def test_openai_single_query_and_request_contract():
    vector = [0.1, 0.2, 0.3, 0.4]
    client = _FakeClient([_response([vector])])
    service = _service(client)

    result = service.query_embedding("预约规则")

    assert result == vector
    assert client.embeddings.calls == [
        {
            "model": "test-embedding",
            "input": ["预约规则"],
            "dimensions": 4,
        }
    ]


def test_openai_batch_splits_and_preserves_order():
    client = _FakeClient(
        [
            _response([[0.1, 0.2, 0.3, 0.4], [0.2, 0.3, 0.4, 0.5]]),
            _response([[0.3, 0.4, 0.5, 0.6]]),
        ]
    )
    service = _service(client, batch_size=2)

    result = service.documents_batch_embedding(["甲", "乙", "丙"])

    assert result == [
        [0.1, 0.2, 0.3, 0.4],
        [0.2, 0.3, 0.4, 0.5],
        [0.3, 0.4, 0.5, 0.6],
    ]
    assert [call["input"] for call in client.embeddings.calls] == [
        ["甲", "乙"],
        ["丙"],
    ]


def test_openai_empty_batch_returns_empty_without_request():
    client = _FakeClient([])
    service = _service(client)

    assert service.documents_batch_embedding([]) == []
    assert client.embeddings.calls == []


def test_openai_restores_out_of_order_indexes():
    client = _FakeClient(
        [
            _response(
                [
                    [0.1, 0.2, 0.3, 0.4],
                    [0.5, 0.6, 0.7, 0.8],
                    [0.9, 1.0, 1.1, 1.2],
                ],
                indexes=[2, 0, 1],
            )
        ]
    )
    service = _service(client)

    result = service.documents_batch_embedding(["甲", "乙", "丙"])

    assert result == [
        [0.5, 0.6, 0.7, 0.8],
        [0.9, 1.0, 1.1, 1.2],
        [0.1, 0.2, 0.3, 0.4],
    ]


@pytest.mark.parametrize(
    "indexes",
    [
        [0, 0],
        [0, 2],
        [0, -1],
    ],
)
def test_openai_rejects_duplicate_or_out_of_range_indexes(indexes):
    client = _FakeClient(
        [
            _response(
                [[0.1, 0.2, 0.3, 0.4], [0.2, 0.3, 0.4, 0.5]],
                indexes=indexes,
            )
        ]
    )
    service = _service(client)

    with pytest.raises(EmbeddingError):
        service.documents_batch_embedding(["甲", "乙"])
    assert len(client.embeddings.calls) == 1


def test_openai_dimension_error_does_not_retry():
    client = _FakeClient([_response([[0.1, 0.2, 0.3]])])
    sleeps = []
    service = _service(client, sleep=sleeps.append)

    with pytest.raises(EmbeddingDimError):
        service.query_embedding("维度错误")
    assert len(client.embeddings.calls) == 1
    assert sleeps == []


def test_openai_nan_is_rejected():
    client = _FakeClient([_response([[0.1, float("nan"), 0.3, 0.4]])])
    service = _service(client)

    with pytest.raises(EmbeddingError):
        service.query_embedding("NaN")
    assert len(client.embeddings.calls) == 1


@pytest.mark.parametrize(
    "error_factory",
    [_timeout_error, lambda: _status_error(429)],
    ids=["timeout", "429"],
)
def test_openai_retryable_error_succeeds_with_backoff(error_factory):
    client = _FakeClient(
        [
            error_factory(),
            _response([[0.1, 0.2, 0.3, 0.4]]),
        ]
    )
    sleeps = []
    service = _service(client, sleep=sleeps.append)

    result = service.query_embedding("重试成功")

    assert result == [0.1, 0.2, 0.3, 0.4]
    assert len(client.embeddings.calls) == 2
    assert sleeps == [0.5]


@pytest.mark.parametrize(
    "error_factory",
    [_timeout_error, lambda: _status_error(429)],
    ids=["timeout", "429"],
)
def test_openai_retryable_error_exhausts_after_backoff(error_factory):
    client = _FakeClient([error_factory(), error_factory(), error_factory()])
    sleeps = []
    service = _service(client, max_retries=2, sleep=sleeps.append)

    with pytest.raises(EmbeddingError):
        service.query_embedding("重试耗尽")

    assert len(client.embeddings.calls) == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize("status_code", [400, 401])
def test_openai_client_errors_fail_immediately(status_code):
    client = _FakeClient([_status_error(status_code)])
    sleeps = []
    service = _service(client, max_retries=2, sleep=sleeps.append)

    with pytest.raises(EmbeddingError):
        service.query_embedding("不可重试")

    assert len(client.embeddings.calls) == 1
    assert sleeps == []


def test_openai_logs_do_not_leak_key_or_text(caplog):
    secret_key = "sk-secret-should-not-appear"
    secret_text = "敏感原文不应进入日志"
    client = _FakeClient([_status_error(429, message=secret_key)])
    service = _service(client, max_retries=0)
    caplog.set_level(logging.INFO)

    with pytest.raises(EmbeddingError) as exc_info:
        service.query_embedding(secret_text)

    assert secret_key not in caplog.text
    assert secret_text not in caplog.text
    assert secret_key not in str(exc_info.value)
    assert secret_text not in str(exc_info.value)


def _settings(**overrides):
    values = {
        "embedding_backend": "fake_embedding",
        "embedding_model": "text-embedding-v4",
        "embedding_api_key": "test-key",
        "embedding_base_url": "http://test.local/v1",
        "embedding_dim": 8,
        "embedding_batch_size": 4,
        "embedding_timeout_seconds": 3,
        "embedding_max_retries": 1,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_create_embedding_model_fake_and_openai_compatible():
    fake = create_embedding_model(_settings())
    assert isinstance(fake, FakeEmbeddingService)
    assert fake.embedding_dim == 8

    openai_service = create_embedding_model(
        _settings(embedding_backend="openai_compatible")
    )
    assert isinstance(openai_service, OpenAICompatibleEmbeddingService)
    assert openai_service.embedding_model == "text-embedding-v4"
    assert openai_service.embedding_dim == 8


@pytest.mark.parametrize(
    "backend, overrides",
    [
        ("", {}),
        ("unknown", {}),
        ("openai_compatible", {"embedding_api_key": None}),
        ("openai_compatible", {"embedding_base_url": None}),
    ],
)
def test_create_embedding_model_rejects_invalid_config(backend, overrides):
    with pytest.raises(EmbeddingError):
        create_embedding_model(_settings(embedding_backend=backend, **overrides))


@pytest.mark.parametrize("backend", ["ollama", "fastembed"])
def test_create_embedding_model_unimplemented_backends(backend):
    with pytest.raises(NotImplementedError):
        create_embedding_model(_settings(embedding_backend=backend))