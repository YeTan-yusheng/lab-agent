import uuid
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import app as api_router
from app.core.database import get_db
from app.core.exceptions import BusinessException, register_exception_handlers
from app.core.middleware import RequestContextMiddleware
from app.core.password import hash_password
from app.models.ai import (
    AiActionConfirmation,
    AiMessage,
    AiRun,
    AiThread,
)
from app.models.base import Base
from app.models.user import User, UserRoles
from app.services.ai_thread_service import (
    finalize_thread_run,
    prepare_thread_run,
)


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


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


def _user(db, username: str, role: str = "student") -> User:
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


def _request(request_id: str = "req-thread-test") -> str:
    return request_id


def _run(
    db,
    thread: AiThread,
    user: User,
    *,
    request_id: str = "req-run",
    status: str = "running",
    started_at: datetime | None = None,
) -> AiRun:
    run = AiRun(
        thread_id=thread.id,
        user_id=user.id,
        request_id=request_id,
        trigger_type="chat",
        status=status,
        started_at=started_at or datetime.now(),
    )
    db.add(run)
    db.flush()
    return run


def _message(
    db,
    thread: AiThread,
    *,
    run: AiRun | None = None,
    role: str = "user",
    content: str = "消息",
    status: str = "completed",
) -> AiMessage:
    message = AiMessage(
        thread_id=thread.id,
        run_id=run.id if run else None,
        role=role,
        content=content,
        status=status,
    )
    db.add(message)
    db.flush()
    return message


def _confirmation(
    db, thread: AiThread, run: AiRun, user: User
) -> AiActionConfirmation:
    confirmation = AiActionConfirmation(
        thread_id=thread.id,
        run_id=run.id,
        user_id=user.id,
        tool_name="create_lab_reservation",
        required_capability="book_lab",
        payload_json='{"lab_id": 1}',
        display_summary="预约实验室 A101",
        status="pending",
        expires_at=datetime.now() + timedelta(minutes=10),
        request_id="req-confirm",
    )
    db.add(confirmation)
    db.flush()
    return confirmation


def test_thread_crud_and_detail_messages(db, client):
    user = _user(db, "thread_crud_user")
    headers = _login(client, user.username)

    created = client.post("/api/ai/threads", headers=headers)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["code"] == 200
    thread_data = body["data"]
    thread_id = thread_data["id"]
    assert str(uuid.UUID(thread_id)) == thread_id
    assert thread_data["title"] == "新对话"
    assert thread_data["user_id"] == user.id

    thread = db.get(AiThread, thread_id)
    _message(db, thread, role="user", content="用户问题", status="completed")
    assistant_message = _message(
        db, thread, role="assistant", content="助手回答", status="completed"
    )
    assistant_message.citations_json = '[{"source_name": "开放时间.md"}]'
    assistant_message.steps_json = '["search_lab_docs"]'
    db.commit()

    listing = client.get("/api/ai/threads", headers=headers)
    assert listing.status_code == 200
    list_data = listing.json()["data"]
    assert list_data["total"] == 1
    assert list_data["list"][0]["id"] == thread_id
    assert list_data["list"][0]["title"] == "新对话"

    detail = client.get(f"/api/ai/threads/{thread_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    detail_data = detail.json()["data"]
    assert detail_data["id"] == thread_id
    assert detail_data["title"] == "新对话"
    assert [item["content"] for item in detail_data["messages"]] == [
        "用户问题",
        "助手回答",
    ]
    assert [item["role"] for item in detail_data["messages"]] == [
        "user",
        "assistant",
    ]
    assert detail_data["messages"][1]["citations"] == [
        {"source_name": "开放时间.md"}
    ]
    assert detail_data["messages"][1]["steps"] == ["search_lab_docs"]

    deleted = client.delete(f"/api/ai/threads/{thread_id}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json()["code"] == 200
    assert deleted.json()["message"] == "删除成功"

    missing = client.get(f"/api/ai/threads/{thread_id}", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["error_code"] == "AI_THREAD_NOT_FOUND"


def test_thread_list_paginates_by_last_message_at_desc(db, client):
    user = _user(db, "thread_page_user")
    other = _user(db, "thread_page_other")
    base = datetime(2026, 1, 1, 10, 0, 0)
    t1 = AiThread(
        user_id=user.id,
        title="最早",
        last_message_at=base,
    )
    t2 = AiThread(
        user_id=user.id,
        title="中间",
        last_message_at=base + timedelta(minutes=1),
    )
    t3 = AiThread(
        user_id=user.id,
        title="最新",
        last_message_at=base + timedelta(minutes=2),
    )
    other_thread = AiThread(
        user_id=other.id,
        title="别人的最新",
        last_message_at=base + timedelta(minutes=10),
    )
    db.add_all([t1, t2, t3, other_thread])
    db.commit()
    headers = _login(client, user.username)

    page1 = client.get(
        "/api/ai/threads",
        params={"page": 1, "page_size": 2},
        headers=headers,
    )
    assert page1.status_code == 200
    data1 = page1.json()["data"]
    assert data1["total"] == 3
    assert [item["title"] for item in data1["list"]] == ["最新", "中间"]

    page2 = client.get(
        "/api/ai/threads",
        params={"page": 2, "page_size": 2},
        headers=headers,
    )
    assert page2.status_code == 200
    data2 = page2.json()["data"]
    assert data2["total"] == 3
    assert [item["title"] for item in data2["list"]] == ["最早"]


def test_thread_cross_user_access_returns_404(db, client):
    owner = _user(db, "thread_owner")
    intruder = _user(db, "thread_intruder")
    owner_headers = _login(client, owner.username)
    intruder_headers = _login(client, intruder.username)

    created = client.post("/api/ai/threads", headers=owner_headers)
    thread_id = created.json()["data"]["id"]

    detail = client.get(f"/api/ai/threads/{thread_id}", headers=intruder_headers)
    assert detail.status_code == 404
    assert detail.json()["error_code"] == "AI_THREAD_NOT_FOUND"

    deleted = client.delete(
        f"/api/ai/threads/{thread_id}", headers=intruder_headers
    )
    assert deleted.status_code == 404
    assert deleted.json()["error_code"] == "AI_THREAD_NOT_FOUND"

    listing = client.get("/api/ai/threads", headers=intruder_headers)
    assert listing.json()["data"]["total"] == 0


def test_thread_routes_require_login(client):
    assert client.get("/api/ai/threads").status_code == 401
    assert client.post("/api/ai/threads").status_code == 401
    assert client.get("/api/ai/threads/not-exists").status_code == 401
    assert client.delete("/api/ai/threads/not-exists").status_code == 401


def test_delete_thread_cascades_messages_runs_and_confirmations(db, client):
    owner = _user(db, "thread_delete_owner")
    other = _user(db, "thread_delete_other")
    headers = _login(client, owner.username)
    created = client.post("/api/ai/threads", headers=headers)
    thread_id = created.json()["data"]["id"]

    thread = db.get(AiThread, thread_id)
    run = _run(db, thread, owner)
    user_message = _message(db, thread, run=run, role="user", content="问题")
    assistant_message = _message(
        db, thread, run=run, role="assistant", content="回答"
    )
    confirmation = _confirmation(db, thread, run, owner)

    other_thread = AiThread(user_id=other.id, title="其他线程")
    db.add(other_thread)
    db.flush()
    other_run = _run(db, other_thread, other)
    other_message = _message(
        db, other_thread, run=other_run, role="user", content="保留"
    )
    db.commit()
    run_id = run.id
    user_message_id = user_message.id
    assistant_message_id = assistant_message.id
    confirmation_id = confirmation.id
    other_thread_id = other_thread.id
    other_message_id = other_message.id

    response = client.delete(f"/api/ai/threads/{thread_id}", headers=headers)
    assert response.status_code == 200
    db.expire_all()

    assert db.get(AiThread, thread_id) is None
    assert db.get(AiRun, run_id) is None
    assert db.get(AiMessage, user_message_id) is None
    assert db.get(AiMessage, assistant_message_id) is None
    assert db.get(AiActionConfirmation, confirmation_id) is None
    assert (
        db.scalar(
            select(func.count())
            .select_from(AiMessage)
            .where(AiMessage.thread_id == thread_id)
        )
        == 0
    )
    assert (
        db.scalar(
            select(func.count())
            .select_from(AiRun)
            .where(AiRun.thread_id == thread_id)
        )
        == 0
    )
    assert db.get(AiThread, other_thread_id) is not None
    assert db.get(AiMessage, other_message_id) is not None


def test_prepare_thread_run_updates_title_and_creates_records(db):
    user = _user(db, "prepare_user")
    thread = AiThread(user_id=user.id, title="新对话")
    db.add(thread)
    db.commit()
    content = "  这是一条超过二十四个字符的首条用户消息内容用于标题截取验证  \n第二行  "

    prepared = prepare_thread_run(
        _request("req-prepare"),
        db,
        user,
        thread.id,
        content,
    )

    clean_content = content.strip()
    assert prepared.thread_id == thread.id
    assert prepared.title == " ".join(clean_content.split())[:24]
    assert len(prepared.title) == 24
    assert prepared.request_id == "req-prepare"
    assert [(message.role, message.content) for message in prepared.history] == [
        ("user", clean_content)
    ]

    db.expire_all()
    saved_run = db.get(AiRun, prepared.run_id)
    assert saved_run is not None
    assert saved_run.status == "running"
    assert saved_run.trigger_type == "chat"
    assert saved_run.request_id == "req-prepare"
    assert saved_run.user_id == user.id
    user_message = db.get(AiMessage, prepared.user_message_id)
    assert user_message.role == "user"
    assert user_message.content == clean_content
    assert user_message.status == "completed"
    assert user_message.run_id == prepared.run_id
    assistant_message = db.get(AiMessage, prepared.assistant_message_id)
    assert assistant_message.role == "assistant"
    assert assistant_message.content == ""
    assert assistant_message.status == "streaming"
    assert assistant_message.run_id == prepared.run_id
    saved_messages = db.scalars(
        select(AiMessage)
        .where(AiMessage.thread_id == thread.id)
        .order_by(AiMessage.id.asc())
    ).all()
    assert [(message.role, message.status) for message in saved_messages] == [
        ("user", "completed"),
        ("assistant", "streaming"),
    ]


def test_prepare_thread_run_busy_returns_409(db):
    user = _user(db, "prepare_busy_user")
    thread = AiThread(user_id=user.id, title="新对话")
    db.add(thread)
    db.commit()

    prepared = prepare_thread_run(
        _request("req-busy-1"), db, user, thread.id, "第一条"
    )

    with pytest.raises(BusinessException) as exc_info:
        prepare_thread_run(_request("req-busy-2"), db, user, thread.id, "第二条")

    assert exc_info.value.code == 409
    assert exc_info.value.error_code == "AI_THREAD_BUSY"
    db.expire_all()
    assert (
        db.scalar(
            select(func.count())
            .select_from(AiMessage)
            .where(AiMessage.thread_id == thread.id)
        )
        == 2
    )
    assert (
        db.scalar(
            select(func.count())
            .select_from(AiRun)
            .where(AiRun.thread_id == thread.id)
        )
        == 1
    )
    assert db.get(AiRun, prepared.run_id).status == "running"


def test_prepare_thread_run_recovers_zombie_running_run(db):
    user = _user(db, "prepare_zombie_user")
    thread = AiThread(user_id=user.id, title="新对话")
    db.add(thread)
    db.commit()
    stale_run = _run(
        db,
        thread,
        user,
        request_id="req-stale",
        status="running",
        started_at=datetime.now() - timedelta(minutes=4),
    )
    db.commit()

    prepared = prepare_thread_run(
        _request("req-recover"), db, user, thread.id, "僵尸运行恢复"
    )

    db.expire_all()
    old_run = db.get(AiRun, stale_run.id)
    assert old_run is not None
    assert old_run.status == "failed"
    assert old_run.finished_at is not None
    assert old_run.error_code == "AI_RUN_STALE"
    assert prepared.run_id != stale_run.id
    new_run = db.get(AiRun, prepared.run_id)
    assert new_run is not None
    assert new_run.status == "running"
    assert [message.content for message in prepared.history] == ["僵尸运行恢复"]


def test_prepare_thread_run_validates_content_and_ownership(db):
    owner = _user(db, "prepare_owner")
    other = _user(db, "prepare_other")
    thread = AiThread(user_id=owner.id, title="新对话")
    db.add(thread)
    db.commit()

    with pytest.raises(BusinessException) as empty_exc:
        prepare_thread_run(_request(), db, owner, thread.id, "   ")
    assert empty_exc.value.code == 400
    assert empty_exc.value.error_code == "AI_MESSAGE_CONTENT_EMPTY"

    with pytest.raises(BusinessException) as owner_exc:
        prepare_thread_run(_request(), db, other, thread.id, "越权消息")
    assert owner_exc.value.code == 404
    assert owner_exc.value.error_code == "AI_THREAD_NOT_FOUND"


def test_finalize_thread_run_updates_message_run_and_thread(db):
    user = _user(db, "finalize_user")
    thread = AiThread(user_id=user.id, title="新对话")
    db.add(thread)
    db.commit()
    before_last_message_at = thread.last_message_at
    prepared = prepare_thread_run(
        _request("req-finalize"), db, user, thread.id, "问题"
    )

    result = finalize_thread_run(
        db,
        prepared.run_id,
        prepared.assistant_message_id,
        "最终回答内容",
        "completed",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        tool_call_count=2,
        latency_ms=123,
        model="test-model",
        citations_json='[{"source_name": "A.md"}]',
        steps_json='[{"tool": "search_lab_docs"}]',
    )

    assert result.run_id == prepared.run_id
    assert result.assistant_message_id == prepared.assistant_message_id
    assert result.thread_id == thread.id

    db.expire_all()
    run = db.get(AiRun, prepared.run_id)
    message = db.get(AiMessage, prepared.assistant_message_id)
    saved_thread = db.get(AiThread, thread.id)
    assert run.status == "completed"
    assert run.prompt_tokens == 10
    assert run.completion_tokens == 5
    assert run.total_tokens == 15
    assert run.tool_call_count == 2
    assert run.latency_ms == 123
    assert run.model == "test-model"
    assert run.error_code is None
    assert run.finished_at is not None
    assert message.content == "最终回答内容"
    assert message.status == "completed"
    assert message.citations_json == '[{"source_name": "A.md"}]'
    assert message.steps_json == '[{"tool": "search_lab_docs"}]'
    assert saved_thread.last_message_at >= before_last_message_at


def test_finalize_thread_run_failed_records_error_code(db):
    user = _user(db, "finalize_failed_user")
    thread = AiThread(user_id=user.id, title="新对话")
    db.add(thread)
    db.commit()
    prepared = prepare_thread_run(_request(), db, user, thread.id, "问题")

    result = finalize_thread_run(
        db,
        prepared.run_id,
        prepared.assistant_message_id,
        "部分输出",
        "failed",
        prompt_tokens=3,
        completion_tokens=1,
        total_tokens=4,
        tool_call_count=0,
        latency_ms=50,
        error_code="AI_UPSTREAM_ERROR",
    )

    assert result.run_id == prepared.run_id
    db.expire_all()
    run = db.get(AiRun, prepared.run_id)
    message = db.get(AiMessage, prepared.assistant_message_id)
    assert run.status == "failed"
    assert run.error_code == "AI_UPSTREAM_ERROR"
    assert run.finished_at is not None
    assert message.content == "部分输出"
    assert message.status == "failed"
