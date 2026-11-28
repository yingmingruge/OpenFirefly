"""聊天接口：支持普通 JSON 与 SSE 流式响应。"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.config import get_settings
from app.core.security import enforce_rate_limit, get_current_user
from app.database.models import User
from app.schemas.chat import ChatRequest
from app.services.chat_service import ChatError, chat_service, sse_event

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])
settings = get_settings()


def _validate(message: str) -> str:
    text = (message or "").strip()
    if not text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "empty_message", "message": "消息不能为空"},
        )
    if len(text) > settings.max_message_chars:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "code": "message_too_long",
                "message": f"消息长度超过 {settings.max_message_chars} 字符上限",
            },
        )
    return text


@router.post("/chat")
async def chat(
    payload: ChatRequest,
    request: Request,
    user: User = Depends(get_current_user),
) -> Any:
    enforce_rate_limit(f"chat:{user.id}", settings.rate_limit_per_minute)
    message = _validate(payload.message)
    wants_stream = bool(payload.stream) or "text/event-stream" in request.headers.get("accept", "")

    if not wants_stream:
        try:
            result = await chat_service.chat(
                user=user,
                conversation_id=payload.conversation_id,
                message=message,
                max_tokens=payload.max_tokens,
            )
        except ChatError as exc:
            raise HTTPException(
                status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}
            ) from exc
        return JSONResponse(content=result)

    async def event_stream():
        try:
            async for item in chat_service.stream_chat(
                user=user,
                conversation_id=payload.conversation_id,
                message=message,
                max_tokens=payload.max_tokens,
            ):
                yield sse_event(item["type"], item)
        except ChatError as exc:
            yield sse_event("error", {"type": "error", "code": exc.code, "message": exc.message})
        except Exception:  # pragma: no cover - 兜底，避免向客户端泄漏堆栈
            logger.exception("stream failed")
            yield sse_event(
                "error", {"type": "error", "code": "internal_error", "message": "服务内部错误"}
            )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
