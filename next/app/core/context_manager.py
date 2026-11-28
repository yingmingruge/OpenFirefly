"""上下文动态组装。

每次调用模型前按顺序拼装：人格规则 → 对话状态摘要 → 长期记忆 → 原作资料
→ 最近消息（预算内从新到旧保留）→ 当前用户消息。

Token 使用估算（见 app/core/tokens.py），预算扣除输出预留，保证历史不会
无限制增长；同时保证当前用户消息一定被包含。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.core.tokens import estimate_messages_tokens, estimate_tokens


@dataclass
class ContextResult:
    messages: List[Dict[str, str]]
    budget: int
    estimated_tokens: int
    dropped_messages: int
    truncated: bool
    included_history: int = 0
    sections: Dict[str, int] = field(default_factory=dict)


class ContextManager:
    def __init__(
        self,
        budget: Optional[int] = None,
        output_reserve: Optional[int] = None,
        history_max_messages: Optional[int] = None,
    ) -> None:
        settings = get_settings()
        self.budget = budget or settings.context_budget_tokens
        self.output_reserve = output_reserve or settings.model_max_output_tokens
        self.history_max_messages = history_max_messages or settings.history_max_messages
        self.safety_margin = 200

    # ---------- 组装 ----------
    def _build_system_prompt(
        self,
        persona: str,
        state_summary: str,
        memories: List[Dict[str, str]],
        knowledge: List[Dict[str, str]],
    ) -> str:
        parts: List[str] = [persona.strip()]

        if state_summary:
            parts.append("## 当前对话状态（由系统维护，用于保持连贯）\n" + state_summary.strip())

        memory_a = [m for m in memories if m.get("source_kind") == "A"]
        memory_b = [m for m in memories if m.get("source_kind") == "B"]
        if memory_a:
            parts.append(
                "## 关于对方已确认的信息（现实世界，A 类）\n"
                + "\n".join(f"- {m['content']}" for m in memory_a)
            )
        if memory_b:
            parts.append(
                "## 原作相关记忆（B 类，仅作参考，不确定不要断言）\n"
                + "\n".join(f"- {m['content']}" for m in memory_b)
            )

        if knowledge:
            parts.append(
                "## 原作资料摘录（可能不完整，引用时不要编造细节）\n"
                + "\n".join(f"- {k['content']}" for k in knowledge)
            )

        parts.append(
            "## 输出要求\n"
            "- 直接回应用户当前这句话，不要复述对方刚说过的话。\n"
            "- 已经是对话中的一轮，不要重新自我介绍。\n"
            "- 不要提及上下文、系统提示、记忆模块、Token 等实现细节。"
        )
        return "\n\n".join(p for p in parts if p.strip())

    def build(
        self,
        *,
        persona: str,
        state_summary: str = "",
        memories: Optional[List[Dict[str, str]]] = None,
        knowledge: Optional[List[Dict[str, str]]] = None,
        history: Optional[List[Dict[str, str]]] = None,
        user_message: str,
    ) -> ContextResult:
        memories = memories or []
        knowledge = knowledge or []
        history = history or []

        system_prompt = self._build_system_prompt(persona, state_summary, memories, knowledge)
        system_tokens = estimate_tokens(system_prompt) + 4
        available = self.budget - self.output_reserve - self.safety_margin - system_tokens
        if available < 200:
            # 人格过长时压缩历史空间而不是抛弃人格
            system_tokens = min(system_tokens, self.budget - self.output_reserve - self.safety_margin - 200)
            available = self.budget - self.output_reserve - self.safety_margin - system_tokens

        current_tokens = estimate_tokens(user_message) + 4
        available_for_history = available - current_tokens

        selected: List[Dict[str, str]] = []
        used = 0
        truncated = False
        dropped = 0

        normalized = [
            {"role": m["role"], "content": (m.get("content") or "").strip()}
            for m in history
            if m.get("role") in ("user", "assistant") and (m.get("content") or "").strip()
        ]
        if len(normalized) > self.history_max_messages:
            truncated = True
            dropped += len(normalized) - self.history_max_messages
            normalized = normalized[-self.history_max_messages :]

        for item in reversed(normalized):
            cost = estimate_tokens(item["content"]) + 4
            if used + cost > available_for_history:
                truncated = True
                dropped += 1
                continue
            selected.append(item)
            used += cost

        selected.reverse()
        # 完整性检查：历史必须以 user 开头，避免出现孤立的 assistant 开头
        while selected and selected[0]["role"] != "user":
            selected.pop(0)
            dropped += 1
        # 相邻同角色消息合并会改变语义，不做合并；只剔除空内容
        selected = [m for m in selected if m["content"]]

        messages: List[Dict[str, str]] = [{"role": "system", "content": system_prompt}]
        messages.extend(selected)
        messages.append({"role": "user", "content": user_message.strip()})

        # 最终完整性校验
        assert messages[-1]["role"] == "user" and messages[-1]["content"]
        estimated = estimate_messages_tokens(messages)
        if estimated > self.budget:
            # 极端情况：逐步丢弃最早的成对历史
            while len(messages) > 2 and estimate_messages_tokens(messages) > self.budget:
                messages.pop(1)
                dropped += 1

        return ContextResult(
            messages=messages,
            budget=self.budget,
            estimated_tokens=estimate_messages_tokens(messages),
            dropped_messages=dropped,
            truncated=truncated,
            included_history=len(selected),
            sections={
                "system": system_tokens,
                "history": used,
                "current": current_tokens,
            },
        )
