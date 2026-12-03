from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint, text

from app.models.base import Base
from app.models.kb_document import KbDocument
from typing import TYPE_CHECKING


class KbChunk(Base):
    __tablename__ = "kb_chunks"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "chunk_index", name="uq_kb_chunk_document_id_chunk_index"
        ),
        UniqueConstraint("embedding_id", name="uq_kb_chunk_embedding_id"),
        Index("idx_kb_chunk_document_id", "document_id"),
        {"comment": "知识库分块表"},
    )

    document_id: Mapped[int] = mapped_column(
        ForeignKey(
            "kb_documents.id", name="fk_kb_chunk_document_id", ondelete="RESTRICT"
        ),
        nullable=False,
        comment="知识库文档ID",
    )
    chunk_index: Mapped[int] = mapped_column(nullable=False, comment="文档内序号")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="chunk原文")
    heading: Mapped[str | None] = mapped_column(String(255), comment="所属标题或章节")
    token_count: Mapped[int] = mapped_column(
        default=0, server_default=text("0"), nullable=False, comment="估算token"
    )
    char_start: Mapped[int | None] = mapped_column(comment="chunk在原文中的起始位置")
    char_end: Mapped[int | None] = mapped_column(comment="chunk在原文中的结束位置")
    embedding_id: Mapped[str | None] = mapped_column(String(100), comment="Chroma id")

    if TYPE_CHECKING:
        from app.models.kb_document import KbDocument

    document: Mapped["KbDocument"] = relationship("KbDocument", back_populates="chunks")
