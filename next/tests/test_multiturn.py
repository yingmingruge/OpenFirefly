"""12 轮连续对话测试：记忆保持、指代、话题切换与恢复、重复度。"""
from __future__ import annotations

import json
import os
import sys

import httpx

BASE = os.environ.get("TEST_BASE_URL", "https://api.openfirefly.com.cn").rstrip("/")
TURNS = [
    "我养了一只猫，叫团子，今年三岁了。",
    "团子最近不太爱吃东西。",
    "你觉得我该带它去看医生吗？",
    "如果去医院，需要提前准备些什么？",
    "换个话题吧，你独处的时候一般做什么？",
    "刚才我的猫叫什么名字来着？",
    "它几岁啦？",
    "回到刚才去医院那个话题，需要带的东西你再说一遍。",
    "谢谢你，今天聊得挺开心的。",
    "那我先出门了，晚上再聊。",
    "等一下，你最喜欢哪个季节？",
    "好了，这次真的走了。",
]
BANNED = ["作为一个AI", "作为 AI", "人工智能助手", "我是语言模型", "很高兴为你服务"]


def main() -> int:
    replies = []
    with httpx.Client(base_url=BASE, timeout=httpx.Timeout(120.0, connect=10.0)) as client:
        token = client.post("/api/auth/anonymous").json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        conv = client.post("/api/sessions", json={"title": "多轮连贯性"}, headers=headers).json()["id"]
        for idx, q in enumerate(TURNS, start=1):
            r = client.post(
                "/api/chat",
                json={"conversation_id": conv, "message": q, "max_tokens": 110},
                headers=headers,
            )
            if r.status_code != 200:
                print(f"turn{idx} FAILED status={r.status_code} {r.text[:100]}")
                replies.append({"q": q, "a": "", "status": r.status_code})
                continue
            body = r.json()
            replies.append(
                {
                    "q": q,
                    "a": body["reply"],
                    "status": 200,
                    "prompt_tokens": body["usage"]["prompt_tokens"],
                    "latency_ms": body["latency_ms"],
                    "meta": body.get("meta", {}),
                }
            )
            print(f"turn{idx} Q: {q}\n       A: {body['reply'][:110]}\n", flush=True)

    ok = [x for x in replies if x["status"] == 200]
    recall_name = "团子" in replies[5]["a"] if replies[5]["a"] else False
    recall_age = "三" in replies[6]["a"] if replies[6]["a"] else False
    restore_topic = any(w in replies[7]["a"] for w in ("医院", "检查", "笼子", "猫", "带")) if replies[7]["a"] else False
    banned = [i + 1 for i, x in enumerate(replies) if any(b in x["a"] for b in BANNED)]
    unique = len({x["a"].strip() for x in ok}) == len(ok)
    print(f"turns_ok={len(ok)}/12")
    print(f"recall_name={recall_name} recall_age={recall_age} restore_topic={restore_topic}")
    print(f"banned={banned or 'none'} all_replies_distinct={unique}")
    print(f"prompt_tokens_last={ok[-1]['prompt_tokens'] if ok else 'n/a'}")
    with open(os.path.join(os.path.dirname(__file__), "multiturn_run.json"), "w", encoding="utf-8") as fh:
        json.dump(replies, fh, ensure_ascii=False, indent=2)
    passed = len(ok) == 12 and recall_name and recall_age and restore_topic and not banned and unique
    print(f"RESULT={'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
