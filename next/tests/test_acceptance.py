"""真实接口验收测试（会调用 DeepSeek，产生少量费用）。

运行：
    TEST_BASE_URL=https://api.openfirefly.com.cn ./venv/bin/python tests/test_acceptance.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

import httpx

BASE = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:8787").rstrip("/")
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
RESULTS: List[Dict[str, Any]] = []


def record(name: str, ok: bool, detail: str = "", data: Any = None) -> None:
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "data": data})
    flag = "PASS" if ok else "FAIL"
    print(f"[{flag}] {name}" + (f" :: {detail}" if detail else ""), flush=True)


def new_client() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=TIMEOUT, headers={"Accept": "application/json"})


def anon_token(client: httpx.Client) -> tuple[str, str]:
    with httpx.Client(base_url=BASE, timeout=TIMEOUT) as c:
        r = c.post("/api/auth/anonymous")
    r.raise_for_status()
    body = r.json()
    return body["user_id"], body["access_token"]


def auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def sse_chat(client: httpx.Client, token: str, conversation_id: str, message: str, max_tokens: int = 160):
    events: List[Dict[str, Any]] = []
    with client.stream(
        "POST",
        "/api/chat",
        json={"conversation_id": conversation_id, "message": message, "stream": True, "max_tokens": max_tokens},
        headers={**auth(token), "Accept": "text/event-stream"},
    ) as response:
        if response.status_code != 200:
            return response.status_code, events, ""
        current_event: Optional[str] = None
        text_parts: List[str] = []
        for line in response.iter_lines():
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                payload = line.split(":", 1)[1].strip()
                if not payload:
                    continue
                data = json.loads(payload)
                events.append({"event": current_event, "data": data})
                if current_event == "delta":
                    text_parts.append(data.get("text", ""))
    return 200, events, "".join(text_parts)


def main() -> int:
    print(f"BASE={BASE}", flush=True)
    client = new_client()

    # ---------- 1. 健康检查与信息泄漏 ----------
    health = client.get("/api/health")
    health_text = health.text
    ok = health.status_code == 200 and health.json().get("checks", {}).get("database") == "ok"
    record("health 可用", ok, f"status={health.status_code}")
    record("health 不包含密钥", "sk-" not in health_text and "DEEPSEEK_API_KEY" not in health_text)
    record("health 不暴露绝对路径", "/www/wwwroot" not in health_text and ".db" not in health_text)

    # ---------- 2. 身份与鉴权 ----------
    user_a, token_a = anon_token(client)
    user_b, token_b = anon_token(client)
    record("匿名令牌签发", bool(token_a) and token_a.startswith("ofn_"), f"user={user_a[:12]}…")
    record("多用户令牌互不相同", token_a != token_b)

    r = client.get("/api/sessions")
    record("缺少令牌被拒绝", r.status_code == 401, f"status={r.status_code}")
    r = client.get("/api/sessions", headers=auth("ofn_invalid_token_value_123456"))
    record("伪造令牌被拒绝", r.status_code == 401, f"status={r.status_code}")

    # 来源限制
    with httpx.Client(base_url=BASE, timeout=TIMEOUT) as c:
        r = c.post("/api/auth/anonymous", headers={"Origin": "https://evil.example.com"})
    record("非白名单 Origin 被拒绝", r.status_code == 403, f"status={r.status_code}")
    with httpx.Client(base_url=BASE, timeout=TIMEOUT) as c:
        r = c.post("/api/auth/anonymous", headers={"Origin": "https://openfirefly.com.cn"})
    record("主站 Origin 允许访问", r.status_code == 201, f"status={r.status_code}")

    # ---------- 3. 会话创建与列表 ----------
    r = client.post("/api/sessions", json={"title": "验收测试"}, headers=auth(token_a))
    record("创建会话", r.status_code == 201, f"status={r.status_code}")
    conv_a = r.json()["id"] if r.status_code == 201 else ""

    # 越权访问
    r = client.get(f"/api/sessions/{conv_a}", headers=auth(token_b))
    record("他人会话详情不可读", r.status_code == 404, f"status={r.status_code}")
    r = client.post(
        "/api/chat", json={"conversation_id": conv_a, "message": "你好"}, headers=auth(token_b)
    )
    record("他人会话不可写入", r.status_code == 404, f"status={r.status_code}")
    r = client.delete(f"/api/sessions/{conv_a}", headers=auth(token_b))
    record("他人会话不可删除", r.status_code == 404, f"status={r.status_code}")

    # ---------- 4. 非流式对话 ----------
    r = client.post(
        "/api/chat",
        json={"conversation_id": conv_a, "message": "你好呀，今天过得怎么样？", "max_tokens": 160},
        headers=auth(token_a),
    )
    reply1 = ""
    if r.status_code == 200:
        body = r.json()
        reply1 = body.get("reply", "")
        usage = body.get("usage", {})
        record(
            "非流式对话返回",
            bool(reply1),
            f"len={len(reply1)} tokens={usage.get('total_tokens')} latency={body.get('latency_ms')}ms",
        )
        record("响应包含会话与消息 ID", bool(body.get("conversation_id")) and bool(body.get("message_id")))
    else:
        record("非流式对话返回", False, f"status={r.status_code} body={r.text[:200]}")
    banned = ["作为一个AI", "作为 AI", "人工智能助手", "我是语言模型", "我可以帮你"]
    record("未见普通 AI 助手式自称", not any(b in reply1 for b in banned), reply1[:60])

    # ---------- 5. 流式对话 ----------
    status_code, events, stream_text = sse_chat(
        client, token_a, conv_a, "那你会怎么形容今天这样的天气？", max_tokens=160
    )
    kinds = [e["event"] for e in events]
    record(
        "SSE 流式对话",
        status_code == 200 and "delta" in kinds and kinds[-1] == "done",
        f"status={status_code} events={len(events)} chars={len(stream_text)}",
    )
    done = next((e["data"] for e in events if e["event"] == "done"), {})
    record("流式返回 usage", bool(done.get("usage")), json.dumps(done.get("usage", {}), ensure_ascii=False))

    # ---------- 6. 上下文连续性与指代 ----------
    turns = [
        "我叫林晚，平时喜欢在雨天听歌。",
        "你还记得我叫什么吗？",
        "那你还记得我喜欢做什么吗？",
        "如果今天下雨，你建议我做点什么？",
        "换个话题吧，你觉得甜的东西怎么样？",
        "刚开头我告诉过你我的名字，能重复一下吗？",
    ]
    convo_replies: List[str] = []
    for idx, msg in enumerate(turns, start=1):
        r = client.post(
            "/api/chat",
            json={"conversation_id": conv_a, "message": msg, "max_tokens": 160},
            headers=auth(token_a),
        )
        if r.status_code != 200:
            record(f"多轮对话第 {idx} 轮", False, f"status={r.status_code} {r.text[:120]}")
            continue
        text = r.json()["reply"]
        convo_replies.append(text)
        print(f"    turn{idx} Q: {msg}\n    turn{idx} A: {text[:120]}", flush=True)

    joined = "\n".join(convo_replies)
    record("上下文：记住用户姓名", "林晚" in joined, "助手后续回复中出现过姓名")
    record("上下文：记住偏好", "雨" in joined or "听歌" in joined, "助手后续回复中出现过雨天/听歌")
    record("上下文：话题切换不串线", len(convo_replies) == len(turns), f"{len(convo_replies)}/{len(turns)} 轮成功")

    # 会话详情与状态
    r = client.get(f"/api/sessions/{conv_a}", headers=auth(token_a))
    if r.status_code == 200:
        detail = r.json()
        msgs = detail["messages"]
        state = detail.get("state", {})
        roles = [m["role"] for m in msgs]
        record("会话历史持久化", len(msgs) >= 14, f"messages={len(msgs)}")
        record("消息角色结构正确", roles[0] == "user" and roles[-1] == "assistant" and "system" not in roles)
        record(
            "对话状态已记录",
            bool(state.get("topic")) and state.get("turn_count", 0) >= 7,
            f"topic={state.get('topic','')[:20]} turns={state.get('turn_count')} stage={state.get('stage')}",
        )
        first_ids = [m["id"] for m in msgs]
    else:
        first_ids = []
        record("会话历史持久化", False, f"status={r.status_code}")

    # 列表
    r = client.get("/api/sessions", headers=auth(token_a))
    record("会话列表", r.status_code == 200 and any(s["id"] == conv_a for s in r.json()), f"status={r.status_code}")

    # ---------- 7. 输入限制 ----------
    r = client.post(
        "/api/chat", json={"conversation_id": conv_a, "message": "字" * 4001}, headers=auth(token_a)
    )
    record("超长消息被拒绝", r.status_code == 413, f"status={r.status_code}")
    r = client.post("/api/chat", json={"conversation_id": conv_a, "message": "  "}, headers=auth(token_a))
    record("空消息被拒绝", r.status_code == 422, f"status={r.status_code}")
    r = client.post("/api/chat", json={"conversation_id": "cnv_not_exists", "message": "hi"}, headers=auth(token_a))
    record("不存在的会话被拒绝", r.status_code == 404, f"status={r.status_code}")

    # ---------- 8. 限流（空消息不产生模型费用） ----------
    _, token_c = anon_token(client)
    codes: List[int] = []
    for _ in range(14):
        rr = client.post("/api/chat", json={"message": " "}, headers=auth(token_c))
        codes.append(rr.status_code)
    record("频率限制生效", 429 in codes, f"codes={codes}")

    # ---------- 9. 静态文件与源码不可访问 ----------
    for path in ["/.env", "/app/main.py", "/requirements.txt", "/data/db/openfirefly_next.db"]:
        rr = client.get(path)
        record(f"敏感路径不可访问 {path}", rr.status_code == 404, f"status={rr.status_code}")
    rr = client.get("/api/docs")
    record("接口文档可访问", rr.status_code == 200, f"status={rr.status_code}")

    # ---------- 10. 删除与清空 ----------
    r = client.post("/api/sessions", json={"title": "临时"}, headers=auth(token_a))
    tmp_id = r.json()["id"]
    r = client.delete(f"/api/sessions/{tmp_id}?purge=true", headers=auth(token_a))
    record("删除会话（含数据）", r.status_code == 200, f"status={r.status_code}")
    r = client.get(f"/api/sessions/{tmp_id}", headers=auth(token_a))
    record("删除后不可访问", r.status_code == 404, f"status={r.status_code}")

    r = client.delete(f"/api/sessions/{conv_a}/messages", headers=auth(token_a))
    record("清空会话消息", r.status_code == 200, f"status={r.status_code}")
    r = client.get(f"/api/sessions/{conv_a}", headers=auth(token_a))
    record("清空后消息为 0", r.status_code == 200 and len(r.json()["messages"]) == 0, f"status={r.status_code}")

    # 记忆接口
    r = client.post(
        "/api/memories",
        json={"content": "林晚喜欢雨天听歌", "category": "semantic", "source_kind": "A"},
        headers=auth(token_a),
    )
    mem_id = r.json().get("id", "") if r.status_code == 201 else ""
    record("手动添加记忆", r.status_code == 201, f"status={r.status_code}")
    r = client.get("/api/memories", headers=auth(token_a))
    record("记忆列表", r.status_code == 200 and len(r.json()) >= 1, f"count={len(r.json()) if r.status_code==200 else 'n/a'}")
    r = client.get("/api/memories", headers=auth(token_b))
    record("记忆按用户隔离", r.status_code == 200 and len(r.json()) == 0)
    r = client.patch(f"/api/memories/{mem_id}", json={"content": "林晚喜欢雨天散步"}, headers=auth(token_a))
    record("纠正记忆", r.status_code == 200 and "散步" in r.json().get("content", ""), f"status={r.status_code}")
    r = client.delete(f"/api/memories/{mem_id}", headers=auth(token_a))
    record("删除记忆", r.status_code == 200, f"status={r.status_code}")

    passed = sum(1 for x in RESULTS if x["ok"])
    total = len(RESULTS)
    print(f"\nSUMMARY {passed}/{total} passed (base={BASE})", flush=True)
    with open(
        os.path.join(os.path.dirname(__file__), "last_run.json"), "w", encoding="utf-8"
    ) as fh:
        json.dump({"base": BASE, "passed": passed, "total": total, "results": RESULTS}, fh, ensure_ascii=False, indent=2)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
