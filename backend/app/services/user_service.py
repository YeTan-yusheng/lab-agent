import json
import logging

from fastapi import Request
from sqlalchemy.orm import Session
from sqlalchemy import select, or_, func, delete, update
from sqlalchemy.exc import SQLAlchemyError

from app.schemas.user import (
    CurrentUserResponse,
    RolesUpdateRequest,
    UserDetailResponse,
    UserResponse,
    UserCreateRequest,
)
from app.models.user import User, UserRoles
from app.models.email_outbox import EmailOutbox
from app.models.notification import Notification
from app.models.reservation import Reservation
from app.models.reservation_status_history import ReservationStatusHistory
from app.schemas.user import UserUpdateRequest, PasswordUpdateRequest
from app.core.password import verify_password, hash_password
from app.core.exceptions import BusinessException
from app.core.pagination import paginate
from app.core.response import PageResponse
from app.core.permissions import RoleProfile, validate_roles
from app.services.audit_service import add_success_audit, write_failed_audit
from app.models.process_audit import ActionType
from app.models.kb_document import KbDocument
from app.models.ai import AiActionConfirmation, AiMessage, AiRun, AiThread

logger = logging.getLogger(__name__)


def get_user_info(user: User) -> CurrentUserResponse:
    """获取用户信息"""
    return build_current_user(user)


def update_user_info(
    db: Session, user: User, payload: UserUpdateRequest
) -> CurrentUserResponse:
    user_dict = payload.model_dump(exclude_unset=True, exclude=["role", "status"])
    for field, value in user_dict.items():
        setattr(user, field, value)

    db.commit()
    db.refresh(user)
    return build_current_user(user)


def update_password(
    request: Request, db: Session, user: User, payload: PasswordUpdateRequest
):
    if not verify_password(payload.old_password, user.password):
        raise BusinessException(code=400, message="原密码错误")
    if payload.new_password == payload.old_password:
        raise BusinessException(code=400, message="新密码不能与原密码相同")

    user.password = hash_password(payload.new_password)
    user.token_version += 1

    audit_dict = {
        "actor_user_id": user.id,
        "target_user_id": user.id,
        "action": ActionType.reset_password,
        "request_id": request.state.request_id,
    }
    try:
        db.flush()
        add_success_audit(db, result="success", **audit_dict)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        try:
            write_failed_audit(
                result="failed", error_code=str(type(e).__name__), **audit_dict
            )
        except Exception:
            logger.exception(
                "write_failed_audit_error",
                extra={"request_id": request.state.request_id},
            )
        raise BusinessException(
            code=500,
            message="修改密码失败",
            error_code="INTERNAL_ERROR",
        ) from e
    db.refresh(user)


def get_user_page_list(
    db: Session, page: int, page_size: int, keywords: str | None = None
) -> PageResponse:
    """分页模糊查询用户列表"""
    stmt = select(User)
    if keywords:
        stmt = stmt.where(
            or_(User.username.ilike(f"%{keywords}%"), User.name.ilike(f"%{keywords}%"))
        )

    items, total = paginate(
        db,
        stmt,
        page=page,
        page_size=page_size,
        order_by=User.id.desc(),
    )

    return PageResponse(
        list=[UserResponse.model_validate(item) for item in items], total=total
    )


def get_user_detail(db: Session, user_id: int) -> UserDetailResponse:
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if not user:
        raise BusinessException(code=404, message="用户不存在")

    profile = validate_roles([item.role_code for item in user.roles])
    return UserDetailResponse(
        **UserResponse.model_validate(user).model_dump(),
        roles=[role.value for role in profile.roles],
        display_name=profile.display_name,
    )


def create_user(
    request: Request, db: Session, payload: UserCreateRequest, current_user: User
) -> UserResponse:
    """用户管理新增用户"""
    existing = db.execute(
        select(User).where(User.username == payload.username)
    ).scalar_one_or_none()
    if existing:
        raise BusinessException(code=409, message="用户已存在")

    role_profile: RoleProfile = validate_roles(payload.roles)

    user = User(
        username=payload.username,
        password=hash_password(payload.password),
        name=payload.name or payload.username,
        role=role_profile.primary_role.value,
        email=payload.email,
        phone=payload.phone,
        avatar=payload.avatar,
        status=payload.status,
    )
    # 记录操作日志
    audit_dict = {
        "actor_user_id": current_user.id,
        "target_user_id": 0,
        "action": ActionType.create_user,
        "request_id": request.state.request_id,
    }
    try:
        db.add(user)
        db.flush()
        db.add_all(
            [
                UserRoles(user_id=user.id, role_code=role.value)
                for role in role_profile.roles
            ]
        )
        db.flush()
        audit_dict["target_user_id"] = user.id
        add_success_audit(db, result="success", **audit_dict)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        write_failed_audit(
            result="failed", error_code=str(type(e).__name__), **audit_dict
        )
        raise BusinessException(message="创建用户失败") from e

    db.refresh(user)
    return UserResponse.model_validate(user)


def update_user(
    request: Request,
    db: Session,
    user_id: int,
    payload: UserUpdateRequest,
    current_user: User,
) -> UserResponse:
    """用户管理-更新用户"""
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if not user:
        raise BusinessException(code=404, message="用户不存在")

    if payload.status == 0:
        ensure_not_last_active_admin(db, user_id)

    new_status = payload.status if user.status != payload.status else None
    data = payload.model_dump(exclude_unset=True)

    for filed, value in data.items():
        setattr(user, filed, value)
    # 判断是否是禁用用户 -> 禁用用户时，需要更新token_version 并添加审计
    if new_status is not None:
        user.token_version += 1
        audit_dict = {
            "actor_user_id": current_user.id,
            "target_user_id": user_id,
            "action": (
                ActionType.disable_user if new_status == 0 else ActionType.enable_user
            ),
            "request_id": request.state.request_id,
        }
        try:
            db.flush()
            add_success_audit(db, result="success", **audit_dict)
            db.commit()
        except SQLAlchemyError as e:
            db.rollback()
            write_failed_audit(
                result="failed", error_code=str(type(e).__name__), **audit_dict
            )
            raise BusinessException(
                message=f"{"禁用" if new_status == 0 else '启用'}用户失败"
            ) from e
    else:
        db.commit()
    db.refresh(user)
    return UserResponse.model_validate(user)


def update_user_roles(
    request: Request,
    db: Session,
    current_user: User,
    user_id: int,
    payload: RolesUpdateRequest,
) -> UserResponse:
    """用户管理-更新用户角色"""
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if not user:
        raise BusinessException(code=404, message="用户不存在")

    role_profile = validate_roles(payload.roles)
    if user_id == current_user.id:
        raise BusinessException(code=403, message="不能更新当前登录的账号角色")

    ensure_not_last_admin(db, user_id, role_profile)
    # 记录操作日志
    audit_dict = {
        "actor_user_id": current_user.id,
        "target_user_id": user_id,
        "old_roles": json.dumps(_get_current_roles(db, user_id)),
        "new_roles": json.dumps([role.value for role in role_profile.roles]),
        "action": ActionType.update_roles,
        "request_id": request.state.request_id,
    }
    try:
        db.execute(delete(UserRoles).where(UserRoles.user_id == user_id))
        db.add_all(
            [
                UserRoles(user_id=user.id, role_code=role.value)
                for role in role_profile.roles
            ]
        )
        user.role = role_profile.primary_role.value
        user.token_version += 1
        db.flush()
        add_success_audit(db, result="success", **audit_dict)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        write_failed_audit(
            result="failed", error_code=str(type(e).__name__), **audit_dict
        )
        raise BusinessException(message="更新用户角色失败") from e

    db.refresh(user)
    return UserResponse.model_validate(user)


def delete_user(request: Request, db: Session, user_id: int, current_user: User):
    """用户管理删除用户"""
    if user_id == current_user.id:
        raise BusinessException(code=403, message="不能删除当前登录的账号")

    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if not user:
        raise BusinessException(code=404, message="用户不存在")

    ensure_not_last_active_admin(db, user_id)
    audit_dict = {
        "actor_user_id": current_user.id,
        "target_user_id": user_id,
        "action": ActionType.delete_user,
        "request_id": request.state.request_id,
    }
    try:
        reservation_ids = list(
            db.scalars(
                select(Reservation.id).where(Reservation.user_id == user_id)
            ).all()
        )

        notification_filter = Notification.user_id == user_id
        if reservation_ids:
            notification_filter = or_(
                notification_filter,
                Notification.reservation_id.in_(reservation_ids),
            )

        notification_ids = select(Notification.id).where(notification_filter)
        db.execute(
            delete(EmailOutbox).where(EmailOutbox.notification_id.in_(notification_ids))
        )
        db.execute(delete(Notification).where(notification_filter))

        # 保留他人预约的历史，但解除对目标用户的外键引用
        db.execute(
            update(ReservationStatusHistory)
            .where(ReservationStatusHistory.actor_id == user_id)
            .values(actor_id=None)
        )
        db.execute(
            update(Reservation)
            .where(Reservation.reviewer_id == user_id)
            .values(reviewer_id=None)
        )
        db.execute(
            update(Reservation)
            .where(Reservation.cancelled_by == user_id)
            .values(cancelled_by=None)
        )

        if reservation_ids:
            db.execute(
                delete(ReservationStatusHistory).where(
                    ReservationStatusHistory.reservation_id.in_(reservation_ids)
                )
            )
            db.execute(delete(Reservation).where(Reservation.id.in_(reservation_ids)))

        db.execute(
            update(KbDocument)
            .where(KbDocument.uploaded_by == user_id)
            .values(uploaded_by=None)
        )

        # 删除目标角色ai数据
        thread_ids = db.scalars(
            select(AiThread.id).where(AiThread.user_id == user_id)
        ).all()
        db.execute(
            delete(AiActionConfirmation).where(
                or_(
                    AiActionConfirmation.user_id == user_id,
                    AiActionConfirmation.thread_id.in_(thread_ids),
                )
            )
        )
        if thread_ids:
            db.execute(delete(AiMessage).where(AiMessage.thread_id.in_(thread_ids)))
        db.execute(
            delete(AiRun).where(
                or_(
                    AiRun.user_id == user_id,
                    AiRun.thread_id.in_(thread_ids),
                )
            )
        )
        db.execute(delete(AiThread).where(AiThread.user_id == user_id))

        db.delete(user)
        db.flush()
        add_success_audit(db, result="success", **audit_dict)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        write_failed_audit(
            result="failed", error_code=str(type(e).__name__), **audit_dict
        )
        raise BusinessException(message="删除用户失败") from e


def build_current_user(user: User) -> CurrentUserResponse:
    """构建当前用户响应"""
    profile = validate_roles([role.role_code for role in user.roles])
    return CurrentUserResponse(
        **UserResponse.model_validate(user).model_dump(),
        **profile.to_api(),
    )


def _get_current_roles(db: Session, user_id: int) -> list[str]:
    """获取用户当前所有角色"""
    current_roles = [
        role.role_code
        for role in db.execute(
            select(UserRoles).where(UserRoles.user_id == user_id)
        ).scalars()
    ]
    return current_roles


def ensure_not_last_admin(db: Session, user_id: int, role_profile: RoleProfile):
    # 检查是否会移除除操作者外的最后一个其他管理员角色
    current_roles = _get_current_roles(db, user_id)
    if ("admin" in current_roles) and (
        "admin" not in {r.value for r in role_profile.roles}
    ):
        ensure_not_last_active_admin(db, user_id)


def ensure_not_last_active_admin(db: Session, user_id: int):
    """检查是否会删除最后一个活跃的管理员"""
    lock_last_admin_scope(db, user_id)

    other_admins = db.execute(
        select(func.count(func.distinct(UserRoles.user_id)))
        .join(User, User.id == UserRoles.user_id)
        .where(
            UserRoles.role_code == "admin",
            User.status == 1,
            UserRoles.user_id != user_id,
        )
    ).scalar_one()
    if other_admins == 0:
        raise BusinessException(message="至少保留一个其他管理员角色")


def lock_last_admin_scope(db: Session, target_user_id: int) -> None:
    """锁定最后一个活跃的管理员角色"""
    admin_user_ids = select(UserRoles.user_id).where(UserRoles.role_code == "admin")

    stmt = (
        select(User.id)
        .where(
            or_(
                User.id == target_user_id,
                User.id.in_(admin_user_ids),
            )
        )
        .order_by(User.id)
        .with_for_update()
    )
    db.execute(stmt).scalars().all()
