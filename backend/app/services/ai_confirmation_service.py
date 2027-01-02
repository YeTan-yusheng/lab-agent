import json
import logging
import time
from datetime import datetime, timedelta
from typing import Any
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.core.reservation_lifecycle import ReservationErrorCode
from app.models.lab import Lab
from app.services import reservation_service
from app.core.database import SessionLocal
from app.models.equipment import Equipment
from app.core.exceptions import BusinessException
from app.schemas.ai import ConfirmationResponse
from app.schemas.reservation import ReservationCreateRequest
from app.models.user import User, UserRoles
from app.core.permissions import (
    RoleProfile,
    RoleValidationError,
    booking_capability,
    validate_roles,
)
from app.models.ai import (
    AiActionConfirmation,
    AiActionConfirmationStatus,
    AiMessage,
    AiMessageRole,
    AiMessageStatus,
    AiThread,
)
from app.services.audit_service import (
    add_success_tool_calling_audit,
    write_failed_tool_calling_audit,
)

logger = logging.getLogger(__name__)


def serialize_confirmation(
    confirmation: AiActionConfirmation, now=None
) -> ConfirmationResponse:
    """把ORM转成响应Schema, 过期映射"""
    now = now or datetime.now()
    expires_at = confirmation.expires_at
    return ConfirmationResponse(
        id=confirmation.id,
        thread_id=confirmation.thread_id,
        run_id=confirmation.run_id,
        tool_name=confirmation.tool_name,
        display_summary=confirmation.display_summary,
        payload=json.loads(confirmation.payload_json),
        status=(
            AiActionConfirmationStatus.expired.value
            if expires_at <= now
            and confirmation.status == AiActionConfirmationStatus.pending.value
            else confirmation.status
        ),
        expires_at=expires_at,
        decided_at=confirmation.decided_at,
        result=(
            json.loads(confirmation.result_json) if confirmation.result_json else None
        ),
        error_code=confirmation.error_code,
        create_time=confirmation.create_time,
    )


def _fresh_profile(db: Session, user_id: int) -> tuple[User | None, RoleProfile | None]:
    """不回滚实时权限复核，返回用户和角色权限信息"""
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if user is None or user.status != 1:
        return None, None

    role_codes = db.scalars(
        select(UserRoles.role_code).where(UserRoles.user_id == user_id)
    ).all()
    try:
        profile = validate_roles(role_codes)
    except RoleValidationError:
        return None, None
    return user, profile


def _add_assistant_message(
    db: Session,
    thread_id: str,
    content: str,
) -> AiMessage:
    """添加助手消息"""
    thread = db.execute(
        select(AiThread).where(AiThread.id == thread_id)
    ).scalar_one_or_none()
    if not thread:
        raise BusinessException(
            code=404, message="会话不存在", error_code="AI_THREAD_NOT_FOUND"
        )
    message = AiMessage(
        thread_id=thread_id,
        run_id=None,
        role=AiMessageRole.assistant.value,
        content=content,
        status=AiMessageStatus.completed.value,
    )
    db.add(message)
    thread.last_message_at = datetime.now()
    return message


def _joint_display_summary(
    lab_name: str,
    equipment_name: str | None,
    date: str,
    start_time: str,
    end_time: str,
    remark: str | None = None,
) -> str:
    """生成预约确认单的显示摘要"""
    if equipment_name:
        return f"预约[{lab_name}的{equipment_name}]，日期：{date}，预约时间：{start_time}-{end_time}，备注：{remark if remark else "无"}"
    else:
        return f"预约[{lab_name}]，日期：{date}，预约时间：{start_time}-{end_time}，备注：{remark if remark else "无"}"


def get_confirmations_by_ids(
    db: Session, confirmation_ids: list[str], now=None
) -> dict[str, ConfirmationResponse]:
    """根据确认单ID列表获取确认单信息，返回字典映射"""
    if not confirmation_ids:
        return {}
    confirmations = db.scalars(
        select(AiActionConfirmation).where(
            AiActionConfirmation.id.in_(confirmation_ids)
        )
    ).all()
    now = now or datetime.now()

    confirmations_map: dict[str, ConfirmationResponse] = {}
    for confirmation in confirmations:
        confirmations_map[confirmation.id] = serialize_confirmation(
            confirmation, now=now
        )
    return confirmations_map


def create_reservation_confirmation(
    db: Session,
    *,
    thread_id: str,
    run_id: str,
    user_id: int,
    request_id: str,
    tool_name: str,
    required_capability: str,
    payload: ReservationCreateRequest,
    commit: bool = True,
) -> ConfirmationResponse:
    """创建预约确认单"""

    user, profile = _fresh_profile(db, user_id)
    if not user or not profile:
        raise BusinessException(
            code=403, message="用户不存在或已被禁用", error_code="USER_NOT_FOUND"
        )
    required = booking_capability(payload.equipment_id)
    if not profile.has(required):
        raise BusinessException(
            code=403,
            message="无权限预约该类型资源",
            error_code=ReservationErrorCode.FORBIDDEN.value,
        )

    check_result = reservation_service.check_availability(
        db, payload, lock_conflicts=False
    )
    if not check_result.available:
        raise BusinessException(
            code=check_result.http_status,
            message=check_result.message,
            error_code=check_result.reason_code,
        )

    try:
        lab = db.execute(
            select(Lab).where(Lab.id == payload.lab_id)
        ).scalar_one_or_none()
        if lab is None:
            raise BusinessException(
                code=404,
                message="实验室不存在",
                error_code=ReservationErrorCode.NOT_FOUND.value,
            )
        if payload.equipment_id:
            equipment = db.execute(
                select(Equipment).where(
                    Equipment.lab_id == payload.lab_id,
                    Equipment.id == payload.equipment_id,
                )
            ).scalar_one_or_none()
            if equipment is None:
                raise BusinessException(
                    code=404,
                    message="设备不存在",
                    error_code=ReservationErrorCode.NOT_FOUND.value,
                )

        display_summary = _joint_display_summary(
            lab_name=lab.name,
            equipment_name=equipment.name if payload.equipment_id else None,
            date=payload.date,
            start_time=payload.start_time,
            end_time=payload.end_time,
            remark=payload.remark,
        )

        payload_json = json.dumps(payload.model_dump(), ensure_ascii=False)
        confirmation = AiActionConfirmation(
            thread_id=thread_id,
            run_id=run_id,
            user_id=user_id,
            tool_name=tool_name,
            required_capability=required_capability,
            payload_json=payload_json,
            display_summary=display_summary,
            status=AiActionConfirmationStatus.pending.value,
            expires_at=datetime.now()
            + timedelta(minutes=settings.ai_confirmation_ttl_minutes),
            request_id=request_id,
        )
        db.add(confirmation)
        if commit:
            db.commit()
        else:
            db.flush()
        return serialize_confirmation(confirmation)
    except BusinessException as e:
        if commit:
            db.rollback()
        raise e


def _validate_confirmation(
    db: Session, confirmation: AiActionConfirmation | None, now=None
) -> None:
    """验证预约确认单是否有效"""
    now = now or datetime.now()
    if confirmation is None:
        raise BusinessException(
            code=404,
            message="未找到预约确认单",
            error_code="AI_CONFIRMATION_NOT_FOUND",
        )
    if confirmation.status != AiActionConfirmationStatus.pending.value:
        raise BusinessException(
            code=409,
            message="预约确认单已被处理",
            error_code="AI_CONFIRMATION_CONFLICT",
        )
    if confirmation.expires_at <= now:
        confirmation.status = AiActionConfirmationStatus.expired.value
        confirmation.decided_at = now
        db.commit()
        raise BusinessException(
            code=409,
            message="预约确认单已过期",
            error_code="AI_CONFIRMATION_EXPIRED",
        )


def _failed_confirmation(
    db: Session,
    confirmation_id: str,
    current_user: User,
    e: BusinessException,
    now=None,
):
    now = now or datetime.now()
    db.rollback()
    confirmation = db.execute(
        select(AiActionConfirmation)
        .where(
            AiActionConfirmation.id == confirmation_id,
            AiActionConfirmation.user_id == current_user.id,
        )
        .with_for_update()
    ).scalar_one_or_none()

    confirmation.status = AiActionConfirmationStatus.failed.value
    confirmation.decided_at = now
    confirmation.result_json = None
    confirmation.error_code = (e.error_code or str(e.code))[:64]
    db.execute(
        update(AiThread)
        .where(AiThread.id == confirmation.thread_id)
        .values(last_message_at=now)
    )
    _add_assistant_message(db, confirmation.thread_id, f"预约确认失败：{e.message}")
    db.commit()
    db.refresh(confirmation)


def confirm_action(
    db: Session,
    *,
    confirmation_id: str,
    current_user: User,
    request_id: str,
    audit_session_factory=SessionLocal,
    now=None,
) -> ConfirmationResponse:
    """确认操作"""
    start_time = time.perf_counter()
    now = now or datetime.now()

    db.rollback()
    db.expire_all()

    confirmation = db.execute(
        select(AiActionConfirmation)
        .where(
            AiActionConfirmation.id == confirmation_id,
            AiActionConfirmation.user_id == current_user.id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    _validate_confirmation(db, confirmation, now)

    profile: RoleProfile | None = None
    required_capability = confirmation.required_capability
    tool_name = confirmation.tool_name
    thread_id = confirmation.thread_id
    run_id = confirmation.run_id
    try:
        user, profile = _fresh_profile(db, current_user.id)
        if not user or not profile:
            raise BusinessException(
                code=403, message="用户不存在或已被禁用", error_code="USER_NOT_FOUND"
            )

        if not profile.has(required_capability):
            raise BusinessException(
                code=403,
                message="无权限预约该类型资源",
                error_code=ReservationErrorCode.FORBIDDEN.value,
            )

        payload = ReservationCreateRequest.model_validate_json(
            confirmation.payload_json
        )
        reservation = reservation_service.create_reservation(
            db, user, payload, request_id=request_id, commit=False
        )
        confirmation.status = AiActionConfirmationStatus.confirmed.value
        confirmation.decided_at = now
        confirmation.result_json = json.dumps(
            {"reservation_id": reservation.id, "status": reservation.status},
            ensure_ascii=False,
        )
        db.execute(
            update(AiThread).where(AiThread.id == thread_id).values(last_message_at=now)
        )

        _add_assistant_message(
            db,
            thread_id,
            f"预约已成功创建，预约ID:{reservation.id}，待审核",
        )

        add_success_tool_calling_audit(
            db,
            user_id=user.id,
            roles=(
                json.dumps([r.value for r in profile.roles], ensure_ascii=False)
                if profile.roles
                else "[]"
            ),
            capability=required_capability,
            tool_name=tool_name,
            request_id=request_id,
            result="success",
            error_code=None,
            thread_id=thread_id,
            run_id=run_id,
            latency_ms=int((time.perf_counter() - start_time) * 1000),
        )
        db.commit()

        return serialize_confirmation(confirmation, now=now)
    except BusinessException as e:
        _failed_confirmation(db, confirmation_id, current_user, e, now=now)
        write_failed_tool_calling_audit(
            session_factory=audit_session_factory,
            user_id=current_user.id,
            roles=(
                json.dumps([r.value for r in profile.roles], ensure_ascii=False)
                if profile and profile.roles
                else "[]"
            ),
            capability=required_capability,
            tool_name=tool_name,
            request_id=request_id,
            result="failed",
            error_code=(e.error_code or str(e.code))[:64],
            thread_id=thread_id,
            run_id=run_id,
            latency_ms=int((time.perf_counter() - start_time) * 1000),
        )
        raise
    except Exception as e:
        db.rollback()
        logger.exception("确认操作失败: %s", str(e))
        raise BusinessException(
            code=500, message="确认操作失败", error_code="INTERNAL_SERVER_ERROR"
        )


def reject_action(
    db: Session,
    *,
    confirmation_id: str,
    current_user: User,
    now=None,
):
    """拒绝操作"""
    now = now or datetime.now()
    db.rollback()
    db.expire_all()

    confirmation = db.execute(
        select(AiActionConfirmation)
        .where(
            AiActionConfirmation.id == confirmation_id,
            AiActionConfirmation.user_id == current_user.id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    _validate_confirmation(db, confirmation, now)

    try:
        user, profile = _fresh_profile(db, current_user.id)
        if not user or not profile:
            raise BusinessException(
                code=403, message="用户不存在或已被禁用", error_code="USER_NOT_FOUND"
            )
        confirmation.status = AiActionConfirmationStatus.rejected.value
        confirmation.decided_at = now

        db.execute(
            update(AiThread)
            .where(AiThread.id == confirmation.thread_id)
            .values(last_message_at=now)
        )
        _add_assistant_message(db, confirmation.thread_id, "已取消本次预约申请")

        db.commit()
        return serialize_confirmation(confirmation, now=now)
    except BusinessException as e:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.exception("拒绝操作失败: %s", str(e))
        raise BusinessException(
            code=500, message="拒绝操作失败", error_code="INTERNAL_SERVER_ERROR"
        )
