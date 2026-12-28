import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import (
    AgentToolCallingAudit,
    AiActionConfirmation,
    AiMessage,
    AiRun,
    AiThread,
    User,
    UserRoles,
)
from app.models.base import Base
from app.services import user_service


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


def _user(db, username: str, role: str = "student") -> User:
    user = User(
        username=username,
        password="hashed",
        name=username,
        role=role,
        status=1,
    )
    db.add(user)
    db.flush()
    db.add(UserRoles(user_id=user.id, role_code=role))
    db.flush()
    return user


def _thread(db, user: User, *, title: str = "会话") -> AiThread:
    thread = AiThread(user_id=user.id, title=title)
    db.add(thread)
    db.flush()
    return thread


def _run(
    db,
    thread: AiThread,
    user: User,
    *,
    request_id: str = "req-run",
    status: str = "running",
) -> AiRun:
    run = AiRun(
        thread_id=thread.id,
        user_id=user.id,
        request_id=request_id,
        trigger_type="chat",
        status=status,
        started_at=datetime.now(),
    )
    db.add(run)
    db.flush()
    return run


def _message(
    db,
    thread: AiThread,
    *,
    run: AiRun | None = None,
    message_id: int | None = None,
    role: str = "user",
    content: str = "你好",
    status: str = "completed",
) -> AiMessage:
    values = {
        "thread_id": thread.id,
        "run_id": run.id if run is not None else None,
        "role": role,
        "content": content,
        "status": status,
    }
    if message_id is not None:
        values["id"] = message_id
    message = AiMessage(**values)
    db.add(message)
    db.flush()
    return message


def _confirmation(
    db,
    thread: AiThread,
    run: AiRun,
    user: User,
    *,
    status: str = "pending",
    tool_name: str = "create_lab_reservation",
) -> AiActionConfirmation:
    confirmation = AiActionConfirmation(
        thread_id=thread.id,
        run_id=run.id,
        user_id=user.id,
        tool_name=tool_name,
        required_capability="book_lab",
        payload_json='{"lab_id": 1}',
        display_summary="预约实验室 A101，2099-01-01 09:00-10:00",
        status=status,
        expires_at=datetime.now() + timedelta(minutes=10),
        request_id="req-confirm",
    )
    db.add(confirmation)
    db.flush()
    return confirmation


def test_ai_thread_crud_defaults_and_uuid(db):
    user = _user(db, "thread_user")
    thread = AiThread(user_id=user.id)
    db.add(thread)
    db.commit()
    db.refresh(thread)

    parsed = uuid.UUID(thread.id)
    assert str(parsed) == thread.id
    assert thread.title == "新对话"
    assert thread.summary is None
    assert thread.summary_until_message_id is None
    assert isinstance(thread.last_message_at, datetime)
    assert AiThread.__table__.c.last_message_at.nullable is False

    second = _thread(db, user, title="第二个会话")
    db.commit()
    db.refresh(second)
    assert second.id != thread.id

    thread.title = "更新后的标题"
    thread.summary = "线程摘要"
    db.commit()
    db.refresh(thread)
    assert thread.title == "更新后的标题"
    assert thread.summary == "线程摘要"

    thread_id = thread.id
    db.delete(thread)
    db.commit()
    assert db.get(AiThread, thread_id) is None
    assert db.scalar(select(AiThread).where(AiThread.id == second.id)) is not None


def test_ai_run_crud_defaults_and_foreign_keys(db):
    user = _user(db, "run_user")
    thread = _thread(db, user)
    run = _run(db, thread, user, request_id="req-run-crud", status="running")
    db.commit()
    db.refresh(run)

    assert str(uuid.UUID(run.id)) == run.id
    assert run.thread_id == thread.id
    assert run.user_id == user.id
    assert run.trigger_type == "chat"
    assert run.status == "running"
    assert run.model is None
    assert run.prompt_tokens == 0
    assert run.completion_tokens == 0
    assert run.total_tokens == 0
    assert run.tool_call_count == 0
    assert run.latency_ms == 0
    assert run.error_code is None
    assert run.finished_at is None

    run.status = "completed"
    run.model = "test-model"
    run.prompt_tokens = 10
    run.completion_tokens = 5
    run.total_tokens = 15
    run.tool_call_count = 2
    run.latency_ms = 123
    run.finished_at = datetime.now()
    db.commit()
    db.refresh(run)
    assert run.status == "completed"
    assert run.total_tokens == 15
    assert run.latency_ms == 123
    assert run.finished_at is not None

    bad_run = AiRun(
        thread_id="00000000-0000-0000-0000-000000000000",
        user_id=user.id,
        request_id="req-bad-run",
        trigger_type="chat",
        status="failed",
        started_at=datetime.now(),
    )
    db.add(bad_run)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    run_id = run.id
    run = db.get(AiRun, run_id)
    db.delete(run)
    db.commit()
    assert db.get(AiRun, run_id) is None


def test_ai_message_crud_defaults_and_foreign_keys(db):
    user = _user(db, "message_user")
    thread = _thread(db, user)
    run = _run(db, thread, user)
    message = AiMessage(
        thread_id=thread.id,
        run_id=run.id,
        role="user",
        content="开放时间是什么？",
        status="completed",
    )
    db.add(message)
    db.commit()
    db.refresh(message)

    assert isinstance(message.id, int)
    assert message.id > 0
    assert message.thread_id == thread.id
    assert message.run_id == run.id
    assert message.role == "user"
    assert message.content == "开放时间是什么？"
    assert message.status == "completed"
    assert message.citations_json is None
    assert message.steps_json is None
    assert message.confirmation_id is None

    message.role = "assistant"
    message.content = "开放时间为每天八点到二十二点。"
    message.citations_json = "[]"
    message.steps_json = "[]"
    db.commit()
    db.refresh(message)
    assert message.role == "assistant"
    assert message.citations_json == "[]"

    bad_message = AiMessage(
        thread_id="00000000-0000-0000-0000-000000000000",
        role="user",
        content="bad",
        status="completed",
    )
    db.add(bad_message)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    bad_run_message = AiMessage(
        thread_id=thread.id,
        run_id="00000000-0000-0000-0000-000000000000",
        role="user",
        content="bad run",
        status="completed",
    )
    db.add(bad_run_message)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    message_id = message.id
    message = db.get(AiMessage, message_id)
    db.delete(message)
    db.commit()
    assert db.get(AiMessage, message_id) is None


def test_ai_action_confirmation_crud_defaults_and_foreign_keys(db):
    user = _user(db, "confirm_user")
    thread = _thread(db, user)
    run = _run(db, thread, user, status="waiting_confirmation")
    confirmation = _confirmation(db, thread, run, user)
    db.commit()
    db.refresh(confirmation)

    assert str(uuid.UUID(confirmation.id)) == confirmation.id
    assert confirmation.thread_id == thread.id
    assert confirmation.run_id == run.id
    assert confirmation.user_id == user.id
    assert confirmation.tool_name == "create_lab_reservation"
    assert confirmation.required_capability == "book_lab"
    assert confirmation.status == "pending"
    assert confirmation.decided_at is None
    assert confirmation.result_json is None
    assert confirmation.error_code is None
    assert confirmation.expires_at > datetime.now() - timedelta(minutes=1)

    confirmation.status = "confirmed"
    confirmation.decided_at = datetime.now()
    confirmation.result_json = '{"ok": true}'
    db.commit()
    db.refresh(confirmation)
    assert confirmation.status == "confirmed"
    assert confirmation.result_json == '{"ok": true}'

    bad_thread = AiActionConfirmation(
        thread_id="00000000-0000-0000-0000-000000000000",
        run_id=run.id,
        user_id=user.id,
        tool_name="create_lab_reservation",
        required_capability="book_lab",
        payload_json="{}",
        display_summary="bad",
        status="pending",
        expires_at=datetime.now() + timedelta(minutes=10),
        request_id="req-bad-confirm",
    )
    db.add(bad_thread)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    bad_run = AiActionConfirmation(
        thread_id=thread.id,
        run_id="00000000-0000-0000-0000-000000000000",
        user_id=user.id,
        tool_name="create_lab_reservation",
        required_capability="book_lab",
        payload_json="{}",
        display_summary="bad run",
        status="pending",
        expires_at=datetime.now() + timedelta(minutes=10),
        request_id="req-bad-confirm-run",
    )
    db.add(bad_run)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    confirmation_id = confirmation.id
    confirmation = db.get(AiActionConfirmation, confirmation_id)
    db.delete(confirmation)
    db.commit()
    assert db.get(AiActionConfirmation, confirmation_id) is None


def test_agent_tool_audit_new_columns_nullable_and_value_write(db):
    columns = {column["name"]: column for column in inspect(db.bind).get_columns(
        "agent_tool_calling_audit"
    )}
    assert columns["thread_id"]["nullable"] is True
    assert columns["run_id"]["nullable"] is True
    assert columns["latency_ms"]["nullable"] is True

    user = _user(db, "audit_user")
    empty_audit = AgentToolCallingAudit(
        user_id=user.id,
        roles='["student"]',
        capability="use_ai",
        tool_name="get_today",
        result="success",
        request_id="req-audit-null",
    )
    filled_audit = AgentToolCallingAudit(
        user_id=user.id,
        roles='["student"]',
        capability="use_ai",
        tool_name="search_lab_docs",
        result="success",
        request_id="req-audit-filled",
        thread_id="11111111-1111-1111-1111-111111111111",
        run_id="22222222-2222-2222-2222-222222222222",
        latency_ms=88,
    )
    db.add_all([empty_audit, filled_audit])
    db.commit()
    db.refresh(empty_audit)
    db.refresh(filled_audit)

    assert empty_audit.thread_id is None
    assert empty_audit.run_id is None
    assert empty_audit.latency_ms is None
    assert filled_audit.thread_id == "11111111-1111-1111-1111-111111111111"
    assert filled_audit.run_id == "22222222-2222-2222-2222-222222222222"
    assert filled_audit.latency_ms == 88

    filled_audit.latency_ms = 120
    db.commit()
    db.refresh(filled_audit)
    assert filled_audit.latency_ms == 120


def test_delete_user_cleans_full_ai_data_without_fk_errors(db):
    admin = _user(db, "ai_delete_admin", "admin")
    target = _user(db, "ai_delete_target", "student")
    other = _user(db, "ai_delete_other", "student")

    target_thread = _thread(db, target, title="目标用户会话")
    target_run = _run(db, target_thread, target, request_id="req-target-run")
    target_message = _message(
        db,
        target_thread,
        run=target_run,
        message_id=1001,
        content="目标用户消息",
        status="completed",
    )
    target_confirmation = _confirmation(db, target_thread, target_run, target)

    other_thread = _thread(db, other, title="其他用户会话")
    other_run = _run(db, other_thread, other, request_id="req-other-run")
    other_message = _message(
        db,
        other_thread,
        run=other_run,
        message_id=2001,
        content="其他用户消息",
        status="completed",
    )
    other_confirmation = _confirmation(db, other_thread, other_run, other)

    db.commit()
    target_id = target.id
    target_ids = {
        "thread_id": target_thread.id,
        "run_id": target_run.id,
        "message_id": target_message.id,
        "confirmation_id": target_confirmation.id,
    }
    other_ids = {
        "thread_id": other_thread.id,
        "run_id": other_run.id,
        "message_id": other_message.id,
        "confirmation_id": other_confirmation.id,
    }
    request = SimpleNamespace(state=SimpleNamespace(request_id="delete-ai-user"))

    user_service.delete_user(request, db, target_id, admin)
    db.expire_all()

    assert db.get(User, target_id) is None
    assert db.get(AiThread, target_ids["thread_id"]) is None
    assert db.get(AiRun, target_ids["run_id"]) is None
    assert db.get(AiMessage, target_ids["message_id"]) is None
    assert db.get(AiActionConfirmation, target_ids["confirmation_id"]) is None
    assert db.scalar(
        select(func.count())
        .select_from(AiThread)
        .where(AiThread.user_id == target_id)
    ) == 0
    assert db.scalar(
        select(func.count())
        .select_from(AiRun)
        .where(AiRun.user_id == target_id)
    ) == 0
    assert db.scalar(
        select(func.count())
        .select_from(AiActionConfirmation)
        .where(AiActionConfirmation.user_id == target_id)
    ) == 0

    remaining_thread = db.get(AiThread, other_ids["thread_id"])
    remaining_run = db.get(AiRun, other_ids["run_id"])
    remaining_message = db.get(AiMessage, other_ids["message_id"])
    remaining_confirmation = db.get(
        AiActionConfirmation, other_ids["confirmation_id"]
    )
    assert remaining_thread is not None
    assert remaining_thread.user_id == other.id
    assert remaining_run is not None
    assert remaining_run.user_id == other.id
    assert remaining_message is not None
    assert remaining_message.content == "其他用户消息"
    assert remaining_confirmation is not None
    assert remaining_confirmation.user_id == other.id
    assert remaining_confirmation.status == "pending"
