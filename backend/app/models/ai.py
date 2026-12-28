from enum import StrEnum
import uuid
from sqlalchemy import (
    CHAR,
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column
from datetime import datetime

from app.models.base import Base
from app.models.user import User


class TriggerType(StrEnum):
    chat = "chat"
    summary = "summary"


class AiRunStatus(StrEnum):
    running = "running"
    completed = "completed"
    waiting_confirmation = "waiting_confirmation"
    aborted = "aborted"
    failed = "failed"


class AiMessageStatus(StrEnum):
    streaming = "streaming"
    completed = "completed"
    aborted = "aborted"
    failed = "failed"


class AiActionConfirmationStatus(StrEnum):
    pending = "pending"
    confirmed = "confirmed"
    rejected = "rejected"
    expired = "expired"
    failed = "failed"


class AiMessageRole(StrEnum):
    user = "user"
    assistant = "assistant"


class AiThread(Base):
    __tablename__ = "ai_threads"
    __table_args__ = (
        Index("idx_ai_threads_user_last_msg", "user_id", "last_message_at"),
        {"comment": "会话线程"},
    )

    id: Mapped[str] = mapped_column(
        CHAR(36),
        primary_key=True,
        autoincrement=False,
        default=lambda: str(uuid.uuid4()),
        nullable=False,
        comment="主键ID",
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey(User.id), comment="用户ID", nullable=False
    )
    title: Mapped[str] = mapped_column(
        String(120), default="新对话", comment="会话标题", nullable=False
    )
    summary: Mapped[str | None] = mapped_column(Text, comment="单线程滚动摘要")
    summary_until_message_id: Mapped[int | None] = mapped_column(
        BigInteger, comment="摘要已覆盖到的最大 ai_messages.id"
    )
    last_message_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, comment="最后消息发送时间"
    )


class AiRun(Base):
    __tablename__ = "ai_runs"
    __table_args__ = (
        Index("idx_ai_runs_thread_status", "thread_id", "status"),
        Index("idx_ai_runs_user_started", "user_id", "started_at"),
        Index("idx_ai_runs_request_id", "request_id"),
        {"comment": "对话运行"},
    )

    id: Mapped[str] = mapped_column(
        CHAR(36),
        primary_key=True,
        autoincrement=False,
        default=lambda: str(uuid.uuid4()),
        nullable=False,
        comment="主键ID",
    )
    thread_id: Mapped[str] = mapped_column(
        ForeignKey(AiThread.id), comment="所属线程id", nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey(User.id), comment="用户ID", nullable=False
    )
    request_id: Mapped[str] = mapped_column(
        String(64), comment="请求ID，串联 HTTP / 日志 / 工具审计"
    )
    trigger_type: Mapped[TriggerType] = mapped_column(
        String(20), comment="触发类型 chat / summary", nullable=False
    )
    model: Mapped[str | None] = mapped_column(String(100), comment="实际调用的模型名")
    prompt_tokens: Mapped[int] = mapped_column(
        Integer, comment="提示词 token 数量", default=0, nullable=False
    )
    completion_tokens: Mapped[int] = mapped_column(
        Integer, comment="生成内容 token 数量", default=0, nullable=False
    )
    total_tokens: Mapped[int] = mapped_column(
        Integer, comment="总 token 数量", default=0, nullable=False
    )
    tool_call_count: Mapped[int] = mapped_column(
        Integer, comment="工具调用次数", default=0, nullable=False
    )
    latency_ms: Mapped[int] = mapped_column(
        Integer, comment="调用延迟时间（毫秒）", default=0, nullable=False
    )
    status: Mapped[AiRunStatus] = mapped_column(
        String(30),
        comment="运行状态running / completed / waiting_confirmation / aborted / failed",
        nullable=False,
    )
    error_code: Mapped[str | None] = mapped_column(String(64), comment="失败错误码")
    started_at: Mapped[datetime] = mapped_column(
        DateTime, comment="开始时间", nullable=False, default=datetime.now
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, comment="结束时间")


class AiMessage(Base):
    __tablename__ = "ai_messages"
    __table_args__ = (
        Index("idx_ai_messages_thread_id", "thread_id", "id"),
        {"comment": "对话消息"},
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
        nullable=False,
        comment="主键ID",
    )
    thread_id: Mapped[str] = mapped_column(
        ForeignKey(AiThread.id), comment="所属线程id", nullable=False
    )
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey(AiRun.id), comment="所属运行id"
    )
    role: Mapped[AiMessageRole] = mapped_column(
        String(20), comment="角色 user / assistant", nullable=False
    )
    content: Mapped[str] = mapped_column(Text, comment="消息内容", nullable=False)
    status: Mapped[AiMessageStatus] = mapped_column(
        String(20),
        comment="消息状态 streaming / completed / aborted / failed",
        nullable=False,
    )
    citations_json: Mapped[str | None] = mapped_column(
        Text, comment="结构化 RAG 引用 JSON"
    )
    steps_json: Mapped[str | None] = mapped_column(
        Text, comment="工具调用步骤摘要 JSON"
    )
    confirmation_id: Mapped[str | None] = mapped_column(
        CHAR(36), comment="关联的 HITL 待确认单 ID"
    )


class AiActionConfirmation(Base):
    __tablename__ = "ai_action_confirmations"
    __table_args__ = (
        Index("idx_ai_confirm_thread_status", "thread_id", "status"),
        Index("idx_ai_confirm_user_status_exp", "user_id", "status", "expires_at"),
        {"comment": "服务端 HITL 预约待确认单"},
    )

    id: Mapped[str] = mapped_column(
        CHAR(36),
        primary_key=True,
        autoincrement=False,
        default=lambda: str(uuid.uuid4()),
        nullable=False,
        comment="主键ID",
    )
    thread_id: Mapped[str] = mapped_column(
        ForeignKey(AiThread.id), comment="所属线程id", nullable=False
    )
    run_id: Mapped[str] = mapped_column(
        ForeignKey(AiRun.id), comment="所属运行id", nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey(User.id), comment="用户ID", nullable=False
    )
    tool_name: Mapped[str] = mapped_column(
        String(64), comment="工具名称", nullable=False
    )
    required_capability: Mapped[str] = mapped_column(
        String(64), comment="所需能力book_lab / book_equipment", nullable=False
    )
    payload_json: Mapped[str] = mapped_column(
        Text, comment="冻结的工具参数快照（防止前端篡改）", nullable=False
    )
    display_summary: Mapped[str] = mapped_column(
        Text, comment="面向用户展示的确认摘要", nullable=False
    )
    status: Mapped[AiActionConfirmationStatus] = mapped_column(
        String(20),
        comment="确认状态 pending / confirmed / rejected / expired / failed",
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime, comment="过期时间（默认创建后 10 分钟）", nullable=False
    )
    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="确认/拒绝/过期判定时间"
    )
    result_json: Mapped[str | None] = mapped_column(Text, comment="执行结果快照")
    error_code: Mapped[str | None] = mapped_column(String(64), comment="失败错误码")
    request_id: Mapped[str] = mapped_column(
        String(64), comment="发起请求 ID", nullable=False
    )
