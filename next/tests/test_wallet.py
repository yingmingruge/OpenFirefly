"""额度与 Key 的离线测试：不调模型、不联网，在临时数据库上跑。

    PYTHONPATH=. ./venv/bin/python tests/test_wallet.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

TMP = Path(tempfile.mkdtemp(prefix="wallet-test-"))
os.environ["DATABASE_PATH"] = str(TMP / "wallet.db")
os.environ["WALLET_KEY_SECRET"] = "unit-test-secret"

from app.core import keyvault, wallet  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.database.connection import SessionLocal, init_db  # noqa: E402

get_settings.cache_clear()

failures = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f" | {detail}" if detail else ""))
    if not ok:
        failures.append(name)


async def main() -> int:
    await init_db()

    # 1. 缓存命中折算：命中输入按 0.1 计
    billed = wallet.billed_tokens({"prompt_tokens": 10000, "completion_tokens": 500, "cache_hit_tokens": 8000})
    check("缓存命中的计费折算", billed == 3300, str(billed))

    # 2. 加密存储
    cipher = keyvault.encrypt("sk-test-1234567890abcdef")
    check("密文可解回", keyvault.decrypt(cipher) == "sk-test-1234567890abcdef")
    check("明文不落密文", "sk-test" not in cipher)
    tampered = cipher[:-4] + ("AAAA" if not cipher.endswith("AAAA") else "BBBB")
    try:
        keyvault.decrypt(tampered)
        check("密文被改动则拒绝", False)
    except Exception:
        check("密文被改动则拒绝", True)

    user_id = "agu_wallet_test"
    state = await wallet.state(user_id)
    check("注册赠送到账", state["balance"] == 200000, str(state["balance"]))
    again = await wallet.state(user_id)
    check("重复读取不重复赠送", again["balance"] == 200000, str(again["balance"]))

    copied = await wallet.claim_daily(user_id)
    check("首次领取成功", copied["claimed"] is True and copied["balance"] == 250000, str(copied["balance"]))
    dup = await wallet.claim_daily(user_id)
    check("同日重复领取被拒", dup["claimed"] is False and dup["reason"] == "already", dup["reason"])
    check("重复领取余额不变", (await wallet.state(user_id))["balance"] == 250000)

    charged = await wallet.charge(user_id, {"prompt_tokens": 90000, "completion_tokens": 10000, "cache_hit_tokens": 0}, source="platform")
    check("按用量扣减", charged["charged"] == 100000 and charged["balance"] == 150000, str(charged))
    after = await wallet.state(user_id)
    check("已用 token 记账", after["used_tokens"] == 100000, str(after["used_tokens"]))

    key_meta = await wallet.set_user_key(user_id, "sk-user-abcdefghijklmnop")
    check("保存自填 Key", key_meta["configured"] is True and key_meta["hint"].endswith("mnop"), key_meta["hint"])
    raw = await wallet.get_user_key(user_id)
    check("可取回明文供调用", raw == "sk-user-abcdefghijklmnop")
    byo = await wallet.charge(user_id, {"prompt_tokens": 5000, "completion_tokens": 1000}, source="user")
    check("自填 Key 不扣额度", byo["charged"] == 0 and byo["balance"] == 150000, str(byo))
    cleared = await wallet.clear_user_key(user_id)
    check("移除自填 Key", cleared["configured"] is False)

    # 3. 余额上限：接近上限时只补差额
    capped_id = "agu_wallet_cap"
    await wallet.state(capped_id)
    for _ in range(12):
        # 模拟多天领取：直接写库绕过日期限制
        async with SessionLocal() as session:
            from app.database.models import AgentDailyClaim

            day = f"2000-01-{_:02d}"
            session.add(AgentDailyClaim(user_id=capped_id, day=day, amount=0))
            wallet_row = await wallet._ensure(session, capped_id)
            wallet_row.balance = min(get_settings().wallet_max_balance, wallet_row.balance + 50000)
            await session.commit()
    last = await wallet.claim_daily(capped_id)
    check("余额上限生效", last["balance"] <= get_settings().wallet_max_balance, str(last["balance"]))
    check("达到上限返回 cap 或已领", last["reason"] in {"cap", "already", "ok"}, last["reason"])

    # 4. 密钥被轮换 / 密文损坏：返回 broken 并禁用，避免静默回落平台 Key
    from app.database.models import AgentUserKey

    kid = "agu_wallet_broken"
    await wallet.set_user_key(kid, "sk-broken-abcdefghijklmnop")
    async with SessionLocal() as session:
        row = await session.get(AgentUserKey, kid)
        row.key_cipher = row.key_cipher[:-4] + "AAAA"
        await session.commit()
    state2, key2 = await wallet.resolve_user_key(kid)
    check("损坏 Key 返回 broken", state2 == "broken" and key2 is None, state2)
    async with SessionLocal() as session:
        row2 = await session.get(AgentUserKey, kid)
        check("损坏 Key 被禁用", int(row2.enabled) == 0)

    return 1 if failures else 0


if __name__ == "__main__":
    try:
        code = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("RESULT", "FAIL" if code else "OK", f"({len(failures)} 项失败)" if failures else "")
    sys.exit(code)
