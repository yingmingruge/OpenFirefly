"""上下文装配与压缩。

装配顺序（每一段都是一个 JSONL 行，最终合并成一次模型请求）：
  使用指南 → 人格信息 → 可使用的命令 → 短期记忆/对话上下文 → 用户的这句话

压缩规则：
- 估算 token 数超过「实用上下文预算 × AGENT_CONTEXT_RATIO(默认 0.4)」时，
  请求模型把已有对话压缩成若干条事实，写入该用户的短期记忆向量库；
- 压缩之后不再发送原始对话历史，只发送从短期记忆库里检索到的内容；
- 之后新增的对话累计再超过阈值时，继续把增量压缩进同一个库。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.embedding import get_embedder
from app.agent.paths import user_guide_file, user_persona_file, user_shortterm_store
from app.agent.tools import describe_commands
from app.agent.vector_store import VectorStore
from app.core.config import get_settings
from app.core.model_client import ModelError, get_model_client
from app.core.tokens import estimate_messages_tokens, estimate_tokens
from app.database.models import AgentContextState, AgentRun, utcnow

logger = logging.getLogger(__name__)
settings = get_settings()

COMPACT_SYSTEM = """你是对话压缩器。把给定的对话记录压缩成事实条目，供之后检索。

规则：
- 只输出 JSONL：每行一个 JSON 对象，格式 {"content": "...", "category": "profile|preference|event|relationship|other"}。
- 每条 content 一句话，保留人名、时间、地点、约定、情绪转折等关键信息，不超过 80 字。
- 合并重复信息，丢弃寒暄和没有信息量的话。
- 不编造对话里没有的内容。最多输出 24 条。"""

_FENCE = re.compile(r"^```[a-zA-Z]*\s*|```$")


@dataclass
class ContextPlan:
    records: List[Dict[str, Any]] = field(default_factory=list)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    compacted: bool = False
    compaction: Dict[str, Any] = field(default_factory=dict)
    est_tokens: int = 0
    threshold: int = 0
    history_turns: int = 0
    shortterm_hits: int = 0
    warnings: List[str] = field(default_factory=list)


def _read_text(path, limit: int, fallback: str = "") -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return fallback
    return text[:limit]


def load_user_texts(user_id: str) -> tuple[str, str]:
    """人格始终取全局档案（所有用户共享同一份）；仅当全局文件缺失时用用户目录的副本兜底。"""
    persona = _read_text(
        settings.persona_file,
        settings.persona_max_chars,
        _read_text(user_persona_file(user_id), settings.persona_max_chars),
    )
    guide = _read_text(user_guide_file(user_id), 8000)
    return persona, guide


def _threshold() -> int:
    window = max(2048, int(settings.agent_model_window))
    ratio = min(0.9, max(0.1, float(settings.agent_context_ratio)))
    return int(window * ratio)


async def _get_state(session: AsyncSession, user_id: str) -> Optional[AgentContextState]:
    result = await session.execute(
        select(AgentContextState).where(AgentContextState.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def _runs_since(
    session: AsyncSession,
    user_id: str,
    *,
    since: Optional[datetime] = None,
    limit: int = 50,
) -> List[AgentRun]:
    stmt = select(AgentRun).where(AgentRun.user_id == user_id, AgentRun.status == "ok")
    if since is not None:
        stmt = stmt.where(AgentRun.created_at > since)
    stmt = stmt.order_by(AgentRun.created_at.desc()).limit(max(1, limit))
    result = await session.execute(stmt)
    runs = list(result.scalars().all())
    runs.reverse()
    return runs


def _history_records(runs: List[AgentRun]) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for run in runs:
        prompt = (run.prompt or "").strip()
        reply = (run.reply or "").strip()
        if prompt:
            records.append({"type": "history", "role": "user", "content": prompt[:1500]})
        if reply:
            records.append({"type": "history", "role": "assistant", "content": reply[:3000]})
    return records


def _estimate(system_text: str, records: List[Dict[str, Any]], message: str) -> int:
    total = estimate_tokens(system_text) + 8
    total += estimate_messages_tokens(records)
    total += estimate_tokens(message) + 4
    return total


def _to_messages(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """JSONL 行 → 模型 messages；合并相邻 system，保持顺序稳定。"""
    messages: List[Dict[str, Any]] = []
    for record in records:
        role = record.get("role")
        content = record.get("content") or ""
        if role not in {"system", "user", "assistant"}:
            continue
        if not content:
            continue
        if messages and messages[-1]["role"] == "system" and role == "system":
            messages[-1]["content"] = messages[-1]["content"] + "\n\n" + content
        else:
            messages.append({"role": role, "content": content})
    return messages


async def _compact_runs(
    session: AsyncSession,
    user_id: str,
    runs: List[AgentRun],
) -> Dict[str, Any]:
    """把 runs 压缩成事实写入短期记忆向量库。"""
    store = VectorStore(user_shortterm_store(user_id))
    store.ensure_schema()
    embedder = get_embedder()

    lines: List[str] = []
    budget_chars = 80000
    used = 0
    for run in runs:
        block = f"用户：{(run.prompt or '').strip()[:1200]}\n流萤：{(run.reply or '').strip()[:2400]}"
        if used + len(block) > budget_chars:
            break
        lines.append(block)
        used += len(block)
    transcript = "\n\n---\n\n".join(lines)
    if not transcript.strip():
        return {"performed": False, "facts": 0, "reason": "no_transcript"}

    client = get_model_client()
    try:
        text, _usage, _finish = await client.complete(
            [
                {"role": "system", "content": COMPACT_SYSTEM},
                {"role": "user", "content": "对话记录如下：\n\n" + transcript},
            ],
            temperature=0.2,
            max_tokens=1200,
        )
    except ModelError as exc:
        logger.warning("compaction model error code=%s", exc.code)
        return {"performed": False, "facts": 0, "reason": exc.code}
    except Exception:
        logger.exception("compaction failed")
        return {"performed": False, "facts": 0, "reason": "internal_error"}

    facts = _parse_facts(text)[:24]
    if not facts:
        return {"performed": False, "facts": 0, "reason": "empty_result"}

    try:
        vectors = embedder.embed([item["content"] for item in facts])
    except Exception:
        logger.warning("shortterm embed failed, abort compaction", exc_info=True)
        return {"performed": False, "facts": 0, "reason": "embedding_unavailable"}

    from_ts = runs[0].created_at.isoformat() if runs else ""
    to_ts = runs[-1].created_at.isoformat() if runs else ""
    stored = 0
    for index, item in enumerate(facts):
        meta = {"kind": "compaction", "category": item["category"], "from": from_ts, "to": to_ts}
        store.add(item["content"], vectors[index], meta=meta)
        stored += 1

    state = await _get_state(session, user_id)
    now = utcnow()
    if state is None:
        state = AgentContextState(user_id=user_id, compacted_at=now, compaction_count=1, compacted_runs=len(runs))
        session.add(state)
    else:
        state.compacted_at = now
        state.compaction_count = int(state.compaction_count or 0) + 1
        state.compacted_runs = int(state.compacted_runs or 0) + len(runs)
        state.updated_at = now
    await session.commit()
    logger.info("context compacted user=%s runs=%s facts=%s", user_id, len(runs), stored)
    return {"performed": True, "facts": stored, "runs": len(runs)}


def _parse_facts(text: str) -> List[Dict[str, str]]:
    facts: List[Dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = _FENCE.sub("", raw.strip()).strip()
        if not line or line in {"```", "["}:
            continue
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            content = str(data.get("content") or "").strip()
            category = str(data.get("category") or "other").strip()
        else:
            content = line.lstrip("-* ").strip()
            category = "other"
        if not content:
            continue
        if category not in {"profile", "preference", "event", "relationship", "other"}:
            category = "other"
        facts.append({"content": content[:200], "category": category})
    return facts


def _shortterm_hits(user_id: str, message: str) -> List[Dict[str, Any]]:
    store = VectorStore(user_shortterm_store(user_id))
    if not store.exists():
        return []
    embedder = get_embedder()
    vector = embedder.embed_one(message)
    if vector is not None:
        return store.search_vector(vector, limit=settings.agent_shortterm_topk)
    return store.search_keyword(message, limit=settings.agent_shortterm_topk)


async def build_plan(session: AsyncSession, user_id: str, message: str) -> ContextPlan:
    persona, guide = load_user_texts(user_id)
    commands = describe_commands()
    from app.agent import guard

    header = "\n\n".join(
        part
        for part in (
            guide,
            "## 人格信息\n" + (persona or "（人格文件缺失）"),
            "## 可使用的命令\n" + commands,
            guard.GUARD_PREAMBLE,
        )
        if part.strip()
    )

    plan = ContextPlan(threshold=_threshold())
    state = await _get_state(session, user_id)
    compacted = bool(state and state.compacted_at)

    history: List[Dict[str, Any]] = []
    if not compacted:
        runs = await _runs_since(session, user_id, limit=settings.agent_history_turns)
        history = _history_records(runs)

    est = _estimate(header, history, message)
    if not compacted and est > plan.threshold and history:
        result = await _compact_runs(session, user_id, await _runs_since(session, user_id, limit=200))
        plan.compaction = result
        if result.get("performed"):
            compacted = True
            history = []
            plan.warnings.append("context_compacted")
        else:
            # 压缩失败：只保留最近若干轮，避免请求超预算
            keep = max(2, settings.agent_history_turns // 2)
            history = history[-keep * 2 :]
            plan.warnings.append("context_compaction_failed:" + str(result.get("reason", "")))
    elif compacted:
        pending = await _runs_since(session, user_id, since=state.compacted_at if state else None, limit=200)
        if pending and _estimate(header, _history_records(pending), message) > plan.threshold:
            result = await _compact_runs(session, user_id, pending)
            plan.compaction = dict(result, mode="increment")
            if not result.get("performed"):
                plan.warnings.append("context_compaction_failed:" + str(result.get("reason", "")))

    records: List[Dict[str, Any]] = [
        {"type": "guide", "role": "system", "content": guide or "## 使用指南\n（缺失）"},
        {"type": "persona", "role": "system", "content": "## 人格信息\n" + (persona or "（人格文件缺失）")},
        {"type": "commands", "role": "system", "content": "## 可使用的命令\n" + commands},
        {"type": "guard", "role": "system", "content": guard.GUARD_PREAMBLE.strip()},
    ]

    if compacted:
        hits = _shortterm_hits(user_id, message)
        plan.shortterm_hits = len(hits)
        if hits:
            block = "## 短期记忆（较早对话的压缩摘要，按相关度检索）\n" + "\n".join(
                f"- {hit['text']}" for hit in hits
            )
            records.append({"type": "shortterm", "role": "system", "content": block})
        else:
            records.append(
                {
                    "type": "shortterm",
                    "role": "system",
                    "content": "## 短期记忆\n（较早的对话已压缩保存，本轮没有检索到相关片段）",
                }
            )
    else:
        records.extend(history)

    records.append({"type": "user", "role": "user", "content": message})

    plan.records = records
    plan.messages = _to_messages(records)
    plan.compacted = compacted
    plan.history_turns = sum(1 for item in history if item.get("role") == "user")
    plan.est_tokens = estimate_messages_tokens(plan.messages)
    return plan
