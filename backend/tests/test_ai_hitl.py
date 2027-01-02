import asyncio
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage
from sqlalchemy import create_engine, delete, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from app.api import ai as ai_api_module
from app.api import app as api_router
from app.core.database import get_db
from app.core.exceptions import BusinessException, register_exception_handlers
from app.core.middleware import RequestContextMiddleware
from app.core.password import hash_password
from app.core.permissions import validate_roles
from app.models.ai import (
    AiActionConfirmation,
    AiMessage,
    AiRun,
    AiThread,
)
from app.models.base import Base
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.process_audit import AgentToolCallingAudit
from app.models.reservation import Reservation
from app.models.user import User, UserRoles
from app.schemas.reservation import ReservationCreateRequest
from app.services import agent_service, agent_tools, ai_confirmation_service
from app.services.ai_thread_service import prepare_thread_run

BOOKING_DATE = "2099-01-01"


@pytest.fixture()
def session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture()
def db(session_factory):
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client(db, session_factory, monkeypatch):
    monkeypatch.setattr(ai_api_module, "SessionLocal", session_factory)
    monkeypatch.setitem(
        ai_confirmation_service.confirm_action.__kwdefaults__,
        "audit_session_factory",
        session_factory,
    )
    app = FastAPI()
    app.include_router(api_router)
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def serialized_session_factory(tmp_path):
    db_path = (tmp_path / "hitl_concurrency.db").as_posix()
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={
            "check_same_thread": False,
            "timeout": 10,
            "isolation_level": None,
        },
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine, "begin")
    def _begin_immediate(connection):
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _user(db, username: str, role: str = "teacher") -> User:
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
    return user


def _lab(db, name: str = "HITL-101") -> Lab:
    lab = Lab(
        name=name,
        location="A101",
        capacity=20,
        open_time="08:00",
        close_time="18:00",
        status=1,
    )
    db.add(lab)
    db.commit()
    return lab


def _equipment(db, lab: Lab, name: str = "HITL设备") -> Equipment:
    equipment = Equipment(
        lab_id=lab.id,
        name=name,
        spec="T-1",
        quantity=1,
        status=1,
    )
    db.add(equipment)
    db.commit()
    return equipment


def _run(
    db,
    thread: AiThread,
    user: User,
    *,
    request_id: str,
    status: str = "waiting_confirmation",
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
    db.commit()
    return run


def _thread_and_run(
    db,
    user: User,
    *,
    request_id: str = "req-hitl-run",
    status: str = "waiting_confirmation",
):
    thread = AiThread(user_id=user.id, title="新对话")
    db.add(thread)
    db.commit()
    run = _run(db, thread, user, request_id=request_id, status=status)
    return thread, run


def _create_pending(
    db,
    user: User,
    thread: AiThread,
    run: AiRun,
    *,
    lab_id: int,
    equipment_id: int | None = None,
    date: str = BOOKING_DATE,
    start_time: str = "10:00",
    end_time: str = "11:00",
    remark: str = "原始备注",
    request_id: str = "req-hitl-create",
):
    payload = ReservationCreateRequest(
        lab_id=lab_id,
        equipment_id=equipment_id,
        date=date,
        start_time=start_time,
        end_time=end_time,
        remark=remark,
    )
    tool_name = (
        "create_equipment_reservation"
        if equipment_id is not None
        else "create_lab_reservation"
    )
    required_capability = (
        "book_equipment" if equipment_id is not None else "book_lab"
    )
    return ai_confirmation_service.create_reservation_confirmation(
        db,
        thread_id=thread.id,
        run_id=run.id,
        user_id=user.id,
        request_id=request_id,
        tool_name=tool_name,
        required_capability=required_capability,
        payload=payload,
        commit=True,
    )


def _setup_pending(
    db,
    user: User,
    lab_id: int,
    *,
    equipment_id: int | None = None,
    date: str = BOOKING_DATE,
    start_time: str = "10:00",
    end_time: str = "11:00",
    remark: str = "原始备注",
    request_id: str = "req-hitl-create",
):
    thread, run = _thread_and_run(db, user, request_id=f"{request_id}-run")
    confirmation = _create_pending(
        db,
        user,
        thread,
        run,
        lab_id=lab_id,
        equipment_id=equipment_id,
        date=date,
        start_time=start_time,
        end_time=end_time,
        remark=remark,
        request_id=request_id,
    )
    return thread, run, confirmation


def _login(client: TestClient, username: str) -> dict[str, str]:
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": "123456"},
    )
    assert response.json()["code"] == 200
    return {"Authorization": f"Bearer {response.json()['data']['token']}"}


def _refresh(db):
    db.rollback()
    db.expire_all()


def _reservation_count(db, *, lab_id: int | None = None) -> int:
    _refresh(db)
    stmt = select(func.count()).select_from(Reservation)
    if lab_id is not None:
        stmt = stmt.where(Reservation.lab_id == lab_id)
    return db.scalar(stmt)


def _confirmation_count(db) -> int:
    _refresh(db)
    return db.scalar(select(func.count()).select_from(AiActionConfirmation))


def _messages(db, thread_id: str) -> list[AiMessage]:
    _refresh(db)
    return list(
        db.scalars(
            select(AiMessage)
            .where(AiMessage.thread_id == thread_id)
            .order_by(AiMessage.id.asc())
        ).all()
    )


def _audits(db) -> list[AgentToolCallingAudit]:
    _refresh(db)
    return list(
        db.scalars(
            select(AgentToolCallingAudit).order_by(AgentToolCallingAudit.id)
        ).all()
    )


def _error_payload(result: str) -> dict:
    payload = json.loads(result)
    assert payload["ok"] is False
    return payload


class _FakeAgent:
    def __init__(self, events):
        self.events = list(events)
        self.inputs = None

    async def astream_events(self, inputs, *, version, config):
        self.inputs = inputs
        for event in self.events:
            yield event


def _chunk_event(text: str):
    return {
        "event": "on_chat_model_stream",
        "metadata": {"langgraph_node": "agent"},
        "data": {"chunk": SimpleNamespace(content=text)},
    }


def _model_end_event(
    *,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
    model_name: str = "test-model",
):
    return {
        "event": "on_chat_model_end",
        "metadata": {"langgraph_node": "agent"},
        "data": {
            "output": SimpleNamespace(
                usage_metadata={
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": total_tokens,
                },
                response_metadata={"model_name": model_name},
            )
        },
    }


def _tool_start_event(name: str):
    return {"event": "on_tool_start", "name": name, "metadata": {}}


def _tool_end_event(name: str, output):
    return {
        "event": "on_tool_end",
        "name": name,
        "data": {"output": output},
        "metadata": {},
    }


def test_write_tools_require_thread_and_run_context(db, session_factory):
    teacher = _user(db, "hitl_ctx_teacher", "teacher")
    student = _user(db, "hitl_ctx_student", "student")
    lab = _lab(db, "HITL-101")
    equipment = _equipment(db, lab)

    teacher_tools = agent_tools.build_tools(
        db,
        teacher,
        request_id="req-no-context-lab",
        audit_session_factory=session_factory,
    )
    lab_tool = next(
        item for item in teacher_tools if item.name == "create_lab_reservation"
    )
    lab_payload = _error_payload(
        lab_tool.invoke(
            {
                "lab_id": lab.id,
                "date": BOOKING_DATE,
                "start_time": "10:00",
                "end_time": "11:00",
            }
        )
    )
    assert lab_payload["code"] == 400
    assert lab_payload["error"] == "thread_id或run_id不能为空"

    student_tools = agent_tools.build_tools(
        db,
        student,
        request_id="req-no-context-equipment",
        audit_session_factory=session_factory,
    )
    equipment_tool = next(
        item
        for item in student_tools
        if item.name == "create_equipment_reservation"
    )
    equipment_payload = _error_payload(
        equipment_tool.invoke(
            {
                "lab_id": lab.id,
                "equipment_id": equipment.id,
                "date": BOOKING_DATE,
                "start_time": "10:00",
                "end_time": "11:00",
            }
        )
    )
    assert equipment_payload["code"] == 400
    assert equipment_payload["error"] == "thread_id或run_id不能为空"

    thread, run = _thread_and_run(db, teacher, request_id="req-partial-run")
    thread_id, run_id = thread.id, run.id
    partial_tools = agent_tools.build_tools(
        db,
        teacher,
        request_id="req-partial-thread-only",
        thread_id=thread_id,
        audit_session_factory=session_factory,
    )
    partial_lab_tool = next(
        item for item in partial_tools if item.name == "create_lab_reservation"
    )
    partial_payload = _error_payload(
        partial_lab_tool.invoke(
            {
                "lab_id": lab.id,
                "date": BOOKING_DATE,
                "start_time": "10:00",
                "end_time": "11:00",
            }
        )
    )
    assert partial_payload["code"] == 400
    assert partial_payload["error"] == "thread_id或run_id不能为空"

    run_only_tools = agent_tools.build_tools(
        db,
        teacher,
        request_id="req-partial-run-only",
        run_id=run_id,
        audit_session_factory=session_factory,
    )
    run_only_lab_tool = next(
        item for item in run_only_tools if item.name == "create_lab_reservation"
    )
    run_only_payload = _error_payload(
        run_only_lab_tool.invoke(
            {
                "lab_id": lab.id,
                "date": BOOKING_DATE,
                "start_time": "10:00",
                "end_time": "11:00",
            }
        )
    )
    assert run_only_payload["code"] == 400
    assert run_only_payload["error"] == "thread_id或run_id不能为空"

    assert _reservation_count(db) == 0
    assert _confirmation_count(db) == 0


def test_write_tools_only_create_pending_confirmation_without_reservation(
    db, session_factory
):
    teacher = _user(db, "hitl_tool_teacher", "teacher")
    student = _user(db, "hitl_tool_student", "student")
    lab = _lab(db, "HITL-102")
    equipment = _equipment(db, lab)
    lab_id, equipment_id = lab.id, equipment.id
    lab_name, equipment_name = lab.name, equipment.name

    teacher_thread, teacher_run = _thread_and_run(
        db, teacher, request_id="req-tool-lab-run"
    )
    teacher_thread_id, teacher_run_id = teacher_thread.id, teacher_run.id
    teacher_tools = agent_tools.build_tools(
        db,
        teacher,
        profile=validate_roles(["teacher"]),
        request_id="req-tool-lab",
        thread_id=teacher_thread_id,
        run_id=teacher_run_id,
        audit_session_factory=session_factory,
        session_factory=session_factory,
    )
    lab_tool = next(
        item for item in teacher_tools if item.name == "create_lab_reservation"
    )
    lab_output = lab_tool.invoke(
        {
            "lab_id": lab_id,
            "date": BOOKING_DATE,
            "start_time": "10:00",
            "end_time": "11:00",
            "remark": "实验室备注",
        }
    )
    db.commit()
    lab_payload = json.loads(lab_output)
    assert lab_payload["ok"] is True
    assert lab_payload["status"] == "confirmation_required"
    lab_confirmation = lab_payload["confirmation"]
    assert lab_confirmation["status"] == "pending"
    assert lab_confirmation["thread_id"] == teacher_thread_id
    assert lab_confirmation["run_id"] == teacher_run_id
    assert lab_confirmation["tool_name"] == "create_lab_reservation"
    assert lab_confirmation["payload"] == {
        "lab_id": lab_id,
        "equipment_id": None,
        "date": BOOKING_DATE,
        "start_time": "10:00",
        "end_time": "11:00",
        "remark": "实验室备注",
    }
    assert lab_name in lab_confirmation["display_summary"]
    assert "实验室备注" in lab_confirmation["display_summary"]

    student_thread, student_run = _thread_and_run(
        db, student, request_id="req-tool-equipment-run"
    )
    student_thread_id, student_run_id = student_thread.id, student_run.id
    student_tools = agent_tools.build_tools(
        db,
        student,
        profile=validate_roles(["student"]),
        request_id="req-tool-equipment",
        thread_id=student_thread_id,
        run_id=student_run_id,
        audit_session_factory=session_factory,
        session_factory=session_factory,
    )
    equipment_tool = next(
        item
        for item in student_tools
        if item.name == "create_equipment_reservation"
    )
    equipment_output = equipment_tool.invoke(
        {
            "lab_id": lab_id,
            "equipment_id": equipment_id,
            "date": BOOKING_DATE,
            "start_time": "10:00",
            "end_time": "11:00",
            "remark": "设备备注",
        }
    )
    db.commit()
    equipment_payload = json.loads(equipment_output)
    assert equipment_payload["ok"] is True
    assert equipment_payload["status"] == "confirmation_required"
    equipment_confirmation = equipment_payload["confirmation"]
    assert equipment_confirmation["status"] == "pending"
    assert equipment_confirmation["tool_name"] == "create_equipment_reservation"
    assert equipment_confirmation["payload"] == {
        "lab_id": lab_id,
        "equipment_id": equipment_id,
        "date": BOOKING_DATE,
        "start_time": "10:00",
        "end_time": "11:00",
        "remark": "设备备注",
    }
    assert equipment_name in equipment_confirmation["display_summary"]

    assert _reservation_count(db) == 0
    _refresh(db)
    confirmations = db.scalars(
        select(AiActionConfirmation).order_by(AiActionConfirmation.id)
    ).all()
    assert len(confirmations) == 2
    by_id = {row.id: row for row in confirmations}
    lab_row = by_id[lab_confirmation["id"]]
    equipment_row = by_id[equipment_confirmation["id"]]
    assert lab_row.id == lab_confirmation["id"]
    assert lab_row.status == "pending"
    assert lab_row.required_capability == "book_lab"
    assert lab_row.thread_id == teacher_thread_id
    assert lab_row.run_id == teacher_run_id
    assert lab_row.expires_at > datetime.now()
    assert json.loads(lab_row.payload_json)["remark"] == "实验室备注"
    assert equipment_row.id == equipment_confirmation["id"]
    assert equipment_row.status == "pending"
    assert equipment_row.required_capability == "book_equipment"
    assert equipment_row.thread_id == student_thread_id
    assert equipment_row.run_id == student_run_id
    assert json.loads(equipment_row.payload_json)["equipment_id"] == equipment_id


def test_stream_thread_agent_emits_confirmation_required_and_persists_state(
    db, session_factory, monkeypatch
):
    teacher = _user(db, "hitl_stream_teacher", "teacher")
    lab = _lab(db, "HITL-103")
    lab_id = lab.id
    thread = AiThread(user_id=teacher.id, title="新对话")
    db.add(thread)
    db.commit()
    prepared = prepare_thread_run(
        "req-hitl-stream", db, teacher, thread.id, "帮我预约实验室"
    )
    profile = validate_roles(["teacher"])
    tools = agent_tools.build_tools(
        db,
        teacher,
        profile,
        request_id="req-hitl-stream",
        thread_id=prepared.thread_id,
        run_id=prepared.run_id,
        audit_session_factory=session_factory,
        session_factory=session_factory,
    )
    lab_tool = next(
        item for item in tools if item.name == "create_lab_reservation"
    )
    tool_output = lab_tool.invoke(
        {
            "lab_id": lab_id,
            "date": BOOKING_DATE,
            "start_time": "10:00",
            "end_time": "11:00",
            "remark": "流式确认",
        }
    )
    db.commit()
    tool_payload = json.loads(tool_output)
    confirmation_id = tool_payload["confirmation"]["id"]

    fake_agent = _FakeAgent(
        [
            _tool_start_event("create_lab_reservation"),
            _tool_end_event("create_lab_reservation", tool_output),
            _chunk_event("请在卡片上确认"),
            _model_end_event(
                input_tokens=12, output_tokens=6, total_tokens=18
            ),
        ]
    )
    monkeypatch.setattr(
        agent_service, "build_agent", lambda *args, **kwargs: fake_agent
    )

    async def collect():
        return [
            event
            async for event in agent_service.stream_thread_agent(
                teacher,
                prepared,
                db=db,
                profile=profile,
                request_id="req-hitl-stream",
            )
        ]

    events = asyncio.run(collect())

    confirmation_events = [
        event
        for event in events
        if event.get("type") == "confirmation_required"
    ]
    assert len(confirmation_events) == 1
    assert confirmation_events[0]["confirmation"]["id"] == confirmation_id
    assert any(
        event.get("type") == "tool_start"
        and event.get("name") == "create_lab_reservation"
        for event in events
    )
    assert any(
        event.get("type") == "tool_end"
        and event.get("name") == "create_lab_reservation"
        for event in events
    )
    assert {
        "type": "token",
        "content": "请在卡片上确认",
    } in events
    assert {"type": "done"} in events
    assert not any(event.get("type") == "error" for event in events)

    _refresh(db)
    run = db.get(AiRun, prepared.run_id)
    message = db.get(AiMessage, prepared.assistant_message_id)
    assert run.status == "waiting_confirmation"
    assert run.error_code is None
    assert run.finished_at is not None
    assert run.tool_call_count == 1
    assert run.prompt_tokens == 12
    assert run.completion_tokens == 6
    assert run.total_tokens == 18
    assert message.status == "completed"
    assert message.content == "请在卡片上确认"
    assert message.confirmation_id == confirmation_id


def test_stream_thread_agent_parses_confirmation_from_tool_message(
    db, session_factory, monkeypatch
):
    teacher = _user(db, "hitl_tool_message_teacher", "teacher")
    lab = _lab(db, "HITL-115")
    lab_id = lab.id
    thread = AiThread(user_id=teacher.id, title="新对话")
    db.add(thread)
    db.commit()
    prepared = prepare_thread_run(
        "req-hitl-tool-message", db, teacher, thread.id, "帮我预约实验室"
    )
    profile = validate_roles(["teacher"])
    tools = agent_tools.build_tools(
        db,
        teacher,
        profile,
        request_id="req-hitl-tool-message",
        thread_id=prepared.thread_id,
        run_id=prepared.run_id,
        audit_session_factory=session_factory,
        session_factory=session_factory,
    )
    lab_tool = next(
        item for item in tools if item.name == "create_lab_reservation"
    )
    tool_output = lab_tool.invoke(
        {
            "lab_id": lab_id,
            "date": BOOKING_DATE,
            "start_time": "10:00",
            "end_time": "11:00",
            "remark": "ToolMessage确认",
        }
    )
    db.commit()
    confirmation_id = json.loads(tool_output)["confirmation"]["id"]
    tool_message = ToolMessage(content=tool_output, tool_call_id="call-1")

    fake_agent = _FakeAgent(
        [
            _tool_start_event("create_lab_reservation"),
            _tool_end_event("create_lab_reservation", tool_message),
            _chunk_event("请确认"),
            _model_end_event(
                input_tokens=8, output_tokens=4, total_tokens=12
            ),
        ]
    )
    monkeypatch.setattr(
        agent_service, "build_agent", lambda *args, **kwargs: fake_agent
    )

    async def collect():
        return [
            event
            async for event in agent_service.stream_thread_agent(
                teacher,
                prepared,
                db=db,
                profile=profile,
                request_id="req-hitl-tool-message",
            )
        ]

    events = asyncio.run(collect())

    confirmation_events = [
        event
        for event in events
        if event.get("type") == "confirmation_required"
    ]
    assert len(confirmation_events) == 1
    assert confirmation_events[0]["confirmation"]["id"] == confirmation_id
    tool_end_events = [
        event for event in events if event.get("type") == "tool_end"
    ]
    assert len(tool_end_events) == 1
    assert tool_end_events[0]["preview"].startswith('{"ok": true')
    assert {"type": "token", "content": "请确认"} in events
    assert {"type": "done"} in events
    assert not any(event.get("type") == "error" for event in events)

    _refresh(db)
    run = db.get(AiRun, prepared.run_id)
    message = db.get(AiMessage, prepared.assistant_message_id)
    assert run.status == "waiting_confirmation"
    assert run.error_code is None
    assert run.finished_at is not None
    assert run.tool_call_count == 1
    assert message.status == "completed"
    assert message.content == "请确认"
    assert message.confirmation_id == confirmation_id


def test_confirm_action_creates_pending_reservation_message_and_audit(
    db, client
):
    teacher = _user(db, "hitl_confirm_teacher", "teacher")
    lab = _lab(db, "HITL-104")
    thread, run, confirmation = _setup_pending(
        db,
        teacher,
        lab.id,
        remark="确认备注",
        request_id="req-hitl-confirm-setup",
    )
    thread_id, run_id, confirmation_id = (
        thread.id,
        run.id,
        confirmation.id,
    )
    headers = _login(client, teacher.username)

    response = client.post(
        f"/api/ai/confirmations/{confirmation_id}/confirm",
        headers={**headers, "X-Request-ID": "req-confirm-success"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["id"] == confirmation_id
    assert data["status"] == "confirmed"
    assert data["decided_at"] is not None
    assert data["error_code"] is None
    assert data["result"]["status"] == 0
    reservation_id = data["result"]["reservation_id"]

    _refresh(db)
    reservations = db.scalars(select(Reservation)).all()
    assert len(reservations) == 1
    reservation = reservations[0]
    assert reservation.id == reservation_id
    assert reservation.user_id == teacher.id
    assert reservation.lab_id == lab.id
    assert reservation.equipment_id is None
    assert reservation.date == BOOKING_DATE
    assert reservation.start_time == "10:00"
    assert reservation.end_time == "11:00"
    assert reservation.remark == "确认备注"
    assert reservation.status == 0

    row = db.get(AiActionConfirmation, confirmation_id)
    assert row.status == "confirmed"
    assert row.decided_at is not None
    assert row.error_code is None
    assert json.loads(row.result_json) == {
        "reservation_id": reservation_id,
        "status": 0,
    }

    messages = _messages(db, thread_id)
    assert len(messages) == 1
    message = messages[0]
    assert message.role == "assistant"
    assert message.status == "completed"
    assert message.run_id is None
    assert message.content == f"预约已成功创建，预约ID:{reservation_id}，待审核"

    audits = _audits(db)
    assert len(audits) == 1
    audit = audits[0]
    assert audit.user_id == teacher.id
    assert json.loads(audit.roles) == ["teacher"]
    assert audit.capability == "book_lab"
    assert audit.tool_name == "create_lab_reservation"
    assert audit.request_id == "req-confirm-success"
    assert audit.result == "success"
    assert audit.error_code is None
    assert audit.thread_id == thread_id
    assert audit.run_id == run_id
    assert isinstance(audit.latency_ms, int)
    assert audit.latency_ms >= 0


def test_reject_action_marks_rejected_and_appends_cancel_message(db, client):
    teacher = _user(db, "hitl_reject_teacher", "teacher")
    lab = _lab(db, "HITL-105")
    thread, run, confirmation = _setup_pending(
        db, teacher, lab.id, request_id="req-hitl-reject-setup"
    )
    thread_id, confirmation_id = thread.id, confirmation.id
    headers = _login(client, teacher.username)

    response = client.post(
        f"/api/ai/confirmations/{confirmation_id}/reject",
        headers=headers,
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "rejected"
    assert data["decided_at"] is not None
    assert data["result"] is None
    assert data["error_code"] is None

    _refresh(db)
    row = db.get(AiActionConfirmation, confirmation_id)
    assert row.status == "rejected"
    assert row.decided_at is not None
    assert row.result_json is None
    assert _reservation_count(db) == 0
    messages = _messages(db, thread_id)
    assert len(messages) == 1
    assert messages[0].role == "assistant"
    assert messages[0].status == "completed"
    assert messages[0].content == "已取消本次预约申请"


def test_confirm_and_reject_conflicts_preserve_terminal_state(db, client):
    teacher = _user(db, "hitl_conflict_teacher", "teacher")
    lab = _lab(db, "HITL-106")
    headers = _login(client, teacher.username)

    confirmed_thread, _, confirmed = _setup_pending(
        db,
        teacher,
        lab.id,
        date="2099-01-01",
        request_id="req-conflict-confirmed-setup",
    )
    confirmed_thread_id, confirmed_id = confirmed_thread.id, confirmed.id
    first_confirm = client.post(
        f"/api/ai/confirmations/{confirmed_id}/confirm",
        headers=headers,
    )
    assert first_confirm.status_code == 200
    _refresh(db)
    confirmed_row = db.get(AiActionConfirmation, confirmed_id)
    confirmed_snapshot = (
        confirmed_row.status,
        confirmed_row.decided_at,
        confirmed_row.result_json,
        confirmed_row.error_code,
    )
    reservations_before = _reservation_count(db)
    messages_before = len(_messages(db, confirmed_thread_id))
    assert confirmed_snapshot[0] == "confirmed"

    second_confirm = client.post(
        f"/api/ai/confirmations/{confirmed_id}/confirm",
        headers=headers,
    )
    assert second_confirm.status_code == 409
    assert second_confirm.json()["error_code"] == "AI_CONFIRMATION_CONFLICT"
    _refresh(db)
    confirmed_row = db.get(AiActionConfirmation, confirmed_id)
    assert (
        confirmed_row.status,
        confirmed_row.decided_at,
        confirmed_row.result_json,
        confirmed_row.error_code,
    ) == confirmed_snapshot
    assert _reservation_count(db) == reservations_before
    assert len(_messages(db, confirmed_thread_id)) == messages_before

    rejected_thread, _, rejected = _setup_pending(
        db,
        teacher,
        lab.id,
        date="2099-01-02",
        request_id="req-conflict-rejected-setup",
    )
    rejected_thread_id, rejected_id = rejected_thread.id, rejected.id
    first_reject = client.post(
        f"/api/ai/confirmations/{rejected_id}/reject",
        headers=headers,
    )
    assert first_reject.status_code == 200
    _refresh(db)
    rejected_row = db.get(AiActionConfirmation, rejected_id)
    rejected_snapshot = (
        rejected_row.status,
        rejected_row.decided_at,
        rejected_row.result_json,
        rejected_row.error_code,
    )
    assert rejected_snapshot[0] == "rejected"
    messages_before = len(_messages(db, rejected_thread_id))
    reservations_before = _reservation_count(db)

    second_reject = client.post(
        f"/api/ai/confirmations/{rejected_id}/reject",
        headers=headers,
    )
    assert second_reject.status_code == 409
    assert second_reject.json()["error_code"] == "AI_CONFIRMATION_CONFLICT"
    _refresh(db)
    rejected_row = db.get(AiActionConfirmation, rejected_id)
    assert (
        rejected_row.status,
        rejected_row.decided_at,
        rejected_row.result_json,
        rejected_row.error_code,
    ) == rejected_snapshot
    assert _reservation_count(db) == reservations_before
    assert len(_messages(db, rejected_thread_id)) == messages_before


def test_concurrent_confirm_creates_only_one_reservation(
    serialized_session_factory,
):
    factory = serialized_session_factory
    with factory() as db:
        teacher = _user(db, "hitl_concurrent_teacher", "teacher")
        lab = _lab(db, "并发HITL实验室")
        thread, run = _thread_and_run(
            db, teacher, request_id="req-concurrent-run"
        )
        confirmation = _create_pending(
            db,
            teacher,
            thread,
            run,
            lab_id=lab.id,
            request_id="req-concurrent-create",
        )
        teacher_id, lab_id = teacher.id, lab.id
        confirmation_id, thread_id, run_id = (
            confirmation.id,
            thread.id,
            run.id,
        )

    barrier = threading.Barrier(2)

    def attempt(index: int):
        barrier.wait(timeout=10)
        with factory() as session:
            # 只依赖 current_user.id；避免事务开始前抢锁
            current_user = SimpleNamespace(id=teacher_id)
            try:
                result = ai_confirmation_service.confirm_action(
                    session,
                    confirmation_id=confirmation_id,
                    current_user=current_user,
                    request_id=f"req-concurrent-confirm-{index}",
                    audit_session_factory=factory,
                )
                return ("success", result.status)
            except BusinessException as exc:
                return (exc.code, exc.error_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt, index) for index in range(2)]
        results = [future.result(timeout=30) for future in futures]

    assert results.count(("success", "confirmed")) == 1, results
    assert results.count((409, "AI_CONFIRMATION_CONFLICT")) == 1, results

    with factory() as db:
        reservations = db.scalars(
            select(Reservation).where(Reservation.lab_id == lab_id)
        ).all()
        assert len(reservations) == 1
        assert reservations[0].status == 0
        row = db.get(AiActionConfirmation, confirmation_id)
        assert row.status == "confirmed"
        assert row.decided_at is not None
        assert json.loads(row.result_json)["reservation_id"] == reservations[0].id
        messages = db.scalars(
            select(AiMessage).where(
                AiMessage.thread_id == thread_id,
                AiMessage.role == "assistant",
            )
        ).all()
        assert len(messages) == 1
        assert messages[0].content == (
            f"预约已成功创建，预约ID:{reservations[0].id}，待审核"
        )
        success_audits = db.scalars(
            select(AgentToolCallingAudit).where(
                AgentToolCallingAudit.result == "success"
            )
        ).all()
        assert len(success_audits) == 1
        assert success_audits[0].thread_id == thread_id
        assert success_audits[0].run_id == run_id


def test_cross_user_confirm_and_reject_return_404(db, client):
    owner = _user(db, "hitl_owner", "teacher")
    intruder = _user(db, "hitl_intruder", "student")
    lab = _lab(db, "HITL-107")
    thread, run, confirmation = _setup_pending(
        db, owner, lab.id, request_id="req-hitl-owner-setup"
    )
    thread_id, confirmation_id = thread.id, confirmation.id
    owner_headers = _login(client, owner.username)
    intruder_headers = _login(client, intruder.username)

    for action in ("confirm", "reject"):
        response = client.post(
            f"/api/ai/confirmations/{confirmation_id}/{action}",
            headers=intruder_headers,
        )
        assert response.status_code == 404
        assert response.json()["error_code"] == "AI_CONFIRMATION_NOT_FOUND"

    missing = client.post(
        f"/api/ai/confirmations/{uuid.uuid4()}/confirm",
        headers=owner_headers,
    )
    assert missing.status_code == 404
    assert missing.json()["error_code"] == "AI_CONFIRMATION_NOT_FOUND"

    _refresh(db)
    row = db.get(AiActionConfirmation, confirmation_id)
    assert row.status == "pending"
    assert row.decided_at is None
    assert _reservation_count(db) == 0
    assert _messages(db, thread_id) == []


def test_expired_confirmation_confirm_and_reject_return_409(db, client):
    teacher = _user(db, "hitl_expired_teacher", "teacher")
    lab = _lab(db, "HITL-108")
    thread_for_confirm, _, confirm_target = _setup_pending(
        db,
        teacher,
        lab.id,
        date="2099-01-01",
        request_id="req-expired-confirm-setup",
    )
    thread_for_reject, _, reject_target = _setup_pending(
        db,
        teacher,
        lab.id,
        date="2099-01-02",
        request_id="req-expired-reject-setup",
    )
    confirm_thread_id = thread_for_confirm.id
    reject_thread_id = thread_for_reject.id
    expired_at = datetime.now() - timedelta(minutes=1)
    for confirmation_id in (confirm_target.id, reject_target.id):
        row = db.get(AiActionConfirmation, confirmation_id)
        row.expires_at = expired_at
    db.commit()
    headers = _login(client, teacher.username)

    confirm_response = client.post(
        f"/api/ai/confirmations/{confirm_target.id}/confirm",
        headers=headers,
    )
    assert confirm_response.status_code == 409
    assert confirm_response.json()["error_code"] == "AI_CONFIRMATION_EXPIRED"

    reject_response = client.post(
        f"/api/ai/confirmations/{reject_target.id}/reject",
        headers=headers,
    )
    assert reject_response.status_code == 409
    assert reject_response.json()["error_code"] == "AI_CONFIRMATION_EXPIRED"

    _refresh(db)
    for confirmation_id in (confirm_target.id, reject_target.id):
        row = db.get(AiActionConfirmation, confirmation_id)
        assert row.status == "expired"
        assert row.decided_at is not None
        assert row.result_json is None
    assert _reservation_count(db) == 0
    assert _messages(db, confirm_thread_id) == []
    assert _messages(db, reject_thread_id) == []


def test_thread_detail_replay_maps_expired_pending_but_keeps_confirmed(
    db, client
):
    teacher = _user(db, "hitl_replay_teacher", "teacher")
    lab = _lab(db, "HITL-109")
    thread = AiThread(user_id=teacher.id, title="回放会话")
    db.add(thread)
    db.commit()
    thread_id = thread.id
    run_expired = _run(
        db, thread, teacher, request_id="req-replay-expired"
    )
    run_confirmed = _run(
        db, thread, teacher, request_id="req-replay-confirmed"
    )
    pending_confirmation = _create_pending(
        db,
        teacher,
        thread,
        run_expired,
        lab_id=lab.id,
        date="2099-01-01",
        request_id="req-replay-expired",
    )
    confirmed_confirmation = _create_pending(
        db,
        teacher,
        thread,
        run_confirmed,
        lab_id=lab.id,
        date="2099-01-02",
        request_id="req-replay-confirmed",
    )
    pending_cid = pending_confirmation.id
    confirmed_cid = confirmed_confirmation.id
    db.add_all(
        [
            AiMessage(
                thread_id=thread_id,
                run_id=run_expired.id,
                role="assistant",
                content="待确认卡片",
                status="completed",
                confirmation_id=pending_cid,
            ),
            AiMessage(
                thread_id=thread_id,
                run_id=run_confirmed.id,
                role="assistant",
                content="已确认卡片",
                status="completed",
                confirmation_id=confirmed_cid,
            ),
        ]
    )
    expired_at = datetime.now() - timedelta(minutes=5)
    pending_row = db.get(AiActionConfirmation, pending_cid)
    pending_row.expires_at = expired_at
    confirmed_row = db.get(AiActionConfirmation, confirmed_cid)
    confirmed_row.expires_at = expired_at
    confirmed_row.status = "confirmed"
    confirmed_row.decided_at = datetime.now() - timedelta(minutes=6)
    confirmed_row.result_json = '{"reservation_id": 1, "status": 0}'
    db.commit()
    headers = _login(client, teacher.username)

    response = client.get(f"/api/ai/threads/{thread_id}", headers=headers)

    assert response.status_code == 200, response.text
    messages = response.json()["data"]["messages"]
    by_confirmation = {
        message["confirmation_id"]: message
        for message in messages
        if message.get("confirmation_id")
    }
    assert by_confirmation[pending_cid]["confirmation"]["status"] == "expired"
    assert by_confirmation[confirmed_cid]["confirmation"]["status"] == "confirmed"
    assert by_confirmation[confirmed_cid]["confirmation"]["result"] == {
        "reservation_id": 1,
        "status": 0,
    }


def test_confirm_rechecks_permission_after_demotion(db, client):
    teacher = _user(db, "hitl_demote_teacher", "teacher")
    lab = _lab(db, "HITL-110")
    thread, run, confirmation = _setup_pending(
        db, teacher, lab.id, request_id="req-demote-setup"
    )
    thread_id, run_id, confirmation_id = thread.id, run.id, confirmation.id
    db.execute(delete(UserRoles).where(UserRoles.user_id == teacher.id))
    db.add(UserRoles(user_id=teacher.id, role_code="student"))
    db.commit()
    headers = _login(client, teacher.username)

    response = client.post(
        f"/api/ai/confirmations/{confirmation_id}/confirm",
        headers={**headers, "X-Request-ID": "req-demote-confirm"},
    )

    assert response.status_code == 403
    assert response.json()["error_code"] == "RESERVATION_FORBIDDEN"
    _refresh(db)
    row = db.get(AiActionConfirmation, confirmation_id)
    assert row.status == "failed"
    assert row.error_code == "RESERVATION_FORBIDDEN"
    assert row.decided_at is not None
    assert row.result_json is None
    assert _reservation_count(db) == 0
    messages = _messages(db, thread_id)
    assert len(messages) == 1
    assert messages[0].role == "assistant"
    assert messages[0].status == "completed"
    assert messages[0].content == "预约确认失败：无权限预约该类型资源"
    audits = _audits(db)
    failed_audits = [audit for audit in audits if audit.result == "failed"]
    assert len(failed_audits) == 1
    audit = failed_audits[0]
    assert audit.user_id == teacher.id
    assert json.loads(audit.roles) == ["student"]
    assert audit.capability == "book_lab"
    assert audit.tool_name == "create_lab_reservation"
    assert audit.request_id == "req-demote-confirm"
    assert audit.error_code == "RESERVATION_FORBIDDEN"
    assert audit.thread_id == thread_id
    assert audit.run_id == run_id
    assert isinstance(audit.latency_ms, int)
    assert audit.latency_ms >= 0


def test_confirm_rechecks_disabled_user_returns_403_and_marks_failed(
    db, session_factory
):
    teacher = _user(db, "hitl_disabled_teacher", "teacher")
    lab = _lab(db, "HITL-111")
    thread, run, confirmation = _setup_pending(
        db, teacher, lab.id, request_id="req-disabled-setup"
    )
    teacher_id, thread_id, run_id, confirmation_id = (
        teacher.id,
        thread.id,
        run.id,
        confirmation.id,
    )
    teacher.status = 0
    db.commit()

    with pytest.raises(BusinessException) as exc_info:
        ai_confirmation_service.confirm_action(
            db,
            confirmation_id=confirmation_id,
            current_user=teacher,
            request_id="req-disabled-confirm",
            audit_session_factory=session_factory,
        )

    assert exc_info.value.code == 403
    assert exc_info.value.error_code == "USER_NOT_FOUND"
    _refresh(db)
    row = db.get(AiActionConfirmation, confirmation_id)
    assert row.status == "failed"
    assert row.error_code == "USER_NOT_FOUND"
    assert row.decided_at is not None
    assert row.result_json is None
    assert _reservation_count(db) == 0
    messages = _messages(db, thread_id)
    assert len(messages) == 1
    assert messages[0].role == "assistant"
    assert messages[0].status == "completed"
    assert messages[0].content == "预约确认失败：用户不存在或已被禁用"
    audits = _audits(db)
    failed_audits = [audit for audit in audits if audit.result == "failed"]
    assert len(failed_audits) == 1
    audit = failed_audits[0]
    assert audit.user_id == teacher_id
    assert json.loads(audit.roles) == []
    assert audit.capability == "book_lab"
    assert audit.tool_name == "create_lab_reservation"
    assert audit.request_id == "req-disabled-confirm"
    assert audit.error_code == "USER_NOT_FOUND"
    assert audit.thread_id == thread_id
    assert audit.run_id == run_id
    assert isinstance(audit.latency_ms, int)
    assert audit.latency_ms >= 0


def test_confirm_uses_frozen_snapshot_when_request_contains_tampered_payload(
    db, client
):
    teacher = _user(db, "hitl_tamper_teacher", "teacher")
    frozen_lab = _lab(db, "HITL-112")
    other_lab = _lab(db, "HITL-113")
    other_equipment = _equipment(db, other_lab)
    frozen_lab_id = frozen_lab.id
    thread, run, confirmation = _setup_pending(
        db,
        teacher,
        frozen_lab_id,
        date="2099-01-03",
        start_time="10:00",
        end_time="11:00",
        remark="原始备注",
        request_id="req-tamper-setup",
    )
    headers = _login(client, teacher.username)

    response = client.post(
        f"/api/ai/confirmations/{confirmation.id}/confirm",
        json={
            "lab_id": other_lab.id,
            "equipment_id": other_equipment.id,
            "date": "2099-12-31",
            "start_time": "12:00",
            "end_time": "13:00",
            "remark": "篡改备注",
        },
        headers=headers,
    )

    assert response.status_code == 200, response.text
    _refresh(db)
    reservations = db.scalars(select(Reservation)).all()
    assert len(reservations) == 1
    reservation = reservations[0]
    assert reservation.user_id == teacher.id
    assert reservation.lab_id == frozen_lab_id
    assert reservation.equipment_id is None
    assert reservation.date == "2099-01-03"
    assert reservation.start_time == "10:00"
    assert reservation.end_time == "11:00"
    assert reservation.remark == "原始备注"


def test_confirm_business_failure_when_slot_taken_marks_failed(db, client):
    teacher = _user(db, "hitl_conflict_biz_teacher", "teacher")
    other = _user(db, "hitl_conflict_biz_other", "teacher")
    lab = _lab(db, "HITL-114")
    thread, run, confirmation = _setup_pending(
        db,
        teacher,
        lab.id,
        date="2099-01-04",
        request_id="req-biz-conflict-setup",
    )
    thread_id, run_id, confirmation_id = thread.id, run.id, confirmation.id
    existing = Reservation(
        user_id=other.id,
        lab_id=lab.id,
        date="2099-01-04",
        start_time="10:00",
        end_time="11:00",
        remark="抢占时段",
        status=0,
    )
    db.add(existing)
    db.commit()
    existing_id = existing.id
    headers = _login(client, teacher.username)

    response = client.post(
        f"/api/ai/confirmations/{confirmation_id}/confirm",
        headers={**headers, "X-Request-ID": "req-biz-conflict-confirm"},
    )

    assert response.status_code == 409
    assert response.json()["error_code"] == "LAB_TIME_CONFLICT"
    _refresh(db)
    reservations = db.scalars(select(Reservation)).all()
    assert len(reservations) == 1
    assert reservations[0].id == existing_id
    assert reservations[0].user_id == other.id
    row = db.get(AiActionConfirmation, confirmation_id)
    assert row.status == "failed"
    assert row.error_code == "LAB_TIME_CONFLICT"
    assert row.decided_at is not None
    assert row.result_json is None
    messages = _messages(db, thread_id)
    assert len(messages) == 1
    assert messages[0].role == "assistant"
    assert messages[0].status == "completed"
    assert messages[0].content == "预约确认失败：该时间段实验室已被预约"
    audits = _audits(db)
    failed_audits = [audit for audit in audits if audit.result == "failed"]
    assert len(failed_audits) == 1
    audit = failed_audits[0]
    assert audit.user_id == teacher.id
    assert audit.capability == "book_lab"
    assert audit.tool_name == "create_lab_reservation"
    assert audit.request_id == "req-biz-conflict-confirm"
    assert audit.error_code == "LAB_TIME_CONFLICT"
    assert audit.thread_id == thread_id
    assert audit.run_id == run_id
    assert isinstance(audit.latency_ms, int)
    assert audit.latency_ms >= 0
