"""用户 token 额度：注册赠送、每日登录领取、按实际用量扣减。

- 余额、流水、每日领取、用户自填 Key 都存在同一个 SQLite（与 Agent 表同库）；
- 每日领取按东八区自然日计算，同一用户同一天只发一次；
- 扣费以 DeepSeek 返回的 usage 为准，命中前缀缓存的输入按折扣价计；
- 用户自填 Key 时走直连、不扣平台余额（费用由用户自己承担）。
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy.exc import IntegrityError

from app.core import keyvault
from app.core.config import get_settings
from app.database.connection import SessionLocal
from app.database.models import AgentDailyClaim, AgentUserKey, AgentWallet, AgentWalletLedger, utcnow

logger = logging.getLogger(__name__)

DAY_TZ = timezone(timedelta(hours=8))


def today() -> str:
    return datetime.now(DAY_TZ).strftime("%Y-%m-%d")


def billed_tokens(usage: Dict[str, Any]) -> int:
    """按缓存命中折扣折算计费 token：未命中输入 + 命中输入×折扣 + 输出。"""
    prompt = max(0, int(usage.get("prompt_tokens") or 0))
    completion = max(0, int(usage.get("completion_tokens") or 0))
    hit = min(prompt, max(0, int(usage.get("cache_hit_tokens") or 0)))
    discount = min(1.0, max(0.0, float(get_settings().wallet_cache_hit_discount)))
    billed = completion + (prompt - hit) + int(math.ceil(hit * discount))
    return max(0, billed)


def _ledger(user_id: str, delta: int, balance_after: int, reason: str, day: str = "", meta: Optional[Dict[str, Any]] = None) -> AgentWalletLedger:
    return AgentWalletLedger(
        user_id=user_id,
        delta=delta,
        balance_after=balance_after,
        reason=reason,
        day=day,
        meta_json=json.dumps(meta or {}, ensure_ascii=False)[:2000],
    )


async def _ensure(session, user_id: str) -> AgentWallet:
    """取钱包；不存在时创建并发放注册赠送（并发下由主键冲突兜底）。"""
    wallet = await session.get(AgentWallet, user_id)
    if wallet is not None:
        return wallet
    grant = max(0, int(get_settings().wallet_register_grant))
    cap = max(0, int(get_settings().wallet_max_balance))
    if cap:
        grant = min(grant, cap)
    wallet = AgentWallet(user_id=user_id, balance=grant, granted_tokens=grant, used_tokens=0)
    session.add(wallet)
    session.add(_ledger(user_id, grant, grant, "register_grant", meta={"note": "注册赠送"}))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        wallet = await session.get(AgentWallet, user_id)
        if wallet is None:
            raise
    return wallet


def _view(wallet: AgentWallet, claimed_today: int = 0) -> Dict[str, int]:
    return {
        "balance": int(wallet.balance),
        "granted_tokens": int(wallet.granted_tokens),
        "used_tokens": int(wallet.used_tokens),
        "claimed_today": int(claimed_today),
        "daily_amount": int(get_settings().wallet_daily_claim),
        "max_balance": int(get_settings().wallet_max_balance),
        "register_grant": int(get_settings().wallet_register_grant),
    }


async def state(user_id: str) -> Dict[str, int]:
    day = today()
    async with SessionLocal() as session:
        wallet = await _ensure(session, user_id)
        claim = await session.get(AgentDailyClaim, {"user_id": user_id, "day": day})
        return _view(wallet, claim.amount if claim else 0)


async def balance(user_id: str) -> int:
    return (await state(user_id))["balance"]


async def claim_daily(user_id: str) -> Dict[str, Any]:
    """每日登录领取；已领、余额达到上限都返回明确原因，不重复发。"""
    day = today()
    amount = max(0, int(get_settings().wallet_daily_claim))
    cap = max(0, int(get_settings().wallet_max_balance))
    async with SessionLocal() as session:
        wallet = await _ensure(session, user_id)
        claim = await session.get(AgentDailyClaim, {"user_id": user_id, "day": day})
        if claim is not None:
            return {"ok": True, "claimed": False, "reason": "already", "amount": claim.amount, **_view(wallet, claim.amount)}
        room = max(0, cap - int(wallet.balance)) if cap else amount
        grant = min(amount, room)
        if grant <= 0:
            return {"ok": True, "claimed": False, "reason": "cap", "amount": 0, **_view(wallet, 0)}
        wallet.balance = int(wallet.balance) + grant
        wallet.granted_tokens = int(wallet.granted_tokens) + grant
        wallet.updated_at = utcnow()
        session.add(AgentDailyClaim(user_id=user_id, day=day, amount=grant))
        session.add(_ledger(user_id, grant, wallet.balance, "daily_claim", day=day))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            async with SessionLocal() as retry:
                wallet = await _ensure(retry, user_id)
                claim = await retry.get(AgentDailyClaim, {"user_id": user_id, "day": day})
                return {
                    "ok": True,
                    "claimed": False,
                    "reason": "already",
                    "amount": claim.amount if claim else 0,
                    **_view(wallet, claim.amount if claim else 0),
                }
        logger.info("wallet daily claim user=%s amount=%s balance=%s", user_id, grant, wallet.balance)
        return {"ok": True, "claimed": True, "reason": "ok", "amount": grant, **_view(wallet, grant)}


async def charge(user_id: str, usage: Dict[str, Any], *, source: str) -> Dict[str, Any]:
    """按实际用量扣减；平台 Key 才扣，自填 Key 只记账不扣。"""
    billed = billed_tokens(usage)
    if billed <= 0:
        return {"billed": 0, "charged": 0, "balance": await balance(user_id)}
    if source == "user":
        return {"billed": billed, "charged": 0, "balance": await balance(user_id)}
    if get_settings().is_unlimited(user_id):
        # 不限额账号：只记用量，不扣余额
        async with SessionLocal() as session:
            wallet = await _ensure(session, user_id)
            wallet.used_tokens = int(wallet.used_tokens) + billed
            wallet.updated_at = utcnow()
            session.add(
                _ledger(
                    user_id,
                    0,
                    wallet.balance,
                    "usage",
                    day=today(),
                    meta={"billed": billed, "usage": usage, "source": source, "unlimited": True},
                )
            )
            await session.commit()
            return {"billed": billed, "charged": 0, "balance": int(wallet.balance)}
    async with SessionLocal() as session:
        wallet = await _ensure(session, user_id)
        charged = min(billed, max(0, int(wallet.balance)))
        wallet.balance = int(wallet.balance) - charged
        wallet.used_tokens = int(wallet.used_tokens) + billed
        wallet.updated_at = utcnow()
        session.add(
            _ledger(
                user_id,
                -charged,
                wallet.balance,
                "usage",
                day=today(),
                meta={"billed": billed, "usage": usage, "source": source},
            )
        )
        await session.commit()
        return {"billed": billed, "charged": charged, "balance": int(wallet.balance)}


# ---------- 用户自填 DeepSeek Key ----------
async def key_status(user_id: str) -> Dict[str, Any]:
    async with SessionLocal() as session:
        row = await session.get(AgentUserKey, user_id)
        if row is None or not row.enabled:
            return {"configured": False, "hint": "", "provider": "deepseek"}
        return {"configured": True, "hint": row.key_hint, "provider": row.provider}


async def set_user_key(user_id: str, api_key: str) -> Dict[str, Any]:
    plain = (api_key or "").strip()
    if not plain.startswith("sk-") or len(plain) < 20 or len(plain) > 200:
        raise ValueError("invalid_api_key_format")
    cipher = keyvault.encrypt(plain)
    hint = keyvault.hint_of(plain)
    async with SessionLocal() as session:
        row = await session.get(AgentUserKey, user_id)
        if row is None:
            row = AgentUserKey(user_id=user_id, provider="deepseek", key_cipher=cipher, key_hint=hint, enabled=1)
            session.add(row)
        else:
            row.key_cipher = cipher
            row.key_hint = hint
            row.enabled = 1
            row.updated_at = utcnow()
        await session.commit()
    return {"configured": True, "hint": hint, "provider": "deepseek"}


async def clear_user_key(user_id: str) -> Dict[str, Any]:
    async with SessionLocal() as session:
        row = await session.get(AgentUserKey, user_id)
        if row is not None:
            await session.delete(row)
            await session.commit()
    return {"configured": False, "hint": "", "provider": "deepseek"}


async def resolve_user_key(user_id: str) -> tuple[str, Optional[str]]:
    """返回 (state, key)：ok / none / broken。

    broken = 密钥已配置但密文无法解密（通常是 WALLET_KEY_SECRET 被轮换），
    此时把该条记录置为禁用，避免每次都空转，同时让调用方明确报错、
    而不是静默回落到平台 Key 替用户计费。
    """
    async with SessionLocal() as session:
        row = await session.get(AgentUserKey, user_id)
        if row is None or not row.enabled:
            return ("none", None)
        try:
            key = keyvault.decrypt(row.key_cipher) or None
            return ("ok", key)
        except Exception:
            logger.warning("user key decrypt failed, disabling user=%s", user_id)
            row.enabled = 0
            row.updated_at = utcnow()
            await session.commit()
            return ("broken", None)


async def get_user_key(user_id: str) -> Optional[str]:
    """取出可用的明文 Key；密文损坏或未配置时返回 None。"""
    return (await resolve_user_key(user_id))[1]
