"""内部接口：主站注册/注销时同步 Agent 用户目录；聊天中转调用 Agent 生成。

仅接受本机请求 + X-Internal-Token，令牌为空时直接关闭该接口。
注册只创建目录与 pending 身份，不自动发放可用令牌；令牌由管理员脚本 `bind` 发放。
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.provision import agent_user_id, deprovision_user, provision_user
from app.agent.service import AgentService, hash_agent_token
from app.core import wallet
from app.core.config import get_settings
from app.core.security import enforce_rate_limit
from app.database.connection import SessionLocal, get_session
from app.database.models import AgentToken

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/internal", tags=["internal"])
settings = get_settings()

# 主站 uid 为纯数字 4–7 位；拒绝任意构造的 external_id（如 99990001 这类越界值）
EXTERNAL_ID_RE = re.compile(r"^\d{4,7}$")


def _require_internal(request: Request, token_header: Optional[str]) -> None:
    host = (request.client.host if request.client else "") or ""
    if host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")
    expected = settings.agent_internal_token
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="internal disabled")
    if not token_header or not secrets.compare_digest(token_header, expected):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")


@router.post("/agent-users")
async def sync_agent_user(
    request: Request,
    payload: Dict[str, Any],
    x_internal_token: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    _require_internal(request, x_internal_token)

    action = str(payload.get("action") or "").strip()
    external_id = str(payload.get("external_id") or "").strip()
    if action not in {"create", "delete"}:
        raise HTTPException(status_code=422, detail="unsupported action")
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")

    user_id = agent_user_id(external_id)
    result = await session.execute(select(AgentToken).where(AgentToken.external_id == external_id))
    row = result.scalar_one_or_none()

    if action == "create":
        if row is None:
            row = AgentToken(
                user_id=user_id,
                label=f"site:{external_id}",
                token_hash=hash_agent_token(secrets.token_urlsafe(32)),
                token_hint="",
                status="pending",
                external_id=external_id,
            )
            session.add(row)
            await session.commit()
        created = provision_user(user_id)
        # 开户即发放注册赠送：钱包按 user_id 幂等创建，重复同步不会重复发
        wallet_state = await wallet.state(user_id)
        logger.info("agent user synced: external=%s user=%s status=%s", external_id, user_id, row.status)
        return {
            "ok": True,
            "user_id": user_id,
            "status": row.status,
            "dir": created["dir"],
            "files": created["files"],
            "balance": wallet_state["balance"],
        }

    if row is not None and row.status != "revoked":
        row.status = "revoked"
        await session.commit()
    removed = deprovision_user(user_id)
    logger.info("agent user removed: external=%s user=%s", external_id, user_id)
    return {"ok": True, "user_id": user_id, "removed": removed["removed"]}


def _sse(item: Dict[str, Any]) -> str:
    return "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"


@router.get("/agent-wallet")
async def internal_wallet(
    request: Request,
    external_id: str = "",
    x_internal_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """主站个人中心读取额度：只按 external_id 查，不暴露 Agent 令牌。"""
    _require_internal(request, x_internal_token)
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")
    user_id = agent_user_id(external_id)
    state = await wallet.state(user_id)
    key = await wallet.key_status(user_id)
    return {"ok": True, "wallet": state, "key": key}


@router.post("/agent-wallet/claim")
async def internal_wallet_claim(
    request: Request,
    payload: Dict[str, Any],
    x_internal_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    _require_internal(request, x_internal_token)
    external_id = str(payload.get("external_id") or "").strip()
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")
    result = await wallet.claim_daily(agent_user_id(external_id))
    return {"ok": True, "result": result}


@router.put("/agent-key")
async def internal_set_key(
    request: Request,
    payload: Dict[str, Any],
    x_internal_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    _require_internal(request, x_internal_token)
    external_id = str(payload.get("external_id") or "").strip()
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")
    try:
        key = await wallet.set_user_key(agent_user_id(external_id), str(payload.get("api_key") or ""))
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid_api_key")
    return {"ok": True, "key": key}


@router.delete("/agent-key")
async def internal_clear_key(
    request: Request,
    external_id: str = "",
    x_internal_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    _require_internal(request, x_internal_token)
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")
    key = await wallet.clear_user_key(agent_user_id(external_id))
    return {"ok": True, "key": key}


@router.get("/admin-token-usage")
async def internal_admin_token_usage(
    request: Request,
    q: str = "",
    limit: int = 200,
    x_internal_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """后台查看各用户 token 用量：余额、累计消耗、今日用量、对话次数。"""
    _require_internal(request, x_internal_token)
    limit = max(1, min(500, int(limit or 200)))
    keyword = (q or "").strip()

    async with SessionLocal() as session:
        summary_row = (
            await session.execute(
                text(
                    "SELECT COUNT(*), COALESCE(SUM(balance),0), COALESCE(SUM(granted_tokens),0), "
                    "COALESCE(SUM(used_tokens),0) FROM agent_wallets"
                )
            )
        ).first()
        today_row = (
            await session.execute(
                text(
                    "SELECT COALESCE(SUM(CAST(json_extract(meta_json,'$.usage.total_tokens') AS INTEGER)),0), "
                    "COUNT(*) FROM agent_runs WHERE date(created_at) = date('now')"
                )
            )
        ).first()
        rows = (
            await session.execute(
                text(
                    "SELECT w.user_id AS user_id, t.external_id AS external_id, "
                    "w.balance AS balance, w.granted_tokens AS granted, w.used_tokens AS used, "
                    "(SELECT COUNT(*) FROM agent_runs r WHERE r.user_id = w.user_id) AS runs, "
                    "(SELECT MAX(r.created_at) FROM agent_runs r WHERE r.user_id = w.user_id) AS last_run_at, "
                    "(SELECT COALESCE(SUM(CAST(json_extract(r.meta_json,'$.usage.total_tokens') AS INTEGER)),0) "
                    " FROM agent_runs r WHERE r.user_id = w.user_id AND date(r.created_at) = date('now')) AS today_tokens "
                    "FROM agent_wallets w LEFT JOIN agent_tokens t ON t.user_id = w.user_id "
                    "WHERE (:kw = '' OR t.external_id LIKE :like OR w.user_id LIKE :like) "
                    "ORDER BY w.used_tokens DESC, w.updated_at DESC LIMIT :lim"
                ),
                {"kw": keyword, "like": f"%{keyword}%", "lim": limit},
            )
        ).mappings().all()

    return {
        "ok": True,
        "summary": {
            "users": int(summary_row[0] or 0),
            "balance": int(summary_row[1] or 0),
            "granted": int(summary_row[2] or 0),
            "used": int(summary_row[3] or 0),
            "today_tokens": int(today_row[0] or 0),
            "today_runs": int(today_row[1] or 0),
        },
        "rows": [
            {
                "user_id": row["user_id"],
                "external_id": row["external_id"] or "",
                "balance": int(row["balance"] or 0),
                "granted": int(row["granted"] or 0),
                "used": int(row["used"] or 0),
                "runs": int(row["runs"] or 0),
                "today_tokens": int(row["today_tokens"] or 0),
                "last_run_at": str(row["last_run_at"])[:19] if row["last_run_at"] else "",
            }
            for row in rows
        ],
    }


def _daily_series(rows, days: int) -> list:
    """把稀疏的按天统计补齐成连续 days 天，前端画图不会断档。"""
    buckets = {str(row["day"]): row for row in rows}
    today = datetime.now(timezone.utc).date()
    series = []
    for offset in range(days - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        row = buckets.get(day)
        series.append(
            {
                "day": day,
                "runs": int(row["runs"] or 0) if row else 0,
                "tokens": int(row["tokens"] or 0) if row else 0,
            }
        )
    return series


@router.get("/admin-user-usage")
async def internal_admin_user_usage(
    request: Request,
    user_id: str = "",
    days: int = 30,
    x_internal_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """单个用户的使用看板：余额、每日用量趋势、最近调用与额度流水。"""
    _require_internal(request, x_internal_token)
    if not re.match(r"^agu_[A-Za-z0-9_]{1,64}$", user_id or ""):
        raise HTTPException(status_code=422, detail="invalid user_id")
    days = max(7, min(90, int(days or 30)))
    offset = f"-{days - 1} days"

    async with SessionLocal() as session:
        wallet_row = (
            await session.execute(
                text(
                    "SELECT balance, granted_tokens, used_tokens FROM agent_wallets WHERE user_id = :uid"
                ),
                {"uid": user_id},
            )
        ).first()
        if wallet_row is None:
            raise HTTPException(status_code=404, detail="wallet_not_found")
        claim_row = (
            await session.execute(
                text(
                    "SELECT amount FROM agent_daily_claims WHERE user_id = :uid AND day = :day"
                ),
                {"uid": user_id, "day": wallet.today()},
            )
        ).first()
        daily = (
            await session.execute(
                text(
                    "SELECT date(created_at) AS day, COUNT(*) AS runs, "
                    "COALESCE(SUM(CAST(json_extract(meta_json,'$.usage.total_tokens') AS INTEGER)),0) AS tokens "
                    "FROM agent_runs WHERE user_id = :uid AND date(created_at) >= date('now', :off) "
                    "GROUP BY day ORDER BY day"
                ),
                {"uid": user_id, "off": offset},
            )
        ).mappings().all()
        recent_runs = (
            await session.execute(
                text(
                    "SELECT created_at, status, latency_ms, "
                    "COALESCE(CAST(json_extract(meta_json,'$.usage.total_tokens') AS INTEGER),0) AS tokens, "
                    "COALESCE(json_array_length(meta_json,'$.tools'),0) AS tools, "
                    "COALESCE(json_extract(meta_json,'$.source'),'platform') AS source "
                    "FROM agent_runs WHERE user_id = :uid ORDER BY created_at DESC LIMIT 20"
                ),
                {"uid": user_id},
            )
        ).mappings().all()
        ledger = (
            await session.execute(
                text(
                    "SELECT created_at, reason, delta, balance_after FROM agent_wallet_ledger "
                    "WHERE user_id = :uid ORDER BY created_at DESC LIMIT 20"
                ),
                {"uid": user_id},
            )
        ).mappings().all()

    key = await wallet.key_status(user_id)
    return {
        "ok": True,
        "user_id": user_id,
        "wallet": {
            "balance": int(wallet_row[0] or 0),
            "granted": int(wallet_row[1] or 0),
            "used": int(wallet_row[2] or 0),
            "claimed_today": int(claim_row[0] or 0) if claim_row else 0,
            "daily_amount": int(get_settings().wallet_daily_claim),
        },
        "key": {"configured": bool(key.get("configured")), "hint": key.get("hint") or ""},
        "daily": _daily_series(daily, days),
        "recent_runs": [
            {
                "created_at": str(row["created_at"])[:19],
                "status": row["status"],
                "latency_ms": int(row["latency_ms"] or 0),
                "tokens": int(row["tokens"] or 0),
                "tools": int(row["tools"] or 0),
                "source": row["source"] or "platform",
            }
            for row in recent_runs
        ],
        "ledger": [
            {
                "created_at": str(row["created_at"])[:19],
                "reason": row["reason"],
                "delta": int(row["delta"] or 0),
                "balance_after": int(row["balance_after"] or 0),
            }
            for row in ledger
        ],
    }


@router.post("/agent/run")
async def internal_agent_run(
    request: Request,
    payload: Dict[str, Any],
    x_internal_token: Optional[str] = Header(default=None),
) -> StreamingResponse:
    """供本机聊天中转调用：按外部用户 ID 走 Agent 生成，事件以 SSE 下发。

    生成只经过 Agent（三条固定命令 + 用户记忆 + 总人格 + 总原作），
    调用方不接触模型密钥，也无法直接读写用户目录。
    """
    _require_internal(request, x_internal_token)
    if not settings.agent_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="agent disabled"
        )

    external_id = str(payload.get("external_id") or "").strip()
    message = str(payload.get("message") or "").strip()
    if not EXTERNAL_ID_RE.match(external_id):
        raise HTTPException(status_code=422, detail="invalid external_id")
    if not message:
        raise HTTPException(status_code=422, detail="empty message")
    if len(message) > settings.agent_max_message_chars:
        raise HTTPException(status_code=413, detail="message too long")

    enforce_rate_limit(f"agent-internal:{external_id}", settings.agent_rate_limit_per_min)
    user_id = agent_user_id(external_id)

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for item in AgentService().run(user_id=user_id, message=message):
                yield _sse(item)
        except Exception:  # pragma: no cover - 兜底，不向调用方泄漏堆栈
            logger.exception("internal agent run failed external=%s", external_id)
            yield _sse({"type": "error", "code": "internal_error", "message": "服务内部错误"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
