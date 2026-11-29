from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import app as api_router
from app.core.database import get_db
from app.core.exceptions import register_exception_handlers
from app.core.middleware import RequestContextMiddleware
from app.core.notification_lifecycle import EmailStatus, NotificationType
from app.core.password import hash_password
from app.models import (
    EmailOutbox,
    Equipment,
    Lab,
    Notification,
    Reservation,
    User,
    UserRoles,
)
from app.models.base import Base
from app.services.email_outbox_service import process_email_outbox


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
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


class FakeSender:
    def __init__(self):
        self.calls = []

    def send(self, to_email, subject, body):
        self.calls.append((to_email, subject, body))
        return "m5-e2e-message"


def _user(db, username, roles, *, email=None):
    user = User(
        username=username,
        password=hash_password("123456"),
        name=username,
        role="admin" if "admin" in roles else "student",
        email=email,
        status=1,
    )
    db.add(user)
    db.flush()
    for role_code in roles:
        db.add(UserRoles(user_id=user.id, role_code=role_code))
    db.commit()
    db.refresh(user)
    return user


def _lab_and_equipment(db):
    lab = Lab(
        name="M5 联调实验室",
        location="D401",
        capacity=10,
        open_time="08:00",
        close_time="18:00",
        status=1,
    )
    db.add(lab)
    db.flush()
    equipment = Equipment(
        lab_id=lab.id,
        name="M5 联调设备",
        spec="E2E",
        quantity=1,
        status=1,
    )
    db.add(equipment)
    db.commit()
    db.refresh(lab)
    db.refresh(equipment)
    return lab, equipment


def _login(client, username):
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": "123456"},
    )
    assert response.json()["code"] == 200
    return {"Authorization": f"Bearer {response.json()['data']['token']}"}


def test_full_m5_flow(client, db):
    student = _user(
        db,
        "m5_e2e_student",
        ["student"],
        email="m5-e2e@example.com",
    )
    _user(db, "m5_e2e_admin", ["admin"])
    lab, equipment = _lab_and_equipment(db)
    student_headers = _login(client, "m5_e2e_student")
    admin_headers = _login(client, "m5_e2e_admin")

    created = client.post(
        "/api/reservation",
        headers=student_headers,
        json={
            "lab_id": lab.id,
            "equipment_id": equipment.id,
            "date": "2099-01-01",
            "start_time": "09:00",
            "end_time": "10:00",
            "remark": "联调备注",
        },
    )
    assert created.json()["code"] == 200

    reservation = db.scalars(select(Reservation)).one()
    admin_list = client.get(
        "/api/notification/list",
        headers=admin_headers,
    ).json()["data"]
    assert admin_list["total"] == 1
    assert admin_list["list"][0]["type"] == NotificationType.RESERVATION_SUBMITTED
    assert "联调备注" not in admin_list["list"][0]["content"]

    audited = client.put(
        f"/api/reservation/{reservation.id}/audit",
        headers=admin_headers,
        json={"status": 1, "self_audit": False},
    )
    assert audited.json()["code"] == 200

    student_list = client.get(
        "/api/notification/list",
        headers=student_headers,
    ).json()["data"]
    assert student_list["total"] == 1
    student_notification = student_list["list"][0]
    assert student_notification["type"] == NotificationType.RESERVATION_APPROVED
    assert student_notification["is_read"] is False

    outbox = db.scalars(select(EmailOutbox)).one()
    assert outbox.status == EmailStatus.PENDING
    assert outbox.to_email == "m5-e2e@example.com"

    marked = client.put(
        f"/api/notification/{student_notification['id']}/read",
        headers=student_headers,
    )
    assert marked.json()["code"] == 200
    unread = client.get(
        "/api/notification/unread-count",
        headers=student_headers,
    ).json()["data"]
    assert unread["count"] == 0

    sender = FakeSender()
    assert process_email_outbox(
        db,
        now=datetime.now(),
        sender=sender,
        batch_size=10,
    ) == 1
    db.expire_all()
    assert db.get(EmailOutbox, outbox.id).status == EmailStatus.SENT
    assert sender.calls[0][0] == "m5-e2e@example.com"

    history = client.get(
        f"/api/reservation/audit/history?reservation_id={reservation.id}",
        headers=admin_headers,
    ).json()["data"]
    assert history["total"] == 2
    assert [item["action"] for item in history["list"]] == ["approve", "submit"]
    assert history["list"][0]["owner_name"] == "m5_e2e_student"
    assert history["list"][0]["lab_name"] == "M5 联调实验室"
    assert history["list"][0]["request_id"]

    forbidden = client.get(
        f"/api/reservation/audit/history?reservation_id={reservation.id}",
        headers=student_headers,
    )
    assert forbidden.status_code == 403