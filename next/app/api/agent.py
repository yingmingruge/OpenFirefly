"""Agent HTTP 接口：Bearer 令牌鉴权，NDJSON 流式返回。

安全边界：
- 仅持有 agent_tokens 中令牌的调用方可访问；
- 每条记忆与每个向量库都按 user_id 隔离，客户端无法指定他人或路径；
- Agent 只有三条固定命令（story_search / memory_read / memory_write），
  没有 shell、没有联网、没有文件读写。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.embedding import get_embedder
from app.agent.paths import (
    agent_commands_file,
    agent_guide_file,
    user_dir,
    user_memory_store,
    user_shortterm_store,
    story_store_path,
)
from app.agent.provision import provision_user
from app.agent.service import AgentError, AgentService, lookup_agent_token, workspace_name_for
from app.agent.vector_store import VectorStore
from app.core import wallet
from app.core.config import get_settings
from app.core.security import enforce_rate_limit
from app.database.connection import get_session
from app.database.models import AgentContextState, AgentRun, AgentToken, utcnow

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agent", tags=["agent"])
settings = get_settings()
service = AgentService()


async def require_agent_token(
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> AgentToken:
    token = ""
    if authorization:
        parts = authorization.split(None, 1)
        token = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else authorization.strip()
    row = await lookup_agent_token(session, token)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_agent_token", "message": "Agent 令牌无效"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    row.last_used_at = utcnow()
    await session.commit()
    return row


def _ndjson(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False) + "\n"


@router.get("/me")
async def agent_me(
    token: AgentToken = Depends(require_agent_token),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    provision_user(token.user_id)
    directory = user_dir(token.user_id)
    memory = VectorStore(user_memory_store(token.user_id))
    shortterm = VectorStore(user_shortterm_store(token.user_id))
    story = VectorStore(story_store_path(), read_only=True)

    runs = await session.execute(
        select(func.count()).select_from(AgentRun).where(AgentRun.user_id == token.user_id)
    )
    state_row = await session.execute(
        select(AgentContextState).where(AgentContextState.user_id == token.user_id)
    )
    state = state_row.scalar_one_or_none()

    files = {
        "persona": get_settings().persona_file.is_file(),
        "guide": agent_guide_file().is_file(),
        "commands": agent_commands_file().is_file(),
        "memory_db": user_memory_store(token.user_id).is_file(),
        "shortterm_db": user_shortterm_store(token.user_id).is_file(),
    }
    return {
        "user_id": token.user_id,
        "label": token.label,
        "dir": str(directory),
        "files": files,
        "story": {
            "path": str(story_store_path()),
            "chunks": story.count(),
            "read_only": True,
        },
        "memory_items": memory.count(),
        "shortterm_items": shortterm.count(),
        "compacted": bool(state and state.compacted_at),
        "compaction_count": int(state.compaction_count) if state else 0,
        "runs": int(runs.scalar_one() or 0),
        "embedding": get_embedder().status,
        "model": settings.deepseek_model,
        "threshold_tokens": int(settings.agent_model_window * settings.agent_context_ratio),
    }


@router.post("/run")
async def agent_run(
    request: Request,
    token: AgentToken = Depends(require_agent_token),
) -> StreamingResponse:
    if not settings.agent_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "agent_disabled", "message": "Agent 功能未启用"},
        )
    enforce_rate_limit(f"agent:{token.id}", settings.agent_rate_limit_per_min)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail={"code": "invalid_json", "message": "请求体不是合法 JSON"})
    message = str((body or {}).get("message") or "").strip()
    if not message:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "empty_message", "message": "message 不能为空"},
        )
    if len(message) > settings.agent_max_message_chars:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={"code": "message_too_long", "message": "消息过长"},
        )

    async def event_stream():
        try:
            async for item in service.run(user_id=token.user_id, message=message):
                yield _ndjson(item)
        except AgentError as exc:
            yield _ndjson({"type": "error", "code": exc.code, "message": exc.message})
        except Exception:
            logger.exception("agent stream failed user=%s", token.user_id)
            yield _ndjson({"type": "error", "code": "agent_internal_error", "message": "Agent 运行异常"})

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/memories")
async def list_memories(
    token: AgentToken = Depends(require_agent_token),
) -> List[Dict[str, Any]]:
    store = VectorStore(user_memory_store(token.user_id))
    return [
        {
            "id": item["id"],
            "content": item["text"],
            "category": (item.get("meta") or {}).get("category", "other"),
            "source": (item.get("meta") or {}).get("source", "unknown"),
            "created_at": item["created_at"],
        }
        for item in store.recent(limit=100)
    ]


@router.post("/memories", status_code=status.HTTP_201_CREATED)
async def add_memory(
    payload: Dict[str, Any],
    token: AgentToken = Depends(require_agent_token),
) -> Dict[str, Any]:
    content = str((payload or {}).get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=422, detail={"code": "empty_content", "message": "content 不能为空"})
    category = str((payload or {}).get("category") or "other").strip()
    embedder = get_embedder()
    vector = embedder.embed_one(content[:400])
    if vector is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "embedding_unavailable", "message": "记忆向量化不可用"},
        )
    store = VectorStore(user_memory_store(token.user_id))
    doc_id = store.add(content[:400], vector, meta={"category": category, "source": "api"})
    return {"id": doc_id, "content": content[:400], "category": category}


@router.delete("/memories/{memory_id}")
async def delete_memory(
    memory_id: str,
    token: AgentToken = Depends(require_agent_token),
) -> Dict[str, Any]:
    store = VectorStore(user_memory_store(token.user_id))
    if not store.delete(memory_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "memory_not_found", "message": "记忆不存在"},
        )
    return {"ok": True, "id": memory_id}


# ---------------- 额度与自填 Key ----------------
def _wallet_payload(state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "enabled": bool(get_settings().wallet_enabled),
        "balance": state["balance"],
        "granted_tokens": state["granted_tokens"],
        "used_tokens": state["used_tokens"],
        "claimed_today": state["claimed_today"],
        "daily_amount": state["daily_amount"],
        "max_balance": state["max_balance"],
        "register_grant": state["register_grant"],
    }


@router.get("/wallet")
async def get_wallet(token: AgentToken = Depends(require_agent_token)) -> Dict[str, Any]:
    state = await wallet.state(token.user_id)
    key = await wallet.key_status(token.user_id)
    return {"ok": True, "wallet": _wallet_payload(state), "key": key}


@router.post("/wallet/claim")
async def claim_wallet(token: AgentToken = Depends(require_agent_token)) -> Dict[str, Any]:
    result = await wallet.claim_daily(token.user_id)
    message = {
        "ok": "领取成功",
        "already": "今天已经领过了，明天再来",
        "cap": "余额已达上限，先用掉一些再来领",
    }.get(str(result.get("reason")), "领取成功")
    return {"ok": True, "result": result, "message": message}


@router.put("/key")
async def put_user_key(
    payload: Dict[str, Any],
    token: AgentToken = Depends(require_agent_token),
) -> Dict[str, Any]:
    try:
        key = await wallet.set_user_key(token.user_id, str((payload or {}).get("api_key") or ""))
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_api_key", "message": "Key 格式不对，应以 sk- 开头"},
        )
    return {"ok": True, "key": key, "message": "已保存，之后对话使用你自己的 Key，不扣平台额度"}


@router.delete("/key")
async def delete_user_key(token: AgentToken = Depends(require_agent_token)) -> Dict[str, Any]:
    key = await wallet.clear_user_key(token.user_id)
    return {"ok": True, "key": key, "message": "已移除，恢复使用平台额度"}
