"""对话状态管理。

说明：当前版本使用**确定性规则**维护结构化状态（话题、阶段、情绪、疑问、
指代对象），不做 LLM 摘要，因此不承诺"语义级"理解能力。
state_json 中保留 summary 字段，供后续接入摘要模型时写入。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import ConversationState, utcnow

STATE_VERSION = 1

_EMOTION_LEXICON = {
    "开心": ["开心", "高兴", "太好了", "哈哈", "笑", "棒", "喜欢"],
    "难过": ["难过", "伤心", "想哭", "失落", "委屈", "低落"],
    "生气": ["生气", "气死", "烦", "讨厌", "火大"],
    "焦虑": ["焦虑", "紧张", "担心", "害怕", "不安"],
    "疲惫": ["累", "困", "疲惫", "熬夜", "撑不住"],
    "害羞": ["害羞", "不好意思", "脸红", "害羞了"],
    "认真": ["认真", "说实话", "重要", "必须", "请你"],
}

_QUESTION_HINTS = ("？", "?", "吗", "呢", "怎么", "为什么", "如何", "哪", "谁", "什么")

_GREETING_HINTS = ("你好", "在吗", "hi", "hello", "早上好", "晚上好", "嗨")


def _empty_state() -> Dict[str, Any]:
    return {
        "state_version": STATE_VERSION,
        "turn_count": 0,
        "topic": "",
        "recent_topics": [],
        "stage": "greeting",
        "emotion": "neutral",
        "open_questions": [],
        "answered_questions": [],
        "entities": [],
        "last_user_message": "",
        "last_assistant_message": "",
        "topic_switch": False,
        "summary": None,  # 预留：接入摘要模型的字段，当前恒为 None
        "updated_at": None,
    }


def _snippet(text: str, limit: int = 30) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text[:limit]


def _similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    set_a, set_b = set(a), set(b)
    if not set_a or not set_b:
        return False
    return len(set_a & set_b) / min(len(set_a), len(set_b)) >= 0.3


def _detect_emotion(text: str) -> Optional[str]:
    for label, words in _EMOTION_LEXICON.items():
        if any(w in text for w in words):
            return label
    return None


def _extract_questions(text: str) -> List[str]:
    parts = re.split(r"(?<=[。！？!?])", text)
    out: List[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if any(h in part for h in _QUESTION_HINTS) and len(part) <= 120:
            out.append(part)
    return out[:3]


def _extract_entities(text: str) -> List[str]:
    patterns = [
        r"「([^」]{1,20})」",
        r"《([^》]{1,20})》",
        r"“([^”]{1,20})”",
        r'"([^"]{1,20})"',
    ]
    found: List[str] = []
    for pattern in patterns:
        found.extend(re.findall(pattern, text))
    found.extend(re.findall(r"\b([A-Z][A-Za-z0-9]{2,19})\b", text))
    result: List[str] = []
    for item in found:
        item = item.strip()
        if item and item not in result:
            result.append(item)
    return result[:10]


class ConversationManager:
    """读写 conversation_states，并按规则更新状态。"""

    async def get_state(self, session: AsyncSession, conversation_id: str) -> Dict[str, Any]:
        row = await session.get(ConversationState, conversation_id)
        if not row:
            return _empty_state()
        try:
            data = json.loads(row.state_json)
        except json.JSONDecodeError:
            return _empty_state()
        state = _empty_state()
        state.update(data)
        return state

    async def save_state(self, session: AsyncSession, conversation_id: str, state: Dict[str, Any]) -> None:
        state["updated_at"] = utcnow().isoformat()
        row = await session.get(ConversationState, conversation_id)
        payload = json.dumps(state, ensure_ascii=False)
        if row:
            row.state_json = payload
            row.updated_at = utcnow()
        else:
            session.add(ConversationState(conversation_id=conversation_id, state_json=payload))
        await session.commit()

    async def reset_state(self, session: AsyncSession, conversation_id: str) -> None:
        state = _empty_state()
        await self.save_state(session, conversation_id, state)

    def update(
        self,
        state: Dict[str, Any],
        *,
        user_message: str,
        assistant_message: str,
    ) -> Dict[str, Any]:
        """在助手回复成功后更新状态（纯规则，可重复执行且结果稳定）。"""
        state = dict(state or _empty_state())
        prev_topic = state.get("topic") or ""
        new_label = _snippet(user_message, 30)

        switched = bool(prev_topic) and bool(new_label) and not _similar(prev_topic, new_label)
        if switched and prev_topic:
            recent = list(state.get("recent_topics") or [])
            if prev_topic not in recent:
                recent.insert(0, prev_topic)
            state["recent_topics"] = recent[:6]
        state["topic_switch"] = switched
        state["topic"] = new_label or prev_topic

        turn_count = int(state.get("turn_count") or 0) + 1
        state["turn_count"] = turn_count

        lowered = user_message.strip().lower()
        if turn_count <= 1 or (len(user_message) <= 12 and any(h in lowered for h in _GREETING_HINTS)):
            stage = "greeting"
        elif any(h in user_message for h in _QUESTION_HINTS) or len(user_message) >= 80:
            stage = "discussion"
        else:
            stage = "daily"
        state["stage"] = stage

        emotion = _detect_emotion(user_message)
        if emotion:
            state["emotion"] = emotion

        # 上一轮未回答的问题在本轮已由助手回应，移入 answered
        answered = list(state.get("answered_questions") or [])
        for q in state.get("open_questions") or []:
            if q not in answered:
                answered.insert(0, q)
        state["answered_questions"] = answered[:10]
        state["open_questions"] = _extract_questions(user_message)

        entities = list(state.get("entities") or [])
        for item in _extract_entities(user_message):
            if item not in entities:
                entities.insert(0, item)
        state["entities"] = entities[:10]

        state["last_user_message"] = _snippet(user_message, 200)
        state["last_assistant_message"] = _snippet(assistant_message, 200)
        state["state_version"] = STATE_VERSION
        return state

    @staticmethod
    def summary_text(state: Dict[str, Any]) -> str:
        """把状态压缩成给模型的简短摘要，避免把全部历史塞进上下文。"""
        if not state:
            return ""
        lines: List[str] = []
        if state.get("topic"):
            lines.append(f"当前话题：{state['topic']}")
        recent = state.get("recent_topics") or []
        if recent:
            lines.append("之前聊过：" + "；".join(recent[:3]))
        stage_map = {"greeting": "刚开始打招呼", "daily": "日常闲聊", "discussion": "认真讨论"}
        lines.append("对话阶段：" + stage_map.get(state.get("stage", ""), "日常闲聊"))
        emotion_map = {
            "neutral": "平稳",
            "开心": "开心",
            "难过": "有些低落",
            "生气": "有点生气",
            "焦虑": "担心",
            "疲惫": "疲惫",
            "害羞": "有点害羞",
            "认真": "认真",
        }
        lines.append("对方当前情绪：" + emotion_map.get(state.get("emotion", "neutral"), "平稳"))
        if state.get("open_questions"):
            lines.append("对方刚问： " + "；".join(state["open_questions"][:2]))
        if state.get("entities"):
            lines.append("本轮涉及的对象：" + "、".join(state["entities"][:5]))
        if state.get("last_user_message"):
            lines.append("上一句对方说：" + state["last_user_message"][:80])
        return "\n".join(lines)


conversation_manager = ConversationManager()
