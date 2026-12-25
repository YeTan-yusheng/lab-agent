import json
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, get_db
from app.dependencies.auth import get_current_user, require_capability
from app.models.user import User
from app.schemas.ai import ChatRequest
from app.services import agent_service
from app.core.permissions import Capability

router = APIRouter(prefix="/ai", tags=["AI相关的API"])


def _sse_line(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/chat/stream")
def chat(
    request: Request,
    data: ChatRequest,
    current_user: User = Depends(require_capability(Capability.use_ai)),
    db: Session = Depends(get_db),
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
