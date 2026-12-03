from enum import IntEnum, StrEnum


class KbDocumentStatus(IntEnum):
    DRAFT = 0
    ACTIVE = 1
    DISABLED = 2


class KbIndexStatus(IntEnum):
    PENDING = 0
    INDEXING = 1
    READY = 2
    FAILED = 3


class KbErrorCode(StrEnum):
    DOCUMENT_NOT_FOUND = "DOCUMENT_NOT_FOUND"
    DOCUMENT_CONFLICT = "DOCUMENT_CONFLICT"
    INVALID_FILE = "INVALID_FILE"
    INDEX_FAILED = "INDEX_FAILED"
    RETRIEVAL_EMPTY = "RETRIEVAL_EMPTY"
    INTERNAL_ERROR = "INTERNAL_ERROR"
