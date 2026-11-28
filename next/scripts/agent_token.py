"""创建 / 吊销 Agent 访问令牌。

用法：
    PYTHONPATH=. ./venv/bin/python scripts/agent_token.py create "alice"
    PYTHONPATH=. ./venv/bin/python scripts/agent_token.py bind <主站uid> "alice"
    PYTHONPATH=. ./venv/bin/python scripts/agent_token.py list
    PYTHONPATH=. ./venv/bin/python scripts/agent_token.py revoke <user_id>

令牌只在创建时打印一次，服务端仅保存 SHA-256 摘要。
"""
from __future__ import annotations

import asyncio
import secrets
import sys
import uuid

from sqlalchemy import select

from app.agent.provision import agent_user_id, deprovision_user, provision_user
from app.agent.service import hash_agent_token, new_agent_token
from app.database.connection import SessionLocal, init_db
from app.database.models import AgentToken


async def create(label: str) -> None:
    await init_db()
    token = new_agent_token()
    user_id = "agu_" + uuid.uuid4().hex[:20]
    async with SessionLocal() as session:
        row = AgentToken(
            user_id=user_id,
            label=label or "default",
            token_hash=hash_agent_token(token),
            token_hint=token[-6:],
        )
        session.add(row)
        await session.commit()
    created = provision_user(user_id)
    print("user_id=" + user_id)
    print("label=" + (label or "default"))
    print("token=" + token)
    print("dir=" + str(created["dir"]))
    print("files=" + ",".join(str(p) for p in created["files"]))
    print("（令牌只显示这一次，请立即保存）")


async def bind(external_id: str, label: str) -> None:
    """为主站用户激活/发放 Agent 令牌（注册时已创建 pending 身份）。"""
    await init_db()
    uid = agent_user_id(external_id)
    token = new_agent_token()
    async with SessionLocal() as session:
        result = await session.execute(
            select(AgentToken).where(AgentToken.external_id == external_id)
        )
        row = result.scalar_one_or_none()
        if row is None:
            row = AgentToken(
                user_id=uid,
                label=label or f"site:{external_id}",
                token_hash=hash_agent_token(token),
                token_hint=token[-6:],
                status="active",
                external_id=external_id,
            )
            session.add(row)
        else:
            row.user_id = uid
            row.token_hash = hash_agent_token(token)
            row.token_hint = token[-6:]
            row.label = label or row.label
            row.status = "active"
        await session.commit()
    created = provision_user(uid)
    print("external_id=" + external_id)
    print("user_id=" + uid)
    print("token=" + token)
    print("dir=" + str(created["dir"]))
    print("files=" + ",".join(str(p) for p in created["files"]))
    print("（令牌只显示这一次，请立即保存）")


async def list_tokens() -> None:
    await init_db()
    async with SessionLocal() as session:
        result = await session.execute(select(AgentToken).order_by(AgentToken.created_at))
        for row in result.scalars().all():
            print(f"{row.user_id}\t{row.label}\t{row.status}\t{row.token_hint}")


async def revoke(user_id: str) -> None:
    await init_db()
    async with SessionLocal() as session:
        result = await session.execute(select(AgentToken).where(AgentToken.user_id == user_id))
        row = result.scalar_one_or_none()
        if not row:
            print("not found")
            return
        row.status = "revoked"
        await session.commit()
    removed = deprovision_user(user_id)
    print("revoked " + user_id)
    for path in removed["removed"]:
        print("removed " + path)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    action = sys.argv[1]
    if action == "create":
        asyncio.run(create(sys.argv[2] if len(sys.argv) > 2 else "default"))
    elif action == "bind" and len(sys.argv) > 2:
        asyncio.run(bind(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ""))
    elif action == "list":
        asyncio.run(list_tokens())
    elif action == "revoke" and len(sys.argv) > 2:
        asyncio.run(revoke(sys.argv[2]))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
