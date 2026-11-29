from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import (
    EmailOutbox,
    Lab,
    Notification,
    Reservation,
    ReservationStatusHistory,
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
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _user(db, username, roles):
    user = User(
        username=username,
        password="hashed",
        name=username,
        role="admin" if "admin" in roles else "student",
        status=1,
    )
    db.add(user)
    db.flush()
    for role_code in roles:
        db.add(UserRoles(user_id=user.id, role_code=role_code))
    db.flush()
    return user


def _reservation(db, owner, lab, *, reviewer=None):
    item = Reservation(
        user_id=owner.id,
        lab_id=lab.id,
        date="2099-01-01",
        start_time="09:00",
        end_time="10:00",
        status=1,
        reviewer_id=reviewer.id if reviewer else None,
    )
    db.add(item)
    db.flush()
    return item


def test_delete_user_removes_owned_reservations_and_references(db):
    admin = _user(db, "delete_admin", ["admin"])
    target = _user(db, "delete_target", ["student"])
    other = _user(db, "delete_other", ["student"])
    lab = Lab(
        name="删除用户测试实验室",
        capacity=5,
        open_time="08:00",
        close_time="18:00",
        status=1,
    )
    db.add(lab)
    db.flush()

    owned = _reservation(db, target, lab, reviewer=target)
    other_reservation = _reservation(db, other, lab, reviewer=target)
    db.add_all(
        [
            ReservationStatusHistory(
                reservation_id=owned.id,
                from_status=0,
                to_status=1,
                action="approve",
                actor_id=target.id,
                request_id="owned-history",
            ),
            ReservationStatusHistory(
                reservation_id=other_reservation.id,
                from_status=0,
                to_status=1,
                action="approve",
                actor_id=target.id,
                request_id="other-history",
            ),
        ]
    )
    target_notification = Notification(
        user_id=target.id,
        type="reservation_approved",
        title="已通过",
        content="内容",
        reservation_id=owned.id,
        dedupe_key="delete-user:target",
    )
    other_notification = Notification(
        user_id=other.id,
        type="reservation_approved",
        title="已通过",
        content="内容",
        reservation_id=other_reservation.id,
        dedupe_key="delete-user:other",
    )
    db.add_all([target_notification, other_notification])
    db.flush()
    target_outbox = EmailOutbox(
        notification_id=target_notification.id,
        to_email="target@example.com",
        subject="已通过",
        body="内容",
        dedupe_key="delete-user:target:email",
    )
    other_outbox = EmailOutbox(
        notification_id=other_notification.id,
        to_email="other@example.com",
        subject="已通过",
        body="内容",
        dedupe_key="delete-user:other:email",
    )
    db.add_all([target_outbox, other_outbox])
    db.commit()

    target_id = target.id
    owned_id = owned.id
    other_reservation_id = other_reservation.id
    target_notification_id = target_notification.id
    other_notification_id = other_notification.id
    target_outbox_id = target_outbox.id
    other_outbox_id = other_outbox.id

    request = SimpleNamespace(state=SimpleNamespace(request_id="delete-user"))
    user_service.delete_user(request, db, target_id, admin)

    db.expire_all()
    assert db.get(User, target_id) is None
    assert db.get(Reservation, owned_id) is None
    assert db.get(Notification, target_notification_id) is None
    assert db.get(EmailOutbox, target_outbox_id) is None
    assert (
        db.scalar(
            select(ReservationStatusHistory).where(
                ReservationStatusHistory.reservation_id == owned_id
            )
        )
        is None
    )

    remaining_reservation = db.get(Reservation, other_reservation_id)
    assert remaining_reservation is not None
    assert remaining_reservation.reviewer_id is None
    remaining_history = db.scalar(
        select(ReservationStatusHistory).where(
            ReservationStatusHistory.reservation_id == other_reservation_id
        )
    )
    assert remaining_history.actor_id is None
    assert db.get(Notification, other_notification_id) is not None
    assert db.get(EmailOutbox, other_outbox_id) is not None
    assert (
        db.scalar(
            select(UserRoles).where(UserRoles.user_id == target_id)
        )
        is None
    )