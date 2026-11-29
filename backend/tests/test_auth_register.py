import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.exceptions import BusinessException
from app.models.base import Base
from app.schemas.auth import RegisterRequest
from app.services import auth_service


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


def test_register_duplicate_race_returns_409(db, monkeypatch):
    def duplicate_flush():
        raise IntegrityError(
            "INSERT INTO users",
            {},
            Exception("duplicate username"),
        )

    monkeypatch.setattr(db, "flush", duplicate_flush)

    with pytest.raises(BusinessException) as exc:
        auth_service.register(
            db,
            RegisterRequest(
                username="race_user",
                password="123456",
                name="并发注册",
            ),
        )

    assert exc.value.code == 409