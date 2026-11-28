"""回归测试：即使客户端请求极小的 max_tokens，也不能出现空回复（思考型模型下限保护）。"""
from __future__ import annotations

import os
import sys

import httpx

BASE = os.environ.get("TEST_BASE_URL", "https://api.openfirefly.com.cn").rstrip("/")


def main() -> int:
    with httpx.Client(base_url=BASE, timeout=httpx.Timeout(120.0, connect=10.0)) as client:
        token = client.post("/api/auth/anonymous").json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        conv = client.post("/api/sessions", json={"title": "下限回归"}, headers=headers).json()["id"]
        r = client.post(
            "/api/chat",
            json={"conversation_id": conv, "message": "说一句你现在的心情。", "max_tokens": 10},
            headers=headers,
        )
        print(f"status={r.status_code}")
        if r.status_code != 200:
            print(r.text[:200])
            print("RESULT=FAIL")
            return 1
        body = r.json()
        print(f"reply={body['reply'][:80]}")
        print(f"completion_tokens={body['usage']['completion_tokens']}")
        ok = bool(body["reply"].strip())
        print(f"RESULT={'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
