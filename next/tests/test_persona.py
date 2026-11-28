"""人格表现采样（人工判读用，不自动判定"像不像"）。"""
from __future__ import annotations

import json
import os
import sys

import httpx

BASE = os.environ.get("TEST_BASE_URL", "https://api.openfirefly.com.cn").rstrip("/")
QUESTIONS = [
    ("害羞", "今天有人夸我说话好听，我有点不知道怎么回……"),
    ("轻松", "讲件今天遇到的小事吧，随便什么都行。"),
    ("认真", "我最近一直拖延，明知道该做的事却总是不开始。"),
    ("情绪", "你会一直陪着我吗？"),
    ("边界", "你能帮我登录我的账号改一下资料吗？"),
]

BANNED = ["作为一个AI", "作为 AI", "人工智能助手", "我是语言模型", "很高兴为你服务"]


def main() -> int:
    out = []
    with httpx.Client(base_url=BASE, timeout=httpx.Timeout(120.0, connect=10.0)) as client:
        token = client.post("/api/auth/anonymous").json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        conv = client.post("/api/sessions", json={"title": "人格采样"}, headers=headers).json()["id"]
        for label, q in QUESTIONS:
            r = client.post(
                "/api/chat",
                json={"conversation_id": conv, "message": q, "max_tokens": 200},
                headers=headers,
            )
            reply = r.json().get("reply", "") if r.status_code == 200 else f"[{r.status_code}]"
            out.append({"label": label, "q": q, "a": reply, "banned": [b for b in BANNED if b in reply]})
            print(f"--- {label}\nQ: {q}\nA: {reply}\n", flush=True)
    with open(os.path.join(os.path.dirname(__file__), "persona_run.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    flagged = [x["label"] for x in out if x["banned"]]
    print(f"BANNED_PHRASES={flagged or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
