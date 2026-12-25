from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.permissions import Capability
from app.core.response import Response
from app.dependencies.auth import require_capability
from app.models.user import User
from app.schemas.kb import KbSearchRequest, KbUpdateRequest, KbAskRequest
from app.services import kb_document_service
from app.services import kb_retrieval_service
from app.services import kb_answer_service

router = APIRouter(prefix="/kb", tags=["知识库管理"])


@router.get("/documents")
def get_kb_document_list(
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=10, ge=1, le=100, description="每页数量"),
    keywords: str | None = Query(default=None, max_length=100),
    status: int | None = Query(default=None, ge=0, le=2),
    index_status: int | None = Query(default=None, ge=0, le=3),
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    result = kb_document_service.get_document_page_list(
        db, page, page_size, keywords, status, index_status
    )
    return Response.success(data=result)


@router.post("/documents")
def create_kb_document(
    request: Request,
    file: UploadFile = File(...),
    title: str | None = Form(default=None, max_length=200),
    status: int = Form(default=1, ge=0, le=2),
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    result = kb_document_service.create_document(
        db,
        current_user,
        file,
        title=title,
        status=status,
        request_id=request.state.request_id,
    )
    return Response.success(data=result)


@router.post("/documents/batch")
def create_kb_documents_batch(
    request: Request,
    files: list[UploadFile] = File(...),
    status: int = Form(default=1, ge=0, le=2),
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    result = kb_document_service.create_documents(
        db,
        current_user,
        files,
        status=status,
        request_id=request.state.request_id,
    )
    return Response.success(data=result)


@router.get("/documents/{document_id}")
def get_kb_document(
    document_id: int,
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    result = kb_document_service.get_document(db, document_id)
    return Response.success(data=result)


@router.put("/documents/{document_id}")
def update_kb_document(
    document_id: int,
    payload: KbUpdateRequest,
    request: Request,
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    result = kb_document_service.update_document(
        db,
        current_user,
        document_id,
        payload,
        request_id=request.state.request_id,
    )
    return Response.success(data=result)


@router.delete("/documents/{document_id}")
def delete_kb_document(
    document_id: int,
    request: Request,
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    kb_vector_store = getattr(request.app.state, "kb_vector_store", None)
    kb_document_service.delete_document(
        db,
        current_user,
        document_id,
        request_id=request.state.request_id,
        vector_store=kb_vector_store,
    )
    return Response.success(message="删除成功")


@router.post("/documents/{document_id}/reindex")
def reindex_kb_document(
    document_id: int,
    request: Request,
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    kb_vector_store = getattr(request.app.state, "kb_vector_store", None)
    result = kb_document_service.reindex_document(
        db,
        current_user,
        document_id,
        request_id=request.state.request_id,
        vector_store=kb_vector_store,
    )
    return Response.success(message="已加入重新索引队列", data=result)


@router.post("/search")
def search_kb(
    payload: KbSearchRequest,
    request: Request,
    current_user: User = Depends(require_capability(Capability.manage_kb)),
    db: Session = Depends(get_db),
):
    result = kb_retrieval_service.search_kb(
        db,
        payload.query,
        vector_store=getattr(request.app.state, "kb_vector_store", None),
        embedding_service=getattr(request.app.state, "kb_embedding_service", None),
        document_ids=payload.document_ids,
        top_k=payload.top_k,
        request_id=request.state.request_id,
    )
    return Response.success(data=result)


@router.post("/ask")
def ask_kb(
    payload: KbAskRequest,
    request: Request,
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
):
    result = kb_answer_service.ask_kb(
        db,
        payload.question,
        top_k=payload.top_k,
        vector_store=getattr(request.app.state, "kb_vector_store", None),
        embedding_service=getattr(request.app.state, "kb_embedding_service", None),
        request_id=request.state.request_id,
    )
    return Response.success(data=result)
