from datetime import datetime
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from app.models.base import Base

from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING


class KbDocument(Base):
    __tablename__ = "kb_documents"
    __table_args__ = (
        CheckConstraint("status IN (0,1,2)", name="ck_kb_document_status"),
        CheckConstraint(
            "index_status IN (0,1,2,3)", name="ck_kb_document_index_status"
        ),
        UniqueConstraint(
            "source_name", "version", name="uq_kb_document_source_name_version"
        ),
        Index("idx_kb_document_status_index_status_id", "status", "index_status", "id"),
        Index("idx_kb_document_content_hash", "content_hash"),
        {"comment": "知识库文档表"},
    )

    title: Mapped[str] = mapped_column(String(200), nullable=False, comment="文档标题")
    source_name: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="原始文件名/来源"
    )
    file_path: Mapped[str | None] = mapped_column(
        String(500), comment="原文件路径，不公开"
    )
    mime_type: Mapped[str] = mapped_column(
        String(100), nullable=False, comment="文件类型"
    )
    content_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="原文 hash"
    )
    version: Mapped[int] = mapped_column(
        default=1, server_default=text("1"), nullable=False, comment="同来源版本"
    )
    status: Mapped[int] = mapped_column(
        default=0,
        server_default=text("0"),
        nullable=False,
        comment="文档状态：0 草稿、1 启用、2 停用",
    )
    index_status: Mapped[int] = mapped_column(
        default=0,
        server_default=text("0"),
        nullable=False,
        comment="索引状态：0 待索引、1 索引中、2 就绪、3 失败",
    )
    index_error: Mapped[str | None] = mapped_column(
        String(500), comment="失败原因，脱敏"
    )
    chunk_count: Mapped[int] = mapped_column(
        default=0, server_default=text("0"), nullable=False, comment="当前 chunk 数"
    )
    uploaded_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL", name="fk_kb_documents_uploaded_by"),
        comment="上传人ID，用户注销后为空",
    )
    indexed_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="最近成功索引时间"
    )

    if TYPE_CHECKING:
        from app.models.kb_chunk import KbChunk

    chunks: Mapped[list["KbChunk"]] = relationship("KbChunk", back_populates="document")
