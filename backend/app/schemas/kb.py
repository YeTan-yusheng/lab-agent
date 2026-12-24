from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from enum import StrEnum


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


class KbSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500, description="查询文本")
    top_k: int = Field(default=5, ge=1, le=10, description="返回的结果数量")
    document_ids: list[int] | None = Field(
        default=None, description="指定文档ID列表，若为None则搜索所有文档"
    )

    @field_validator("query")
    @classmethod
    def _check_query(cls, v: str) -> str:
        if v is None or v.strip() == "":
            raise ValueError("query不能为空")
        return v.strip()

    @field_validator("document_ids")
    @classmethod
    def _check_document_ids(cls, v: list[int] | None) -> list[int] | None:
        if v is not None and len(v) == 0:
            raise ValueError("document_ids 不能为空列表")
        for doc_id in v or []:
            if doc_id <= 0 or isinstance(doc_id, bool) or not isinstance(doc_id, int):
                raise ValueError("document_ids 中的ID必须为正整数")
        return v


class KbSearchCitation(BaseModel):
    citation_id: str
    document_id: int
    chunk_id: int
    chunk_index: int
    title: str
    source_name: str
    heading: str | None = None
    content: str
    snippet: str
    score: float
    vector_score: float | None = None
    bm25_score: float | None = None


class RETRIEVAL_METHOD(StrEnum):
    EMPTY = "empty"
    HYBRID = "hybrid"
    BM25_ONLY = "bm25_only"


class KbSearchResponse(BaseModel):
    query: str
    results: list[KbSearchCitation]
    total: int = 0
    duration_ms: int = 0
    degraded: bool = False
    retrieval_method: RETRIEVAL_METHOD = RETRIEVAL_METHOD.EMPTY


class KbAskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500, description="问题文本")
    top_k: int = Field(default=5, ge=1, le=10, description="返回的结果数量")

    @field_validator("question")
    @classmethod
    def _check_question(cls, v: str) -> str:
        if v is None or v.strip() == "":
            raise ValueError("question不能为空")
        return v.strip()


class KbRetrievalMeta(BaseModel):
    count: int = 0
    degraded: bool = False
    retrieval_method: RETRIEVAL_METHOD = RETRIEVAL_METHOD.EMPTY
    latency_ms: int = 0


class KbAskResponse(BaseModel):
    question: str
    answer: str
    has_answer: bool = False
    citations: list[KbSearchCitation] = Field(default_factory=list)
    retrieval: KbRetrievalMeta
    answer_degraded: bool = False
