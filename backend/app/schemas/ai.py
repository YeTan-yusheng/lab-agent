from datetime import datetime
from pydantic import BaseModel, ConfigDict
from typing import Any, Literal


class ChatMessage(BaseModel):
    role: Literal["assistant", "user"]
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]


class AiThreadResponse(BaseModel):
    id: str
    user_id: int
    title: str
    summary: str | None = None
    summary_until_message_id: int | None = None
    last_message_at: datetime | None = None
    create_time: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class MessagesResponse(BaseModel):
    id: int
    thread_id: str
    role: Literal["assistant", "user"]
    content: str
    status: str
    citations: Any | None = None
    steps: Any | None = None
    confirmation_id: str | None = None
    create_time: datetime | None = None


class AiThreadDetail(BaseModel):
    id: str
    title: str
    last_message_at: datetime | None = None
    create_time: datetime | None = None
    messages: list[MessagesResponse]


class SendMessageRequest(BaseModel):
    content: str
