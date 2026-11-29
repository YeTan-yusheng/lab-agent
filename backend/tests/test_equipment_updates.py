import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.exceptions import BusinessException
from app.models import Equipment, Lab, Reservation, User
from app.models.base import Base
from app.schemas.equipment import EquipmentUpdateRequest
from app.services import equipment_service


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


def _seed(db):
    user = User(
        username="equipment_move_user",
        password="hashed",
        name="设备迁移用户",
        role="student",
        status=1,
    )
    first = Lab(
        name="设备迁移实验室A",
        capacity=5,
        open_time="08:00",
        close_time="18:00",
        status=1,
    )
    second = Lab(
        name="设备迁移实验室B",
        capacity=5,
        open_time="08:00",
        close_time="18:00",
        status=1,
    )
    db.add_all([user, first, second])
    db.flush()
    equipment = Equipment(
        lab_id=first.id,
        name="设备迁移设备",
        quantity=1,
        status=1,
    )
    db.add(equipment)
    db.flush()
    reservation = Reservation(
        user_id=user.id,
        lab_id=first.id,
        equipment_id=equipment.id,
        date="2099-01-01",
        start_time="09:00",
        end_time="10:00",
        status=0,
    )
    db.add(reservation)
    db.commit()
    return equipment, second


def test_equipment_with_reservations_cannot_change_lab(db):
    equipment, target_lab = _seed(db)

    with pytest.raises(BusinessException) as exc:
        equipment_service.update_equipment(
            db,
            equipment.id,
            EquipmentUpdateRequest(lab_id=target_lab.id),
        )

    assert exc.value.code == 409
    db.refresh(equipment)
    assert equipment.lab_id != target_lab.id