import json
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, get_db
from app.core.response import Response
from app.dependencies.auth import require_capability
from app.models.user import User
from app.schemas.ai import ChatRequest, SendMessageRequest
from app.services import agent_service, ai_thread_service, ai_confirmation_service
from app.core.permissions import Capability, get_role_profile

router = APIRouter(prefix="/ai", tags=["AI相关的API"])


def _sse_line(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/threads")
def get_ai_thread_list(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
):
    result = ai_thread_service.get_thread_page_list(db, current_user, page, page_size)
    return Response.success(data=result)


@router.post("/threads")
def create_ai_thread(
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
):
    result = ai_thread_service.create_thread(db, current_user)
    return Response.success(data=result)


@router.get("/threads/{thread_id}")
def get_ai_thread(
    thread_id: str,
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
):
    result = ai_thread_service.get_thread_detail(db, current_user, thread_id)
    return Response.success(data=result)


@router.delete("/threads/{thread_id}")
def delete_ai_thread(
    thread_id: str,
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
):
    ai_thread_service.delete_thread(db, current_user, thread_id)
    return Response.success(message="删除成功")


@router.post("/chat/stream")
def chat(
    request: Request,
    data: ChatRequest,
    current_user: User = Depends(require_capability(Capability.use_ai)),
):
    user_id = current_user.id
    request_id = request.state.request_id
    kb_embedding_service = getattr(request.app.state, "kb_embedding_service", None)
    kb_vector_store = getattr(request.app.state, "kb_vector_store", None)

    async def event_generator():
        with SessionLocal() as db:
            stream_user = db.get(User, user_id)
            if stream_user is None or stream_user.status != 1:
                yield _sse_line(
                    {"type": "error", "message": "用户不存在或已被禁用，请重新登录"}
                )
                return
            async for event in agent_service.stream_agent(
                db,
                stream_user,
                data,
                request_id=request_id,
                embedding_service=kb_embedding_service,
                vector_store=kb_vector_store,
            ):
                yield _sse_line(event)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/threads/{thread_id}/messages/stream")
def chat_in_thread(
    thread_id: str,
    request: Request,
    data: SendMessageRequest,
    current_user: User = Depends(require_capability(Capability.use_ai)),
):
    request_id = request.state.request_id
    kb_embedding_service = getattr(request.app.state, "kb_embedding_service", None)
    kb_vector_store = getattr(request.app.state, "kb_vector_store", None)
    profile = get_role_profile(current_user)

    with SessionLocal() as db:
        prepared = ai_thread_service.prepare_thread_run(
            request_id, db, current_user, thread_id, data.content
        )

    async def event_generator():
        async for event in agent_service.stream_thread_agent(
            current_user,
            prepared,
            profile=profile,
            session_factory=SessionLocal,
            thread_id=thread_id,
            request_id=request_id,
            embedding_service=kb_embedding_service,
            vector_store=kb_vector_store,
        ):
            yield _sse_line(event)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/confirmations/{confirmation_id}/confirm")
def confirm_action(
    confirmation_id: str,
    request: Request,
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
):
    request_id = request.state.request_id
    result = ai_confirmation_service.confirm_action(
        db,
        confirmation_id=confirmation_id,
        current_user=current_user,
        request_id=request_id,
    )
    return Response.success(data=result)


@router.post("/confirmations/{confirmation_id}/reject")
def reject_action(
    confirmation_id: str,
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
):
    result = ai_confirmation_service.reject_action(
        db, confirmation_id=confirmation_id, current_user=current_user
    )
    return Response.success(data=result)
