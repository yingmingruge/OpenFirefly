"""请求 / 响应模型。"""
from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class SessionCreate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=80)


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    model: str = ""
    created_at: datetime
    updated_at: datetime
    message_count: int = 0


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    role: str
    content: str
    seq: int
    token_count: int = 0
    created_at: datetime


class SessionDetail(BaseModel):
    session: SessionOut
    messages: List[MessageOut]
    state: dict = {}


class ChatRequest(BaseModel):
    conversation_id: Optional[str] = Field(default=None, max_length=40)
    message: str
    stream: bool = False
    max_tokens: Optional[int] = Field(default=None, ge=1)


class UsageOut(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatResponse(BaseModel):
    conversation_id: str
    message_id: str
    reply: str
    model: str
    usage: UsageOut
    latency_ms: int


class AnonymousIdentity(BaseModel):
    user_id: str
    access_token: str
    token_hint: str
    notice: str = "请妥善保存 access_token，它只返回这一次；请求时使用 Authorization: Bearer <token>"


class MemoryCreate(BaseModel):
    content: str = Field(min_length=1, max_length=1000)
    category: Literal["semantic", "episodic", "relationship", "profile"] = "semantic"
    source_kind: Literal["A", "B"] = "A"
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class MemoryUpdate(BaseModel):
    content: Optional[str] = Field(default=None, min_length=1, max_length=1000)
    category: Optional[Literal["semantic", "episodic", "relationship", "profile"]] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class MemoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    category: str
    content: str
    source_kind: str
    confidence: float
    status: str
    created_at: datetime
    updated_at: datetime
