import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.exceptions import BusinessException
from app.models import User
from app.models.base import Base
from app.services import reservation_service, user_service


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


@pytest.mark.parametrize(
    ("page", "page_size"),
    [
        (0, 10),
        (1, 0),
        (1, 101),
    ],
)
def test_user_list_rejects_invalid_pagination(db, page, page_size):
    with pytest.raises(BusinessException) as exc:
        user_service.get_user_page_list(db, page, page_size)

    assert exc.value.code == 422


@pytest.mark.parametrize(
    ("page", "page_size"),
    [
        (0, 10),
        (1, 0),
        (1, 101),
    ],
)
def test_reservation_list_rejects_invalid_pagination(db, page, page_size):
    user = User(
        username=f"pagination_user_{page}_{page_size}",
        password="hashed",
        name="分页测试用户",
        role="student",
        status=1,
    )
    db.add(user)
    db.commit()

    with pytest.raises(BusinessException) as exc:
        reservation_service.get_reservation_page_list(
            db,
            user,
            page,
            page_size,
        )

    assert exc.value.code == 422