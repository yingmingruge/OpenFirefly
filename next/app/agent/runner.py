"""自建 Agent 主循环：上下文装配 → 流式模型调用 → 三条固定命令 → 落库。

协议与原来一致（NDJSON，每行一个 JSON），事件类型：
meta / delta / tool / usage / done / error。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator, Dict, List, Optional

from app.agent import context, guard, tools
from app.agent.embedding import get_embedder
from app.agent.paths import story_store_path, user_dir, user_memory_store, user_shortterm_store
from app.agent.vector_store import VectorStore
from app.core import moderation, quota, wallet
from app.core.config import get_settings
from app.core.model_client import ModelError, get_model_client
from app.database.connection import SessionLocal
from app.database.models import AgentRun

logger = logging.getLogger(__name__)
settings = get_settings()


class AgentError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AgentRunner:
    def __init__(self) -> None:
        self._semaphore: Optional[asyncio.Semaphore] = None

    @property
    def semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(max(1, settings.agent_max_concurrency))
        return self._semaphore

    # ---------- 对外入口 ----------
    async def run(self, *, user_id: str, message: str) -> AsyncIterator[Dict[str, Any]]:
        started = time.monotonic()
        if not settings.agent_enabled:
            yield {"type": "error", "code": "agent_disabled", "message": "Agent 功能未启用"}
            return

        hits = guard.scan(message)
        if hits:
            logger.warning("agent prompt blocked user=%s categories=%s", user_id, hits)
            await self._persist(
                user_id, message, "", "error", "agent_prompt_blocked", started, {"guard": hits}
            )
            yield {
                "type": "error",
                "code": "agent_prompt_blocked",
                "message": "请求包含越狱/注入特征（%s），已拒绝执行" % ",".join(hits),
            }
            return

        from app.agent.provision import provision_user

        # 额度：先确保钱包（首次联系即发放注册赠送），再判断用谁的 Key
        if settings.wallet_enabled:
            wallet_state = await wallet.state(user_id)
            key_state, user_key = await wallet.resolve_user_key(user_id)
            user_key = user_key or ""
        else:
            wallet_state = {"balance": 0, "daily_amount": 0}
            key_state, user_key = "none", ""
        source = "user" if key_state == "ok" and user_key else "platform"

        # 自填 Key 存在但已无法解密（如密钥被轮换）：明确报错，不能静默扣平台额度
        if key_state == "broken":
            await self._persist(user_id, message, "", "error", "user_key_invalid", started, {})
            yield {
                "type": "error",
                "code": "user_key_invalid",
                "message": "你保存的 DeepSeek Key 已失效，请到个人中心重新填写。",
            }
            return

        # 平台 Key 才扣额度；余额为 0 直接拒绝，并提示每日领取（不限额账号跳过）
        if (settings.wallet_enabled and source == "platform"
                and not settings.is_unlimited(user_id)
                and int(wallet_state["balance"]) <= 0):
            await self._persist(user_id, message, "", "error", "insufficient_quota", started, {})
            yield {
                "type": "error",
                "code": "insufficient_quota",
                "message": "额度已用完。每天登录可领取 %s token，或在个人中心填写自己的 DeepSeek Key 继续对话。"
                % wallet_state["daily_amount"],
            }
            return

        # 每日配额（旧上限）：只约束使用平台 Key 的用户，自填 Key 不受此限制
        if source == "platform" and quota.exceeded(user_id):
            await self._persist(user_id, message, "", "error", "daily_budget_exceeded", started, {})
            yield {
                "type": "error",
                "code": "daily_budget_exceeded",
                "message": "今天的对话额度已用完，明天再来吧。",
            }
            return

        # 内容审核：输入命中直接拒绝，不进入上下文与模型
        blocked_category = moderation.check_input(message)
        if blocked_category:
            logger.warning("agent content blocked user=%s category=%s", user_id, blocked_category)
            await self._persist(
                user_id,
                message,
                "",
                "error",
                "content_blocked",
                started,
                {"moderation": [blocked_category]},
            )
            yield {
                "type": "error",
                "code": "content_blocked",
                "message": settings.moderation_block_reply,
            }
            return

        try:
            provision_user(user_id)
        except Exception:
            logger.exception("agent provision failed: %s", user_id)
            yield {"type": "error", "code": "agent_provision_failed", "message": "用户目录初始化失败"}
            return

        embedder = get_embedder()
        ctx = tools.ToolContext(
            user_id=user_id,
            story=VectorStore(story_store_path(), read_only=True),
            memory=VectorStore(user_memory_store(user_id)),
            shortterm=VectorStore(user_shortterm_store(user_id)),
            embedder=embedder,
            memory_max_items=settings.agent_memory_max_items,
            story_top_k=settings.agent_story_topk,
            memory_top_k=settings.agent_memory_topk,
        )

        async with SessionLocal() as session:
            try:
                plan = await context.build_plan(session, user_id, message)
            except Exception:
                logger.exception("agent context build failed user=%s", user_id)
                yield {"type": "error", "code": "agent_context_error", "message": "上下文装配失败"}
                return

        redactor = guard.StreamRedactor()
        masker = moderation.StreamMasker()
        reply_parts: List[str] = []
        tool_trace: List[Dict[str, Any]] = []
        usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cache_hit_tokens": 0}
        status = "ok"
        error_code = ""
        error_message = "Agent 运行异常"

        yield {
            "type": "meta",
            "model": settings.deepseek_model,
            "dir": str(user_dir(user_id)),
            "threshold_tokens": plan.threshold,
            "est_tokens": plan.est_tokens,
            "history_turns": plan.history_turns,
            "compacted": plan.compacted,
            "shortterm_hits": plan.shortterm_hits,
            "embedding": embedder.status,
            "compaction": plan.compaction,
            "warnings": plan.warnings,
            "source": source,
            "balance": int(wallet_state["balance"]),
        }

        client = get_model_client()
        messages = list(plan.messages)
        # 平台 Key 按余额收紧单轮输出上限，避免一次长回复把余额跑成负数
        if source == "user" or not settings.wallet_enabled:
            output_cap = None
        else:
            output_cap = min(
                int(settings.model_max_output_tokens),
                max(int(settings.model_min_output_tokens), int(wallet_state["balance"]) // 4),
            )

        try:
            async with self.semaphore:
                async with asyncio.timeout(settings.agent_timeout_seconds):
                    async for event in self._chat_loop(
                        client=client,
                        messages=messages,
                        ctx=ctx,
                        reply_parts=reply_parts,
                        redactor=redactor,
                        masker=masker,
                        usage_total=usage_total,
                        tool_trace=tool_trace,
                        threshold=plan.threshold,
                        api_key=user_key,
                        max_tokens=output_cap,
                    ):
                        yield event
        except (TimeoutError, asyncio.TimeoutError):
            status = "error"
            error_code = "agent_timeout"
            error_message = "Agent 运行超时"
        except ModelError as exc:
            status = "error"
            error_code = exc.code
            error_message = exc.message
        except asyncio.CancelledError:
            await self._persist(
                user_id,
                message,
                "".join(reply_parts),
                "cancelled",
                "client_disconnected",
                started,
                {"tools": tool_trace, "compacted": plan.compacted},
            )
            raise
        except Exception:
            status = "error"
            error_code = "agent_internal_error"
            error_message = "Agent 运行异常"
            logger.exception("agent run failed user=%s", user_id)

        if status == "ok":
            tail = masker.flush()
            if tail:
                yield {"type": "delta", "text": tail}

        latency_ms = int((time.monotonic() - started) * 1000)
        reply = guard.redact("".join(reply_parts).strip())
        reply, _moderation_hits = moderation.mask(reply)
        if status == "ok" and not reply:
            status = "error"
            error_code = "agent_empty_reply"
            error_message = "模型没有返回内容"

        usage_total["cache_hit_tokens"] = int(usage_total.get("cache_hit_tokens") or 0)

        await self._persist(
            user_id,
            message,
            reply,
            status,
            error_code,
            started,
            {
                "tools": tool_trace,
                "compacted": plan.compacted,
                "compaction": plan.compaction,
                "est_tokens": plan.est_tokens,
                "threshold": plan.threshold,
                "usage": usage_total,
                "source": source,
            },
        )

        # 扣减额度：自填 Key 只记账不扣，平台 Key 按缓存折扣后的用量扣
        if settings.wallet_enabled:
            wallet_result = await wallet.charge(user_id, usage_total, source=source)
        else:
            wallet_result = {"billed": 0, "charged": 0, "balance": 0}

        if status == "ok":
            yield {
                "type": "done",
                "reply": reply,
                "latency_ms": latency_ms,
                "balance": wallet_result["balance"],
                "billed_tokens": wallet_result["billed"],
                "charged_tokens": wallet_result["charged"],
            }
        else:
            yield {"type": "error", "code": error_code, "message": error_message}

    # ---------- 模型循环 ----------
    async def _chat_loop(
        self,
        *,
        client,
        messages: List[Dict[str, Any]],
        ctx: tools.ToolContext,
        reply_parts: List[str],
        redactor: "guard.StreamRedactor",
        masker: "moderation.StreamMasker",
        usage_total: Dict[str, int],
        tool_trace: List[Dict[str, Any]],
        threshold: int,
        api_key: str = "",
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        max_steps = max(1, int(settings.agent_max_steps))

        for step in range(1, max_steps + 2):
            use_tools = tools.TOOL_DEFINITIONS if step <= max_steps else None

            text_parts: List[str] = []
            calls: Dict[int, Dict[str, str]] = {}
            finish = ""

            async for chunk in client.stream_chat(
                messages,
                tools=use_tools,
                tool_choice="auto" if use_tools else None,
                api_key=api_key,
                max_tokens=max_tokens,
            ):
                if chunk.delta:
                    text_parts.append(chunk.delta)
                    visible = masker.feed(redactor.feed(chunk.delta))
                    if visible:
                        yield {"type": "delta", "text": visible}
                if chunk.tool_call:
                    index = int(chunk.tool_call.get("index") or 0)
                    slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if chunk.tool_call.get("id"):
                        slot["id"] = chunk.tool_call["id"]
                    if chunk.tool_call.get("name"):
                        slot["name"] += chunk.tool_call["name"]
                    if chunk.tool_call.get("arguments"):
                        slot["arguments"] += chunk.tool_call["arguments"]
                if chunk.usage:
                    usage_total["prompt_tokens"] += chunk.usage.prompt_tokens
                    usage_total["completion_tokens"] += chunk.usage.completion_tokens
                    usage_total["total_tokens"] += chunk.usage.total_tokens
                    usage_total["cache_hit_tokens"] += chunk.usage.cache_hit_tokens
                    yield {
                        "type": "usage",
                        "used": usage_total["total_tokens"],
                        "size": threshold,
                        "prompt_tokens": usage_total["prompt_tokens"],
                        "completion_tokens": usage_total["completion_tokens"],
                        "cache_hit_tokens": usage_total["cache_hit_tokens"],
                    }
                if chunk.finish_reason:
                    finish = chunk.finish_reason

            text = "".join(text_parts)
            if text:
                reply_parts.append(text)

            if not calls or use_tools is None:
                return

            assistant_calls = [
                {
                    "id": slot["id"] or f"call_{index}",
                    "type": "function",
                    "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"},
                }
                for index, slot in sorted(calls.items())
            ]
            messages.append({"role": "assistant", "content": text or "", "tool_calls": assistant_calls})

            for index, slot in sorted(calls.items()):
                name = slot["name"]
                call_id = slot["id"] or f"call_{index}"
                yield {"type": "tool", "name": name, "status": "running"}
                started = time.monotonic()
                try:
                    result = await asyncio.to_thread(tools.execute, name, slot["arguments"], ctx)
                    ok = True
                except tools.ToolError as exc:
                    result = {"ok": False, "error": exc.code, "message": exc.message}
                    ok = False
                except Exception:
                    logger.exception("tool execution failed name=%s", name)
                    result = {"ok": False, "error": "tool_failed", "message": "命令执行失败"}
                    ok = False
                payload = json.dumps(result, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call_id, "content": payload})
                tool_trace.append(
                    {
                        "name": name,
                        "ok": ok,
                        "ms": int((time.monotonic() - started) * 1000),
                        "error": "" if ok else str(result.get("error", "")),
                    }
                )
                yield {"type": "tool", "name": name, "status": "done" if ok else "error"}

    # ---------- 落库 ----------
    async def _persist(
        self,
        user_id: str,
        message: str,
        reply: str,
        status: str,
        error_code: str,
        started: float,
        meta: Dict[str, Any],
    ) -> None:
        try:
            async with SessionLocal() as db:
                db.add(
                    AgentRun(
                        user_id=user_id,
                        prompt=message[:4000],
                        reply=reply[:20000],
                        status=status,
                        error_code=error_code[:64],
                        latency_ms=int((time.monotonic() - started) * 1000),
                        meta_json=json.dumps(meta, ensure_ascii=False)[:8000],
                    )
                )
                await db.commit()
        except Exception:
            logger.exception("agent run persist failed user=%s", user_id)
