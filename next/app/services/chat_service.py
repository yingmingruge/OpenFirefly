"""聊天业务编排：会话归属校验 → 上下文组装 → 模型调用 → 落库与状态更新。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.context_manager import ContextManager, ContextResult
from app.core.conversation_manager import conversation_manager
from app.core.model_client import BaseChatModel, ModelError, Usage, get_model_client
from app.core.tokens import estimate_tokens
from app.database.connection import SessionLocal, tokens_used_today
from app.database.models import ApiUsage, Conversation, Message, User, utcnow
from app.knowledge.knowledge_manager import knowledge_retriever
from app.memory.memory_manager import memory_manager
from app.persona.persona_loader import load_persona

logger = logging.getLogger(__name__)
settings = get_settings()


class ChatError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass
class PreparedChat:
    conversation_id: str
    created: bool
    context: ContextResult
    model_name: str
    max_tokens: int
    history_count: int
    meta: Dict[str, Any] = field(default_factory=dict)


_locks: Dict[str, asyncio.Lock] = {}


def _lock_for(conversation_id: str) -> asyncio.Lock:
    lock = _locks.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[conversation_id] = lock
        if len(_locks) > 2000:
            for key in [k for k, v in _locks.items() if not v.locked()]:
                _locks.pop(key, None)
    return lock


class ChatService:
    def __init__(self, model: Optional[BaseChatModel] = None) -> None:
        self.model = model or get_model_client()
        self.context_manager = ContextManager()

    # ---------------- 会话与历史 ----------------
    async def ensure_conversation(
        self, session: AsyncSession, user: User, conversation_id: Optional[str]
    ) -> Tuple[Conversation, bool]:
        if conversation_id:
            conversation = await session.get(Conversation, conversation_id)
            if conversation is None or conversation.status != "active" or conversation.user_id != user.id:
                # 统一返回同样的错误，避免通过 ID 探测他人会话是否存在
                raise ChatError("conversation_not_found", "会话不存在或无权访问", 404)
            return conversation, False

        total = await session.execute(
            select(func.count()).select_from(Conversation).where(
                Conversation.user_id == user.id, Conversation.status == "active"
            )
        )
        if int(total.scalar_one() or 0) >= settings.max_sessions_per_user:
            raise ChatError("too_many_sessions", "会话数量已达上限，请先删除旧会话", 429)
        conversation = Conversation(user_id=user.id, model=self.model_model_name(), title="新的对话")
        session.add(conversation)
        await session.commit()
        await session.refresh(conversation)
        return conversation, True

    def model_model_name(self) -> str:
        return getattr(self.model, "model", settings.deepseek_model)

    async def _load_history(self, session: AsyncSession, conversation_id: str) -> List[Dict[str, str]]:
        result = await session.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.seq.desc())
            .limit(settings.history_max_messages * 2)
        )
        rows = list(result.scalars().all())
        rows.reverse()
        return [{"role": r.role, "content": r.content} for r in rows if r.role in ("user", "assistant")]

    async def _next_seq(self, session: AsyncSession, conversation_id: str) -> int:
        result = await session.execute(
            select(func.coalesce(func.max(Message.seq), 0)).where(Message.conversation_id == conversation_id)
        )
        return int(result.scalar_one() or 0) + 1

    # ---------------- 准备上下文 ----------------
    async def prepare(
        self,
        *,
        user: User,
        conversation_id: Optional[str],
        message: str,
        max_tokens: Optional[int] = None,
    ) -> PreparedChat:
        message = (message or "").strip()
        if not message:
            raise ChatError("empty_message", "消息不能为空", 422)
        if len(message) > settings.max_message_chars:
            raise ChatError("message_too_long", f"消息长度超过 {settings.max_message_chars} 字符上限", 413)

        used_today = await tokens_used_today()
        if used_today >= settings.daily_token_budget:
            raise ChatError("daily_budget_exhausted", "今日模型额度已用完，请明天再试", 429)

        async with SessionLocal() as session:
            conversation, created = await self.ensure_conversation(session, user, conversation_id)
            history = await self._load_history(session, conversation.id)
            state = await conversation_manager.get_state(session, conversation.id)
            memories = await memory_manager.retrieve(
                session, user_id=user.id, query=message, limit=6
            )
            knowledgeable = await knowledge_retriever.search(session, query=message, limit=4)

            seq = await self._next_seq(session, conversation.id)
            session.add(
                Message(
                    conversation_id=conversation.id,
                    seq=seq,
                    role="user",
                    content=message,
                    token_count=estimate_tokens(message),
                )
            )
            if conversation.title in ("新的对话", "") or not conversation.title:
                conversation.title = message[:24] or "新的对话"
            conversation.updated_at = utcnow()
            conversation.model = self.model_model_name()
            await session.commit()

            persona = load_persona()
            context = self.context_manager.build(
                persona=persona.content,
                state_summary=conversation_manager.summary_text(state),
                memories=memories,
                knowledge=knowledgeable,
                history=history,
                user_message=message,
            )

        output_limit = settings.model_max_output_tokens
        if max_tokens:
            output_limit = int(max_tokens)
        # 思考型模型的 reasoning_tokens 与正文共用预算：低于下限会出现空回复
        output_limit = max(
            settings.model_min_output_tokens, min(output_limit, settings.model_max_output_tokens)
        )

        return PreparedChat(
            conversation_id=conversation.id,
            created=created,
            context=context,
            model_name=self.model_model_name(),
            max_tokens=output_limit,
            history_count=len(history),
            meta={
                "budget": context.budget,
                "estimated_prompt_tokens": context.estimated_tokens,
                "dropped_messages": context.dropped_messages,
                "truncated": context.truncated,
                "persona_version": persona.version,
                "persona_status": "draft" if persona.is_draft else "reviewed",
                "memory_hits": len(memories),
                "knowledge_hits": len(knowledgeable),
                "history_messages": len(history),
            },
        )

    # ---------------- 落库 ----------------
    async def _finalize(
        self,
        *,
        conversation_id: str,
        user_id: str,
        reply: str,
        usage: Usage,
        latency_ms: int,
        status: str = "ok",
        error_code: str = "",
        last_user_message: str = "",
    ) -> str:
        async with SessionLocal() as session:
            conversation = await session.get(Conversation, conversation_id)
            seq = await self._next_seq(session, conversation_id)
            message_id = ""
            if reply:
                row = Message(
                    conversation_id=conversation_id,
                    seq=seq,
                    role="assistant",
                    content=reply,
                    token_count=usage.completion_tokens or estimate_tokens(reply),
                    model=self.model_model_name(),
                )
                session.add(row)
                await session.flush()
                message_id = row.id
                state = await conversation_manager.get_state(session, conversation_id)
                state = conversation_manager.update(
                    state, user_message=last_user_message, assistant_message=reply
                )
                await conversation_manager.save_state(session, conversation_id, state)
            if conversation:
                conversation.updated_at = utcnow()
                conversation.model = self.model_model_name()

            if usage.prompt_tokens or usage.completion_tokens or status != "ok":
                session.add(
                    ApiUsage(
                        user_id=user_id,
                        conversation_id=conversation_id,
                        model=self.model_model_name(),
                        prompt_tokens=usage.prompt_tokens,
                        completion_tokens=usage.completion_tokens,
                        total_tokens=usage.total_tokens
                        or usage.prompt_tokens + usage.completion_tokens,
                        latency_ms=latency_ms,
                        status=status,
                        error_code=error_code[:64],
                    )
                )
            await session.commit()
            return message_id

    # ---------------- 非流式 ----------------
    async def chat(
        self,
        *,
        user: User,
        conversation_id: Optional[str],
        message: str,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        prepared = await self.prepare(
            user=user, conversation_id=conversation_id, message=message.strip(), max_tokens=max_tokens
        )
        started = time.monotonic()
        try:
            reply, usage, finish_reason = await self.model.complete(
                prepared.context.messages, max_tokens=prepared.max_tokens
            )
        except ModelError as exc:
            await self._finalize(
                conversation_id=prepared.conversation_id,
                user_id=user.id,
                reply="",
                usage=Usage(),
                latency_ms=int((time.monotonic() - started) * 1000),
                status="error",
                error_code=exc.code,
                last_user_message=message,
            )
            raise ChatError(exc.code, exc.message, exc.status_code) from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        if not reply.strip():
            truncated = finish_reason == "length"
            code = "output_truncated" if truncated else "empty_response"
            text = "这次回复被长度限制截断了，请再说一次" if truncated else "模型没有返回内容，请重试"
            await self._finalize(
                conversation_id=prepared.conversation_id,
                user_id=user.id,
                reply="",
                usage=usage,
                latency_ms=latency_ms,
                status="error",
                error_code=code,
                last_user_message=message,
            )
            raise ChatError(code, text, 502)

        message_id = await self._finalize(
            conversation_id=prepared.conversation_id,
            user_id=user.id,
            reply=reply,
            usage=usage,
            latency_ms=latency_ms,
            last_user_message=message,
        )
        return {
            "conversation_id": prepared.conversation_id,
            "message_id": message_id,
            "reply": reply,
            "model": prepared.model_name,
            "usage": usage.as_dict(),
            "latency_ms": latency_ms,
            "meta": prepared.meta,
        }

    # ---------------- 流式 ----------------
    async def stream_chat(
        self,
        *,
        user: User,
        conversation_id: Optional[str],
        message: str,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        prepared = await self.prepare(
            user=user, conversation_id=conversation_id, message=message.strip(), max_tokens=max_tokens
        )
        lock = _lock_for(prepared.conversation_id)
        async with lock:
            yield {
                "type": "meta",
                "conversation_id": prepared.conversation_id,
                "created": prepared.created,
                "model": prepared.model_name,
                "meta": prepared.meta,
            }
            started = time.monotonic()
            buffer: List[str] = []
            usage = Usage()
            finish_reason: Optional[str] = None
            try:
                async for chunk in self.model.stream_chat(
                    prepared.context.messages, max_tokens=prepared.max_tokens
                ):
                    if chunk.usage:
                        usage = chunk.usage
                    if chunk.finish_reason:
                        finish_reason = chunk.finish_reason
                    if chunk.delta:
                        buffer.append(chunk.delta)
                        yield {"type": "delta", "text": chunk.delta}
            except ModelError as exc:
                latency_ms = int((time.monotonic() - started) * 1000)
                await self._finalize(
                    conversation_id=prepared.conversation_id,
                    user_id=user.id,
                    reply="".join(buffer).strip(),
                    usage=usage,
                    latency_ms=latency_ms,
                    status="error",
                    error_code=exc.code,
                    last_user_message=message,
                )
                yield {"type": "error", "code": exc.code, "message": exc.message}
                return

            reply = "".join(buffer).strip()
            latency_ms = int((time.monotonic() - started) * 1000)
            if not reply:
                truncated = finish_reason == "length"
                code = "output_truncated" if truncated else "empty_response"
                text = "这次回复被长度限制截断了，请再说一次" if truncated else "模型没有返回内容，请重试"
                await self._finalize(
                    conversation_id=prepared.conversation_id,
                    user_id=user.id,
                    reply="",
                    usage=usage,
                    latency_ms=latency_ms,
                    status="error",
                    error_code=code,
                    last_user_message=message,
                )
                yield {"type": "error", "code": code, "message": text}
                return

            message_id = await self._finalize(
                conversation_id=prepared.conversation_id,
                user_id=user.id,
                reply=reply,
                usage=usage,
                latency_ms=latency_ms,
                last_user_message=message,
            )
            yield {
                "type": "done",
                "conversation_id": prepared.conversation_id,
                "message_id": message_id,
                "model": prepared.model_name,
                "usage": usage.as_dict(),
                "latency_ms": latency_ms,
            }


chat_service = ChatService()


def sse_event(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
