from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.exceptions import BusinessException
from app.core.password import hash_password, verify_password
from app.models import User
from app.models.base import Base
from app.schemas.user import PasswordUpdateRequest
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


def test_password_update_failure_rolls_back_and_raises(db, monkeypatch):
    user = User(
        username="password_failure_user",
        password=hash_password("old-password"),
        name="密码测试用户",
        role="student",
        status=1,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    request = SimpleNamespace(
        state=SimpleNamespace(request_id="req-password-failure")
    )

    def boom(*args, **kwargs):
        raise SQLAlchemyError("audit write failed")

    monkeypatch.setattr(user_service, "add_success_audit", boom)
    monkeypatch.setattr(user_service, "write_failed_audit", lambda **kwargs: None)

    with pytest.raises(BusinessException) as exc:
        user_service.update_password(
            request,
            db,
            user,
            PasswordUpdateRequest(
                old_password="old-password",
                new_password="new-password",
            ),
        )

    assert exc.value.code == 500
    assert exc.value.error_code == "INTERNAL_ERROR"
    db.expire_all()
    loaded = db.get(User, user.id)
    assert verify_password("old-password", loaded.password)
    assert loaded.token_version == 0