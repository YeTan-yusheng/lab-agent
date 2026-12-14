from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class KbDocumentResponse(BaseModel):
    id: int
    title: str
    source_name: str
    mime_type: str
    version: int
    status: int
    index_status: int
    index_error: str | None = None
    chunk_count: int
    uploaded_by: int | None = None
    indexed_at: datetime | None = None
    create_time: datetime
    update_time: datetime

    model_config = ConfigDict(from_attributes=True)


class KbBatchUploadError(BaseModel):
    source_name: str
    code: int
    message: str


class KbBatchUploadResponse(BaseModel):
    total: int
    succeeded: int
    failed: int
    items: list[KbDocumentResponse] = Field(default_factory=list)
    errors: list[KbBatchUploadError] = Field(default_factory=list)


class KbUpdateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200, description="文档标题")
    status: int | None = Field(
        default=None, ge=0, le=2, description="0 草稿、1 启用、2 停用"
    )

    @model_validator(mode="after")
    def _require_change(self):
        if self.title is None and self.status is None:
            raise ValueError("至少提供 title 或 status")
        return self


class ChunkDraft(BaseModel):
    content: str
    chunk_index: int
    heading: str
    char_start: int
    char_end: int
    token_count: int


class DocumentIndexResponse(BaseModel):
    document_id: int
    chunk_count: int = 0
    duration_ms: int = 0
    request_id: str | None = None
    found: bool = True
    index_status: int | None = None
    index_error: str | None = None
