import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import app as api_router
from app.config import Settings, settings as app_settings
from app.core.database import get_db
from app.core.exceptions import BusinessException, register_exception_handlers
from app.core.middleware import RequestContextMiddleware
from app.core.password import hash_password
from app.models.user import User, UserRoles
from app.schemas.kb import KbSearchCitation, KbSearchResponse, RETRIEVAL_METHOD
from app.services import kb_answer_service
from app.services.kb_answer_service import AnswerLlmClient, ask_kb


class _SearchRecorder:
    def __init__(self, response=None, *, exc: Exception | None = None):
        self.response = response
        self.exc = exc
        self.calls: list[dict] = []

    def __call__(self, db, query, **kwargs):
        self.calls.append({"db": db, "query": query, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response


class _StubLlm:
    model = "stub-llm"

    def __init__(self, *, content: str = "回答[1]", exc: Exception | None = None):
        self.content = content
        self.exc = exc
        self.calls: list[dict] = []

    def generate(self, *, system_prompt: str, question: str, user_prompt: str):
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "question": question,
                "user_prompt": user_prompt,
            }
        )
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(
            content=self.content,
            model=self.model,
            token_count=17,
        )


def _citation(
    chunk_id: int,
    score: float,
    content: str,
    *,
    title: str | None = None,
    source_name: str | None = None,
    heading: str | None = "章节",
    document_id: int = 1,
) -> KbSearchCitation:
    return KbSearchCitation(
        citation_id=f"doc:{document_id}-chunk:{chunk_id}",
        document_id=document_id,
        chunk_id=chunk_id,
        chunk_index=chunk_id,
        title=title or f"标题{chunk_id}",
        source_name=source_name or f"来源{chunk_id}.md",
        heading=heading,
        content=content,
        snippet=content[:40],
        score=score,
        vector_score=None,
        bm25_score=None,
    )


def _search_response(
    citations: list[KbSearchCitation],
    *,
    degraded: bool = False,
    method: RETRIEVAL_METHOD = RETRIEVAL_METHOD.HYBRID,
    duration_ms: int = 12,
) -> KbSearchResponse:
    return KbSearchResponse(
        query="q",
        results=citations,
        total=len(citations),
        duration_ms=duration_ms,
        degraded=degraded,
        retrieval_method=method,
    )


def _patch_search(monkeypatch, response=None, *, exc: Exception | None = None):
    recorder = _SearchRecorder(response, exc=exc)
    monkeypatch.setattr(kb_answer_service, "search_kb", recorder)
    return recorder


def test_ask_kb_returns_answer_with_aligned_citations(monkeypatch):
    low = _citation(2, 0.60, "低分片段")
    high = _citation(1, 0.90, "高分片段")
    search = _patch_search(monkeypatch, _search_response([low, high], duration_ms=23))
    llm = _StubLlm(content="开放时间见[1]，另有说明[2]。")
    vector_store = object()
    embedding_service = object()

    response = ask_kb(
        None,
        "  开放时间  ",
        top_k=3,
        vector_store=vector_store,
        embedding_service=embedding_service,
        llm_client=llm,
        settings=SimpleNamespace(),
        request_id="req-answer",
    )

    assert response.question == "开放时间"
    assert response.answer == "开放时间见[1]，另有说明[2]。"
    assert response.has_answer is True
    assert response.answer_degraded is False
    assert [item.chunk_id for item in response.citations] == [1, 2]
    assert response.retrieval.count == 2
    assert response.retrieval.degraded is False
    assert response.retrieval.retrieval_method == RETRIEVAL_METHOD.HYBRID
    assert response.retrieval.latency_ms == 23

    assert search.calls[0]["query"] == "开放时间"
    assert search.calls[0]["top_k"] == 3
    assert search.calls[0]["vector_store"] is vector_store
    assert search.calls[0]["embedding_service"] is embedding_service

    assert len(llm.calls) == 1
    prompt = llm.calls[0]["user_prompt"]
    assert llm.calls[0]["question"] == "开放时间"
    assert prompt.index("[1]") < prompt.index("[2]")
    assert "高分片段" in prompt
    assert "低分片段" in prompt


@pytest.mark.parametrize(
    "degraded, method",
    [
        (False, RETRIEVAL_METHOD.HYBRID),
        (True, RETRIEVAL_METHOD.BM25_ONLY),
    ],
)
def test_ask_kb_no_answer_never_calls_llm(monkeypatch, degraded, method):
    _patch_search(
        monkeypatch,
        _search_response(
            [],
            degraded=degraded,
            method=method,
            duration_ms=7,
        ),
    )
    llm = _StubLlm()

    response = ask_kb(
        None,
        "量子纠缠",
        llm_client=llm,
        settings=SimpleNamespace(),
        request_id="req-empty",
    )

    assert response.answer == "没有找到知识库依据"
    assert response.has_answer is False
    assert response.answer_degraded is False
    assert response.citations == []
    assert response.retrieval.count == 0
    assert response.retrieval.degraded is degraded
    assert response.retrieval.retrieval_method == method
    assert response.retrieval.latency_ms == 7
    assert llm.calls == []


def test_ask_kb_truncates_low_score_tail_and_aligns_citations(monkeypatch):
    low = _citation(
        3, 0.70, "低分" * 400, title="低分标题", source_name="低分来源.md"
    )
    high = _citation(
        1, 0.90, "高分" * 400, title="高分标题", source_name="高分来源.md"
    )
    mid = _citation(
        2, 0.80, "中分" * 400, title="中分标题", source_name="中分来源.md"
    )
    _patch_search(monkeypatch, _search_response([low, high, mid], duration_ms=11))
    llm = _StubLlm(content="回答[1][2]")

    response = ask_kb(
        None,
        "上下文截断测试",
        llm_client=llm,
        settings=SimpleNamespace(),
        request_id="req-truncate",
    )

    assert response.has_answer is True
    assert response.answer_degraded is False
    assert [item.chunk_id for item in response.citations] == [1, 2]
    assert response.retrieval.count == 2

    prompt = llm.calls[0]["user_prompt"]
    assert "[1]" in prompt
    assert "[2]" in prompt
    assert "[3]" not in prompt
    assert prompt.index("[1]") < prompt.index("[2]")
    assert "高分" in prompt
    assert "中分" in prompt
    assert "低分" not in prompt


def test_ask_kb_first_citation_overlong_is_not_cut_empty(monkeypatch):
    high = _citation(
        1,
        0.95,
        "超长" * 1600,
        title="超长标题",
        source_name="超长来源.md",
    )
    low = _citation(2, 0.50, "尾部低分片段", title="尾部分标题")
    _patch_search(monkeypatch, _search_response([low, high], duration_ms=13))
    llm = _StubLlm(content="超长首条回答[1]")

    response = ask_kb(
        None,
        "首条超长测试",
        llm_client=llm,
        settings=SimpleNamespace(),
        request_id="req-overlong",
    )

    assert response.has_answer is True
    assert response.answer_degraded is False
    assert [item.chunk_id for item in response.citations] == [1]
    assert response.retrieval.count == 1

    prompt = llm.calls[0]["user_prompt"]
    assert "[1]" in prompt
    assert "超长" in prompt
    assert "[2]" not in prompt
    assert "尾部低分片段" not in prompt


def test_ask_kb_answers_normally_when_retrieval_degraded_to_bm25(monkeypatch):
    citation = _citation(5, 0.42, "BM25 命中的开放时间片段")
    search = _patch_search(
        monkeypatch,
        _search_response(
            [citation],
            degraded=True,
            method=RETRIEVAL_METHOD.BM25_ONLY,
            duration_ms=9,
        ),
    )
    llm = _StubLlm(content="降级后仍可回答[1]")

    response = ask_kb(
        None,
        "开放时间",
        vector_store=None,
        embedding_service=None,
        llm_client=llm,
        settings=SimpleNamespace(),
        request_id="req-bm25",
    )

    assert response.answer == "降级后仍可回答[1]"
    assert response.has_answer is True
    assert response.answer_degraded is False
    assert response.retrieval.degraded is True
    assert response.retrieval.retrieval_method == RETRIEVAL_METHOD.BM25_ONLY
    assert [item.chunk_id for item in response.citations] == [5]
    assert search.calls[0]["vector_store"] is None
    assert search.calls[0]["embedding_service"] is None
    assert len(llm.calls) == 1


def test_ask_kb_returns_503_when_retrieval_infrastructure_fails(
    monkeypatch, caplog
):
    _patch_search(monkeypatch, exc=RuntimeError("search backend unavailable"))
    llm = _StubLlm()
    secret_question = "机密检索异常问题 开放时间"
    caplog.set_level(logging.WARNING)

    with pytest.raises(BusinessException) as exc_info:
        ask_kb(
            None,
            secret_question,
            llm_client=llm,
            settings=SimpleNamespace(),
            request_id="req-503",
        )

    assert exc_info.value.code == 503
    assert exc_info.value.message == "知识库暂时不可用"
    assert llm.calls == []
    assert "机密检索异常问题" not in caplog.text


@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_ask_kb_llm_failure_degrades_and_keeps_citations(
    monkeypatch, caplog, mode
):
    low = _citation(2, 0.60, "低分片段")
    high = _citation(1, 0.90, "高分片段")
    _patch_search(
        monkeypatch,
        _search_response([low, high], duration_ms=15),
    )
    if mode == "raise":
        llm = _StubLlm(exc=RuntimeError("llm unavailable"))
    else:
        llm = _StubLlm(content="   ")
    secret_question = "机密LLM问题 开放时间"
    caplog.set_level(logging.WARNING)

    response = ask_kb(
        None,
        secret_question,
        llm_client=llm,
        settings=SimpleNamespace(),
        request_id="req-llm-degraded",
    )

    assert response.answer_degraded is True
    assert response.has_answer is True
    assert response.answer.startswith("大模型暂时不可用")
    assert [item.chunk_id for item in response.citations] == [1, 2]
    assert response.retrieval.count == 2
    assert response.retrieval.degraded is False
    assert "机密LLM问题" not in caplog.text


def test_ask_kb_logs_do_not_leak_question_or_answer(monkeypatch, caplog):
    citation = _citation(1, 0.90, "开放时间参考资料")
    _patch_search(monkeypatch, _search_response([citation], duration_ms=5))
    secret_question = "机密问题ABC 开放时间"
    secret_answer = "机密回答XYZ 来源[1]"
    llm = _StubLlm(content=secret_answer)
    caplog.set_level(logging.INFO)

    response = ask_kb(
        None,
        secret_question,
        llm_client=llm,
        settings=SimpleNamespace(),
        request_id="req-log",
    )

    assert response.answer == secret_answer
    assert "机密问题ABC" not in caplog.text
    assert "机密回答XYZ" not in caplog.text
    assert any("检索回答成功" in record.getMessage() for record in caplog.records)


class _FakeCompletions:
    def __init__(self, response):
        self.response = response
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class _FakeOpenAIClient:
    def __init__(self, response):
        self.completions = _FakeCompletions(response)
        self.chat = SimpleNamespace(completions=self.completions)


class _FakeOpenAIFactory:
    def __init__(self, response=None):
        self.response = response or SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="测试回答"))],
            model="test-llm",
            usage=SimpleNamespace(total_tokens=21),
        )
        self.client = _FakeOpenAIClient(self.response)
        self.init_calls: list[dict] = []

    def __call__(self, **kwargs):
        self.init_calls.append(kwargs)
        return self.client


def _llm_settings(**overrides) -> Settings:
    values = {
        "llm_model": "test-llm",
        "llm_base_url": "https://llm.example.com/v1",
        "llm_api_key": "test-llm-key",
        "llm_timeout_seconds": 7,
    }
    values.update(overrides)
    settings = app_settings.model_copy(update=values)
    assert isinstance(settings, Settings)
    return settings


def test_answer_llm_client_messages_only_system_and_user(monkeypatch):
    factory = _FakeOpenAIFactory()
    monkeypatch.setattr(kb_answer_service, "OpenAI", factory)
    client = AnswerLlmClient(_llm_settings())

    user_prompt = "<reference_docs>[1] 开放时间每天八点到二十二点</reference_docs>"
    answer = client.generate(
        system_prompt="仅基于参考资料作答",
        question="开放时间？",
        user_prompt=user_prompt,
    )

    assert answer.content == "测试回答"
    assert answer.model == "test-llm"
    assert answer.token_count == 21
    assert len(factory.init_calls) == 1
    assert factory.init_calls[0]["base_url"] == "https://llm.example.com/v1"
    assert factory.init_calls[0]["api_key"] == "test-llm-key"
    assert factory.init_calls[0]["timeout"] == 7
    assert factory.init_calls[0]["max_retries"] == 0

    create_kwargs = factory.client.completions.calls[0]
    messages = create_kwargs["messages"]
    assert [message["role"] for message in messages] == ["system", "user"]
    assert all(message["role"] != "assistant" for message in messages)
    assert messages[0]["content"] == "仅基于参考资料作答"
    assert messages[1]["content"] == f"{user_prompt} 开放时间？"
    assert messages[1]["content"].count("<reference_docs>") == 1
    assert messages[1]["content"].count("</reference_docs>") == 1
    assert create_kwargs["model"] == "test-llm"
    assert create_kwargs["temperature"] == 0
    assert create_kwargs["timeout"] == 7


@pytest.mark.parametrize(
    "field, value",
    [
        ("llm_model", ""),
        ("llm_model", "   "),
        ("llm_base_url", ""),
        ("llm_api_key", ""),
    ],
)
def test_answer_llm_client_rejects_missing_config_on_construction(
    monkeypatch, field, value
):
    factory = _FakeOpenAIFactory()
    monkeypatch.setattr(kb_answer_service, "OpenAI", factory)

    with pytest.raises(BusinessException) as exc_info:
        AnswerLlmClient(_llm_settings(**{field: value}))

    assert exc_info.value.code == 500
    assert exc_info.value.message == "大模型配置不完整"
    assert factory.init_calls == []


def test_ask_kb_real_llm_client_receives_closed_reference_docs_and_no_assistant(
    monkeypatch,
):
    citation = _citation(1, 0.90, "开放时间每天八点到二十二点")
    _patch_search(monkeypatch, _search_response([citation], duration_ms=6))
    factory = _FakeOpenAIFactory()
    monkeypatch.setattr(kb_answer_service, "OpenAI", factory)
    settings = _llm_settings(llm_timeout_seconds=9)

    response = ask_kb(
        None,
        "开放时间？",
        llm_client=None,
        settings=settings,
        request_id="req-real-llm-client",
    )

    assert response.answer == "测试回答"
    assert response.answer_degraded is False
    create_kwargs = factory.client.completions.calls[0]
    messages = create_kwargs["messages"]
    assert [message["role"] for message in messages] == ["system", "user"]
    assert all(message["role"] != "assistant" for message in messages)
    user_content = messages[1]["content"]
    assert "<reference_docs>" in user_content
    assert user_content.count("</reference_docs>") == 1
    assert user_content.index("</reference_docs>") > user_content.index(
        "<reference_docs>"
    )
    assert "[1]" in user_content
    assert "开放时间每天八点到二十二点" in user_content
    assert create_kwargs["timeout"] == 9


@pytest.fixture()
def kb_answer_api(db):
    app = FastAPI()
    app.include_router(api_router)
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, app=app)


def _user(db, username: str, role: str) -> User:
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


def _login(client: TestClient, username: str) -> dict[str, str]:
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": "123456"},
    )
    assert response.json()["code"] == 200
    return {"Authorization": f"Bearer {response.json()['data']['token']}"}


def _patch_answer_llm(monkeypatch, llm: _StubLlm) -> None:
    monkeypatch.setattr(
        kb_answer_service,
        "AnswerLlmClient",
        lambda _settings: llm,
    )


@pytest.mark.parametrize(
    "username, role",
    [
        ("ask_student", "student"),
        ("ask_teacher", "teacher"),
        ("ask_admin", "admin"),
    ],
)
def test_kb_ask_api_all_roles_return_answer_citations_and_retrieval(
    db, kb_answer_api, monkeypatch, username, role
):
    high = _citation(1, 0.90, "开放时间每天八点到二十二点")
    low = _citation(2, 0.60, "补充说明")
    _patch_search(monkeypatch, _search_response([high, low], duration_ms=14))
    llm = _StubLlm(content="开放时间见[1][2]。")
    _patch_answer_llm(monkeypatch, llm)
    user = _user(db, username, role)
    headers = _login(kb_answer_api.client, user.username)

    response = kb_answer_api.client.post(
        "/api/kb/ask",
        json={"question": "开放时间？"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["answer"] == "开放时间见[1][2]。"
    assert data["has_answer"] is True
    assert data["answer_degraded"] is False
    assert [item["chunk_id"] for item in data["citations"]] == [1, 2]
    assert data["retrieval"]["count"] == 2
    assert data["retrieval"]["degraded"] is False
    assert data["retrieval"]["retrieval_method"] == "hybrid"
    assert data["retrieval"]["latency_ms"] == 14
    assert len(llm.calls) == 1


def test_kb_ask_api_requires_login(db, kb_answer_api):
    response = kb_answer_api.client.post(
        "/api/kb/ask",
        json={"question": "开放时间？"},
    )

    assert response.status_code == 401
    assert response.json()["code"] == 401


@pytest.mark.parametrize(
    "payload",
    [
        {"question": ""},
        {"question": "   \t\n"},
        {"question": "问" * 501},
        {"question": "开放时间？", "top_k": 0},
        {"question": "开放时间？", "top_k": 11},
    ],
)
def test_kb_ask_api_validation_422(db, kb_answer_api, payload):
    user = _user(db, "ask_student", "student")
    headers = _login(kb_answer_api.client, user.username)

    response = kb_answer_api.client.post(
        "/api/kb/ask",
        json=payload,
        headers=headers,
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == 422


def test_kb_ask_api_no_result_returns_200_without_calling_llm(
    db, kb_answer_api, monkeypatch
):
    _patch_search(
        monkeypatch,
        _search_response(
            [],
            degraded=False,
            method=RETRIEVAL_METHOD.HYBRID,
            duration_ms=4,
        ),
    )
    llm = _StubLlm()
    _patch_answer_llm(monkeypatch, llm)
    user = _user(db, "ask_student", "student")
    headers = _login(kb_answer_api.client, user.username)

    response = kb_answer_api.client.post(
        "/api/kb/ask",
        json={"question": "量子纠缠"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["answer"] == "没有找到知识库依据"
    assert data["has_answer"] is False
    assert data["answer_degraded"] is False
    assert data["citations"] == []
    assert data["retrieval"]["count"] == 0
    assert data["retrieval"]["degraded"] is False
    assert data["retrieval"]["latency_ms"] == 4
    assert llm.calls == []


def test_kb_ask_api_llm_failure_returns_200_degraded_with_citations(
    db, kb_answer_api, monkeypatch
):
    high = _citation(1, 0.90, "高分片段")
    low = _citation(2, 0.60, "低分片段")
    _patch_search(monkeypatch, _search_response([low, high], duration_ms=10))
    llm = _StubLlm(exc=RuntimeError("llm unavailable"))
    _patch_answer_llm(monkeypatch, llm)
    user = _user(db, "ask_student", "student")
    headers = _login(kb_answer_api.client, user.username)

    response = kb_answer_api.client.post(
        "/api/kb/ask",
        json={"question": "开放时间？"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["answer_degraded"] is True
    assert data["has_answer"] is True
    assert data["answer"].startswith("大模型暂时不可用")
    assert [item["chunk_id"] for item in data["citations"]] == [1, 2]
    assert data["retrieval"]["count"] == 2
    assert data["retrieval"]["degraded"] is False
    assert len(llm.calls) == 1


def test_kb_ask_api_retrieval_exception_returns_503_without_internal_details(
    db, kb_answer_api, monkeypatch
):
    _patch_search(
        monkeypatch,
        exc=RuntimeError("SECRET_INTERNAL_STACK_TOKEN"),
    )
    llm = _StubLlm()
    _patch_answer_llm(monkeypatch, llm)
    user = _user(db, "ask_student", "student")
    headers = _login(kb_answer_api.client, user.username)

    response = kb_answer_api.client.post(
        "/api/kb/ask",
        json={"question": "开放时间？"},
        headers=headers,
    )

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == 503
    assert body["message"] == "知识库暂时不可用"
    assert "SECRET_INTERNAL_STACK_TOKEN" not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" not in response.text
    assert llm.calls == []
