"""重启恢复测试：阶段一写入数据，重启服务后阶段二校验并继续对话。

用法：
    ./venv/bin/python tests/test_restart.py prepare
    systemctl restart openfirefly-next
    ./venv/bin/python tests/test_restart.py verify
"""
from __future__ import annotations

import json
import os
import sys

import httpx

BASE = os.environ.get("TEST_BASE_URL", "https://api.openfirefly.com.cn").rstrip("/")
STATE_FILE = "/tmp/openfirefly_next_restart_state.json"
TIMEOUT = httpx.Timeout(120.0, connect=10.0)


def prepare() -> int:
    with httpx.Client(base_url=BASE, timeout=TIMEOUT) as client:
        identity = client.post("/api/auth/anonymous").json()
        token = identity["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        conv = client.post("/api/sessions", json={"title": "重启恢复"}, headers=headers).json()
        r = client.post(
            "/api/chat",
            json={"conversation_id": conv["id"], "message": "记住这个词：蓝闪蝶。", "max_tokens": 120},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        detail = client.get(f"/api/sessions/{conv['id']}", headers=headers).json()
        state = {
            "token": token,
            "conversation_id": conv["id"],
            "messages": len(detail["messages"]),
            "reply_head": r.json()["reply"][:40],
        }
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    print(f"PREPARED messages={state['messages']} conv={state['conversation_id']}")
    return 0


def verify() -> int:
    with open(STATE_FILE, encoding="utf-8") as fh:
        state = json.load(fh)
    headers = {"Authorization": f"Bearer {state['token']}"}
    with httpx.Client(base_url=BASE, timeout=TIMEOUT) as client:
        health = client.get("/api/health")
        print(f"health={health.status_code} db={health.json()['checks']['database']}")
        detail = client.get(f"/api/sessions/{state['conversation_id']}", headers=headers)
        ok_detail = detail.status_code == 200
        count = len(detail.json()["messages"]) if ok_detail else -1
        print(f"session_status={detail.status_code} messages={count} expected={state['messages']}")
        chat = client.post(
            "/api/chat",
            json={
                "conversation_id": state["conversation_id"],
                "message": "我刚才让你记住的词是什么？",
                "max_tokens": 120,
            },
            headers=headers,
        )
        reply = chat.json().get("reply", "") if chat.status_code == 200 else ""
        print(f"chat_status={chat.status_code} reply={reply[:80]}")
        ok_reply = "蓝闪蝶" in reply
        print(f"RESULT={'PASS' if ok_detail and count == state['messages'] and ok_reply else 'FAIL'}")
        return 0 if ok_detail and count == state["messages"] and ok_reply else 1


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "prepare"
    sys.exit(prepare() if action == "prepare" else verify())
