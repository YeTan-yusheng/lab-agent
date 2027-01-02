import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.response import PageResponse
from app.models.ai import (
    AiActionConfirmation,
    AiMessage,
    AiMessageRole,
    AiMessageStatus,
    AiRun,
    AiRunStatus,
    AiThread,
    TriggerType,
)
from app.core.exceptions import BusinessException
from app.core.pagination import paginate, validate_page
from app.models.user import User
from app.schemas.ai import (
    AiThreadDetail,
    AiThreadResponse,
    MessagesResponse,
)
from app.services.ai_confirmation_service import get_confirmations_by_ids


@dataclass(frozen=True)
class HistoryMessage:
    role: str
    content: str


@dataclass(frozen=True)
class PreparedThreadRun:
    thread_id: str
    run_id: str
    user_message_id: int
    assistant_message_id: int
    title: str
    history: list[HistoryMessage]
    request_id: str


@dataclass(frozen=True)
class FinalizedThreadRun:
    run_id: str
    assistant_message_id: int
    thread_id: str


def _parse_json_optional(value: str | None):
    if value is None or value == "":
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def get_thread_page_list(
    db: Session,
    current_user: User,
    page: int,
    page_size: int,
) -> PageResponse:
    """分页查询会话线程列表"""
    validate_page(page, page_size)

    stmt = select(AiThread).where(AiThread.user_id == current_user.id)

    items, total = paginate(
        db,
        stmt,
        page=page,
        page_size=page_size,
        order_by=AiThread.last_message_at.desc(),
    )

    return PageResponse(
        list=[AiThreadResponse.model_validate(item) for item in items], total=total
    )


def get_thread_detail(
    db: Session, current_user: User, thread_id: str
) -> AiThreadDetail | None:
    """获取会话线程详情"""
    thread = db.execute(
        select(AiThread).where(
            AiThread.id == thread_id, AiThread.user_id == current_user.id
        )
    ).scalar_one_or_none()
    if not thread:
        raise BusinessException(
            code=404, message="会话不存在", error_code="AI_THREAD_NOT_FOUND"
        )

    messages = db.scalars(
        select(AiMessage)
        .where(AiMessage.thread_id == thread_id)
        .order_by(AiMessage.id.asc())
    ).all()

    confirmations = get_confirmations_by_ids(
        db, [msg.confirmation_id for msg in messages if msg.confirmation_id]
    )

    messages_details = [
        MessagesResponse(
            id=msg.id,
            thread_id=msg.thread_id,
            role=msg.role,
            content=msg.content,
            status=msg.status,
            citations=_parse_json_optional(msg.citations_json),
            steps=_parse_json_optional(msg.steps_json),
            confirmation_id=msg.confirmation_id,
            create_time=msg.create_time,
            confirmation=confirmations.get(msg.confirmation_id, None),
        )
        for msg in messages
    ]

    return AiThreadDetail(
        id=thread.id,
        title=thread.title,
        last_message_at=thread.last_message_at,
        messages=messages_details,
        create_time=thread.create_time,
    )


def create_thread(db: Session, current_user: User) -> AiThreadResponse:
    """创建会话线程"""
    thread = AiThread(user_id=current_user.id, title="新对话")
    db.add(thread)
    db.commit()
    db.refresh(thread)
    return AiThreadResponse.model_validate(thread)


def delete_thread(db: Session, current_user: User, thread_id: str) -> None:
    """删除会话线程"""
    thread = db.execute(
        select(AiThread).where(
            AiThread.id == thread_id, AiThread.user_id == current_user.id
        )
    ).scalar_one_or_none()
    if not thread:
        raise BusinessException(
            code=404, message="会话不存在", error_code="AI_THREAD_NOT_FOUND"
        )

    db.execute(
        delete(AiActionConfirmation).where(
            AiActionConfirmation.thread_id == thread_id,
        )
    )
    db.execute(delete(AiMessage).where(AiMessage.thread_id == thread_id))
    db.execute(delete(AiRun).where(AiRun.thread_id == thread_id))
    db.execute(delete(AiThread).where(AiThread.id == thread_id))

    db.commit()


def prepare_thread_run(
    request_id: str, db: Session, current_user: User, thread_id: str, content: str
) -> PreparedThreadRun:
    """准备会话线程运行：锁定线程、写入用户消息/运行/占位助手消息并返回历史"""
    now = datetime.now()

    thread = db.execute(
        select(AiThread)
        .where(AiThread.id == thread_id, AiThread.user_id == current_user.id)
        .with_for_update()
    ).scalar_one_or_none()
    if not thread:
        raise BusinessException(
            code=404, message="会话不存在", error_code="AI_THREAD_NOT_FOUND"
        )

    clean_content = (content or "").strip()
    if clean_content == "":
        raise BusinessException(
            code=400, message="消息内容不能为空", error_code="AI_MESSAGE_CONTENT_EMPTY"
        )

    running = db.scalars(
        select(AiRun)
        .where(
            AiRun.thread_id == thread_id,
            AiRun.status == AiRunStatus.running.value,
        )
        .order_by(AiRun.started_at.asc())
        .with_for_update()
    ).all()
    if running:
        for run in running:
            started_at = run.started_at
            if started_at is None or now - started_at <= timedelta(minutes=3):
                raise BusinessException(
                    code=409,
                    message="当前会话有未完成的运行，请等待完成或取消后再发送新消息",
                    error_code="AI_THREAD_BUSY",
                )
        for run in running:
            run.status = AiRunStatus.failed.value
            run.finished_at = now
            run.error_code = "AI_RUN_STALE"
            for message in db.scalars(
                select(AiMessage).where(
                    AiMessage.run_id == run.id,
                    AiMessage.role == AiMessageRole.assistant.value,
                )
            ).all():
                message.status = AiMessageStatus.failed.value

    if thread.title == "新对话":
        title_text = " ".join(clean_content.split())
        thread.title = title_text[:24]

    user_message = AiMessage(
        thread_id=thread.id,
        role=AiMessageRole.user.value,
        content=clean_content,
        status=AiMessageStatus.completed.value,
    )
    run = AiRun(
        thread_id=thread.id,
        user_id=current_user.id,
        request_id=request_id,
        trigger_type=TriggerType.chat.value,
        status=AiRunStatus.running.value,
        started_at=now,
    )
    db.add_all([user_message, run])
    db.flush()
    user_message.run_id = run.id

    assistant_message = AiMessage(
        thread_id=thread.id,
        run_id=run.id,
        role=AiMessageRole.assistant.value,
        content="",
        status=AiMessageStatus.streaming.value,
    )
    db.add(assistant_message)
    db.flush()

    history = list(
        db.scalars(
            select(AiMessage)
            .where(
                AiMessage.thread_id == thread.id,
                AiMessage.status == AiMessageStatus.completed.value,
            )
            .order_by(AiMessage.id.asc())
        ).all()
    )
    thread.last_message_at = now

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise

    return PreparedThreadRun(
        thread_id=thread.id,
        run_id=run.id,
        user_message_id=user_message.id,
        assistant_message_id=assistant_message.id,
        title=thread.title,
        history=[HistoryMessage(role=msg.role, content=msg.content) for msg in history],
        request_id=request_id,
    )


def finalize_thread_run(
    db: Session,
    run_id: str,
    assistant_message_id: int,
    content: str,
    status: str,
    *,
    message_status: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    tool_call_count: int = 0,
    latency_ms: int = 0,
    error_code: str | None = None,
    model: str | None = None,
    citations_json: str | None = None,
    steps_json: str | None = None,
    confirmation_id: str | None = None,
    finished_at: datetime | None = None,
) -> FinalizedThreadRun:
    """收尾会话线程运行：更新助手消息、运行流水和线程最后消息时间"""
    now = datetime.now()
    finish_time = finished_at or now

    run = db.execute(
        select(AiRun).where(AiRun.id == run_id).with_for_update()
    ).scalar_one_or_none()
    if run is None:
        raise BusinessException(
            code=404, message="运行记录不存在", error_code="AI_RUN_NOT_FOUND"
        )

    assistant_message = db.execute(
        select(AiMessage).where(AiMessage.id == assistant_message_id).with_for_update()
    ).scalar_one_or_none()
    if assistant_message is None or assistant_message.thread_id != run.thread_id:
        raise BusinessException(
            code=404, message="助手消息不存在", error_code="AI_MESSAGE_NOT_FOUND"
        )

    thread = db.execute(
        select(AiThread).where(AiThread.id == run.thread_id).with_for_update()
    ).scalar_one_or_none()
    if thread is None:
        raise BusinessException(
            code=404, message="会话不存在", error_code="AI_THREAD_NOT_FOUND"
        )

    assistant_message.content = content
    if message_status is not None:
        assistant_message.status = message_status
    elif status == AiRunStatus.waiting_confirmation.value:
        assistant_message.status = AiMessageStatus.completed.value
    else:
        assistant_message.status = status
    assistant_message.citations_json = citations_json
    assistant_message.steps_json = steps_json
    assistant_message.confirmation_id = confirmation_id

    run.status = status
    run.prompt_tokens = int(prompt_tokens or 0)
    run.completion_tokens = int(completion_tokens or 0)
    run.total_tokens = int(total_tokens or 0)
    run.tool_call_count = int(tool_call_count or 0)
    run.latency_ms = int(latency_ms or 0)
    run.error_code = error_code
    run.finished_at = finish_time
    if model is not None:
        run.model = model

    thread.last_message_at = now

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise

    return FinalizedThreadRun(
        run_id=run_id,
        assistant_message_id=assistant_message_id,
        thread_id=thread.id,
    )
