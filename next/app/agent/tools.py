"""Agent 的三条固定命令——代码写死，不可由模型新增或改名。

1. story_search  读取原作剧情向量数据库（共享、只读）
2. memory_read   读取用户记忆
3. memory_write  修改用户记忆（增 / 改 / 删）

任何其它工具名都会被直接拒绝（tool_not_allowed），不会执行、不会透传。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.agent.embedding import Embedder
from app.agent.vector_store import VectorStore

MAX_TOOL_RESULT_CHARS = 2400
MAX_QUERY_CHARS = 200
MAX_MEMORY_CHARS = 400
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "story_search",
            "description": (
                "读取原作剧情向量数据库（共享、只读）。当你需要确认原作剧情、台词、"
                "时间线、人物关系时调用。只返回检索到的原文片段；没有命中就说明没有，"
                "不要凭想象补全剧情。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要查的剧情关键词或问题，20 字以内最佳"},
                    "top_k": {"type": "integer", "description": "返回条数，默认 6，最大 8"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_read",
            "description": (
                "读取当前用户自己的记忆（只有本人可见）。需要回忆对方说过的事、"
                "称呼、习惯、约定时调用。不传 query 时返回最近记忆。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要检索的内容；留空表示最近记忆"},
                    "limit": {"type": "integer", "description": "返回条数，默认 6，最大 10"},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_write",
            "description": (
                "修改当前用户自己的记忆。action=add 记一条新事实；action=update 用 "
                "memory_id 改写一条旧记忆；action=delete 用 memory_id 删除。"
                "只记对方明确说过的、长期有用的事实，不要记录猜测。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "update", "delete"], "description": "操作类型"},
                    "content": {"type": "string", "description": "记忆内容（add/update 必填，不超过 200 字）"},
                    "memory_id": {"type": "string", "description": "目标记忆 id（update/delete 必填）"},
                    "category": {
                        "type": "string",
                        "enum": ["profile", "preference", "event", "relationship", "other"],
                        "description": "分类，默认 other",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_NAMES = frozenset(item["function"]["name"] for item in TOOL_DEFINITIONS)
CATEGORIES = {"profile", "preference", "event", "relationship", "other"}
DEDUPE_THRESHOLD = 0.93


class ToolError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class ToolContext:
    user_id: str
    story: VectorStore
    memory: VectorStore
    shortterm: VectorStore
    embedder: Embedder
    memory_max_items: int = 500
    story_top_k: int = 6
    memory_top_k: int = 6


def _clean(text: str, limit: int) -> str:
    value = _CONTROL.sub("", (text or "").strip())
    return value[:limit]


def _clamp(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _dump(payload: Dict[str, Any]) -> Dict[str, Any]:
    """限制单条工具结果长度，避免模型上下文被一次检索撑爆。"""
    text = json.dumps(payload, ensure_ascii=False)
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return payload
    trimmed = dict(payload)
    results = trimmed.get("results")
    if isinstance(results, list):
        while results and len(json.dumps(trimmed, ensure_ascii=False)) > MAX_TOOL_RESULT_CHARS:
            results.pop()
        trimmed["truncated"] = True
    return trimmed


def parse_args(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ToolError("invalid_tool_args", "命令参数不是合法 JSON") from exc
    if not isinstance(parsed, dict):
        raise ToolError("invalid_tool_args", "命令参数必须是 JSON 对象")
    return parsed


def execute(name: str, raw_args: Any, ctx: ToolContext) -> Dict[str, Any]:
    if name not in TOOL_NAMES:
        # 模型不得凭空创造命令
        raise ToolError("tool_not_allowed", f"不存在命令 {name}，可用命令只有 story_search、memory_read、memory_write")
    args = parse_args(raw_args)
    if name == "story_search":
        return _dump(_story_search(args, ctx))
    if name == "memory_read":
        return _dump(_memory_read(args, ctx))
    return _dump(_memory_write(args, ctx))


# ---------- 实现 ----------
def _story_search(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    query = _clean(str(args.get("query") or ""), MAX_QUERY_CHARS)
    if not query:
        raise ToolError("invalid_tool_args", "query 不能为空")
    top_k = _clamp(args.get("top_k"), ctx.story_top_k, 1, 8)

    total = ctx.story.count()
    if total == 0:
        return {
            "ok": True,
            "results": [],
            "mode": "empty",
            "note": "原作剧情库尚未导入内容，请如实告诉对方你记不清，不要编造剧情",
        }

    vector = ctx.embedder.embed_one(query)
    if vector is not None:
        hits = ctx.story.search_vector(vector, limit=top_k)
        mode = "vector"
    else:
        hits = ctx.story.search_keyword(query, limit=top_k)
        mode = "keyword"
    return {
        "ok": True,
        "mode": mode,
        "results": [
            {"id": hit["id"], "text": hit["text"][:500], "score": hit.get("score", 0), "meta": hit.get("meta", {})}
            for hit in hits
        ],
        "note": "" if hits else "没有检索到相关原作片段",
    }


def _memory_read(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    query = _clean(str(args.get("query") or ""), MAX_QUERY_CHARS)
    limit = _clamp(args.get("limit"), ctx.memory_top_k, 1, 10)
    if query:
        vector = ctx.embedder.embed_one(query)
        hits = (
            ctx.memory.search_vector(vector, limit=limit)
            if vector is not None
            else ctx.memory.search_keyword(query, limit=limit)
        )
        mode = "vector" if vector is not None else "keyword"
    else:
        hits = ctx.memory.recent(limit=limit)
        mode = "recent"
    return {
        "ok": True,
        "mode": mode,
        "results": [
            {
                "id": hit["id"],
                "content": hit["text"][:300],
                "category": (hit.get("meta") or {}).get("category", "other"),
                "score": hit.get("score"),
            }
            for hit in hits
        ],
        "note": "" if hits else "该用户还没有可用的记忆",
    }


def _memory_write(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    if action not in {"add", "update", "delete"}:
        raise ToolError("invalid_tool_args", "action 只能是 add、update、delete")

    if action in {"add", "update"}:
        content = _clean(str(args.get("content") or ""), MAX_MEMORY_CHARS)
        if not content:
            raise ToolError("invalid_tool_args", "content 不能为空")
        category = str(args.get("category") or "other").strip()
        if category not in CATEGORIES:
            category = "other"
        vector = ctx.embedder.embed_one(content)
        if vector is None:
            raise ToolError("embedding_unavailable", "记忆向量化不可用，暂时无法写入记忆")

        if action == "add":
            if ctx.memory.count() >= ctx.memory_max_items:
                raise ToolError("memory_full", "该用户记忆条数已达上限，请先删除不再需要的记忆")
            duplicate = ctx.memory.search_vector(vector, limit=1)
            if duplicate and duplicate[0].get("score", 0) >= DEDUPE_THRESHOLD:
                doc_id = duplicate[0]["id"]
                ctx.memory.update(doc_id, content, vector, meta={"category": category, "updated_by": "agent"})
                return {"ok": True, "action": "updated", "id": doc_id, "note": "已有内容相近的记忆，已就地更新"}
            doc_id = ctx.memory.add(content, vector, meta={"category": category, "source": "agent"})
            return {"ok": True, "action": "added", "id": doc_id}

        memory_id = str(args.get("memory_id") or "").strip()
        if not memory_id:
            raise ToolError("invalid_tool_args", "update 需要 memory_id")
        if ctx.memory.get(memory_id) is None:
            raise ToolError("memory_not_found", "记忆不存在")
        ctx.memory.update(memory_id, content, vector, meta={"category": category, "source": "agent"})
        return {"ok": True, "action": "updated", "id": memory_id}

    memory_id = str(args.get("memory_id") or "").strip()
    if not memory_id:
        raise ToolError("invalid_tool_args", "delete 需要 memory_id")
    if not ctx.memory.delete(memory_id):
        raise ToolError("memory_not_found", "记忆不存在")
    return {"ok": True, "action": "deleted", "id": memory_id}


def describe_commands() -> str:
    """给模型的命令说明（与 tools 定义同源，避免两处不一致）。"""
    lines: List[str] = []
    for item in TOOL_DEFINITIONS:
        fn = item["function"]
        lines.append(f"- {fn['name']}：{fn['description']}")
    lines.append(
        "- 除上面三条命令外没有任何可用工具；不要请求联网搜索、执行命令或读写文件。"
        "你无法访问服务器、数据库或他人的记忆。"
    )
    return "\n".join(lines)


def commands_manifest() -> Dict[str, Any]:
    return {
        "version": 1,
        "readonly": ["story_search"],
        "writable": ["memory_read", "memory_write"],
        "tools": [item["function"] for item in TOOL_DEFINITIONS],
    }
